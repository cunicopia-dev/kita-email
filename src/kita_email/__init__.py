"""kita-email: transactional email for micro-SaaS.

    send(template, to, data, idempotency_key)

Render once (subject, HTML, text), claim the idempotency key, skip suppressed
addresses, send through SES in prod, write to the outbox everywhere else.
"""

__version__ = "0.1.0"

from .config import EmailConfig
from .feedback import handle_ses_notification
from .mailer import IdempotencyConflict, Mailer, SendError, SendResult, send
from .providers import (EmailProvider, OutboundEmail, OutboxProvider,
                        SESProvider, build_provider, register_provider)
from .render import RenderedEmail, Renderer, TemplateError
from .sns import SNSVerificationError, handle_sns_http, handle_sns_lambda_event
from .store import MemoryStore, PostgresStore, SendRecord, Store

__all__ = [
    "EmailConfig", "EmailProvider", "IdempotencyConflict", "Mailer",
    "MemoryStore", "OutboundEmail", "OutboxProvider", "PostgresStore",
    "RenderedEmail", "Renderer", "SESProvider", "SNSVerificationError",
    "SendError", "SendRecord", "SendResult", "Store", "TemplateError",
    "build_provider", "handle_ses_notification", "handle_sns_http",
    "handle_sns_lambda_event", "register_provider", "send", "__version__",
]
