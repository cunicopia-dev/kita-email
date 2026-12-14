# kita-email

Transactional email for micro-SaaS: sign-in links, receipts, alerts, "your
report is ready". Part of [kita](https://github.com/cunicopia-dev/kita)
(Keith's Information Technology Architecture). The one-off, event-driven
sibling of [kita-digest](https://github.com/cunicopia-dev/kita-digest).

```python
from kita_email import send

send("receipt", "ada@example.com",
     {"receipt_number": "1001", "date": "2026-09-24", "currency": "USD",
      "items": [{"description": "Pro plan", "amount": "$19.00"}], "total": "$19.00"},
     idempotency_key="receipt:in_1Pz8xY")
```

One call renders the template (subject, HTML and text), claims the
idempotency key, skips suppressed addresses, and sends through SES. Outside
production it writes the email to disk instead.

## What it gives a product

- **Idempotent send.** A sent-log keyed on `idempotency_key`. The same key
  twice sends once, across retries, processes and machines.
- **Dev never sends.** Only `ENVIRONMENT=prod` reaches a real provider.
  Everything else goes to the outbox (`.eml` + `.html` files, or stdout).
- **Bounces and complaints.** SES → SNS → handler → suppression table. Sends
  to suppressed addresses are skipped and logged.
- **SES by default, provider-neutral inside.** A three-member provider
  interface; Postmark or Resend drop in without touching the send path.
- **Runtimes.** A Python core, a FastAPI example, a Lambda example, and a CLI
  for plain cron boxes.
- **Setup docs.** Domain verification, DKIM, SPF, DMARC, leaving the sandbox,
  the From address: [docs/SES_SETUP.md](docs/SES_SETUP.md).

## Quick start (60 seconds, no AWS, no database)

```bash
pip install jinja2
python3 examples/hello_email.py
```

It sends a magic link to the outbox, sends it again with the same key (a
no-op), feeds in a fake permanent bounce, and shows the next send to that
address being skipped.

## Layout

```
src/kita_email/
  mailer.py        Mailer.send(): validate, render, claim, suppression gate, send, finish
  render.py        Jinja2 renderer: subject + HTML + text, strict variables, autoescaped HTML
  providers.py     EmailProvider interface; SESProvider (sesv2); OutboxProvider (dev)
  store.py         Sent-log + suppression list: PostgresStore, MemoryStore
  feedback.py      SES bounce/complaint notification -> suppression
  sns.py           SNS transport: signed HTTPS endpoint, Lambda trigger
  config.py        EmailConfig from the environment
  __main__.py      CLI: preview, send, suppress, unsuppress
  templates/       _layout.html/.txt, _button.html, magic_link, receipt, alert, report_ready
schema.sql         kita_email_sends, kita_email_suppressions, cleanup function (__KITA_SCHEMA__)
scripts/apply-schema.sh
examples/
  hello_email.py       the 60-second tour
  fastapi_app.py       in-process send + POST /webhooks/ses
  lambda_function.py   send_handler (direct or SQS) + feedback_handler (SNS)
  cron_report_ready.py plain cron job, re-runnable by design
infra/
  ses-feedback.template.yaml   CloudFormation: identity + DKIM + MAIL FROM, config set, SNS topic
  iam-send-policy.template.json least-privilege ses:SendEmail, one From address
  dns-records.template.txt      DKIM, MAIL FROM MX/SPF, DMARC
docs/SES_SETUP.md  step-by-step SES setup
tests/             pytest, no network
```

## Adopt it

1. **Install the core** in the product, pinned to the SHA from `kita.json`:
   `pip install "kita-email[all] @ git+https://github.com/cunicopia-dev/kita-email@<sha>"`.
   Or copy `src/kita_email` into the product. Do not edit it in place.
2. **Set the environment.** Copy `.env.example` into the product's env and
   fill it in. Shapes only in the repo; values live in the secret manager.
3. **Create the tables:** `DATABASE_URL=... ./scripts/apply-schema.sh`.
4. **Templates.** The shipped templates work as they are, branded from
   `KITA_EMAIL_PRODUCT_NAME` and friends. To change one, copy its directory
   into the product's `KITA_EMAIL_TEMPLATE_DIR` and edit the copy. The product
   directory is searched first, so it overrides by name; `_layout.html` can be
   overridden the same way. Add new templates the same way.
5. **Call `send()`** where the event happens. Choose the key from the event,
   not from the clock: `receipt:<invoice id>`, `magic_link:<login request id>`,
   `report_ready:<report id>`.
6. **Fill the `infra/*.template.*` files** and follow
   [docs/SES_SETUP.md](docs/SES_SETUP.md).
7. **Wire the feedback path:** the Lambda `feedback_handler`, or
   `POST /webhooks/ses` from the FastAPI example.

## Send results

`send()` returns a `SendResult`. `.ok` is true when there is nothing left to
do for that key.

| status | meaning | provider called now? |
|---|---|---|
| `sent` | handed to the provider (`delivered=False` means the dev outbox) | yes |
| `duplicate` | this key was already sent | no |
| `suppressed` | the address is on the suppression list; logged, row recorded | no |
| `in_flight` | another worker holds a fresh claim on this key | no |

It raises `TemplateError` (bad template or missing data, no row written),
`ValueError` (not one bare address, bad key), `IdempotencyConflict` (key
already used for another template or recipient) and `SendError` (provider
failed; the row is `failed`, retry with the same key).

## Design rules baked in

- **Claim before send.** The sent-log row is written as `sending` before the
  provider call, the same pattern as kita-db's `kita_webhook_claims`. `sent`
  is terminal. `failed` and `suppressed` may be re-claimed. A `sending` claim
  older than `KITA_EMAIL_CLAIM_TTL_SECONDS` counts as a crash and may be
  re-claimed.
- **At-least-once, honestly.** If the process dies after the provider accepts
  the message and before the row says `sent`, a retry after the TTL sends
  again. SES, Postmark and Resend have no dedup key to close that gap. Every
  other retry is a no-op.
- **Render before claim.** A template bug fails loudly and leaves no row.
- **Strict templates.** A missing variable raises. A sign-in email with an
  empty link is worse than no email.
- **Both bodies, always.** Every template has `body.html` and `body.txt`.
- **One recipient per send.** Transactional mail is personal. Fan-out is
  kita-digest's job.
- **Dev never sends, structurally.** The Mailer picks the outbox whenever
  `ENVIRONMENT` is not exactly `prod`, whatever provider it was given.
- **The feedback endpoint trusts only proof.** Topic allowlist plus SNS
  signature check; an empty allowlist rejects everything.

## Templates

A template is a directory: `subject.txt` (one line), `body.html` (extends
`_layout.html`), `body.txt` (extends `_layout.txt`). Jinja2 syntax. Every
template also sees `brand.name`, `brand.url`, `brand.support_email`,
`brand.postal_address`, `kita.to` and `kita.template`. The keys `brand` and
`kita` are reserved; data may not use them.

| template | data |
|---|---|
| `magic_link` | `login_url`, `expires_minutes` |
| `receipt` | `receipt_number`, `date`, `items` (list of `description`, `amount`), `total`, `currency`; optional `payment_method`, `invoice_url` |
| `alert` | `title`, `message`; optional `action_url`, `action_label` |
| `report_ready` | `report_name`, `report_url`; optional `expires` |

Amounts and dates arrive formatted. The template does not do money math.

Preview without sending: `python -m kita_email preview receipt --data '{...}'`.

## Runtimes

- **In-process (FastAPI or any web app).** Call `send()` in the request that
  caused the email. See `examples/fastapi_app.py`, which also hosts the SNS
  webhook. For a multi-threaded server, pass a `psycopg_pool.ConnectionPool`
  to `PostgresStore(pool=...)`.
- **Lambda.** `send_handler` takes a direct invoke or an SQS batch and raises
  on failure, so SQS retries and then dead-letters (the kita-batch rule).
  Retried batches are safe: already-sent messages return `duplicate`.
  `feedback_handler` is the SNS trigger.
- **Plain cron.** `python -m kita_email send <template> <to> --key ... --data '{...}'`,
  or a script like `examples/cron_report_ready.py`. The idempotency key
  replaces the usual "notified" flag: re-runs are no-ops.

## Adding a provider

A provider has `name`, `delivers` and `send(msg) -> message_id`. Register a
factory and set `KITA_EMAIL_PROVIDER`:

```python
import os, httpx
from kita_email import register_provider

class PostmarkProvider:
    name = "postmark"
    delivers = True

    def __init__(self, token: str):
        self.token = token

    def send(self, msg):
        r = httpx.post("https://api.postmarkapp.com/email", timeout=10,
                       headers={"X-Postmark-Server-Token": self.token,
                                "Accept": "application/json"},
                       json={"From": msg.from_address, "To": msg.to,
                             "Subject": msg.subject, "HtmlBody": msg.html,
                             "TextBody": msg.text, "ReplyTo": msg.reply_to,
                             "Tag": msg.template, "MessageStream": "outbound"})
        r.raise_for_status()
        return r.json()["MessageID"]

register_provider("postmark", lambda cfg: PostmarkProvider(os.environ["POSTMARK_SERVER_TOKEN"]))
```

The feedback path is SES-shaped. Another provider needs its own bounce
webhook that calls `store.suppress(address, "bounce" | "complaint", detail,
message_id)` and `store.record_feedback(message_id, ...)`: about twenty lines.

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `ENVIRONMENT` | `dev` | only `prod` sends real email |
| `KITA_EMAIL_FROM` | `Example <noreply@example.com>` | From: display name + verified address |
| `KITA_EMAIL_REPLY_TO` | — | Reply-To |
| `KITA_EMAIL_PRODUCT_NAME` | `Example` | `brand.name` |
| `KITA_EMAIL_PRODUCT_URL` | `https://example.com` | `brand.url` |
| `KITA_EMAIL_SUPPORT_EMAIL` | — | footer |
| `KITA_EMAIL_POSTAL_ADDRESS` | — | footer |
| `KITA_EMAIL_PROVIDER` | `ses` | registered provider name |
| `AWS_REGION` | `us-east-1` | SES region |
| `KITA_EMAIL_SES_CONFIGURATION_SET` | — | routes feedback to SNS |
| `DATABASE_URL` | — | **required in prod** |
| `KITA_DB_SCHEMA` | `app` | schema of the `kita_email_*` tables |
| `KITA_EMAIL_TEMPLATE_DIR` | — | product templates, searched first |
| `KITA_EMAIL_OUTBOX_DIR` | `./outbox` | dev sink; `-` = stdout |
| `KITA_EMAIL_CLAIM_TTL_SECONDS` | `300` | stale-claim window |
| `KITA_EMAIL_SNS_TOPIC_ARNS` | — | comma-separated; empty rejects all HTTP feedback |

AWS credentials come from the runtime role, never from a file.

## Relationship to other modules

**kita-db.** The tables use kita-db's naming (`app.kita_email_*`) and do not
overlap its tables. kita-db's `kita_email_subscribers.bounce_time` and
`complaint_time` describe a newsletter list; `kita_email_suppressions` is the
send gate for everything. To keep the list in step, pass an `on_suppress`
hook to the feedback handler:

```python
def stamp_subscriber(address, reason, detail):
    col = "complaint_time" if reason == "complaint" else "bounce_time"
    with psycopg.connect(DATABASE_URL, autocommit=True) as c:
        c.execute(f"UPDATE app.kita_email_subscribers SET {col} = now() "
                  "WHERE lower(email) = %s", (address,))

handle_sns_lambda_event(event, store, on_suppress=stamp_subscriber)
```

**kita-digest.** Same rules: `ENVIRONMENT=prod` gates sending, both bodies
on every message, SES by default. Three things should be shared rather than
copied, and are not yet:

1. *Suppression.* kita-digest does not check any suppression list, so a digest
   keeps mailing addresses that hard-bounced a receipt, on the same domain
   reputation. Its sender should skip addresses in `kita_email_suppressions`.
   This is the most important one.
2. *The SES call.* kita-digest's `EmailSender` makes its own `ses` (v1) call;
   `kita_email.providers.SESProvider` is the same call on `sesv2` with a
   configuration set. kita-digest could send each recipient through it.
3. *Templating.* kita-digest substitutes `{{placeholder}}` with `str.replace`;
   kita-email uses Jinja2 (loops, autoescape, strict variables). If
   kita-digest moved to Jinja2, both could share `_layout.html`.

These are upstream changes to kita-digest. They are not made here.

**kita-batch.** `examples/cron_report_ready.py` has kita-batch's Job shape
(fetch, then process; safe to repeat). Wrap it in kita-batch's `make_handler`
to run it on Lambda.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

No test sends email or calls AWS: SES is a fake client, SNS signatures use a
throwaway key. The Postgres tests run against a real database when you point
them at a throwaway one:

```bash
KITA_EMAIL_TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/kita_email_test pytest
```

## What this is not

Not a newsletter tool, not a list manager, not an email builder. It does not
track opens or clicks. It sends one email to one person because something
happened, exactly once where the provider allows it, and stops sending to
people whose mail bounces or who complain.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
If you build on kita-email, keep the NOTICE with your copy.

kita-email is part of [kita](https://github.com/cunicopia-dev/kita), a kit of small parts for building micro-SaaS.
