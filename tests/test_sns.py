"""SNS HTTP path: topic allowlist + signature verification, fail closed.

A throwaway RSA key and self-signed cert stand in for the AWS signing cert;
fetch_cert returns it, so nothing touches the network.
"""
import base64
import datetime
import json

import pytest

cryptography = pytest.importorskip("cryptography")
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from kita_email import MemoryStore, SNSVerificationError, handle_sns_http  # noqa: E402
from kita_email.sns import _cert_cache, string_to_sign  # noqa: E402

TOPIC = "arn:aws:sns:us-east-1:123456789012:acme-ses-feedback"
CERT_URL = "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem"


@pytest.fixture(scope="module")
def signer():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.amazonaws.com")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return key, cert.public_bytes(serialization.Encoding.PEM)


@pytest.fixture(autouse=True)
def no_cert_cache():
    _cert_cache.clear()
    yield
    _cert_cache.clear()


def signed(key, envelope, version="1"):
    env = {"SignatureVersion": version, "SigningCertURL": CERT_URL, **envelope}
    algo = hashes.SHA1() if version == "1" else hashes.SHA256()
    env["Signature"] = base64.b64encode(
        key.sign(string_to_sign(env), padding.PKCS1v15(), algo)).decode()
    return env


def notification(message: dict, **over):
    return {"Type": "Notification", "MessageId": "m-1", "TopicArn": TOPIC,
            "Message": json.dumps(message), "Timestamp": "2026-09-24T12:00:00.000Z",
            **over}


BOUNCE = {"notificationType": "Bounce", "mail": {"messageId": "ses-1"},
          "bounce": {"bounceType": "Permanent", "bounceSubType": "General",
                     "bouncedRecipients": [{"emailAddress": "gone@example.com"}]}}


def call(body, store=None, allowed=(TOPIC,), pem=None, **kw):
    return handle_sns_http(json.dumps(body) if isinstance(body, dict) else body,
                           store or MemoryStore(), list(allowed),
                           fetch_cert=lambda url: pem, **kw)


@pytest.mark.parametrize("version", ["1", "2"])
def test_valid_signed_bounce_suppresses(signer, version):
    key, pem = signer
    store = MemoryStore()
    out = call(signed(key, notification(BOUNCE), version), store, pem=pem)
    assert out["suppressed"] == ["gone@example.com"]
    assert store.get_suppression("gone@example.com")["reason"] == "bounce"


def test_subject_field_is_part_of_the_signature(signer):
    key, pem = signer
    env = signed(key, notification(BOUNCE, Subject="Amazon SES Email Event Notification"))
    assert call(env, pem=pem)["action"] == "suppressed"
    env["Subject"] = "changed"
    with pytest.raises(SNSVerificationError):
        call(env, pem=pem)


def test_tampered_message_is_rejected(signer):
    key, pem = signer
    env = signed(key, notification(BOUNCE))
    env["Message"] = env["Message"].replace("gone@example.com", "victim@example.com")
    store = MemoryStore()
    with pytest.raises(SNSVerificationError, match="bad signature"):
        call(env, store, pem=pem)
    assert store.suppressions == {}


def test_wrong_key_is_rejected(signer):
    _, pem = signer
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(SNSVerificationError):
        call(signed(other, notification(BOUNCE)), pem=pem)


@pytest.mark.parametrize("url", [
    "http://sns.us-east-1.amazonaws.com/cert.pem",          # not https
    "https://sns.us-east-1.amazonaws.com.evil.com/c.pem",   # look-alike host
    "https://evil.com/sns.us-east-1.amazonaws.com/c.pem",
    "https://sns.us-east-1.amazonaws.com/cert.txt",         # not a pem
])
def test_untrusted_cert_url_is_rejected_before_any_fetch(signer, url):
    key, _ = signer
    env = signed(key, notification(BOUNCE))
    env["SigningCertURL"] = url
    fetched = []
    with pytest.raises(SNSVerificationError, match="SigningCertURL"):
        handle_sns_http(json.dumps(env), MemoryStore(), [TOPIC],
                        fetch_cert=lambda u: fetched.append(u))
    assert fetched == []


def test_topic_not_in_allowlist_is_rejected(signer):
    key, pem = signer
    env = signed(key, notification(BOUNCE, TopicArn="arn:aws:sns:us-east-1:999:attacker"))
    with pytest.raises(SNSVerificationError, match="topic not allowed"):
        call(env, pem=pem)


def test_empty_allowlist_rejects_everything(signer):
    key, pem = signer
    with pytest.raises(SNSVerificationError, match="topic not allowed"):
        call(signed(key, notification(BOUNCE)), allowed=(), pem=pem)


def test_unknown_signature_version_rejected(signer):
    key, pem = signer
    env = signed(key, notification(BOUNCE))
    env["SignatureVersion"] = "3"
    with pytest.raises(SNSVerificationError, match="SignatureVersion"):
        call(env, pem=pem)


def test_non_json_body_rejected():
    with pytest.raises(SNSVerificationError, match="not JSON"):
        call("<html>", pem=b"")


def subscription(url="https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=t"):
    return {"Type": "SubscriptionConfirmation", "MessageId": "m-2", "Token": "t",
            "TopicArn": TOPIC, "Message": "You have chosen to subscribe...",
            "SubscribeURL": url, "Timestamp": "2026-09-24T12:00:00.000Z"}


def test_subscription_confirmation_fetches_subscribe_url(signer):
    key, pem = signer
    got = []
    out = call(signed(key, subscription()), pem=pem, http_get=got.append)
    assert out == {"type": "SubscriptionConfirmation", "action": "confirmed"}
    assert got == ["https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=t"]


def test_subscription_to_foreign_host_is_not_fetched(signer):
    key, pem = signer
    got = []
    with pytest.raises(SNSVerificationError, match="SubscribeURL"):
        call(signed(key, subscription("https://evil.com/confirm")), pem=pem, http_get=got.append)
    assert got == []
