"""
60-second tour. No AWS, no database, nothing leaves the machine.

Run:  python examples/hello_email.py

1. sends a magic link (dev: written to the outbox, not sent)
2. sends it again with the same idempotency key -> "duplicate", nothing written
3. feeds a fake SES permanent bounce through the feedback handler
4. sends a receipt to the bounced address -> "suppressed", nothing written
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from kita_email import EmailConfig, Mailer, MemoryStore, handle_ses_notification


def main():
    outbox = Path(tempfile.gettempdir()) / "kita-email-outbox"
    cfg = EmailConfig(environment="dev", outbox_dir=str(outbox),
                      from_address="Acme <noreply@acme.example>",
                      product_name="Acme", product_url="https://acme.example",
                      support_email="support@acme.example")
    mailer = Mailer(cfg, MemoryStore())

    link = {"login_url": "https://acme.example/auth?token=abc123", "expires_minutes": 15}
    first = mailer.send("magic_link", "ada@example.com", link, "magic_link:req_1")
    again = mailer.send("magic_link", "ada@example.com", link, "magic_link:req_1")

    handle_ses_notification({
        "notificationType": "Bounce",
        "bounce": {"bounceType": "Permanent", "bounceSubType": "General",
                   "bouncedRecipients": [{"emailAddress": "gone@example.com",
                                          "diagnosticCode": "550 5.1.1 user unknown"}]},
        "mail": {"messageId": "demo-message-id"},
    }, mailer.store)

    receipt = {"receipt_number": "1001", "date": "2026-09-24", "currency": "USD",
               "items": [{"description": "Pro plan, monthly", "amount": "$19.00"}],
               "total": "$19.00"}
    skipped = mailer.send("receipt", "gone@example.com", receipt, "receipt:in_1001")

    for label, r in (("first send", first), ("same key again", again),
                     ("bounced address", skipped)):
        print(f"{label:16} -> {r.status:10} provider={r.provider} detail={r.detail}")
    print(f"\nOutbox: {outbox}")
    print(json.dumps(sorted(p.name for p in outbox.glob("*.eml")), indent=2))


if __name__ == "__main__":
    main()
