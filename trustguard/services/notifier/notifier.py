"""Member outreach: the "Was this you?" message and its delivery.

TrustGuard never stores member phone numbers or email addresses. A notifier is given
the institution's member id and the message; the institution's own alert provider (or
Twilio / SendGrid configured with the institution's contact data) resolves the
destination. Where to plug real providers in:

  SimulatedSmsNotifier   -> TwilioSmsNotifier: client.messages.create(to=lookup(member_id), body=...)
  SimulatedEmailNotifier -> SendGridEmailNotifier: mail.send(...) using the institution's template
  SimulatedPushNotifier  -> the institution's mobile banking push service

Inbound replies arrive at POST /v1/outreach/replies (signed, like every ingestion call),
which is what an SMS provider's webhook would call.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import orjson


class MemberNotifier(Protocol):
    channel: str
    provider: str

    def send(self, tenant_id: str, member_id: str, message: str) -> str:
        """Deliver and return the provider's message reference."""


class _SimulatedNotifier:
    channel = "sms"
    provider = "simulated"

    def __init__(self, outbox_dir: str | Path = "var/outbox"):
        self.dir = Path(outbox_dir)
        self._lock = threading.Lock()

    def send(self, tenant_id: str, member_id: str, message: str) -> str:
        ref = f"sim-{self.channel}-{uuid.uuid4().hex[:16]}"
        rec = {"ref": ref, "channel": self.channel, "tenant_id": tenant_id, "member_id": member_id,
               "message": message, "sent_at": datetime.now(timezone.utc).isoformat()}
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.dir / f"{tenant_id}.jsonl", "ab") as fh:
            fh.write(orjson.dumps(rec) + b"\n")
        return ref


class SimulatedSmsNotifier(_SimulatedNotifier):
    channel = "sms"
    provider = "simulated-sms"


class SimulatedEmailNotifier(_SimulatedNotifier):
    channel = "email"
    provider = "simulated-email"


class SimulatedPushNotifier(_SimulatedNotifier):
    channel = "push"
    provider = "simulated-push"


def make_notifier(channel: str, outbox_dir: str | Path = "var/outbox") -> MemberNotifier:
    return {"sms": SimulatedSmsNotifier, "email": SimulatedEmailNotifier,
            "push": SimulatedPushNotifier}[channel](outbox_dir)


def parse_reply(text: str) -> str | None:
    """YES / NO, forgiving of case, punctuation and common variants. Anything else: None."""
    t = "".join(ch for ch in (text or "").strip().lower() if ch.isalpha() or ch.isspace()).strip()
    first = t.split()[0] if t else ""
    if first in ("yes", "y", "yeah", "yep", "si", "sí"):
        return "yes"
    if first in ("no", "n", "nope", "not"):
        return "no"
    return None
