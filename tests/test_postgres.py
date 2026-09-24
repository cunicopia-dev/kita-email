"""PostgresStore against a real database: the claim SQL is the idempotency.

Skipped unless KITA_EMAIL_TEST_DATABASE_URL is set. Use a throwaway database:
the test creates and drops its own schema.

    KITA_EMAIL_TEST_DATABASE_URL=postgresql:///kita_email_test pytest tests/test_postgres.py
"""
import os
import subprocess
import threading
import uuid
from pathlib import Path

import pytest

from conftest import RECEIPT, FakeSES, make_config
from kita_email import Mailer, PostgresStore, SESProvider

URL = os.environ.get("KITA_EMAIL_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="KITA_EMAIL_TEST_DATABASE_URL not set")
SCHEMA_SQL = Path(__file__).resolve().parent.parent / "schema.sql"


@pytest.fixture
def schema():
    psycopg = pytest.importorskip("psycopg")
    name = f"kita_email_test_{uuid.uuid4().hex[:8]}"
    sql = SCHEMA_SQL.read_text().replace("__KITA_SCHEMA__", name)
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(sql)
        conn.execute(sql)  # idempotent: applying twice is fine
    yield name
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {name} CASCADE")


@pytest.fixture
def store(schema):
    s = PostgresStore(URL, schema)
    yield s
    s.close()


def test_apply_script_is_idempotent(schema):
    env = {**os.environ, "DATABASE_URL": URL, "KITA_DB_SCHEMA": schema}
    script = SCHEMA_SQL.parent / "scripts" / "apply-schema.sh"
    for _ in range(2):
        subprocess.run([str(script)], env=env, check=True, capture_output=True)


def test_claim_lifecycle(store, schema):
    ok, rec = store.claim("k1", "receipt", "ada@example.com", 300)
    assert ok and rec.status == "sending" and rec.attempts == 1

    ok, rec = store.claim("k1", "receipt", "ada@example.com", 300)
    assert not ok and rec.status == "sending"             # fresh claim: in flight

    store.finish("k1", "failed", provider="ses", error="Throttling")
    ok, rec = store.claim("k1", "receipt", "ada@example.com", 300)
    assert ok and rec.attempts == 2 and rec.error is None  # failed: re-claimable

    store.finish("k1", "sent", provider="ses", message_id="mid-1", subject="s")
    ok, rec = store.claim("k1", "receipt", "ada@example.com", 300)
    assert not ok and rec.status == "sent" and rec.provider_message_id == "mid-1"


def test_mismatched_reclaim_never_takes_the_row(store):
    store.claim("k2", "receipt", "ada@example.com", 300)
    store.finish("k2", "failed", error="x")
    ok, rec = store.claim("k2", "receipt", "bob@example.com", 300)
    assert not ok and rec.to_address == "ada@example.com" and rec.status == "failed"


def test_stale_claim_is_reclaimed(store, schema):
    import psycopg
    store.claim("k3", "receipt", "ada@example.com", 300)
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"UPDATE {schema}.kita_email_sends SET claimed_at = now() - interval '301 seconds' "
                     "WHERE idempotency_key = 'k3'")
    ok, rec = store.claim("k3", "receipt", "ada@example.com", 300)
    assert ok and rec.attempts == 2


def test_suppression_upsert_and_feedback(store):
    store.suppress("Ada@Example.com", "manual")
    store.suppress("ada@example.com", "complaint", "abuse", "mid-9")
    row = store.suppress("ada@example.com", "bounce", None)
    assert row["reason"] == "complaint" and row["event_count"] == 3 and row["detail"] == "abuse"
    assert store.get_suppression("ADA@example.com")["source_message_id"] == "mid-9"

    store.claim("k4", "receipt", "x@example.com", 300)
    store.finish("k4", "sent", provider="ses", message_id="mid-4")
    assert store.record_feedback("mid-4", "bounce") == 1
    assert store.get_send("k4").feedback == "bounce"

    assert store.unsuppress("ada@example.com") is True
    assert store.unsuppress("ada@example.com") is False


def test_cleanup_function_keeps_in_flight_rows(store, schema):
    import psycopg
    store.claim("old-sent", "receipt", "a@example.com", 300)
    store.finish("old-sent", "sent")
    store.claim("old-sending", "receipt", "a@example.com", 300)
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"UPDATE {schema}.kita_email_sends SET created_at = now() - interval '100 days'")
        n = conn.execute(f"SELECT {schema}.kita_email_cleanup_sends(90)").fetchone()[0]
    assert n == 1 and store.get_send("old-sending") is not None


def test_concurrent_mailers_send_once(schema, tmp_path):
    ses = FakeSES()
    lock = threading.Lock()
    real_send = ses.send_email

    def locked_send(**kw):
        with lock:
            return real_send(**kw)
    ses.send_email = locked_send

    cfg = make_config(tmp_path, "prod", database_url=URL, db_schema=schema)
    barrier = threading.Barrier(8)
    results, stores = [], []

    def worker():
        s = PostgresStore(URL, schema)  # one connection per worker, like separate processes
        stores.append(s)
        m = Mailer(cfg, s, provider=SESProvider(client=ses))
        barrier.wait()
        results.append(m.send("receipt", "ada@example.com", RECEIPT, "race").status)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for s in stores:
        s.close()
    assert len(ses.calls) == 1 and results.count("sent") == 1
