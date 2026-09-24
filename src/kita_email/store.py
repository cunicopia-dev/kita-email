"""Sent-log and suppression storage.

Two implementations with the same semantics:

    PostgresStore   production. Tables from schema.sql (kita_email_sends,
                    kita_email_suppressions). psycopg 3, imported lazily.
    MemoryStore     tests and dev without a database. Lost on exit.

The sent-log is a claim-before-send ledger keyed on idempotency_key (the same
pattern as kita-db's kita_webhook_claims):

    claim()  inserts a 'sending' row. It succeeds only if the key is new, or
             the previous attempt ended 'failed' or 'suppressed', or a
             'sending' claim is older than the TTL (the sender crashed).
             A 'sent' row is never re-claimed: that is the no-double-send rule.
    finish() moves the row to 'sent', 'failed' or 'suppressed'.

A re-claim also requires the same template and recipient. Reusing a key for a
different email is a caller bug and never sends.
"""
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, Optional, Protocol, Tuple

STATUSES = ("sending", "sent", "failed", "suppressed")
RECLAIMABLE = ("failed", "suppressed")
SUPPRESSION_REASONS = ("bounce", "complaint", "manual")


def normalize_address(address: str) -> str:
    return address.strip().lower()


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class SendRecord:
    idempotency_key: str
    template: str
    to_address: str
    status: str
    attempts: int = 1
    provider: Optional[str] = None
    provider_message_id: Optional[str] = None
    subject: Optional[str] = None
    error: Optional[str] = None
    feedback: Optional[str] = None
    claimed_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "SendRecord":
        return cls(**{k: row.get(k) for k in cls.__dataclass_fields__})


class Store(Protocol):
    def claim(self, key: str, template: str, to_address: str,
              ttl_seconds: int) -> Tuple[bool, SendRecord]: ...

    def finish(self, key: str, status: str, *, provider: Optional[str] = None,
               message_id: Optional[str] = None, subject: Optional[str] = None,
               error: Optional[str] = None) -> None: ...

    def get_send(self, key: str) -> Optional[SendRecord]: ...

    def get_suppression(self, address: str) -> Optional[Dict[str, Any]]: ...

    def suppress(self, address: str, reason: str, detail: Optional[str] = None,
                 message_id: Optional[str] = None) -> Dict[str, Any]: ...

    def unsuppress(self, address: str) -> bool: ...

    def record_feedback(self, message_id: str, feedback: str) -> int: ...


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

class MemoryStore:
    """In-process store. Same rules as PostgresStore; thread-safe."""

    def __init__(self):
        self.sends: Dict[str, SendRecord] = {}
        self.suppressions: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def claim(self, key, template, to_address, ttl_seconds):
        with self._lock:
            now = _now()
            rec = self.sends.get(key)
            if rec is None:
                rec = SendRecord(key, template, to_address, "sending",
                                 claimed_at=now)
                self.sends[key] = rec
                return True, _copy(rec)
            same_email = rec.template == template and rec.to_address == to_address
            stale = (rec.status == "sending"
                     and rec.claimed_at < now - timedelta(seconds=ttl_seconds))
            if same_email and (rec.status in RECLAIMABLE or stale):
                rec.status, rec.attempts, rec.claimed_at = "sending", rec.attempts + 1, now
                rec.error, rec.finished_at = None, None
                return True, _copy(rec)
            return False, _copy(rec)

    def finish(self, key, status, *, provider=None, message_id=None,
               subject=None, error=None):
        _check_status(status)
        with self._lock:
            rec = self.sends[key]
            rec.status, rec.finished_at = status, _now()
            rec.provider = provider or rec.provider
            rec.provider_message_id = message_id or rec.provider_message_id
            rec.subject = subject or rec.subject
            rec.error = error

    def get_send(self, key):
        rec = self.sends.get(key)
        return _copy(rec) if rec else None

    def get_suppression(self, address):
        row = self.suppressions.get(normalize_address(address))
        return dict(row) if row else None

    def suppress(self, address, reason, detail=None, message_id=None):
        _check_reason(reason)
        addr = normalize_address(address)
        with self._lock:
            now = _now()
            row = self.suppressions.get(addr)
            if row is None:
                row = {"email": addr, "reason": reason, "detail": detail,
                       "source_message_id": message_id, "event_count": 1,
                       "first_event_at": now, "last_event_at": now}
                self.suppressions[addr] = row
            else:
                row.update({"reason": _stronger(row["reason"], reason),
                            "detail": detail or row["detail"],
                            "source_message_id": message_id or row["source_message_id"],
                            "event_count": row["event_count"] + 1,
                            "last_event_at": now})
            return dict(row)

    def unsuppress(self, address):
        with self._lock:
            return self.suppressions.pop(normalize_address(address), None) is not None

    def record_feedback(self, message_id, feedback):
        n = 0
        with self._lock:
            for rec in self.sends.values():
                if message_id and rec.provider_message_id == message_id:
                    rec.feedback = feedback
                    n += 1
        return n


