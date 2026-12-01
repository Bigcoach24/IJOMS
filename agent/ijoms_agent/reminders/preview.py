"""Website demo: what a reorder reminder WOULD say, and when, after a simulated confirmed order.

Pure function, no side effects, no storage: safe to import from service.py on the demo
confirmation turn whatever ENABLE_REMINDERS says (nothing is planned or sent in demo).
"""

from __future__ import annotations

from ..catalogue import CatalogueRepo
from ..models import Business, ReminderPreview, TurnResult
from .messages import reorder_text


def build_preview(business: Business, catalogue: CatalogueRepo,
                  result: TurnResult) -> ReminderPreview | None:
    """The first consumable item of the order confirmed on THIS turn, or None."""
    if result.order_record is None or result.order is None:
        return None
    for line in result.order.items:
        product = catalogue.get_product(business.business_id, line.sku)
        if product is None or not product.reorder_interval_days:
            continue
        days = product.reorder_interval_days
        return ReminderPreview(
            sku=product.sku, days=days,
            message=reorder_text(result.order.customer.name, product.name, days,
                                 assistant=business.assistant_name, brand=business.brand_name))
    return None


__all__ = ["build_preview"]
