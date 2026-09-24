"""Idempotency: the same key never sends twice."""
import threading
from datetime import timedelta

import pytest

from conftest import MAGIC, RECEIPT, FakeSES, make_config
from kita_email import (IdempotencyConflict, Mailer, MemoryStore, SendError,
                        SESProvider, TemplateError)


def test_same_key_twice_sends_once(prod_mailer, fake_ses):
    first = prod_mailer.send("receipt", "ada@example.com", RECEIPT, "receipt:in_1")
    second = prod_mailer.send("receipt", "ada@example.com", RECEIPT, "receipt:in_1")

    assert len(fake_ses.calls) == 1
    assert (first.status, first.delivered, first.message_id) == ("sent", True, "ses-0001")
    assert (second.status, second.message_id, second.detail) == ("duplicate", "ses-0001", "sent")
    assert second.ok


def test_different_keys_both_send(prod_mailer, fake_ses):
    prod_mailer.send("receipt", "ada@example.com", RECEIPT, "receipt:in_1")
    prod_mailer.send("receipt", "ada@example.com", RECEIPT, "receipt:in_2")
    assert len(fake_ses.calls) == 2


def test_address_case_does_not_defeat_the_key(prod_mailer, fake_ses):
    prod_mailer.send("receipt", "Ada@Example.com", RECEIPT, "k")
    assert prod_mailer.send("receipt", "ada@example.com", RECEIPT, "k").status == "duplicate"
    assert len(fake_ses.calls) == 1


def test_failed_send_is_recorded_and_retry_sends(tmp_path):
    ses = FakeSES(fail_with=RuntimeError("Throttling"))
    store = MemoryStore()
    mailer = Mailer(make_config(tmp_path), store, provider=SESProvider(client=ses))

    with pytest.raises(SendError, match="Throttling"):
        mailer.send("magic_link", "ada@example.com", MAGIC, "ml:1")
    rec = store.get_send("ml:1")
    assert rec.status == "failed" and "Throttling" in rec.error

    ses.fail_with = None
    res = mailer.send("magic_link", "ada@example.com", MAGIC, "ml:1")
    assert res.status == "sent" and len(ses.calls) == 1
    assert store.get_send("ml:1").attempts == 2


def test_fresh_claim_is_in_flight_and_does_not_send(prod_mailer, fake_ses):
    prod_mailer.store.claim("ml:2", "magic_link", "ada@example.com", 300)  # another worker
    res = prod_mailer.send("magic_link", "ada@example.com", MAGIC, "ml:2")
    assert res.status == "in_flight" and not res.ok
    assert fake_ses.calls == []


def test_stale_claim_is_retried(prod_mailer, fake_ses):
    store = prod_mailer.store
    store.claim("ml:3", "magic_link", "ada@example.com", 300)  # worker crashed mid-send
    store.sends["ml:3"].claimed_at -= timedelta(seconds=301)
    res = prod_mailer.send("magic_link", "ada@example.com", MAGIC, "ml:3")
    assert res.status == "sent" and len(fake_ses.calls) == 1


def test_key_reuse_for_another_email_is_refused(prod_mailer, fake_ses):
    prod_mailer.send("receipt", "ada@example.com", RECEIPT, "shared-key")
    with pytest.raises(IdempotencyConflict):
        prod_mailer.send("receipt", "bob@example.com", RECEIPT, "shared-key")
    with pytest.raises(IdempotencyConflict):
        prod_mailer.send("magic_link", "ada@example.com", MAGIC, "shared-key")
    assert len(fake_ses.calls) == 1


def test_render_error_writes_no_row(prod_mailer, fake_ses):
    with pytest.raises(TemplateError):
        prod_mailer.send("magic_link", "ada@example.com", {}, "ml:4")
    assert prod_mailer.store.get_send("ml:4") is None and fake_ses.calls == []


@pytest.mark.parametrize("to", ["", "not-an-address", "a@b.co, c@d.co", "Ada <a@b.co>",
                                "a@b.co\r\nBcc: x@y.co"])
def test_bad_recipient_rejected_before_anything(prod_mailer, fake_ses, to):
    with pytest.raises(ValueError):
        prod_mailer.send("magic_link", to, MAGIC, "ml:5")
    assert fake_ses.calls == [] and prod_mailer.store.sends == {}


def test_empty_key_rejected(prod_mailer):
    with pytest.raises(ValueError, match="idempotency_key"):
        prod_mailer.send("magic_link", "ada@example.com", MAGIC, "  ")


def test_concurrent_sends_of_one_key_send_once(prod_mailer, fake_ses):
    barrier = threading.Barrier(12)
    results = []

    def worker():
        barrier.wait()
        results.append(prod_mailer.send("receipt", "ada@example.com", RECEIPT, "race").status)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(fake_ses.calls) == 1
    assert results.count("sent") == 1
    assert set(results) <= {"sent", "duplicate", "in_flight"}
