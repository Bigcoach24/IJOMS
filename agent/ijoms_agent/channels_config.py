"""Per-business channel config (``channels.json``), the demo/test/live safety switch, secrets and limits.

Architecture: docs/agent/ARCHITECTURE_PHASE2_3.md sections 2, 5 and 9.

``<data_dir>/<business_id>/channels.json`` is optional; an absent file means mode ``demo``. Secrets are
NEVER in that file: they come from the environment, namespaced per business:

    WHATSAPP_TOKEN__<ID>      one per business
    PAYSTACK_SECRET__<ID>     one per business (or the shared PAYSTACK_SECRET when the business uses a
                              Paystack subaccount)
    WHATSAPP_APP_SECRET       shared (one Meta app)
    WHATSAPP_VERIFY_TOKEN     shared

``<ID>`` is the business id in capitals with ``-`` written as ``_`` (``glow-ng`` -> ``GLOW_NG``).
Secret values are held as ``pydantic.SecretStr``: repr, str and logs show only ``**********``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from .config import Settings, load_settings
from .logging_setup import LOGGER_NAME, get_logger, log_event
from .models import BUSINESS_ID_RE

logger = get_logger(f"{LOGGER_NAME}.channels")

CHANNELS_FILE = "channels.json"
Mode = Literal["demo", "test", "live"]
MODES: tuple[str, ...] = ("demo", "test", "live")
E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
# Required for live (every reminder kind and the payment messages).
TEMPLATE_KINDS = ("followup_enquiry", "followup_unfinished_order", "reorder_reminder",
                  "payment_link", "order_paid")
# Optional keys: handover_alert (a notice to the business's handover contact outside the 24-hour
# window; required for live when handover.whatsapp_notify_e164 is set) and order_expired (the
# "payment link closed" note to a customer outside the window).
OPTIONAL_TEMPLATE_KINDS = ("handover_alert", "order_expired")
ALL_TEMPLATE_KINDS = TEMPLATE_KINDS + OPTIONAL_TEMPLATE_KINDS
# Meta shows only JPEG and PNG in image messages.
WHATSAPP_IMAGE_EXTS = (".jpg", ".jpeg", ".png")
# Optional Policies fields (models.py) that live mode requires. Demo data ships placeholder wording
# that starts with PLACEHOLDER_MARKER; the live check refuses it until the business's own approved
# text replaces it.
POLICY_CONSENT_FIELD = "consent_text"
POLICY_PRIVACY_FIELD = "privacy_text"
PLACEHOLDER_MARKER = "[PLACEHOLDER]"
# Global default for the per-business rate limit (no global equivalent exists in config.py).
DEFAULT_BUSINESS_RATE_LIMIT_PER_MIN = 60
BUSINESS_RATE_LIMIT_ENV = "BUSINESS_RATE_LIMIT_PER_MIN"


class ChannelsConfigError(Exception):
    """channels.json exists but cannot be read or is invalid."""


class StartupRefused(RuntimeError):
    """A business must not start in its configured mode (key/mode mismatch, live not ready)."""


# --------------------------------------------------------------------------- models (section 5)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _e164(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    if not E164_RE.fullmatch(v):
        raise ValueError(f"{v!r} is not an international number like +2348031234567")
    return v


class WhatsAppTemplates(_Strict):
    followup_enquiry: str | None = None
    followup_unfinished_order: str | None = None
    reorder_reminder: str | None = None
    payment_link: str | None = None
    order_paid: str | None = None
    handover_alert: str | None = None  # optional (see OPTIONAL_TEMPLATE_KINDS)
    order_expired: str | None = None  # optional

    def missing(self) -> list[str]:
        """The REQUIRED template keys that have no name (optional keys are never listed)."""
        return [k for k in TEMPLATE_KINDS if not getattr(self, k)]


class WhatsAppConfig(_Strict):
    phone_number_id: str | None = None
    waba_id: str | None = None
    display_phone: str | None = None
    test_recipients: list[str] = Field(default_factory=list)
    templates: WhatsAppTemplates = Field(default_factory=WhatsAppTemplates)
    language_code: str = "en"

    @field_validator("display_phone")
    @classmethod
    def _display(cls, v: str | None) -> str | None:
        return _e164(v)

    @field_validator("test_recipients")
    @classmethod
    def _recipients(cls, v: list[str]) -> list[str]:
        out = [_e164(x) for x in v]
        if None in out:
            raise ValueError("test_recipients must not contain empty entries")
        if len(set(out)) != len(out):
            raise ValueError("test_recipients has duplicates")
        return [x for x in out if x]


class PaystackConfig(_Strict):
    enabled: bool = False
    subaccount: str | None = None
    callback_url: str | None = None

    @field_validator("callback_url")
    @classmethod
    def _https(cls, v: str | None) -> str | None:
        if v and not v.startswith("https://"):
            raise ValueError("callback_url must start with https://")
        return v or None


class RemindersConfig(_Strict):
    followup_enquiry_after_h: int = Field(default=24, ge=1, le=24 * 30)
    followup_order_after_h: int = Field(default=6, ge=1, le=24 * 30)
    max_followups: int = Field(default=1, ge=0, le=5)
    quiet_hours: tuple[str, str] = ("21:00", "08:00")
    timezone: str = Field(default="Africa/Lagos", min_length=1)

    @field_validator("quiet_hours")
    @classmethod
    def _hours(cls, v: tuple[str, str]) -> tuple[str, str]:
        for t in v:
            if not HHMM_RE.fullmatch(t):
                raise ValueError(f"quiet_hours {t!r} must be HH:MM (24-hour)")
        return v


class HandoverConfig(_Strict):
    whatsapp_notify_e164: str | None = None
    email: str | None = None

    @field_validator("whatsapp_notify_e164")
    @classmethod
    def _wa(cls, v: str | None) -> str | None:
        return _e164(v)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        if v and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
            raise ValueError(f"{v!r} is not an email address")
        return v or None

    @property
    def is_set(self) -> bool:
        return bool(self.whatsapp_notify_e164 or self.email)


class LimitsConfig(_Strict):
    daily_ai_call_cap: int | None = Field(default=None, ge=1)
    rate_limit_per_min: int | None = Field(default=None, ge=1)


class ChannelsConfig(_Strict):
    mode: Mode = "demo"
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    paystack: PaystackConfig = Field(default_factory=PaystackConfig)
    reminders: RemindersConfig = Field(default_factory=RemindersConfig)
    handover: HandoverConfig = Field(default_factory=HandoverConfig)
    limits: LimitsConfig | None = None
    live_approved_by: str | None = None
    live_approved_at: datetime | None = None


def skeleton() -> ChannelsConfig:
    """The demo-mode file ``add-business`` writes: every field present, nothing filled in."""
    return ChannelsConfig()


# --------------------------------------------------------------------------- loading / saving


def _data_dir(data_dir: Path | str | None) -> Path:
    return Path(data_dir) if data_dir is not None else load_settings().data_dir


def _folder(business_id: str, data_dir: Path | str | None) -> Path:
    if not isinstance(business_id, str) or not BUSINESS_ID_RE.fullmatch(business_id):
        raise ChannelsConfigError(f"invalid business id: {business_id!r}")
    return _data_dir(data_dir) / business_id


def channels_path(business_id: str, data_dir: Path | str | None = None) -> Path:
    return _folder(business_id, data_dir) / CHANNELS_FILE


def load_channels(business_id: str, data_dir: Path | str | None = None) -> ChannelsConfig:
    """The business's channel config. An absent channels.json means mode demo."""
    path = channels_path(business_id, data_dir)
    if not path.is_file():
        return ChannelsConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise ChannelsConfigError(f"{business_id}/{CHANNELS_FILE}: cannot read JSON ({e})") from e
    try:
        return ChannelsConfig.model_validate(raw)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(x) for x in err['loc']) or 'file'}: {err['msg'].removeprefix('Value error, ')}"
            for err in e.errors())
        raise ChannelsConfigError(f"{business_id}/{CHANNELS_FILE}: {problems}") from e


