"""SNS transport for SES feedback: HTTP endpoint and Lambda trigger.

    SES --(bounce/complaint)--> SNS topic --> HTTPS endpoint  (handle_sns_http)
                                          +-> Lambda trigger (handle_sns_lambda_event)

Trust, HTTP path (the endpoint is public, so it proves everything):
1. TopicArn must be in KITA_EMAIL_SNS_TOPIC_ARNS. An empty allowlist rejects
   everything. Without the allowlist, anyone could point their own SNS topic
   at the endpoint, and SNS would sign their fake bounces for them.
2. The signature must verify against the AWS signing certificate, fetched
   only from https://sns.<region>.amazonaws.com/...pem.
3. SubscriptionConfirmation is confirmed by fetching SubscribeURL, again only
   on an sns.<region>.amazonaws.com host, and only for an allowed topic.

Trust, Lambda path: AWS invokes the function and IAM decides who may. The
signature is not re-checked; the topic allowlist still applies when set.

Signature checks need the `cryptography` package (extra: kita-email[sns]).
"""
import base64
import json
import logging
import re
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import urlparse

from .feedback import SuppressHook, handle_ses_notification
from .store import Store

logger = logging.getLogger("kita_email")

_SNS_HOST = re.compile(r"^sns\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$")

_NOTIFICATION_KEYS = ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type")
_SUBSCRIPTION_KEYS = ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token",
                      "TopicArn", "Type")

_cert_cache: Dict[str, bytes] = {}


class SNSVerificationError(Exception):
    """The message is not provably from an allowed SNS topic. Reject it (403)."""


def _is_sns_url(url: str) -> bool:
    u = urlparse(url or "")
    return u.scheme == "https" and bool(_SNS_HOST.match(u.hostname or ""))


def _http_get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 (host checked)
        return resp.read()


def string_to_sign(envelope: Dict[str, Any]) -> bytes:
    """The canonical string SNS signs (AWS docs, 'Verifying message signatures')."""
    keys = _NOTIFICATION_KEYS if envelope.get("Type") == "Notification" else _SUBSCRIPTION_KEYS
    parts = []
    for k in keys:
        if k in envelope and envelope[k] is not None:
            parts.append(f"{k}\n{envelope[k]}\n")
        elif k != "Subject":
            raise SNSVerificationError(f"missing field {k}")
    return "".join(parts).encode("utf-8")


def verify_signature(envelope: Dict[str, Any],
                     fetch_cert: Callable[[str], bytes] = _http_get) -> None:
    """Raise SNSVerificationError unless the envelope carries a valid SNS signature."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    cert_url = envelope.get("SigningCertURL") or envelope.get("SigningCertUrl") or ""
    if not _is_sns_url(cert_url) or not urlparse(cert_url).path.endswith(".pem"):
        raise SNSVerificationError(f"untrusted SigningCertURL: {cert_url!r}")
    version = str(envelope.get("SignatureVersion", ""))
    if version == "1":
        algo = hashes.SHA1()
    elif version == "2":
        algo = hashes.SHA256()
    else:
        raise SNSVerificationError(f"unsupported SignatureVersion {version!r}")

    pem = _cert_cache.get(cert_url)
    if pem is None:
        pem = fetch_cert(cert_url)
        _cert_cache[cert_url] = pem
    try:
        key = x509.load_pem_x509_certificate(pem).public_key()
        key.verify(base64.b64decode(envelope.get("Signature", "")),
                   string_to_sign(envelope), padding.PKCS1v15(), algo)
    except (InvalidSignature, ValueError, TypeError) as e:
        raise SNSVerificationError(f"bad signature: {e}") from None


def _check_topic(envelope: Dict[str, Any], allowed: List[str]) -> None:
    topic = envelope.get("TopicArn")
    if topic not in allowed:
        raise SNSVerificationError(f"topic not allowed: {topic!r}")


def handle_sns_http(body: Union[str, bytes, Dict[str, Any]], store: Store,
                    allowed_topics: List[str], *,
                    on_suppress: Optional[SuppressHook] = None,
                    verify: bool = True,
                    fetch_cert: Callable[[str], bytes] = _http_get,
                    http_get: Callable[[str], bytes] = _http_get) -> Dict[str, Any]:
    """Handle one SNS HTTP(S) POST body. Raises SNSVerificationError on any
    trust failure; the caller answers 403. Returns a small result dict."""
    try:
        envelope = body if isinstance(body, dict) else json.loads(body)
    except (ValueError, TypeError):
        raise SNSVerificationError("body is not JSON") from None

    _check_topic(envelope, allowed_topics)
    if verify:
        verify_signature(envelope, fetch_cert)

    kind = envelope.get("Type")
    if kind == "SubscriptionConfirmation":
        url = envelope.get("SubscribeURL", "")
        if not _is_sns_url(url):
            raise SNSVerificationError(f"untrusted SubscribeURL: {url!r}")
        http_get(url)
        logger.info("kita-email: confirmed SNS subscription to %s", envelope["TopicArn"])
        return {"type": kind, "action": "confirmed"}
    if kind == "Notification":
        return _notification(envelope.get("Message", ""), store, on_suppress)
    logger.info("kita-email: SNS %s for %s, ignored", kind, envelope.get("TopicArn"))
    return {"type": kind, "action": "ignored"}


def handle_sns_lambda_event(event: Dict[str, Any], store: Store, *,
                            allowed_topics: Optional[List[str]] = None,
                            on_suppress: Optional[SuppressHook] = None) -> Dict[str, Any]:
    """Lambda subscribed to the SNS topic. One result per record."""
    results = []
    for record in (event or {}).get("Records", []):
        sns = record.get("Sns") or {}
        if allowed_topics:
            _check_topic(sns, allowed_topics)
        results.append(_notification(sns.get("Message", ""), store, on_suppress))
    return {"records": len(results), "results": results}


def _notification(message: str, store: Store,
                  on_suppress: Optional[SuppressHook]) -> Dict[str, Any]:
    try:
        payload = json.loads(message)
    except (ValueError, TypeError):
        logger.warning("kita-email: SNS message is not JSON, ignored")
        return {"type": None, "action": "ignored"}
    if not isinstance(payload, dict):
        return {"type": None, "action": "ignored"}
    return handle_ses_notification(payload, store, on_suppress)
