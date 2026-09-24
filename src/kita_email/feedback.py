"""Bounces and complaints: SES notification -> suppression list.

Accepts both SES feedback shapes:
- identity notifications   {"notificationType": "Bounce", ...}
- configuration-set events {"eventType": "Bounce", ...}

Rules:
- Permanent bounce  -> suppress each bounced recipient (reason "bounce").
- Transient bounce  -> log only. Mailbox full, auto-reply, throttling: SES
                       already retried; the next send may work.
- Complaint         -> suppress each complained recipient (reason "complaint").
- Anything else (Delivery, Send, Open...) -> acknowledged and ignored.

The matching sent-log row (by provider message id) gets feedback stamped on
it, so "did the receipt reach them" has an answer.

on_suppress(address, reason, detail) is an optional hook, e.g. to stamp
kita-db's kita_email_subscribers.bounce_time. Hook failures are logged and
never fail the handler: SNS would retry and re-suppress for nothing.
"""
import logging
from email.utils import parseaddr
from typing import Any, Callable, Dict, List, Optional

from .store import Store, normalize_address

logger = logging.getLogger("kita_email")

SuppressHook = Callable[[str, str, Optional[str]], None]


def _addresses(recipients: List[Dict[str, Any]]) -> List[str]:
    out = []
    for r in recipients or []:
        addr = parseaddr(r.get("emailAddress", ""))[1]
        if "@" in addr:
            out.append(normalize_address(addr))
    return out


def handle_ses_notification(notification: Dict[str, Any], store: Store,
                            on_suppress: Optional[SuppressHook] = None) -> Dict[str, Any]:
    kind = notification.get("notificationType") or notification.get("eventType")
    message_id = (notification.get("mail") or {}).get("messageId")
    result: Dict[str, Any] = {"type": kind, "message_id": message_id,
                              "suppressed": [], "action": "ignored"}

    if kind == "Bounce":
        b = notification.get("bounce") or {}
        btype, subtype = b.get("bounceType"), b.get("bounceSubType")
        recipients = b.get("bouncedRecipients") or []
        if btype != "Permanent":
            logger.info("kita-email: %s bounce (%s) for %s, not suppressing",
                        btype, subtype, _addresses(recipients))
            result["action"] = "logged"
            return result
        for r in recipients:
            detail = f"Permanent/{subtype}"
            if r.get("diagnosticCode"):
                detail += f": {r['diagnosticCode']}"
            _suppress(store, r, "bounce", detail[:1000], message_id, on_suppress, result)
        store.record_feedback(message_id, "bounce")
        result["action"] = "suppressed"

    elif kind == "Complaint":
        c = notification.get("complaint") or {}
        detail = c.get("complaintFeedbackType") or "complaint"
        for r in c.get("complainedRecipients") or []:
            _suppress(store, r, "complaint", detail, message_id, on_suppress, result)
        store.record_feedback(message_id, "complaint")
        result["action"] = "suppressed"

    return result


def _suppress(store, recipient, reason, detail, message_id, hook, result):
    addr = parseaddr(recipient.get("emailAddress", ""))[1]
    if "@" not in addr:
        return
    addr = normalize_address(addr)
    store.suppress(addr, reason, detail, message_id)
    result["suppressed"].append(addr)
    logger.warning("kita-email: suppressed %s (%s: %s)", addr, reason, detail)
    if hook is not None:
        try:
            hook(addr, reason, detail)
        except Exception as e:  # never fail the handler over a hook
            logger.error("kita-email: on_suppress hook failed for %s: %s", addr, e)
