"""Shared fixtures. No test talks to AWS or sends email.

SES is a fake boto3 client that records calls. Postgres tests run only when
KITA_EMAIL_TEST_DATABASE_URL points at a throwaway database.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kita_email import EmailConfig, Mailer, MemoryStore, SESProvider  # noqa: E402

_ENV_PREFIXES = ("KITA_EMAIL_", "KITA_DB_", "ENVIRONMENT", "DATABASE_URL", "AWS_")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Tests never inherit the developer's email settings or AWS credentials."""
    for k in list(os.environ):
        if k.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(k, raising=False)


class FakeSES:
    """Stands in for boto3.client('sesv2'). Records every send_email call."""

    def __init__(self, fail_with: Exception | None = None):
        self.calls = []
        self.fail_with = fail_with

    def send_email(self, **kwargs):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(kwargs)
        return {"MessageId": f"ses-{len(self.calls):04d}"}


@pytest.fixture
def fake_ses():
    return FakeSES()


def make_config(tmp_path, environment="prod", **kw) -> EmailConfig:
    base = dict(environment=environment,
                from_address="Acme <noreply@acme.example>",
                reply_to="support@acme.example",
                product_name="Acme", product_url="https://acme.example",
                support_email="support@acme.example", postal_address="",
                provider="ses", aws_region="us-east-1",
                ses_configuration_set="acme-transactional",
                database_url="", db_schema="app", template_dir="",
                outbox_dir=str(tmp_path / "outbox"), claim_ttl_seconds=300,
                sns_topic_arns=["arn:aws:sns:us-east-1:123456789012:acme-ses-feedback"])
    base.update(kw)
    return EmailConfig(**base)


@pytest.fixture
def prod_mailer(tmp_path, fake_ses):
    cfg = make_config(tmp_path, "prod")
    return Mailer(cfg, MemoryStore(), provider=SESProvider(client=fake_ses,
                  configuration_set=cfg.ses_configuration_set))


MAGIC = {"login_url": "https://acme.example/auth?token=t1&x=1", "expires_minutes": 15}
RECEIPT = {"receipt_number": "1001", "date": "2026-09-24", "currency": "USD",
           "items": [{"description": "Pro plan", "amount": "$19.00"},
                     {"description": "Extra seat", "amount": "$5.00"}],
           "total": "$24.00"}
