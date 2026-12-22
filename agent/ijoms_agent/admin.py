"""Vendor onboarding and operations CLI.

    python -m ijoms_agent.admin add-business --source <folder> --business-id <id> [--images <folder>]
    python -m ijoms_agent.admin validate <id> [--for test|live]
    python -m ijoms_agent.admin set-mode <id> demo|test|live [--approved-by NAME] [--defer-secret-checks]
    python -m ijoms_agent.admin list
    python -m ijoms_agent.admin export-orders <id> --since YYYY-MM-DD [--out file.csv]
    python -m ijoms_agent.admin optout <id> <phone>
    python -m ijoms_agent.admin delete-customer <id> <phone> --yes
    python -m ijoms_agent.admin payments-status <id> [--since YYYY-MM-DD]

Where each command runs. ``channels.json`` is part of the repo and is baked into the Docker image;
secrets (WHATSAPP_TOKEN__<ID>, PAYSTACK_SECRET__<ID>, ...) exist only as Fly secrets. So:
  * ``set-mode`` runs on the DEVELOPER'S machine: it edits agent/data/businesses/<id>/channels.json in
    the repo, which is then committed and deployed. The secrets are usually not on that machine:
    ``--defer-secret-checks`` runs every non-secret check, records the approval, and leaves the
    secret checks to the startup gate on Fly (``channels_config.assert_all_startable``: the web and
    worker processes refuse to start a business whose mode, keys or approvals do not match).
    Without the flag, missing secrets refuse the switch with that hint.
  * ``validate`` runs in both places; on Fly, where the secrets are, it gives the full answer:
    ``fly ssh console -C "python -m ijoms_agent.admin validate <id> --for live"``.

Every command takes ``--data-dir`` (default: the DATA_DIR setting). The last three need storage: they
work through the small ``OrdersRepo`` / ``CustomersRepo`` protocols below. ``StorageAdapter`` maps
them onto the real repositories (``ijoms_agent.repos``); with STORE=postgres and DATABASE_URL set,
``main`` installs it automatically (``configure_repos(postgres_factory(settings))``). Tests pass
``repos=`` or call ``configure_repos``. Phone numbers are never logged and are printed masked.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import inspect
import json
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol, Sequence, TextIO

from . import channels_config as cc
from . import demo_readiness, importer
from .config import Settings, load_settings
from .logging_setup import LOGGER_NAME, get_logger, log_event
from .models import BUSINESS_ID_RE, normalise_ng_phone

logger = get_logger(f"{LOGGER_NAME}.admin")

ORDER_EXPORT_COLUMNS = ["order_id", "created_at", "status", "mode", "items", "subtotal_ngn",
                        "delivery_fee_ngn", "total_ngn", "paystack_reference", "paid_at"]


# --------------------------------------------------------------------------- storage seams


class OrdersRepo(Protocol):
    def export(self, business_id: str, since: date) -> Any:
        """Orders of ``business_id`` created on or after ``since`` (UTC), as an iterable of mappings
        with at least the ORDER_EXPORT_COLUMNS keys. May be sync or async (awaitable)."""
        ...


class CustomersRepo(Protocol):
    def opt_out(self, business_id: str, phone_e164: str) -> Any:
        """Opt the customer out of reminders and marketing; returns True if a customer was found.
        May be sync or async."""
        ...

    def delete_pii(self, business_id: str, phone_e164: str) -> Any:
        """Remove the customer's PII, keeping anonymised order totals; returns True if found.
        May be sync or async."""
        ...


@dataclass
class Repos:
    orders: OrdersRepo
    customers: CustomersRepo


_repo_factory: Callable[[], Repos] | None = None


def configure_repos(factory: Callable[[], Repos] | None) -> None:
    """Install the function that builds the real repos (the lead wires db.py/repos here)."""
    global _repo_factory
    _repo_factory = factory


# --------------------------------------------------------------------------- adapter to the real repos


class StorageAdapter:
    """``OrdersRepo`` + ``CustomersRepo`` over ``ijoms_agent.repos.Repos``.

    ``open_repos`` is a zero-argument function returning an async context manager that yields a
    ``repos.Repos``; each command opens it, works, and closes it inside ONE event loop (the CLI runs
    every call with its own ``asyncio.run``, so a pool cannot be shared across calls).

    - export:     ``orders.list_since`` from 00:00 UTC of ``since``.
    - opt_out:    every customer with that phone in that business is opted out of reminders and
                  marketing, and their planned reminders are cancelled (reason ``opted_out``).
    - delete_pii: for each such customer: planned reminders cancelled, every job payload of theirs
                  reduced to ids (phone, name and message text removed), their linked sessions deleted
                  (when the store supports it), name/phone/channel id erased; then name, phone and
                  address are stripped from their orders (and any order carrying that phone).
                  Totals stay. Returns True if anything was found.
    """

    def __init__(self, open_repos: Callable[[], AbstractAsyncContextManager[Any]]) -> None:
        self._open = open_repos

    async def export(self, business_id: str, since: date) -> list[dict[str, Any]]:
        start = datetime(since.year, since.month, since.day, tzinfo=timezone.utc)
        async with self._open() as r:
            orders = await r.orders.list_since(business_id, start)
        return [{"business_id": o.business_id, **{c: getattr(o, c) for c in ORDER_EXPORT_COLUMNS}}
                for o in orders]

    async def opt_out(self, business_id: str, phone_e164: str) -> bool:
        async with self._open() as r:
            found = await r.customers.find_by_phone(business_id, phone_e164)
            for c in found:
                await r.customers.opt_out(business_id, c.customer_id)
                await r.reminders.cancel_for_customer(business_id, c.customer_id, "opted_out")
        return bool(found)

    async def delete_pii(self, business_id: str, phone_e164: str) -> bool:
        async with self._open() as r:
            found = await r.customers.find_by_phone(business_id, phone_e164)
            for c in found:
                await r.reminders.cancel_for_customer(business_id, c.customer_id, "customer_erased")
                wa_ids = {x for x in (c.channel_user_id, (c.phone_e164 or "").lstrip("+")) if x.isdigit()}
                for wa_id in wa_ids or {None}:  # queued/finished job payloads: phone, name, text
                    await r.jobs.redact_for_customer(business_id, customer_id=c.customer_id, wa_id=wa_id)
                drop_sessions = getattr(r.sessions, "delete_for_customer", None)
                if callable(drop_sessions):
                    await drop_sessions(business_id, c.customer_id)
                await r.customers.erase_pii(business_id, c.customer_id)
                await r.orders.erase_personal_data(business_id, customer_id=c.customer_id)
            changed = await r.orders.erase_personal_data(business_id, phone_e164=phone_e164)
        return bool(found) or changed > 0

    def as_repos(self) -> Repos:
        return Repos(orders=self, customers=self)


def postgres_factory(settings: Settings) -> Callable[[], Repos]:
    """The ``configure_repos`` factory for STORE=postgres: a fresh small pool per command."""
    from .db import Database  # noqa: PLC0415
    from .repos import postgres_repos  # noqa: PLC0415

    @asynccontextmanager
    async def open_repos() -> AsyncIterator[Any]:
        db = Database(settings.database_url, min_size=1, max_size=2)
        await db.connect()
        try:
            yield postgres_repos(db, settings)
        finally:
            await db.close()

    return lambda: StorageAdapter(open_repos).as_repos()


def _run(value: Any) -> Any:
    return asyncio.run(value) if inspect.isawaitable(value) else value


async def _collect(it: Any) -> list[Any]:
    return [x async for x in it]


def _rows(value: Any) -> list[Mapping[str, Any]]:
    value = _run(value)
    if hasattr(value, "__aiter__"):
        return asyncio.run(_collect(value))
    return list(value)


# --------------------------------------------------------------------------- helpers


class CliError(Exception):
    pass


def mask_phone(e164: str) -> str:
    return e164[:7] + "*" * max(0, len(e164) - 10) + e164[-3:] if len(e164) > 10 else "***"


def _bid(value: str) -> str:
    if not BUSINESS_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r}: lowercase letters, digits, '-' or '_'")
    return value


def _require_business(data_dir: Path, bid: str) -> None:
    if not (data_dir / bid).is_dir():
        raise CliError(f"unknown business {bid!r} (no folder {data_dir / bid})")


def _phone(value: str) -> str:
    try:
        return normalise_ng_phone(value)
    except ValueError:
        if cc.E164_RE.fullmatch(value.strip()):
            return value.strip()
        raise CliError("not a valid phone number: use +2348031234567 or 08031234567") from None


def _brand(data_dir: Path, bid: str) -> str:
    try:
        data = json.loads((data_dir / bid / "business.json").read_text(encoding="utf-8-sig"))
        return str(data.get("brand_name") or "?")
    except (OSError, ValueError, AttributeError):
        return "?"


def _repos(repos: Repos | None) -> Repos:
    if repos is not None:
        return repos
    if _repo_factory is None:
        raise CliError("storage is not configured: this command needs the database "
                       "(DATABASE_URL and STORE=postgres). Nothing was changed.")
    return _repo_factory()


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat()
    return str(v)


# --------------------------------------------------------------------------- commands


def cmd_add_business(a: argparse.Namespace, out: TextIO, **_: Any) -> int:
    folder = a.data_dir / a.business_id
    rc = importer.run(a.source, a.business_id, folder, images=a.images, public=a.public,
                      force=a.force, check_only=a.check, stream=out)
    if rc != 0 or a.check:
        return rc
    path = cc.channels_path(a.business_id, a.data_dir)
    if path.is_file():
        print(f"Kept the existing {path} (mode {cc.load_channels(a.business_id, a.data_dir).mode}).",
              file=out)
    else:
        cc.save_channels(a.business_id, cc.skeleton(), a.data_dir)
        print(f"Wrote {path} in demo mode. Fill it in, then run: "
              f"python -m ijoms_agent.admin validate {a.business_id}", file=out)
    log_event(logger, "admin_add_business", business_id=a.business_id)
    return 0


def cmd_validate(a: argparse.Namespace, out: TextIO, environ: Mapping[str, str] | None = None,
                 **_: Any) -> int:
    _require_business(a.data_dir, a.business_id)
    if a.target == "demo" or (a.target is None and cc.load_channels(a.business_id, a.data_dir).mode == "demo"):
        # A business still in demo mode is checked as the website demo; use --for live to see what a
        # real launch would still need.
        report = demo_readiness.validate_demo(a.business_id, data_dir=a.data_dir, environ=environ)
    else:
        report = cc.validate_business(a.business_id, target=a.target, data_dir=a.data_dir, environ=environ)
    print(report.render(), file=out)
    return 0 if report.ok else 1


def cmd_set_mode(a: argparse.Namespace, out: TextIO, environ: Mapping[str, str] | None = None,
                 **_: Any) -> int:
    _require_business(a.data_dir, a.business_id)
    cfg = cc.load_channels(a.business_id, a.data_dir)
    mode = a.mode
    deferred: list[cc.Check] = []
    if mode == "live":
        if not (a.approved_by or "").strip():
            raise CliError("live needs --approved-by NAME (the person approving real customers and money)")
        report = cc.validate_business(a.business_id, target="live", data_dir=a.data_dir, environ=environ)
        if not report.ok_except("live approval"):
            secrets_only = report.ok_except_missing_secrets("live approval")
            if not (secrets_only and getattr(a, "defer_secret_checks", False)):
                print(report.render(), file=out)
                if secrets_only:
                    print(SECRETS_HINT.format(names=_names(report.missing_secrets), bid=a.business_id),
                          file=out)
                print("Refused: every check above must pass before live. Nothing was changed.", file=out)
                return 1
            deferred = report.missing_secrets
        cfg = cfg.model_copy(update={"mode": "live", "live_approved_by": a.approved_by.strip(),
                                     "live_approved_at": datetime.now(timezone.utc).replace(microsecond=0)})
    else:
        if mode == "test":
            report = cc.validate_business(a.business_id, target="test", data_dir=a.data_dir,
                                          environ=environ)
            sec = cc.resolve_secrets(a.business_id, cfg, environ)
            if sec.paystack_key_kind == "live":
                print("Refused: the Paystack key for this business is a LIVE key (sk_live_); "
                      "test mode needs an sk_test_ key. Nothing was changed.", file=out)
                return 1
            if not report.ok:
                print(report.render(), file=out)
                print("Warning: test mode is set, but the business will not work until the checks "
                      "above pass.", file=out)
        # leaving live (or never live): approvals are cleared so going live needs a fresh approval
        cfg = cfg.model_copy(update={"mode": mode, "live_approved_by": None, "live_approved_at": None})
    cc.ChannelsConfig.model_validate(cfg.model_dump())  # re-check before writing
    path = cc.save_channels(a.business_id, cfg, a.data_dir)
    extra = f", approved by {cfg.live_approved_by} at {cfg.live_approved_at.isoformat()}" \
        if mode == "live" and cfg.live_approved_at else ""
    print(f"{a.business_id}: mode set to {mode}{extra} ({path}). Restart the service to apply.", file=out)
    if deferred:
        print(f"Secret checks deferred ({_names(deferred)}): they are not set on this machine and will "
              "be enforced at startup on Fly (the web and worker processes refuse to start this "
              "business in live while a secret is missing or is a test key). After deploying, confirm "
              f'with: fly ssh console -C "python -m ijoms_agent.admin validate {a.business_id} '
              '--for live"', file=out)
    print("channels.json is baked into the image: commit it and deploy (fly deploy) to apply.", file=out)
    log_event(logger, "admin_set_mode", business_id=a.business_id, mode=mode,
              deferred_secret_checks=len(deferred))
    return 0


SECRETS_HINT = (
    "The only failing checks are secrets that are not set on this machine ({names}). Secrets live on "
    "Fly, not here: set them there (fly secrets set ...), then re-run with --defer-secret-checks "
    "(every other check still runs here; the secret checks are enforced at startup on Fly), and "
    'confirm on Fly with: fly ssh console -C "python -m ijoms_agent.admin validate {bid} --for live"')


def _names(checks: list[cc.Check]) -> str:
    return ", ".join(c.name for c in checks)


def cmd_list(a: argparse.Namespace, out: TextIO, environ: Mapping[str, str] | None = None,
             **_: Any) -> int:
    ids = cc.business_ids(a.data_dir)
    if not ids:
        print(f"no businesses under {a.data_dir}", file=out)
        return 0
    rows = [("ID", "BRAND", "MODE", "READINESS")]
    for bid in ids:
        try:
            mode = cc.load_channels(bid, a.data_dir).mode
        except cc.ChannelsConfigError:
            rows.append((bid, _brand(a.data_dir, bid), "?", "channels.json invalid"))
            continue
        r = (demo_readiness.validate_demo(bid, data_dir=a.data_dir, environ=environ) if mode == "demo"
             else cc.validate_business(bid, data_dir=a.data_dir, environ=environ))
        status = f"ready for {r.target}" if r.ok else f"{len(r.failed)} to fix for {r.target}"
        rows.append((bid, _brand(a.data_dir, bid), mode, status))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip(), file=out)
    return 0


def cmd_export_orders(a: argparse.Namespace, out: TextIO, repos: Repos | None = None, **_: Any) -> int:
    _require_business(a.data_dir, a.business_id)
    try:
        since = date.fromisoformat(a.since)
    except ValueError:
        raise CliError(f"--since {a.since!r}: use YYYY-MM-DD") from None
    rows = _rows(_repos(repos).orders.export(a.business_id, since))
    for r in rows:  # defence in depth: never export another business's order
        if r.get("business_id", a.business_id) != a.business_id:
            raise CliError("the orders repository returned another business's order; nothing exported")

    def write(fh: TextIO) -> None:
        w = csv.writer(fh)
        w.writerow(ORDER_EXPORT_COLUMNS)
        for r in rows:
            w.writerow([_cell(r.get(c)) for c in ORDER_EXPORT_COLUMNS])

    if a.out:
        with Path(a.out).open("w", encoding="utf-8", newline="") as fh:
            write(fh)
        print(f"Exported {len(rows)} order(s) since {since} to {a.out}", file=out)
    else:
        write(out)
    log_event(logger, "admin_export_orders", business_id=a.business_id, count=len(rows))
    return 0


def cmd_optout(a: argparse.Namespace, out: TextIO, repos: Repos | None = None, **_: Any) -> int:
    _require_business(a.data_dir, a.business_id)
    phone = _phone(a.phone)
    found = bool(_run(_repos(repos).customers.opt_out(a.business_id, phone)))
    log_event(logger, "admin_optout", business_id=a.business_id, found=found)
    if not found:
        print(f"No customer {mask_phone(phone)} in {a.business_id}. Nothing was changed.", file=out)
        return 1
    print(f"{mask_phone(phone)} opted out of reminders and marketing in {a.business_id}.", file=out)
    return 0


def cmd_delete_customer(a: argparse.Namespace, out: TextIO, repos: Repos | None = None,
                        **_: Any) -> int:
    _require_business(a.data_dir, a.business_id)
    phone = _phone(a.phone)
    if not a.yes:
        print(f"This permanently removes the personal data of {mask_phone(phone)} in {a.business_id} "
              "(order totals are kept, anonymised). Run again with --yes to confirm.", file=out)
        return 1
    found = bool(_run(_repos(repos).customers.delete_pii(a.business_id, phone)))
    log_event(logger, "admin_delete_customer", business_id=a.business_id, found=found)
    if not found:
        print(f"No customer {mask_phone(phone)} in {a.business_id}. Nothing was changed.", file=out)
        return 1
    print(f"Personal data of {mask_phone(phone)} removed from {a.business_id}.", file=out)
    return 0


PAYMENT_STATUSES = ("pending_payment", "paid", "expired")


def cmd_payments_status(a: argparse.Namespace, out: TextIO, repos: Repos | None = None,
                        **_: Any) -> int:
    """Pending, paid and expired order counts and totals (naira) for one business."""
    _require_business(a.data_dir, a.business_id)
    try:
        since = date.fromisoformat(a.since) if a.since else date(1970, 1, 1)
    except ValueError:
        raise CliError(f"--since {a.since!r}: use YYYY-MM-DD") from None
    rows = _rows(_repos(repos).orders.export(a.business_id, since))
    counts = {s: 0 for s in PAYMENT_STATUSES}
    totals = {s: 0 for s in PAYMENT_STATUSES}
    for r in rows:
        if r.get("business_id", a.business_id) != a.business_id:
            raise CliError("the orders repository returned another business's order; nothing shown")
        st = r.get("status")
        if st in counts:
            counts[st] += 1
            totals[st] += int(r.get("total_ngn") or 0)
    label = f"since {since}" if a.since else "all time"
    print(f"Payments for {a.business_id} ({label}):", file=out)
    for st in PAYMENT_STATUSES:
        print(f"  {st:<16}{counts[st]:>6}  NGN {totals[st]:>14,}", file=out)
    log_event(logger, "admin_payments_status", business_id=a.business_id, **counts)
    return 0


# --------------------------------------------------------------------------- parser / main


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m ijoms_agent.admin",
                                 description="Onboard and operate IJOMS businesses.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", type=Path, default=None,
                        help="business data folder (default: the DATA_DIR setting)")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add-business", parents=[common], help="import templates and write channels.json")
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--business-id", required=True, type=_bid)
    p.add_argument("--images", type=Path)
    p.add_argument("--public", type=Path, default=importer.DEFAULT_PUBLIC)
    p.add_argument("--force", action="store_true")
    p.add_argument("--check", action="store_true")
    p.set_defaults(func=cmd_add_business)

    p = sub.add_parser(
        "validate", parents=[common], help="readiness checks",
        description="Readiness checks for test or live. Secrets exist only on Fly, so run it there for "
                    "the full answer: fly ssh console -C \"python -m ijoms_agent.admin validate <id> "
                    "--for live\". On your machine the secret checks fail unless the secrets are set "
                    "locally.")
    p.add_argument("business_id", type=_bid)
    p.add_argument("--for", dest="target", choices=["demo", "test", "live"], default=None,
                   help="demo = the website demo (no Meta, WhatsApp or Paystack needed); test and live = "
                        "a real business. Default: demo for a business in demo mode, else its own mode.")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser(
        "set-mode", parents=[common], help="switch demo / test / live",
        description="Run on your machine: edits agent/data/businesses/<id>/channels.json in the repo; "
                    "commit it and deploy to apply (channels.json is baked into the image). Secrets "
                    "live only on Fly: --defer-secret-checks runs every other check now and leaves the "
                    "secret checks to the startup gate on Fly.")
    p.add_argument("business_id", type=_bid)
    p.add_argument("mode", choices=list(cc.MODES))
    p.add_argument("--approved-by", default=None)
    p.add_argument("--defer-secret-checks", action="store_true",
                   help="live: when the ONLY failing checks are secrets missing on this machine, record "
                        "the approval; Fly enforces the secret checks at startup")
    p.set_defaults(func=cmd_set_mode)

    p = sub.add_parser("list", parents=[common], help="all businesses with mode and readiness")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("export-orders", parents=[common], help="orders as CSV for the vendor")
    p.add_argument("business_id", type=_bid)
    p.add_argument("--since", required=True)
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_export_orders)

    p = sub.add_parser("optout", parents=[common], help="opt a customer out of messages")
    p.add_argument("business_id", type=_bid)
    p.add_argument("phone")
    p.set_defaults(func=cmd_optout)

    p = sub.add_parser("delete-customer", parents=[common], help="remove a customer's personal data")
    p.add_argument("business_id", type=_bid)
    p.add_argument("phone")
    p.add_argument("--yes", action="store_true", help="confirm the deletion")
    p.set_defaults(func=cmd_delete_customer)

    p = sub.add_parser("payments-status", parents=[common],
                       help="pending, paid and expired order counts and totals")
    p.add_argument("business_id", type=_bid)
    p.add_argument("--since", default=None, help="YYYY-MM-DD (default: all time)")
    p.set_defaults(func=cmd_payments_status)
    return ap


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None, repos: Repos | None = None,
         environ: Mapping[str, str] | None = None) -> int:
    out = out or sys.stdout
    a = build_parser().parse_args(argv)
    settings = load_settings()  # also loads agent/.env for secrets
    if a.data_dir is None:
        a.data_dir = settings.data_dir
    if repos is None and _repo_factory is None and settings.store == "postgres" \
            and settings.database_url:
        configure_repos(postgres_factory(settings))
    try:
        return int(a.func(a, out, repos=repos, environ=environ))
    except (CliError, cc.ChannelsConfigError) as e:
        print(f"error: {e}", file=out)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
