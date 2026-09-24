"""The FastAPI and Lambda examples run end to end in dev, with no AWS."""
import base64
import importlib.util
import json
from pathlib import Path

import pytest

from conftest import MAGIC

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
TOPIC = "arn:aws:sns:us-east-1:123456789012:acme-ses-feedback"


def load(name):
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def dev_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("KITA_EMAIL_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("KITA_EMAIL_SNS_TOPIC_ARNS", TOPIC)
    return tmp_path / "outbox"


def test_lambda_send_handler_direct_and_sqs(dev_env):
    lf = load("lambda_function")
    job = {"template": "magic_link", "to": "ada@example.com", "data": MAGIC,
           "idempotency_key": "ml:lambda"}
    out = json.loads(lf.send_handler(job, None)["body"])
    assert out["results"][0]["status"] == "sent"

    sqs = {"Records": [{"body": json.dumps(job)}, {"body": json.dumps({**job, "idempotency_key": "ml:other"})}]}
    statuses = [r["status"] for r in json.loads(lf.send_handler(sqs, None)["body"])["results"]]
    assert statuses == ["duplicate", "sent"]
    assert len(list(dev_env.glob("*.eml"))) == 2


def test_lambda_send_handler_raises_on_in_flight(dev_env):
    lf = load("lambda_function")
    mailer = lf._get_mailer()
    mailer.store.claim("busy", "magic_link", "ada@example.com", 300)
    with pytest.raises(RuntimeError, match="in flight"):
        lf.send_handler({"template": "magic_link", "to": "ada@example.com",
                         "data": MAGIC, "idempotency_key": "busy"}, None)


def test_lambda_feedback_handler(dev_env):
    lf = load("lambda_function")
    msg = {"notificationType": "Complaint", "mail": {"messageId": "x"},
           "complaint": {"complainedRecipients": [{"emailAddress": "c@example.com"}]}}
    lf.feedback_handler({"Records": [{"Sns": {"TopicArn": TOPIC, "Message": json.dumps(msg)}}]}, None)
    assert lf._get_mailer().store.get_suppression("c@example.com")["reason"] == "complaint"


def test_fastapi_magic_link_and_webhook(dev_env):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    app_mod = load("fastapi_app")
    client = TestClient(app_mod.app)

    r = client.post("/auth/magic-link", json={"email": "ada@example.com"})
    assert r.status_code == 200 and r.json() == {"success": True}
    assert len(list(dev_env.glob("*.eml"))) == 1
    assert client.post("/auth/magic-link", json={"email": "nope"}).status_code == 400

    # Unsigned or foreign-topic posts are refused.
    fake = {"Type": "Notification", "TopicArn": TOPIC, "Message": "{}", "MessageId": "1",
            "Timestamp": "t", "SignatureVersion": "1", "Signature": base64.b64encode(b"x").decode(),
            "SigningCertURL": "https://evil.com/c.pem"}
    assert client.post("/webhooks/ses", content=json.dumps(fake)).status_code == 403
    fake["TopicArn"] = "arn:aws:sns:us-east-1:999:other"
    assert client.post("/webhooks/ses", content=json.dumps(fake)).status_code == 403
    assert app_mod.mailer.store.suppressions == {}
