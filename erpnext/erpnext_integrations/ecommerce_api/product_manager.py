from __future__ import annotations

import base64
import csv
import io
import importlib
import json
import re
import secrets

import frappe
from frappe import _
from frappe.utils.background_jobs import enqueue
from frappe.utils import cint, cstr, flt, get_datetime, nowtime, today
from erpnext.erpnext_integrations.ecommerce_api.ops_kv import idempotent_request


# ---------------------------------------------------------------------------
# Defaults & helpers
# ---------------------------------------------------------------------------

# Item.name / item_code column is varchar(140) in stock ERPNext.
_ITEM_CODE_MAX_LEN = 140
_ITEM_CODE_FORBIDDEN_RE = re.compile(r"[<>]")
_ITEM_CODE_DIRTY_EMPTY = frozenset({"", "null", "undefined", "none"})


def _coerce_item_code_candidate(raw) -> str:
    """Normalize Flutter/Next dirty SKU payloads to a stripped string (or empty)."""
    if raw is None:
        return ""
    if isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw).strip()
    if isinstance(raw, float):
        if raw != raw:  # NaN
            return ""
        if raw == int(raw):
            return str(int(raw))
        return cstr(raw).strip()
    s = cstr(raw).strip()
    if s.lower() in _ITEM_CODE_DIRTY_EMPTY:
        return ""
    return s


def _item_code_availability(item_code, exclude=None) -> dict:
    """Whether ``item_code`` can be used as a new Item name / rename target.

    ``reason`` values: empty | too_long | invalid_chars | invalid | taken | unchanged | None.
    ``unchanged`` means candidate equals ``exclude`` (keep current SKU) — treated as available.
    """
    code = _coerce_item_code_candidate(item_code)
    excl = _coerce_item_code_candidate(exclude)
    if not code:
        return {"item_code": "", "available": False, "exists": False, "reason": "empty"}
    if len(code) > _ITEM_CODE_MAX_LEN:
        return {
            "item_code": code,
            "available": False,
            "exists": False,
            "reason": "too_long",
        }
    if _ITEM_CODE_FORBIDDEN_RE.search(code):
        return {
            "item_code": code,
            "available": False,
            "exists": False,
            "reason": "invalid_chars",
        }
    if code.startswith("New Item") or code == "Item":
        return {
            "item_code": code,
            "available": False,
            "exists": False,
            "reason": "invalid",
        }
    if excl and code == excl:
        return {
            "item_code": code,
            "available": True,
            "exists": True,
            "reason": "unchanged",
        }
    exists = bool(frappe.db.exists("Item", code))
    if exists:
        return {
            "item_code": code,
            "available": False,
            "exists": True,
            "reason": "taken",
        }
    return {
        "item_code": code,
        "available": True,
        "exists": False,
        "reason": None,
    }


def _throw_item_code_unavailable(info: dict) -> None:
    code = info.get("item_code") or ""
    reason = info.get("reason")
    if reason == "empty":
        frappe.throw(_("SKU is required"))
    if reason == "too_long":
        frappe.throw(
            _("SKU is too long (max {0} characters)").format(_ITEM_CODE_MAX_LEN)
        )
    if reason == "invalid_chars":
        frappe.throw(_("SKU cannot contain special characters like < or >"))
    if reason == "invalid":
        frappe.throw(_("Invalid SKU: {0}").format(code))
    if reason == "taken":
        frappe.throw(_("SKU already exists: {0}").format(code))
    frappe.throw(_("SKU is not available: {0}").format(code or "—"))


def _retarget_non_link_item_refs(old: str, new: str) -> None:
    """Update Data fields that store item_code (rename_doc only fixes Link/Dynamic Link)."""
    if not old or not new or old == new:
        return
    if frappe.db.has_column("Item", "custom_unit_sku"):
        frappe.db.sql(
            "UPDATE `tabItem` SET custom_unit_sku=%s WHERE custom_unit_sku=%s",
            (new, old),
        )
    if frappe.db.exists("DocType", "Catalog Import Review") and frappe.db.has_column(
        "Catalog Import Review", "item_code"
    ):
        frappe.db.sql(
            "UPDATE `tabCatalog Import Review` SET item_code=%s WHERE item_code=%s",
            (new, old),
        )


def _safe_update_item_link_fields(old: str, new: str) -> None:
    """Like rename_doc's link updater, but skip orphaned Singles (missing apps/modules)."""
    from frappe.model.rename_doc import get_link_fields, update_link_field_values

    for field in get_link_fields("Item"):
        try:
            update_link_field_values([field], old, new, "Item")
        except (ImportError, frappe.DoesNotExistError) as exc:
            # e.g. Custom Field on a Shopify Single when the app is not installed.
            frappe.logger("ecommerce_api").warning(
                "rename Item: skipped link %s.%s (%s)",
                field.get("parent"),
                field.get("fieldname"),
                exc,
            )


def _rename_item_forced(old: str, new: str) -> None:
    """Rename Item past API-key permissions and broken Singles from missing apps.

    ``frappe.rename_doc`` (whitelist wrapper) omits ``ignore_permissions``. Stock
    ``update_link_field_values`` only swallows ``ImportError`` for Singles — a
    missing module raises ``DoesNotExistError`` and aborts mid-rename. We drive
    the same steps with a safer link pass.
    """
    from frappe.model.rename_doc import (
        rename_dynamic_links,
        rename_parent_and_child,
        rename_versions,
        update_attachments,
        update_user_settings,
    )
    from frappe.model.rename_doc import get_link_fields

    meta = frappe.get_meta("Item")
    old_doc = frappe.get_doc("Item", old)
    out = old_doc.run_method("before_rename", old, new, False) or {}
    new = (out.get("new") or new) if isinstance(out, dict) else (out or new)
    new = _coerce_item_code_candidate(new)
    if not new:
        frappe.throw(_("SKU is required"))

    rename_parent_and_child("Item", old, new, meta)
    _safe_update_item_link_fields(old, new)
    rename_dynamic_links("Item", old, new)
    try:
        update_user_settings(old, new, get_link_fields("Item"))
    except Exception:
        pass
    update_attachments("Item", old, new)
    rename_versions("Item", old, new)

    # EPS / naming series side effects — best-effort (same as rename_doc).
    try:
        from frappe.model.rename_doc import rename_eps_records

        rename_eps_records("Item", old, new)
    except Exception:
        pass

    new_doc = frappe.get_doc("Item", new)
    new_doc.run_method("after_rename", old, new, False)


def _default_buying_price_list() -> str:
    """Buying Settings buying price list, else Standard Buying."""
    bs = frappe.db.get_single_value("Buying Settings", "buying_price_list")
    if bs:
        return bs
    return "Standard Buying"


def _ensure_buying_price_list() -> str:
    name = _default_buying_price_list()
    if frappe.db.exists("Price List", name):
        return name
    from erpnext.erpnext_integrations.ecommerce_api.company_context import company_currency

    currency = company_currency()
    frappe.get_doc(
        {
            "doctype": "Price List",
            "price_list_name": name,
            "enabled": 1,
            "buying": 1,
            "selling": 0,
            "currency": currency,
        }
    ).insert(ignore_permissions=True)
    return name


def _upsert_item_price_buying(item_code: str, rate: float) -> None:
    from erpnext.erpnext_integrations.ecommerce_api.table_history import log_field_changes

    rate = flt(rate)
    if rate <= 0:
        return
    pl = _ensure_buying_price_list()
    existing = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": pl, "buying": 1},
        "name",
    )
    if existing:
        old = frappe.db.get_value("Item Price", existing, "price_list_rate")
        frappe.db.set_value("Item Price", existing, "price_list_rate", rate)
        log_field_changes("Item Price", existing, [("price_list_rate", old, rate)])
    else:
        doc = frappe.get_doc(
            {
                "doctype": "Item Price",
                "item_code": item_code,
                "price_list": pl,
                "buying": 1,
                "selling": 0,
                "price_list_rate": rate,
            }
        )
        doc.insert(ignore_permissions=True)
        log_field_changes("Item Price", doc.name, [("price_list_rate", None, rate)])

    # Refresh dependent auto lists (e.g. Transferencia from this buying base).
    try:
        from erpnext.erpnext_integrations.ecommerce_api.price_list_rules import (
            sync_auto_prices_from_base,
        )

        sync_auto_prices_from_base(pl, item_codes=[item_code])
    except Exception:
        frappe.log_error(frappe.get_traceback(), "sync_auto_prices_from_base after buying")


def _upsert_item_price(
    item_code: str,
    rate: float,
    price_list: str | None = None,
    *,
    manual_override: bool = True,
) -> None:
    from erpnext.erpnext_integrations.ecommerce_api.table_history import log_field_changes

    from erpnext.erpnext_integrations.ecommerce_api.item_pricing import effective_item_price

    pl = price_list or _default_price_list()
    # Edit the row ERPNext prices with — not an arbitrary dated duplicate.
    effective = effective_item_price(item_code, pl)
    existing = effective.name if effective else None
    values = {"price_list_rate": rate}
    if frappe.db.has_column("Item Price", "custom_manual_override") and manual_override:
        values["custom_manual_override"] = 1
    if existing:
        old = frappe.db.get_value("Item Price", existing, "price_list_rate")
        frappe.db.set_value("Item Price", existing, values)
        log_field_changes("Item Price", existing, [("price_list_rate", old, rate)])
    else:
        doc = frappe.get_doc(
            {
                "doctype": "Item Price",
                "item_code": item_code,
                "price_list": pl,
                "selling": 1,
                "price_list_rate": rate,
                **(
                    {"custom_manual_override": 1}
                    if (
                        frappe.db.has_column("Item Price", "custom_manual_override")
                        and manual_override
                    )
                    else {}
                ),
            }
        )
        doc.insert(ignore_permissions=True)
        log_field_changes("Item Price", doc.name, [("price_list_rate", None, rate)])

    # db.set_value skips doc hooks — refresh Transferencia / Standard Buying, etc.
    try:
        from erpnext.erpnext_integrations.ecommerce_api.price_list_rules import (
            sync_auto_prices_from_base,
        )

        sync_auto_prices_from_base(pl, item_codes=[item_code])
    except Exception:
        frappe.log_error(frappe.get_traceback(), "sync_auto_prices_from_base after selling")


def _default_price_list() -> str:
    """Prefer first POS Profile selling price list, then Selling Settings, then Standard Selling."""
    row = frappe.db.sql(
        """
        SELECT selling_price_list FROM `tabPOS Profile`
        WHERE selling_price_list IS NOT NULL AND selling_price_list != ''
        ORDER BY modified DESC
        LIMIT 1
        """
    )
    if row and row[0][0]:
        return row[0][0]
    ss = frappe.db.get_single_value("Selling Settings", "selling_price_list")
    if ss:
        return ss
    return "Standard Selling"


def _ean_check_digit(code12: str) -> str:
    s = sum(int(code12[i]) * (1 if i % 2 == 0 else 3) for i in range(12))
    return str((10 - (s % 10)) % 10)


def _new_unique_barcode() -> str:
    """12-digit EAN-13 body (prefix 2 = internal store) + check digit."""
    body = "2" + "".join(str(secrets.randbelow(10)) for _ in range(11))
    return body + _ean_check_digit(body)


def _ensure_item_tracks_stock(item_code: str) -> bool:
	"""Turn on stock control (ERPNext + catalog badge) on first recepción / PM qty save.

	``custom_control_stock`` is the opt-in catalog flag (default 0) so legacy Items
	with ERPNext ``is_stock_item=1`` do not suddenly show «Sin stock» everywhere.
	"""
	code = cstr(item_code or "").strip()
	if not code or not frappe.db.exists("Item", code):
		return False
	changed = False
	if not cint(frappe.db.get_value("Item", code, "is_stock_item")):
		frappe.db.set_value("Item", code, "is_stock_item", 1, update_modified=False)
		changed = True
	if frappe.db.has_column("Item", "custom_control_stock"):
		if not cint(frappe.db.get_value("Item", code, "custom_control_stock")):
			frappe.db.set_value("Item", code, "custom_control_stock", 1, update_modified=False)
			changed = True
	return changed


def _reconcile_item_stock_qty(item_code: str, warehouse: str, target_qty: float) -> None:
    """Set absolute stock in *warehouse* via Stock Reconciliation (POS Product Manager)."""
    target_qty = flt(target_qty)
    if target_qty < 0:
        frappe.throw(_("Quantity cannot be negative"))

    _ensure_item_tracks_stock(item_code)
    item = frappe.get_doc("Item", item_code)
    if not item.is_stock_item:
        frappe.throw(_("Item {0} is not a stock item").format(item_code))
    if item.has_serial_no or item.has_batch_no:
        frappe.throw(
            _(
                "Quantity cannot be adjusted from Product Manager for serialized or batched item {0}"
            ).format(item_code)
        )

    company = frappe.db.get_value("Warehouse", warehouse, "company")
    if not company:
        frappe.throw(_("Could not determine company for warehouse {0}").format(warehouse))

    current = flt(
        frappe.db.get_value(
            "Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
        )
        or 0
    )
    if abs(current - target_qty) < 1e-6:
        return

    expense_account = frappe.get_cached_value("Company", company, "stock_adjustment_account")
    if not expense_account:
        expense_account = frappe.db.get_value(
            "Account",
            {"account_type": "Stock Adjustment", "company": company, "disabled": 0},
            "name",
            order_by="name asc",
        )
    if not expense_account:
        frappe.throw(_("No Stock Adjustment account for company {0}").format(company))

    cost_center = frappe.get_cached_value("Company", company, "cost_center")
    if not cost_center:
        cost_center = frappe.db.get_value(
            "Cost Center",
            {"company": company, "is_group": 0, "disabled": 0},
            "name",
            order_by="name asc",
        )

    sr = frappe.new_doc("Stock Reconciliation")
    sr.purpose = "Stock Reconciliation"
    sr.company = company
    sr.posting_date = today()
    sr.posting_time = nowtime()
    sr.set_posting_time = 1
    sr.expense_account = expense_account
    if cost_center:
        sr.cost_center = cost_center
    sr.append(
        "items",
        {
            "item_code": item_code,
            "warehouse": warehouse,
            "qty": target_qty,
        },
    )
    frappe.flags.ignore_permissions = True
    try:
        sr.insert()
        sr.submit()
    finally:
        frappe.flags.ignore_permissions = False


def _parse_filters(filters):
    if isinstance(filters, str):
        filters = json.loads(filters)
    return filters or {}


def _item_lex_sort_sql(alias: str = "i") -> str:
    """Lowercase lexicographic key: TRIM(COALESCE(normalized, item_name)) in SQL."""
    if frappe.db.has_column("Item", "custom_normalized_title"):
        return (
            f"LOWER(TRIM(COALESCE(NULLIF(TRIM({alias}.custom_normalized_title), ''), "
            f"{alias}.item_name)))"
        )
    return f"LOWER(TRIM({alias}.item_name))"


def _anchor_lex_sort_from_item_row(item: dict) -> str:
    if not item:
        return ""
    name = (item.get("item_name") or "").strip()
    if frappe.db.has_column("Item", "custom_normalized_title"):
        nt = (item.get("custom_normalized_title") or "").strip()
        key = nt if nt else name
    else:
        key = name
    return key.lower()


# ---------------------------------------------------------------------------
# get_unit_sku_neighbors — i025 lexicographic title neighbors for Unit SKU picker
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_unit_sku_neighbors(anchor_item_code, limit=10):
    """
    Return Items immediately before and after the anchor in lexicographic order
    on LOWER(TRIM(COALESCE(normalized_title, item_name))), tie-break item_code.
    """
    frappe.has_permission("Item", "read", throw=True)

    anchor_item_code = (anchor_item_code or "").strip()
    if not anchor_item_code:
        frappe.throw(_("Item code is required"))
    if not frappe.db.exists("Item", anchor_item_code):
        frappe.throw(_("Item {0} not found").format(anchor_item_code))

    limit_n = cint(limit) or 10
    limit_n = max(4, min(limit_n, 30))
    half = limit_n // 2
    before_n = half
    after_n = limit_n - half

    fields = ["item_name"]
    if frappe.db.has_column("Item", "custom_normalized_title"):
        fields.append("custom_normalized_title")
    item = frappe.db.get_value("Item", anchor_item_code, fields, as_dict=True)
    anchor_sort = _anchor_lex_sort_from_item_row(item or {})

    lex = _item_lex_sort_sql("i")

    before = frappe.db.sql(
        f"""
        SELECT i.item_code, i.item_name, {lex} AS sort_title
        FROM `tabItem` i
        WHERE IFNULL(i.disabled, 0) = 0
          AND i.item_code != %(anchor)s
          AND (
               ({lex}) < %(asort)s
            OR (({lex}) = %(asort)s AND i.item_code < %(anchor)s)
          )
        ORDER BY {lex} DESC, i.item_code DESC
        LIMIT %(bn)s
        """,
        {"anchor": anchor_item_code, "asort": anchor_sort, "bn": before_n},
        as_dict=True,
    )

    after = frappe.db.sql(
        f"""
        SELECT i.item_code, i.item_name, {lex} AS sort_title
        FROM `tabItem` i
        WHERE IFNULL(i.disabled, 0) = 0
          AND i.item_code != %(anchor)s
          AND (
               ({lex}) > %(asort)s
            OR (({lex}) = %(asort)s AND i.item_code > %(anchor)s)
          )
        ORDER BY {lex} ASC, i.item_code ASC
        LIMIT %(an)s
        """,
        {"anchor": anchor_item_code, "asort": anchor_sort, "an": after_n},
        as_dict=True,
    )

    def row_out(r):
        return {
            "item_code": r.get("item_code"),
            "title": r.get("item_name"),
            "sort_title": (r.get("sort_title") or "")[:500],
        }

    b = [row_out(x) for x in (before or [])]
    a = [row_out(x) for x in (after or [])]

    return {
        "anchor_sort_title": anchor_sort,
        "before": b,
        "after": a,
        "total_returned": len(b) + len(a),
    }


def _default_item_group() -> str:
    """Return a leaf Item Group name for new Item creation."""
    row = frappe.db.sql(
        """
        SELECT name
        FROM `tabItem Group`
        WHERE is_group = 0
        ORDER BY lft ASC
        LIMIT 1
        """
    )
    if row and row[0][0]:
        return row[0][0]
    return "All Item Groups"


def _ensure_brand(name: str) -> str | None:
    brand_name = (name or "").strip()
    if not brand_name:
        return None
    if not frappe.db.exists("Brand", brand_name):
        frappe.get_doc({"doctype": "Brand", "brand": brand_name}).insert(ignore_permissions=True)
    return brand_name


def _ensure_item_group(name: str) -> str | None:
    group_name = (name or "").strip()
    if not group_name or group_name == "All Item Groups":
        return group_name or None
    if frappe.db.exists("Item Group", group_name):
        return group_name
    parent = (
        (frappe.db.exists("Item Group", "All Item Groups") and "All Item Groups")
        or frappe.db.get_value("Item Group", {"is_group": 1}, "name")
        or _default_item_group()
    )
    frappe.get_doc(
        {
            "doctype": "Item Group",
            "item_group_name": group_name,
            "parent_item_group": parent,
            "is_group": 0,
        }
    ).insert(ignore_permissions=True)
    return group_name


def _ensure_uom(name: str, kind: str | None = None, aliases=None) -> str | None:
    """Create/ensure UOM; optional kind (medida|contenedor|unidad) + es/en/zh aliases."""
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import ensure_uom_with_kind

    return ensure_uom_with_kind(name, kind, aliases=aliases)


# UI stock-UOM labels (products / receiving / buying) → ERPNext UOM master names.
_STOCK_UOM_ALIASES = {
    "nos": "Nos",
    "nos (single)": "Nos",
    "nos(single)": "Nos",
    "unit": "Nos",
    "box": "CAJA",
    "caja": "CAJA",
    "weight": "WEIGHT",
    "por peso": "WEIGHT",
    "porpeso": "WEIGHT",
}


def _normalize_stock_uom(name: str | None) -> str:
    """Map display labels like ``NOS (single)`` to real UOM rows (``Nos``)."""
    raw = (name or "").strip()
    if not raw:
        return _ensure_uom("Nos") or "Nos"
    mapped = _STOCK_UOM_ALIASES.get(raw.lower())
    target = mapped or raw
    ensured = _ensure_uom(target)
    return ensured or target


