import asyncio
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from mail_router.journal import Journal, JournalBuffer
from mail_router.lookup import LookupTable
from mail_router.policy import PolicyServer, evaluate


@pytest.fixture
def lookup(tmp_path: Path) -> LookupTable:
    f = tmp_path / "lookup.json"
    f.write_text(json.dumps({
        "hosts": ["shipard.email"],
        "data_sources": {
            "firma-xyz": {"api_url": "https://h", "api_token": "t"},
            "4l3j-z0bz-kz39-echj": {"api_url": "https://h", "api_token": "t"},
        },
    }))
    return LookupTable(f)


@pytest.mark.asyncio
async def test_policy_ok_known_recipient(tmp_path: Path, lookup: LookupTable):
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(b"request=smtpd_access_policy\n")
        writer.write(b"recipient=firma-xyz@shipard.email\n")
        writer.write(b"\n")
        await writer.drain()
        line = await reader.readline()
        assert line == b"action=OK\n"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_policy_reject_unknown_recipient(tmp_path: Path, lookup: LookupTable):
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(b"request=smtpd_access_policy\n")
        writer.write(b"recipient=nobody@shipard.email\n")
        writer.write(b"\n")
        await writer.drain()
        line = await reader.readline()
        assert line.startswith(b"action=REJECT")
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_policy_persistent_connection(tmp_path: Path, lookup: LookupTable):
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        # two requests on one connection
        for rcpt, expected in [
            ("firma-xyz@shipard.email", b"action=OK\n"),
            ("nobody@shipard.email", b"action=REJECT"),
        ]:
            writer.write(f"recipient={rcpt}\n\n".encode())
            await writer.drain()
            line = await reader.readline()
            assert line.startswith(expected)
            # consume the terminating empty line
            await reader.readline()
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Verdict reasons and the receipt journal (#208 U9, U10)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rcpt, verdict, reason, ds_id, mailbox", [
    ("firma-xyz+faktury@shipard.email", "ok", None, "firma-xyz", "faktury"),
    ("", "reject", "empty_recipient", None, None),
    ("no-at-sign", "reject", "malformed", None, None),
    ("firma-xyz@example.org", "reject", "unknown_domain", None, None),
    ("bad_id@shipard.email", "reject", "malformed", None, None),
    ("neznamy-zdroj+faktury@shipard.email", "reject", "unknown_data_source",
     "neznamy-zdroj", "faktury"),
])
def test_evaluate_reasons(lookup, rcpt, verdict, reason, ds_id, mailbox):
    v = evaluate(rcpt, lookup)
    assert (v.verdict, v.reason, v.ds_id, v.mailbox) == (verdict, reason, ds_id, mailbox)


REQUEST = (
    "request=smtpd_access_policy\nprotocol_state=RCPT\ninstance=1a2b.3c4d.1\n"
    "queue_id={qid}\nclient_address=192.0.2.10\nclient_name=mx.example.org\n"
    "helo_name=mx.example.org\nsender=alice@example.org\nrecipient={rcpt}\n\n"
)


async def _ask(sock: Path, requests: list[tuple[str, str]]) -> list[bytes]:
    reader, writer = await asyncio.open_unix_connection(str(sock))
    answers = []
    for rcpt, qid in requests:
        writer.write(REQUEST.format(rcpt=rcpt, qid=qid).encode())
        await writer.drain()
        answers.append(await reader.readline())
        await reader.readline()
    writer.close()
    await writer.wait_closed()
    return answers


async def _run_with_journal(tmp_path, lookup, buffer, requests):
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup, journal=buffer)
    stop = asyncio.Event()
    await server.start()
    flush = asyncio.create_task(buffer.run(stop))
    try:
        return await _ask(sock, requests)
    finally:
        stop.set()
        await asyncio.wait_for(flush, timeout=5)
        await server.stop()
        buffer.close()


