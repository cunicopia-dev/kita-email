"""Plain cron: email users whose reports are ready.

    */5 * * * * cd /opt/myapp && set -a && . ./.env && set +a && python examples/cron_report_ready.py >> logs/report-ready.log 2>&1

No "notified" column needed: the key report_ready:<report_id> makes every
re-run a no-op for reports already emailed. The shape is kita-batch's Job
(fetch -> process); wrap it in kita-batch's make_handler to run it on Lambda.
"""
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kita_email import Mailer, SendError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def fetch_ready_reports(mailer: Mailer) -> list:
    """PLACEHOLDER: replace with your query, e.g.

        SELECT r.report_id, u.email, r.name, r.url
          FROM app.reports r JOIN app.kita_users u USING (user_id)
         WHERE r.status = 'ready' AND r.finished_at > now() - interval '2 days'

    The window only has to be longer than your worst cron outage.
    """
    return [{"report_id": "rpt_demo_1", "email": "ada@example.com",
             "name": "Q3 usage", "url": "https://acme.example/reports/rpt_demo_1"}]


def main() -> int:
    mailer = Mailer.from_env()
    tally = {"sent": 0, "duplicate": 0, "suppressed": 0, "in_flight": 0, "failed": 0}
    for r in fetch_ready_reports(mailer):
        try:
            res = mailer.send("report_ready", r["email"],
                              {"report_name": r["name"], "report_url": r["url"]},
                              idempotency_key=f"report_ready:{r['report_id']}")
            tally[res.status] += 1
        except SendError:
            tally["failed"] += 1  # row is 'failed'; the next run retries it
    print(json.dumps({"job": "report-ready", **tally}))
    return 1 if tally["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