def save_channels(business_id: str, cfg: ChannelsConfig, data_dir: Path | str | None = None) -> Path:
    """Write channels.json atomically (temp file then replace)."""
    path = channels_path(business_id, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".channels-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    log_event(logger, "channels_config_saved", business_id=business_id, mode=cfg.mode)
    return path


def business_ids(data_dir: Path | str | None = None) -> list[str]:
    root = _data_dir(data_dir)
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and BUSINESS_ID_RE.fullmatch(p.name))


# --------------------------------------------------------------------------- secrets


def env_suffix(business_id: str) -> str:
    """``glow-ng`` -> ``GLOW_NG`` (env names cannot hold '-')."""
    return business_id.upper().replace("-", "_")


def whatsapp_token_env(business_id: str) -> str:
    return f"WHATSAPP_TOKEN__{env_suffix(business_id)}"


def paystack_secret_env(business_id: str) -> str:
    return f"PAYSTACK_SECRET__{env_suffix(business_id)}"


SHARED_PAYSTACK_ENV = "PAYSTACK_SECRET"
WHATSAPP_APP_SECRET_ENV = "WHATSAPP_APP_SECRET"
WHATSAPP_VERIFY_TOKEN_ENV = "WHATSAPP_VERIFY_TOKEN"


def _secret(env: Mapping[str, str], name: str) -> SecretStr | None:
    value = (env.get(name) or "").strip()
    return SecretStr(value) if value else None


