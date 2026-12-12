from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from .models import TARGET_LEGACY, TARGET_SHPD, DsConfig, ParsedEmail

log = logging.getLogger(__name__)

ENDPOINT_PATH = "/api/v1/_mail/incoming"
#: Input of the old Shipard (shipard-old: modules/wkf/core/docs/mail-router.md).
LEGACY_ENDPOINT_PATH = "/papi/mailRouter"
#: Receiver key of a message without Message-ID (unique per queue row).
NOMID_PREFIX = "nomid-"

# HTTP status classes we explicitly handle.
_DEAD_LETTER_STATUSES = {400, 401, 403, 404, 409, 413, 415, 422}


@dataclass
class DeliveryResult:
    status_code: int
    retry: bool
    message_id: str | None
    error: str | None
    idempotent_replay: bool

    @property
    def success(self) -> bool:
        return self.status_code == 201 and self.error is None


def _iso8601_with_tz(dt: datetime | None, fallback: datetime) -> str:
    target = dt or fallback
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    return target.isoformat(timespec="seconds")


class DeliveryClient(Protocol):
    """What the worker needs from a client of one delivery target."""

    target: str

    async def send(
        self,
        *,
        ds_config: DsConfig,
        mailbox: str | None,
        received_at_fallback: datetime,
        parsed: ParsedEmail,
        raw_eml: bytes,
        idempotency_key: str,
    ) -> DeliveryResult: ...

    async def close(self) -> None: ...


async def _post(
    http: httpx.AsyncClient, target: str, ds_config: DsConfig, url: str, **kwargs: Any,
) -> DeliveryResult:
    """POST and read the answer; timeouts and network errors are retried
    (events ``<target>_timeout`` / ``<target>_http_error``)."""
    try:
        response = await http.post(url, **kwargs)
    except httpx.TimeoutException as exc:
        log.warning(f"{target}_timeout",
                    extra={"ds_id": ds_config.ds_id, "err": str(exc)})
        return DeliveryResult(
            status_code=0,
            retry=True,
            message_id=None,
            error=f"timeout: {exc}",
            idempotent_replay=False,
        )
    except httpx.HTTPError as exc:
        log.warning(f"{target}_http_error",
                    extra={"ds_id": ds_config.ds_id, "err": str(exc)})
        return DeliveryResult(
            status_code=0,
            retry=True,
            message_id=None,
            error=f"network: {exc}",
            idempotent_replay=False,
        )
    return interpret_response(response)


class ShpdClient:
    """httpx async client wrapping POST /api/v1/_mail/incoming.

    One instance per worker; connection pool reused across calls.
    """

    target = TARGET_SHPD

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def send(
        self,
        *,
        ds_config: DsConfig,
        mailbox: str | None,
        received_at_fallback: datetime,
        parsed: ParsedEmail,
        raw_eml: bytes,
        idempotency_key: str,
    ) -> DeliveryResult:
        url = ds_config.api_url + ENDPOINT_PATH

        # httpx 0.28 requires data as a dict when combined with files= (passing
        # a list of tuples falls back to a sync request body and crashes under
        # AsyncClient). All fields here have unique keys, so dict is safe.
        data: dict[str, str] = {
            "received_at": _iso8601_with_tz(parsed.date, received_at_fallback),
            "sender_email": parsed.sender_email or "",
            "subject": parsed.subject or "",
        }
        if mailbox:
            data["mailbox"] = mailbox
        if parsed.message_id:
            data["external_message_id"] = parsed.message_id
        if parsed.sender_name:
            data["sender_name"] = parsed.sender_name
        if parsed.body_plain:
            data["body_plain"] = parsed.body_plain
        if parsed.body_html:
            data["body_html"] = parsed.body_html
        if parsed.in_reply_to:
            data["in_reply_to"] = parsed.in_reply_to
        if parsed.references:
            data["reply_references"] = parsed.references

        files: list[tuple[str, tuple[str, bytes, str]]] = [
            ("raw_source", ("message.eml", raw_eml, "message/rfc822")),
        ]
        for att in parsed.attachments:
            files.append(
                ("attachments[]", (att.filename, att.content, att.content_type))
            )

        headers = {
            "Authorization": f"Bearer {ds_config.api_token}",
            "Accept": "application/json",
        }
        # A message without Message-ID has no stable key (docs/architecture.md
        # → Idempotence); the shpd contract makes the header optional.
        if idempotency_key and not idempotency_key.startswith(NOMID_PREFIX):
            headers["X-Idempotency-Key"] = idempotency_key

        return await _post(self._client, self.target, ds_config, url, data=data, files=files,
                           headers=headers)


class LegacyClient:
    """Old Shipard: the raw .eml to POST <api_url>/papi/mailRouter.

    Contract: shipard-old ``modules/wkf/core/docs/mail-router.md``. The
    answer has the shape of the shpd one and is read by the same
    :func:`interpret_response`. ``X-Idempotency-Key`` is mandatory there,
    so a message without Message-ID sends its ``nomid-`` key: unique per
    queue row, it still makes a retry of the same row a replay.
    """

    target = TARGET_LEGACY

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def send(
        self,
        *,
        ds_config: DsConfig,
        mailbox: str | None,
        received_at_fallback: datetime,
        parsed: ParsedEmail,
        raw_eml: bytes,
        idempotency_key: str,
    ) -> DeliveryResult:
        url = ds_config.api_url + LEGACY_ENDPOINT_PATH
        params = {"subAddress": mailbox} if mailbox else None
        headers = {
            "Authorization": f"Bearer {ds_config.api_token}",
            "Accept": "application/json",
            "Content-Type": "message/rfc822",
            "X-Idempotency-Key": idempotency_key,
        }
        return await _post(self._client, self.target, ds_config, url, params=params, content=raw_eml,
                           headers=headers)


def interpret_response(response: httpx.Response) -> DeliveryResult:
    """Read the answer of either target (they share its shape)."""
    status = response.status_code
    body_text = response.text[:2000]  # cap for logging / DLQ reason
    parsed_body: dict[str, Any] | None = None
    try:
        parsed_body = response.json()
    except ValueError:
        parsed_body = None

    if status == 201 and parsed_body and parsed_body.get("success"):
        data = parsed_body.get("data") or {}
        # The old Shipard answers with a number (0 for its outbox).
        message_id = data.get("message_id")
        return DeliveryResult(
            status_code=201,
            retry=False,
            message_id=str(message_id) if message_id is not None else None,
            error=None,
            idempotent_replay=bool(data.get("idempotent_replay")),
        )

    error_msg: str
    if parsed_body and isinstance(parsed_body.get("error"), dict):
        err = parsed_body["error"]
        error_msg = f"{err.get('code', '?')}: {err.get('message', '')}".strip(": ")
    else:
        error_msg = f"HTTP {status}: {body_text}"

    retry = status not in _DEAD_LETTER_STATUSES and status >= 500
    # Unexpected 2xx (non-201) or 3xx should not retry silently — push to DLQ.
    if 200 <= status < 500 and status != 201:
        retry = False

    return DeliveryResult(
        status_code=status,
        retry=retry,
        message_id=None,
        error=error_msg,
        idempotent_replay=False,
    )
