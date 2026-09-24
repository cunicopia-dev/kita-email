"""Suppression: bounces and complaints stop future sends; skips are logged."""
import json
import logging

from conftest import MAGIC, RECEIPT
from kita_email import handle_ses_notification, handle_sns_lambda_event

TOPIC = "arn:aws:sns:us-east-1:123456789012:acme-ses-feedback"


def bounce(addr, btype="Permanent", subtype="General", mid="ses-0001", shape="notificationType"):
    return {shape: "Bounce", "mail": {"messageId": mid},
            "bounce": {"bounceType": btype, "bounceSubType": subtype,
                       "bouncedRecipients": [{"emailAddress": addr,
                                              "diagnosticCode": "smtp; 550 5.1.1 unknown"}]}}


def complaint(addr, mid="ses-0001"):
    return {"notificationType": "Complaint", "mail": {"messageId": mid},
            "complaint": {"complaintFeedbackType": "abuse",
                          "complainedRecipients": [{"emailAddress": addr}]}}


def test_send_to_suppressed_address_is_skipped_and_logged(prod_mailer, fake_ses, caplog):
    prod_mailer.store.suppress("gone@example.com", "bounce", "Permanent/General")
    with caplog.at_level(logging.WARNING, logger="kita_email"):
        res = prod_mailer.send("receipt", "Gone@Example.com", RECEIPT, "r:1")

    assert fake_ses.calls == []
    assert res.status == "suppressed" and res.ok and "bounce" in res.detail
    rec = prod_mailer.store.get_send("r:1")
    assert rec.status == "suppressed" and "Permanent/General" in rec.error
    assert "skipped suppressed address gone@example.com" in caplog.text


def test_unsuppressed_address_can_be_retried_with_same_key(prod_mailer, fake_ses):
    prod_mailer.store.suppress("ada@example.com", "manual")
    assert prod_mailer.send("receipt", "ada@example.com", RECEIPT, "r:2").status == "suppressed"
    assert prod_mailer.store.unsuppress("ADA@example.com") is True
    assert prod_mailer.send("receipt", "ada@example.com", RECEIPT, "r:2").status == "sent"
    assert len(fake_ses.calls) == 1


def test_permanent_bounce_suppresses_and_stamps_the_send(prod_mailer, fake_ses):
    prod_mailer.send("magic_link", "gone@example.com", MAGIC, "ml:1")  # ses-0001
    out = handle_ses_notification(bounce("Gone@Example.com"), prod_mailer.store)

    assert out == {"type": "Bounce", "message_id": "ses-0001",
                   "suppressed": ["gone@example.com"], "action": "suppressed"}
    sup = prod_mailer.store.get_suppression("gone@example.com")
    assert sup["reason"] == "bounce" and "550 5.1.1" in sup["detail"]
    assert prod_mailer.store.get_send("ml:1").feedback == "bounce"
    assert prod_mailer.send("magic_link", "gone@example.com", MAGIC, "ml:2").status == "suppressed"
    assert len(fake_ses.calls) == 1


def test_transient_bounce_does_not_suppress(prod_mailer):
    out = handle_ses_notification(bounce("full@example.com", "Transient", "MailboxFull"),
                                  prod_mailer.store)
    assert out["action"] == "logged" and out["suppressed"] == []
    assert prod_mailer.store.get_suppression("full@example.com") is None


def test_configuration_set_event_shape_is_understood(prod_mailer):
    out = handle_ses_notification(bounce("x@example.com", shape="eventType"), prod_mailer.store)
    assert out["suppressed"] == ["x@example.com"]


def test_complaint_suppresses_and_outranks_bounce(prod_mailer):
    store = prod_mailer.store
    handle_ses_notification(bounce("ada@example.com"), store)
    handle_ses_notification(complaint("ada@example.com"), store)
    handle_ses_notification(bounce("ada@example.com"), store)
    sup = store.get_suppression("ada@example.com")
    assert sup["reason"] == "complaint" and sup["event_count"] == 3


def test_other_event_types_are_ignored(prod_mailer):
    out = handle_ses_notification({"notificationType": "Delivery", "mail": {}}, prod_mailer.store)
    assert out["action"] == "ignored" and prod_mailer.store.suppressions == {}


def test_on_suppress_hook_runs_and_its_failure_is_contained(prod_mailer):
    seen = []
    handle_ses_notification(complaint("a@example.com"), prod_mailer.store,
                            on_suppress=lambda *a: seen.append(a))
    assert seen == [("a@example.com", "complaint", "abuse")]

    def boom(*a):
        raise RuntimeError("list db down")
    out = handle_ses_notification(complaint("b@example.com"), prod_mailer.store, on_suppress=boom)
    assert out["suppressed"] == ["b@example.com"]


def test_lambda_sns_trigger_path(prod_mailer):
    event = {"Records": [
        {"Sns": {"TopicArn": TOPIC, "Message": json.dumps(bounce("l1@example.com"))}},
        {"Sns": {"TopicArn": TOPIC, "Message": json.dumps(complaint("l2@example.com"))}},
        {"Sns": {"TopicArn": TOPIC, "Message": "not json"}},
    ]}
    out = handle_sns_lambda_event(event, prod_mailer.store, allowed_topics=[TOPIC])
    assert out["records"] == 3
    assert prod_mailer.store.get_suppression("l1@example.com")["reason"] == "bounce"
    assert prod_mailer.store.get_suppression("l2@example.com")["reason"] == "complaint"