def _mask(s: SecretStr | None) -> str:
    return "<missing>" if s is None else "'**********'"


@dataclass(frozen=True, repr=False)
class BusinessSecrets:
    """One business's secrets. Values are SecretStr; repr shows only set/missing and the key kind."""

    business_id: str
    whatsapp_token: SecretStr | None = None
    paystack_secret: SecretStr | None = None
    paystack_source: str | None = None  # env var name the Paystack key came from (a name, not a value)
    whatsapp_app_secret: SecretStr | None = None
    whatsapp_verify_token: SecretStr | None = None

    @property
    def paystack_key_kind(self) -> Literal["test", "live", "unknown", "missing"]:
        if self.paystack_secret is None:
            return "missing"
        v = self.paystack_secret.get_secret_value()
        if v.startswith("sk_test_"):
            return "test"
        if v.startswith("sk_live_"):
            return "live"
        return "unknown"

    def __repr__(self) -> str:
        return (f"BusinessSecrets(business_id={self.business_id!r}, "
                f"whatsapp_token={_mask(self.whatsapp_token)}, "
                f"paystack_secret={_mask(self.paystack_secret)} [{self.paystack_key_kind}], "
                f"whatsapp_app_secret={_mask(self.whatsapp_app_secret)}, "
                f"whatsapp_verify_token={_mask(self.whatsapp_verify_token)})")

    __str__ = __repr__


def resolve_secrets(business_id: str, cfg: ChannelsConfig | None = None,
                    environ: Mapping[str, str] | None = None) -> BusinessSecrets:
    """Read this business's secrets from the environment. Never reads another business's names.

    The shared ``PAYSTACK_SECRET`` is used only when the business has no own key AND its config names
    a Paystack subaccount (architecture section 5).
    """
    env = os.environ if environ is None else environ
    if not BUSINESS_ID_RE.fullmatch(business_id or ""):
        raise ChannelsConfigError(f"invalid business id: {business_id!r}")
    own = paystack_secret_env(business_id)
    paystack = _secret(env, own)
    source: str | None = own if paystack else None
    if paystack is None and cfg is not None and cfg.paystack.subaccount:
        paystack = _secret(env, SHARED_PAYSTACK_ENV)
        source = SHARED_PAYSTACK_ENV if paystack else None
    return BusinessSecrets(
        business_id=business_id,
        whatsapp_token=_secret(env, whatsapp_token_env(business_id)),
        paystack_secret=paystack,
        paystack_source=source,
        whatsapp_app_secret=_secret(env, WHATSAPP_APP_SECRET_ENV),
        whatsapp_verify_token=_secret(env, WHATSAPP_VERIFY_TOKEN_ENV),
    )


# --------------------------------------------------------------------------- readiness


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str  # what was found (never a secret value)
    fix: str = ""  # plain-English fix; empty when ok
    # True when the check failed ONLY because a secret is not set in this environment (secrets live
    # on Fly, not on the developer's machine): ``set-mode --defer-secret-checks`` may skip these, and
    # the startup gate enforces them on Fly. A secret that is set but WRONG is never deferrable.
    secret_missing: bool = False


