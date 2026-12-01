"""Feature plugins: how the channel, payment and reminder packages plug into web and worker without
editing service.py or worker.py.

Packages and the setting that switches each one on (all OFF by default):

    ijoms_agent.channels   ENABLE_WHATSAPP   (Settings.enable_whatsapp)
    ijoms_agent.payments   ENABLE_PAYSTACK   (Settings.enable_paystack)
    ijoms_agent.reminders  ENABLE_REMINDERS  (Settings.enable_reminders)

Web (service.create_app): every direct submodule of an ENABLED package that defines a module-level
``router`` (a ``fastapi.APIRouter``) is imported and included, in name order. Every public
submodule of an enabled package is imported (so module-level ``events.add_turn_listener`` calls
register in the web process too); submodules whose name starts with ``_`` are skipped. A disabled package is never imported. A module that fails to import
stops the app (fail closed).

Worker (worker.load_plugins): the modules in ``worker.PLUGIN_MODULES`` that exist and whose package
is enabled are imported and their ``register(worker)`` is called. A module outside these three
packages (tests) is not gated.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Any

from .config import Settings
from .logging_setup import LOGGER_NAME, get_logger, log_event

logger = get_logger(f"{LOGGER_NAME}.plugins")

# package -> Settings attribute
FEATURE_PACKAGES: dict[str, str] = {
    "ijoms_agent.channels": "enable_whatsapp",
    "ijoms_agent.payments": "enable_paystack",
    "ijoms_agent.reminders": "enable_reminders",
}
# packages whose submodules may expose web routers
ROUTER_PACKAGES: tuple[str, ...] = ("ijoms_agent.channels", "ijoms_agent.payments",
                                    "ijoms_agent.reminders")


def feature_flag(module_name: str) -> str | None:
    """The Settings attribute gating ``module_name``, or None when it is not a feature module."""
    for pkg, flag in FEATURE_PACKAGES.items():
        if module_name == pkg or module_name.startswith(pkg + "."):
            return flag
    return None


def is_enabled(module_name: str, settings: Settings) -> bool:
    flag = feature_flag(module_name)
    return True if flag is None else bool(getattr(settings, flag))


def router_modules(settings: Settings,
                   packages: tuple[str, ...] = ROUTER_PACKAGES) -> list[tuple[str, Any]]:
    """``(module name, router)`` for every enabled submodule exposing ``router``."""
    found: list[tuple[str, Any]] = []
    for pkg_name in packages:
        if not is_enabled(pkg_name, settings):
            continue
        pkg = importlib.import_module(pkg_name)
        names = sorted(m.name for m in pkgutil.iter_modules(getattr(pkg, "__path__", []))
                       if not m.name.startswith("_"))
        for short in names:
            mod = importlib.import_module(f"{pkg_name}.{short}")
            router = getattr(mod, "router", None)
            if router is not None:
                found.append((mod.__name__, router))
        if not any(n.startswith(pkg_name + ".") for n, _ in found):
            log_event(logger, "plugin_package_has_no_router", package=pkg_name)
    return found


def include_routers(app: Any, settings: Settings,
                    packages: tuple[str, ...] = ROUTER_PACKAGES) -> list[str]:
    """Include every enabled plugin router in ``app``. Returns the module names included."""
    included = []
    for name, router in router_modules(settings, packages):
        app.include_router(router)
        included.append(name)
    log_event(logger, "plugin_routers", routers=included)
    return included


__all__ = ["FEATURE_PACKAGES", "ROUTER_PACKAGES", "feature_flag", "include_routers", "is_enabled",
           "router_modules"]
