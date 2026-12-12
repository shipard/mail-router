from datetime import UTC, datetime

import httpx
import pytest
import respx

from mail_router.client import LegacyClient, ShpdClient
from mail_router.models import DsConfig, ParsedEmail

DS = DsConfig(ds_id="firma-xyz", api_url="https://shpd.example.com", api_token="tok")


def _parsed() -> ParsedEmail:
    return ParsedEmail(
        subject="hi",
        sender_email="alice@example.com",
        sender_name="Alice",
        message_id="<abc@x>",
        in_reply_to=None,
        references=None,
        date=datetime(2026, 4, 18, 14, 32, tzinfo=UTC),
        body_plain="body",
        body_html=None,
        attachments=[],
    )


@pytest.mark.asyncio
@respx.mock
async def test_send_201_success():
    route = respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(
            201,
            json={"success": True, "data": {"ndx": 1, "message_id": "MSG-1", "idempotent_replay": False}},
        )
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS,
            mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(),
            raw_eml=b"raw",
            idempotency_key="idkey",
        )
    finally:
        await client.close()
    assert result.success
    assert result.message_id == "MSG-1"
    assert result.retry is False
    assert route.called
    req = route.calls[0].request
    assert req.headers["Authorization"] == "Bearer tok"
    assert req.headers["X-Idempotency-Key"] == "idkey"


@pytest.mark.asyncio
@respx.mock
async def test_send_422_dead_letter():
    respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(422, json={
            "success": False,
            "error": {"code": "VALIDATION_ERROR", "message": "bad field"},
        })
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key=None,
        )
    finally:
        await client.close()
    assert not result.success
    assert result.retry is False
    assert "VALIDATION_ERROR" in (result.error or "")


@pytest.mark.asyncio
@respx.mock
async def test_send_500_retries():
    respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(500, json={
            "success": False,
            "error": {"code": "INTERNAL_ERROR", "message": "boom"},
        })
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key=None,
        )
    finally:
        await client.close()
    assert result.retry is True


@pytest.mark.asyncio
@respx.mock
async def test_send_401_dead_letter():
    respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(401, json={
            "success": False,
            "error": {"code": "UNAUTHORIZED", "message": "bad token"},
        })
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key=None,
        )
    finally:
        await client.close()
    assert result.retry is False


@pytest.mark.asyncio
@respx.mock
async def test_send_network_error_retries():
    respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key=None,
        )
    finally:
        await client.close()
    assert result.retry is True
    assert result.status_code == 0


@pytest.mark.asyncio
@respx.mock
async def test_send_idempotent_replay():
    respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(201, json={
            "success": True,
            "data": {"ndx": 1, "message_id": "MSG-1", "idempotent_replay": True},
        })
    )
    client = ShpdClient()
    try:
        result = await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key="k",
        )
    finally:
        await client.close()
    assert result.success
    assert result.idempotent_replay is True


@pytest.mark.asyncio
@respx.mock
async def test_send_no_idempotency_header_without_message_id():
    route = respx.post("https://shpd.example.com/api/v1/_mail/incoming").mock(
        return_value=httpx.Response(201, json={
            "success": True, "data": {"ndx": 1, "message_id": "m", "idempotent_replay": False}
        })
    )
    client = ShpdClient()
    try:
        await client.send(
            ds_config=DS, mailbox=None,
            received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=b"raw", idempotency_key="nomid-0123abcd",
        )
    finally:
        await client.close()
    req = route.calls[0].request
    assert "X-Idempotency-Key" not in req.headers


# --- old Shipard (#208 U48; shipard-old modules/wkf/core/docs/mail-router.md) ---

LEGACY = DsConfig(ds_id="stara-firma", api_url="https://old.example.com/stara-firma",
                  api_token="shpd_mr_tok", target="legacy")
LEGACY_URL = "https://old.example.com/stara-firma/papi/mailRouter"
EML = b"From: alice@example.com\r\nSubject: t\r\n\r\nbody"


async def _legacy_send(mailbox: str | None = None, key: str = "a" * 64):
    client = LegacyClient()
    try:
        return await client.send(
            ds_config=LEGACY, mailbox=mailbox, received_at_fallback=datetime.now(UTC),
            parsed=_parsed(), raw_eml=EML, idempotency_key=key,
        )
    finally:
        await client.close()


def _ok(message_id: int = 1060, replay: bool = False) -> httpx.Response:
    return httpx.Response(201, json={
        "success": True, "data": {"message_id": message_id, "idempotent_replay": replay}})


@pytest.mark.asyncio
@respx.mock
async def test_legacy_request_without_mailbox():
    route = respx.post(LEGACY_URL).mock(return_value=_ok())
    result = await _legacy_send(key="nomid-0123abcd")
    req = route.calls[0].request
    assert req.method == "POST"
    assert req.url.path == "/stara-firma/papi/mailRouter"
    assert req.url.query == b""  # no mailbox → no subAddress at all
    assert req.headers["Authorization"] == "Bearer shpd_mr_tok"
    assert req.headers["Content-Type"] == "message/rfc822"
    assert req.headers["X-Idempotency-Key"] == "nomid-0123abcd"
    assert req.content == EML  # the raw .eml as received, nothing parsed out
    assert result.success and result.message_id == "1060" and not result.retry


@pytest.mark.asyncio
@respx.mock
async def test_legacy_request_with_mailbox_is_url_encoded():
    route = respx.post(LEGACY_URL).mock(return_value=_ok())
    await _legacy_send(mailbox="fakt ury&x")
    req = route.calls[0].request
    assert req.url.params["subAddress"] == "fakt ury&x"
    assert b"subAddress=fakt+ury%26x" in req.url.query


@pytest.mark.asyncio
@respx.mock
async def test_legacy_replay_and_outbox():
    respx.post(LEGACY_URL).mock(side_effect=[_ok(1060, replay=True), _ok(0)])
    replay = await _legacy_send()
    assert replay.success and replay.idempotent_replay and replay.message_id == "1060"
    outbox = await _legacy_send(mailbox="outbox")
    assert outbox.success and outbox.message_id == "0"


@pytest.mark.parametrize(("status", "code", "retry"), [
    (400, "bad_request", False),
    (401, "unauthorized", False),
    (413, "too_large", False),
    (422, "unparseable", False),
    (500, "internal_error", True),
    (503, "internal_error", True),
])
@pytest.mark.asyncio
@respx.mock
async def test_legacy_errors(status, code, retry):
    respx.post(LEGACY_URL).mock(return_value=httpx.Response(status, json={
        "success": False, "error": {"code": code, "message": "x"}}))
    result = await _legacy_send()
    assert not result.success
    assert result.status_code == status
    assert result.retry is retry
    assert result.error == f"{code}: x"


@pytest.mark.asyncio
@respx.mock
async def test_legacy_timeout_retries(caplog):
    respx.post(LEGACY_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    result = await _legacy_send()
    assert result.retry is True and result.status_code == 0
    assert "timeout" in (result.error or "")
    assert any(r.getMessage() == "legacy_timeout" for r in caplog.records)
