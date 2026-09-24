"""Two Lambda handlers.

send_handler
    Direct invoke:  {"template": "...", "to": "...", "data": {...}, "idempotency_key": "..."}
    SQS trigger:    Records[].body holds the same JSON.
    Raises on failure so SQS retries and finally dead-letters the message. A
    retried batch is safe: messages that already went out return "duplicate".
    An "in_flight" result also raises, so the message comes back after the
    visibility timeout instead of being dropped while another worker holds it.

feedback_handler
    SNS trigger on the SES feedback topic (bounces and complaints).

Packaging:
    pip install "jinja2>=3.1" "psycopg[binary]>=3.1" -t package/   # boto3 is in the runtime
    cp -r src/kita_email examples/lambda_function.py package/
    Handlers: lambda_function.send_handler, lambda_function.feedback_handler

Env: see .env.example. The function role needs ses:SendEmail (see
infra/iam-send-policy.template.json) and network access to Postgres.
"""
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kita_email import Mailer, handle_sns_lambda_event

logging.getLogger().setLevel(logging.INFO)

_mailer = None


def _get_mailer() -> Mailer:
    global _mailer  # built once per warm container
    if _mailer is None:
        _mailer = Mailer.from_env()
    return _mailer


def send_handler(event, context):
    mailer = _get_mailer()
    if "Records" in (event or {}):
        jobs = [json.loads(r["body"]) for r in event["Records"]]
    else:
        jobs = [event]

    results = []
    for job in jobs:
        res = mailer.send(job["template"], job["to"], job.get("data") or {},
                          job["idempotency_key"])
        if res.status == "in_flight":
            raise RuntimeError(f"key {res.idempotency_key} is in flight elsewhere; retry later")
        results.append(res.__dict__)
    return {"statusCode": 200, "body": json.dumps({"success": True, "results": results})}


def feedback_handler(event, context):
    mailer = _get_mailer()
    result = handle_sns_lambda_event(
        event, mailer.store, allowed_topics=mailer.config.sns_topic_arns or None)
    return {"statusCode": 200, "body": json.dumps({"success": True, **result})}
