# SES setup, step by step

This gets one product sending real email through Amazon SES. Do it once per
product. Budget one hour of work, plus one day of waiting for AWS to lift the
sandbox.

You need: the AWS CLI with an admin profile, access to the product domain's
DNS, and the product's Postgres.

Words used below:

- **Sending domain.** The domain in your From address, for example `acme.example`.
- **Region.** The AWS region you send from. Pick one and keep it. SES setup
  does not carry across regions. The fleet default is `us-east-1`.
- **Identity.** SES's record of a domain it may send for.

## 1. Pick the From address

Use one address per product, on the product's own domain:

```
KITA_EMAIL_FROM=Acme <noreply@acme.example>
KITA_EMAIL_REPLY_TO=support@acme.example
```

- The display name is the product name. People read it before the subject.
- Use `noreply@` or `hello@` as the address. Put a monitored address in
  Reply-To, so replies reach a person.
- Never send one product's email from another product's domain. Each domain
  has its own reputation. A bad week on one product must not hurt the others.
- Keep transactional mail (this module) apart from marketing mail. If the
  product also sends newsletters, send them from a subdomain such as
  `news.acme.example`, with its own configuration set.

## 2. Create the SES resources

The fast path is the CloudFormation stack in `infra/`. Validate it first.
kita-infra's rule applies: no template is deployed before `validate-template`.

```bash
aws cloudformation validate-template \
  --template-body file://infra/ses-feedback.template.yaml

aws cloudformation deploy \
  --stack-name acme-ses \
  --template-file infra/ses-feedback.template.yaml \
  --parameter-overrides ProductSlug=acme SendingDomain=acme.example

aws cloudformation describe-stacks --stack-name acme-ses \
  --query 'Stacks[0].Outputs' --output table
```

The stack creates:

- the domain identity, with Easy DKIM (2048-bit) and a custom MAIL FROM
  domain `mail.acme.example`,
- a configuration set `acme-transactional`,
- an SNS topic `acme-ses-feedback` that receives every bounce and complaint.

If the domain is already verified in SES in this region, add
`CreateDomainIdentity=false`. Then attach the configuration set to the
existing identity in the console (Verified identities, the domain,
Configuration set tab).

Console path, if you do not use the stack: SES, Verified identities, Create
identity, Domain. Tick "Use a custom MAIL FROM domain" and enter
`mail.acme.example`. Keep "Easy DKIM" and "RSA_2048_BIT".

## 3. Add the DNS records

Copy `infra/dns-records.template.txt` into your notes and replace the
placeholders. The DKIM names come from the stack outputs `DkimRecord1..3`
(or the identity page in the console).

| Record | Name | Value | Why |
|---|---|---|---|
| CNAME x3 | `<token>._domainkey.acme.example` | `<token>.dkim.amazonses.com` | DKIM. Lets SES sign mail for the domain. |
| MX | `mail.acme.example` | `10 feedback-smtp.us-east-1.amazonses.com` | Custom MAIL FROM. Bounces come back here. |
| TXT | `mail.acme.example` | `v=spf1 include:amazonses.com ~all` | SPF for the MAIL FROM domain. |
| TXT | `_dmarc.acme.example` | `v=DMARC1; p=none; rua=mailto:dmarc@acme.example` | DMARC. Tells receivers what to do when checks fail. |

What each one does, in plain words:

- **DKIM** puts a signature on every message. The receiver checks it with the
  public key in your DNS. It is the check that matters most.
- **SPF** lists the servers that may send for a domain. Receivers check it on
  the envelope sender (the MAIL FROM), not on the From address people see.
  Without a custom MAIL FROM, the envelope sender is `amazonses.com`, and SPF
  does not line up with your domain. The custom MAIL FROM fixes that.
- **DMARC** says: "mail that claims to be from my domain must pass DKIM or SPF
  for my domain". Start at `p=none`. Read the reports for two to four weeks.
  When only your own senders appear, move to `p=quarantine`, then to
  `p=reject`.

Gmail and Yahoo require DKIM, SPF and a DMARC record from anyone sending in
volume. Set all three from day one, even at low volume.

Wait until SES shows the identity as **Verified** and DKIM as **Successful**.
This takes minutes to a few hours, depending on DNS.

## 4. Route bounces and complaints to the handler

SES publishes each bounce and complaint to the SNS topic from step 2. Pick
one subscriber.

**Lambda** (the fleet default). Deploy `examples/lambda_function.py` with
the handler `lambda_function.feedback_handler`. Then update the stack:

```bash
aws cloudformation deploy --stack-name acme-ses \
  --template-file infra/ses-feedback.template.yaml \
  --parameter-overrides ProductSlug=acme SendingDomain=acme.example \
    FeedbackLambdaArn=arn:aws:lambda:us-east-1:123456789012:function:acme-email-feedback
```