@frappe.whitelist()
def ensure_product_lookup(kind, name, uom_kind=None, aliases=None):
    """Create a Brand, Item Group, or UOM if it does not already exist.

    For UOM, pass ``uom_kind`` = medida | contenedor | unidad (p20).
    Optional ``aliases`` JSON/dict ``{es,en,zh}`` for catalog display labels.
    """
    frappe.has_permission("Item", "write", throw=True)
    kind_key = (kind or "").strip().lower()
    label = (name if isinstance(name, str) else "") if name is not None else ""
    label = cstr(label).strip()
    if not label or label.lower() in ("null", "undefined"):
        frappe.throw(_("Name is required"))
    alias_map = aliases
    if isinstance(alias_map, str):
        try:
            alias_map = json.loads(alias_map) if alias_map.strip() else {}
        except Exception:
            alias_map = {}
    if not isinstance(alias_map, dict):
        alias_map = {}
    if kind_key == "brand":
        created = _ensure_brand(label)
    elif kind_key in ("category", "item_group"):
        created = _ensure_item_group(label)
    elif kind_key == "uom":
        created = _ensure_uom(label, uom_kind, aliases=alias_map or None)
        if not created:
            frappe.throw(_("Could not create UOM"))
    else:
        frappe.throw(_("Unsupported lookup type"))
    frappe.db.commit()
    return {"ok": True, "name": created, "kind": (uom_kind or None)}


@frappe.whitelist()
def set_uom_aliases(name=None, aliases=None, overwrite=0):
    """Set es/en/zh display aliases on a UOM (Settings → UDM / Crear UDM)."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import set_uom_aliases as _set

    label = cstr(name).strip() if name is not None else ""
    if not label:
        frappe.throw(_("Name is required"))
    written = _set(label, aliases, overwrite=cint(overwrite))
    frappe.db.commit()
    return {"ok": True, "name": label, "aliases": written}


def _generate_unique_item_code(exclude_codes=None) -> str:
    """Generate a UUID-like item_code that does not collide with Item or exclude_codes.

    Format: 32-char lowercase hex (uuid4 without dashes), e.g. ``a1b2c3d4e5f6...``.
    Retries until the candidate is free in ``tabItem`` and not in the exclude set.
    """
    import uuid as _uuid

    excluded = set()
    if isinstance(exclude_codes, str):
        try:
            exclude_codes = json.loads(exclude_codes)
        except Exception:
            exclude_codes = []
    if isinstance(exclude_codes, list):
        excluded = {str(x).strip() for x in exclude_codes if str(x).strip()}

    for _step in range(64):
        candidate = _uuid.uuid4().hex
        if candidate in excluded:
            continue
        if not frappe.db.exists("Item", candidate):
            return candidate

    # Extremely unlikely fallback: longer unique token
    while True:
        candidate = f"{_uuid.uuid4().hex}{secrets.token_hex(4)}"
        if candidate in excluded:
            continue
        if not frappe.db.exists("Item", candidate):
            return candidate


# ---------------------------------------------------------------------------
# get_pm_context — price lists, warehouses, default POS list
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_pm_context(company=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_context import (
        company_payload,
        company_scope,
        resolve_company,
    )

    default_pl = _default_price_list()
    payload = company_payload(company)
    default_company = payload.get("default_company") or resolve_company(company)
    scoped = company_scope(company)
    wh_filters = {"disabled": 0, "is_group": 0}
    if scoped:
        wh_filters["company"] = scoped
    price_lists = frappe.get_all(
        "Price List",
        filters={"selling": 1},
        pluck="name",
        order_by="name asc",
        ignore_permissions=True,
    )
    warehouses = frappe.get_all(
        "Warehouse",
        filters=wh_filters,
        pluck="name",
        order_by="name asc",
        limit=200,
        ignore_permissions=True,
    )
    default_warehouse = None
    try:
        from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
            resolve_default_warehouse,
        )

        default_warehouse = resolve_default_warehouse()
    except Exception:
        default_warehouse = None
    if not default_warehouse and default_company and frappe.db.has_column(
        "Company", "custom_default_warehouse"
    ):
        default_warehouse = (
            frappe.db.get_value("Company", default_company, "custom_default_warehouse") or None
        )
    buying_price_lists = frappe.get_all(
        "Price List",
        filters={"buying": 1},
        pluck="name",
        order_by="name asc",
        ignore_permissions=True,
    )
    pos_filters = {"disabled": 0}
    if scoped:
        pos_filters["company"] = scoped
    pos_profiles = frappe.get_all(
        "POS Profile",
        filters=pos_filters,
        pluck="name",
        order_by="name asc",
        ignore_permissions=True,
    )
    return {
        "default_price_list": default_pl,
        "default_buying_price_list": _default_buying_price_list(),
        "default_company": default_company,
        "multi_company_enabled": 1 if payload.get("enabled") else 0,
        "companies": payload.get("companies") or [],
        "price_lists": price_lists or [],
        "buying_price_lists": buying_price_lists or [],
        "warehouses": warehouses or [],
        "default_warehouse": default_warehouse or "",
        "pos_profiles": pos_profiles or [],
    }


@frappe.whitelist()
def clone_price_list(source_price_list, new_name):
    """
    Create a new selling Price List by copying metadata and all Item Price rows
    from *source_price_list*.
    """
    source_price_list = (source_price_list or "").strip()
    new_name = (new_name or "").strip()
    if not source_price_list:
        frappe.throw(_("Source price list is required"))
    if not new_name:
        frappe.throw(_("New price list name is required"))
    if not frappe.db.exists("Price List", source_price_list):
        frappe.throw(_("Price List {0} not found").format(source_price_list))
    if frappe.db.exists("Price List", new_name):
        frappe.throw(_("Price List {0} already exists").format(new_name))

    src = frappe.get_doc("Price List", source_price_list)
    new_pl = frappe.copy_doc(src)
    new_pl.price_list_name = new_name
    new_pl.insert(ignore_permissions=False)

    # Bulk SQL copy — far faster than per-row Document.insert for large lists
    cols = [
        "name",
        "creation",
        "modified",
        "modified_by",
        "owner",
        "docstatus",
        "idx",
        "item_code",
        "uom",
        "packing_unit",
        "item_name",
        "brand",
        "item_description",
        "price_list",
        "customer",
        "supplier",
        "batch_no",
        "buying",
        "selling",
        "currency",
        "price_list_rate",
        "valid_from",
        "lead_time_days",
        "valid_upto",
        "note",
        "reference",
    ]
    existing = {c[0] for c in frappe.db.sql("DESC `tabItem Price`")}
    cols = [c for c in cols if c in existing]
    col_sql = ", ".join(f"`{c}`" for c in cols)
    select_exprs = []
    params: list = []
    user = frappe.session.user
    for c in cols:
        if c == "name":
            select_exprs.append("CONCAT(%s, '-', REPLACE(UUID(), '-', ''))")
            params.append(new_pl.name)
        elif c == "price_list":
            select_exprs.append("%s")
            params.append(new_pl.name)
        elif c in ("creation", "modified"):
            select_exprs.append("NOW(6)")
        elif c in ("owner", "modified_by"):
            select_exprs.append("%s")
            params.append(user)
        else:
            select_exprs.append(f"`{c}`")
    select_sql = ", ".join(select_exprs)
    params.append(source_price_list)
    frappe.db.sql(
        f"""
        INSERT INTO `tabItem Price` ({col_sql})
        SELECT {select_sql}
        FROM `tabItem Price`
        WHERE price_list = %s
        """,
        tuple(params),
    )
    copied = cint(frappe.db.count("Item Price", {"price_list": new_pl.name}))
    frappe.db.commit()
    return {
        "ok": True,
        "name": new_pl.name,
        "copied_prices": copied,
        "source": source_price_list,
    }


@frappe.whitelist()
def clone_warehouse(source_warehouse, new_name):
    """
    Create a new leaf Warehouse copying company/parent/type from *source_warehouse*.
    Does not copy stock balances (use Stock Entry / Reconciliation separately).
    """
    source_warehouse = (source_warehouse or "").strip()
    new_name = (new_name or "").strip()
    if not source_warehouse:
        frappe.throw(_("Source warehouse is required"))
    if not new_name:
        frappe.throw(_("New warehouse name is required"))
    if not frappe.db.exists("Warehouse", source_warehouse):
        frappe.throw(_("Warehouse {0} not found").format(source_warehouse))

    src = frappe.get_doc("Warehouse", source_warehouse)
    abbr = frappe.get_cached_value("Company", src.company, "abbr") or ""
    suffix = f" - {abbr}" if abbr else ""
    expected = new_name if (suffix and new_name.endswith(suffix)) else f"{new_name}{suffix}"
    if frappe.db.exists("Warehouse", expected) or frappe.db.exists("Warehouse", new_name):
        frappe.throw(_("Warehouse {0} already exists").format(expected or new_name))

    # warehouse_name without company suffix (SilkOS autoname appends abbr)
    warehouse_name = new_name[: -len(suffix)] if suffix and new_name.endswith(suffix) else new_name

    doc = frappe.new_doc("Warehouse")
    doc.warehouse_name = warehouse_name
    doc.company = src.company
    doc.parent_warehouse = src.parent_warehouse
    doc.warehouse_type = src.warehouse_type
    doc.is_group = 0
    doc.disabled = 0
    if src.account:
        doc.account = src.account
    if getattr(src, "default_in_transit_warehouse", None):
        doc.default_in_transit_warehouse = src.default_in_transit_warehouse
    doc.insert(ignore_permissions=False)
    frappe.db.commit()
    return {
        "ok": True,
        "name": doc.name,
        "source": source_warehouse,
    }


# ---------------------------------------------------------------------------
# get_product_rows
# ---------------------------------------------------------------------------


def ensure_product_manager_custom_fields() -> None:
    """
    Ensure the pack/normalization/unit-sku custom fields used throughout Product Manager
    (get/save/create rows, description generation) exist on Item.

    Also ensures UOM.custom_uom_kind + seeds WEIGHT/CAJA/Nos (p20).

    Wired into hooks.after_migrate so every `bench migrate` (fresh site or
    existing) guarantees these fields exist, instead of relying on each
    Product Manager endpoint to check for them at request time.
    Idempotent — create_custom_fields() skips fields that already exist.
    """
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
        ensure_uom_kind_custom_field,
    )

    ensure_uom_kind_custom_field()

    create_custom_fields(
        {
            "Item": [
                {
                    "fieldname": "custom_normalized_title",
                    "fieldtype": "Data",
                    "label": "Normalized Title",
                    "insert_after": "item_name",
                },
                {
                    "fieldname": "custom_pack_qty",
                    "fieldtype": "Int",
                    "label": "Pack Qty",
                    "insert_after": "stock_uom",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_pack_size",
                    "fieldtype": "Float",
                    "label": "Pack Size",
                    "insert_after": "custom_pack_qty",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_pack_unit",
                    "fieldtype": "Data",
                    "label": "Pack Unit",
                    "insert_after": "custom_pack_size",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_unit_sku",
                    "fieldtype": "Data",
                    "label": "Unit SKU",
                    "insert_after": "custom_pack_unit",
                    "description": "Item code of the base/unit SKU this pack or variant decomposes into.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_review_notes",
                    "fieldtype": "Small Text",
                    "label": "Review Notes",
                    "insert_after": "custom_unit_sku",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_is_draft",
                    "fieldtype": "Check",
                    "label": "Product Draft",
                    "insert_after": "custom_review_notes",
                    "description": "1 = awaiting Review approval (inactive draft). Cleared when activated/approved.",
                    "default": "0",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_pos_return_qty",
                    "fieldtype": "Float",
                    "label": "POS Return Qty",
                    "insert_after": "custom_is_draft",
                    "description": "Cumulative qty returned via POS Sesiones → Devolver.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_unit_weight_min",
                    "fieldtype": "Float",
                    "label": "Min Unit Weight",
                    "insert_after": "weight_uom",
                    "description": "Soft min weight per stock unit (Armado advisory). Same UOM as Weight UOM.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_unit_weight_max",
                    "fieldtype": "Float",
                    "label": "Max Unit Weight",
                    "insert_after": "custom_unit_weight_min",
                    "description": "Soft max weight per stock unit (Armado advisory). Same UOM as Weight UOM.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_physical_section",
                    "fieldtype": "Data",
                    "label": "Physical Section",
                    "insert_after": "item_name",
                    "description": "Provisional warehouse path (Z21/F23) until assigned to a rack.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_min_sell_qty",
                    "fieldtype": "Float",
                    "label": "Min Sell Qty",
                    "insert_after": "custom_unit_weight_max",
                    "description": "Minimum qty per order line (stock UOM). 0 = no minimum.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_max_sell_qty_day",
                    "fieldtype": "Float",
                    "label": "Max Sell Qty / Client / Day",
                    "insert_after": "custom_min_sell_qty",
                    "description": "Maximum qty one client may buy of this item per calendar day. 0 = no cap.",
                    "reqd": 0,
                },
                {
                    "fieldname": "custom_control_stock",
                    "fieldtype": "Check",
                    "label": "Control Stock (Catalog)",
                    "insert_after": "is_stock_item",
                    "description": "Opt-in: show Sin stock / Poco stock in catalog. Default off. Turns on with recepción or Product Manager qty.",
                    "default": "0",
                    "reqd": 0,
                },
            ]
        },
        ignore_validate=True,
    )
    _ensure_pack_columns_nullable()
    frappe.clear_cache(doctype="Item")


def _ensure_pack_columns_nullable() -> None:
    """
    Frappe Int/Float columns are often created as NOT NULL DEFAULT 0, which
    rejects clearing Pack Qty / Pack Size. Allow true NULL so the grid can
    leave pack blank when needed.
    """
    alters = (
        ("custom_pack_qty", "int(11) NULL DEFAULT NULL"),
        ("custom_pack_size", "decimal(21,9) NULL DEFAULT NULL"),
        ("custom_pack_unit", f"varchar({frappe.db.VARCHAR_LEN}) NULL DEFAULT NULL"),
        ("custom_unit_weight_min", "decimal(21,9) NULL DEFAULT NULL"),
        ("custom_unit_weight_max", "decimal(21,9) NULL DEFAULT NULL"),
        ("custom_min_sell_qty", "decimal(21,9) NULL DEFAULT NULL"),
        ("custom_max_sell_qty_day", "decimal(21,9) NULL DEFAULT NULL"),
    )
    for fieldname, ddl_type in alters:
        if not frappe.db.has_column("Item", fieldname):
            continue
        try:
            nullable = frappe.db.sql(
                """
                SELECT IS_NULLABLE
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = %s
                  AND COLUMN_NAME = %s
                """,
                ("tabItem", fieldname),
            )
            if nullable and str(nullable[0][0]).upper() == "YES":
                continue
            frappe.db.sql_ddl(f"ALTER TABLE `tabItem` MODIFY `{fieldname}` {ddl_type}")
        except Exception:
            frappe.log_error(title=f"Could not make Item.{fieldname} nullable")

        # Keep Custom Field metadata in sync (not required).
        try:
            cf_name = frappe.db.get_value(
                "Custom Field", {"dt": "Item", "fieldname": fieldname}, "name"
            )
            if cf_name:
                frappe.db.set_value("Custom Field", cf_name, "reqd", 0, update_modified=False)
        except Exception:
            pass


def _normalize_pack_change_value(field: str, value):
    """Empty pack fields become None (allowed); keep numeric 0 as 0."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if field == "pack_qty":
        return cint(value)
    if field == "pack_size":
        return flt(value)
    if field == "unit":
        return (str(value).strip() or None)
    return value


def _coerce_weight_pack_unit(stock_uom, unit):
    """WEIGHT/medida + blank unit → Kg (import/create/update/export consistency)."""
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
        coerce_pack_unit_for_stock_uom,
    )

    return coerce_pack_unit_for_stock_uom(stock_uom, unit)


def _ensure_unit_sku_column() -> bool:
    """Create custom_unit_sku if missing. Returns True when the column is available."""
    if frappe.db.has_column("Item", "custom_unit_sku"):
        return True
    ensure_product_manager_custom_fields()
    return bool(frappe.db.has_column("Item", "custom_unit_sku"))

def _selling_prices_map(item_codes: list) -> dict:
    """Map item_code → { price_list_name → rate } for all selling Item Prices."""
    if not item_codes:
        return {}
    # Use explicit placeholders — Frappe IN %(list)s is unreliable across MariaDB builds.
    ph = ", ".join(["%s"] * len(item_codes))
    rows = frappe.db.sql(
        f"""
        SELECT item_code, price_list, MAX(price_list_rate) AS rate
        FROM `tabItem Price`
        WHERE item_code IN ({ph})
          AND selling = 1
        GROUP BY item_code, price_list
        """,
        tuple(item_codes),
        as_dict=True,
    )
    out: dict = {}
    for r in rows:
        out.setdefault(r.item_code, {})[r.price_list] = flt(r.rate)
    return out


