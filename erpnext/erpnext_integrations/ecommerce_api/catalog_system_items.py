"""System / non-catalog Items that must never round-trip via Migrar CSV.

These are created by SilkOS for ad-hoc POS lines and delivery fees. They are
non-stock (`is_stock_item=0`) and usually appear on submitted Sales Orders, so
re-importing them as catalog rows triggers ERPNext «Maintain Stock» / stock-flag
ValidationErrors and aborts the whole import (`reject_on_error` is always on).
"""

from __future__ import annotations

from frappe.utils import cstr

# Keep in sync with api.POS_CAJA_ITEM_CODE / delivery_promos.DELIVERY_ITEM_CODE
# (duplicated here to avoid import cycles with product_manager ↔ api).
POS_CAJA_ITEM_CODE = "POS-CAJA"
DELIVERY_ITEM_CODE = "ENVIO-DELIVERY"


def is_system_catalog_sku(code) -> bool:
	"""True for shared system Items that must not export/import as catalog."""
	c = cstr(code or "").strip()
	if not c:
		return False
	if c == POS_CAJA_ITEM_CODE or c.startswith(POS_CAJA_ITEM_CODE + "-"):
		return True
	if c == DELIVERY_ITEM_CODE:
		return True
	return False


def is_stock_flag_locked_error(exc) -> bool:
	"""ERPNext ValidationError when Maintain Stock / stock flag cannot change."""
	msg = cstr(exc).lower()
	if "maintain stock" in msg:
		return True
	if "is_stock_item" in msg:
		return True
	if "cannot change" in msg and "stock" in msg:
		return True
	return False
