from datetime import UTC, datetime, timedelta

import httpx

from mail_router import rspamd

T = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def row(offset: int = 0, sender: str = "alice@example.org",
        rcpt: str = "firma-xyz@shipard.email", action: str = "reject", **extra) -> dict:
    return {"unix_time": int(T.timestamp()) + offset, "sender_smtp": sender,
            "rcpt_smtp": [rcpt], "action": action, "score": 16.0, "required_score": 15,
            "symbols": {}, **extra}


def test_find_matches_sender_recipient_and_time():
    rows = [row(-600), row(5, action="add header"), row(30, sender="bob@example.org"),
            row(2, rcpt="other@shipard.email")]
    scan = rspamd.find(rows, sender="ALICE@example.org", recipients={"firma-xyz@shipard.email"},
                       at=T, window=timedelta(minutes=2))
    assert scan is not None and scan.action == "add header"


def test_find_nothing_outside_the_window_or_broken_rows():
    rows = [row(-600), {"unix_time": "x"}, {"sender_smtp": "alice@example.org"}]
    assert rspamd.find(rows, sender="alice@example.org", recipients={"firma-xyz@shipard.email"},
                       at=T, window=timedelta(minutes=2)) is None


def test_scan_viruses_and_top_symbols():
    scan = rspamd.find([row(symbols={
        "CLAM_VIRUS": {"score": 0, "options": ["Eicar-Signature"]},
        "CLAM_VIRUS_FAIL": {"score": 0, "options": ["failed"]},
        **{f"S{i}": {"score": i} for i in range(1, 8)},
        "NEG": {"score": -1},
    })], sender="alice@example.org", recipients=set(), at=T, window=timedelta(minutes=2))
    assert scan.viruses == ["Eicar-Signature"]
    assert scan.symbols == ["S7(7)", "S6(6)", "S5(5)", "S4(4)", "S3(3)"]
    assert scan.as_dict()["score"] == 16.0


def test_history_fetch_and_cache():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json={"version": 2, "rows": [row(), "junk"]})

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(h.rows()) == 1
    assert h.rows() is h.rows()
    assert [str(u) for u in calls] == ["http://127.0.0.1:11334/history"]


def test_history_unavailable_is_none_with_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert h.rows() is None
    assert "ConnectError" in h.error

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(403, text="forbidden"))))
    assert h.rows() is None and h.error