@frappe.whitelist()
def get_product_rows(
    filters=None,
    page=1,
    page_length=100,
    price_list=None,
    warehouse=None,
    include_all_prices=0,
):
    """
    Returns a joined view of Item + Item Price + Item Barcode + tags.
    price_list: selling price list; defaults to POS / Selling Settings.
    warehouse: if set, includes stock_qty from tabBin.
    include_all_prices: when truthy, each row gets `prices` {list → rate} for all selling lists.
    """
    filters = _parse_filters(filters)
    if isinstance(price_list, str) and not price_list.strip():
        price_list = None
    price_list = price_list or _default_price_list()
    if warehouse in ("", None, "null"):
        warehouse = None
    has_unit_sku_col = frappe.db.has_column("Item", "custom_unit_sku")
    has_return_qty_col = frappe.db.has_column("Item", "custom_pos_return_qty")

    page = cint(page) or 1
    page_length = cint(page_length) or 100
    offset = (page - 1) * page_length

    conditions = []
    buying_price_list = _default_buying_price_list()
    values: dict = {
        "price_list": price_list,
        "buying_price_list": buying_price_list,
    }

    search = (filters.get("search") or "").strip()
    if search:
        conditions.append(
            "("
            "i.item_name LIKE %(search)s"
            " OR i.item_code LIKE %(search)s"
            " OR COALESCE(i.custom_normalized_title,'') LIKE %(search)s"
            " OR EXISTS ("
            "  SELECT 1 FROM `tabItem Barcode` ibs"
            "  WHERE ibs.parent = i.item_code AND ibs.barcode LIKE %(search)s"
            ")"
            ")"
        )
        values["search"] = f"%{search}%"

    title_contains = (filters.get("title_contains") or "").strip()
    if title_contains:
        conditions.append("i.item_name LIKE %(title_contains)s")
        values["title_contains"] = f"%{title_contains}%"

    barcode_contains = (filters.get("barcode_contains") or "").strip()
    if barcode_contains:
        conditions.append(
            "EXISTS ("
            " SELECT 1 FROM `tabItem Barcode` ibf"
            " WHERE ibf.parent = i.item_code AND ibf.barcode LIKE %(barcode_contains)s"
            ")"
        )
        values["barcode_contains"] = f"%{barcode_contains}%"

    category = filters.get("category")
    if category:
        if isinstance(category, list) and category:
            ph = ", ".join(f"%(cat_{j})s" for j in range(len(category)))
            for j, c in enumerate(category):
                values[f"cat_{j}"] = c
            conditions.append(f"i.item_group IN ({ph})")
        elif isinstance(category, str):
            conditions.append("i.item_group = %(category)s")
            values["category"] = category

    brand = filters.get("brand")
    if brand:
        if isinstance(brand, list) and brand:
            ph = ", ".join(f"%(brand_{j})s" for j in range(len(brand)))
            for j, b in enumerate(brand):
                values[f"brand_{j}"] = b
            conditions.append(f"i.brand IN ({ph})")
        elif isinstance(brand, str):
            conditions.append("i.brand = %(brand)s")
            values["brand"] = brand

    item_codes = filters.get("item_codes")
    if item_codes and isinstance(item_codes, list):
        ph = ", ".join(f"%(ic_{j})s" for j in range(len(item_codes)))
        for j, c in enumerate(item_codes):
            values[f"ic_{j}"] = c
        conditions.append(f"i.item_code IN ({ph})")

    if filters.get("active_only"):
        conditions.append("i.disabled = 0")

    if filters.get("draft_only"):
        # New products awaiting Review approval (disabled + draft flag).
        if frappe.db.has_column("Item", "custom_is_draft"):
            conditions.append("IFNULL(i.custom_is_draft, 0) = 1")
        else:
            # Pre-migrate sites: fall back to disabled-only so the filter is usable.
            conditions.append("IFNULL(i.disabled, 0) = 1")

    if filters.get("disabled_only"):
        # Manually deactivated — exclude drafts so Draft has its own chip.
        if frappe.db.has_column("Item", "custom_is_draft"):
            conditions.append("IFNULL(i.disabled, 0) = 1 AND IFNULL(i.custom_is_draft, 0) = 0")
        else:
            conditions.append("IFNULL(i.disabled, 0) = 1")

    if cint(filters.get("no_image")):
        conditions.append("(i.image IS NULL OR i.image = '')")

    if cint(filters.get("no_image_with_candidates")):
        conditions.append("(i.image IS NULL OR i.image = '')")
        conditions.append(
            "EXISTS (SELECT 1 FROM `tabProduct Image Candidate` pic"
            " WHERE pic.product_type = 'Item' AND pic.product_id = i.item_code)"
        )

    if cint(filters.get("has_image")):
        conditions.append("(i.image IS NOT NULL AND i.image != '')")

    if cint(filters.get("barcode_empty")):
        conditions.append(
            "NOT EXISTS (SELECT 1 FROM `tabItem Barcode` ibx WHERE ibx.parent = i.item_code)"
        )

    if cint(filters.get("main_product_only")):
        # Main/base products: keep rows where unit SKU is empty or points to itself.
        # If unit SKU points to another product, this row is considered a derived pack.
        if has_unit_sku_col:
            conditions.append(
                "(COALESCE(NULLIF(TRIM(i.custom_unit_sku), ''), i.item_code) = i.item_code)"
            )
        else:
            # Fallback for legacy sites without custom_unit_sku.
            # Treat pack_qty == 1 (or empty) as "main" to preserve previous behavior.
            conditions.append("IFNULL(i.custom_pack_qty, 1) = 1")

    list_price_gt = filters.get("list_price_gt")
    if list_price_gt is not None and str(list_price_gt).strip() != "":
        conditions.append(
            "IFNULL(("
            " SELECT ipx.price_list_rate FROM `tabItem Price` ipx"
            " WHERE ipx.item_code = i.item_code AND ipx.price_list = %(price_list)s AND ipx.selling = 1"
            " LIMIT 1"
            "), 0) > %(list_price_gt)s"
        )
        values["list_price_gt"] = flt(list_price_gt)

    list_price_lt = filters.get("list_price_lt")
    if list_price_lt is not None and str(list_price_lt).strip() != "":
        conditions.append(
            "IFNULL(("
            " SELECT ipx.price_list_rate FROM `tabItem Price` ipx"
            " WHERE ipx.item_code = i.item_code AND ipx.price_list = %(price_list)s AND ipx.selling = 1"
            " LIMIT 1"
            "), 0) < %(list_price_lt)s"
        )
        values["list_price_lt"] = flt(list_price_lt)

    # Displayed cost is blank when buying rate is missing or <= 0.
    buying_rate_sql = (
        "IFNULL(("
        " SELECT ipx.price_list_rate FROM `tabItem Price` ipx"
        " WHERE ipx.item_code = i.item_code AND ipx.price_list = %(buying_price_list)s AND ipx.buying = 1"
        " LIMIT 1"
        "), 0)"
    )
    missing_cost_sql = f"({buying_rate_sql} <= 0)"

    cost_price_gt = filters.get("cost_price_gt")
    if cost_price_gt is not None and str(cost_price_gt).strip() != "":
        values["cost_price_gt"] = flt(cost_price_gt)
        conditions.append(f"{buying_rate_sql} > %(cost_price_gt)s")

    cost_price_lt = filters.get("cost_price_lt")
    if cost_price_lt is not None and str(cost_price_lt).strip() != "":
        values["cost_price_lt"] = flt(cost_price_lt)
        if flt(cost_price_lt) <= 0:
            # Cost < 0 / < -1 / < 0 includes rows with no buying cost.
            conditions.append(
                f"({missing_cost_sql} OR {buying_rate_sql} < %(cost_price_lt)s)"
            )
        else:
            conditions.append(
                f"({buying_rate_sql} > 0 AND {buying_rate_sql} < %(cost_price_lt)s)"
            )

    modified_after = filters.get("modified_after")
    if modified_after not in (None, "", "null"):
        conditions.append("i.modified >= %(modified_after)s")
        values["modified_after"] = get_datetime(modified_after)

    where_clause = " AND ".join(conditions) if conditions else "1=1"

    bin_join = ""
    bin_select = "NULL AS stock_qty, val.valuation_rate AS valuation_rate"
    val_join = """
        LEFT JOIN (
            SELECT item_code, MAX(valuation_rate) AS valuation_rate
            FROM `tabBin`
            WHERE IFNULL(valuation_rate, 0) > 0
            GROUP BY item_code
        ) val ON val.item_code = i.item_code
    """
    if warehouse:
        values["warehouse"] = warehouse
        bin_join = """
        LEFT JOIN (
            SELECT item_code, SUM(actual_qty) AS stock_qty, MAX(valuation_rate) AS valuation_rate
            FROM `tabBin`
            WHERE warehouse = %(warehouse)s
            GROUP BY item_code
        ) bsum ON bsum.item_code = i.item_code
        """
        bin_select = "COALESCE(bsum.stock_qty, 0) AS stock_qty, bsum.valuation_rate AS valuation_rate"
        val_join = ""

    unit_sku_select = "COALESCE(i.custom_unit_sku, NULL) AS unit_sku" if has_unit_sku_col else "NULL AS unit_sku"
    return_qty_select = (
        "COALESCE(i.custom_pos_return_qty, 0) AS return_qty"
        if has_return_qty_col
        else "0 AS return_qty"
    )
    has_wmin = frappe.db.has_column("Item", "custom_unit_weight_min")
    has_wmax = frappe.db.has_column("Item", "custom_unit_weight_max")
    wmin_select = (
        "COALESCE(i.custom_unit_weight_min, NULL) AS unit_weight_min" if has_wmin else "NULL AS unit_weight_min"
    )
    wmax_select = (
        "COALESCE(i.custom_unit_weight_max, NULL) AS unit_weight_max" if has_wmax else "NULL AS unit_weight_max"
    )
    has_min_sell = frappe.db.has_column("Item", "custom_min_sell_qty")
    has_max_day = frappe.db.has_column("Item", "custom_max_sell_qty_day")
    min_sell_select = (
        "COALESCE(i.custom_min_sell_qty, NULL) AS min_sell_qty" if has_min_sell else "NULL AS min_sell_qty"
    )
    max_day_select = (
        "COALESCE(i.custom_max_sell_qty_day, NULL) AS max_sell_qty_day"
        if has_max_day
        else "NULL AS max_sell_qty_day"
    )
    wpu_select = (
        "COALESCE(i.weight_per_unit, NULL) AS weight_per_unit"
        if frappe.db.has_column("Item", "weight_per_unit")
        else "NULL AS weight_per_unit"
    )
    wuom_select = (
        "COALESCE(i.weight_uom, NULL) AS weight_uom"
        if frappe.db.has_column("Item", "weight_uom")
        else "NULL AS weight_uom"
    )
    sell_by_select = (
        "COALESCE(i.shelf_life_in_days, NULL) AS sell_by_days"
        if frappe.db.has_column("Item", "shelf_life_in_days")
        else "NULL AS sell_by_days"
    )
    batch_select = (
        "COALESCE(i.has_batch_no, 0) AS has_batch_no, COALESCE(i.has_expiry_date, 0) AS has_expiry_date"
        if frappe.db.has_column("Item", "has_batch_no")
        else "0 AS has_batch_no, 0 AS has_expiry_date"
    )
    physical_select = (
        "COALESCE(i.custom_physical_section, '') AS physical_section"
        if frappe.db.has_column("Item", "custom_physical_section")
        else "'' AS physical_section"
    )
    draft_select = (
        "IFNULL(i.custom_is_draft, 0) AS is_draft"
        if frappe.db.has_column("Item", "custom_is_draft")
        else "0 AS is_draft"
    )
    # Catalog badge flag (opt-in). Do not expose raw ERPNext is_stock_item here.
    control_stock_select = (
        "COALESCE(i.custom_control_stock, 0) AS is_stock_item"
        if frappe.db.has_column("Item", "custom_control_stock")
        else "0 AS is_stock_item"
    )

    sql = f"""
        SELECT
            i.item_code              AS client_sku,
            i.item_name              AS source_title,
            i.brand                  AS brand,
            i.item_group             AS source_category,
            i.stock_uom              AS stock_uom,
            {control_stock_select},
            COALESCE(i.custom_pack_qty, NULL)          AS pack_qty,
            COALESCE(i.custom_pack_size, NULL)         AS pack_size,
            COALESCE(i.custom_pack_unit, NULL)         AS unit,
            {unit_sku_select},
            {return_qty_select},
            {wpu_select},
            {wuom_select},
            {wmin_select},
            {wmax_select},
            {min_sell_select},
            {max_day_select},
            {sell_by_select},
            {batch_select},
            {physical_select},
            {draft_select},
            i.disabled               AS _disabled,
            COALESCE(i.custom_normalized_title, NULL)  AS _raw_norm,
            COALESCE(NULLIF(TRIM(i.custom_normalized_title), ''), i.item_name) AS normalized_title,
            COALESCE(i.custom_review_notes, NULL)      AS review_notes,
            i.image                  AS image,
            i.modified               AS last_synced,
            i._user_tags             AS _user_tags,
            ip.price_list_rate       AS list_price,
            bp.price_list_rate       AS buying_price,
            i.last_purchase_rate     AS last_purchase_rate,
            ib.barcode               AS barcode,
            {bin_select}
        FROM `tabItem` i
        LEFT JOIN (
            SELECT item_code, MAX(price_list_rate) AS price_list_rate
            FROM `tabItem Price`
            WHERE price_list = %(price_list)s
              AND selling = 1
            GROUP BY item_code
        ) ip ON ip.item_code = i.item_code
        LEFT JOIN (
            SELECT item_code, MAX(price_list_rate) AS price_list_rate
            FROM `tabItem Price`
            WHERE price_list = %(buying_price_list)s
              AND buying = 1
            GROUP BY item_code
        ) bp ON bp.item_code = i.item_code
        LEFT JOIN (
            SELECT parent, barcode
            FROM `tabItem Barcode`
            WHERE idx = (
                SELECT MIN(idx2.idx)
                FROM `tabItem Barcode` idx2
                WHERE idx2.parent = `tabItem Barcode`.parent
            )
        ) ib ON ib.parent = i.item_code
        {bin_join}
        {val_join}
        WHERE {where_clause}
        ORDER BY {"i.modified DESC" if values.get("modified_after") else "i.item_name ASC"}
        LIMIT %(page_length)s OFFSET %(offset)s
    """
    values["page_length"] = page_length
    values["offset"] = offset

    rows = frappe.db.sql(sql, values, as_dict=True)

    if rows:
        from erpnext.erpnext_integrations.ecommerce_api.tags_api import (
            migrate_item_user_tags,
            tags_map_for_docs,
        )

        codes = [r["client_sku"] for r in rows]
        tags_by_item = tags_map_for_docs("Item", codes)
        from erpnext.erpnext_integrations.ecommerce_api.tax_api import item_tax_map

        tax_by_item = item_tax_map(codes)
        for row in rows:
            row.pop("_user_tags", None)
            item_tags = tags_by_item.get(row["client_sku"], [])
            if not item_tags:
                item_tags = migrate_item_user_tags(row["client_sku"])
            row["tags"] = item_tags
            tax = tax_by_item.get(row["client_sku"])
            row["tax_rate"] = tax["tax_rate"] if tax else None
            row["tax_names"] = tax["tax_names"] if tax else []
            row["tax_template"] = tax["tax_template"] if tax else None
            row["is_active"] = 0 if row.pop("_disabled", 0) else 1
            row.pop("_raw_norm", None)
            buying = flt(row.pop("buying_price", None) or 0)
            last_purchase = flt(row.pop("last_purchase_rate", None) or 0)
            valuation = flt(row.pop("valuation_rate", None) or 0)
            if buying > 0:
                # From Standard Buying list; blue when auto (65% selling), black if manual.
                row["cost_price"] = buying
                row["cost_from_buying"] = 1
            else:
                # Last purchase / valuation estimate → blue in UI (no buying price).
                estimate = last_purchase if last_purchase > 0 else valuation
                row["cost_price"] = estimate if estimate > 0 else None
                row["cost_from_buying"] = 0

    # Always attach selling prices by list so the grid can show one column per list.
    if rows:
        codes = [r["client_sku"] for r in rows]
        by_item = _selling_prices_map(codes)
        try:
            from erpnext.erpnext_integrations.ecommerce_api.price_list_rules import (
                selling_price_meta_map,
            )

            meta_by_item = selling_price_meta_map(codes)
        except Exception:
            meta_by_item = {}
        attr_by_item = _item_attributes_map(codes)
        for row in rows:
            row["prices"] = by_item.get(row["client_sku"], {})
            row["price_meta"] = meta_by_item.get(row["client_sku"], {})
            row["attributes"] = attr_by_item.get(row["client_sku"], {})

    if rows:
        from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
            enrich_rows_with_pack_graph,
        )

        enrich_rows_with_pack_graph(rows)

    count_vals = {k: v for k, v in values.items() if k not in ("page_length", "offset")}
    total = frappe.db.sql(
        f"SELECT COUNT(*) AS c FROM `tabItem` i WHERE {where_clause}",
        count_vals,
        as_dict=True,
    )[0]["c"]

    return {"rows": rows, "total": total}


def _item_attributes_map(item_codes: list) -> dict:
    if not item_codes:
        return {}
    ph = ", ".join(["%s"] * len(item_codes))
    try:
        rows = frappe.db.sql(
            f"""
            SELECT parent, attribute, attribute_value
            FROM `tabItem Variant Attribute`
            WHERE parent IN ({ph})
            """,
            tuple(item_codes),
            as_dict=True,
        )
    except Exception:
        return {}
    out: dict = {}
    for r in rows:
        out.setdefault(r.parent, {})[r.attribute] = r.attribute_value or ""
    return out


@frappe.whitelist()
def list_item_attribute_names():
    """Names of Item Attribute docs — used as optional product-table columns."""
    try:
        names = frappe.get_all(
            "Item Attribute",
            fields=["name"],
            order_by="name",
            ignore_permissions=True,
        )
    except Exception:
        return []
    return [n.name for n in names if n.get("name")]


@frappe.whitelist()
def list_uoms(catalog_only=1):
    """Enabled UOMs as ``[{name, kind}, …]`` (p20).

    Default ``catalog_only=1``: WEIGHT / Nos / CAJA (and Box aliases) plus
    UOMs created with an explicit ``custom_uom_kind`` — not the full ERPNext
    scientific UOM library. Pass ``catalog_only=0`` for every enabled UOM.
    """
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import list_uoms_with_kind

    return list_uoms_with_kind(catalog_only=catalog_only)


@frappe.whitelist()
def delete_uom(name=None):
    """Disable a custom catalog UOM (Settings → General). Built-ins stay locked.

    In-use UOMs (Item stock/weight UOM or conversion rows) cannot be removed.
    Re-add via ``ensure_product_lookup`` to re-enable.
    """
    frappe.has_permission("Item", "write", throw=True)
    if isinstance(name, (list, dict, tuple)):
        frappe.throw(_("Name is required"))
    label = cstr(name).strip() if name is not None else ""
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import delete_catalog_uom

    out = delete_catalog_uom(label)
    frappe.db.commit()
    return out


@frappe.whitelist(allow_guest=True)
def get_unit_sku_graph(item_code=None):
    """Pack DAG slice for one SKU: path to leaf, parents that pack this SKU, contents helper."""
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
        format_pack_contents,
        leaf_factor,
    )

    code = (item_code or "").strip()
    if not code:
        frappe.throw(_("Item code is required"))
    info = leaf_factor(code)
    parents = []
    if frappe.db.has_column("Item", "custom_unit_sku"):
        parents = frappe.get_all(
            "Item",
            filters={"custom_unit_sku": code},
            fields=["name", "item_name", "custom_pack_qty", "stock_uom"],
            ignore_permissions=True,
        )
    return {
        "item_code": code,
        "leaf": info["leaf"],
        "factor": info["factor"],
        "path": info["path"],
        "depth": info["depth"],
        "parents": [
            {
                "item_code": p.name,
                "title": p.item_name,
                "pack_qty": p.custom_pack_qty,
                "stock_uom": p.stock_uom,
            }
            for p in parents
        ],
        "contents": format_pack_contents(1, code),
    }


@frappe.whitelist(allow_guest=True)
def format_item_pack_contents(item_code=None, qty=1, lang="es"):
    """Catalog / POS / armado contents line for a contenedor qty."""
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import format_pack_contents

    code = (item_code or "").strip()
    if not code:
        frappe.throw(_("Item code is required"))
    return format_pack_contents(qty, code, lang=lang or "es")


# ---------------------------------------------------------------------------
# save_product_row
# ---------------------------------------------------------------------------

# Version.ref_doctype = Item history labels shown in Historial (reuse tabVersion).
_ITEM_HISTORY_FIELD_LABEL = {
    "item_name": "source_title",
    "item_group": "source_category",
    "stock_uom": "stock_uom",
    "brand": "brand",
    "image": "image",
    "custom_pack_qty": "pack_qty",
    "custom_pack_size": "pack_size",
    "custom_pack_unit": "unit",
    "custom_unit_sku": "unit_sku",
    "custom_normalized_title": "normalized_title",
    "custom_review_notes": "review_notes",
    "weight_per_unit": "weight_per_unit",
    "custom_unit_weight_min": "unit_weight_min",
    "custom_unit_weight_max": "unit_weight_max",
    "custom_min_sell_qty": "min_sell_qty",
    "custom_max_sell_qty_day": "max_sell_qty_day",
    "shelf_life_in_days": "sell_by_days",
    "disabled": "is_active",
}

_ITEM_HISTORY_FIELD_REVERSE = {v: k for k, v in _ITEM_HISTORY_FIELD_LABEL.items()}


def _item_barcode_value(item_code: str) -> str | None:
    rows = frappe.get_all(
        "Item Barcode",
        filters={"parent": item_code},
        fields=["barcode"],
        order_by="idx asc",
        limit=1,
    )
    if not rows:
        return None
    val = (rows[0].get("barcode") or "").strip()
    return val or None


def _item_tags_value(item_code: str) -> str:
    try:
        from erpnext.erpnext_integrations.ecommerce_api.tags_api import get_tags_for_doc

        tags = get_tags_for_doc("Item", item_code) or []
        return ", ".join(sorted(str(t).strip() for t in tags if str(t).strip()))
    except Exception:
        return ""


def _normalize_history_val(field: str, val):
    if field == "disabled":
        return 1 if not cint(val) else 0  # store as is_active
    if val is None:
        return None
    if isinstance(val, str):
        return val.strip() or None
    return val


def _log_item_field_history(item_code: str, changes: list[tuple[str, object, object]]) -> None:
    from erpnext.erpnext_integrations.ecommerce_api.table_history import log_field_changes

    log_field_changes("Item", item_code, changes)


