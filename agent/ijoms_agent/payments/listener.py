"""Registers the payment turn listener on import (web and worker both import this module when
ENABLE_PAYSTACK is on). The listener only enqueues jobs, so the turn is not slowed."""

from __future__ import annotations

from .. import events
from .flow import on_turn

events.add_turn_listener(on_turn)

__all__ = ["on_turn"]
