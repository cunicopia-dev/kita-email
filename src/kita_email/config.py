"""Configuration for kita-email. Everything comes from the environment.

Shapes only, never values. See .env.example.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

# Templates shipped inside the package. They are always on the search path, so
# a product's KITA_EMAIL_TEMPLATE_DIR only needs the templates it adds or
# overrides. Products copy from here; they never edit these in place.
PACKAGE_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_list(name: str) -> List[str]:
    return [v.strip() for v in _env(name).split(",") if v.strip()]


@dataclass
class EmailConfig:
    # dev|prod. Same switch as kita-digest: only "prod" reaches a real provider.
    environment: str = field(default_factory=lambda: _env("ENVIRONMENT", "dev"))

    # Sender identity (per product). Display name + address on a verified domain.
    from_address: str = field(
        default_factory=lambda: _env("KITA_EMAIL_FROM", "Example <noreply@example.com>"))
    reply_to: str = field(default_factory=lambda: _env("KITA_EMAIL_REPLY_TO"))

    # Brand values handed to every template as {{ brand.* }}.
    product_name: str = field(
        default_factory=lambda: _env("KITA_EMAIL_PRODUCT_NAME", "Example"))
    product_url: str = field(
        default_factory=lambda: _env("KITA_EMAIL_PRODUCT_URL", "https://example.com"))
    support_email: str = field(
        default_factory=lambda: _env("KITA_EMAIL_SUPPORT_EMAIL"))
    postal_address: str = field(
        default_factory=lambda: _env("KITA_EMAIL_POSTAL_ADDRESS"))

    # Provider. "ses" is the default; see providers.py to add another.
    provider: str = field(default_factory=lambda: _env("KITA_EMAIL_PROVIDER", "ses"))
    aws_region: str = field(default_factory=lambda: _env("AWS_REGION", "us-east-1"))
    ses_configuration_set: str = field(
        default_factory=lambda: _env("KITA_EMAIL_SES_CONFIGURATION_SET"))

    # Storage. Postgres in prod (required); memory is allowed outside prod.
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))
    db_schema: str = field(default_factory=lambda: _env("KITA_DB_SCHEMA", "app"))

    # The product's template dir (searched first), and the dev outbox.
    template_dir: str = field(default_factory=lambda: _env("KITA_EMAIL_TEMPLATE_DIR"))
    outbox_dir: str = field(
        default_factory=lambda: _env("KITA_EMAIL_OUTBOX_DIR", "./outbox"))

    # A claim older than this is treated as a crashed send and may be retried.
    claim_ttl_seconds: int = field(
        default_factory=lambda: int(_env("KITA_EMAIL_CLAIM_TTL_SECONDS", "300")))

    # SNS topics allowed to feed the bounce/complaint handler (HTTP path).
    sns_topic_arns: List[str] = field(
        default_factory=lambda: _env_list("KITA_EMAIL_SNS_TOPIC_ARNS"))

    @property
    def is_prod(self) -> bool:
        return self.environment.lower() == "prod"

    @property
    def brand(self) -> dict:
        return {
            "name": self.product_name,
            "url": self.product_url,
            "support_email": self.support_email,
            "postal_address": self.postal_address,
        }

    def validate(self) -> None:
        if self.is_prod and not self.database_url:
            raise ValueError("DATABASE_URL must be set in prod: the sent-log "
                             "is what makes sends idempotent")
        if "@" not in self.from_address:
            raise ValueError("KITA_EMAIL_FROM must contain an address")
        if self.is_prod and self.from_address.rstrip(">").endswith("@example.com"):
            raise ValueError("KITA_EMAIL_FROM is still the example address; "
                             "set the product's verified From address")
        if not self.db_schema.isidentifier():
            raise ValueError(f"KITA_DB_SCHEMA is not a bare identifier: "
                             f"{self.db_schema!r}")