def _save_product_row_impl(item_code, changes, price_list=None, commit=True, warehouse=None):
    if isinstance(changes, str):
        changes = json.loads(changes)

    changes = dict(changes)
    stock_qty_target = changes.pop("stock_qty", None)
    stock_qty_mode = changes.pop("stock_qty_mode", None)
    changes.pop("cost_from_buying", None)

    # Allow clearing pack qty/size/unit (DB Int columns are often NOT NULL by default).
    if any(k in changes for k in ("pack_qty", "pack_size", "unit")):
        _ensure_pack_columns_nullable()
        for pack_key in ("pack_qty", "pack_size", "unit"):
            if pack_key in changes:
                changes[pack_key] = _normalize_pack_change_value(pack_key, changes.get(pack_key))

    # Ecommerce API-key callers may not hold Item write roles; whitelist is the gate.
    frappe.flags.ignore_permissions = True
    try:
        pl = price_list or _default_price_list()

        direct_field_map = {
            "source_title": "item_name",
            "stock_uom": "stock_uom",
            "pack_qty": "custom_pack_qty",
            "pack_size": "custom_pack_size",
            "unit": "custom_pack_unit",
            "normalized_title": "custom_normalized_title",
            "review_notes": "custom_review_notes",
            "image": "image",
            "source_category": "item_group",
            "weight_per_unit": "weight_per_unit",
            "weight_uom": "weight_uom",
            "unit_weight_min": "custom_unit_weight_min",
            "unit_weight_max": "custom_unit_weight_max",
            "min_sell_qty": "custom_min_sell_qty",
            "max_sell_qty_day": "custom_max_sell_qty_day",
            "sell_by_days": "shelf_life_in_days",
            "physical_section": "custom_physical_section",
            # Catalog «Controlar stock» — opt-in badge flag (not raw ERPNext is_stock_item).
            "is_stock_item": "custom_control_stock",
        }
        direct_field_map = {
            k: v for k, v in direct_field_map.items() if frappe.db.has_column("Item", v)
        }

        # Coerce / validate weight band + sell-by (plazo comercial) days.
        for weight_key in ("weight_per_unit", "unit_weight_min", "unit_weight_max"):
            if weight_key not in changes:
                continue
            raw = changes.get(weight_key)
            if raw in (None, "", "null", "undefined"):
                changes[weight_key] = None
            else:
                try:
                    changes[weight_key] = max(0.0, flt(raw))
                except (TypeError, ValueError):
                    changes[weight_key] = None
        for sell_key in ("min_sell_qty", "max_sell_qty_day"):
            if sell_key not in changes:
                continue
            raw = changes.get(sell_key)
            if raw in (None, "", "null", "undefined"):
                changes[sell_key] = None
            else:
                try:
                    changes[sell_key] = max(0.0, flt(raw))
                except (TypeError, ValueError):
                    changes[sell_key] = None
        if "min_sell_qty" in changes or "max_sell_qty_day" in changes:
            mn = changes.get("min_sell_qty")
            mx = changes.get("max_sell_qty_day")
            if mn is None and "min_sell_qty" not in changes and frappe.db.has_column(
                "Item", "custom_min_sell_qty"
            ):
                mn = frappe.db.get_value("Item", item_code, "custom_min_sell_qty")
            if mx is None and "max_sell_qty_day" not in changes and frappe.db.has_column(
                "Item", "custom_max_sell_qty_day"
            ):
                mx = frappe.db.get_value("Item", item_code, "custom_max_sell_qty_day")
            if mn not in (None, "") and mx not in (None, "") and flt(mn) > 0 and flt(mx) > 0:
                if flt(mn) > flt(mx):
                    frappe.throw(_("Min sell qty cannot be greater than max sell qty / day"))
        if "sell_by_days" in changes:
            raw = changes.get("sell_by_days")
            if raw in (None, "", "null", "undefined"):
                changes["sell_by_days"] = None
            else:
                try:
                    changes["sell_by_days"] = max(0, cint(raw))
                except (TypeError, ValueError):
                    changes["sell_by_days"] = None
        wmin = changes.get("unit_weight_min") if "unit_weight_min" in changes else None
        wmax = changes.get("unit_weight_max") if "unit_weight_max" in changes else None
        if wmin is None and "unit_weight_min" not in changes and frappe.db.has_column("Item", "custom_unit_weight_min"):
            wmin = frappe.db.get_value("Item", item_code, "custom_unit_weight_min")
        if wmax is None and "unit_weight_max" not in changes and frappe.db.has_column("Item", "custom_unit_weight_max"):
            wmax = frappe.db.get_value("Item", item_code, "custom_unit_weight_max")
        if wmin is not None and wmax is not None and flt(wmin) > flt(wmax):
            frappe.throw(_("Min unit weight cannot be greater than max unit weight"))

        if "unit_sku" in changes:
            if not _ensure_unit_sku_column():
                frappe.throw(
                    _("Item field custom_unit_sku is missing; cannot save Unit SKU. Run bench migrate.")
                )
            from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
                validate_unit_sku_link,
            )

            validate_unit_sku_link(
                item_code,
                changes.get("unit_sku"),
                changes.get("pack_qty") if "pack_qty" in changes else None,
            )
            direct_field_map["unit_sku"] = "custom_unit_sku"
        elif frappe.db.has_column("Item", "custom_unit_sku"):
            direct_field_map["unit_sku"] = "custom_unit_sku"

        updates: dict = {}

        for grid_field, item_field in direct_field_map.items():
            if grid_field in changes:
                updates[item_field] = changes[grid_field]

        if "is_active" in changes:
            updates["disabled"] = 0 if cint(changes["is_active"]) else 1
            # Activating clears draft. Manual deactivate keeps/clears draft flag
            # unless caller explicitly passes is_draft.
            if frappe.db.has_column("Item", "custom_is_draft"):
                if cint(changes["is_active"]):
                    updates["custom_is_draft"] = 0
                elif "is_draft" in changes:
                    updates["custom_is_draft"] = 1 if cint(changes["is_draft"]) else 0
                else:
                    # Explicit deactivate of a live product → not a draft.
                    updates["custom_is_draft"] = 0
        elif "is_draft" in changes and frappe.db.has_column("Item", "custom_is_draft"):
            updates["custom_is_draft"] = 1 if cint(changes["is_draft"]) else 0

        if "brand" in changes:
            updates["brand"] = _ensure_brand(changes.get("brand") or "")

        if "source_category" in changes:
            group_name = (changes.get("source_category") or "").strip()
            updates["item_group"] = _ensure_item_group(group_name) if group_name else None

        uom_rewrite = None
        if "stock_uom" in changes:
            uom_name = (changes.get("stock_uom") or "").strip()
            new_uom = _normalize_stock_uom(uom_name) if uom_name else None
            updates["stock_uom"] = new_uom
            prev_uom = cstr(frappe.db.get_value("Item", item_code, "stock_uom") or "").strip()
            if new_uom and prev_uom and prev_uom != cstr(new_uom):
                # Defer past-transaction rewrite after set_value (avoids Item.validate SLE block).
                uom_rewrite = (prev_uom, cstr(new_uom))
                updates.pop("stock_uom", None)

        # WEIGHT/medida must always carry a measure (default Kg) — coerce on write.
        from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import is_medida_uom

        eff_uom = (
            (uom_rewrite[1] if uom_rewrite else None)
            or updates.get("stock_uom")
            or cstr(frappe.db.get_value("Item", item_code, "stock_uom") or "").strip()
        )
        if "custom_pack_unit" in updates:
            updates["custom_pack_unit"] = _coerce_weight_pack_unit(
                eff_uom, updates.get("custom_pack_unit")
            )
        elif is_medida_uom(eff_uom) and frappe.db.has_column("Item", "custom_pack_unit"):
            cur_unit = cstr(
                frappe.db.get_value("Item", item_code, "custom_pack_unit") or ""
            ).strip()
            if not cur_unit:
                updates["custom_pack_unit"] = _coerce_weight_pack_unit(eff_uom, None)

        if "custom_control_stock" in updates:
            updates["custom_control_stock"] = 1 if cint(updates["custom_control_stock"]) else 0

        history: list[tuple[str, object, object]] = []

        if updates:
            cols = list(updates.keys())
            old_row = frappe.db.get_value("Item", item_code, cols, as_dict=True) or {}
            for item_field, new_val in updates.items():
                old_val = old_row.get(item_field)
                label = _ITEM_HISTORY_FIELD_LABEL.get(item_field, item_field)
                if item_field == "custom_control_stock":
                    label = "is_stock_item"
                history.append(
                    (
                        label,
                        _normalize_history_val(item_field, old_val),
                        _normalize_history_val(item_field, new_val),
                    )
                )
            frappe.db.set_value("Item", item_code, updates)
            # Enabling catalog stock control also turns on ERPNext stock tracking.
            if cint(updates.get("custom_control_stock")):
                if not cint(frappe.db.get_value("Item", item_code, "is_stock_item")):
                    frappe.db.set_value("Item", item_code, "is_stock_item", 1)

        if uom_rewrite:
            from erpnext.erpnext_integrations.ecommerce_api.api import force_rewrite_item_stock_uom

            force_rewrite_item_stock_uom(item_code, uom_rewrite[1], uom_rewrite[0])
            history.append(("stock_uom", uom_rewrite[0], uom_rewrite[1]))

        unit_link = changes.get("unit_sku") if "unit_sku" in changes else ""
        if "unit_sku" not in changes and frappe.db.has_column("Item", "custom_unit_sku"):
            unit_link = frappe.db.get_value("Item", item_code, "custom_unit_sku") or ""
        pack_link = changes.get("pack_qty") if "pack_qty" in changes else None
        if pack_link is None and frappe.db.has_column("Item", "custom_pack_qty"):
            pack_link = frappe.db.get_value("Item", item_code, "custom_pack_qty")
        # Pack SKUs that sell via a linked unit SKU do not track warehouse stock.
        if (unit_link or "").strip() and (unit_link or "").strip() != item_code and flt(pack_link) > 1:
            frappe.db.set_value("Item", item_code, "is_stock_item", 0)
            if frappe.db.has_column("Item", "custom_control_stock"):
                frappe.db.set_value("Item", item_code, "custom_control_stock", 0)
            stock_qty_target = None

        if "list_price" in changes:
            _upsert_item_price(item_code, flt(changes["list_price"]), pl)

        if "cost_price" in changes and changes["cost_price"] not in (None, ""):
            _upsert_item_price_buying(item_code, flt(changes["cost_price"]))

        extra_prices = changes.get("extra_prices")
        if isinstance(extra_prices, dict):
            for list_name, rate in extra_prices.items():
                name = (list_name or "").strip()
                if not name or name == pl:
                    continue
                if rate in (None, ""):
                    continue
                _upsert_item_price(item_code, flt(rate), name)

        if "barcode" in changes:
            old_bc = _item_barcode_value(item_code)
            new_bc = (changes.get("barcode") or "").strip() or None
            _upsert_barcode(item_code, changes["barcode"])
            history.append(("barcode", old_bc, new_bc))

        if "tags" in changes:
            old_tags = _item_tags_value(item_code)
            _sync_tags(item_code, changes["tags"])
            new_tags = _item_tags_value(item_code)
            history.append(("tags", old_tags or None, new_tags or None))

        if "taxes" in changes:
            from erpnext.erpnext_integrations.ecommerce_api.tax_api import apply_item_taxes, item_tax_map

            old_tax = ", ".join((item_tax_map([item_code]).get(item_code) or {}).get("tax_names") or [])
            apply_item_taxes(item_code, changes["taxes"])
            new_tax = ", ".join((item_tax_map([item_code]).get(item_code) or {}).get("tax_names") or [])
            history.append(("taxes", old_tax or None, new_tax or None))

        if stock_qty_target is not None:
            if not warehouse:
                frappe.throw(
                    _(
                        "Select a warehouse in Product Manager before saving quantity changes. "
                        "Fix: pick a warehouse in the toolbar, then sync again."
                    )
                )
            # Saving qty (recepción / manual) turns on stock control when off.
            if _ensure_item_tracks_stock(item_code):
                history.append(("is_stock_item", 0, 1))
            # Dirty / null mode → absolute set (legacy Product Manager behaviour).
            mode = cstr(stock_qty_mode or "set").strip().lower()
            if mode in ("", "null", "undefined", "none"):
                mode = "set"
            old_qty = flt(
                frappe.db.get_value(
                    "Bin",
                    {"item_code": item_code, "warehouse": warehouse},
                    "actual_qty",
                )
                or 0
            )
            if mode == "add":
                from erpnext.erpnext_integrations.ecommerce_api.api import update_stock

                delta = flt(stock_qty_target)
                if abs(delta) < 1e-9:
                    new_qty = old_qty
                else:
                    res = update_stock(item_code, warehouse, delta)
                    new_qty = flt(res.get("new_qty") if isinstance(res, dict) else old_qty + delta)
                history.append(("stock_qty", old_qty, new_qty))
            else:
                _reconcile_item_stock_qty(item_code, warehouse, flt(stock_qty_target))
                history.append(("stock_qty", old_qty, flt(stock_qty_target)))

        if history:
            _log_item_field_history(item_code, history)

        warnings = []
        sell_by = None
        if "sell_by_days" in changes:
            sell_by = changes.get("sell_by_days")
        elif frappe.db.has_column("Item", "shelf_life_in_days"):
            sell_by = frappe.db.get_value("Item", item_code, "shelf_life_in_days")
        if cint(sell_by or 0) > 0 and frappe.db.has_column("Item", "has_batch_no"):
            has_batch = cint(frappe.db.get_value("Item", item_code, "has_batch_no") or 0)
            has_exp = cint(frappe.db.get_value("Item", item_code, "has_expiry_date") or 0)
            if not (has_batch and has_exp):
                warnings.append(
                    _(
                        "Sell-by days are set, but lot/expiry tracking is off on this item. "
                        "Enable Has Batch No and Has Expiry Date in Desk if you need FEFO — "
                        "not auto-enabled."
                    )
                )

        if commit:
            frappe.db.commit()
        modified = frappe.db.get_value("Item", item_code, "modified")
        out = {"ok": True, "modified": str(modified)}
        if warnings:
            out["warnings"] = warnings
        return out
    finally:
        frappe.flags.ignore_permissions = False


@frappe.whitelist()
def save_product_row(item_code, changes, price_list=None, warehouse=None):
    return _save_product_row_impl(
        item_code,
        changes,
        price_list=price_list,
        commit=True,
        warehouse=warehouse,
    )


def _upsert_barcode(item_code: str, barcode: str) -> None:
    if not barcode:
        return
    item_doc = frappe.get_doc("Item", item_code)
    if item_doc.barcodes:
        item_doc.barcodes[0].barcode = barcode
    else:
        item_doc.append("barcodes", {"barcode": barcode})
    item_doc.save(ignore_permissions=True)


def _sync_tags(item_code: str, new_tags) -> None:
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import set_tags_for_doc

    set_tags_for_doc("Item", item_code, tags=new_tags, commit=False)


# ---------------------------------------------------------------------------
# save_product_rows_bulk
# ---------------------------------------------------------------------------


@frappe.whitelist()
def save_product_rows_bulk(rows, price_list=None, warehouse=None):
    if isinstance(rows, str):
        rows = json.loads(rows)

    frappe.has_permission("Item", "write", throw=True)

    results = []
    for entry in rows:
        result = _save_product_row_impl(
            entry["item_code"],
            entry["changes"],
            price_list=price_list,
            commit=False,
            warehouse=warehouse,
        )
        results.append(result)

    frappe.db.commit()
    return results


@frappe.whitelist()
def generate_item_code(exclude_codes=None):
    """Generate a new unique SKU/item_code for POS product creation flows."""
    frappe.has_permission("Item", "write", throw=True)
    item_code = _generate_unique_item_code(exclude_codes=exclude_codes)
    return {"item_code": item_code}


@frappe.whitelist()
def check_item_code_available(item_code=None, exclude=None):
    """Preview whether a SKU can be used for create or rename (never throws)."""
    return _item_code_availability(item_code, exclude=exclude)


@frappe.whitelist()
def rename_product_sku(item_code=None, new_item_code=None, confirmed_available=0):
    """Rename Item primary key / ``item_code``.

    ERPNext ``allow_rename`` + Link updates are forced with ``ignore_permissions``
    so API-key callers can rename. Data fields that store SKUs (Unit SKU, import
    review) are retargeted after rename. Requires ``confirmed_available=1`` when
    the code actually changes.
    """
    old = _coerce_item_code_candidate(item_code)
    new = _coerce_item_code_candidate(new_item_code)
    if not old:
        frappe.throw(_("Current SKU is required"))
    if not frappe.db.exists("Item", old):
        frappe.throw(_("Item {0} not found").format(old))

    info = _item_code_availability(new, exclude=old)
    if info.get("reason") == "unchanged":
        return {"ok": 1, "item_code": old, "previous": old, "renamed": 0}
    if not info.get("available"):
        _throw_item_code_unavailable(info)
    if not cint(confirmed_available):
        frappe.throw(_("Confirm that the new SKU is not already taken"))

    _rename_item_forced(old, new)
    _retarget_non_link_item_refs(old, new)
    frappe.db.commit()
    return {"ok": 1, "item_code": new, "previous": old, "renamed": 1}


