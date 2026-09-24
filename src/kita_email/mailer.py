"""The front door: Mailer.send(template, to, data, idempotency_key).

Order of operations, and why:

    1. validate   one bare recipient address, a non-empty key
    2. render     template errors raise here, before any row is written
    3. claim      the sent-log row; a key already 'sent' returns 'duplicate'
    4. suppress   a suppressed address is skipped, logged, and recorded
    5. send       prod -> the configured provider; anything else -> the outbox
    6. finish     'sent' with the provider message id, or 'failed' + re-raise

Delivery is at-least-once in one narrow window: the provider accepted the
message but the process died before step 6. After KITA_EMAIL_CLAIM_TTL_SECONDS
a retry re-sends. No provider (SES, Postmark, Resend) offers a dedup key we
could lean on, so this is the floor. Every other retry is a no-op.
"""
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

from .config import EmailConfig
from .providers import EmailProvider, OutboundEmail, OutboxProvider, build_provider
from .render import RenderedEmail, Renderer
from .store import MemoryStore, PostgresStore, Store, normalize_address

logger = logging.getLogger("kita_email")

_ADDRESS = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+$")


class SendError(RuntimeError):
    """The provider refused or failed. The row is 'failed'; retry with the same key."""


class IdempotencyConflict(ValueError):
    """The key was already used for a different template or recipient."""


@dataclass(frozen=True)
class SendResult:
    # sent       handed to the provider now (delivered=False means the dev outbox)
    # duplicate  this key was already sent; nothing sent now
    # in_flight  another worker holds a fresh claim on this key; nothing sent now
    # suppressed the address is on the suppression list; nothing sent
    status: str
    idempotency_key: str
    to: str
    template: str
    provider: Optional[str] = None
    message_id: Optional[str] = None
    delivered: bool = False
    detail: Optional[str] = None

    @property
    def ok(self) -> bool:
        """True when the caller has nothing left to do for this key."""
        return self.status in ("sent", "duplicate", "suppressed")


def validate_address(address: str) -> str:
    addr = (address or "").strip()
    if not _ADDRESS.match(addr):
        raise ValueError(f"not a single bare email address: {address!r}")
    return addr


class Mailer:
    def __init__(self, config: EmailConfig, store: Store,
                 provider: Optional[EmailProvider] = None,
                 renderer: Optional[Renderer] = None):
        self.config = config
        self.store = store
        self.provider = provider if provider is not None else build_provider(config)
        self.outbox = OutboxProvider(config.outbox_dir)
        self.renderer = renderer or Renderer(config.template_dir, config.brand)

    @classmethod
    def from_env(cls, provider: Optional[EmailProvider] = None) -> "Mailer":
        """Build from environment variables (see .env.example).

        Prod requires DATABASE_URL. Outside prod, no DATABASE_URL means an
        in-memory sent-log: fine for a laptop, useless across processes.
        """
        cfg = EmailConfig()
        cfg.validate()
        if cfg.database_url:
            store: Store = PostgresStore(cfg.database_url, cfg.db_schema)
        else:
            logger.warning("kita-email: no DATABASE_URL, using an in-memory "
                           "sent-log (dev only)")
            store = MemoryStore()
        return cls(cfg, store, provider=provider)

    @property
    def active_provider(self) -> EmailProvider:
        """Dev never sends: outside prod this is always the outbox."""
        return self.provider if self.config.is_prod else self.outbox

    def render(self, template: str, data: Dict[str, Any], to: str = "") -> RenderedEmail:
        return self.renderer.render(template, data, to)

    def send(self, template: str, to: str, data: Dict[str, Any],
             idempotency_key: str) -> SendResult:
        address = validate_address(to)
        norm = normalize_address(address)
        key = (idempotency_key or "").strip()
        if not key or len(key) > 255:
            raise ValueError("idempotency_key must be 1-255 characters")

        rendered = self.renderer.render(template, data or {}, address)

        claimed, rec = self.store.claim(key, template, norm,
                                        self.config.claim_ttl_seconds)
        if not claimed:
            if rec.template != template or rec.to_address != norm:
                raise IdempotencyConflict(
                    f"key {key!r} was used for {rec.template} -> {rec.to_address}")
            status = "in_flight" if rec.status == "sending" else "duplicate"
            logger.info("kita-email: %s key=%s (status=%s), not sending",
                        status, key, rec.status)
            return SendResult(status, key, address, template,
                              provider=rec.provider,
                              message_id=rec.provider_message_id,
                              detail=rec.status)

        sup = self.store.get_suppression(norm)
        if sup:
            why = f"{sup['reason']}: {sup.get('detail') or 'no detail'}"
            self.store.finish(key, "suppressed", error=why)
            logger.warning("kita-email: skipped suppressed address %s "
                           "(template=%s key=%s, %s)", norm, template, key, why)
            return SendResult("suppressed", key, address, template, detail=why)

        provider = self.active_provider
        msg = OutboundEmail(
            from_address=self.config.from_address, to=address,
            subject=rendered.subject, html=rendered.html, text=rendered.text,
            idempotency_key=key, template=template,
            reply_to=self.config.reply_to or None,
        )
        try:
            message_id = provider.send(msg)
        except Exception as e:
            self.store.finish(key, "failed", provider=provider.name,
                              subject=rendered.subject, error=str(e)[:2000])
            logger.error("kita-email: send failed key=%s via %s: %s",
                         key, provider.name, e)
            raise SendError(f"{provider.name} send failed for key {key!r}: {e}") from e

        self.store.finish(key, "sent", provider=provider.name,
                          message_id=message_id, subject=rendered.subject)
        logger.info("kita-email: sent key=%s template=%s via %s id=%s",
                    key, template, provider.name, message_id)
        return SendResult("sent", key, address, template, provider=provider.name,
                          message_id=message_id, delivered=provider.delivers)


_default: Optional[Mailer] = None


def send(template: str, to: str, data: Dict[str, Any],
         idempotency_key: str) -> SendResult:
    """Module-level convenience: a Mailer built once from the environment."""
    global _default
    if _default is None:
        _default = Mailer.from_env()
    return _default.send(template, to, data, idempotency_key)