def _copy(rec: SendRecord) -> SendRecord:
    return SendRecord(**rec.__dict__)


def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"bad send status: {status!r}")


def _check_reason(reason: str) -> None:
    if reason not in SUPPRESSION_REASONS:
        raise ValueError(f"bad suppression reason: {reason!r}")


def _stronger(old: str, new: str) -> str:
    """A complaint outranks a bounce outranks manual: keep the worst reason."""
    rank = {"manual": 0, "bounce": 1, "complaint": 2}
    return new if rank[new] >= rank[old] else old


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------

class PostgresStore:
    """psycopg 3 store over schema.sql.

    Pass a psycopg_pool.ConnectionPool as `pool` in a multi-threaded server.
    Without one, the store keeps a single autocommit connection and
    serializes access to it (fine for Lambda and cron).
    """

    def __init__(self, database_url: str = "", schema: str = "app", pool: Any = None):
        if not schema.isidentifier():
            raise ValueError(f"schema is not a bare identifier: {schema!r}")
        if not database_url and pool is None:
            raise ValueError("PostgresStore needs database_url or pool")
        self.database_url = database_url
        self.schema = schema
        self.pool = pool
        self._conn = None
        self._lock = threading.Lock()

    def _t(self, table: str) -> str:
        return f"{self.schema}.{table}"

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        from psycopg.rows import dict_row
        if self.pool is not None:
            with self.pool.connection() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    yield cur
            return
        with self._lock:
            if self._conn is None or self._conn.closed:
                import psycopg
                self._conn = psycopg.connect(self.database_url, autocommit=True)
            with self._conn.cursor(row_factory=dict_row) as cur:
                yield cur

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()

    def claim(self, key, template, to_address, ttl_seconds):
        sends = self._t("kita_email_sends")
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {sends} AS s
                        (idempotency_key, template, to_address, status, attempts, claimed_at)
                    VALUES (%s, %s, %s, 'sending', 1, now())
                    ON CONFLICT (idempotency_key) DO UPDATE
                       SET status = 'sending', attempts = s.attempts + 1,
                           claimed_at = now(), finished_at = NULL, error = NULL
                     WHERE s.template = EXCLUDED.template
                       AND s.to_address = EXCLUDED.to_address
                       AND (s.status IN ('failed', 'suppressed')
                            OR (s.status = 'sending'
                                AND s.claimed_at < now() - make_interval(secs => %s)))
                    RETURNING *""",
                (key, template, to_address, ttl_seconds),
            )
            row = cur.fetchone()
            if row is not None:
                return True, SendRecord.from_row(row)
            cur.execute(f"SELECT * FROM {sends} WHERE idempotency_key = %s", (key,))
            return False, SendRecord.from_row(cur.fetchone())

    def finish(self, key, status, *, provider=None, message_id=None,
               subject=None, error=None):
        _check_status(status)
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('kita_email_sends')}
                       SET status = %s, finished_at = now(),
                           provider = COALESCE(%s, provider),
                           provider_message_id = COALESCE(%s, provider_message_id),
                           subject = COALESCE(%s, subject),
                           error = %s
                     WHERE idempotency_key = %s""",
                (status, provider, message_id, subject, error, key),
            )

    def get_send(self, key):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('kita_email_sends')} "
                        "WHERE idempotency_key = %s", (key,))
            row = cur.fetchone()
        return SendRecord.from_row(row) if row else None

    def get_suppression(self, address):
        with self._cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t('kita_email_suppressions')} "
                        "WHERE email = %s", (normalize_address(address),))
            row = cur.fetchone()
        return dict(row) if row else None

    def suppress(self, address, reason, detail=None, message_id=None):
        _check_reason(reason)
        sup = self._t("kita_email_suppressions")
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO {sup} AS x (email, reason, detail, source_message_id)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (email) DO UPDATE SET
                        reason = CASE
                            WHEN x.reason = 'complaint' OR EXCLUDED.reason = 'complaint' THEN 'complaint'
                            WHEN x.reason = 'bounce' OR EXCLUDED.reason = 'bounce' THEN 'bounce'
                            ELSE 'manual' END,
                        detail = COALESCE(EXCLUDED.detail, x.detail),
                        source_message_id = COALESCE(EXCLUDED.source_message_id, x.source_message_id),
                        event_count = x.event_count + 1,
                        last_event_at = now()
                    RETURNING *""",
                (normalize_address(address), reason, detail, message_id),
            )
            return dict(cur.fetchone())

    def unsuppress(self, address):
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM {self._t('kita_email_suppressions')} "
                        "WHERE email = %s", (normalize_address(address),))
            return cur.rowcount > 0

    def record_feedback(self, message_id, feedback):
        if not message_id:
            return 0
        with self._cursor() as cur:
            cur.execute(
                f"""UPDATE {self._t('kita_email_sends')}
                       SET feedback = %s, feedback_at = now()
                     WHERE provider_message_id = %s""",
                (feedback, message_id),
            )
            return cur.rowcount