@frappe.whitelist()
def create_product_row(item_code=None, changes=None, price_list=None, activate=0, warehouse=None):
    """Create a new Item from POS products page and optionally activate it."""
    frappe.has_permission("Item", "write", throw=True)

    if isinstance(changes, str):
        changes = json.loads(changes)
    changes = changes or {}
    if isinstance(warehouse, str) and not warehouse.strip():
        warehouse = None

    title = (changes.get("source_title") or "").strip()
    if not title:
        frappe.throw(_("Product name is required"))

    candidate_code = _coerce_item_code_candidate(
        item_code if item_code not in (None, "") else changes.get("client_sku")
    )
    if not candidate_code:
        candidate_code = _generate_unique_item_code()
    else:
        info = _item_code_availability(candidate_code)
        if not info.get("available"):
            _throw_item_code_unavailable(info)
        candidate_code = info["item_code"]

    is_active = 1 if cint(activate) else cint(changes.get("is_active") or 0)
    # Suggestion / Save-without-activate paths create Drafts (inactive + flagged).
    # Activating (or Save and Activate) clears the draft flag.
    if "is_draft" in changes:
        is_draft = 1 if cint(changes.get("is_draft")) else 0
    else:
        is_draft = 0 if is_active else 1
    if is_active:
        is_draft = 0
    item_group = (changes.get("source_category") or "").strip() or _default_item_group()
    stock_uom = _normalize_stock_uom(changes.get("stock_uom"))

    if not frappe.db.exists("Item Group", item_group):
        item_group = _default_item_group()

    brand_name = (changes.get("brand") or "").strip()
    if brand_name and not frappe.db.exists("Brand", brand_name):
        frappe.get_doc({"doctype": "Brand", "brand": brand_name}).insert(ignore_permissions=True)

    _ensure_pack_columns_nullable()
    ensure_product_manager_custom_fields()
    pack_qty = _normalize_pack_change_value("pack_qty", changes.get("pack_qty"))
    pack_size = _normalize_pack_change_value("pack_size", changes.get("pack_size"))
    pack_unit = _coerce_weight_pack_unit(
        stock_uom, _normalize_pack_change_value("unit", changes.get("unit"))
    )

    # Catalog stock badges opt-in (custom_control_stock). ERPNext is_stock_item
    # follows when enabling; both default off for new products.
    if "is_stock_item" in changes:
        track_stock = 1 if cint(changes.get("is_stock_item")) else 0
    else:
        track_stock = 0

    item_payload = {
        "doctype": "Item",
        "item_code": candidate_code,
        "item_name": title,
        "item_group": item_group,
        "stock_uom": stock_uom,
        "is_stock_item": track_stock,
        "disabled": 0 if is_active else 1,
        "brand": brand_name or None,
        "custom_normalized_title": (changes.get("normalized_title") or "").strip() or None,
        "custom_pack_qty": pack_qty,
        "custom_pack_size": pack_size,
        "custom_pack_unit": pack_unit,
        "custom_review_notes": (changes.get("review_notes") or "").strip() or None,
        "image": (changes.get("image") or "").strip() or None,
    }
    if frappe.db.has_column("Item", "custom_control_stock"):
        item_payload["custom_control_stock"] = track_stock
    if frappe.db.has_column("Item", "custom_is_draft"):
        item_payload["custom_is_draft"] = 1 if is_draft else 0
    item_doc = frappe.get_doc(item_payload)

    if "unit_sku" in changes:
        if not _ensure_unit_sku_column():
            frappe.throw(
                _("Item field custom_unit_sku is missing; cannot save Unit SKU. Run bench migrate.")
            )
        unit_sku = (changes.get("unit_sku") or "").strip()
        if unit_sku:
            from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
                validate_unit_sku_link,
            )

            validate_unit_sku_link(candidate_code, unit_sku, pack_qty)
        item_doc.custom_unit_sku = unit_sku or None

    def _coerce_float(raw):
        if raw in (None, "", "null", "undefined"):
            return None
        try:
            return max(0.0, flt(raw))
        except (TypeError, ValueError):
            return None

    if "weight_per_unit" in changes and frappe.db.has_column("Item", "weight_per_unit"):
        item_doc.weight_per_unit = _coerce_float(changes.get("weight_per_unit"))
    if "unit_weight_min" in changes and frappe.db.has_column("Item", "custom_unit_weight_min"):
        item_doc.custom_unit_weight_min = _coerce_float(changes.get("unit_weight_min"))
    if "unit_weight_max" in changes and frappe.db.has_column("Item", "custom_unit_weight_max"):
        item_doc.custom_unit_weight_max = _coerce_float(changes.get("unit_weight_max"))
    wmin = getattr(item_doc, "custom_unit_weight_min", None)
    wmax = getattr(item_doc, "custom_unit_weight_max", None)
    if wmin is not None and wmax is not None and flt(wmin) > flt(wmax):
        frappe.throw(_("Min unit weight cannot be greater than max unit weight"))
    if "min_sell_qty" in changes and frappe.db.has_column("Item", "custom_min_sell_qty"):
        item_doc.custom_min_sell_qty = _coerce_float(changes.get("min_sell_qty"))
    if "max_sell_qty_day" in changes and frappe.db.has_column("Item", "custom_max_sell_qty_day"):
        item_doc.custom_max_sell_qty_day = _coerce_float(changes.get("max_sell_qty_day"))
    smin = getattr(item_doc, "custom_min_sell_qty", None)
    smax = getattr(item_doc, "custom_max_sell_qty_day", None)
    if smin is not None and smax is not None and flt(smin) > 0 and flt(smax) > 0 and flt(smin) > flt(smax):
        frappe.throw(_("Min sell qty cannot be greater than max sell qty / day"))
    if "sell_by_days" in changes and frappe.db.has_column("Item", "shelf_life_in_days"):
        raw = changes.get("sell_by_days")
        if raw in (None, "", "null", "undefined"):
            item_doc.shelf_life_in_days = 0
        else:
            try:
                item_doc.shelf_life_in_days = max(0, cint(raw))
            except (TypeError, ValueError):
                item_doc.shelf_life_in_days = 0

    item_doc.insert(ignore_permissions=True)

    # Document insert can coerce empty Int/Float to 0; force true NULL when cleared.
    null_pack = {}
    if "pack_qty" in changes and pack_qty is None:
        null_pack["custom_pack_qty"] = None
    if "pack_size" in changes and pack_size is None:
        null_pack["custom_pack_size"] = None
    if "unit" in changes and pack_unit is None:
        null_pack["custom_pack_unit"] = None
    if null_pack:
        frappe.db.set_value("Item", candidate_code, null_pack, update_modified=False)

    create_history: list[tuple[str, object, object]] = [
        ("source_title", None, title),
        ("source_category", None, item_group),
        ("stock_uom", None, stock_uom),
        ("is_stock_item", None, track_stock),
        ("is_active", None, 1 if is_active else 0),
        ("is_draft", None, 1 if is_draft else 0),
    ]
    if brand_name:
        create_history.append(("brand", None, brand_name))
    if changes.get("normalized_title"):
        create_history.append(("normalized_title", None, changes.get("normalized_title")))
    if pack_qty not in (None, ""):
        create_history.append(("pack_qty", None, pack_qty))
    if pack_size not in (None, ""):
        create_history.append(("pack_size", None, pack_size))
    if pack_unit:
        create_history.append(("unit", None, pack_unit))
    if changes.get("unit_sku"):
        create_history.append(("unit_sku", None, changes.get("unit_sku")))
    if changes.get("review_notes"):
        create_history.append(("review_notes", None, changes.get("review_notes")))
    if changes.get("image"):
        create_history.append(("image", None, changes.get("image")))

    if changes.get("list_price") not in (None, ""):
        _upsert_item_price(candidate_code, flt(changes.get("list_price")), price_list)

    if changes.get("cost_price") not in (None, ""):
        _upsert_item_price_buying(candidate_code, flt(changes.get("cost_price")))

    barcode = (changes.get("barcode") or "").strip()
    if barcode:
        _upsert_barcode(candidate_code, barcode)
        create_history.append(("barcode", None, barcode))

    if "tags" in changes:
        _sync_tags(candidate_code, changes.get("tags"))
        tags_val = _item_tags_value(candidate_code)
        if tags_val:
            create_history.append(("tags", None, tags_val))

    queued_image_search = False
    if title:
        try:
            from erpnext.image_search.api import enqueue_product_image_search

            enqueue_product_image_search("Item", candidate_code, "Low")
            queued_image_search = True
        except Exception:
            frappe.log_error(
                title="Create Product - Image Search Queue Error",
                message=f"Could not queue image search for {candidate_code}",
            )

    if warehouse and changes.get("stock_qty") is not None:
        mode = cstr(changes.get("stock_qty_mode") or "set").strip().lower()
        if mode in ("", "null", "undefined", "none"):
            mode = "set"
        if mode == "add":
            from erpnext.erpnext_integrations.ecommerce_api.api import update_stock

            delta = flt(changes["stock_qty"])
            if abs(delta) >= 1e-9:
                res = update_stock(candidate_code, warehouse, delta)
                new_qty = flt(res.get("new_qty") if isinstance(res, dict) else delta)
            else:
                new_qty = 0.0
            create_history.append(("stock_qty", None, new_qty))
        else:
            _reconcile_item_stock_qty(candidate_code, warehouse, flt(changes["stock_qty"]))
            create_history.append(("stock_qty", None, flt(changes["stock_qty"])))

    _log_item_field_history(candidate_code, create_history)

    frappe.db.commit()

    modified = frappe.db.get_value("Item", candidate_code, "modified")
    try:
        from erpnext.erpnext_integrations.ecommerce_api.webhook_api import emit_ecommerce_webhook

        emit_ecommerce_webhook(
            "item_created",
            {"item_code": candidate_code, "item_name": title, "item_group": item_group},
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "webhook item_created")
    return {
        "ok": True,
        "item_code": candidate_code,
        "modified": str(modified),
        "queued_image_search": queued_image_search,
    }


# ---------------------------------------------------------------------------
# set_active_bulk
# ---------------------------------------------------------------------------


@frappe.whitelist()
def set_active_bulk(item_codes, is_active):
    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes)

    disabled_val = 0 if cint(is_active) else 1
    has_draft = frappe.db.has_column("Item", "custom_is_draft")
    frappe.flags.ignore_permissions = True
    try:
        for code in item_codes:
            vals = {"disabled": disabled_val}
            if has_draft:
                # Activate clears draft; deactivate of a live product is not a draft.
                vals["custom_is_draft"] = 0
            frappe.db.set_value("Item", code, vals)
        frappe.db.commit()
    finally:
        frappe.flags.ignore_permissions = False
    return {"ok": True, "updated": len(item_codes)}


# ---------------------------------------------------------------------------
# upload_item_image — base64; server re-encodes to 256×256 JPEG
# ---------------------------------------------------------------------------


@frappe.whitelist()
def upload_item_image(item_code, filedata, filename="image.png"):
    """Upload base64 image; server re-encodes to 256×256 (PNG first, JPEG fallback)."""
    frappe.has_permission("Item", "write", throw=True)
    if not filedata:
        frappe.throw(_("No file data"))

    raw = filedata.split(",", 1)[1] if "," in filedata else filedata
    content = base64.b64decode(raw)

    from erpnext.image_search.thumb import materialize_item_thumb

    file_url = materialize_item_thumb(
        item_code, content, crop=None, commit=True, variant="temp", set_item_image=True
    )
    return {"ok": True, "image": file_url}


@frappe.whitelist()
def crop_item_image(item_code, crop, candidate_name=None, filedata=None):
    """
    Apply a relative 0–1 crop box and save a local 256×256 Item thumb.

    Prefer candidate_name (re-download remote) or filedata (upload).
    If both empty, recrop from current local Item.image (/files/ only).

    Local write prefers PNG (keeps alpha from bg-removal); falls back to JPEG.
    """
    frappe.has_permission("Item", "write", throw=True)
    if isinstance(crop, str):
        crop = json.loads(crop) if crop else None
    if not crop or not isinstance(crop, dict):
        frappe.throw(_("Crop box required"))

    from erpnext.image_search.thumb import (
        download_image_bytes,
        mark_candidate_downloaded,
        materialize_item_thumb,
        promote_item_image_to_final,
        read_local_file_bytes,
    )

    image_bytes = None
    selected_candidate = None

    if candidate_name:
        frappe.flags.ignore_permissions = True
        try:
            candidate = frappe.get_doc("Product Image Candidate", candidate_name)
        finally:
            frappe.flags.ignore_permissions = False
        if candidate.product_type != "Item" or candidate.product_id != item_code:
            frappe.throw(_("Candidate does not belong to this item"))
        image_bytes = download_image_bytes(candidate.image_url)
        selected_candidate = candidate_name
    elif filedata:
        filedata_str = filedata if isinstance(filedata, str) else ""
        raw = filedata_str.split(",", 1)[1] if "," in filedata_str else filedata_str
        image_bytes = base64.b64decode(raw)
    else:
        current = frappe.db.get_value("Item", item_code, "image")
        if not current:
            frappe.throw(_("No image to recrop; pick a candidate or upload a file"))
        current = str(current)
        if current.startswith("http://") or current.startswith("https://"):
            image_bytes = download_image_bytes(current)
        elif current.startswith("/"):
            image_bytes = read_local_file_bytes(current)
        else:
            frappe.throw(_("Unsupported image URL for recrop"))

    materialize_item_thumb(
        item_code,
        image_bytes,
        crop=crop,
        commit=False,
        variant="temp_crop",
        set_item_image=False,
    )
    file_url = promote_item_image_to_final(item_code, "temp_crop", commit=False)

    if selected_candidate:
        frappe.db.sql(
            """
            UPDATE `tabProduct Image Candidate`
            SET is_selected = 0
            WHERE product_type = 'Item' AND product_id = %s
            """,
            (item_code,),
        )
        frappe.db.set_value("Product Image Candidate", selected_candidate, "is_selected", 1)
        mark_candidate_downloaded(selected_candidate, file_url)

    frappe.db.commit()
    return {"ok": True, "image": file_url}


@frappe.whitelist()
def materialize_remote_item_images(limit=20, dry_run=0):
    """
    Backfill: Items whose image is still a remote http(s) URL get a local 256 thumb.
    """
    frappe.has_permission("Item", "write", throw=True)

    from erpnext.image_search.thumb import download_image_bytes, materialize_item_thumb

    limit_val = cint(limit) if limit not in (None, "", 0, "0") else 20
    if limit_val <= 0:
        limit_val = 20
    dry = cint(dry_run) == 1

    item_rows = frappe.db.sql(
        """
        SELECT name, image
        FROM `tabItem`
        WHERE IFNULL(image, '') LIKE 'http%%'
        ORDER BY modified DESC
        LIMIT %s
        """,
        (limit_val,),
        as_dict=True,
    )

    total = len(item_rows)
    converted = 0
    errors = []

    if dry:
        return {
            "ok": True,
            "dry_run": 1,
            "total": total,
            "converted": 0,
            "errors": [],
        }

    for row in item_rows:
        item_code = row.name
        try:
            from erpnext.erpnext_integrations.ecommerce_api.image_cdn import (
                download_image_prefer_imgproxy,
            )

            image_bytes = download_image_prefer_imgproxy(row.image)
            materialize_item_thumb(item_code, image_bytes, crop=None, commit=True)
            converted += 1
        except Exception as exc:
            errors.append({"item_code": item_code, "error": str(exc)})

    return {
        "ok": True,
        "dry_run": 0,
        "total": total,
        "converted": converted,
        "errors": errors[:50],
    }


def _local_jpeg_item_image_where(column="image") -> str:
    """Local (non-hotlink) Item.image values that are still JPEG files."""
    col = column if column in ("image", "website_image") else "image"
    hotlink = _remote_hotlink_image_where(col).strip()
    return f"""
        IFNULL({col}, '') != ''
        AND (
            LOWER(IFNULL({col}, '')) LIKE '%%.jpg'
            OR LOWER(IFNULL({col}, '')) LIKE '%%.jpeg'
            OR LOWER(IFNULL({col}, '')) LIKE '%%.jpg?%%'
            OR LOWER(IFNULL({col}, '')) LIKE '%%.jpeg?%%'
        )
        AND NOT ({hotlink})
    """


@frappe.whitelist()
def remove_white_bg_item_images(limit=50, dry_run=0, threshold=248):
    """
    Batch: local Item JPEG thumbs → flood-fill near-white edges to alpha, rewrite as PNG.

    Converts /files/{sku}.jpg into /files/{sku}.png so catalog / POS show transparency
    instead of a solid white box. Processes one batch; UI may loop on ``remaining``.
    """
    frappe.has_permission("Item", "write", throw=True)

    from erpnext.image_search.thumb import (
        materialize_item_thumb,
        read_local_file_bytes,
        remove_near_white_background,
    )

    limit_val = cint(limit) if limit not in (None, "", 0, "0") else 50
    if limit_val <= 0:
        limit_val = 50
    if limit_val > 200:
        limit_val = 200
    dry = cint(dry_run) == 1
    thr = cint(threshold) if threshold not in (None, "") else 248
    if thr <= 0:
        thr = 248
    if thr > 255:
        thr = 255

    jpeg_where = _local_jpeg_item_image_where("image")
    total = cint(frappe.db.sql(f"SELECT COUNT(*) FROM `tabItem` WHERE {jpeg_where}")[0][0])

    if dry:
        return {
            "ok": True,
            "dry_run": 1,
            "total": total,
            "converted": 0,
            "skipped": 0,
            "remaining": total,
            "errors": [],
        }

    item_rows = frappe.db.sql(
        f"""
        SELECT name, image
        FROM `tabItem`
        WHERE {jpeg_where}
        ORDER BY modified DESC
        LIMIT %s
        """,
        (limit_val,),
        as_dict=True,
    )

    converted = 0
    skipped = 0
    errors = []
    for row in item_rows:
        item_code = row.name
        try:
            raw = read_local_file_bytes(row.image)
            cleaned = remove_near_white_background(raw, threshold=thr)
            materialize_item_thumb(item_code, cleaned, crop=None, commit=True, fmt="png")
            converted += 1
        except Exception as exc:
            msg = cstr(exc)
            errors.append({"item_code": item_code, "error": msg})
            # Stale /files/*.jpg pointers block the queue forever — drop them so remaining falls.
            low = msg.lower()
            if "not found" in low or "not a local file" in low or "could not decode" in low:
                try:
                    frappe.db.set_value("Item", item_code, "image", None)
                    frappe.db.commit()
                    skipped += 1
                except Exception:
                    pass

    remaining = cint(frappe.db.sql(f"SELECT COUNT(*) FROM `tabItem` WHERE {jpeg_where}")[0][0])
    return {
        "ok": True,
        "dry_run": 0,
        "total": total,
        "converted": converted,
        "skipped": skipped,
        "remaining": remaining,
        "errors": errors[:50],
    }


def _remote_hotlink_image_where(column="image") -> str:
    """Item image values that are still external http(s) URLs, not local /files/ paths."""
    col = column if column in ("image", "website_image") else "image"
    return f"""
        IFNULL({col}, '') LIKE 'http%%'
        AND IFNULL({col}, '') NOT LIKE '%%/files/%%'
        AND IFNULL({col}, '') NOT LIKE '%%/private/files/%%'
    """


@frappe.whitelist()
def bomb_remote_url_item_images(limit=100, dry_run=0):
    """
    Unset Item.image values that are still remote http(s) URLs, drop their
    stored candidates, and queue a fresh image search (safe-search).

    Local /files/ thumbs are left alone. Processes one batch so the UI can loop.
    """
    frappe.has_permission("Item", "write", throw=True)

    limit_val = cint(limit) if limit not in (None, "", 0, "0") else 100
    if limit_val <= 0:
        limit_val = 100
    if limit_val > 500:
        limit_val = 500
    dry = cint(dry_run) == 1
    url_where = _remote_hotlink_image_where("image")

    total = cint(
        frappe.db.sql(f"SELECT COUNT(*) FROM `tabItem` WHERE {url_where}")[0][0]
    )

    if dry:
        return {
            "ok": True,
            "dry_run": 1,
            "total": total,
            "cleared": 0,
            "queued_count": 0,
            "remaining": total,
            "errors": [],
        }

    item_rows = frappe.db.sql(
        f"""
        SELECT name
        FROM `tabItem`
        WHERE {url_where}
        ORDER BY modified DESC
        LIMIT %s
        """,
        (limit_val,),
        as_dict=True,
    )
    names = [row.name for row in item_rows if row.name]
    if not names:
        return {
            "ok": True,
            "dry_run": 0,
            "total": total,
            "cleared": 0,
            "queued_count": 0,
            "remaining": 0,
            "errors": [],
        }

    placeholders = ", ".join(["%s"] * len(names))
    frappe.db.sql(
        f"UPDATE `tabItem` SET image = NULL WHERE name IN ({placeholders})",
        tuple(names),
    )
    if frappe.db.has_column("Item", "website_image"):
        site_where = _remote_hotlink_image_where("website_image")
        frappe.db.sql(
            f"""
            UPDATE `tabItem`
            SET website_image = NULL
            WHERE name IN ({placeholders})
              AND {site_where}
            """,
            tuple(names),
        )

    frappe.db.sql(
        f"""
        DELETE FROM `tabProduct Image Candidate`
        WHERE product_type = 'Item' AND product_id IN ({placeholders})
        """,
        tuple(names),
    )
    frappe.db.sql(
        f"""
        DELETE FROM `tabProduct Image Search Job`
        WHERE product_type = 'Item'
          AND product_id IN ({placeholders})
          AND status IN ('Pending', 'Queued', 'In Progress', 'Retrying')
        """,
        tuple(names),
    )
    frappe.db.commit()

    from erpnext.image_search.queue_manager import ImageSearchQueueManager
    from erpnext.image_search.worker import start_worker

    queue_manager = ImageSearchQueueManager()
    queued_count = 0
    errors = []
    for item_code in names:
        try:
            job_name = queue_manager.enqueue_product("Item", item_code, "Low")
            if job_name:
                queued_count += 1
        except Exception as exc:
            errors.append({"item_code": item_code, "error": str(exc)})

    if queued_count:
        start_worker()

    remaining = cint(
        frappe.db.sql(f"SELECT COUNT(*) FROM `tabItem` WHERE {url_where}")[0][0]
    )
    return {
        "ok": True,
        "dry_run": 0,
        "total": total,
        "cleared": len(names),
        "queued_count": queued_count,
        "remaining": remaining,
        "errors": errors[:50],
    }


# ---------------------------------------------------------------------------
# image search helpers for POS products modal
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_item_image_candidates(item_code):
    """Return image-search candidates and latest job state for one Item."""
    frappe.has_permission("Item", "read", throw=True)
    from erpnext.image_search.api import get_product_images_ui

    return get_product_images_ui("Item", item_code)


@frappe.whitelist()
def enqueue_item_image_search(item_code, priority="High"):
    """Queue an image-search job for one Item."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import enqueue_product_image_search

    return enqueue_product_image_search("Item", item_code, priority)


@frappe.whitelist()
def select_item_image_candidate(item_code, candidate_name, stage="temp"):
    """Set one candidate as the working image (temp file until crop Apply)."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import select_primary_image

    return select_primary_image("Item", item_code, candidate_name, stage=stage)


