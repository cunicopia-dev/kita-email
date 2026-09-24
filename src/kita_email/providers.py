"""The SEND stage: a small provider interface plus the two shipped providers.

    EmailProvider   anything with .name, .delivers and .send(msg) -> message_id
    SESProvider     AWS SES v2 (the default; boto3 imported lazily)
    OutboxProvider  dev sink: writes each email to disk (or stdout), never sends

`delivers` is the honesty flag: True means real mail leaves the building.
The Mailer only hands a message to a delivering provider when
ENVIRONMENT=prod. Outside prod it always uses the outbox, whatever provider
you passed in.

To add Postmark, Resend or anything else: write a class with the same three
members and register a factory with register_provider(). See README.
"""
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol

from .config import EmailConfig


@dataclass(frozen=True)
class OutboundEmail:
    from_address: str
    to: str
    subject: str
    html: str
    text: str
    idempotency_key: str
    template: str
    reply_to: Optional[str] = None
    tags: Dict[str, str] = field(default_factory=dict)

    def to_mime(self) -> EmailMessage:
        """Standard multipart/alternative message (text first, then HTML)."""
        m = EmailMessage()
        m["From"] = self.from_address
        m["To"] = self.to
        m["Subject"] = self.subject
        if self.reply_to:
            m["Reply-To"] = self.reply_to
        m["X-Kita-Idempotency-Key"] = self.idempotency_key
        m["X-Kita-Template"] = self.template
        m.set_content(self.text)
        m.add_alternative(self.html, subtype="html")
        return m


class EmailProvider(Protocol):
    name: str
    delivers: bool

    def send(self, msg: OutboundEmail) -> str:
        """Hand the message to the provider. Return the provider message id.
        Raise on failure; the Mailer records the error and re-raises."""
        ...


_TAG_SAFE = re.compile(r"[^A-Za-z0-9_-]")


class SESProvider:
    """AWS SES v2 SendEmail. One recipient per call, both bodies, UTF-8."""

    name = "ses"
    delivers = True

    def __init__(self, region: str = "us-east-1",
                 configuration_set: Optional[str] = None, client: Any = None):
        self.region = region
        self.configuration_set = configuration_set or None
        self._client = client

    @classmethod
    def from_config(cls, cfg: EmailConfig) -> "SESProvider":
        return cls(region=cfg.aws_region,
                   configuration_set=cfg.ses_configuration_set)

    @property
    def client(self):
        if self._client is None:
            import boto3  # lazy: only the prod send path needs AWS
            self._client = boto3.client("sesv2", region_name=self.region)
        return self._client

    def build_request(self, msg: OutboundEmail) -> Dict[str, Any]:
        req: Dict[str, Any] = {
            "FromEmailAddress": msg.from_address,
            "Destination": {"ToAddresses": [msg.to]},
            "Content": {"Simple": {
                "Subject": {"Data": msg.subject, "Charset": "UTF-8"},
                "Body": {
                    "Text": {"Data": msg.text, "Charset": "UTF-8"},
                    "Html": {"Data": msg.html, "Charset": "UTF-8"},
                },
            }},
            # SES tag values allow [A-Za-z0-9_-] only.
            "EmailTags": [{"Name": k, "Value": _TAG_SAFE.sub("_", v)[:256]}
                          for k, v in {"template": msg.template, **msg.tags}.items()],
        }
        if msg.reply_to:
            req["ReplyToAddresses"] = [msg.reply_to]
        if self.configuration_set:
            req["ConfigurationSetName"] = self.configuration_set
        return req

    def send(self, msg: OutboundEmail) -> str:
        resp = self.client.send_email(**self.build_request(msg))
        return resp["MessageId"]


_FILE_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class OutboxProvider:
    """Dev sink. Writes <outbox>/<utc-stamp>-<key>.eml plus a .html preview.

    outbox_dir "-" prints to stdout instead (handy on a cron box or in CI).
    """

    name = "outbox"
    delivers = False

    def __init__(self, outbox_dir: str = "./outbox", stream=None):
        self.outbox_dir = outbox_dir
        self.stream = stream or sys.stdout

    def send(self, msg: OutboundEmail) -> str:
        if self.outbox_dir == "-":
            print(f"----- kita-email outbox (not sent) -----\n"
                  f"{json.dumps({'to': msg.to, 'subject': msg.subject, 'template': msg.template, 'idempotency_key': msg.idempotency_key})}\n"
                  f"{msg.text}", file=self.stream)
            return f"outbox:stdout:{msg.idempotency_key}"

        out = Path(self.outbox_dir)
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        stem = f"{stamp}-{_FILE_SAFE.sub('_', msg.idempotency_key)[:80]}"
        eml = out / f"{stem}.eml"
        eml.write_bytes(bytes(msg.to_mime()))
        (out / f"{stem}.html").write_text(msg.html, encoding="utf-8")
        return f"outbox:{eml}"


# -- registry ---------------------------------------------------------------

ProviderFactory = Callable[[EmailConfig], EmailProvider]

_PROVIDERS: Dict[str, ProviderFactory] = {
    "ses": SESProvider.from_config,
}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Make KITA_EMAIL_PROVIDER=<name> build your provider."""
    _PROVIDERS[name] = factory


def build_provider(cfg: EmailConfig) -> EmailProvider:
    try:
        return _PROVIDERS[cfg.provider](cfg)
    except KeyError:
        raise ValueError(f"unknown KITA_EMAIL_PROVIDER {cfg.provider!r}; "
                         f"known: {sorted(_PROVIDERS)}") from None
