"""FastAPI wiring: an in-process send and the SES feedback endpoint.

    pip install -e ".[all]" fastapi uvicorn
    uvicorn examples.fastapi_app:app --port 8080

Routes:
    POST /auth/magic-link   your route; sends the magic_link template
    POST /webhooks/ses      SNS HTTPS subscription for SES bounces/complaints

The webhook trusts nothing it cannot prove: the TopicArn must be in
KITA_EMAIL_SNS_TOPIC_ARNS and the SNS signature must verify. Anything else is
a 403. The first POST from SNS is a SubscriptionConfirmation; the handler
confirms it for you.
"""
import hashlib
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from kita_email import Mailer, SendError, SNSVerificationError, handle_sns_http

mailer = Mailer.from_env()
cfg = mailer.config
app = FastAPI(title="kita-email example")


@app.post("/auth/magic-link")
def magic_link(body: dict):
    email = (body.get("email") or "").strip()
    if not email:
        return JSONResponse({"success": False, "error": "email required"}, 400)

    # PLACEHOLDER: store sha256(token) with a 15-minute expiry in your DB.
    token = secrets.token_urlsafe(32)
    token_id = hashlib.sha256(token.encode()).hexdigest()[:32]

    try:
        # One email per login request: the request id is the idempotency key.
        mailer.send("magic_link", email,
                    {"login_url": f"{cfg.product_url}/auth/callback?token={token}",
                     "expires_minutes": 15},
                    idempotency_key=f"magic_link:{token_id}")
    except ValueError:
        return JSONResponse({"success": False, "error": "invalid email"}, 400)
    except SendError:
        return JSONResponse({"success": False, "error": "could not send, try again"}, 503)
    # Same answer for sent and suppressed: never reveal which addresses exist.
    return {"success": True}


@app.post("/webhooks/ses")
async def ses_feedback(request: Request):
    body = await request.body()  # SNS posts JSON as text/plain
    try:
        result = handle_sns_http(body, mailer.store, cfg.sns_topic_arns)
    except SNSVerificationError:
        return JSONResponse({"success": False, "error": "forbidden"}, 403)
    return {"success": True, **result}
