from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .address import parse_recipient
from .journal import EodRecord, JournalBuffer, VerdictRecord, utc_ts
from .lookup import LookupTable

log = logging.getLogger(__name__)

REJECT_UNKNOWN = "REJECT 550 5.1.1 Unknown recipient"
DEFER_ERROR = "DEFER_IF_PERMIT Mail router policy error"

#: The only answer outside the RCPT stage (#208 D19, U37): the router decides
#: about recipients only, never about a whole message.
DUNNO = "DUNNO"


@dataclass(frozen=True)
class Verdict:
    """Policy decision for one RCPT TO.

    ``action`` goes to Postfix; ``verdict`` / ``reason`` go to the journal
    (#208 U10). ``ds_id`` / ``mailbox`` are filled whenever the address is
    recognisable, rejections included.
    """

    action: str
    verdict: str  # ok | reject | defer
    reason: str | None = None  # unknown_domain | malformed | unknown_data_source
    #                            | empty_recipient | error
    ds_id: str | None = None
    mailbox: str | None = None


ERROR_VERDICT = Verdict(DEFER_ERROR, "defer", "error")


class PolicyServer:
    """Postfix policy delegation server.

    Protocol: https://www.postfix.org/SMTPD_POLICY_README.html
    Each request is a block of key=value lines terminated by an empty line.
    Reply is `action=<verdict>` + empty line. Connections are persistent.

    Only ``protocol_state=RCPT`` gets a verdict. Every other stage gets
    ``DUNNO`` whatever happens; END-OF-MESSAGE (``smtpd_end_of_data_restrictions``)
    is journaled to pair the transaction with its Postfix queue ID (U37).
    """

    def __init__(
        self,
        *,
        socket_path: str | Path,
        lookup: LookupTable,
        journal: JournalBuffer | None = None,
        socket_mode: int = 0o660,
    ) -> None:
        self._socket_path = Path(socket_path)
        self._lookup = lookup
        self._journal = journal
        self._socket_mode = socket_mode
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self._socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(self._socket_path)
        )
        os.chmod(self._socket_path, self._socket_mode)
        log.info("policy_listening", extra={"socket": str(self._socket_path)})

    async def serve_forever(self) -> None:
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            with contextlib.suppress(FileNotFoundError):
                self._socket_path.unlink()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername") or "unix"
        try:
            while not reader.at_eof():
                attrs = await _read_request(reader)
                if attrs is None:
                    break
                state = (attrs.get("protocol_state") or "RCPT").upper()
                if state != "RCPT":
                    writer.write(f"action={DUNNO}\n\n".encode())
                    await writer.drain()
                    self._after_stage(state, attrs)
                    continue
                try:
                    verdict = self._evaluate(attrs)
                except Exception:  # noqa: BLE001
                    log.exception("policy_handler_error", extra={"peer": str(peer)})
                    verdict = ERROR_VERDICT
                writer.write(f"action={verdict.action}\n\n".encode())
                await writer.drain()
                self._after_verdict(attrs, verdict)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("policy_handler_error", extra={"peer": str(peer)})
            writer.write(f"action={DEFER_ERROR}\n\n".encode())
            with contextlib.suppress(Exception):
                await writer.drain()
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    def _evaluate(self, attrs: dict[str, str]) -> Verdict:
        return evaluate(attrs.get("recipient", ""), self._lookup)

    def _after_verdict(self, attrs: dict[str, str], verdict: Verdict) -> None:
        """Log and journal a verdict that was already sent. Nothing here may
        raise into the request loop: the journal never changes a verdict."""
        try:
            fields = {
                "recipient": attrs.get("recipient"),
                "sender": attrs.get("sender"),
                "client_address": attrs.get("client_address"),
                "queue_id": attrs.get("queue_id") or None,
                "verdict": verdict.verdict,
                "reason": verdict.reason,
                "ds_id": verdict.ds_id,
            }
            # OK is the normal case and stays at DEBUG; rejections are what
            # the administrator greps for (docs/operations.md → Logy).
            level = logging.DEBUG if verdict.verdict == "ok" else logging.INFO
            log.log(level, "policy_verdict", extra=fields)
            if self._journal is not None:
                self._journal.record(_record(attrs, verdict))
        except Exception as exc:  # noqa: BLE001
            log.error("journal_write_failed",
                      extra={"dropped": 1, "err": f"{type(exc).__name__}: {exc}"})


    def _after_stage(self, state: str, attrs: dict[str, str]) -> None:
        """Journal a non-RCPT request that was already answered DUNNO.
        Like :meth:`_after_verdict`, nothing here may raise."""
        try:
            if state != "END-OF-MESSAGE":
                return
            rec = _eod_record(attrs)
            log.debug("policy_end_of_message", extra={
                "instance": rec.instance, "queue_id": rec.queue_id,
                "recipient_count": rec.recipient_count, "size": rec.size,
            })
            if self._journal is not None:
                self._journal.record(rec)
        except Exception as exc:  # noqa: BLE001
            log.error("journal_write_failed",
                      extra={"dropped": 1, "err": f"{type(exc).__name__}: {exc}"})


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _eod_record(attrs: dict[str, str]) -> EodRecord:
    return EodRecord(
        ts=utc_ts(),
        instance=attrs.get("instance") or None,
        queue_id=attrs.get("queue_id") or None,
        recipient_count=_int_or_none(attrs.get("recipient_count")),
        size=_int_or_none(attrs.get("size")),
    )