@pytest.mark.asyncio
async def test_verdicts_are_journaled(tmp_path: Path, lookup: LookupTable):
    db = tmp_path / "journal.db"
    buffer = JournalBuffer(open_journal=lambda: Journal(db))
    answers = await _run_with_journal(tmp_path, lookup, buffer, [
        ("firma-xyz+faktury@shipard.email", ""),
        ("neznamy-zdroj@shipard.email", "4XyZ1q2w3e"),
        ("bad_id@shipard.email", "4XyZ1q2w3e"),
    ])
    assert answers[0] == b"action=OK\n"
    assert answers[1].startswith(b"action=REJECT") and answers[2].startswith(b"action=REJECT")

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM rcpt_verdicts ORDER BY id").fetchall()
    conn.close()
    assert [(r["recipient"], r["verdict"], r["reason"], r["ds_id"], r["mailbox"], r["queue_id"])
            for r in rows] == [
        ("firma-xyz+faktury@shipard.email", "ok", None, "firma-xyz", "faktury", None),
        ("neznamy-zdroj@shipard.email", "reject", "unknown_data_source", "neznamy-zdroj",
         None, "4XyZ1q2w3e"),
        ("bad_id@shipard.email", "reject", "malformed", None, None, "4XyZ1q2w3e"),
    ]
    first = rows[0]
    assert (first["instance"], first["client_address"], first["client_name"],
            first["helo_name"], first["sender"]) == (
        "1a2b.3c4d.1", "192.0.2.10", "mx.example.org", "mx.example.org", "alice@example.org")


@pytest.mark.asyncio
async def test_rejection_logged_at_info_ok_at_debug(tmp_path, lookup, caplog):
    caplog.set_level(logging.DEBUG, logger="mail_router.policy")
    buffer = JournalBuffer(open_journal=lambda: Journal(tmp_path / "j.db"))
    await _run_with_journal(tmp_path, lookup, buffer, [
        ("firma-xyz@shipard.email", ""), ("neznamy@shipard.email", ""),
    ])
    levels = {r.recipient: r.levelno for r in caplog.records if r.msg == "policy_verdict"}
    assert levels == {"firma-xyz@shipard.email": logging.DEBUG,
                      "neznamy@shipard.email": logging.INFO}


@pytest.mark.asyncio
async def test_journal_failure_never_changes_verdict(tmp_path, lookup, caplog):
    def broken() -> Journal:
        raise sqlite3.OperationalError("unable to open database file")

    buffer = JournalBuffer(open_journal=broken)
    answers = await _run_with_journal(tmp_path, lookup, buffer, [
        ("firma-xyz@shipard.email", ""), ("neznamy@shipard.email", ""),
    ])
    assert answers[0] == b"action=OK\n"
    assert answers[1].startswith(b"action=REJECT")
    failed = [r for r in caplog.records if r.msg == "journal_write_failed"]
    # Once at start (nothing lost yet), then for the two verdicts.
    assert [r.dropped for r in failed] == [0, 2]