@frappe.whitelist()
def apply_item_image_from_url(item_code, image_url, stage="temp"):
    """Download a remote/local/data URL (png/webp/jpg/…) into {sku}_temp.jpg until Apply."""
    frappe.has_permission("Item", "write", throw=True)
    url = (image_url or "").strip()
    if not url:
        frappe.throw(_("Image URL required"))

    from erpnext.image_search.thumb import (
        download_image_bytes,
        materialize_item_thumb,
        read_local_file_bytes,
        _normalize_file_url,
        thumb_filename,
        unwrap_image_url,
    )

    url = unwrap_image_url(url)
    # Strip Next image-proxy wrapper if a client sent it by mistake.
    if "/api/image-proxy" in url and "src=" in url:
        from urllib.parse import parse_qs, urlparse, unquote

        qs = parse_qs(urlparse(url).query)
        src_vals = qs.get("src") or []
        if src_vals:
            url = unwrap_image_url(unquote(src_vals[0]))

    variant = "temp" if str(stage).strip().lower() != "final" else "final"
    normalized = _normalize_file_url(url)
    expected_final = f"/files/{thumb_filename(item_code, 'final')}"

    # Already the local final thumb — skip re-download / re-encode (Update should be instant).
    if variant == "final" and normalized.split("?", 1)[0] == expected_final:
        frappe.db.set_value("Item", item_code, "image", expected_final)
        frappe.db.sql(
            """
            UPDATE `tabProduct Image Candidate`
            SET is_selected = 0
            WHERE product_type = 'Item' AND product_id = %s
            """,
            (item_code,),
        )
        frappe.db.commit()
        return {"ok": True, "success": True, "image_url": expected_final}

    if url.startswith("data:image/"):
        image_bytes = download_image_bytes(url)
    elif url.startswith("http://") or url.startswith("https://"):
        parsed_path = _normalize_file_url(url)
        if parsed_path.startswith("/files/") or parsed_path.startswith("/private/files/"):
            try:
                image_bytes = read_local_file_bytes(parsed_path)
            except Exception:
                image_bytes = download_image_bytes(url)
        else:
            image_bytes = download_image_bytes(url)
    elif url.startswith("/"):
        try:
            image_bytes = read_local_file_bytes(url)
        except Exception:
            from frappe.utils import get_url

            image_bytes = download_image_bytes(get_url(_normalize_file_url(url)))
    else:
        frappe.throw(_("Unsupported image URL"))

    file_url = materialize_item_thumb(
        item_code, image_bytes, crop=None, commit=False, variant=variant, set_item_image=True
    )
    frappe.db.sql(
        """
        UPDATE `tabProduct Image Candidate`
        SET is_selected = 0
        WHERE product_type = 'Item' AND product_id = %s
        """,
        (item_code,),
    )
    frappe.db.commit()
    return {"ok": True, "success": True, "image_url": file_url}


@frappe.whitelist()
def get_item_image_jobs(status_group="running", limit=100):
    """Return item image-search jobs for the POS jobs modal."""
    frappe.has_permission("Item", "read", throw=True)
    from erpnext.image_search.api import get_product_jobs_ui

    return get_product_jobs_ui("Item", status_group, limit)


@frappe.whitelist()
def get_item_image_queue_stats():
    """Return image-search queue counts for the POS jobs button."""
    frappe.has_permission("Item", "read", throw=True)
    from erpnext.image_search.api import get_queue_stats

    return get_queue_stats()


@frappe.whitelist()
def enqueue_items_without_images_and_candidates(priority="Low", limit=None):
    """Queue items that still have no image and no candidate options."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import enqueue_items_without_images_and_candidates as enqueue_missing

    return enqueue_missing(priority=priority, limit=limit)


@frappe.whitelist()
def auto_apply_first_image_for_missing_items(priority="Low", limit=None, dry_run=0):
    """
    For Item rows without an image:
    - if candidates already exist, apply the first candidate image
    - if no candidates exist, enqueue image search

    Args:
        priority: Job priority for queued searches
        limit: Optional max number of items to process
        dry_run: When truthy, return counts only and do not modify data
    """
    frappe.has_permission("Item", "write", throw=True)

    from erpnext.image_search.api import enqueue_product_image_search, select_primary_image

    # Downloads are slower than URL copies; default batch 20.
    limit_val = cint(limit) if limit not in (None, "", 0, "0") else 20
    if limit_val <= 0:
        limit_val = 20
    dry = cint(dry_run) == 1

    item_rows = frappe.db.sql(
        """
        SELECT name
        FROM `tabItem`
        WHERE IFNULL(image, '') = ''
        ORDER BY modified DESC
        LIMIT %s
        """,
        (limit_val,),
        as_dict=True,
    )

    total_missing = len(item_rows)
    with_candidates_not_selected = 0
    with_candidates_selected = 0
    without_candidates = 0

    applied_count = 0
    queued_count = 0
    already_queued_or_existing_job = 0
    errors = []

    for row in item_rows:
        item_code = row.name

        selected_candidate = frappe.db.get_value(
            "Product Image Candidate",
            {
                "product_type": "Item",
                "product_id": item_code,
                "is_selected": 1,
            },
            ["name", "rank", "image_url"],
            as_dict=True,
        )

        first_candidate = frappe.db.sql(
            """
            SELECT name, rank, image_url
            FROM `tabProduct Image Candidate`
            WHERE product_type = 'Item' AND product_id = %s
            ORDER BY rank ASC, creation ASC
            LIMIT 1
            """,
            (item_code,),
            as_dict=True,
        )

        first_candidate = first_candidate[0] if first_candidate else None

        if first_candidate:
            if selected_candidate:
                with_candidates_selected += 1
            else:
                with_candidates_not_selected += 1

            if dry:
                continue

            try:
                select_primary_image("Item", item_code, first_candidate.name, stage="final")
                applied_count += 1
            except Exception as exc:
                errors.append({"item_code": item_code, "error": str(exc)})
            continue

        without_candidates += 1
        if dry:
            continue

        try:
            queued = enqueue_product_image_search("Item", item_code, priority)
            if queued.get("success"):
                queued_count += 1
            else:
                already_queued_or_existing_job += 1
        except Exception as exc:
            errors.append({"item_code": item_code, "error": str(exc)})

    return {
        "dry_run": dry,
        "total_missing_image": total_missing,
        "with_candidates_not_selected": with_candidates_not_selected,
        "with_candidates_selected": with_candidates_selected,
        "without_candidates": without_candidates,
        "applied_count": applied_count,
        "queued_count": queued_count,
        "already_queued_or_existing_job": already_queued_or_existing_job,
        "errors": errors,
    }


@frappe.whitelist()
def clear_item_completed_image_jobs(include_failed=0, limit=5000):
    """Clear completed Item image-search jobs for the POS jobs modal."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import clear_product_jobs_ui

    return clear_product_jobs_ui("Item", include_failed=include_failed, limit=limit)