@dataclass
class ReadinessReport:
    business_id: str
    mode: str  # current mode in channels.json
    target: str  # the mode the checks were run for (test or live)
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def get(self, name: str) -> Check | None:
        return next((c for c in self.checks if c.name == name), None)

    def ok_except(self, *names: str) -> bool:
        return all(c.ok for c in self.checks if c.name not in names)

    @property
    def missing_secrets(self) -> list[Check]:
        """Failed checks whose only problem is an absent secret (deferrable to startup on Fly)."""
        return [c for c in self.checks if not c.ok and c.secret_missing]

    def ok_except_missing_secrets(self, *names: str) -> bool:
        return all(c.ok or c.secret_missing for c in self.checks if c.name not in names)

    def render(self) -> str:
        lines = [f"{self.business_id}: mode {self.mode}, checks for {self.target}"]
        for c in self.checks:
            lines.append(f"  [{'PASS' if c.ok else 'FAIL'}] {c.name}: {c.detail}")
            if not c.ok and c.fix:
                lines.append(f"         fix: {c.fix}")
        n = len(self.failed)
        lines.append(f"{'READY' if n == 0 else f'NOT READY: {n} check(s) to fix'} for {self.target}")
        return "\n".join(lines)


def _policies_raw(folder: Path) -> dict[str, object] | None:
    try:
        data = json.loads((folder / "policies.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _non_whatsapp_images(folder: Path) -> list[str]:
    """SKUs whose product image is set but is not a JPEG/PNG (e.g. the demo's SVG drawings)."""
    try:
        data = json.loads((folder / "products.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    out = []
    for p in data if isinstance(data, list) else []:
        image = p.get("image") if isinstance(p, dict) else None
        if isinstance(image, str) and image.strip() and not (
                image.strip().lower().split("?", 1)[0].endswith(WHATSAPP_IMAGE_EXTS)):
            out.append(str(p.get("sku") or "?"))
    return out


def _phone_ids_elsewhere(business_id: str, root: Path) -> dict[str, str]:
    """phone_number_id -> business id, for every OTHER business with a readable channels.json."""
    out: dict[str, str] = {}
    for other in business_ids(root):
        if other == business_id:
            continue
        try:
            pid = load_channels(other, root).whatsapp.phone_number_id
        except ChannelsConfigError:
            continue
        if pid:
            out[pid] = other
    return out


def validate_business(business_id: str, *, target: str | None = None,
                      data_dir: Path | str | None = None,
                      environ: Mapping[str, str] | None = None) -> ReadinessReport:
    """Every readiness check for ``target`` (test or live; default: the current mode, or live when the
    business is in demo), each with pass/fail and a plain-English fix. Reads nothing but this
    business's config, its own secret names, the shared secrets and other businesses' phone ids."""
    root = _data_dir(data_dir)
    folder = _folder(business_id, root)
    report = ReadinessReport(business_id=business_id, mode="demo", target=target or "live")
    add = report.checks.append

    try:
        cfg = load_channels(business_id, root)
        add(Check("channels.json valid", True,
                  "present and valid" if (folder / CHANNELS_FILE).is_file() else "absent (demo)"))
    except ChannelsConfigError as e:
        add(Check("channels.json valid", False, str(e),
                  f"Correct {business_id}/{CHANNELS_FILE} (compare agent/templates/channels.json)."))
        return report
    report.mode = cfg.mode
    tgt = target or (cfg.mode if cfg.mode in ("test", "live") else "live")
    if tgt not in ("test", "live"):
        raise ValueError("target must be test or live")
    report.target = tgt
    env = os.environ if environ is None else environ
    sec = resolve_secrets(business_id, cfg, env)

    # Paystack key kind
    want = "sk_live_" if tgt == "live" else "sk_test_"
    kind = sec.paystack_key_kind
    if not cfg.paystack.enabled:
        add(Check("paystack key", True, "Paystack is disabled for this business; no key needed"))
    elif kind == tgt:
        add(Check("paystack key", True, f"{tgt} key set ({sec.paystack_source})"))
    else:
        found = {"missing": "no key set", "unknown": "a key that is neither sk_test_ nor sk_live_",
                 "test": "a TEST key (sk_test_)", "live": "a LIVE key (sk_live_)"}[kind]
        add(Check("paystack key", False, f"{tgt} mode needs a {want} key; found {found}",
                  f"Set the Fly secret {paystack_secret_env(business_id)} to the business's "
                  f"{want}... key from the Paystack dashboard (Settings > API keys).",
                  secret_missing=kind == "missing"))

    # WhatsApp secrets and number
    add(Check("whatsapp token", sec.whatsapp_token is not None,
              "set" if sec.whatsapp_token else "missing",
              "" if sec.whatsapp_token else
              f"Set the Fly secret {whatsapp_token_env(business_id)} to the business's permanent "
              "WhatsApp system-user token.", secret_missing=sec.whatsapp_token is None))
    for name, val, env_name in (("whatsapp app secret", sec.whatsapp_app_secret, WHATSAPP_APP_SECRET_ENV),
                                ("whatsapp verify token", sec.whatsapp_verify_token,
                                 WHATSAPP_VERIFY_TOKEN_ENV)):
        add(Check(name, val is not None, "set" if val else "missing",
                  "" if val else f"Set the shared Fly secret {env_name} (from the Meta app settings).",
                  secret_missing=val is None))

    pid = cfg.whatsapp.phone_number_id
    if not pid:
        add(Check("phone_number_id unique", False, "whatsapp.phone_number_id is empty",
                  "Copy the phone number ID from Meta (WhatsApp > API setup) into "
                  "whatsapp.phone_number_id."))
    else:
        clash = _phone_ids_elsewhere(business_id, root).get(pid)
        add(Check("phone_number_id unique", clash is None,
                  f"also used by business {clash!r}" if clash else "not used by any other business",
                  "" if clash is None else
                  "Each business needs its own WhatsApp number. Fix whatsapp.phone_number_id in one "
                  "of the two channels.json files."))

    # env-name collision (e.g. "glow-ng" and "glow_ng" would share WHATSAPP_TOKEN__GLOW_NG)
    twins = [o for o in business_ids(root) if o != business_id and env_suffix(o) == env_suffix(business_id)]
    add(Check("secret names unique", not twins,
              f"shares secret names with {twins}" if twins else f"secrets use suffix __{env_suffix(business_id)}",
              "" if not twins else "Rename one business: ids that differ only by '-' and '_' would "
              "share secrets."))

    missing_t = cfg.whatsapp.templates.missing()
    add(Check("templates named", not missing_t,
              "all reminder templates named" if not missing_t else f"missing {missing_t}",
              "" if not missing_t else
              "Create and get approval for these WhatsApp templates in Meta, then put their names in "
              f"whatsapp.templates: {', '.join(missing_t)}."))

    add(Check("handover contact", cfg.handover.is_set,
              "set" if cfg.handover.is_set else "no handover contact",
              "" if cfg.handover.is_set else
              "Set handover.whatsapp_notify_e164 (e.g. +2348031234567) or handover.email to the person "
              "who takes over conversations."))

    svg = _non_whatsapp_images(folder)
    add(Check("product images", not svg,
              "every product image is JPEG or PNG (or none)" if not svg else
              f"{len(svg)} product image(s) WhatsApp cannot show: {', '.join(svg[:5])}"
              + (" ..." if len(svg) > 5 else ""),
              "" if not svg else
              "WhatsApp (Meta) only accepts JPEG and PNG pictures, not SVG. Re-run the importer with "
              "--images pointing at .jpg or .png photos of these products (or remove the image), "
              "then re-run validate."))

    if tgt == "live" and cfg.handover.whatsapp_notify_e164:
        has = bool(cfg.whatsapp.templates.handover_alert)
        add(Check("handover alert template", has,
                  "named" if has else "handover.whatsapp_notify_e164 is set but "
                  "whatsapp.templates.handover_alert is empty",
                  "" if has else
                  "Create and get approval in Meta for a utility template with ONE body variable "
                  "(the notice), then put its name in whatsapp.templates.handover_alert. Without it "
                  "the handover contact gets nothing when they have not messaged the business number "
                  "in the last 24 hours."))

    if tgt == "test":
        n = len(cfg.whatsapp.test_recipients)
        add(Check("test recipients", n > 0, f"{n} allow-listed number(s)",
                  "" if n else "Add at least one tester's number to whatsapp.test_recipients "
                  "(and to the Meta test number's allowed list)."))

    if tgt == "live":
        pol = _policies_raw(folder)
        for fld, what in ((POLICY_CONSENT_FIELD, "consent"), (POLICY_PRIVACY_FIELD, "privacy")):
            val = pol.get(fld) if pol else None
            present = isinstance(val, str) and bool(val.strip())
            placeholder = present and PLACEHOLDER_MARKER.lower() in str(val).lower()
            ok = present and not placeholder
            detail = ("present in policies.json" if ok else
                      f"policies.json {fld!r} is still the placeholder wording" if placeholder else
                      f"policies.json has no {fld!r} field")
            add(Check(f"{what} text", ok, detail,
                      "" if ok else
                      f"Put the business's own approved {what} wording in '{fld}' in policies.json "
                      f"(a plain sentence, without {PLACEHOLDER_MARKER}), then re-run validate."))
        approved = bool(cfg.live_approved_by and cfg.live_approved_at)
        add(Check("live approval", approved,
                  f"approved by {cfg.live_approved_by} at {cfg.live_approved_at.isoformat()}"
                  if approved and cfg.live_approved_at else "not approved",
                  "" if approved else
                  f"Run: python -m ijoms_agent.admin set-mode {business_id} live --approved-by NAME"))

    log_event(logger, "channels_validated", business_id=business_id, target=tgt,
              failed=len(report.failed), checks=len(report.checks))
    return report


# --------------------------------------------------------------------------- startup gate


def assert_startable(business_id: str, *, data_dir: Path | str | None = None,
                     environ: Mapping[str, str] | None = None) -> ChannelsConfig:
    """Return the config if the business may start in its mode; raise ``StartupRefused`` otherwise.

    - demo: always startable.
    - test: refused with a live Paystack key (sk_live_).
    - live: refused with a test key (sk_test_), and refused unless every live check passes.
    """
    root = _data_dir(data_dir)
    try:
        cfg = load_channels(business_id, root)
    except ChannelsConfigError as e:
        raise StartupRefused(str(e)) from e
    if cfg.mode == "demo":
        return cfg
    sec = resolve_secrets(business_id, cfg, os.environ if environ is None else environ)
    kind = sec.paystack_key_kind
    if cfg.mode == "test" and kind == "live":
        log_event(logger, "startup_refused", logging.ERROR, business_id=business_id, mode="test",
                  reason="live_key_in_test")
        raise StartupRefused(f"{business_id}: mode test but the Paystack key is a LIVE key (sk_live_). "
                             f"Set {paystack_secret_env(business_id)} to an sk_test_ key.")
    if cfg.mode == "live":
        if kind == "test":
            log_event(logger, "startup_refused", logging.ERROR, business_id=business_id, mode="live",
                      reason="test_key_in_live")
            raise StartupRefused(f"{business_id}: mode live but the Paystack key is a TEST key "
                                 f"(sk_test_). Set {paystack_secret_env(business_id)} to an sk_live_ key.")
        report = validate_business(business_id, target="live", data_dir=root, environ=environ)
        if not report.ok:
            log_event(logger, "startup_refused", logging.ERROR, business_id=business_id, mode="live",
                      reason="not_ready", failed=len(report.failed))
            names = ", ".join(c.name for c in report.failed)
            raise StartupRefused(f"{business_id}: mode live but not ready ({names}). "
                                 f"Run: python -m ijoms_agent.admin validate {business_id}")
    return cfg


def assert_all_startable(data_dir: Path | str | None = None,
                         environ: Mapping[str, str] | None = None) -> dict[str, ChannelsConfig]:
    root = _data_dir(data_dir)
    return {bid: assert_startable(bid, data_dir=root, environ=environ) for bid in business_ids(root)}


# --------------------------------------------------------------------------- per-business limits


@dataclass(frozen=True)
class EffectiveLimits:
    daily_ai_call_cap: int
    rate_limit_per_min: int


def default_business_rate_limit(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = (env.get(BUSINESS_RATE_LIMIT_ENV) or "").strip()
    try:
        v = int(raw)
    except ValueError:
        return DEFAULT_BUSINESS_RATE_LIMIT_PER_MIN
    return v if v > 0 else DEFAULT_BUSINESS_RATE_LIMIT_PER_MIN


def effective_limits(business_id: str, settings: Settings | None = None, *,
                     data_dir: Path | str | None = None, cfg: ChannelsConfig | None = None,
                     environ: Mapping[str, str] | None = None) -> EffectiveLimits:
    """The business's override from channels.json ``limits``, else the global default
    (``DAILY_AI_CALL_CAP`` and ``BUSINESS_RATE_LIMIT_PER_MIN``, default 60)."""
    settings = settings or load_settings()
    if cfg is None:
        cfg = load_channels(business_id, data_dir if data_dir is not None else settings.data_dir)
    lim = cfg.limits or LimitsConfig()
    return EffectiveLimits(
        daily_ai_call_cap=lim.daily_ai_call_cap or settings.daily_ai_call_cap,
        rate_limit_per_min=lim.rate_limit_per_min or default_business_rate_limit(environ),
    )
