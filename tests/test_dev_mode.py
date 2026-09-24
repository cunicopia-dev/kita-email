"""Dev never sends: outside ENVIRONMENT=prod every email goes to the outbox."""
import email
import json

import pytest

from conftest import MAGIC, RECEIPT, make_config
from kita_email import EmailConfig, Mailer, MemoryStore, SESProvider


@pytest.mark.parametrize("env", ["dev", "staging", "test", "production", ""])
def test_non_prod_never_calls_the_provider(tmp_path, fake_ses, env):
    cfg = make_config(tmp_path, env)
    mailer = Mailer(cfg, MemoryStore(), provider=SESProvider(client=fake_ses))
    res = mailer.send("magic_link", "ada@example.com", MAGIC, "ml:dev")

    assert fake_ses.calls == []
    assert (res.status, res.provider, res.delivered) == ("sent", "outbox", False)
    assert res.message_id.startswith("outbox:")


def test_outbox_holds_a_readable_multipart_email(tmp_path, fake_ses):
    mailer = Mailer(make_config(tmp_path, "dev"), MemoryStore(),
                    provider=SESProvider(client=fake_ses))
    mailer.send("receipt", "ada@example.com", RECEIPT, "receipt:in_9")

    emls = list((tmp_path / "outbox").glob("*.eml"))
    htmls = list((tmp_path / "outbox").glob("*.html"))
    assert len(emls) == 1 and len(htmls) == 1
    msg = email.message_from_bytes(emls[0].read_bytes())
    assert msg["To"] == "ada@example.com" and msg["Subject"] == "Acme receipt #1001"
    assert msg["X-Kita-Idempotency-Key"] == "receipt:in_9"
    types = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in types and "text/html" in types


def test_dev_keeps_idempotency(tmp_path):
    mailer = Mailer(make_config(tmp_path, "dev"), MemoryStore())
    mailer.send("magic_link", "ada@example.com", MAGIC, "ml:dup")
    assert mailer.send("magic_link", "ada@example.com", MAGIC, "ml:dup").status == "duplicate"
    assert len(list((tmp_path / "outbox").glob("*.eml"))) == 1


def test_outbox_to_stdout(tmp_path, capsys):
    mailer = Mailer(make_config(tmp_path, "dev", outbox_dir="-"), MemoryStore())
    mailer.send("alert", "ada@example.com", {"title": "Hi", "message": "Body"}, "a:1")
    out = capsys.readouterr().out
    assert "not sent" in out and '"subject": "Hi"' in out and "Body" in out
    assert not (tmp_path / "outbox").exists()


def test_prod_sends_through_ses_with_the_full_request(prod_mailer, fake_ses):
    prod_mailer.send("magic_link", "ada@example.com", MAGIC, "ml:prod")
    [req] = fake_ses.calls
    assert req["FromEmailAddress"] == "Acme <noreply@acme.example>"
    assert req["Destination"] == {"ToAddresses": ["ada@example.com"]}
    assert req["ReplyToAddresses"] == ["support@acme.example"]
    assert req["ConfigurationSetName"] == "acme-transactional"
    body = req["Content"]["Simple"]["Body"]
    assert "token=t1" in body["Text"]["Data"] and "<!doctype html>" in body["Html"]["Data"]
    assert req["EmailTags"] == [{"Name": "template", "Value": "magic_link"}]


def test_environment_defaults_to_dev(monkeypatch):
    assert EmailConfig().is_prod is False
    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert EmailConfig().is_prod is True


def test_from_env_in_dev_needs_no_database_or_aws(monkeypatch, tmp_path):
    monkeypatch.setenv("KITA_EMAIL_OUTBOX_DIR", str(tmp_path / "ob"))
    mailer = Mailer.from_env()
    assert isinstance(mailer.store, MemoryStore)
    assert mailer.active_provider.name == "outbox"
    assert mailer.send("magic_link", "a@b.co", MAGIC, "k").delivered is False


def test_from_env_in_prod_requires_a_database(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("KITA_EMAIL_FROM", "Acme <noreply@acme.example>")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Mailer.from_env()


def test_prod_refuses_the_example_from_address(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db")
    with pytest.raises(ValueError, match="example address"):
        Mailer.from_env()


def test_env_example_is_shell_sourceable(tmp_path):
    import subprocess
    from pathlib import Path
    env_file = Path(__file__).resolve().parent.parent / ".env.example"
    out = subprocess.run(["bash", "-c", f"set -a; . {env_file}; printf %s \"$KITA_EMAIL_FROM\""],
                         capture_output=True, text=True, check=True, cwd=tmp_path)
    assert out.stdout == "Acme <noreply@acme.example>"


def test_cli_send_in_dev_prints_result(monkeypatch, tmp_path, capsys):
    from kita_email.__main__ import main
    monkeypatch.setenv("KITA_EMAIL_OUTBOX_DIR", str(tmp_path / "ob"))
    rc = main(["send", "alert", "a@b.co", "--key", "cli:1",
               "--data", json.dumps({"title": "T", "message": "M"})])
    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and result["status"] == "sent" and result["delivered"] is False