class _StuckJournal:
    """A journal whose disk hangs until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.written = 0

    def write(self, records) -> None:
        self.release.wait(timeout=10)
        self.written += len(records)

    def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_verdict_is_fast_with_stuck_disk(tmp_path: Path, lookup: LookupTable):
    stuck = _StuckJournal()
    buffer = JournalBuffer(open_journal=lambda: stuck, interval=0.01, batch_size=10,
                           max_pending=50)
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup, journal=buffer)
    stop = asyncio.Event()
    await server.start()
    flush = asyncio.create_task(buffer.run(stop))
    try:
        await _ask(sock, [("firma-xyz@shipard.email", "")])
        await asyncio.sleep(0.05)  # the first flush is now hanging in its thread
        started = time.monotonic()
        answers = await _ask(sock, [("firma-xyz@shipard.email", "")] * 200)
        elapsed = time.monotonic() - started
        assert all(a == b"action=OK\n" for a in answers)
        assert elapsed < 1.0, f"200 verdicts took {elapsed:.2f}s with a stuck journal"
        assert buffer.pending <= 50  # bounded while the disk hangs
    finally:
        stuck.release.set()
        stop.set()
        await asyncio.wait_for(flush, timeout=5)
        await server.stop()
    # 1 written before the hang + the 50 newest kept; the rest dropped, counted.
    assert stuck.written == 51


@pytest.mark.asyncio
async def test_journal_opened_at_start(tmp_path: Path):
    db = tmp_path / "journal.db"
    buffer = JournalBuffer(open_journal=lambda: Journal(db), interval=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(buffer.run(stop))
    await asyncio.sleep(0.1)
    assert db.exists()  # before any verdict: doctor sees it right after start
    stop.set()
    await task
    buffer.close()


EOM_REQUEST = (
    "request=smtpd_access_policy\nprotocol_state=END-OF-MESSAGE\ninstance=1a2b.3c4d.1\n"
    "queue_id=4XyZ1q2w3e\nclient_address=192.0.2.10\nsender=alice@example.org\n"
    "recipient={rcpt}\nrecipient_count={count}\nsize=2048\n\n"
)


async def _ask_raw(sock: Path, requests: list[str]) -> list[bytes]:
    reader, writer = await asyncio.open_unix_connection(str(sock))
    answers = []
    for req in requests:
        writer.write(req.encode())
        await writer.drain()
        answers.append(await reader.readline())
        await reader.readline()
    writer.close()
    await writer.wait_closed()
    return answers


async def _run_raw(tmp_path, lookup, buffer, requests):
    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup, journal=buffer)
    stop = asyncio.Event()
    await server.start()
    flush = asyncio.create_task(buffer.run(stop))
    try:
        return await _ask_raw(sock, requests)
    finally:
        stop.set()
        await asyncio.wait_for(flush, timeout=5)
        await server.stop()
        buffer.close()


@pytest.mark.asyncio
async def test_end_of_message_is_dunno_and_journaled(tmp_path: Path, lookup: LookupTable):
    db = tmp_path / "journal.db"
    buffer = JournalBuffer(open_journal=lambda: Journal(db))
    answers = await _run_raw(tmp_path, lookup, buffer, [
        REQUEST.format(rcpt="firma-xyz@shipard.email", qid=""),
        # Multiple recipients: Postfix leaves `recipient` empty here — an empty
        # recipient in the RCPT stage would be a reject, never at END-OF-MESSAGE.
        EOM_REQUEST.format(rcpt="", count=2),
        EOM_REQUEST.format(rcpt="neznamy@jinde.example", count=1),
    ])
    assert answers == [b"action=OK\n", b"action=DUNNO\n", b"action=DUNNO\n"]

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    verdicts = conn.execute("SELECT COUNT(*) FROM rcpt_verdicts").fetchone()[0]
    rows = conn.execute("SELECT * FROM eod_records ORDER BY id").fetchall()
    conn.close()
    assert verdicts == 1  # END-OF-MESSAGE never becomes a verdict
    assert [(r["instance"], r["queue_id"], r["recipient_count"], r["size"]) for r in rows] == [
        ("1a2b.3c4d.1", "4XyZ1q2w3e", 2, 2048),
        ("1a2b.3c4d.1", "4XyZ1q2w3e", 1, 2048),
    ]


@pytest.mark.asyncio
async def test_other_stages_are_dunno_and_not_journaled(tmp_path: Path, lookup: LookupTable):
    db = tmp_path / "journal.db"
    buffer = JournalBuffer(open_journal=lambda: Journal(db))
    answers = await _run_raw(tmp_path, lookup, buffer, [
        "request=smtpd_access_policy\nprotocol_state=DATA\nrecipient=\n\n",
        "request=smtpd_access_policy\nprotocol_state=VRFY\nrecipient=x@y\n\n",
    ])
    assert answers == [b"action=DUNNO\n", b"action=DUNNO\n"]
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM eod_records").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM rcpt_verdicts").fetchone()[0] == 0
    conn.close()


@pytest.mark.asyncio
async def test_end_of_message_dunno_when_journal_fails(tmp_path, lookup, caplog):
    def broken() -> Journal:
        raise sqlite3.OperationalError("unable to open database file")

    buffer = JournalBuffer(open_journal=broken)
    answers = await _run_raw(tmp_path, lookup, buffer, [
        EOM_REQUEST.format(rcpt="firma-xyz@shipard.email", count=1),
    ] * 3)
    assert answers == [b"action=DUNNO\n"] * 3
    failed = [r for r in caplog.records if r.msg == "journal_write_failed"]
    assert [r.dropped for r in failed] == [0, 3]


@pytest.mark.asyncio
async def test_end_of_message_dunno_when_recording_raises(tmp_path, lookup, caplog):
    class Exploding:
        def record(self, rec) -> None:
            raise RuntimeError("buffer broken")

    sock = tmp_path / "policy.sock"
    server = PolicyServer(socket_path=sock, lookup=lookup, journal=Exploding())
    await server.start()
    try:
        answers = await _ask_raw(sock, [
            EOM_REQUEST.format(rcpt="", count=2),
            "request=smtpd_access_policy\nprotocol_state=END-OF-MESSAGE\nsize=abc\n\n",
        ])
    finally:
        await server.stop()
    assert answers == [b"action=DUNNO\n", b"action=DUNNO\n"]
    assert [r.msg for r in caplog.records].count("journal_write_failed") == 2