@frappe.whitelist()
def clear_item_queued_image_jobs(limit=5000):
    """Clear active (Pending/Queued/In Progress/Retrying) Item image-search jobs."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import clear_product_queue_ui

    return clear_product_queue_ui("Item", limit=limit)


@frappe.whitelist()
def recover_stuck_item_image_jobs(start_worker_after=1):
    """Reset orphaned Queued / stale In Progress Item jobs to Pending and start worker."""
    frappe.has_permission("Item", "write", throw=True)
    from erpnext.image_search.api import recover_stuck_product_jobs_ui

    return recover_stuck_product_jobs_ui("Item", start_worker_after=start_worker_after)


# ---------------------------------------------------------------------------
# description automation helpers for POS products modal
# ---------------------------------------------------------------------------


_DESC_MARKER = "DESC_AUTOMATION"
_DESC_STATUS_QUEUED = "Desc Queued"
_DESC_STATUS_IN_PROGRESS = "Desc In Progress"
_DESC_STATUS_COMPLETED = "Desc Completed"
_DESC_STATUS_FAILED = "Desc Failed"
_DESC_RUNNING_STATUSES = [_DESC_STATUS_QUEUED, _DESC_STATUS_IN_PROGRESS]
_DESC_DONE_STATUSES = [_DESC_STATUS_COMPLETED, _DESC_STATUS_FAILED]


def _description_source_field() -> str | None:
    if frappe.db.has_column("Item", "description"):
        return "description"
    if frappe.db.has_column("Item", "web_long_description"):
        return "web_long_description"
    return None


def _build_item_description_text(item_code: str) -> str:
    item = frappe.db.get_value(
        "Item",
        item_code,
        [
            "item_name",
            "brand",
            "item_group",
            "stock_uom",
            "custom_pack_qty",
            "custom_pack_size",
            "custom_pack_unit",
            "custom_normalized_title",
        ],
        as_dict=True,
    ) or {}

    title = (item.get("custom_normalized_title") or item.get("item_name") or item_code or "").strip()
    brand = (item.get("brand") or "").strip()
    category = (item.get("item_group") or "").strip()
    uom = (item.get("stock_uom") or "").strip()
    pack_qty = item.get("custom_pack_qty")
    pack_size = item.get("custom_pack_size")
    pack_unit = (item.get("custom_pack_unit") or "").strip()

    chunks = []
    if title:
        chunks.append(title)
    if brand:
        chunks.append(_("Brand") + f": {brand}")
    if category:
        chunks.append(_("Category") + f": {category}")

    pack_parts = []
    if pack_qty not in (None, ""):
        pack_parts.append(_("qty") + f" {pack_qty}")
    if pack_size not in (None, ""):
        unit_suffix = f" {pack_unit}" if pack_unit else ""
        pack_parts.append(_("size") + f" {pack_size}{unit_suffix}")
    if pack_parts:
        chunks.append(_("Pack") + ": " + ", ".join(pack_parts))

    if uom:
        chunks.append(_("Stock UOM") + f": {uom}")

    if not chunks:
        return item_code

    return ". ".join(chunks) + "."


def _create_description_job(item_code: str, priority: str = "Low") -> str:
    item_name = frappe.db.get_value("Item", item_code, "item_name") or item_code
    job = frappe.get_doc(
        {
            "doctype": "Product Image Search Job",
            "product_type": "Item",
            "product_id": item_code,
            "product_name": item_name,
            "search_query": f"{_DESC_MARKER}:{item_code}",
            "priority": priority,
            # Insert with a valid status first; then switch to description-only status.
            "status": "Completed",
            "images_found": 0,
            "target_count": 0,
            "created_at": frappe.utils.now(),
            "attempt_count": 0,
        }
    )
    job.insert(ignore_permissions=True)
    frappe.db.set_value(
        "Product Image Search Job",
        job.name,
        {
            "status": _DESC_STATUS_QUEUED,
            "error_message": None,
            "started_at": None,
            "completed_at": None,
            "images_found": 0,
            "attempt_count": 0,
        },
        update_modified=False,
    )
    return job.name


def _enqueue_description_jobs(priority="Low", limit=None, include_existing=0):
    source_field = _description_source_field()
    if not source_field:
        return {
            "queued_count": 0,
            "eligible_count": 0,
            "already_queued": 0,
            "job_names": [],
            "reason": "No Item description field available",
        }

    limit_val = cint(limit) if limit not in (None, "", 0, "0") else None
    limit_clause = f"LIMIT {limit_val}" if limit_val and limit_val > 0 else ""

    if cint(include_existing):
        where_clause = "1=1"
    else:
        where_clause = f"IFNULL(i.{source_field}, '') = ''"

    candidates = frappe.db.sql(
        f"""
        SELECT i.name
        FROM `tabItem` i
        WHERE {where_clause}
        ORDER BY i.modified DESC
        {limit_clause}
        """,
        as_dict=True,
    )

    job_names = []
    already_queued = 0
    for row in candidates:
        item_code = row.name
        existing = frappe.db.exists(
            "Product Image Search Job",
            {
                "product_type": "Item",
                "product_id": item_code,
                "search_query": ["like", f"{_DESC_MARKER}:%"],
                "status": ["in", _DESC_RUNNING_STATUSES],
            },
        )
        if existing:
            already_queued += 1
            continue

        job_name = _create_description_job(item_code=item_code, priority=priority)
        job_names.append(job_name)
        enqueue(
            "erpnext.erpnext_integrations.ecommerce_api.product_manager.process_item_description_job",
            queue="default",
            timeout=300,
            is_async=True,
            job_name=job_name,
        )

    frappe.db.commit()
    return {
        "queued_count": len(job_names),
        "eligible_count": len(candidates),
        "already_queued": already_queued,
        "job_names": job_names,
        "include_existing": cint(include_existing),
    }


def process_item_description_job(job_name):
    """Background worker: generate and save one Item description, then finalize job status."""
    try:
        job = frappe.get_doc("Product Image Search Job", job_name)
    except Exception:
        return

    if not (job.search_query or "").startswith(f"{_DESC_MARKER}:"):
        return

    try:
        frappe.db.set_value(
            "Product Image Search Job",
            job_name,
            {
                "status": _DESC_STATUS_IN_PROGRESS,
                "started_at": frappe.utils.now(),
                "error_message": None,
                "attempt_count": cint(job.attempt_count or 0) + 1,
            },
            update_modified=False,
        )

        item_code = job.product_id
        if not frappe.db.exists("Item", item_code):
            raise frappe.ValidationError(_("Item {0} not found").format(item_code))

        text = _build_item_description_text(item_code)
        updates = {}
        if frappe.db.has_column("Item", "description"):
            updates["description"] = text
        if frappe.db.has_column("Item", "web_long_description"):
            updates["web_long_description"] = text
        if not updates:
            raise frappe.ValidationError(_("No writable Item description field found"))

        frappe.db.set_value("Item", item_code, updates)

        frappe.db.set_value(
            "Product Image Search Job",
            job_name,
            {
                "status": _DESC_STATUS_COMPLETED,
                "completed_at": frappe.utils.now(),
                "images_found": len(text),
                "error_message": None,
            },
            update_modified=False,
        )
        frappe.db.commit()
    except Exception as exc:
        frappe.db.set_value(
            "Product Image Search Job",
            job_name,
            {
                "status": _DESC_STATUS_FAILED,
                "completed_at": frappe.utils.now(),
                "error_message": str(exc),
            },
            update_modified=False,
        )
        frappe.db.commit()


@frappe.whitelist()
def enqueue_items_without_descriptions(priority="Low", limit=None):
    """Queue Items that currently have no description text."""
    frappe.has_permission("Item", "write", throw=True)
    return _enqueue_description_jobs(priority=priority, limit=limit, include_existing=0)


@frappe.whitelist()
def enqueue_items_for_description_refresh(priority="Low", limit=None):
    """Queue Items for description regeneration regardless of current description value."""
    frappe.has_permission("Item", "write", throw=True)
    return _enqueue_description_jobs(priority=priority, limit=limit, include_existing=1)


@frappe.whitelist()
def get_item_description_jobs(status_group="running", limit=100):
    """Return Item description-automation jobs for the POS automation modal."""
    frappe.has_permission("Item", "read", throw=True)
    try:
        row_limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        row_limit = 100

    group = (status_group or "running").strip().lower()
    statuses = _DESC_DONE_STATUSES if group == "done" else _DESC_RUNNING_STATUSES
    if group != "done":
        group = "running"

    jobs = frappe.get_all(
        "Product Image Search Job",
        filters={
            "product_type": "Item",
            "search_query": ["like", f"{_DESC_MARKER}:%"],
            "status": ["in", statuses],
        },
        fields=[
            "name",
            "product_type",
            "product_id",
            "product_name",
            "status",
            "priority",
            "images_found",
            "attempt_count",
            "error_message",
            "created_at",
            "started_at",
            "completed_at",
            "modified",
        ],
        order_by="IFNULL(completed_at, modified) DESC",
        limit_page_length=row_limit,
    )
    return {"status_group": group, "jobs": jobs}


@frappe.whitelist()
def get_item_description_queue_stats():
    """Return counts for description automation statuses."""
    frappe.has_permission("Item", "read", throw=True)

    def _count(st):
        return frappe.db.count(
            "Product Image Search Job",
            {
                "product_type": "Item",
                "search_query": ["like", f"{_DESC_MARKER}:%"],
                "status": st,
            },
        )

    return {
        "pending": 0,
        "queued": _count(_DESC_STATUS_QUEUED),
        "in_progress": _count(_DESC_STATUS_IN_PROGRESS),
        "completed": _count(_DESC_STATUS_COMPLETED),
        "failed": _count(_DESC_STATUS_FAILED),
        "retrying": 0,
    }


@frappe.whitelist()
def clear_item_completed_description_jobs(include_failed=0):
    """Clear completed description-automation jobs from UI history."""
    frappe.has_permission("Item", "write", throw=True)
    statuses = [_DESC_STATUS_COMPLETED]
    if cint(include_failed):
        statuses.append(_DESC_STATUS_FAILED)

    names = frappe.get_all(
        "Product Image Search Job",
        filters={
            "product_type": "Item",
            "search_query": ["like", f"{_DESC_MARKER}:%"],
            "status": ["in", statuses],
        },
        pluck="name",
        limit_page_length=0,
    )

    if not names:
        return {
            "deleted_count": 0,
            "statuses": statuses,
            "product_type": "Item",
        }

    for name in names:
        frappe.delete_doc(
            "Product Image Search Job",
            name,
            ignore_permissions=True,
            delete_permanently=True,
        )

    frappe.db.commit()
    return {
        "deleted_count": len(names),
        "statuses": statuses,
        "product_type": "Item",
    }


# ---------------------------------------------------------------------------
# generate_barcodes_bulk — only rows without existing barcode
# ---------------------------------------------------------------------------


@frappe.whitelist()
def generate_barcodes_bulk(item_codes):
    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes)

    frappe.has_permission("Item", "write", throw=True)
    results = []
    for code in item_codes:
        item_doc = frappe.get_doc("Item", code)
        if item_doc.barcodes and item_doc.barcodes[0].barcode:
            results.append({"item_code": code, "skipped": True, "barcode": item_doc.barcodes[0].barcode})
            continue
        bc = _new_unique_barcode()
        while frappe.db.sql(
            "SELECT name FROM `tabItem Barcode` WHERE barcode=%s LIMIT 1", (bc,)
        ):
            bc = _new_unique_barcode()
        if item_doc.barcodes:
            item_doc.barcodes[0].barcode = bc
        else:
            item_doc.append("barcodes", {"barcode": bc, "barcode_type": "EAN"})
        item_doc.save(ignore_permissions=True)
        results.append({"item_code": code, "skipped": False, "barcode": bc})

    frappe.db.commit()
    return {"results": results}


# ---------------------------------------------------------------------------
# apply_interest_adjustment_bulk — multiply list price by (1 + percent/100)
# ---------------------------------------------------------------------------


@frappe.whitelist()
@idempotent_request
def apply_interest_adjustment_bulk(item_codes, percent, price_list=None, price_lists=None):
    """
    Multiply selling list prices by (1 + percent/100).
    price_lists: optional list of Price List names; when set, adjusts each.
    Otherwise uses price_list or the default selling list.
    """
    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes)
    if isinstance(price_lists, str):
        price_lists = json.loads(price_lists)

    frappe.has_permission("Item", "write", throw=True)

    if isinstance(price_lists, list) and price_lists:
        pls = [p for p in price_lists if p]
    else:
        pls = [price_list or _default_price_list()]

    factor = 1 + flt(percent) / 100.0
    updated = 0
    for pl in pls:
        for code in item_codes:
            name = frappe.db.get_value(
                "Item Price",
                {"item_code": code, "price_list": pl, "selling": 1},
                "name",
            )
            if not name:
                continue
            rate = frappe.db.get_value("Item Price", name, "price_list_rate")
            if rate is None:
                continue
            frappe.db.set_value("Item Price", name, "price_list_rate", flt(rate) * factor)
            updated += 1

    frappe.db.commit()
    return {"ok": True, "updated": updated}


# ---------------------------------------------------------------------------
# delete_products_bulk
# ---------------------------------------------------------------------------


def _clean_delete_error(exc) -> str:
    """Plain-text delete error for UI (strip Frappe HTML / truncate)."""
    try:
        from frappe.utils import strip_html

        msg = strip_html(str(exc) or "")
    except Exception:
        msg = str(exc) or ""
    msg = " ".join(msg.split())
    return msg[:500] if msg else "Delete failed"


def _is_linked_delete_error(msg: str) -> bool:
    lower = (msg or "").lower()
    return (
        "vinculado" in lower
        or "linked with" in lower
        or "is linked" in lower
        or "cannot be deleted" in lower
        or "no se puede eliminar" in lower
    )


@frappe.whitelist()
def delete_products_bulk(item_codes):
    if isinstance(item_codes, str):
        item_codes = json.loads(item_codes) if item_codes else []
    if item_codes in (None, "", "null", "undefined"):
        item_codes = []
    if not isinstance(item_codes, (list, tuple)):
        frappe.throw(_("item_codes must be a list"))

    frappe.has_permission("Item", "delete", throw=True)

    deleted = []
    failed = []
    for code in item_codes:
        if not code or code in ("null", "undefined"):
            failed.append(
                {"item_code": str(code), "error": "Missing item code", "reason": "error"}
            )
            continue
        try:
            frappe.delete_doc("Item", code, force=True, ignore_permissions=True)
            deleted.append(code)
        except Exception as e:
            err = _clean_delete_error(e)
            failed.append(
                {
                    "item_code": code,
                    "error": err,
                    "reason": "linked" if _is_linked_delete_error(err) else "error",
                }
            )

    frappe.db.commit()
    return {"ok": True, "deleted": deleted, "failed": failed}


# ---------------------------------------------------------------------------
# get_brand_suggestions
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_brand_suggestions(query=""):
    query = (query or "").strip()
    if not query:
        # Initial load for Product Manager brand dropdowns/datalists.
        # Return all brands so users are not limited to the first alphabetic slice.
        brands = frappe.db.get_all("Brand", fields=["brand"], order_by="brand asc")
    else:
        brands = frappe.db.get_all(
            "Brand",
            filters=[["brand", "like", f"%{query}%"]],
            fields=["brand"],
            limit=100,
            order_by="brand asc",
        )
    return [b["brand"] for b in brands]


# ---------------------------------------------------------------------------
# get_category_list
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_category_list():
    groups = frappe.db.get_all(
        "Item Group",
        fields=["name"],
        order_by="name asc",
    )
    # Root group is the same as "All categories" in the product filter.
    return [g["name"] for g in groups if g["name"] != "All Item Groups"]


# ---------------------------------------------------------------------------
# Share view / column-aware export
# ---------------------------------------------------------------------------

_SHARE_UI_COL_IDS = frozenset(
    {
        "sku",
        "unit_sku",
        "img",
        "title",
        "brand",
        "cat",
        "price",
        "cost",
        "norm",
        "barcode",
        "uom",
        "qty",
        "pack",
        "size",
        "unit",
        "on",
        "tags",
        "notes",
        "synced",
    }
)

_SHARE_DEFAULT_LABELS = {
    "sku": "SKU",
    "unit_sku": "Unit SKU",
    "img": "Img",
    "title": "Title",
    "brand": "Brand",
    "cat": "Category",
    "price": "Price",
    "cost": "Cost",
    "norm": "Norm. Title",
    "barcode": "Barcode",
    "uom": "UOM",
    "qty": "Qty",
    "pack": "Pack",
    "size": "Size",
    "unit": "Unit",
    "on": "On",
    "tags": "Tags",
    "notes": "Notes",
    "synced": "Synced",
}


def _is_price_list_col(col_id: str) -> bool:
    return isinstance(col_id, str) and col_id.startswith("pl:")


def _normalize_share_columns(columns) -> list[dict]:
    """Return ordered [{id, label}] for allowed UI columns only."""
    if isinstance(columns, str):
        columns = json.loads(columns)
    if not isinstance(columns, list):
        return []

    out: list[dict] = []
    seen: set[str] = set()
    for raw in columns:
        if isinstance(raw, str):
            col_id = raw.strip()
            label = ""
        elif isinstance(raw, dict):
            col_id = str(raw.get("id") or "").strip()
            label = str(raw.get("label") or "").strip()
        else:
            continue
        if not col_id or col_id == "sel" or col_id in seen:
            continue
        if col_id not in _SHARE_UI_COL_IDS and not _is_price_list_col(col_id):
            continue
        seen.add(col_id)
        if not label:
            if _is_price_list_col(col_id):
                label = col_id[3:]
            else:
                label = _SHARE_DEFAULT_LABELS.get(col_id, col_id)
        out.append({"id": col_id, "label": label})
    return out


def _cell_for_share_col(row: dict, col_id: str):
    """Project a single display cell. Never returns unrelated fields."""
    if _is_price_list_col(col_id):
        prices = row.get("prices") or {}
        if not isinstance(prices, dict):
            return None
        return prices.get(col_id[3:])

    if col_id == "sku":
        return row.get("client_sku")
    if col_id == "unit_sku":
        return row.get("unit_sku")
    if col_id == "img":
        return row.get("image")
    if col_id == "title":
        return row.get("source_title")
    if col_id == "brand":
        return row.get("brand")
    if col_id == "cat":
        return row.get("source_category")
    if col_id == "price":
        return row.get("list_price")
    if col_id == "cost":
        return row.get("cost_price")
    if col_id == "norm":
        return row.get("normalized_title")
    if col_id == "barcode":
        return row.get("barcode")
    if col_id == "uom":
        return row.get("stock_uom")
    if col_id == "qty":
        if row.get("stock_qty") is not None:
            return row.get("stock_qty")
        pq = row.get("pack_qty")
        try:
            if pq is not None and float(pq) > 0:
                return pq
        except (TypeError, ValueError):
            pass
        return 1
    if col_id == "pack":
        return row.get("pack_qty")
    if col_id == "size":
        return row.get("pack_size")
    if col_id == "unit":
        from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
            export_pack_unit_for_row,
        )

        return export_pack_unit_for_row(row.get("stock_uom"), row.get("unit"))
    if col_id == "on":
        return row.get("is_active")
    if col_id == "tags":
        tags = row.get("tags")
        if isinstance(tags, list):
            return "|".join(str(t) for t in tags if t)
        return tags or ""
    if col_id == "notes":
        return row.get("review_notes")
    if col_id == "synced":
        return row.get("last_synced")
    return None


def _project_share_rows(rows: list, columns: list[dict]) -> list[dict]:
    """Return rows keyed only by allowed column ids (no backend field leakage)."""
    projected = []
    for row in rows or []:
        cell = {}
        for col in columns:
            cid = col["id"]
            cell[cid] = _cell_for_share_col(row, cid)
        projected.append(cell)
    return projected


def _new_view_sku() -> str:
    # URL-safe, unguessable token (≈ 16 bytes entropy).
    return f"PV-{secrets.token_urlsafe(16)}"


@frappe.whitelist()
def create_product_share_view(
    columns=None,
    filters=None,
    price_list=None,
    warehouse=None,
    title=None,
):
    """Persist a locked column + filter snapshot for a live share link."""
    cols = _normalize_share_columns(columns)
    if not cols:
        frappe.throw(_("Select at least one visible column to share"))

    if isinstance(filters, str):
        filters = json.loads(filters)
    if not isinstance(filters, dict):
        filters = {}

    if isinstance(price_list, str) and not price_list.strip():
        price_list = None
    if warehouse in ("", None, "null"):
        warehouse = None

    view_sku = _new_view_sku()
    # Extremely unlikely collision; retry a few times.
    for _attempt in range(5):
        if not frappe.db.exists("Product Share View", view_sku):
            break
        view_sku = _new_view_sku()

    from erpnext.erpnext_integrations.ecommerce_api.company_context import trusted_acting_header

    acting = trusted_acting_header() or frappe.session.user
    doc = frappe.get_doc(
        {
            "doctype": "Product Share View",
            "view_sku": view_sku,
            "title": (title or "").strip() or "Shared products",
            "columns_json": json.dumps(cols),
            "filters_json": json.dumps(filters),
            "price_list": price_list or "",
            "warehouse": warehouse or "",
            "created_by_user": acting,
            "disabled": 0,
        }
    )
    doc.insert(ignore_permissions=True)
    frappe.db.commit()

    return {
        "view_sku": view_sku,
        "title": doc.title,
        "columns": cols,
    }


@frappe.whitelist(allow_guest=True)
def get_product_share_view(view_sku, page=1, page_length=5000):
    """
    Serve a live shared product view.

    Response rows are projected to the saved column allowlist only — capturing
    the network payload cannot reveal other product fields.
    """
    view_sku = (view_sku or "").strip()
    if not view_sku:
        frappe.throw(_("Missing view SKU"))

    frappe.flags.ignore_permissions = True
    try:
        if not frappe.db.exists("Product Share View", view_sku):
            frappe.throw(_("Share view not found"), frappe.DoesNotExistError)
        doc = frappe.get_doc("Product Share View", view_sku)
    finally:
        frappe.flags.ignore_permissions = False

    if cint(doc.disabled):
        frappe.throw(_("This share link is disabled"))

    try:
        columns = _normalize_share_columns(json.loads(doc.columns_json or "[]"))
    except Exception:
        columns = []
    if not columns:
        frappe.throw(_("Share view has no columns"))

    try:
        filters = json.loads(doc.filters_json or "{}")
    except Exception:
        filters = {}
    if not isinstance(filters, dict):
        filters = {}

    page = cint(page) or 1
    page_length = min(max(cint(page_length) or 5000, 1), 10000)

    data = get_product_rows(
        filters=filters,
        page=page,
        page_length=page_length,
        price_list=doc.price_list or None,
        warehouse=doc.warehouse or None,
    )
    rows = _project_share_rows(data.get("rows") or [], columns)

    return {
        "view_sku": view_sku,
        "title": doc.title or "Shared products",
        "columns": columns,
        "rows": rows,
        "total": cint(data.get("total") or 0),
        "page": page,
        "page_length": page_length,
        # Metadata only — never echo raw filters that could hint at hidden fields.
        "price_list": doc.price_list or None,
        "warehouse": doc.warehouse or None,
    }


# ---------------------------------------------------------------------------
# export_rows
# ---------------------------------------------------------------------------


def _csv_with_excel_utf8_bom(text: str) -> str:
    """Prefix UTF-8 BOM so Excel on Windows does not mojibake accents (ArtÃ­culo)."""
    t = cstr(text or "")
    if not t or t.startswith("\ufeff"):
        return t
    return "\ufeff" + t


@frappe.whitelist()
def export_rows(filters=None, price_list=None, warehouse=None, columns=None):
    if isinstance(filters, str):
        filters = json.loads(filters)

    from erpnext.erpnext_integrations.ecommerce_api.catalog_system_items import (
        is_system_catalog_sku,
    )

    data = get_product_rows(
        filters=filters or {},
        page=1,
        page_length=100000,
        price_list=price_list,
        warehouse=warehouse,
    )
    rows = data.get("rows", [])
    # System non-catalog Items (POS-CAJA, ENVIO-DELIVERY) — never export;
    # re-import would hit Maintain Stock / abort the whole CSV.
    rows = [
        r
        for r in rows
        if not is_system_catalog_sku(r.get("client_sku") or r.get("item_code"))
    ]
    if not rows:
        return {"csv": ""}

    share_cols = _normalize_share_columns(columns) if columns not in (None, "", "null") else []
    if share_cols:
        projected = _project_share_rows(rows, share_cols)
        headers = [c["id"] for c in share_cols]
        labels = {c["id"]: c["label"] for c in share_cols}
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=headers, extrasaction="ignore")
        writer.writerow(labels)
        for row in projected:
            writer.writerow(row)
        return {"csv": _csv_with_excel_utf8_bom(output.getvalue())}

    # Canonical Migrar CSV headers — same names as custom import map fields
    # so export → import round-trips without remapping.
    headers = [
        "item_code",
        "item_name",
        "item_group",
        "brand",
        "barcode",
        "stock_uom",
        "pack_qty",
        "pack_size",
        "unit",
        "price",
        "cost_price",
        "status",
        "tags",
        "image_url",
    ]

    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
        export_pack_unit_for_row,
    )

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        tags = row.get("tags")
        if isinstance(tags, list):
            tags_s = "|".join(cstr(t) for t in tags if t)
        else:
            tags_s = cstr(tags or "")

        writer.writerow(
            {
                "item_code": row.get("client_sku") or row.get("item_code") or "",
                "item_name": row.get("source_title") or row.get("item_name") or "",
                "item_group": row.get("source_category") or row.get("item_group") or "",
                "brand": row.get("brand") or "",
                "barcode": row.get("barcode") or "",
                "stock_uom": row.get("stock_uom") or "",
                "pack_qty": row.get("pack_qty") if row.get("pack_qty") is not None else "",
                "pack_size": row.get("pack_size") if row.get("pack_size") is not None else "",
                "unit": export_pack_unit_for_row(row.get("stock_uom"), row.get("unit")),
                "price": row.get("list_price") if row.get("list_price") is not None else "",
                "cost_price": row.get("cost_price") if row.get("cost_price") is not None else "",
                "status": "En Stock" if cint(row.get("is_active", 1)) else "Agotado",
                "tags": tags_s,
                "image_url": row.get("image") or row.get("image_url") or "",
            }
        )

    return {"csv": _csv_with_excel_utf8_bom(output.getvalue())}


@frappe.whitelist()
def backfill_weight_pack_units():
    """Set ``custom_pack_unit=Kg`` on medida/WEIGHT items that have a blank unit.

    One-shot repair for Airtable/import rows that got stock_uom=WEIGHT without measure.
    Idempotent; does not change items that already have Kg/G/L/mL (or any unit).
    """
    from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
        DEFAULT_MEASURE_UNIT,
        is_medida_uom,
    )

    ensure_product_manager_custom_fields()
    if not frappe.db.has_column("Item", "custom_pack_unit"):
        return {"ok": False, "updated": 0, "reason": "custom_pack_unit missing"}

    rows = frappe.get_all(
        "Item",
        fields=["name", "stock_uom", "custom_pack_unit"],
        filters={"disabled": 0},
        ignore_permissions=True,
    )
    updated = 0
    samples: list[str] = []
    for row in rows or []:
        if not is_medida_uom(row.get("stock_uom")):
            continue
        if cstr(row.get("custom_pack_unit") or "").strip():
            continue
        frappe.db.set_value(
            "Item",
            row["name"],
            "custom_pack_unit",
            DEFAULT_MEASURE_UNIT,
            update_modified=False,
        )
        updated += 1
        if len(samples) < 12:
            samples.append(cstr(row["name"]))
    frappe.db.commit()
    return {
        "ok": True,
        "updated": updated,
        "unit": DEFAULT_MEASURE_UNIT,
        "samples": samples,
    }


# ---------------------------------------------------------------------------
# Floor Map APIs (bench-side canonical service wrappers)
# ---------------------------------------------------------------------------


def _floor_map_api_module():
    # Source of truth is the local ecommerce_api implementation.
    # Never point this at webshop.* -- that app directory is intentionally empty.
    return importlib.import_module("erpnext.erpnext_integrations.ecommerce_api.floor_map_api")


@frappe.whitelist()
def get_floors(company=None, kind=None):
    return _floor_map_api_module().get_floors(company=company, kind=kind)


@frappe.whitelist()
def get_floor_sections(floor_id, company=None):
    return _floor_map_api_module().get_floor_sections(floor_id)


@frappe.whitelist()
def get_section_details(section_id, company=None):
    return _floor_map_api_module().get_section_details(section_id)


@frappe.whitelist()
def get_floor_containment(floor_id=None, company=None):
    return _floor_map_api_module().get_floor_containment(floor_id=floor_id, company=company)


@frappe.whitelist()
def get_item_floor_location(item_code=None, floor_id=None, company=None):
    return _floor_map_api_module().get_item_floor_location(
        item_code=item_code, floor_id=floor_id, company=company
    )


@frappe.whitelist()
def assign_item_floor_location(
    item_code=None,
    floor_id=None,
    section_id=None,
    provisional_path=None,
    company=None,
):
    return _floor_map_api_module().assign_item_floor_location(
        item_code=item_code,
        floor_id=floor_id,
        section_id=section_id,
        provisional_path=provisional_path,
        company=company,
    )


@frappe.whitelist()
def save_floor_map(location_name, floor_name, sections_data=None, notes_data=None, canvas_width=1400, canvas_height=900, company=None, map_kind=None):
    if isinstance(sections_data, list):
        sections_data = json.dumps(sections_data)
    if isinstance(notes_data, list):
        notes_data = json.dumps(notes_data)
    # Pass None through so floor_map_api can keep existing sections/notes on update
    # (do not coerce null → "[]", which wiped maps after smoke company renames).
    return _floor_map_api_module().save_floor_map(
        location_name,
        floor_name,
        sections_data,
        notes_data,
        canvas_width,
        canvas_height,
        company=company,
        map_kind=map_kind,
    )


@frappe.whitelist()
def delete_floor_map(floor_id, company=None):
    return _floor_map_api_module().delete_floor_map(floor_id)


def _coerce_floor_sections_for_export(payload):
    sections = []
    for section in payload or []:
        if not isinstance(section, dict):
            continue
        sections.append(
            {
                "id": section.get("id") or "",
                "code": section.get("code") or "",
                "name": section.get("name") or "",
                "x": cint(section.get("x") or 0),
                "y": cint(section.get("y") or 0),
                "width": cint(section.get("width") or 0),
                "height": cint(section.get("height") or 0),
                "color": section.get("color") or "#94a3b8",
                "products": section.get("products") or [],
            }
        )
    return sections


def _floor_map_svg_export(sections, width=1400, height=900):
    width = max(1, cint(width) or 1400)
    height = max(1, cint(height) or 900)

    svg = [
        f'<svg width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        '<defs><pattern id="grid" width="24" height="24" patternUnits="userSpaceOnUse">',
        '<path d="M 24 0 L 0 0 0 24" fill="none" stroke="#e0e0e0" stroke-width="0.5"/>',
        '</pattern></defs>',
        f'<rect width="{width}" height="{height}" fill="url(#grid)"/>',
    ]

    sections_map = []
    for section in sections:
        x = cint(section.get("x") or 0)
        y = cint(section.get("y") or 0)
        w = max(0, cint(section.get("width") or 0))
        h = max(0, cint(section.get("height") or 0))
        color = section.get("color") or "#94a3b8"
        sid = frappe.safe_encode(section.get("id") or "").decode("utf-8", errors="ignore")
        code = frappe.safe_encode(section.get("code") or "").decode("utf-8", errors="ignore")
        name = frappe.safe_encode(section.get("name") or "").decode("utf-8", errors="ignore")

        svg.append(f'<g id="section-{sid}">')
        svg.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{color}20" stroke="{color}" stroke-width="2"/>'
        )
        svg.append(
            f'<text x="{x + 5}" y="{y + 15}" font-size="12" font-weight="bold" font-family="Arial" fill="#000000">{code}</text>'
        )
        svg.append(
            f'<text x="{x + 5}" y="{y + 28}" font-size="10" font-family="Arial" fill="#333333">{name}</text>'
        )
        svg.append("</g>")

        sections_map.append(
            {
                "id": section.get("id"),
                "code": section.get("code"),
                "x": x,
                "y": y,
                "width": w,
                "height": h,
            }
        )

    svg.append("</svg>")
    return "".join(svg), sections_map


@frappe.whitelist()
def export_floor_map_svg(floor_id, width=1400, height=900, company=None):
    floor = get_floor_sections(floor_id, company=company)
    sections = _coerce_floor_sections_for_export((floor or {}).get("sections") or [])
    svg, sections_map = _floor_map_svg_export(sections, width=width, height=height)
    return {
        "svg": svg,
        "sections_map": sections_map,
    }


# ---------------------------------------------------------------------------
# Tables: field history + employees (thin re-exports)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def list_field_history(doctype, name, limit=50, price_list=None):
    from erpnext.erpnext_integrations.ecommerce_api.table_history import (
        list_field_history as _impl,
    )

    return _impl(doctype, name, limit=limit, price_list=price_list)


@frappe.whitelist()
def get_item_price_chart(item_code=None, price_lists=None, limit=80):
    """Rentability selling-tab: multi price-list rate history for the line chart."""
    from erpnext.erpnext_integrations.ecommerce_api.table_history import (
        get_item_price_chart as _impl,
    )

    return _impl(item_code=item_code, price_lists=price_lists, limit=limit)


@frappe.whitelist()
def revert_field_change(doctype, name, field, value):
    from erpnext.erpnext_integrations.ecommerce_api.table_history import (
        revert_field_change as _impl,
    )

    return _impl(doctype, name, field, value)


@frappe.whitelist()
def get_user_companies():
    from erpnext.erpnext_integrations.ecommerce_api.company_context import (
        get_user_companies as _impl,
    )

    return _impl()


@frappe.whitelist()
def set_user_company(company):
    from erpnext.erpnext_integrations.ecommerce_api.company_context import (
        set_user_company as _impl,
    )

    return _impl(company)


@frappe.whitelist()
def list_employees(search=None, status=None, page=1, page_length=100, company=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import list_employees as _impl

    return _impl(search=search, status=status, page=page, page_length=page_length, company=company)


@frappe.whitelist()
def get_employee(name):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import get_employee as _impl

    return _impl(name)


@frappe.whitelist()
@idempotent_request
def save_employee(name=None, data=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import save_employee as _impl

    return _impl(name=name, data=data)


@frappe.whitelist()
def create_employee_user(employee, email=None, roles=None, password=None, username=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        create_employee_user as _impl,
    )

    return _impl(employee, email=email, roles=roles, password=password, username=username)


@frappe.whitelist(allow_guest=True)
def check_staff_login(username=None, email=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        check_staff_login as _impl,
    )

    return _impl(username=username, email=email)


@frappe.whitelist()
def reset_employee_user_password(employee, password=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        reset_employee_user_password as _impl,
    )

    return _impl(employee, password=password)


@frappe.whitelist()
def change_own_password(current_password=None, new_password=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        change_own_password as _impl,
    )

    return _impl(current_password=current_password, new_password=new_password)


@frappe.whitelist()
def list_employee_groups():
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_groups as _impl,
    )

    return _impl()


@frappe.whitelist()
@idempotent_request
def save_employee_group(name=None, employee_group_name=None, members=None, permissions=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        save_employee_group as _impl,
    )

    return _impl(
        name=name,
        employee_group_name=employee_group_name,
        members=members,
        permissions=permissions,
    )


@frappe.whitelist()
def delete_employee_group(name):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        delete_employee_group as _impl,
    )

    return _impl(name)


@frappe.whitelist(allow_guest=True)
def duplicate_employee_group(name=None, employee_group_name=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        duplicate_employee_group as _impl,
    )

    return _impl(name=name, employee_group_name=employee_group_name)


@frappe.whitelist()
def list_employee_meta():
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_meta as _impl,
    )

    return _impl()


@frappe.whitelist()
def list_app_permissions():
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_app_permissions as _impl,
    )

    return _impl()


@frappe.whitelist()
def get_user_app_permissions(username=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        get_user_app_permissions as _impl,
    )

    return _impl(username)


@frappe.whitelist()
def save_employee_group_permissions(name, permissions=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        save_employee_group_permissions as _impl,
    )

    return _impl(name, permissions=permissions)


@frappe.whitelist()
def ensure_starter_staff_groups():
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        ensure_starter_staff_groups as _impl,
    )

    return _impl()


@frappe.whitelist()
def ensure_staff_login_barcodes(employees=None, rotate=0):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        ensure_staff_login_barcodes as _impl,
    )

    return _impl(employees=employees, rotate=rotate)


@frappe.whitelist()
def resolve_staff_login_barcode(code=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        resolve_staff_login_barcode as _impl,
    )

    return _impl(code=code)


@frappe.whitelist()
def ensure_employee_ops_pins(employees=None, rotate=0):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        ensure_employee_ops_pins as _impl,
    )

    return _impl(employees=employees, rotate=rotate)


@frappe.whitelist(allow_guest=True)
def resolve_ops_pin(pin=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        resolve_ops_pin as _impl,
    )

    return _impl(pin=pin)


@frappe.whitelist(allow_guest=True)
def get_employee_sales(employee=None, user_id=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        get_employee_sales as _impl,
    )

    return _impl(employee=employee, user_id=user_id)


@frappe.whitelist(allow_guest=True)
def list_employee_customers(employee=None, user_id=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_customers as _impl,
    )

    return _impl(employee=employee, user_id=user_id)


@frappe.whitelist(allow_guest=True)
def assign_employee_customer(employee=None, user_id=None, customer=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        assign_employee_customer as _impl,
    )

    return _impl(employee=employee, user_id=user_id, customer=customer)


@frappe.whitelist(allow_guest=True)
def unassign_employee_customer(employee=None, user_id=None, customer=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        unassign_employee_customer as _impl,
    )

    return _impl(employee=employee, user_id=user_id, customer=customer)


@frappe.whitelist(allow_guest=True)
def list_employee_orders(employee=None, user_id=None, start=0, page_length=50):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_orders as _impl,
    )

    return _impl(employee=employee, user_id=user_id, start=start, page_length=page_length)


@frappe.whitelist(allow_guest=True)
def list_employee_invoices(employee=None, user_id=None, is_return=0, start=0, page_length=50):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_invoices as _impl,
    )

    return _impl(
        employee=employee,
        user_id=user_id,
        is_return=is_return,
        start=start,
        page_length=page_length,
    )


@frappe.whitelist(allow_guest=True)
def list_employee_payments(employee=None, user_id=None, start=0, page_length=50):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_payments as _impl,
    )

    return _impl(employee=employee, user_id=user_id, start=start, page_length=page_length)


@frappe.whitelist(allow_guest=True)
def list_employee_products(employee=None, user_id=None, page_length=100):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_employee_products as _impl,
    )

    return _impl(employee=employee, user_id=user_id, page_length=page_length)


@frappe.whitelist(allow_guest=True)
def set_customer_salesmen(customer=None, user_ids=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        set_customer_salesmen as _impl,
    )

    return _impl(customer=customer, user_ids=user_ids)


@frappe.whitelist(allow_guest=True)
def get_customer_salesmen(customer=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        get_customer_salesmen as _impl,
    )

    return _impl(customer=customer)


@frappe.whitelist(allow_guest=True)
def ensure_salesman(name=None):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        ensure_salesman as _impl,
    )

    return _impl(name=name)


@frappe.whitelist(allow_guest=True)
def list_salesman_options(search=None, page_length=200):
    from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
        list_salesman_options as _impl,
    )

    return _impl(search=search, page_length=page_length)


@frappe.whitelist(allow_guest=True)
def get_field_acl_catalog():
    from erpnext.erpnext_integrations.ecommerce_api.field_acl import (
        get_field_acl_catalog as _impl,
    )

    return _impl()


@frappe.whitelist(allow_guest=True)
def get_group_field_acl(name=None):
    from erpnext.erpnext_integrations.ecommerce_api.field_acl import (
        get_group_field_acl as _impl,
    )

    return _impl(name=name)


@frappe.whitelist(allow_guest=True)
def save_group_field_acl(name=None, acl=None):
    from erpnext.erpnext_integrations.ecommerce_api.field_acl import (
        save_group_field_acl as _impl,
    )

    return _impl(name=name, acl=acl)


@frappe.whitelist(allow_guest=True)
def get_user_field_acl(username=None):
    from erpnext.erpnext_integrations.ecommerce_api.field_acl import (
        get_user_field_acl as _impl,
    )

    return _impl(username=username)


@frappe.whitelist()
def get_extra_fields_bundle(scope, row_keys=None):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import (
        get_extra_fields_bundle as _impl,
    )

    return _impl(scope, row_keys=row_keys)


@frappe.whitelist()
def get_extra_row(scope, row_key):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import get_extra_row as _impl

    return _impl(scope, row_key)


@frappe.whitelist()
def save_extra_row(scope, row_key, values=None):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import save_extra_row as _impl

    return _impl(scope, row_key, values=values)


@frappe.whitelist()
def list_pos_profiles(search=None, company=None, minimal=0):
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        list_pos_profiles as _impl,
    )

    return _impl(search=search, company=company, minimal=minimal)


@frappe.whitelist()
def get_pos_profile(name):
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        get_pos_profile as _impl,
    )

    return _impl(name)


@frappe.whitelist()
def list_pos_profile_meta():
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        list_pos_profile_meta as _impl,
    )

    return _impl()


@frappe.whitelist()
@idempotent_request
def save_pos_profile(name=None, data=None):
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        save_pos_profile as _impl,
    )

    return _impl(name=name, data=data)


@frappe.whitelist()
def list_cash_register_sessions(warehouse=None, search=None, page=1, page_length=200, company=None):
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        list_cash_register_sessions as _impl,
    )

    return _impl(
        warehouse=warehouse, search=search, page=page, page_length=page_length, company=company
    )


@frappe.whitelist()
def get_cash_register_session(session_id):
    from erpnext.erpnext_integrations.ecommerce_api.cash_register_api import (
        get_cash_register_session as _impl,
    )

    return _impl(session_id)


@frappe.whitelist()
def get_pos_admin_settings():
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        get_pos_admin_settings as _impl,
    )

    return _impl()


@frappe.whitelist()
def save_pos_admin_settings(
    pin=None,
    amendment_note_required=None,
    clear_pin=0,
    session_mode=None,
    start_requires_pin=None,
    default_pos_profile=None,
    default_opening_cash=None,
    action_policy=None,
    orders_visibility_mode=None,
    return_reason_per_item=None,
):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        save_pos_admin_settings as _impl,
    )

    return _impl(
        pin=pin,
        amendment_note_required=amendment_note_required,
        clear_pin=clear_pin,
        session_mode=session_mode,
        start_requires_pin=start_requires_pin,
        default_pos_profile=default_pos_profile,
        default_opening_cash=default_opening_cash,
        action_policy=action_policy,
        orders_visibility_mode=orders_visibility_mode,
        return_reason_per_item=return_reason_per_item,
    )


@frappe.whitelist()
def validate_admin_pin(pin=None):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        validate_admin_pin as _impl,
    )

    return _impl(pin=pin)


@frappe.whitelist()
def list_pos_cash_sessions(pos_profile=None, status=None, page=1, page_length=50):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        list_pos_cash_sessions as _impl,
    )

    return _impl(pos_profile=pos_profile, status=status, page=page, page_length=page_length)


@frappe.whitelist()
def get_pos_cash_session(session_id=None, pos_profile=None, include_sales=1):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        get_pos_cash_session as _impl,
    )

    return _impl(session_id=session_id, pos_profile=pos_profile, include_sales=include_sales)


@frappe.whitelist()
def start_pos_cash_session(pos_profile, cashier_user=None, opening_cash=0, pin=None, close_existing=0):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        start_pos_cash_session as _impl,
    )

    return _impl(
        pos_profile=pos_profile,
        cashier_user=cashier_user,
        opening_cash=opening_cash,
        pin=pin,
        close_existing=close_existing,
    )


@frappe.whitelist()
def ensure_pos_cash_session(pos_profile=None, cashier_user=None, pin=None, opening_cash=None):
    """``opening_cash=None`` → server uses settings.default_opening_cash (not 0).

    Frappe fills missing whitelist args from the Python default. Defaulting to
    ``0`` forced every autostart session to open with $0 cash in drawer.
    """
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        ensure_pos_cash_session as _impl,
    )

    return _impl(
        pos_profile=pos_profile,
        cashier_user=cashier_user,
        pin=pin,
        opening_cash=opening_cash,
    )


@frappe.whitelist()
def close_pos_cash_session(session_id, pin=None, note=None):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        close_pos_cash_session as _impl,
    )

    return _impl(session_id=session_id, pin=pin, note=note)


@frappe.whitelist()
def update_pos_cash_session(session_id, pin=None, cashier_user=None, opening_cash=None, note=None):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        update_pos_cash_session as _impl,
    )

    return _impl(
        session_id=session_id,
        pin=pin,
        cashier_user=cashier_user,
        opening_cash=opening_cash,
        note=note,
    )


@frappe.whitelist()
def preview_pos_sale_amendment(invoice_name, action="cancel", items=None):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        preview_pos_sale_amendment as _impl,
    )

    return _impl(invoice_name=invoice_name, action=action, items=items)


@frappe.whitelist()
def amend_pos_sale(invoice_name, action="cancel", pin=None, note=None, items=None, session_id=None):
    from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
        amend_pos_sale as _impl,
    )

    return _impl(
        invoice_name=invoice_name,
        action=action,
        pin=pin,
        note=note,
        items=items,
        session_id=session_id,
    )


@frappe.whitelist(allow_guest=True)
def get_accounting_constants(as_of_date=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        get_accounting_constants as _impl,
    )

    return _impl(as_of_date=as_of_date)


@frappe.whitelist(allow_guest=True)
def get_accounting_detail_tables(as_of_date=None, limit=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        get_accounting_detail_tables as _impl,
    )

    return _impl(as_of_date=as_of_date, limit=limit)


@frappe.whitelist(allow_guest=True)
def get_accounting_sheet(scope=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        get_accounting_sheet as _impl,
    )

    return _impl(scope=scope)


@frappe.whitelist(allow_guest=True)
def reset_accounting_starter_workbook(scope=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        reset_accounting_starter_workbook as _impl,
    )

    return _impl(scope=scope)


@frappe.whitelist(allow_guest=True)
def save_accounting_sheet(
    scope=None,
    sheets=None,
    active_sheet_id=None,
    variables=None,
    notes=None,
    code=None,
    script=None,
    conditional_formats=None,
    notebooks=None,
    active_notebook_id=None,
    reports=None,
    tables=None,
):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        save_accounting_sheet as _impl,
    )

    return _impl(
        scope=scope,
        sheets=sheets,
        active_sheet_id=active_sheet_id,
        variables=variables,
        notes=notes,
        code=code,
        script=script,
        conditional_formats=conditional_formats,
        notebooks=notebooks,
        active_notebook_id=active_notebook_id,
        reports=reports,
        tables=tables,
    )


@frappe.whitelist()
def run_accounting_sheet_script(code=None, grids_json=None, constants_json=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        run_accounting_sheet_script as _impl,
    )

    return _impl(code=code, grids_json=grids_json, constants_json=constants_json)


@frappe.whitelist(allow_guest=True)
def run_accounting_snippets(scope=None, namespace=None, background=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        run_accounting_snippets as _impl,
    )

    return _impl(scope=scope, namespace=namespace, background=background)


@frappe.whitelist(allow_guest=True)
def get_accounting_snippet_outputs(scope=None):
    from erpnext.erpnext_integrations.ecommerce_api.accounting_sheet_api import (
        get_accounting_snippet_outputs as _impl,
    )

    return _impl(scope=scope)


@frappe.whitelist()
@idempotent_request
def add_extra_column(scope, label, fieldtype="string"):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import add_extra_column as _impl

    return _impl(scope, label, fieldtype=fieldtype)


@frappe.whitelist()
def update_extra_column(scope, column_id, label=None, fieldtype=None, hidden=None):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import (
        update_extra_column as _impl,
    )

    return _impl(scope, column_id, label=label, fieldtype=fieldtype, hidden=hidden)


@frappe.whitelist()
def remove_extra_column(scope, column_id, scrub_values=1):
    from erpnext.erpnext_integrations.ecommerce_api.extra_fields import (
        remove_extra_column as _impl,
    )

    return _impl(scope, column_id, scrub_values=scrub_values)


@frappe.whitelist()
def get_screen_notes(scope):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import get_screen_notes as _impl

    return _impl(scope)


@frappe.whitelist()
def add_note_block(scope, block_type="note"):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import add_note_block as _impl

    return _impl(scope, block_type=block_type)


@frappe.whitelist()
def lock_note_block(scope, block_id):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import lock_note_block as _impl

    return _impl(scope, block_id)


@frappe.whitelist()
def unlock_note_block(scope, block_id):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import unlock_note_block as _impl

    return _impl(scope, block_id)


@frappe.whitelist()
def update_note_block(scope, block_id, patch=None):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import update_note_block as _impl

    return _impl(scope, block_id, patch=patch)


@frappe.whitelist()
def remove_note_block(scope, block_id):
    from erpnext.erpnext_integrations.ecommerce_api.screen_notes import remove_note_block as _impl

    return _impl(scope, block_id)


@frappe.whitelist(allow_guest=True)
def get_doc_activity(doctype=None, name=None, limit=50):
    from erpnext.erpnext_integrations.ecommerce_api.doc_activity import (
        get_doc_activity as _impl,
    )

    return _impl(doctype=doctype, name=name, limit=limit)


@frappe.whitelist(allow_guest=True)
def add_doc_comment(doctype=None, name=None, content=None):
    from erpnext.erpnext_integrations.ecommerce_api.doc_activity import (
        add_doc_comment as _impl,
    )

    return _impl(doctype=doctype, name=name, content=content)


@frappe.whitelist(allow_guest=True)
def get_shop_ui_settings():
    from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
        get_shop_ui_settings as _impl,
    )

    return _impl()


@frappe.whitelist(allow_guest=True)
def save_shop_ui_settings(settings=None):
    from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
        save_shop_ui_settings as _impl,
    )

    return _impl(settings=settings)


@frappe.whitelist()
def upload_storefront_banner(filedata=None):
    from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
        upload_storefront_banner as _impl,
    )

    return _impl(filedata=filedata)


@frappe.whitelist()
def get_company_settings(company=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_settings import (
        get_company_settings as _impl,
    )

    return _impl(company=company)


@frappe.whitelist()
def save_company_settings(company=None, settings=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_settings import (
        save_company_settings as _impl,
    )

    return _impl(company=company, settings=settings)


@frappe.whitelist()
def upload_company_logo(company=None, filedata=None, filename="logo.png", source_url=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_settings import (
        upload_company_logo as _impl,
    )

    return _impl(company=company, filedata=filedata, filename=filename, source_url=source_url)


@frappe.whitelist()
def clear_company_logo(company=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_settings import (
        clear_company_logo as _impl,
    )

    return _impl(company=company)


@frappe.whitelist()
def force_rebase_docs_currency(company=None, currency=None):
    from erpnext.erpnext_integrations.ecommerce_api.company_settings import (
        force_rebase_docs_currency as _impl,
    )

    return _impl(company=company, currency=currency)


@frappe.whitelist()
def get_inquiry_automation_settings():
    from erpnext.erpnext_integrations.ecommerce_api.inquiry_automation_settings import (
        get_inquiry_automation_settings as _impl,
    )

    return _impl()


@frappe.whitelist()
def save_inquiry_automation_settings(settings=None):
    from erpnext.erpnext_integrations.ecommerce_api.inquiry_automation_settings import (
        save_inquiry_automation_settings as _impl,
    )

    return _impl(settings=settings)


@frappe.whitelist()
def send_test_inquiry_email():
    from erpnext.erpnext_integrations.ecommerce_api.inquiry_email import (
        send_test_inquiry_email as _impl,
    )

    return _impl()


@frappe.whitelist()
def export_floor_map_png(floor_id, width=1400, height=900, company=None):
    try:
        from PIL import Image, ImageDraw
    except Exception:
        frappe.throw(_("Pillow is required for floor map PNG export"))

    floor = get_floor_sections(floor_id, company=company)
    sections = _coerce_floor_sections_for_export((floor or {}).get("sections") or [])

    width = max(1, cint(width) or 1400)
    height = max(1, cint(height) or 900)

    image = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(image)

    grid_size = 24
    for x in range(0, width + 1, grid_size):
        draw.line([(x, 0), (x, height)], fill="#e0e0e0", width=1)
    for y in range(0, height + 1, grid_size):
        draw.line([(0, y), (width, y)], fill="#e0e0e0", width=1)

    for section in sections:
        x = cint(section.get("x") or 0)
        y = cint(section.get("y") or 0)
        w = max(0, cint(section.get("width") or 0))
        h = max(0, cint(section.get("height") or 0))
        color = section.get("color") or "#94a3b8"
        code = str(section.get("code") or "")
        name = str(section.get("name") or "")

        draw.rectangle([(x, y), (x + w, y + h)], outline=color, width=2)
        draw.text((x + 5, y + 3), code, fill="#000000")
        draw.text((x + 5, y + 18), name, fill="#333333")

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    return {
        "png_base64": png_b64,
        "filename": f"floor-map-{floor_id}.png",
        "content_type": "image/png",
    }


@frappe.whitelist()
def search_tags(query=""):
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import search_tags as _impl

    return _impl(query=query)


@frappe.whitelist()
def get_tags_for_doc(reference_doctype, reference_name):
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import get_tags_for_doc as _impl

    return _impl(reference_doctype, reference_name)


@frappe.whitelist()
def set_doc_tags(reference_doctype, reference_name, tags=None):
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import set_doc_tags as _impl

    return _impl(reference_doctype, reference_name, tags=tags)


@frappe.whitelist()
def mark_sales_orders_print_action(names=None, action=None):
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import (
        mark_sales_orders_print_action_api as _impl,
    )

    return _impl(names=names, action=action)


@frappe.whitelist()
def list_tag_events(reference_doctype=None, reference_name=None, limit=50):
    from erpnext.erpnext_integrations.ecommerce_api.tags_api import list_tag_events as _impl

    return _impl(reference_doctype=reference_doctype, reference_name=reference_name, limit=limit)
