from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class ParsedAddress:
    ds_id: str
    mailbox: str | None
    domain: str


#: Delivery targets of a lookup entry (``target``, shpd:docs/hosting.md §5.3).
TARGET_SHPD = "shpd"      # New Shipard, POST /api/v1/_mail/incoming
TARGET_LEGACY = "legacy"  # old Shipard, raw .eml to POST /papi/mailRouter
TARGETS = (TARGET_SHPD, TARGET_LEGACY)


@dataclass(frozen=True)
class DsConfig:
    ds_id: str
    api_url: str
    api_token: str
    target: str = TARGET_SHPD


@dataclass
class QueueItem:
    id: int
    state: str
    received_at: datetime
    sender_email: str
    recipient_email: str
    ds_id: str
    mailbox: str | None
    idempotency_key: str
    raw_eml: bytes
    attempt_count: int
    next_attempt_at: datetime | None
    last_error: str | None
    delivered_at: datetime | None
    delivered_message_id: str | None
    dead_letter_reason: str | None
    # Schema version 2 (#208 U11); None on rows written before the upgrade.
    message_id: str | None = None
    size: int | None = None
    postfix_queue_id: str | None = None
    picked_at: datetime | None = None
    content_pruned_at: datetime | None = None


@dataclass(frozen=True)
class Attempt:
    """One call of the data source API for a queue item (table ``attempts``)."""

    started_at: datetime
    finished_at: datetime
    outcome: str  # delivered | retry | dead_letter
    status_code: int | None = None
    error: str | None = None
    idempotent_replay: bool = False
    # Schema version 3 (#208 U49); None on rows written before the upgrade
    # and on attempts without an API call (worker restart).
    target: str | None = None


@dataclass
class Attachment:
    filename: str
    content_type: str
    content: bytes


@dataclass
class ParsedEmail:
    subject: str
    sender_email: str
    sender_name: str | None
    message_id: str | None
    in_reply_to: str | None
    references: str | None
    date: datetime | None
    body_plain: str | None
    body_html: str | None
    attachments: list[Attachment] = field(default_factory=list)
