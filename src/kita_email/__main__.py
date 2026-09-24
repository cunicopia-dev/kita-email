"""Command line for cron boxes and quick checks.

    python -m kita_email preview <template> --data '{"login_url": "..."}'
    python -m kita_email send <template> <to> --key <idempotency_key> --data '{...}'
    python -m kita_email suppress <email> [--detail "why"]
    python -m kita_email unsuppress <email>

All settings come from the environment (.env.example). `send` obeys the same
rule as the library: outside ENVIRONMENT=prod it writes to the outbox.
"""
import argparse
import json
import sys

from .config import EmailConfig
from .mailer import Mailer
from .providers import OutboundEmail, OutboxProvider
from .render import Renderer
from .store import PostgresStore


def _data(raw: str) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SystemExit("--data must be a JSON object")
    return data


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="kita_email")
    sub = p.add_subparsers(dest="cmd", required=True)

    pv = sub.add_parser("preview", help="render to the outbox; no sent-log, no send")
    pv.add_argument("template")
    pv.add_argument("--data", default="{}")
    pv.add_argument("--to", default="preview@example.com")

    sd = sub.add_parser("send", help="idempotent send (outbox outside prod)")
    sd.add_argument("template")
    sd.add_argument("to")
    sd.add_argument("--key", required=True, help="idempotency key")
    sd.add_argument("--data", default="{}")

    sp = sub.add_parser("suppress", help="add an address to the suppression list")
    sp.add_argument("email")
    sp.add_argument("--detail", default=None)

    us = sub.add_parser("unsuppress", help="remove an address from the suppression list")
    us.add_argument("email")

    args = p.parse_args(argv)

    if args.cmd == "preview":
        cfg = EmailConfig()
        r = Renderer(cfg.template_dir, cfg.brand).render(
            args.template, _data(args.data), args.to)
        ref = OutboxProvider(cfg.outbox_dir).send(OutboundEmail(
            cfg.from_address, args.to, r.subject, r.html, r.text,
            idempotency_key=f"preview-{args.template}", template=args.template))
        print(json.dumps({"subject": r.subject, "written": ref}))
        return 0

    if args.cmd == "send":
        res = Mailer.from_env().send(args.template, args.to, _data(args.data), args.key)
        print(json.dumps(res.__dict__, default=str))
        return 0 if res.ok or res.status == "in_flight" else 1

    # The suppression list only means something in a real database.
    cfg = EmailConfig()
    if not cfg.database_url:
        raise SystemExit("suppress/unsuppress need DATABASE_URL")
    store = PostgresStore(cfg.database_url, cfg.db_schema)
    if args.cmd == "suppress":
        print(json.dumps(store.suppress(args.email, "manual", args.detail), default=str))
        return 0
    if args.cmd == "unsuppress":
        removed = store.unsuppress(args.email)
        print(json.dumps({"email": args.email, "removed": removed}))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