**HTTPS** (a FastAPI app, or any web server). Expose `POST /webhooks/ses`
as in `examples/fastapi_app.py`. Set `KITA_EMAIL_SNS_TOPIC_ARNS` on the app
**before** you subscribe. Then pass `FeedbackEndpointUrl=https://.../webhooks/ses`
to the stack. SNS posts a SubscriptionConfirmation first; the handler checks
the signature and confirms it.

Either way, set these on the app:

```
KITA_EMAIL_SES_CONFIGURATION_SET=acme-transactional
KITA_EMAIL_SNS_TOPIC_ARNS=arn:aws:sns:us-east-1:123456789012:acme-ses-feedback
```

Why the topic allowlist is not optional: anyone can create an SNS topic and
subscribe your URL to it. SNS would sign their messages too. The allowlist
is what says "only my topic". An empty allowlist makes the HTTP handler
reject everything.

SES also keeps its own suppression list. The stack turns it on for this
configuration set (bounces and complaints). Keep both. SES's list protects
the account; the kita-email table lets the product skip the send, log it, and
answer "why did this user not get the email".

## 5. Create the tables

```bash
DATABASE_URL=postgresql://... KITA_DB_SCHEMA=app ./scripts/apply-schema.sh
```

Safe to re-run.

## 6. Give the app permission to send

The app needs `ses:SendEmail` on the identity and the configuration set,
from one address only. Fill `infra/iam-send-policy.template.json`
(`{{AWS_ACCOUNT_ID}}`, `{{AWS_REGION}}`, `{{SENDING_DOMAIN}}`,
`{{CONFIGURATION_SET}}`, `{{FROM_ADDRESS}}` without the display name) and
attach it to the Lambda role, ECS task role or instance profile. Never
put access keys in `.env`.

## 7. Test with the SES mailbox simulator

While the account is still in the sandbox, you can send only to verified
addresses and to the simulator. The simulator is the right test anyway. It
does not count against your reputation.

Set `ENVIRONMENT=prod` on a staging box and send to:

| Address | What happens |
|---|---|
| `success@simulator.amazonses.com` | Delivered. |
| `bounce@simulator.amazonses.com` | Hard bounce. The handler adds it to `kita_email_suppressions`. |
| `complaint@simulator.amazonses.com` | Complaint. The handler adds it with reason `complaint`. |

```bash
ENVIRONMENT=prod python -m kita_email send alert bounce@simulator.amazonses.com \
  --key test:bounce:1 --data '{"title": "Test", "message": "Bounce test"}'
```

Then check:

```sql
SELECT * FROM app.kita_email_suppressions;
SELECT idempotency_key, status, feedback FROM app.kita_email_sends ORDER BY created_at DESC LIMIT 5;
```

Remove the simulator rows afterwards with `python -m kita_email unsuppress <address>`.

## 8. Leave the sandbox

New SES accounts are in the sandbox: 200 emails a day, and only to verified
addresses. Ask for production access once steps 1 to 7 work.

Console: SES, Account dashboard, Request production access. Or:

```bash
aws sesv2 put-account-details \
  --production-access-enabled \
  --mail-type TRANSACTIONAL \
  --website-url https://acme.example \
  --contact-language EN \
  --use-case-description "$(cat use-case.txt)"
```

AWS reads the use case. Say what you send, to whom, and how you handle
bounces. A description that works:

> Acme sends transactional email only: sign-in links, payment receipts,
> account alerts and "your report is ready" notices. Every recipient is a
> registered user who asked for the action that triggers the email. We send
> no marketing mail from this domain. Bounces and complaints go through a
> configuration set to SNS; permanent bounces and complaints are added to a
> suppression list and never mailed again. The SES account-level suppression
> list is also on. Expected volume: about N emails a day.

The answer usually arrives within 24 hours. If AWS asks for more, answer the
exact question and resubmit. The sandbox is per region.

## 9. Before the first real send

- [ ] Identity **Verified**, DKIM **Successful**, MAIL FROM **Success**.
- [ ] DMARC record published.
- [ ] Out of the sandbox in this region.
- [ ] Feedback subscriber confirmed (SNS console: subscription status "Confirmed").
- [ ] Simulator bounce and complaint landed in `kita_email_suppressions`.
- [ ] `ENVIRONMENT=prod` only on the production runtime.
- [ ] SES reputation alarms: CloudWatch on `Reputation.BounceRate` (alarm at
      5%) and `Reputation.ComplaintRate` (alarm at 0.1%). SES pauses accounts
      at 10% bounces or 0.5% complaints.