def _record(attrs: dict[str, str], verdict: Verdict) -> VerdictRecord:
    def attr(name: str) -> str | None:
        return attrs.get(name) or None

    return VerdictRecord(
        ts=utc_ts(),
        instance=attr("instance"),
        queue_id=attr("queue_id"),
        client_address=attr("client_address"),
        client_name=attr("client_name"),
        helo_name=attr("helo_name"),
        sender=attr("sender"),
        recipient=(attrs.get("recipient") or "").strip() or None,
        ds_id=verdict.ds_id,
        mailbox=verdict.mailbox,
        verdict=verdict.verdict,
        reason=verdict.reason,
    )


def evaluate(recipient: str, lookup: LookupTable) -> Verdict:
    """The policy verdict for one RCPT TO — shared by the server and
    ``shipard-mail-router-admin lookup show`` so both always agree."""
    recipient = recipient.strip()
    if not recipient:
        return Verdict("REJECT 550 5.1.1 Empty recipient", "reject", "empty_recipient")
    local, at, domain = recipient.rpartition("@")
    if not at or not local or not domain:
        return Verdict(REJECT_UNKNOWN, "reject", "malformed")
    domain = domain.lower()
    if domain not in lookup.allowed_domains:
        return Verdict(REJECT_UNKNOWN, "reject", "unknown_domain")
    parsed = parse_recipient(recipient, lookup.allowed_domains)
    if parsed is None:
        return Verdict(REJECT_UNKNOWN, "reject", "malformed")
    if lookup.resolve(parsed.ds_id) is None:
        return Verdict(REJECT_UNKNOWN, "reject", "unknown_data_source",
                       parsed.ds_id, parsed.mailbox)
    return Verdict("OK", "ok", None, parsed.ds_id, parsed.mailbox)


def evaluate_recipient(recipient: str, lookup: LookupTable) -> str:
    """Only the Postfix action of :func:`evaluate`."""
    return evaluate(recipient, lookup).action


async def _read_request(reader: asyncio.StreamReader) -> dict[str, str] | None:
    attrs: dict[str, str] = {}
    while True:
        line = await reader.readline()
        if not line:
            return attrs or None
        text = line.decode("utf-8", errors="replace").rstrip("\r\n")
        if text == "":
            return attrs
        if "=" not in text:
            continue
        key, _, value = text.partition("=")
        attrs[key.strip()] = value.strip()


def _mask_owning_group(path: Path, group: str | None) -> None:
    """Best-effort chown to the Postfix group so postfix can connect. Used by
    deployment scripts; kept here for symmetry with LMTP receiver."""
    if not group:
        return
    import grp  # local import; only needed on deploy

    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        return
    st = path.stat()
    os.chown(path, st.st_uid, gid)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP)
