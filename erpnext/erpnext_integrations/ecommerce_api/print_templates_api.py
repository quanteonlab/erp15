import json

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, nowdate
from erpnext.erpnext_integrations.ecommerce_api.weight_policy import (
	CATALOG_WEIGHT_TOKENS as _CATALOG_WEIGHT_TOKENS,
	faltante_has_packed,
	faltante_held_price,
	is_catalog_weight_uom as _is_catalog_weight_uom,
	is_mass_uom as _is_mass_uom,
	line_weight_policy,
	row_is_weight_sell,
)

# Fields exposed per source doctype, plus the child-table (line items) fieldname
# used by the 'line-items' element kind in the template designer.
_SOURCE_DOCTYPE_CHILD_TABLE = {
	"Sales Invoice": "items",
	"Purchase Receipt": "items",
	"Delivery Note": "items",
	"Sales Order": "items",
	"Item": None,
	# Synthetic — not a real Frappe doctype. The catalog PDF binds these fields
	# at export time from the current export settings (heading/phone/description),
	# not from a stored document.
	"Catalog Header": None,
	# Synthetic — preview/print binds from Employee (+ staff login barcode store).
	"Staff Cred.": None,
	# Synthetic — armado de pedido / picking list bound from a Sales Order (+ floor map).
	"Delivery Checklist": "items",
	# Synthetic — restaurant carta (Empresa → Módulos → Diseñador de menú): one row per
	# priced item from the menu price list (menu_api.menu_print_data).
	"Menu": "items",
}

_MENU_FIELDS = [
	{"fieldname": "company_name", "label": "Company Name", "fieldtype": "Data"},
	{"fieldname": "company_logo", "label": "Company Logo", "fieldtype": "Attach Image"},
	{"fieldname": "title", "label": "Title (Carta)", "fieldtype": "Data"},
	{"fieldname": "subtitle", "label": "Subtitle", "fieldtype": "Data"},
	{"fieldname": "date", "label": "Date", "fieldtype": "Data"},
	{"fieldname": "price_list", "label": "Price List", "fieldtype": "Data"},
]

_MENU_CHILD_FIELDS = [
	{"fieldname": "item_name", "label": "Item Name", "fieldtype": "Data"},
	{"fieldname": "description", "label": "Description", "fieldtype": "Small Text"},
	{"fieldname": "price_display", "label": "Price", "fieldtype": "Data"},
	{"fieldname": "rate", "label": "Rate", "fieldtype": "Currency"},
	{"fieldname": "item_group", "label": "Category", "fieldtype": "Data"},
	{"fieldname": "group_heading", "label": "Category (first row only)", "fieldtype": "Data"},
	{"fieldname": "item_code", "label": "Item Code", "fieldtype": "Data"},
	{"fieldname": "image", "label": "Image", "fieldtype": "Attach Image"},
]

# Field list for the synthetic "Catalog Header" source doctype (see above).
_CATALOG_HEADER_FIELDS = [
	{"fieldname": "heading", "label": "Heading", "fieldtype": "Data"},
	{"fieldname": "description", "label": "Description", "fieldtype": "Small Text"},
	{"fieldname": "phone", "label": "WhatsApp Phone", "fieldtype": "Data"},
	{"fieldname": "qr_value", "label": "QR Value (wa.me link)", "fieldtype": "Data"},
	{"fieldname": "company_name", "label": "Company Name", "fieldtype": "Data"},
	{"fieldname": "eyebrow", "label": "Eyebrow (e.g. CATÁLOGO DE PRODUCTOS)", "fieldtype": "Data"},
	{"fieldname": "export_date", "label": "Export Date Label", "fieldtype": "Data"},
	{"fieldname": "product_count", "label": "Product Count Label", "fieldtype": "Data"},
	{"fieldname": "deadline_label", "label": "Deadline Pill (e.g. Pedidos hasta…)", "fieldtype": "Data"},
	{"fieldname": "logo", "label": "Logo Image URL", "fieldtype": "Attach Image"},
]

# Field list for the synthetic "Staff Cred." source (Labels / ID card designer).
_STAFF_CRED_FIELDS = [
	{"fieldname": "org_name", "label": "Organization", "fieldtype": "Data"},
	{"fieldname": "company_name", "label": "Company Name", "fieldtype": "Data"},
	{"fieldname": "employee_name", "label": "Employee Name", "fieldtype": "Data"},
	{"fieldname": "designation", "label": "Designation", "fieldtype": "Data"},
	{"fieldname": "department", "label": "Department", "fieldtype": "Data"},
	{"fieldname": "employee_id", "label": "Employee ID", "fieldtype": "Data"},
	{"fieldname": "date_of_joining", "label": "Date of Joining", "fieldtype": "Date"},
	{"fieldname": "expiration", "label": "Expiration", "fieldtype": "Date"},
	{"fieldname": "barcode", "label": "Login Barcode", "fieldtype": "Data"},
	{"fieldname": "image", "label": "Photo", "fieldtype": "Attach Image"},
]

# Synthetic "Delivery Checklist" (armado de pedido) — bound from Sales Order + warehouse/floor.
_DELIVERY_CHECKLIST_FIELDS = [
	{"fieldname": "name", "label": "Pedido", "fieldtype": "Data"},
	{"fieldname": "pedido_ref", "label": "Pedido", "fieldtype": "Data"},
	{"fieldname": "doc_no", "label": "N° documento", "fieldtype": "Data"},
	{"fieldname": "customer_name", "label": "Cliente", "fieldtype": "Data"},
	{"fieldname": "customer_address", "label": "Dirección", "fieldtype": "Small Text"},
	{"fieldname": "tax_id", "label": "CUIT", "fieldtype": "Data"},
	{"fieldname": "tax_category", "label": "Cond. IVA", "fieldtype": "Data"},
	{"fieldname": "vendedor", "label": "Vend", "fieldtype": "Data"},
	{"fieldname": "zona", "label": "Zona", "fieldtype": "Data"},
	{"fieldname": "horario", "label": "Horario", "fieldtype": "Data"},
	{"fieldname": "fletero", "label": "Fletero", "fieldtype": "Data"},
	{"fieldname": "cajas", "label": "Cajas", "fieldtype": "Data"},
	{"fieldname": "cargado", "label": "Cargado", "fieldtype": "Data"},
	{"fieldname": "armado_flag", "label": "Armado", "fieldtype": "Data"},
	{"fieldname": "facturado_flag", "label": "Facturado", "fieldtype": "Data"},
	{"fieldname": "delivery_date", "label": "Fecha de Envio", "fieldtype": "Date"},
	{"fieldname": "transaction_date", "label": "Order Date", "fieldtype": "Date"},
	{"fieldname": "warehouse_name", "label": "Almacen", "fieldtype": "Data"},
	{"fieldname": "total_weight", "label": "Peso total", "fieldtype": "Float"},
	{"fieldname": "grand_total", "label": "Importe total", "fieldtype": "Currency"},
	{"fieldname": "company", "label": "Company", "fieldtype": "Data"},
	{"fieldname": "order_ean13", "label": "Armado EAN-13", "fieldtype": "Data"},
	{"fieldname": "_map", "label": "Warehouse Map", "fieldtype": "JSON"},
]

_DELIVERY_CHECKLIST_CHILD_FIELDS = [
	{"fieldname": "item_code", "label": "Código", "fieldtype": "Data"},
	{"fieldname": "code_display", "label": "Código + barra", "fieldtype": "Data"},
	{"fieldname": "item_name", "label": "Descripción", "fieldtype": "Data"},
	{"fieldname": "qty", "label": "Cantidad", "fieldtype": "Float"},
	{"fieldname": "uom", "label": "Uni", "fieldtype": "Data"},
	{"fieldname": "qty_display", "label": "Cantidad (con UOM)", "fieldtype": "Data"},
	{"fieldname": "weight", "label": "Peso", "fieldtype": "Float"},
	{"fieldname": "actual_weight", "label": "Peso medido", "fieldtype": "Float"},
	{"fieldname": "total_weight", "label": "Peso total línea", "fieldtype": "Float"},
	{"fieldname": "weight_uom", "label": "UOM peso", "fieldtype": "Data"},
	{"fieldname": "confirm_uni", "label": "Armado Uni", "fieldtype": "Data"},
	{"fieldname": "confirm_qty", "label": "Armado Cantidad", "fieldtype": "Data"},
	{"fieldname": "warehouse", "label": "Desde", "fieldtype": "Data"},
	{"fieldname": "location", "label": "Ubicación", "fieldtype": "Data"},
	{"fieldname": "barcode", "label": "Codigo de Barras", "fieldtype": "Data"},
	{"fieldname": "line_weigh_code", "label": "Código de peso", "fieldtype": "Data"},
	{"fieldname": "is_weight_based", "label": "Por peso", "fieldtype": "Check"},
	{"fieldname": "tax_rate", "label": "% Alic", "fieldtype": "Data"},
	{"fieldname": "rate", "label": "Precio unitario", "fieldtype": "Currency"},
	{"fieldname": "amount", "label": "Importe", "fieldtype": "Currency"},
]

def _norm_uom(uom) -> str:
	return str(uom or "").strip().lower()


def _item_weight_meta(item_code):
	"""Return (stock_uom, weight_per_unit, weight_uom) for an Item."""
	if not item_code:
		return "", 0.0, ""
	try:
		row = frappe.db.get_value(
			"Item",
			item_code,
			["stock_uom", "weight_per_unit", "weight_uom"],
			as_dict=True,
		)
	except Exception:
		return "", 0.0, ""
	if not row:
		return "", 0.0, ""
	return (
		row.get("stock_uom") or "",
		float(row.get("weight_per_unit") or 0),
		row.get("weight_uom") or "",
	)


def _order_print_client_knows_weight() -> bool:
	"""Shop UI setting — default False (qty-only orders, reweigh on armado)."""
	try:
		from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import get_shop_ui_settings

		res = get_shop_ui_settings() or {}
		pos = (res.get("settings") or {}).get("posDisplay") or {}
		return bool(pos.get("orderPrintClientKnowsWeight"))
	except Exception:
		return False


def _is_weight_based_line(row: dict, stock_uom: str = "", weight_uom: str = "") -> bool:
	"""Sold-by-weight from line/stock UOM only.

	Item.weight_uom is ignored (UOM of peso-promedio, often Kg on Nos/CAJA).
	"""
	merged = dict(row or {})
	if stock_uom and not merged.get("stock_uom"):
		merged["stock_uom"] = stock_uom
	return row_is_weight_sell(merged)


def _positive_float(raw):
	if raw in (None, ""):
		return None
	try:
		v = float(raw)
	except (TypeError, ValueError):
		return None
	return v if v > 0 else None


def _so_line_row(so_name, so_detail=None, item_code=None):
	"""First matching Sales Order Item row (qty/uom/weight) for print Unid/Peso."""
	so = cstr(so_name or "").strip()
	if not so or not frappe.db.exists("Sales Order", so):
		return None
	detail = cstr(so_detail or "").strip()
	fields = ["qty", "uom", "stock_uom", "weight_per_unit", "total_weight", "rate", "discount_percentage"]
	if detail and frappe.db.exists("Sales Order Item", detail):
		return frappe.db.get_value("Sales Order Item", detail, fields, as_dict=True)
	code = cstr(item_code or "").strip()
	if not code:
		return None
	rows = frappe.get_all(
		"Sales Order Item",
		filters={"parent": so, "item_code": code},
		fields=fields,
		limit_page_length=1,
		ignore_permissions=True,
	)
	return rows[0] if rows else None


def _so_line_total_weight(so_name, so_detail=None, item_code=None):
	"""Measured kg on the source Sales Order Item (DN often drops / zeroes it)."""
	row = _so_line_row(so_name, so_detail=so_detail, item_code=item_code)
	if not row:
		return None
	return _positive_float(row.get("total_weight"))


def _um_display(uom) -> str:
	"""3-letter UM for remito/factura: Kil (weight) or Uni (countable). Never NOS."""
	if _is_mass_uom(uom) or _is_catalog_weight_uom(uom):
		return "Kil"
	return "Uni"


def _uom_print_label(uom, locale: str | None = None) -> str:
	"""Human Uni label for remitos — never raw catalog token ``WEIGHT``.

	Countable lines print localized ``Unidad`` / ``Caja`` (not ``NOS`` / ``Uni``).
	Spanish print sheets use ``Peso`` for sell-by-weight lines.
	"""
	raw = cstr(uom or "").strip()
	if not raw:
		return ""
	n = _norm_uom(raw)
	loc = (locale or "es").lower()
	if loc.startswith("zh"):
		unidad, caja, peso = "件", "箱", "称重"
	elif loc.startswith("en"):
		unidad, caja, peso = "Unit", "Box", "Weight"
	else:
		unidad, caja, peso = "Unidad", "Caja", "Peso"
	if n in _CATALOG_WEIGHT_TOKENS or n == "weight" or n == "peso":
		return peso
	if n in ("kg", "kgs", "kilogram", "kilograms", "kilogramo", "kilogramos"):
		return "Kg"
	if n in ("g", "gr", "gram", "grams", "gramo", "gramos"):
		return "g"
	if n in ("nos", "no", "unit", "units", "uni", "und", "unidad", "unidades", "u", "nos (single)"):
		return unidad
	if n in ("caja", "cajas", "box", "boxes"):
		return caja
	# Title-case unknown short codes (WEIGHT already returned above).
	if raw.isupper() and len(raw) <= 6:
		return raw.title()
	return raw


def _line_needs_measured_weight(row: dict, so_it=None) -> bool:
	"""True when Armado / Peso medido expects a scale reading (not Unidad/Caja only)."""
	if not isinstance(row, dict):
		row = {}
	tx = row.get("uom") or row.get("stock_uom") or ""
	if _is_catalog_weight_uom(tx) or _is_mass_uom(tx):
		return True
	if frappe.utils.cint(row.get("is_weight_based")):
		return True
	wpu = row.get("weight_per_unit")
	if wpu is None and so_it is not None:
		wpu = getattr(so_it, "weight_per_unit", None)
	if _positive_float(wpu):
		return True
	stock = ""
	if so_it is not None:
		stock = cstr(getattr(so_it, "stock_uom", None) or "")
	if _is_catalog_weight_uom(stock) or _is_mass_uom(stock):
		return True
	return False


def _format_print_decimals(value, places: int = 3) -> str:
	"""Print a number. Integers stay bare; any fraction shows at least 3 decimals.

	13 → ``13``, 2.5 → ``2.500``, 1.038 → ``1.038``.
	"""
	try:
		n = float(value)
	except (TypeError, ValueError):
		return ""
	if n != n or n in (float("inf"), float("-inf")):
		return ""
	n = round(n, max(places, 3))
	if abs(n - round(n)) < 1e-9:
		return str(int(round(n)))
	return f"{n:.3f}"


def _format_units_qty(raw) -> str:
	"""Whole packs as integers; fractional packs keep 3 decimals."""
	if raw in (None, ""):
		return ""
	try:
		v = float(raw)
	except (TypeError, ValueError):
		return ""
	if not (v > 0) or not (v < 1e9):
		return ""
	return _format_print_decimals(v)


def _qty_display_for_print(qty, uom=None) -> str:
	"""Cantidad cell: number only — Uni/Peso column carries the label (never ``2 Unidad``)."""
	if qty is None:
		return ""
	return _format_print_decimals(qty)


def _round_print_number(value, places: int):
	"""Snap binary float junk (11.129999999999999) to a short print number.

	Whole values stay integers so 78000 does not print as 78000.0.
	"""
	if value in (None, ""):
		return value
	try:
		n = float(value)
	except (TypeError, ValueError):
		return value
	if n != n or n in (float("inf"), float("-inf")):
		return value
	n = round(n, places)
	if abs(n - round(n)) < 10 ** (-(places + 2)):
		return int(round(n))
	return n


def _format_kg_text(value) -> str:
	"""Kg text: 10, 2.500, 1.038. Empty when the value is not a positive number."""
	tw = _positive_float(value)
	if tw is None:
		return ""
	return _format_print_decimals(tw)


def _format_peso_display(total_w, *, tx_uom) -> str:
	"""Peso column: measured kg, or '-' when the line is not sold by weight."""
	# Countable UM (Nos/Uni/CAJA) → always dash, even if Item.weight_uom is Kg.
	if not (_is_mass_uom(tx_uom) or _is_catalog_weight_uom(tx_uom)):
		return "-"
	return _format_kg_text(total_w) or "-"


def _line_units_requested(row: dict, *, line_wpu: float, total_w) -> str:
	"""Unid = packs/units requested (not kg). Prefer SO pack qty when SI bills in Kg."""
	tx_uom = row.get("uom") or row.get("stock_uom") or ""
	qty = flt(row.get("qty"))

	# Catalog WEIGHT / Nos / CAJA: qty is the unit count.
	if not _is_mass_uom(tx_uom):
		return _format_units_qty(qty)

	# Mass UOM on SI/DN: qty is kg — recover packs from SO or weight_per_unit.
	so = _so_line_row(
		row.get("against_sales_order") or row.get("sales_order"),
		so_detail=row.get("so_detail") or row.get("against_sales_order_item"),
		item_code=row.get("item_code"),
	)
	if so:
		so_uom = so.get("uom") or so.get("stock_uom") or ""
		so_qty = flt(so.get("qty"))
		if so_qty > 0 and not _is_mass_uom(so_uom):
			return _format_units_qty(so_qty)
		so_wpu = _positive_float(so.get("weight_per_unit")) or line_wpu
		so_tw = _positive_float(so.get("total_weight")) or _positive_float(total_w)
		if so_wpu and so_tw:
			return _format_units_qty(float(so_tw) / float(so_wpu))

	tw = _positive_float(total_w)
	if line_wpu and tw:
		return _format_units_qty(float(tw) / float(line_wpu))
	return ""


def _enrich_print_line_item(row, *, blank_unknown_weight_amount: bool = True) -> dict:
	"""Add weight fields; optionally blank amount for unweighed weight-based lines.

	Remito ``Peso`` maps to ``weight`` and must show measured line kg
	(same as Pedidos PESO), never mayorista unit count and never a catalog
	estimate (``~3.05``). Unweighed lines stay blank / ``-``.

	``blank_unknown_weight_amount``: True for armado/picking sheets; False for
	Delivery Note / Sales Invoice remitos that must show Importe.
	"""
	out = dict(row) if isinstance(row, dict) else {}
	item_code = out.get("item_code") or ""
	stock_uom, wpu, wuom = _item_weight_meta(item_code)
	line_wpu = _positive_float(out.get("weight_per_unit")) or wpu or 0.0
	line_wuom = out.get("weight_uom") or wuom
	qty = float(out.get("qty") or 0)
	weight_based = _is_weight_based_line(out, stock_uom=stock_uom, weight_uom=line_wuom)

	# Measured kg: Pedidos (SO) wins over DN/SI snapshot. After re-armar the remito
	# often still has the old total_weight (e.g. 6.092) while the pedido shows 1 Kg
	# or blank — never print that stale DN kg / rate×stale-kg Importe.
	so_name = cstr(out.get("against_sales_order") or out.get("sales_order") or "").strip()
	so_detail = out.get("so_detail") or out.get("against_sales_order_item")
	so_row = _so_line_row(so_name, so_detail=so_detail, item_code=item_code) if so_name else None
	if so_row is not None:
		existing_tw = _positive_float(so_row.get("total_weight"))
		# Cantidad = pedido/armado packs (SO qty), not a frozen DN pack count.
		so_qty = so_row.get("qty")
		if so_qty is not None and not _is_mass_uom(so_row.get("uom") or so_row.get("stock_uom") or out.get("uom")):
			qty = float(so_qty or 0)
			out["qty"] = qty
	else:
		existing_tw = _positive_float(out.get("total_weight"))
		if existing_tw is None:
			existing_tw = _positive_float(out.get("actual_weight"))

	tx_uom = out.get("uom") or stock_uom or line_wuom
	# Catalog promedio × qty is not a weighed Peso. Print it only when the shop
	# setting says the client already declared that kg. Otherwise leave Peso blank.
	client_knows_weight = _order_print_client_knows_weight()
	estimate_w = None
	if (
		existing_tw is None
		and line_wpu
		and qty
		and not _is_mass_uom(tx_uom)
		and (_is_catalog_weight_uom(tx_uom) or weight_based)
	):
		estimate_w = _round_print_number(line_wpu * qty, 3)
	if existing_tw is not None:
		total_w = existing_tw
	elif weight_based and qty and _is_mass_uom(tx_uom):
		# Real mass UOM (kg/g): qty itself is the weight (wpu is only for Unid).
		total_w = qty
	elif client_knows_weight and estimate_w:
		total_w = estimate_w
	else:
		total_w = None

	# Remito "Peso" = line kg (matches Pedidos PESO), not unit count.
	# Round before money so rate × kg cannot print 11.129999999999999.
	if total_w is not None:
		total_w = _round_print_number(total_w, 3)

	if total_w not in (None, 0):
		out["weight"] = total_w
	else:
		out["weight"] = ""
	out["weight_uom"] = line_wuom or (stock_uom if weight_based else "") or ""
	out["total_weight"] = total_w if total_w not in (None, 0) else ""
	needs_measure = weight_based or _is_catalog_weight_uom(tx_uom) or _line_needs_measured_weight(out)
	aw = _positive_float(out.get("actual_weight"))
	# Non-weight lines: Peso medido is always a dash (nothing to weigh).
	if not needs_measure:
		out["actual_weight"] = "-"
	else:
		out["actual_weight"] = aw if aw is not None else ""
	out["is_weight_based"] = 1 if weight_based else 0
	# Factura-con-pesos columns: Unid / Peso / UM (3-letter Uni|Kil).
	out["um_display"] = _um_display(tx_uom)
	# Remito "Uni" column binds ``uom`` — never leave raw WEIGHT / NOS tokens.
	uom_label = _uom_print_label(tx_uom) or out.get("uom") or ""
	out["uom"] = uom_label
	# Prefill Armado Uni write-in with Unidad / Caja / Peso when still empty.
	if not cstr(out.get("confirm_uni") or "").strip():
		out["confirm_uni"] = uom_label
	out["units_qty"] = _line_units_requested(out, line_wpu=line_wpu, total_w=total_w)
	out["peso_display"] = _format_peso_display(total_w, tx_uom=tx_uom)
	# Refresh qty_display without appending WEIGHT.
	if out.get("qty") is not None:
		out["qty_display"] = _qty_display_for_print(out.get("qty"), tx_uom)
	# Classic Factura Kg/U columns: show rate in Precio Kg. XOR Precio U.
	rate = _positive_float(out.get("rate"))
	sell_by_kg = bool(
		weight_based or _is_mass_uom(tx_uom) or _is_catalog_weight_uom(tx_uom)
	)
	if sell_by_kg and rate is not None:
		out["precio_kg"] = rate
		out["precio_u"] = ""
	elif rate is not None:
		out["precio_kg"] = ""
		out["precio_u"] = rate
	else:
		out["precio_kg"] = ""
		out["precio_u"] = ""
	# HARD RULE: weight Importe = rate×kg only. Never keep DN/SI rate×units.
	_force_print_line_importe(
		out,
		qty=qty,
		total_w=total_w,
		blank_unknown_weight_amount=blank_unknown_weight_amount,
		client_knows_weight=client_knows_weight,
	)
	if weight_based or _is_catalog_weight_uom(tx_uom) or _line_needs_measured_weight(out):
		out["line_weigh_code"] = _line_weigh_code(item_code)
	else:
		out["line_weigh_code"] = ""
	if frappe.utils.cint(out.get("armado_missing")):
		_blank_print_line_money(out)
	else:
		for key, places in (
			("amount", 2),
			("net_amount", 2),
			("base_amount", 2),
			("base_net_amount", 2),
			("rate", 2),
			("net_rate", 2),
			("precio_kg", 2),
			("precio_u", 2),
		):
			if out.get(key) not in (None, ""):
				out[key] = _round_print_number(out.get(key), places)
	return out


def _force_print_line_importe(
	out: dict,
	*,
	qty,
	total_w,
	blank_unknown_weight_amount: bool,
	client_knows_weight: bool,
) -> None:
	"""Lock remito/SI line Importe to ``line_weight_policy`` (rate×kg for weight).

	Stale Delivery Note amounts often store ERPNext's rate×qty (pack units). That
	must never print when the line sells by weight and kg is known — e.g. qty=4,
	rate=22500, kg=6.092 must print ~137070, never 90000.
	"""
	policy = line_weight_policy({**out, "qty": qty, "total_weight": total_w or 0})
	if policy["sell_by"] == "weight":
		if total_w is None and not client_knows_weight:
			out["amount"] = "" if blank_unknown_weight_amount else 0
			out["net_amount"] = out["amount"]
			return
		correct = round(flt(policy["amount"]), 2)
		if correct > 0:
			# Always overwrite — never trust DN/SI amount (often rate×units).
			out["amount"] = correct
			out["net_amount"] = correct
		else:
			# Cleared / unweighed pedido must not keep a stale DN Importe.
			out["amount"] = "" if blank_unknown_weight_amount else 0
			out["net_amount"] = out["amount"]
		return
	# Unit lines: always sync rate×qty (qty 0 after re-armar → Importe 0, not DN 40000).
	correct_u = round(flt(policy["amount"]), 2)
	out["amount"] = correct_u
	out["net_amount"] = correct_u


def _resync_commercial_print_totals(data: dict, rows: list) -> None:
	"""After weight importe rewrite, rebuild net/grand from line amounts.

	Preserves the tax wedge (grand − net) from the source doc so IVA stays stable
	while line Importe stops lying (rate×units → rate×kg).
	"""
	if not isinstance(data, dict) or not rows:
		return
	new_net = 0.0
	for r in rows:
		if isinstance(r, dict):
			new_net += flt(r.get("amount") or 0)
	new_net = round(new_net, 2)
	old_net = flt(data.get("net_total"))
	old_grand = flt(data.get("grand_total"))
	tax = max(0.0, round(old_grand - old_net, 2)) if (old_grand or old_net) else 0.0
	data["net_total"] = new_net
	data["grand_total"] = round(new_net + tax, 2)
	if data.get("rounded_total") not in (None, ""):
		data["rounded_total"] = data["grand_total"]
	if data.get("base_net_total") not in (None, ""):
		data["base_net_total"] = new_net
	if data.get("base_grand_total") not in (None, ""):
		data["base_grand_total"] = data["grand_total"]
	if data.get("base_rounded_total") not in (None, ""):
		data["base_rounded_total"] = data["grand_total"]
	if data.get("total") not in (None, ""):
		data["total"] = new_net


def _armado_progress_lines(so_name) -> dict:
	"""Sales Order Item name → armado progress line state."""
	so_name = cstr(so_name or "").strip()
	if not so_name:
		return {}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.ops_kiosk_api import (
			_load_armado_progress,
		)

		progress = _load_armado_progress(so_name) or {}
	except Exception:
		return {}
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	return {str(k): v for k, v in lines.items() if isinstance(v, dict)}


def _armado_missing_line_keys(so_name) -> set:
	"""Sales Order Item names marked faltante in armado."""
	return {
		key
		for key, state in _armado_progress_lines(so_name).items()
		if state.get("missing")
	}


def _apply_armado_measured_print_fills(rows, so_name, so_items=None) -> None:
	"""Fill Armado PDF write-in cols (peso medido / Uni / Cantidad) from progress + SO.

	Once the picker has weighed/qty'd a line, the sheet should print those values
	instead of empty hand-fill boxes. Faltante lines show FALTANTE.
	"""
	progress = _armado_progress_lines(so_name)
	so_by_name = {}
	for it in so_items or []:
		name = cstr(getattr(it, "name", None) or "")
		if name:
			so_by_name[name] = it

	for row in rows or []:
		if not isinstance(row, dict):
			continue
		key = cstr(row.get("so_detail") or row.get("name") or "")
		state = progress.get(key) or {}
		so_it = so_by_name.get(key)
		so_tw = (
			_positive_float(getattr(so_it, "total_weight", None)) if so_it is not None else None
		)
		is_missing = bool(state.get("missing")) or frappe.utils.cint(row.get("armado_missing"))
		# Weight saved from Pedidos overrides a stale Armado faltante mark.
		if is_missing and so_tw is not None:
			is_missing = False
			row["armado_missing"] = 0
		# Full faltante (0 packed) → FALTANTE stamps. Partial (2/3) keeps qty/peso.
		if is_missing and not faltante_has_packed(state, so_it):
			row["actual_weight"] = "FALTANTE"
			row["confirm_uni"] = "FALTANTE"
			row["confirm_qty"] = "FALTANTE"
			row["peso_display"] = "FALTANTE"
			row["armado_missing"] = 1
			continue
		if is_missing:
			row["armado_missing"] = 1

		raw_uom = ""
		if so_it is not None:
			raw_uom = cstr(
				getattr(so_it, "uom", None) or getattr(so_it, "stock_uom", None) or ""
			).strip()
		if not raw_uom:
			# Prefer catalog token before enrich rewrote ``uom`` to a display label.
			raw_uom = cstr(row.get("stock_uom") or row.get("uom") or "").strip()
		uom_label = _uom_print_label(raw_uom) or raw_uom
		needs_measure = _line_needs_measured_weight(row, so_it)

		# Countable (Unidad / Caja): Peso medido is always "-"; Uni shows the UOM word.
		if not needs_measure:
			row["actual_weight"] = "-"
			row["peso_display"] = "-"
			row["confirm_uni"] = uom_label or row.get("confirm_uni") or "Unidad"
			if uom_label:
				row["uom"] = uom_label

		# Measured kg: prefer SO line (Pedidos), then armado progress.
		tw = so_tw
		if tw is None:
			tw = state.get("total_weight")
		if tw is None:
			tw = row.get("total_weight")
		tw_pos = _positive_float(tw) if needs_measure else None

		# Armado units: prefer progress qty, else SO qty when packed / weighed.
		qty_raw = state.get("qty")
		if qty_raw is None and so_it is not None:
			# After pack/weigh the SO qty is the armado qty.
			if state.get("packed") or tw_pos is not None or (not needs_measure and state.get("packed")):
				qty_raw = getattr(so_it, "qty", None)
		if qty_raw is None and (state.get("packed") or tw_pos is not None):
			qty_raw = row.get("qty")
		# Countable packed lines: fill Cantidad from SO qty even without progress weight.
		if qty_raw is None and not needs_measure and so_it is not None:
			qty_raw = getattr(so_it, "qty", None)
		if qty_raw is None and not needs_measure:
			qty_raw = row.get("qty")
		qty_pos = flt(qty_raw) if qty_raw is not None else None

		if tw_pos is not None:
			tw_print = _round_print_number(tw_pos, 3)
			row["actual_weight"] = tw_print
			row["total_weight"] = tw_print
			# Keep remito-style peso column in sync when sold by weight.
			row["peso_display"] = _format_peso_display(tw_print, tx_uom=raw_uom)
			row["weight"] = tw_print

		if qty_pos is not None:
			# Drive money + Cantidad from armado packed (2/3, 3/3, or 4/3).
			row["qty"] = qty_pos
			uni = _format_units_qty(qty_pos)
			# Uni column = Unidad / Caja / Peso (not the pack count).
			row["confirm_uni"] = uom_label or uni
			# Confirm Cantidad: number only (label lives in Uni).
			row["confirm_qty"] = uni
			# Remito Cantidad: number only for weight lines; Uni col shows Peso.
			if uni:
				row["qty_display"] = _qty_display_for_print(qty_pos, raw_uom)
				row["units_qty"] = uni
				if uom_label:
					row["uom"] = uom_label


def _print_totals_without_missing(data: dict, dropped_net: float) -> None:
	"""Drop a faltante line's net (and its share of tax) from the printed total.

	A negative amount adds back a price that was held at 0 on the order.
	"""
	if not dropped_net:
		return
	net = flt(data.get("net_total"))
	grand = flt(data.get("grand_total"))
	base_net = flt(data.get("base_net_total"))
	base_grand = flt(data.get("base_grand_total"))
	tax = max(0.0, grand - net)
	tax_drop = tax * (dropped_net / net) if net > 0 else 0.0
	data["net_total"] = max(0.0, net - dropped_net)
	data["grand_total"] = max(0.0, grand - dropped_net - tax_drop)
	if data.get("rounded_total") not in (None, ""):
		data["rounded_total"] = data["grand_total"]
	if data.get("base_net_total") not in (None, ""):
		data["base_net_total"] = max(0.0, base_net - dropped_net)
	if data.get("base_grand_total") not in (None, ""):
		base_tax = max(0.0, base_grand - base_net)
		base_tax_drop = base_tax * (dropped_net / base_net) if base_net > 0 else 0.0
		data["base_grand_total"] = max(0.0, base_grand - dropped_net - base_tax_drop)
	if data.get("base_rounded_total") not in (None, ""):
		data["base_rounded_total"] = data.get("base_grand_total") or data["grand_total"]


def _blank_print_line_money(row: dict) -> None:
	row["armado_missing"] = 1
	row["amount"] = 0
	row["net_amount"] = 0
	row["base_amount"] = 0
	row["base_net_amount"] = 0
	row["rate"] = 0
	row["net_rate"] = 0
	row["precio_kg"] = ""
	row["precio_u"] = ""


def _armado_progress_packed_qty(state: dict) -> float | None:
	"""Packed units on an armado progress line (None if never set)."""
	if not isinstance(state, dict):
		return None
	if state.get("qty") is None:
		return None
	return flt(state.get("qty"))


def _fill_held_print_rate(row: dict, state: dict, so_row=None) -> None:
	"""Give a billable print line its price back when it was stored at 0 as faltante."""
	if _positive_float(row.get("rate")) is not None:
		return
	held = faltante_held_price(state) or {}
	live = flt((so_row or {}).get("rate")) if (state.get("missing") or held) else 0.0
	rate = live if live > 0 else flt(held.get("rate"))
	if rate <= 0:
		return
	row["rate"] = _round_print_number(rate, 2)
	if "net_rate" in row:
		row["net_rate"] = row["rate"]
	if live <= 0:
		row["price_list_rate"] = flt(held.get("price_list_rate"))
		row["discount_percentage"] = flt(held.get("discount_percentage"))
		row["discount_amount"] = 0
	if frappe.utils.cint(row.get("is_weight_based")):
		row["precio_kg"], row["precio_u"] = row["rate"], ""
	else:
		row["precio_kg"], row["precio_u"] = "", row["rate"]


def _apply_armado_missing_print_money(source_doctype, data: dict, rows) -> None:
	"""Zero Importe only for *full* faltante (0 packed).

	Partial faltante (e.g. 2/3 — one unit missing) must still print rate×packed.
	"""
	if source_doctype not in ("Sales Order", "Delivery Note", "Sales Invoice"):
		return
	dropped = 0.0
	progress_cache: dict = {}

	def _progress_for(so_name: str) -> dict:
		if so_name not in progress_cache:
			progress_cache[so_name] = _armado_progress_lines(so_name)
		return progress_cache[so_name]

	def _priced_keys(so_name: str) -> set:
		return {
			k
			for k, st in _progress_for(so_name).items()
			if st.get("missing") or faltante_held_price(st)
		}

	def _handle_missing_row(row: dict, so_name: str, key: str) -> None:
		nonlocal dropped
		state = _progress_for(so_name).get(key) or {}
		packed = _armado_progress_packed_qty(state)
		so_row = _so_line_row(so_name, so_detail=key, item_code=row.get("item_code"))
		is_missing = bool(state.get("missing"))
		if not is_missing or faltante_has_packed(state, so_row):
			# Partial faltante: keep rate, bill packed units (or rate×kg if weighed).
			so_tw = _positive_float(so_row.get("total_weight")) if so_row is not None else None
			if is_missing and so_tw is None:
				row["armado_missing"] = 1
			_fill_held_print_rate(row, state, so_row)
			if packed is None:
				packed = flt(row.get("qty"))
			row["qty"] = packed
			row["qty_display"] = _qty_display_for_print(packed, row.get("stock_uom") or row.get("uom"))
			tw = so_tw or _positive_float(row.get("total_weight"))
			if tw is None and so_row is None:
				tw = _positive_float(state.get("total_weight"))
			old_amt = flt(row.get("amount"))
			_force_print_line_importe(
				row,
				qty=packed,
				total_w=tw,
				blank_unknown_weight_amount=False,
				client_knows_weight=_order_print_client_knows_weight(),
			)
			dropped += old_amt - flt(row.get("amount"))
			return
		dropped += flt(row.get("amount"))
		_blank_print_line_money(row)

	if source_doctype == "Sales Order":
		so_name = cstr(data.get("name") or "").strip()
		keys = _priced_keys(so_name)
		for row in rows or []:
			if not isinstance(row, dict):
				continue
			key = str(row.get("name") or "")
			if key not in keys:
				continue
			_handle_missing_row(row, so_name, key)
	else:
		cache: dict = {}
		for row in rows or []:
			if not isinstance(row, dict):
				continue
			so_name = cstr(row.get("against_sales_order") or row.get("sales_order") or "").strip()
			key = cstr(row.get("so_detail") or row.get("against_sales_order_item") or "").strip()
			if not so_name or not key:
				continue
			if so_name not in cache:
				cache[so_name] = _priced_keys(so_name)
			if key not in cache[so_name]:
				continue
			_handle_missing_row(row, so_name, key)
	_print_totals_without_missing(data, dropped)


def _sum_line_total_weight(rows) -> float:
	total = 0.0
	any_w = False
	for r in rows or []:
		raw = r.get("total_weight") if isinstance(r, dict) else None
		if raw in (None, ""):
			continue
		try:
			total += float(raw)
			any_w = True
		except (TypeError, ValueError):
			continue
	return total if any_w else 0.0


# Extra synthetic fields available only when designing an Item template scoped to
# paper_kind "Catalog Card" — computed by the catalog exporter per product, not
# real Item columns (catalog price is price-list-resolved, not Item.standard_rate).
_CATALOG_CARD_EXTRA_FIELDS = [
	{"fieldname": "display_price", "label": "Catalog Price", "fieldtype": "Data"},
	{"fieldname": "normalized_title", "label": "Normalized Title", "fieldtype": "Data"},
	{"fieldname": "barcode", "label": "Barcode (first)", "fieldtype": "Data"},
	# i030 A3 — set only when the exporter's "show promo variant" toggle is on and this
	# product matches an active promotion; blank otherwise (renders blank on the card).
	{"fieldname": "promo_label", "label": "Promo Label (e.g. 3x2, 20% OFF)", "fieldtype": "Data"},
	{"fieldname": "promo_title", "label": "Promo Title", "fieldtype": "Data"},
]

_SKIP_FIELDTYPES = {
	"Section Break",
	"Column Break",
	"Tab Break",
	"HTML",
	"Button",
	"Table",
	"Table MultiSelect",
	"Password",
	"Signature",
}

# Keep Select options in sync with code even if `bench migrate` has not run yet
# (starter gift from /logistica/prints would otherwise ValidationError on new sources).
_SOURCE_DOCTYPE_SELECT_OPTIONS = "\n".join(
	[
		"Sales Invoice",
		"Purchase Receipt",
		"Delivery Note",
		"Sales Order",
		"Delivery Checklist",
		"Item",
		"Catalog Header",
		"Staff Cred.",
		"Menu",
	]
)


def _ensure_source_doctype_select_options():
	"""Patch DocField options when JSON/code is ahead of the site's DocType cache."""
	try:
		row = frappe.db.get_value(
			"DocField",
			{"parent": "ECommerce Print Template", "fieldname": "source_doctype"},
			["name", "options"],
			as_dict=True,
		)
		if not row:
			return
		if (row.options or "").strip() == _SOURCE_DOCTYPE_SELECT_OPTIONS:
			return
		frappe.db.set_value(
			"DocField",
			row.name,
			"options",
			_SOURCE_DOCTYPE_SELECT_OPTIONS,
			update_modified=False,
		)
		frappe.clear_cache(doctype="ECommerce Print Template")
		frappe.db.commit()
	except Exception:
		frappe.log_error(title="print_templates_api: sync source_doctype options")


def _has_company_column() -> bool:
	try:
		return bool(frappe.db.has_column("ECommerce Print Template", "company"))
	except Exception:
		return False


def _clear_default(source_doctype, paper_kind, keep_name=None):
	filters = {"source_doctype": source_doctype, "paper_kind": paper_kind, "is_default": 1}
	if keep_name:
		filters["name"] = ["!=", keep_name]
	others = frappe.get_all("ECommerce Print Template", filters=filters, pluck="name", ignore_permissions=True)
	for name in others:
		frappe.db.set_value("ECommerce Print Template", name, "is_default", 0)


def _apply_default(template_id, source_doctype, paper_kind):
	_clear_default(source_doctype, paper_kind, keep_name=template_id)
	frappe.db.set_value("ECommerce Print Template", template_id, "is_default", 1)


def _normalize_canvas_background(val) -> str:
	"""Empty / transparent / none → '' (see-through). Otherwise keep a color string."""
	raw = str(val or "").strip()
	if not raw or raw.lower() in ("transparent", "none", "null", "undefined"):
		return ""
	return raw[:40]


def _doc_to_dict(doc):
	return {
		"id": doc.name,
		"templateName": doc.template_name,
		"sourceDoctype": doc.source_doctype,
		"paperKind": doc.paper_kind,
		"status": doc.status or "Draft",
		"isDefault": bool(doc.is_default),
		"company": doc.company,
		"canvasWidthMm": doc.canvas_width_mm,
		"canvasHeightMm": doc.canvas_height_mm,
		"canvasBackgroundColor": _normalize_canvas_background(
			getattr(doc, "canvas_background_color", None)
		),
		"marginMm": json.loads(doc.margin_mm or "[10,10,10,10]"),
		"elements": json.loads(doc.elements_data or "[]"),
		"notes": json.loads(doc.notes_data or "[]"),
		"modified": doc.modified,
	}


@frappe.whitelist(allow_guest=True)
def list_print_templates(source_doctype=None, paper_kind=None, company=None):
	from erpnext.erpnext_integrations.ecommerce_api.company_context import company_scope

	filters = {}
	if source_doctype:
		filters["source_doctype"] = source_doctype
	if paper_kind:
		filters["paper_kind"] = paper_kind
	if _has_company_column():
		active = company_scope(company)
		if active:
			filters["company"] = active

	rows = frappe.get_all(
		"ECommerce Print Template",
		filters=filters,
		fields=[
			"name",
			"template_name",
			"source_doctype",
			"paper_kind",
			"status",
			"is_default",
			"company",
			"modified",
		],
		order_by="modified desc",
		ignore_permissions=True,
	)

	templates = [
		{
			"id": r.name,
			"templateName": r.template_name,
			"sourceDoctype": r.source_doctype,
			"paperKind": r.paper_kind,
			"status": r.status or "Draft",
			"isDefault": bool(r.is_default),
			"company": r.company,
			"modified": r.modified,
		}
		for r in rows
	]
	return {"templates": templates}


@frappe.whitelist(allow_guest=True)
def get_print_template(template_id):
	if not frappe.db.exists("ECommerce Print Template", template_id):
		frappe.throw(_("Print template {0} not found").format(template_id), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("ECommerce Print Template", template_id)
	frappe.flags.ignore_permissions = False

	return {"template": _doc_to_dict(doc)}


@frappe.whitelist(allow_guest=True)
def save_print_template(
	template_name,
	source_doctype,
	paper_kind,
	elements_data="[]",
	notes_data="[]",
	status="Draft",
	is_default=0,
	margin_mm=None,
	canvas_width_mm=None,
	canvas_height_mm=None,
	canvas_background_color=None,
	company=None,
	template_id=None,
):
	from erpnext.erpnext_integrations.ecommerce_api.company_context import resolve_company

	elements_json = elements_data if isinstance(elements_data, str) else json.dumps(elements_data)
	notes_json = notes_data if isinstance(notes_data, str) else json.dumps(notes_data)
	margin_json = margin_mm if isinstance(margin_mm, str) else json.dumps(margin_mm or [10, 10, 10, 10])
	make_default = bool(frappe.utils.cint(is_default))
	active = resolve_company(company) if _has_company_column() else None
	# Explicit None = leave existing; otherwise normalize (incl. "" → transparent).
	bg_provided = canvas_background_color is not None
	bg_value = _normalize_canvas_background(canvas_background_color) if bg_provided else None

	# Match strictly by template_id (never by name): several drafts/production copies are
	# allowed to share a name within the same source_doctype+paper_kind scope, so falling
	# back to a name-based lookup here would silently merge a "new" save into an unrelated
	# existing template that happens to share the same name.
	existing = template_id

	if existing:
		doc = frappe.get_doc("ECommerce Print Template", existing)
		doc.template_name = template_name
		doc.source_doctype = source_doctype
		doc.paper_kind = paper_kind
		doc.elements_data = elements_json
		doc.notes_data = notes_json
		doc.status = status or "Draft"
		if canvas_width_mm is not None:
			doc.canvas_width_mm = float(canvas_width_mm)
		if canvas_height_mm is not None:
			doc.canvas_height_mm = float(canvas_height_mm)
		if bg_provided:
			doc.canvas_background_color = bg_value or None
		doc.margin_mm = margin_json
		if active:
			doc.company = active
		doc.is_default = 1 if make_default else 0
		doc.save(ignore_permissions=True)
		if make_default:
			_apply_default(doc.name, doc.source_doctype, doc.paper_kind)
		frappe.db.commit()
		return {"status": "updated", "message": "Print template updated", "template_id": doc.name}

	doc = frappe.new_doc("ECommerce Print Template")
	doc.template_name = template_name
	doc.source_doctype = source_doctype
	doc.paper_kind = paper_kind
	doc.elements_data = elements_json
	doc.notes_data = notes_json
	doc.status = status or "Draft"
	if canvas_width_mm is not None:
		doc.canvas_width_mm = float(canvas_width_mm)
	if canvas_height_mm is not None:
		doc.canvas_height_mm = float(canvas_height_mm)
	if bg_provided:
		doc.canvas_background_color = bg_value or None
	doc.margin_mm = margin_json
	if active:
		doc.company = active
	doc.is_default = 1 if make_default else 0
	doc.insert(ignore_permissions=True)
	if make_default:
		_apply_default(doc.name, doc.source_doctype, doc.paper_kind)
	frappe.db.commit()
	return {"status": "created", "message": "Print template created", "template_id": doc.name}


@frappe.whitelist(allow_guest=True)
def delete_print_template(template_id):
	if not frappe.db.exists("ECommerce Print Template", template_id):
		frappe.throw(_("Print template {0} not found").format(template_id), frappe.DoesNotExistError)

	frappe.delete_doc("ECommerce Print Template", template_id, ignore_permissions=True)
	frappe.db.commit()
	return {"status": "deleted", "message": "Print template deleted", "deleted_template_id": template_id}


@frappe.whitelist(allow_guest=True)
def set_default_print_template(template_id):
	if not frappe.db.exists("ECommerce Print Template", template_id):
		frappe.throw(_("Print template {0} not found").format(template_id), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("ECommerce Print Template", template_id)
	frappe.flags.ignore_permissions = False

	_apply_default(doc.name, doc.source_doctype, doc.paper_kind)
	frappe.db.set_value("ECommerce Print Template", doc.name, "is_default", 1)
	frappe.db.commit()
	return {"status": "updated", "message": "Default print template set", "template_id": doc.name}


def _staff_cred_print_data(docname):
	"""Map an Employee (+ login barcode) into the synthetic Staff Cred. print doc."""
	docname = (docname or "").strip()
	if not docname or not frappe.db.exists("Employee", docname):
		frappe.throw(_("Employee {0} not found").format(docname or "—"), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	emp = frappe.get_doc("Employee", docname)
	frappe.flags.ignore_permissions = False

	login_barcode = ""
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import _load_staff_login_store

		store = _load_staff_login_store()
		entry = (store.get("by_employee") or {}).get(emp.name)
		if isinstance(entry, dict):
			login_barcode = str(entry.get("code") or "").strip()
	except Exception:
		login_barcode = ""

	company_name = (emp.company or "").strip() or (frappe.defaults.get_global_default("company") or "")
	data = {
		"name": emp.name,
		"org_name": company_name,
		"company_name": company_name,
		"employee_name": emp.employee_name or emp.name,
		"designation": emp.designation or "",
		"department": emp.department or "",
		"employee_id": emp.name,
		"date_of_joining": str(emp.date_of_joining) if emp.date_of_joining else "",
		"expiration": "",
		"barcode": login_barcode,
		"image": emp.image or "",
	}
	return {"doc": data, "lineItems": []}


@frappe.whitelist(allow_guest=True)
def get_doctype_fields(source_doctype, paper_kind=None):
	if source_doctype == "Catalog Header":
		# Synthetic doctype — no frappe.get_meta lookup, fields are fixed.
		return {"fields": list(_CATALOG_HEADER_FIELDS), "childTableFieldname": None, "childTableFields": []}
	if source_doctype == "Staff Cred.":
		return {"fields": list(_STAFF_CRED_FIELDS), "childTableFieldname": None, "childTableFields": []}
	if source_doctype == "Menu":
		return {
			"fields": list(_MENU_FIELDS),
			"childTableFieldname": "items",
			"childTableFields": list(_MENU_CHILD_FIELDS),
		}
	if source_doctype == "Delivery Checklist":
		return {
			"fields": list(_DELIVERY_CHECKLIST_FIELDS),
			"childTableFieldname": "items",
			"childTableFields": list(_DELIVERY_CHECKLIST_CHILD_FIELDS),
		}

	meta = frappe.get_meta(source_doctype)

	def field_list(doctype_meta):
		out = []
		for f in doctype_meta.fields:
			if f.fieldtype in _SKIP_FIELDTYPES:
				continue
			out.append({"fieldname": f.fieldname, "label": f.label or f.fieldname, "fieldtype": f.fieldtype})
		return out

	fields = field_list(meta)
	if source_doctype == "Item" and paper_kind == "Catalog Card":
		fields = fields + list(_CATALOG_CARD_EXTRA_FIELDS)

	child_table_fieldname = _SOURCE_DOCTYPE_CHILD_TABLE.get(source_doctype)
	child_fields = []
	if child_table_fieldname:
		child_field_def = meta.get_field(child_table_fieldname)
		if child_field_def and child_field_def.options:
			child_fields = field_list(frappe.get_meta(child_field_def.options))

	return {
		"fields": fields,
		"childTableFieldname": child_table_fieldname,
		"childTableFields": child_fields,
	}


def _armado_order_ean13(so_name: str) -> str:
	"""EAN-13 for armado sheets (prefix 290…) — never collides with product barcodes."""
	from erpnext.erpnext_integrations.ecommerce_api.ops_kiosk_api import armado_ean13_for_order

	return armado_ean13_for_order(so_name)


def _item_barcode(item_code: str) -> str:
	if not item_code:
		return ""
	try:
		rows = frappe.get_all(
			"Item Barcode",
			filters={"parent": item_code},
			fields=["barcode"],
			limit=1,
			ignore_permissions=True,
		)
		if rows:
			return rows[0].barcode or ""
	except Exception:
		pass
	return frappe.db.get_value("Item", item_code, "item_code") or item_code


def _default_warehouse_name(company=None) -> str:
	wh = None
	if company and frappe.db.has_column("Company", "custom_default_warehouse"):
		wh = frappe.db.get_value("Company", company, "custom_default_warehouse")
	if not wh:
		wh = frappe.db.get_single_value("Stock Settings", "default_warehouse")
	if not wh:
		wh = frappe.db.get_value("Warehouse", {"is_group": 0}, "name", order_by="modified desc")
	return wh or ""


# (site, company, floor_id) → (stamp, result). Per worker; the stamp is the floor maps'
# newest `modified`, so a saved floor map is picked up on the next print.
_FLOOR_LOC_CACHE: dict = {}
_FLOOR_LOC_CACHE_MAX = 32


def _floor_sku_locations(floor_id=None, company=None):
	"""Cached `_floor_sku_locations_uncached`: the containment index is rebuilt only when
	a floor map changes, not on every print bundle (it dominated get_order_print_bundle)."""
	where = []
	params = {}
	try:
		if company and frappe.db.has_column("ECommerce Floor Map", "company"):
			where.append("company = %(company)s")
			params["company"] = company
	except Exception:
		pass
	if floor_id:
		where.append("name = %(floor_id)s")
		params["floor_id"] = floor_id
	row = frappe.db.sql(
		"select count(*), max(modified) from `tabECommerce Floor Map`"
		+ (" where " + " and ".join(where) if where else ""),
		params,
	)
	stamp = (row[0][0], str(row[0][1] or "")) if row else (0, "")
	key = (getattr(frappe.local, "site", ""), company or "", floor_id or "")
	hit = _FLOOR_LOC_CACHE.get(key)
	if hit and hit[0] == stamp:
		return hit[1]
	result = _floor_sku_locations_uncached(floor_id=floor_id, company=company)
	if len(_FLOOR_LOC_CACHE) >= _FLOOR_LOC_CACHE_MAX:
		_FLOOR_LOC_CACHE.pop(next(iter(_FLOOR_LOC_CACHE)))
	_FLOOR_LOC_CACHE[key] = (stamp, result)
	return result


def _floor_sku_locations_uncached(floor_id=None, company=None):
	"""Map item_code → {location, location_path, section_id, sort_key} from floor map racks.

	The result is cached and shared: callers must not mutate it."""
	from erpnext.erpnext_integrations.ecommerce_api.floor_map_containment import (
		build_containment_index,
		load_sections_json,
		section_kind,
	)

	filters = {}
	try:
		if company and frappe.db.has_column("ECommerce Floor Map", "company"):
			filters["company"] = company
	except Exception:
		pass
	if floor_id:
		filters["name"] = floor_id

	floors = frappe.get_all(
		"ECommerce Floor Map",
		filters=filters or None,
		fields=["name", "sections_data", "location_name", "floor_name", "canvas_width", "canvas_height"],
		order_by="modified desc",
		ignore_permissions=True,
	)
	sku_to_loc = {}
	map_payload = None
	index = None
	for f in floors:
		sections = load_sections_json(f.sections_data)
		index = build_containment_index(sections)
		sku_to_loc = index["sku_locations"]()
		if map_payload is None:
			map_payload = {
				"floor_id": f.name,
				"title": f"{f.location_name} / {f.floor_name}",
				"canvas": {"width": f.canvas_width or 1400, "height": f.canvas_height or 900},
				"sections": [
					{
						"id": s.get("id"),
						"code": s.get("code") or "",
						"name": s.get("name") or "",
						"kind": section_kind(s),
						"x": s.get("x") or 0,
						"y": s.get("y") or 0,
						"width": s.get("width") or 0,
						"height": s.get("height") or 0,
						"color": s.get("color") or "#94a3b8",
						"highlight": False,
					}
					for s in sections
					if isinstance(s, dict)
				],
				"_index": index,
			}
			map_payload["_sku_to_loc"] = sku_to_loc
		if floor_id or sections:
			break
	return sku_to_loc, map_payload


def _item_provisional_paths(item_codes):
	"""Batch-read custom_physical_section for provisional Zone/Fila paths."""
	codes = [c for c in (item_codes or []) if c]
	if not codes or not frappe.db.has_column("Item", "custom_physical_section"):
		return {}
	rows = frappe.get_all(
		"Item",
		filters={"name": ["in", codes]},
		fields=["name", "custom_physical_section"],
		ignore_permissions=True,
	)
	return {
		r.name: (r.custom_physical_section or "").strip()
		for r in rows
		if (r.custom_physical_section or "").strip()
	}


def _delivery_checklist_print_data(sales_order_name, warehouse=None, floor_id=None):
	if not frappe.db.exists("Sales Order", sales_order_name):
		frappe.throw(_("Sales Order {0} not found").format(sales_order_name), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", sales_order_name)
	frappe.flags.ignore_permissions = False
	from erpnext.erpnext_integrations.ecommerce_api.api import fill_zero_billable_rates

	if fill_zero_billable_rates(so):
		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", sales_order_name)
		frappe.flags.ignore_permissions = False

	company = so.company
	wh = warehouse or _default_warehouse_name(company)
	sku_to_loc, map_payload = _floor_sku_locations(floor_id=floor_id, company=company)

	tax_id = ""
	tax_category = ""
	zona = ""
	horario = ""
	customer_address = ""
	if so.customer and frappe.db.exists("Customer", so.customer):
		cust = frappe.db.get_value(
			"Customer",
			so.customer,
			[
				"tax_id",
				"tax_category",
				"territory",
				"primary_address",
				"custom_preferred_hours",
			]
			if frappe.db.has_column("Customer", "custom_preferred_hours")
			else ["tax_id", "tax_category", "territory", "primary_address"],
			as_dict=True,
		) or {}
		tax_id = _printable_tax_id(cust.get("tax_id"))
		tax_category = cust.get("tax_category") or ""
		zona = cust.get("territory") or ""
		horario = cust.get("custom_preferred_hours") or ""
		customer_address = (cust.get("primary_address") or "").replace("<br>", ", ").replace("\n", ", ")

	# Facturado / Armado flags from linked docs
	has_si = bool(
		frappe.db.exists(
			"Sales Invoice Item",
			{"sales_order": sales_order_name, "docstatus": ["!=", 2]},
		)
	)
	has_dn = bool(
		frappe.db.exists(
			"Delivery Note Item",
			{"against_sales_order": sales_order_name, "docstatus": ["!=", 2]},
		)
	)

	header = {
		"customer": so.customer,
		"horario": horario,
		"customer_address": customer_address,
		"zona": zona,
		"vendedor": "",
	}
	_apply_order_print_header(header, so)
	horario = header["horario"]
	customer_address = header["customer_address"]
	zona = header["zona"]
	vendedor = header["vendedor"]
	# MAT / fletero from the remito's Delivery Trip (empty when not on a MAT).
	dn_name = frappe.db.get_value(
		"Delivery Note Item",
		{"against_sales_order": sales_order_name, "docstatus": ["!=", 2]},
		"parent",
	)
	mat_ref = _mat_ref_for_delivery_note(dn_name) if dn_name else ""
	fletero = _fletero_for_delivery_note(dn_name) if dn_name else ""
	if not fletero:
		fletero = _fletero_from_armado(so.name)

	cargado = ""
	if so.modified:
		try:
			cargado = frappe.utils.format_datetime(so.modified, "dd/MM/yy-HH:mm:ss")
		except Exception:
			cargado = str(so.modified)

	rows = []
	highlight_ids = set()
	item_codes = [it.item_code for it in (so.items or []) if it.item_code]
	provisional_by_sku = _item_provisional_paths(item_codes)
	index = (map_payload or {}).get("_index") if map_payload else None
	missing_keys = _armado_missing_line_keys(so.name)
	armado_lines = _armado_progress_lines(so.name)
	dropped_net = 0.0

	for it in so.items or []:
		loc_info = sku_to_loc.get(it.item_code) or {}
		loc = loc_info.get("location_path") or loc_info.get("location") or ""
		sid = loc_info.get("section_id")
		sort_key = loc_info.get("sort_key")
		if not loc:
			prov = provisional_by_sku.get(it.item_code) or ""
			if prov:
				loc = prov.replace("/", " › ")
				if index:
					sort_key = index["sort_key_for_provisional"](prov)
		if not sort_key:
			sort_key = (1e12, 1e12, 1e12, 1e12, 1e12, 1e12)
		if sid:
			highlight_ids.add(sid)
		barcode = _item_barcode(it.item_code)
		code_display = it.item_code or ""
		if barcode:
			code_display = f"{code_display} - {barcode}"
		uom = it.uom or ""
		qty = it.qty
		qty_display = _qty_display_for_print(qty, uom) if qty is not None else ""
		is_missing = str(it.name) in missing_keys
		prog = armado_lines.get(str(it.name)) or {}
		# Pedidos measured kg on the SO wins over a stale Armado faltante flag.
		so_tw = _positive_float(getattr(it, "total_weight", None))
		if is_missing and so_tw is not None:
			is_missing = False
		packed_miss = _armado_progress_packed_qty(prog) if is_missing else None
		partial_faltante = bool(is_missing and faltante_has_packed(prog, it))
		full_faltante = bool(is_missing and not partial_faltante)
		rate = flt(it.rate)
		discount = getattr(it, "discount_percentage", None) or ""
		held = faltante_held_price(prog) if not full_faltante and rate <= 0 else None
		if held:
			rate = flt(held.get("rate"))
			discount = flt(held.get("discount_percentage")) or ""
		if partial_faltante and packed_miss is not None:
			qty = packed_miss
			qty_display = _qty_display_for_print(qty, uom)
		# Prefer SO measured kg when present; else armado progress.
		line_tw = so_tw
		if line_tw is None:
			line_tw = prog.get("total_weight")
		if line_tw is None:
			line_tw = getattr(it, "total_weight", None)
		row = _enrich_print_line_item(
			{
				"so_detail": it.name,
				"name": it.name,
				"item_code": it.item_code,
				"item_name": it.item_name,
				"qty": qty,
				"uom": uom,
				"stock_uom": getattr(it, "stock_uom", None) or "",
				"qty_display": qty_display,
				"code_display": code_display,
				"rate": 0 if full_faltante else rate,
				"amount": 0 if full_faltante else it.amount,
				# Enrich zeroes money for this flag; partial lines get it back below.
				"armado_missing": 1 if full_faltante else 0,
				"item_tax_template": getattr(it, "item_tax_template", None) or "",
				"item_tax_rate": getattr(it, "item_tax_rate", None) or "",
				"discount_percentage": discount,
				"weight_per_unit": getattr(it, "weight_per_unit", None),
				"weight_uom": getattr(it, "weight_uom", None),
				"total_weight": line_tw,
				"actual_weight": line_tw,
				"warehouse": it.warehouse or wh,
				"location": loc,
				"barcode": barcode,
				"confirm_uni": "",
				"confirm_qty": "",
				"_location_sort_key": sort_key,
			},
			# Armado sheet has no Importe column, but SI/DN print tabs fall back to
			# this checklist when the linked doc is missing — keep money fields.
			blank_unknown_weight_amount=False,
		)
		if partial_faltante:
			row["armado_missing"] = 1
		if is_missing or held:
			dropped_net += flt(it.amount) - flt(row.get("amount"))
		rows.append(row)

	# Walk order: Zone → Fila → Rack → x,y (stable within equal keys)
	rows.sort(key=lambda r: (r.get("_location_sort_key") or (1e12,), r.get("item_code") or ""))
	for r in rows:
		r.pop("_location_sort_key", None)

	# After enrich: stamp Armado Uni / Cantidad / Peso medido from progress.
	_apply_armado_measured_print_fills(rows, so.name, so.items)

	# Factura A preview reuses checklist lines — fill % Alic from product IVA.
	_apply_line_alicuotas(
		rows,
		company=company,
		doc={
			"tax_category": tax_category,
			"taxes": [
				{"rate": getattr(t, "rate", None), "description": getattr(t, "description", None)}
				for t in (so.taxes or [])
			],
		},
	)

	map_out = None
	if map_payload:
		map_out = {
			"floor_id": map_payload["floor_id"],
			"title": map_payload["title"],
			"canvas": map_payload["canvas"],
			"sections": [
				{**s, "highlight": s.get("id") in highlight_ids}
				for s in map_payload["sections"]
			],
		}

	doc = {
		"name": so.name,
		"customer": so.customer,
		"customer_name": so.customer_name or so.customer,
		"customer_address": customer_address,
		"tax_id": tax_id,
		"tax_category": tax_category,
		"vendedor": vendedor,
		"zona": zona,
		"horario": horario,
		"mat_ref": mat_ref,
		"fletero": fletero,
		"cajas": _armado_boxes_for_print(so.name),
		"cargado": cargado,
		# Printed as empty checkboxes on Armado sheets (hand-mark); not SI/NO text.
		"armado_flag": "",
		"facturado_flag": "",
		"armado_done": 1 if has_dn else 0,
		"facturado_done": 1 if has_si else 0,
		"delivery_date": so.delivery_date,
		"transaction_date": so.transaction_date,
		"posting_date": so.transaction_date or so.delivery_date,
		"warehouse_name": wh,
		"set_warehouse": wh,
		"total_weight": _sum_line_total_weight(rows) or getattr(so, "total_weight", None) or "",
		# SI / remito print tabs reuse this checklist when no linked doc exists.
		# Always numeric (never "") so Standard Invoice Total binds.
		"grand_total": flt(getattr(so, "grand_total", None) or 0),
		"net_total": flt(getattr(so, "net_total", None) or 0),
		"currency": getattr(so, "currency", None) or "",
		"company": company,
		"order_ean13": _armado_order_ean13(so.name),
		# Remito / SI tabs reuse this checklist when no linked DN exists —
		# Pedido: must show the Sales Order name (Remito badge may stay empty).
		"pedido_ref": so.name,
		"doc_no": so.name,
		"_map": map_out,
	}
	_print_totals_without_missing(doc, dropped_net)
	return {"doc": doc, "lineItems": rows, "map": map_out}



_GENERIC_PRINT_PEOPLE = frozenset({"administrator", "guest"})


def _so_remark_tags(so) -> dict:
	"""guest_* tags stored on the Sales Order remarks/terms pipe string."""
	raw = ""
	if so is not None:
		raw = cstr(getattr(so, "remarks", None) or "") or cstr(getattr(so, "terms", None) or "")
	tags = {}
	for part in str(raw or "").split("|"):
		part = part.strip()
		if ":" in part:
			key, val = part.split(":", 1)
			tags[key.strip()] = val.strip()
	return tags


def _user_print_name(user) -> str:
	user = cstr(user or "").strip()
	if not user:
		return ""
	full = user
	try:
		if frappe.db.exists("User", user):
			full = cstr(frappe.db.get_value("User", user, "full_name") or user)
	except Exception:
		full = user
	# "Administrator Administrator" → Administrator (not "Administrator A.").
	parts = [p for p in full.split() if p]
	if len(parts) >= 2 and parts[0].lower() == parts[-1].lower():
		return parts[0]
	return _short_person_name(full) or full


def _delivery_zone_label(customer) -> str:
	"""Address.custom_zone when Customer.territory is still the ERP default."""
	customer = cstr(customer or "").strip()
	if not customer or not frappe.db.exists("Customer", customer):
		return ""
	if not frappe.db.has_column("Address", "custom_zone"):
		return ""
	addr = frappe.db.get_value("Customer", customer, "customer_primary_address")
	if not addr:
		return ""
	return cstr(frappe.db.get_value("Address", addr, "custom_zone") or "").strip()


def _prefer_print_zona(customer, territory) -> str:
	zone = cstr(territory or "").strip()
	if zone and zone.lower() not in ("all territories", "todos los territorios"):
		return zone
	return _delivery_zone_label(customer) or zone


def _vendedor_for_order(so, tags: dict | None = None) -> str:
	tags = tags or {}
	candidates = [
		cstr(getattr(so, "sales_person", None) or "").strip(),
		cstr(tags.get("seller_ref") or "").strip(),
		cstr(tags.get("cashier") or "").strip(),
		cstr(getattr(so, "owner", None) or "").strip(),
	]
	named = [c for c in candidates if c and c.lower() not in _GENERIC_PRINT_PEOPLE]
	pick = (named or [c for c in candidates if c] or [""])[0]
	return _user_print_name(pick)


def _print_text_blank(value) -> bool:
	return not cstr(value or "").strip(" ,—-\t")


def _apply_order_print_header(target: dict, so) -> None:
	"""Fill empty Horario / address / zona / Vend from the Sales Order."""
	tags = _so_remark_tags(so)
	if _print_text_blank(target.get("horario")):
		hours = cstr(tags.get("guest_preferred_hours") or "").strip()
		if hours:
			target["horario"] = hours
	if _print_text_blank(target.get("customer_address")):
		addr = cstr(tags.get("guest_address") or "").strip()
		if addr:
			target["customer_address"] = addr
	customer = target.get("customer") or getattr(so, "customer", None)
	zona = _prefer_print_zona(customer, target.get("zona"))
	if zona:
		target["zona"] = zona
	vend = cstr(target.get("vendedor") or "").strip().lower()
	if not vend or vend in _GENERIC_PRINT_PEOPLE:
		named = _vendedor_for_order(so, tags)
		if named:
			target["vendedor"] = named


def _so_print_header_row(so_name):
	"""Light Sales Order read for print header fills. None when the name is not an SO."""
	so_name = cstr(so_name or "").strip()
	if not so_name or not frappe.db.exists("Sales Order", so_name):
		return None
	fields = ["customer", "owner"]
	for fn in ("sales_person", "remarks", "terms"):
		if frappe.db.has_column("Sales Order", fn):
			fields.append(fn)
	return frappe.db.get_value("Sales Order", so_name, fields, as_dict=True)


def _printable_tax_id(raw) -> str:
	"""CUIT/Tax ID for remito/invoice paper. Dummy all-zero IDs print blank."""
	text = cstr(raw or "").strip()
	if not text or text.lower() in ("null", "none", "undefined", "-"):
		return ""
	digits = "".join(ch for ch in text if ch.isdigit())
	if digits and set(digits) <= {"0"}:
		return ""
	return text


def _line_weigh_code(item_code) -> str:
	"""Scannable pack-then-weigh token (Armado códigos de peso)."""
	code = cstr(item_code or "").strip()
	return f"AW:{code}" if code else ""


def _party_print_meta(party_type: str, party_name: str | None) -> dict:
	"""Shared customer/supplier fields for compact remito headers."""
	out = {
		"tax_id": "",
		"tax_category": "",
		"zona": "",
		"horario": "",
		"customer_address": "",
		"address_display": "",
	}
	if not party_name or not frappe.db.exists(party_type, party_name):
		return out
	fields = ["tax_id", "tax_category"]
	if party_type == "Customer":
		fields += ["territory", "primary_address"]
		if frappe.db.has_column("Customer", "custom_preferred_hours"):
			fields.append("custom_preferred_hours")
	elif party_type == "Supplier":
		if frappe.db.has_column("Supplier", "territory"):
			fields.append("territory")
		if frappe.db.has_column("Supplier", "supplier_primary_address"):
			fields.append("supplier_primary_address")
	row = frappe.db.get_value(party_type, party_name, fields, as_dict=True) or {}
	out["tax_id"] = _printable_tax_id(row.get("tax_id"))
	out["tax_category"] = row.get("tax_category") or ""
	out["zona"] = row.get("territory") or ""
	out["horario"] = row.get("custom_preferred_hours") or ""
	addr = row.get("primary_address") or row.get("supplier_primary_address") or ""
	addr = str(addr).replace("<br>", ", ").replace("\n", ", ")
	out["customer_address"] = addr
	out["address_display"] = addr
	return out


def _parse_item_tax_rate_map(raw) -> dict:
	"""ERPNext stores line ``item_tax_rate`` as JSON ``{account_head: rate}`` (often ``{}``)."""
	if raw in (None, "", "{}", "null", "None", "undefined"):
		return {}
	if isinstance(raw, dict):
		return raw
	if isinstance(raw, str):
		try:
			parsed = json.loads(raw)
			return parsed if isinstance(parsed, dict) else {}
		except Exception:
			return {}
	return {}


def _format_alicuota_pct(rate) -> str:
	"""Print cell for Factura A ``% Alic`` — e.g. ``21%``, ``10.5%``."""
	if rate in (None, ""):
		return ""
	try:
		r = float(rate)
	except (TypeError, ValueError):
		text = cstr(rate).strip()
		return text if text.endswith("%") else (f"{text}%" if text else "")
	if r < 0:
		return ""
	if abs(r - round(r)) < 1e-9:
		return f"{int(round(r))}%"
	text = f"{r:.4f}".rstrip("0").rstrip(".")
	return f"{text}%"


def _pct_from_label(text) -> float | None:
	"""Pull ``21`` from labels like ``IVA 21%`` / ``IVA 10,5%``."""
	import re

	m = re.search(r"(\d+(?:[.,]\d+)?)\s*%", cstr(text or ""))
	if not m:
		return None
	try:
		return float(m.group(1).replace(",", "."))
	except ValueError:
		return None


def _rate_from_item_tax_template(template_name) -> float | None:
	name = cstr(template_name or "").strip()
	if not name or not frappe.db.exists("Item Tax Template", name):
		return None
	# Prefer title parse (IVA 21%) so compound titles still surface the IVA figure.
	title = frappe.db.get_value("Item Tax Template", name, "title") or name
	from_label = _pct_from_label(title)
	if from_label is not None:
		return from_label
	rows = frappe.get_all(
		"Item Tax Template Detail",
		filters={"parent": name},
		fields=["tax_rate"],
		order_by="idx asc",
		ignore_permissions=True,
	)
	rates = [flt(r.tax_rate) for r in rows if r.get("tax_rate") is not None]
	if not rates:
		return None
	return round(sum(rates), 4)


def _numeric_alicuota(raw) -> float | None:
	"""Accept already-resolved tax_rate (number or ``21%`` / ``21``). Skip JSON blobs."""
	if raw in (None, ""):
		return None
	if isinstance(raw, (int, float)) and not isinstance(raw, bool):
		return float(raw)
	text = cstr(raw).strip()
	if not text or text.startswith("{") or text.startswith("["):
		return None
	from_label = _pct_from_label(text)
	if from_label is not None:
		return from_label
	try:
		return float(text.replace(",", ".").rstrip("%"))
	except ValueError:
		return None


def _doc_tax_alicuota(data: dict | None) -> float | None:
	"""Fallback when lines have no item tax: first non-zero Sales Taxes row, else Cond. IVA label."""
	data = data or {}
	for t in data.get("taxes") or []:
		if not isinstance(t, dict):
			continue
		rate = flt(t.get("rate"))
		if rate > 0:
			return rate
		from_label = _pct_from_label(t.get("description") or t.get("account_head"))
		if from_label is not None and from_label > 0:
			return from_label
	return _pct_from_label(data.get("tax_category"))


def _apply_line_alicuotas(rows: list, company=None, doc: dict | None = None) -> None:
	"""Set printable ``tax_rate`` (``21%`` / ``10.5%`` / …) on each line for Factura A % Alic."""
	if not rows:
		return
	codes = [cstr(r.get("item_code") or "").strip() for r in rows if isinstance(r, dict)]
	codes = [c for c in codes if c]
	tax_by_item: dict = {}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.tax_api import item_tax_map

		tax_by_item = item_tax_map(codes, company) or {}
	except Exception:
		frappe.log_error(title="print line alicuota item_tax_map")
		tax_by_item = {}

	doc_fallback = _doc_tax_alicuota(doc)

	for r in rows:
		if not isinstance(r, dict):
			continue
		rate = _numeric_alicuota(r.get("tax_rate"))
		if rate is None:
			tax_map = _parse_item_tax_rate_map(r.get("item_tax_rate"))
			vals = [flt(v) for v in tax_map.values() if v is not None and cstr(v).strip() != ""]
			if vals:
				rate = round(max(vals), 4)
		if rate is None:
			rate = _rate_from_item_tax_template(r.get("item_tax_template"))
		if rate is None:
			info = tax_by_item.get(cstr(r.get("item_code") or "").strip()) or {}
			if info.get("tax_rate") is not None:
				rate = flt(info.get("tax_rate"))
		if rate is None and doc_fallback is not None:
			rate = doc_fallback
		r["tax_rate"] = _format_alicuota_pct(rate) if rate is not None else ""


def _enrich_commercial_print_doc(source_doctype: str, data: dict, rows: list) -> None:
	"""Fill Armado-style header fields + line display helpers for DN / SI / PR."""
	# Line display helpers (Codigo - barcode, qty + uom)
	for r in rows:
		if not isinstance(r, dict):
			continue
		code = r.get("item_code") or ""
		barcode = r.get("barcode") or (_item_barcode(code) if code else "")
		if barcode and code:
			r["code_display"] = f"{code} - {barcode}"
		else:
			r["code_display"] = code or barcode or r.get("code_display") or ""
		raw_uom = r.get("uom") or r.get("stock_uom") or ""
		qty = r.get("qty")
		# Always normalize qty_display / Uni label (strip English WEIGHT token).
		if qty is not None:
			r["qty_display"] = _qty_display_for_print(qty, raw_uom)
		if raw_uom:
			r["uom"] = _uom_print_label(raw_uom)

	# Party meta
	if source_doctype in ("Delivery Note", "Sales Invoice", "Sales Order"):
		party = data.get("customer")
		meta = _party_print_meta("Customer", party)
		for k, v in meta.items():
			if not data.get(k):
				data[k] = v
		if not data.get("vendedor"):
			data["vendedor"] = data.get("sales_person") or data.get("owner") or ""
		# SI/DN often store HTML address_display; customer_address is the print field.
		if not data.get("customer_address"):
			data["customer_address"] = (
				data.get("address_display")
				or data.get("customer_address_display")
				or ""
			)
		# AFIP Factura A/B/C print fields (empty until CAE is stamped).
		if source_doctype == "Sales Invoice":
			if not data.get("company_address"):
				try:
					co = cstr(data.get("company") or "").strip()
					addr = (
						frappe.db.get_value("Company", co, "address_html")
						if co and frappe.db.exists("Company", co)
						else None
					)
					data["company_address"] = cstr(addr or "").strip()
				except Exception:
					data["company_address"] = ""
			data.setdefault("cae", cstr(data.get("cae") or "").strip())
			data.setdefault("cae_vto", cstr(data.get("cae_vto") or "").strip())
			data.setdefault("factura_letter", cstr(data.get("factura_letter") or "").strip())
			data.setdefault("factura_cod", cstr(data.get("factura_cod") or "").strip())
			for r in rows:
				if not isinstance(r, dict):
					continue
				if r.get("discount_amount") in (None, ""):
					try:
						# Weight lines: disc% of rate×kg (never rate×pack units).
						pol = line_weight_policy(r)
						bill_qty = (
							flt(pol.get("bill_qty"))
							if pol.get("sell_by") == "weight"
							else flt(r.get("qty") or 0)
						)
						r["discount_amount"] = round(
							flt(r.get("price_list_rate") or r.get("rate") or 0)
							* bill_qty
							* flt(r.get("discount_percentage") or 0)
							/ 100.0,
							2,
						) if flt(r.get("discount_percentage") or 0) else ""
					except Exception:
						r["discount_amount"] = ""
		# Factura A % Alic — resolve per-line IVA (21% / 10.5% / …), never dump raw JSON.
		_apply_line_alicuotas(rows, company=data.get("company"), doc=data)
	elif source_doctype == "Purchase Receipt":
		meta = _party_print_meta("Supplier", data.get("supplier"))
		for k, v in meta.items():
			if not data.get(k):
				data[k] = v
		if not data.get("vendedor"):
			data["vendedor"] = data.get("owner") or ""

	# Linked Sales Order ref (first item)
	if not data.get("pedido_ref"):
		ref = ""
		for r in rows:
			if not isinstance(r, dict):
				continue
			ref = (
				r.get("against_sales_order")
				or r.get("sales_order")
				or r.get("purchase_order")
				or ""
			)
			if ref:
				break
		data["pedido_ref"] = ref or data.get("against_sales_order") or ""
	# Checklist reused as remito preview: name is the Sales Order.
	if not cstr(data.get("pedido_ref") or "").strip():
		nm = cstr(data.get("name") or "").strip()
		if nm.startswith("SAL-ORD") or source_doctype == "Sales Order":
			data["pedido_ref"] = nm

	# Horario / zona / vendedor often live on the pedido, not the DN header.
	so_for_header = cstr(data.get("pedido_ref") or "").strip()
	if source_doctype == "Sales Order":
		so_for_header = cstr(data.get("name") or so_for_header).strip()
	so_hdr = _so_print_header_row(so_for_header)
	if so_hdr is not None:
		_apply_order_print_header(data, so_hdr)

	# MAT = Delivery Trip (MAT-DT-…), not the remito (MAT-DN-…). Empty if unassigned.
	dn_for_mat = None
	if source_doctype == "Delivery Note":
		dn_for_mat = data.get("name")
	elif source_doctype == "Sales Invoice":
		so_ref = data.get("pedido_ref")
		if so_ref:
			dn_for_mat = frappe.db.get_value(
				"Delivery Note Item",
				{"against_sales_order": so_ref, "docstatus": ["!=", 2]},
				"parent",
			)
	if not data.get("mat_ref"):
		data["mat_ref"] = _mat_ref_for_delivery_note(dn_for_mat) if dn_for_mat else ""
	if not data.get("fletero"):
		fletero = ""
		if source_doctype == "Delivery Note":
			fletero = _fletero_for_delivery_note(data.get("name"))
		elif source_doctype == "Sales Invoice" and dn_for_mat:
			fletero = _fletero_for_delivery_note(dn_for_mat)
		if not fletero and source_doctype in ("Delivery Note", "Sales Invoice", "Sales Order"):
			so_for_fletero = cstr(data.get("pedido_ref") or "").strip()
			if source_doctype == "Sales Order":
				so_for_fletero = cstr(data.get("name") or so_for_fletero).strip()
			fletero = _fletero_from_armado(so_for_fletero)
		data["fletero"] = fletero or ""
	elif data.get("fletero"):
		# Firstname L. — keeps Fletero + tear strips from wrapping.
		data["fletero"] = _short_person_name(data.get("fletero"))
	if not data.get("set_warehouse") and rows:
		wh = next(
			(r.get("warehouse") for r in rows if isinstance(r, dict) and r.get("warehouse")),
			"",
		)
		if wh:
			data["set_warehouse"] = wh

	# Cajas from armado (ops.armado.progress). Blank when the packer never set a count.
	if source_doctype in ("Delivery Note", "Sales Invoice", "Sales Order") and not cstr(
		data.get("cajas") or ""
	).strip():
		so_for_boxes = cstr(data.get("pedido_ref") or "").strip()
		if source_doctype == "Sales Order":
			so_for_boxes = cstr(data.get("name") or so_for_boxes).strip()
		data["cajas"] = _armado_boxes_for_print(so_for_boxes)

	# Remito/SI: overlay live Pedidos + armado (peso / packs), then re-lock Importe.
	# DN snapshot alone drifts after "Pendiente a re-armar" edits.
	if source_doctype in ("Delivery Note", "Sales Invoice"):
		_overlay_pedido_armado_on_commercial_rows(data, rows)

	data["tax_id"] = _printable_tax_id(data.get("tax_id"))
	if not cstr(data.get("posting_date") or "").strip():
		data["posting_date"] = data.get("transaction_date") or data.get("delivery_date") or ""
	data["doc_no"] = cstr(data.get("pedido_ref") or data.get("name") or "").strip()


def _overlay_pedido_armado_on_commercial_rows(data: dict, rows: list) -> None:
	"""Push live Pedidos onto remito: add new SO lines, drop removed, sync peso/qty/importe.

	DN is a snapshot — after «Pendiente a re-armar» the pedido can gain products
	(e.g. Matambre) that are not on MAT-DN-…; print must still show them.
	"""
	so_name = cstr(data.get("pedido_ref") or "").strip()
	if not so_name:
		return
	if not frappe.db.exists("Sales Order", so_name):
		return
	frappe.flags.ignore_permissions = True
	try:
		so = frappe.get_doc("Sales Order", so_name)
	finally:
		frappe.flags.ignore_permissions = False
	_sync_remito_rows_to_pedido(so, rows)
	_apply_armado_measured_print_fills(rows, so.name, so.items)
	client_knows = _order_print_client_knows_weight()
	progress = _armado_progress_lines(so.name)
	so_by_key = {cstr(it.name): it for it in (so.items or [])}
	for r in rows:
		if not isinstance(r, dict):
			continue
		key = cstr(r.get("so_detail") or r.get("against_sales_order_item") or r.get("name") or "")
		state = progress.get(key) or {}
		packed = _armado_progress_packed_qty(state)
		so_it = so_by_key.get(key)
		# Full faltante (0 packed) → zero money. Else always bill armado packed
		# (under 2/3, exact 3/3, or over 4/3) — never freeze SO/DN ordered qty.
		if frappe.utils.cint(r.get("armado_missing")) and not faltante_has_packed(state, so_it):
			_blank_print_line_money(r)
			continue
		if state:
			_fill_held_print_rate(r, state, {"rate": getattr(so_it, "rate", 0)})
		if packed is not None:
			r["qty"] = packed
		tw = _positive_float(r.get("total_weight"))
		qty = flt(r.get("qty") or 0)
		_force_print_line_importe(
			r,
			qty=qty,
			total_w=tw,
			blank_unknown_weight_amount=False,
			client_knows_weight=client_knows,
		)
		# Keep display fields aligned after overlay.
		raw_uom = r.get("stock_uom") or r.get("uom") or ""
		if r.get("qty") is not None:
			r["qty_display"] = _qty_display_for_print(r.get("qty"), raw_uom)
		if tw is not None:
			r["weight"] = _round_print_number(tw, 3)
			r["peso_display"] = _format_peso_display(tw, tx_uom=raw_uom)
		elif not _positive_float(r.get("total_weight")):
			# Pedido cleared weight — do not keep DN's old kg on the page.
			if r.get("is_weight_based") or _is_catalog_weight_uom(raw_uom) or _is_mass_uom(raw_uom):
				r["weight"] = ""
				r["peso_display"] = "-"
				r["total_weight"] = ""


def _sync_remito_rows_to_pedido(so, rows: list) -> None:
	"""Align remito line list with live Sales Order items (add missing / drop deleted)."""
	so_items = list(getattr(so, "items", None) or [])
	so_keys = {cstr(getattr(it, "name", None) or "") for it in so_items}
	so_keys.discard("")

	# Drop DN lines whose SO row was removed from the pedido.
	kept = []
	for r in rows:
		if not isinstance(r, dict):
			kept.append(r)
			continue
		detail = cstr(r.get("so_detail") or r.get("against_sales_order_item") or "").strip()
		if detail and so_keys and detail not in so_keys:
			continue
		kept.append(r)
	rows[:] = kept

	present = {
		cstr(r.get("so_detail") or r.get("against_sales_order_item") or "").strip()
		for r in rows
		if isinstance(r, dict)
	}
	present.discard("")

	for it in so_items:
		key = cstr(getattr(it, "name", None) or "").strip()
		if not key or key in present:
			continue
		# New pedido line (e.g. Matambre added after remito was created).
		raw = {
			"item_code": getattr(it, "item_code", None),
			"item_name": getattr(it, "item_name", None),
			"description": getattr(it, "description", None),
			"qty": getattr(it, "qty", None),
			"uom": getattr(it, "uom", None),
			"stock_uom": getattr(it, "stock_uom", None),
			"rate": getattr(it, "rate", None),
			"amount": getattr(it, "amount", None) or 0,
			"net_amount": getattr(it, "net_amount", None) or 0,
			"total_weight": getattr(it, "total_weight", None),
			"weight_per_unit": getattr(it, "weight_per_unit", None),
			"weight_uom": getattr(it, "weight_uom", None),
			"against_sales_order": so.name,
			"so_detail": key,
			"warehouse": getattr(it, "warehouse", None),
		}
		rows.append(_enrich_print_line_item(raw, blank_unknown_weight_amount=False))
		present.add(key)


def _trip_row_for_delivery_note(dn_name):
	"""Active Delivery Trip (MAT) for a remito — None when not assigned."""
	dn_name = cstr(dn_name or "").strip()
	if not dn_name:
		return None
	try:
		rows = frappe.db.sql(
			"""
			SELECT dt.name AS trip_name,
				COALESCE(NULLIF(dt.driver_name, ''), dt.driver, '') AS fletero
			FROM `tabDelivery Trip` dt
			INNER JOIN `tabDelivery Stop` ds ON ds.parent = dt.name
			WHERE ds.delivery_note = %s AND dt.docstatus < 2
			ORDER BY dt.modified DESC
			LIMIT 1
			""",
			(dn_name,),
			as_dict=True,
		)
		return rows[0] if rows else None
	except Exception:
		return None


def _short_person_name(full_name) -> str:
	"""Print-friendly person: ``Firstname L.`` (drops middle / full last name)."""
	parts = [p for p in cstr(full_name or "").strip().split() if p]
	if not parts:
		return ""
	if len(parts) == 1:
		return parts[0]
	return f"{parts[0]} {parts[-1][0]}."


def _fletero_for_delivery_note(dn_name) -> str:
	"""Driver name from the active Delivery Trip stop that carries this remito."""
	row = _trip_row_for_delivery_note(dn_name)
	if not row:
		return ""
	return _short_person_name(row.get("fletero") or "")


def _fletero_from_armado(so_name) -> str:
	"""Driver of the vehicle saved on the order in armado, when no MAT driver yet.

	Armado stores the patente as ``guest_vehicle``. The person is that vehicle's
	primary driver. If the vehicle has no driver, the plate itself is printed
	so Fletero is not blank.
	"""
	so_name = cstr(so_name or "").strip()
	if not so_name or not frappe.db.exists("Sales Order", so_name):
		return ""
	fields = [fn for fn in ("remarks", "terms") if frappe.db.has_column("Sales Order", fn)]
	if not fields:
		return ""
	so = frappe.db.get_value("Sales Order", so_name, fields, as_dict=True) or {}
	raw = cstr(_so_remark_tags(so).get("guest_vehicle") or "").strip()
	if not raw or raw.lower() in ("null", "undefined", "none", "—", "-"):
		return ""
	from erpnext.erpnext_integrations.ecommerce_api.api import _resolve_vehicle_ref

	veh_name, plate = _resolve_vehicle_ref(raw)
	driver = None
	if veh_name:
		try:
			from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
				_resolve_driver_from_vehicle,
			)

			driver = _resolve_driver_from_vehicle(veh_name)
		except Exception:
			driver = None
	if driver:
		full = ""
		if frappe.db.exists("Driver", driver):
			full = cstr(frappe.db.get_value("Driver", driver, "full_name") or "").strip()
		return _short_person_name(full or driver)
	return cstr(plate or raw).strip()


def _armado_boxes_for_print(so_name) -> str:
	"""Box count saved in armado, or "" when the order has none."""
	so_name = cstr(so_name or "").strip()
	if not so_name:
		return ""
	scope = f"ops.armado.progress::{so_name}"
	if not frappe.db.exists("Table Extra Schema", scope):
		return ""
	raw = frappe.db.get_value("Table Extra Schema", scope, "columns_json")
	try:
		data = json.loads(raw or "{}")
	except Exception:
		return ""
	if not isinstance(data, dict):
		return ""
	boxes = data.get("boxes") if isinstance(data.get("boxes"), dict) else {}
	count = cint(boxes.get("count"))
	if count < 1:
		return ""
	return str(count)


def _mat_ref_for_delivery_note(dn_name) -> str:
	"""MAT / Delivery Trip name — empty when the remito is not on a trip."""
	row = _trip_row_for_delivery_note(dn_name)
	if not row:
		return ""
	return cstr(row.get("trip_name") or "").strip()


@frappe.whitelist(allow_guest=True)
def get_print_data(source_doctype, docname, warehouse=None, floor_id=None):
	if source_doctype == "Staff Cred.":
		return _staff_cred_print_data(docname)

	if source_doctype == "Menu":
		# docname is ignored (one carta per site); optional price list override.
		from erpnext.erpnext_integrations.ecommerce_api.menu_api import menu_print_data

		return menu_print_data()

	if source_doctype == "Delivery Checklist":
		return _delivery_checklist_print_data(docname, warehouse=warehouse, floor_id=floor_id)

	if not frappe.db.exists(source_doctype, docname):
		frappe.throw(_("{0} {1} not found").format(source_doctype, docname), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc(source_doctype, docname)
	frappe.flags.ignore_permissions = False

	data = doc.as_dict()
	child_table_fieldname = _SOURCE_DOCTYPE_CHILD_TABLE.get(source_doctype)
	rows = []
	if child_table_fieldname:
		# doc.as_dict() already recursively converts child table rows to plain dicts.
		# DN / SI remitos must keep line amounts for the Importe column.
		keep_amount = source_doctype in ("Delivery Note", "Sales Invoice", "Purchase Receipt")
		rows = [
			_enrich_print_line_item(r, blank_unknown_weight_amount=not keep_amount)
			for r in (data.get(child_table_fieldname) or [])
		]
		data[child_table_fieldname] = rows
		if not data.get("total_weight"):
			tw = _sum_line_total_weight(rows)
			if tw:
				data["total_weight"] = tw

	if source_doctype in ("Delivery Note", "Sales Invoice", "Purchase Receipt"):
		_enrich_commercial_print_doc(source_doctype, data, rows)
	_apply_armado_missing_print_money(source_doctype, data, rows)
	if source_doctype in ("Delivery Note", "Sales Invoice", "Purchase Receipt"):
		# After weight Importe rewrite (+ faltante blanks), rebuild footer from lines.
		_resync_commercial_print_totals(data, rows)

	return {
		"doc": data,
		"lineItems": rows,
	}


@frappe.whitelist(allow_guest=True)
def get_order_print_bundle(sales_order, warehouse=None, floor_id=None):
	"""Resolve linked commercial docs + Delivery Checklist data for the orders print modal."""
	return _order_print_bundle(sales_order, warehouse=warehouse, floor_id=floor_id)


def _clean_print_arg(value):
	"""Browser leftovers ("undefined", "null") mean "not set"."""
	text = cstr(value).strip()
	return "" if text in ("undefined", "null", "None") else text


def _order_print_bundle(sales_order, warehouse=None, floor_id=None, shared=None):
	"""One order's print bundle. `shared` memoizes the per-company pick lists in a batch."""
	if not sales_order:
		frappe.throw(_("sales_order is required"))
	if not frappe.db.exists("Sales Order", sales_order):
		frappe.throw(_("Sales Order {0} not found").format(sales_order), frappe.DoesNotExistError)
	warehouse = _clean_print_arg(warehouse) or None
	floor_id = _clean_print_arg(floor_id) or None

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", sales_order)
	frappe.flags.ignore_permissions = False

	# Linked Delivery Note (via DN Item against_sales_order)
	dn = frappe.db.get_value(
		"Delivery Note Item",
		{"against_sales_order": sales_order, "docstatus": ["!=", 2]},
		"parent",
	)
	# Linked Sales Invoice
	si = frappe.db.get_value(
		"Sales Invoice Item",
		{"sales_order": sales_order, "docstatus": ["!=", 2]},
		"parent",
	)
	# Purchase Receipt is unusual for SO; still surface if a return/receipt was linked somehow
	pr = None

	advance = float(so.advance_paid or 0)
	grand = float(so.grand_total or 0)
	paid = advance >= grand - 0.01 if grand else advance > 0

	shared = shared if shared is not None else {}
	company_key = so.company or ""
	if company_key not in shared:
		warehouses = frappe.get_all(
			"Warehouse",
			filters={"is_group": 0, "company": so.company} if so.company else {"is_group": 0},
			fields=["name"],
			order_by="name asc",
			limit_page_length=200,
			ignore_permissions=True,
		)
		floors_raw = frappe.get_all(
			"ECommerce Floor Map",
			fields=["name", "location_name", "floor_name"],
			order_by="modified desc",
			ignore_permissions=True,
			limit_page_length=50,
		)
		shared[company_key] = {
			"default_warehouse": _default_warehouse_name(so.company),
			"warehouses": [w.name for w in warehouses],
			"floors": [
				{"id": f.name, "title": f"{f.location_name} / {f.floor_name}"} for f in floors_raw
			],
		}
	lists = shared[company_key]
	wh = warehouse or lists["default_warehouse"]

	checklist = _delivery_checklist_print_data(sales_order, warehouse=wh, floor_id=floor_id)

	return {
		"sales_order": so.name,
		"customer_name": so.customer_name or so.customer,
		"grand_total": grand,
		"advance_paid": advance,
		"paid": paid,
		"currency": so.currency,
		"default_warehouse": wh,
		"warehouses": list(lists["warehouses"]),
		"floors": [dict(f) for f in lists["floors"]],
		"links": {
			"sales_invoice": si,
			"delivery_note": dn,
			"purchase_receipt": pr,
		},
		"checklist": checklist,
		"item_codes": [it.item_code for it in (so.items or []) if it.item_code],
	}


_ORDER_BUNDLE_BATCH_MAX = 200
_BATCH_LINKED_DOC = {"Delivery Note": "delivery_note", "Sales Invoice": "sales_invoice"}


def _parse_name_list(value) -> list:
	if value is None:
		return []
	if isinstance(value, str):
		text = value.strip()
		if not text:
			return []
		if text.startswith("{"):
			frappe.throw(_("sales_orders must be a list"))
		if text.startswith("["):
			try:
				value = json.loads(text)
			except ValueError:
				frappe.throw(_("sales_orders must be a JSON list or comma-separated names"))
		else:
			value = text.split(",")
	if not isinstance(value, (list, tuple)):
		frappe.throw(_("sales_orders must be a list"))
	out = []
	for item in value:
		name = cstr(item).strip() if item is not None else ""
		if name and name not in out:
			out.append(name)
	return out


@frappe.whitelist(allow_guest=True)
def get_order_print_bundles(sales_orders=None, warehouse=None, floor_id=None, source_doctype=None):
	"""Print bundles for many orders in one round trip (bulk print from Pedidos).

	`source_doctype` Delivery Note / Sales Invoice also returns `print_data` for the
	linked document, so the modal needs no per-order `get_print_data` call.
	A missing or broken order lands in `errors`; the others still print.
	"""
	names = _parse_name_list(sales_orders)
	if not names:
		frappe.throw(_("sales_orders is required"))
	if len(names) > _ORDER_BUNDLE_BATCH_MAX:
		frappe.throw(_("At most {0} orders per request").format(_ORDER_BUNDLE_BATCH_MAX))
	source_doctype = _clean_print_arg(source_doctype)
	link_key = _BATCH_LINKED_DOC.get(source_doctype)

	shared = {}
	bundles = {}
	errors = {}
	for name in names:
		log_len = len(getattr(frappe.local, "message_log", []) or [])
		try:
			bundle = _order_print_bundle(name, warehouse=warehouse, floor_id=floor_id, shared=shared)
			linked = bundle["links"].get(link_key) if link_key else None
			if linked:
				bundle["print_data"] = get_print_data(
					source_doctype,
					linked,
					warehouse=_clean_print_arg(warehouse) or None,
					floor_id=_clean_print_arg(floor_id) or None,
				)
			bundles[name] = bundle
		except Exception as exc:
			# Keep this order's frappe.throw out of the batch's _server_messages.
			if getattr(frappe.local, "message_log", None) is not None:
				del frappe.local.message_log[log_len:]
			errors[name] = cstr(exc) or exc.__class__.__name__
	return {"bundles": bundles, "errors": errors}


def _purchase_order_as_receipt_preview(po_name: str, warehouse=None) -> dict:
	"""Shape Purchase Order lines like Purchase Receipt print data when no PR exists yet."""
	frappe.flags.ignore_permissions = True
	po = frappe.get_doc("Purchase Order", po_name)
	frappe.flags.ignore_permissions = False

	wh = warehouse or _default_warehouse_name(po.company)
	rows = []
	for it in po.items or []:
		row = {
			"item_code": it.item_code,
			"item_name": it.item_name,
			"description": it.description,
			"qty": flt(it.qty) - flt(it.received_qty) if flt(it.received_qty) else flt(it.qty),
			"uom": it.uom,
			"stock_uom": it.stock_uom,
			"rate": flt(it.rate),
			"amount": flt(it.amount),
			"warehouse": wh,
			"purchase_order": po.name,
			"barcode": "",
		}
		# Prefer ordered qty for receiving sheet (check-off style)
		row["qty"] = flt(it.qty)
		row["ordered_qty"] = flt(it.qty)
		row["received_qty"] = flt(it.received_qty)
		rows.append(_enrich_print_line_item(row))

	data = {
		"name": po.name,
		"supplier": po.supplier,
		"supplier_name": po.supplier_name or po.supplier,
		"posting_date": str(po.transaction_date or nowdate())[:10],
		"set_warehouse": wh,
		"company": po.company,
		"currency": po.currency,
		"grand_total": flt(po.grand_total),
		"total_qty": sum(flt(r.get("qty") or 0) for r in rows),
		"pedido_ref": po.name,
		"items": rows,
		"owner": po.owner,
	}
	_enrich_commercial_print_doc("Purchase Receipt", data, rows)
	return {"doc": data, "lineItems": rows}


@frappe.whitelist(allow_guest=True)
def get_purchase_print_bundle(purchase_order=None, warehouse=None):
	"""Resolve linked Purchase Receipts + PO-as-receipt preview for Compras print modal."""
	po_name = (purchase_order or "").strip()
	if not po_name:
		frappe.throw(_("purchase_order is required"))
	if not frappe.db.exists("Purchase Order", po_name):
		frappe.throw(_("Purchase Order {0} not found").format(po_name), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	po = frappe.get_doc("Purchase Order", po_name)
	frappe.flags.ignore_permissions = False

	pr_names = frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_order": po_name, "docstatus": ["!=", 2]},
		pluck="parent",
		ignore_permissions=True,
	) or []
	# Unique, newest first
	seen = set()
	prs = []
	for n in pr_names:
		if n and n not in seen:
			seen.add(n)
			prs.append(n)
	primary_pr = prs[0] if prs else None

	wh = warehouse or _default_warehouse_name(po.company)
	warehouses = frappe.get_all(
		"Warehouse",
		filters={"is_group": 0, "company": po.company} if po.company else {"is_group": 0},
		fields=["name"],
		order_by="name asc",
		limit_page_length=200,
		ignore_permissions=True,
	)

	preview = _purchase_order_as_receipt_preview(po_name, warehouse=wh)

	return {
		"purchase_order": po.name,
		"supplier_name": po.supplier_name or po.supplier,
		"grand_total": flt(po.grand_total),
		"currency": po.currency,
		"default_warehouse": wh,
		"warehouses": [w.name for w in warehouses],
		"links": {
			"purchase_receipt": primary_pr,
			"purchase_receipts": prs,
		},
		"receipt_preview": preview,
		"item_codes": [it.item_code for it in (po.items or []) if it.item_code],
	}


_PAPER_SIZE_MM = {
	"A4": (210, 297),
	"Thermal 58mm": (58, 150),
	"Thermal 80mm": (80, 150),
	# One catalog print-grid card cell (retail ABIN-style starter).
	"Catalog Card": (58, 78),
}


def _ar_documento_no_valido_a4_elements(
	party_label: str,
	party_field: str,
	id_prefix: str,
	columns: list | None = None,
	title: str = "DOCUMENTO NO VALIDO COMO FACTURA",
	address_field: str = "customer_address",
	show_money_totals: bool = True,
	items_id: str | None = None,
):
	"""A4 commercial layout matching 'DOCUMENTO NO VALIDO COMO FACTURA' paper forms.

	Used for Classic página 1–3 (sistema / factura Kg-U / remito) and Purchase Receipt.
	Dense ~4.5–5 mm header/footer pitch + larger type + roomy table rows (v3).
	"""
	p = id_prefix
	cols = columns or [
		{"fieldPath": "item_code", "label": "Código", "width": 18},
		{"fieldPath": "item_name", "label": "Descripción", "width": 48},
		{"fieldPath": "uom", "label": "Unidades", "width": 16},
		{"fieldPath": "qty", "label": "Cantidad", "width": 14},
		{"fieldPath": "precio_kg", "label": "Precio Kg.", "width": 20},
		{"fieldPath": "precio_u", "label": "Precio U.", "width": 20},
		{"fieldPath": "discount_percentage", "label": "Descuento", "width": 18},
		{"fieldPath": "amount", "label": "Importe", "width": 22},
	]
	# Dense header (mm): title → N° → Fecha → party rows @ ~5 mm.
	# No Cond. IVA / Responsable Inscripto — this form is not a factura.
	y_title, y_nro, y_fecha = 4, 10, 15
	y_party, y_dir, y_meta = 22, 27, 32
	# Clear gap under party block so last row never collides with table header.
	y_items = 42
	# Footer pinned near A4 bottom with tight Subtotal / TOTAL / firma stack.
	y_sub, y_tot, y_firma, y_firma_line = 268, 275, 283, 290
	h_items = y_sub - y_items - 3  # ~215
	fs_title, fs, fs_sm, fs_tot = 13, 11, 10, 14
	fs_table = 11
	els = []
	# Black invoices no longer print the "not a valid invoice" banner.
	if str(title or "").strip():
		els.append(
			{
				"id": f"{p}-title",
				"kind": "text",
				"x": 80,
				"y": y_title,
				"width": 115,
				"height": 6,
				"staticText": title,
				"fontSize": fs_title,
				"bold": True,
				"align": "right",
				"textColor": "#1e3a5f",
			}
		)
	els.extend(
		[
		{
			"id": f"{p}-nro-label",
			"kind": "text",
			"x": 128,
			"y": y_nro,
			"width": 18,
			"height": 4.5,
			"staticText": "N°",
			"fontSize": fs,
			"bold": True,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-nro",
			"kind": "field",
			"x": 146,
			"y": y_nro,
			"width": 49,
			"height": 4.5,
			"fieldPath": "name",
			"label": "N°",
			"fontSize": fs,
			"bold": True,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-fecha-label",
			"kind": "text",
			"x": 128,
			"y": y_fecha,
			"width": 18,
			"height": 4.5,
			"staticText": "Fecha:",
			"fontSize": fs,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-fecha",
			"kind": "field",
			"x": 146,
			"y": y_fecha,
			"width": 49,
			"height": 4.5,
			"fieldPath": "posting_date",
			"label": "Fecha",
			"fontSize": fs,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		# Party block (left)
		{
			"id": f"{p}-party-label",
			"kind": "text",
			"x": 12,
			"y": y_party,
			"width": 28,
			"height": 4.5,
			"staticText": f"{party_label} :",
			"fontSize": fs,
			"bold": True,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-party",
			"kind": "field",
			"x": 40,
			"y": y_party,
			"width": 88,
			"height": 4.5,
			"fieldPath": party_field,
			"label": party_label,
			"fontSize": fs,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-dir-label",
			"kind": "text",
			"x": 12,
			"y": y_dir,
			"width": 28,
			"height": 4.5,
			"staticText": "Dirección :",
			"fontSize": fs,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-dir",
			"kind": "field",
			"x": 40,
			"y": y_dir,
			"width": 88,
			"height": 4.5,
			"fieldPath": address_field,
			"label": "Dirección",
			"fontSize": fs_sm,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-cuit-label",
			"kind": "text",
			"x": 12,
			"y": y_meta,
			"width": 28,
			"height": 4.5,
			"staticText": "CUIT:",
			"fontSize": fs,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-cuit",
			"kind": "field",
			"x": 40,
			"y": y_meta,
			"width": 52,
			"height": 4.5,
			"fieldPath": "tax_id",
			"label": "CUIT",
			"fontSize": fs,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-cond-label",
			"kind": "text",
			"x": 98,
			"y": y_meta,
			"width": 40,
			"height": 4.5,
			"staticText": "Condición de Venta :",
			"fontSize": fs,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-cond",
			"kind": "field",
			"x": 138,
			"y": y_meta,
			"width": 57,
			"height": 4.5,
			"fieldPath": "payment_terms_template",
			"label": "Condición",
			"fontSize": fs,
			"align": "left",
			"textColor": "#0f172a",
		},
		# Line items — navy header bar like the paper form
		{
			"id": items_id or f"{p}-items-v3",
			"kind": "line-items",
			"x": 12,
			"y": y_items,
			"width": 186,
			"height": h_items,
			"childTableFieldname": "items",
			"headerBg": "#1e3a5f",
			"headerColor": "#ffffff",
			"fontSize": fs_table,
			"columns": cols,
		},
		]
	)
	# Money fields only when requested; remito still prints Subtotal/TOTAL labels.
	els.extend(
		[
			{
				"id": f"{p}-sub-label",
				"kind": "text",
				"x": 128,
				"y": y_sub,
				"width": 32,
				"height": 5.5,
				"staticText": "Subtotal",
				"fontSize": fs,
				"align": "right",
				"textColor": "#1e3a5f",
			},
			{
				"id": f"{p}-total-label",
				"kind": "text",
				"x": 128,
				"y": y_tot,
				"width": 32,
				"height": 6.5,
				"staticText": "TOTAL",
				"fontSize": fs_tot,
				"bold": True,
				"align": "right",
				"textColor": "#1e3a5f",
			},
		]
	)
	if show_money_totals:
		els.extend(
			[
				{
					"id": f"{p}-sub",
					"kind": "field",
					"x": 160,
					"y": y_sub,
					"width": 35,
					"height": 5.5,
					"fieldPath": "net_total",
					"label": "Subtotal",
					"fontSize": fs,
					"align": "right",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-total",
					"kind": "field",
					"x": 160,
					"y": y_tot,
					"width": 35,
					"height": 6.5,
					"fieldPath": "grand_total",
					"label": "TOTAL",
					"fontSize": fs_tot,
					"bold": True,
					"align": "right",
					"textColor": "#0f172a",
				},
			]
		)
	els.extend(
		[
			{
				"id": f"{p}-firma-label",
				"kind": "text",
				"x": 108,
				"y": y_firma,
				"width": 87,
				"height": 5,
				"staticText": "Recibí Conforme (Firma y Aclaración):",
				"fontSize": fs_sm,
				"align": "left",
				"textColor": "#1e3a5f",
			},
			{
				"id": f"{p}-firma-line",
				"kind": "shape",
				"x": 108,
				"y": y_firma_line,
				"width": 87,
				"height": 1,
				"shapeType": "line",
				"color": "#1e3a5f",
			},
		]
	)
	return els


def _classic_entregas_armado_a4_elements(id_prefix: str = "starter-clsent"):
	"""Classic página 4 — ENTREGAS / armado (qty + warehouse + barcode, no prices).

	Dense ~4.5–5 mm header/footer pitch + larger type + roomy table rows (v3).
	"""
	p = id_prefix
	y_title, y_nro = 4, 12
	y_cli, y_id, y_fecha = 20, 25, 30
	y_items = 42
	y_sub, y_tot, y_firma = 268, 275, 283
	h_items = y_sub - y_items - 3
	fs, fs_sm, fs_tot = 11, 10, 14
	fs_table = 11
	return [
		{
			"id": f"{p}-title",
			"kind": "text",
			"x": 55,
			"y": y_title,
			"width": 100,
			"height": 8,
			"staticText": "ENTREGAS",
			"fontSize": 20,
			"bold": True,
			"align": "center",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-nro",
			"kind": "field",
			"x": 55,
			"y": y_nro,
			"width": 100,
			"height": 5.5,
			"fieldPath": "name",
			"label": "N°",
			"fontSize": 13,
			"bold": True,
			"align": "center",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-alm-label",
			"kind": "text",
			"x": 150,
			"y": y_title,
			"width": 45,
			"height": 4.5,
			"staticText": "Almacen",
			"fontSize": fs,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-alm",
			"kind": "field",
			"x": 140,
			"y": y_title + 5,
			"width": 55,
			"height": 6,
			"fieldPath": "warehouse_name",
			"label": "Almacen",
			"fontSize": 14,
			"bold": True,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-cli-label",
			"kind": "text",
			"x": 12,
			"y": y_cli,
			"width": 28,
			"height": 4.5,
			"staticText": "Cliente :",
			"fontSize": fs,
			"bold": True,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-cli",
			"kind": "field",
			"x": 40,
			"y": y_cli,
			"width": 98,
			"height": 4.5,
			"fieldPath": "customer_name",
			"label": "Cliente",
			"fontSize": fs,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-id-label",
			"kind": "text",
			"x": 12,
			"y": y_id,
			"width": 48,
			"height": 4.5,
			"staticText": "Numero de identificador:",
			"fontSize": fs,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-id",
			"kind": "field",
			"x": 60,
			"y": y_id,
			"width": 78,
			"height": 4.5,
			"fieldPath": "tax_id",
			"label": "CUIT",
			"fontSize": fs,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-fecha-label",
			"kind": "text",
			"x": 12,
			"y": y_fecha,
			"width": 36,
			"height": 4.5,
			"staticText": "Fecha de Envio:",
			"fontSize": fs,
			"align": "left",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-fecha",
			"kind": "field",
			"x": 48,
			"y": y_fecha,
			"width": 52,
			"height": 4.5,
			"fieldPath": "delivery_date",
			"label": "Fecha de Envio",
			"fontSize": fs,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-items-v3",
			"kind": "line-items",
			"x": 12,
			"y": y_items,
			"width": 186,
			"height": h_items,
			"childTableFieldname": "items",
			"headerBg": "#1e3a5f",
			"headerColor": "#ffffff",
			"fontSize": fs_table,
			"columns": [
				{"fieldPath": "item_code", "label": "Código", "width": 28},
				{"fieldPath": "item_name", "label": "Descripción", "width": 70},
				{"fieldPath": "qty", "label": "Cantidad", "width": 22},
				{"fieldPath": "warehouse", "label": "Desde", "width": 28},
				{"fieldPath": "barcode", "label": "Codigo de Barras", "width": 38},
			],
		},
		{
			"id": f"{p}-sub-label",
			"kind": "text",
			"x": 128,
			"y": y_sub,
			"width": 32,
			"height": 5.5,
			"staticText": "Subtotal",
			"fontSize": fs,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-total-label",
			"kind": "text",
			"x": 128,
			"y": y_tot,
			"width": 32,
			"height": 6.5,
			"staticText": "TOTAL",
			"fontSize": fs_tot,
			"bold": True,
			"align": "right",
			"textColor": "#1e3a5f",
		},
		{
			"id": f"{p}-firma-label",
			"kind": "text",
			"x": 100,
			"y": y_firma,
			"width": 95,
			"height": 5,
			"staticText": "Recibí Conforme (Firma y Aclaración):",
			"fontSize": fs_sm,
			"align": "left",
			"textColor": "#1e3a5f",
		},
	]


def _compact_party_doc_header_elements(
	p: str,
	*,
	party_label: str = "CLIENTE:",
	party_field: str = "customer_name",
	address_field: str = "customer_address",
	cond_label: str = "Cond. IVA:",
	cond_field: str = "tax_category",
	doc_badge_label: str = "Pedido:",
	doc_badge_field: str = "name",
	meta_rows: list | None = None,
	wide_meta: tuple | None = None,
	font: int = 10,
	y0: int = 10,
	show_party_totals: bool = False,
	show_cond_iva: bool = False,
	importe_field: str = "grand_total",
	peso_field: str = "total_weight",
) -> list:
	"""Compressed two-column header (Armado style): party box + doc badge + meta grid.

	Remitos / non-fiscal invoices omit Cond. IVA (that line is Factura A only).
	When ``show_party_totals``, Total Importe / Total Peso sit in the client box
	(frees the page footer for the tear-off strip).

	``wide_meta`` = (label, fieldPath) or a list of those — full-width rows under
	the badge (Pedido / Remito names that do not fit the 2-col meta cells).
	"""
	fs = font
	fs_sm = max(9, font - 1)
	rows = meta_rows or [
		("Vend:", "vendedor", "Zona:", "zona"),
		("Horario:", "horario", "Fletero:", "fletero"),
		("Cargado:", "cargado", "Armado:", "armado_flag"),
		("Facturado:", "facturado_flag", "CUIT:", "tax_id"),
	]
	wide_rows = _normalize_wide_metas(wide_meta)
	row_pitch = 5
	# Compact party box when totals live under Cond. IVA.
	box_h = 32 if show_party_totals else 24
	# 50/50 header: CLIENTE | Pedido+meta (gives Cargado room for dd/MM/yy-HH:mm:ss).
	page_x, page_w, gap = 10.0, 190.0, 2.0
	col_w = (page_w - gap) / 2.0  # 94mm each
	cli_x = page_x
	ped_x = page_x + col_w + gap
	# Meta grid inside Pedido column: equal halves, short labels, wide values.
	meta_half = col_w / 2.0
	lbl_w, gap_lv = 16.0, 1.0
	val_w = meta_half - lbl_w - gap_lv
	els = []
	# Left: party box
	els.extend(
		[
			{
				"id": f"{p}-cli-box",
				"kind": "shape",
				"x": cli_x,
				"y": y0,
				"width": col_w,
				"height": box_h,
				"shapeType": "rect",
				"color": "#94a3b8",
				"filled": False,
			},
			{
				"id": f"{p}-cli-label",
				"kind": "text",
				"x": cli_x + 2,
				"y": y0 + 1,
				"width": 28,
				"height": 4.5,
				"staticText": party_label,
				"fontSize": fs_sm,
				"bold": True,
				"align": "left",
				"textColor": "#0f172a",
			},
			{
				"id": f"{p}-cli",
				"kind": "field",
				"x": cli_x + 30,
				"y": y0 + 1,
				"width": col_w - 34,
				"height": 4.5,
				"fieldPath": party_field,
				"label": party_label,
				"fontSize": fs,
				"bold": True,
				"align": "left",
				"textColor": "#0f172a",
			},
			{
				"id": f"{p}-addr",
				"kind": "field",
				"x": cli_x + 2,
				"y": y0 + 6.5,
				"width": col_w - 4,
				"height": 5.5,
				"fieldPath": address_field,
				"label": "Dirección",
				"fontSize": fs_sm,
				"align": "left",
				"textColor": "#0f172a",
			},
		]
	)
	if show_cond_iva:
		els.extend(
			[
				{
					"id": f"{p}-cond-label",
					"kind": "text",
					"x": cli_x + 2,
					"y": y0 + 13,
					"width": 22,
					"height": 4.5,
					"staticText": cond_label,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-cond",
					"kind": "field",
					"x": cli_x + 24,
					"y": y0 + 13,
					"width": col_w - 28,
					"height": 4.5,
					"fieldPath": cond_field,
					"label": cond_label,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
			]
		)
	if show_party_totals:
		els.extend(
			[
				{
					"id": f"{p}-imp-label",
					"kind": "text",
					"x": cli_x + 2,
					"y": y0 + 19.5,
					"width": 28,
					"height": 4.5,
					"staticText": "Total Importe:",
					"fontSize": fs_sm,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-imp",
					"kind": "field",
					"x": cli_x + 30,
					"y": y0 + 19.5,
					"width": 30,
					"height": 4.5,
					"fieldPath": importe_field,
					"label": "Total Importe",
					"fontSize": fs_sm,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tw-label",
					"kind": "text",
					"x": cli_x + 62,
					"y": y0 + 19.5,
					"width": 20,
					"height": 4.5,
					"staticText": "Total Peso:",
					"fontSize": fs_sm,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tw",
					"kind": "field",
					"x": cli_x + 82,
					"y": y0 + 19.5,
					"width": col_w - 86,
					"height": 4.5,
					"fieldPath": peso_field,
					"label": "Total Peso",
					"fontSize": fs_sm,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
			]
		)
	# Right: document number badge + meta grid (50% of header)
	els.extend(
		[
			{
				"id": f"{p}-ped-box",
				"kind": "shape",
				"x": ped_x,
				"y": y0,
				"width": col_w,
				"height": 9,
				"shapeType": "rect",
				"color": "#cbd5e1",
				"filled": True,
				"bgColor": "#cbd5e1",
			},
			{
				"id": f"{p}-ped-label",
				"kind": "text",
				"x": ped_x + 2,
				"y": y0 + 1.5,
				"width": 22,
				"height": 6,
				"staticText": doc_badge_label,
				"fontSize": fs,
				"bold": True,
				"align": "left",
				"textColor": "#0f172a",
			},
			{
				"id": f"{p}-ped",
				"kind": "field",
				"x": ped_x + 24,
				"y": y0 + 1.5,
				"width": col_w - 28,
				"height": 6,
				"fieldPath": doc_badge_field,
				"label": doc_badge_label,
				"fontSize": fs,
				"bold": True,
				"align": "left",
				"textColor": "#0f172a",
			},
		]
	)
	meta_y = y0 + 10
	# Full-width rows for long refs (Pedido / Remito) — 2-col cells clip them.
	for wi, (wlabel, wfield) in enumerate(wide_rows):
		suffix = "" if wi == 0 else str(wi)
		els.extend(
			[
				{
					"id": f"{p}-wide{suffix}-l",
					"kind": "text",
					"x": ped_x,
					"y": meta_y,
					"width": 20,
					"height": 4.5,
					"staticText": wlabel,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-wide{suffix}",
					"kind": "field",
					"x": ped_x + 20,
					"y": meta_y,
					"width": col_w - 20,
					"height": 4.5,
					"fieldPath": wfield,
					"label": wlabel,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
			]
		)
		meta_y += row_pitch
	# Hand-mark boxes on printed Armado / remito sheets (never SI/NO text).
	_checkbox_fields = frozenset({"armado_flag", "facturado_flag"})

	def _meta_value(cell_id: str, x: float, y: float, field_path: str, label: str) -> dict:
		if field_path in _checkbox_fields:
			box = 3.4
			return {
				"id": cell_id,
				"kind": "shape",
				"x": x + 0.4,
				"y": y + 0.55,
				"width": box,
				"height": box,
				"shapeType": "rect",
				"color": "#0f172a",
				"filled": False,
			}
		return {
			"id": cell_id,
			"kind": "field",
			"x": x,
			"y": y,
			"width": val_w,
			"height": 4.5,
			"fieldPath": field_path,
			"label": label,
			"fontSize": fs_sm,
			"align": "left",
			"textColor": "#0f172a",
		}

	max_rows = 4
	for i, (l1, f1, l2, f2) in enumerate(rows[:max_rows]):
		yy = meta_y + i * row_pitch
		xa = ped_x
		xb = ped_x + meta_half
		els.extend(
			[
				{
					"id": f"{p}-m{i}a-l",
					"kind": "text",
					"x": xa,
					"y": yy,
					"width": lbl_w,
					"height": 4.5,
					"staticText": l1,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
				_meta_value(f"{p}-m{i}a", xa + lbl_w + gap_lv, yy, f1, l1),
				{
					"id": f"{p}-m{i}b-l",
					"kind": "text",
					"x": xb,
					"y": yy,
					"width": lbl_w,
					"height": 4.5,
					"staticText": l2,
					"fontSize": fs_sm,
					"align": "left",
					"textColor": "#0f172a",
				},
				_meta_value(f"{p}-m{i}b", xb + lbl_w + gap_lv, yy, f2, l2),
			]
		)
	for el in els:
		if el.get("fieldPath") == "cajas" or el.get("staticText") == "Cajas:":
			el["hideWhenEmpty"] = "cajas"
	return els


def _normalize_wide_metas(wide_meta) -> list:
	"""Accept ``(label, field)`` or a list of those pairs."""
	if not wide_meta:
		return []
	if isinstance(wide_meta, (list, tuple)) and wide_meta and isinstance(wide_meta[0], str):
		return [(wide_meta[0], wide_meta[1])] if len(wide_meta) >= 2 else []
	out = []
	for w in wide_meta:
		if isinstance(w, (list, tuple)) and len(w) >= 2:
			out.append((w[0], w[1]))
	return out


def _armado_meta_header_elements(p: str, *, font: int = 10, y0: int = 10, show_party_totals: bool = False) -> list:
	"""Compressed header (screenshot-style): meta grid + cliente + pedido — no ENTREGAS title."""
	return _compact_party_doc_header_elements(
		p, font=font, y0=y0, show_party_totals=show_party_totals
	)


def _tear_off_strip_elements(
	p: str,
	*,
	y: float,
	doc_field: str = "name",
	fletero_field: str = "fletero",
	date_field: str = "posting_date",
	copies: int = 5,
	marker_id: str | None = None,
) -> list:
	"""Bottom cut-off strip: remito/pedido + fletero + fecha repeated for scissors.

	Includes a solid cut bar + "cortar" cues so the tear edge is obvious on paper.
	"""
	els = []
	# Solid cut bar (filled rect — more reliable in print than a 1px line)
	els.append(
		{
			"id": marker_id or f"{p}-tear-cutbar-v5",
			"kind": "shape",
			"x": 10,
			"y": y,
			"width": 190,
			"height": 1.2,
			"shapeType": "rect",
			"color": "#0f172a",
			"filled": True,
			"bgColor": "#0f172a",
		}
	)
	n = max(1, int(copies))
	col_w = 190 / n
	inner_w = col_w - 2
	for i in range(n):
		x = 10 + i * col_w + 1
		yy = y + 3
		els.extend(
			[
				{
					"id": f"{p}-tear{i}-doc",
					"kind": "field",
					"x": x,
					"y": yy,
					"width": inner_w,
					"height": 5,
					"fieldPath": doc_field,
					"label": "Pedido",
					"fontSize": 7,
					"bold": True,
					"align": "center",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tear{i}-fletero",
					"kind": "field",
					"x": x,
					"y": yy + 5,
					"width": inner_w,
					"height": 5,
					"fieldPath": fletero_field,
					"label": "Fletero",
					"fontSize": 7,
					"align": "center",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tear{i}-fecha",
					"kind": "field",
					"x": x,
					"y": yy + 10,
					"width": inner_w,
					"height": 5,
					"fieldPath": date_field,
					"label": "Fecha",
					"fontSize": 7,
					"align": "center",
					"textColor": "#334155",
				},
			]
		)
	return els


def _compact_commercial_a4_elements(
	*,
	id_prefix: str,
	party_label: str,
	party_field: str,
	doc_badge_label: str,
	meta_rows: list,
	columns: list,
	footer_kind: str = "remito",
	disclaimer: str | None = None,
	address_field: str = "customer_address",
	items_id_suffix: str = "v1",
	layout: str = "classic",
	doc_badge_field: str = "name",
	wide_meta: tuple | None = None,
	show_cond_iva: bool = False,
):
	"""Armado-style A4: compact header + multi-column line items + footer.

	``layout="classic"`` — totals/firma in the page footer (original starters).
	``layout="tearoff"`` — totals in the client box + cut-line stub strip (variants).
	"""
	p = id_prefix
	font = 11
	use_tear = layout == "tearoff" and footer_kind in ("remito", "invoice")
	wide_n = len(_normalize_wide_metas(wide_meta))
	# Extra mm per full-width Pedido/Remito row under the badge.
	extra = 5 * wide_n
	# Base header fits 3 meta rows beside wide refs, or 4 without them.
	base_meta = 3 if wide_n else 4
	extra += 5 * max(0, len(meta_rows or []) - base_meta)
	header_h = (48 if use_tear else 40) + extra
	table_y = header_h + (6 if disclaimer else 3)
	table_w = 190
	# Pin remito footer / tear strips near the bottom of A4 (297mm).
	page_h, margin_b = 297, 8
	strip_h = 20
	classic_foot_h = 22
	if use_tear:
		footer_y = page_h - margin_b - strip_h
		items_h = max(40, footer_y - table_y - 3)
	elif footer_kind == "remito":
		footer_y = page_h - margin_b - classic_foot_h
		items_h = max(40, footer_y - table_y - 3)
	else:
		footer_y = None
		items_h = (165 if not disclaimer else 160) - extra

	elements = _compact_party_doc_header_elements(
		p,
		party_label=party_label,
		party_field=party_field,
		address_field=address_field,
		doc_badge_label=doc_badge_label,
		doc_badge_field=doc_badge_field,
		meta_rows=meta_rows,
		wide_meta=wide_meta,
		font=font,
		show_party_totals=use_tear,
		show_cond_iva=show_cond_iva,
	)
	if disclaimer:
		elements.append(
			{
				"id": f"{p}-disclaimer",
				"kind": "text",
				"x": 10,
				"y": header_h - 1,
				"width": 190,
				"height": 5,
				"staticText": disclaimer,
				"fontSize": 7,
				"bold": True,
				"align": "center",
				"textColor": "#334155",
			}
		)
	elements.append(
		{
			"id": f"{p}-items-{items_id_suffix}",
			"kind": "line-items",
			"x": 10,
			"y": table_y,
			"width": table_w,
			"height": items_h,
			"childTableFieldname": "items",
			"headerBg": "#64748b",
			"headerColor": "#ffffff",
			"columns": columns,
		}
	)
	if footer_y is None:
		footer_y = table_y + items_h + 4
	if use_tear:
		elements.extend(
			_tear_off_strip_elements(
				p,
				y=footer_y,
				doc_field="name",
				fletero_field="fletero",
				date_field="posting_date",
				copies=5,
				marker_id=f"{p}-tear-cutbar-v6",
			)
		)
	elif footer_kind == "remito":
		elements.extend(
			[
				{
					"id": f"{p}-tw-label",
					"kind": "text",
					"x": 10,
					"y": footer_y,
					"width": 28,
					"height": 6,
					"staticText": "Peso tot:",
					"fontSize": 10,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tw",
					"kind": "field",
					"x": 38,
					"y": footer_y,
					"width": 28,
					"height": 6,
					"fieldPath": "total_weight",
					"label": "Peso total",
					"fontSize": 11,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-imp-label",
					"kind": "text",
					"x": 70,
					"y": footer_y,
					"width": 36,
					"height": 6,
					"staticText": "Importe tot:",
					"fontSize": 10,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-imp",
					"kind": "field",
					"x": 106,
					"y": footer_y,
					"width": 40,
					"height": 6,
					"fieldPath": "grand_total",
					"label": "Importe total",
					"fontSize": 11,
					"bold": True,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-label",
					"kind": "text",
					"x": 10,
					"y": footer_y + 10,
					"width": 100,
					"height": 6,
					"staticText": "Recibi Conforme (Firma y Aclaración):",
					"fontSize": 9,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-line",
					"kind": "shape",
					"x": 110,
					"y": footer_y + 14,
					"width": 90,
					"height": 1,
					"shapeType": "line",
					"color": "#0f172a",
				},
			]
		)
	elif footer_kind == "invoice":
		elements.extend(
			[
				{
					"id": f"{p}-total-label",
					"kind": "text",
					"x": 120,
					"y": footer_y,
					"width": 36,
					"height": 6,
					"staticText": "TOTAL",
					"fontSize": 11,
					"bold": True,
					"align": "right",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-total",
					"kind": "field",
					"x": 158,
					"y": footer_y,
					"width": 42,
					"height": 8,
					"fieldPath": "grand_total",
					"label": "Total",
					"fontSize": 13,
					"bold": True,
					"align": "right",
					"textColor": "#0f172a",
				},
			]
		)
	else:
		elements.extend(
			[
				{
					"id": f"{p}-tq-label",
					"kind": "text",
					"x": 120,
					"y": footer_y,
					"width": 36,
					"height": 6,
					"staticText": "Total Qty",
					"fontSize": 10,
					"bold": True,
					"align": "right",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tq",
					"kind": "field",
					"x": 158,
					"y": footer_y,
					"width": 42,
					"height": 8,
					"fieldPath": "total_qty",
					"label": "Total Qty",
					"fontSize": 12,
					"bold": True,
					"align": "right",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-label",
					"kind": "text",
					"x": 10,
					"y": footer_y,
					"width": 90,
					"height": 6,
					"staticText": "Recibido por / Firma:",
					"fontSize": 9,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-line",
					"kind": "shape",
					"x": 10,
					"y": footer_y + 12,
					"width": 90,
					"height": 1,
					"shapeType": "line",
					"color": "#0f172a",
				},
			]
		)
	return elements


def _dn_remito_a4_elements(id_prefix: str = "starter-dnrem", *, layout: str = "classic"):
	"""Delivery Note remito — compact Armado header + shipped qty/importe columns.

	Badge shows MAT (Delivery Trip); empty when the remito is not on a trip.
	Pedido and Remito each get a full-width row (long DN names wrap otherwise).
	"""
	return _compact_commercial_a4_elements(
		id_prefix=id_prefix,
		party_label="CLIENTE:",
		party_field="customer_name",
		doc_badge_label="MAT:",
		doc_badge_field="mat_ref",
		wide_meta=[("Pedido:", "pedido_ref"), ("Remito:", "name")],
		meta_rows=[
			("Fecha:", "posting_date", "Horario:", "horario"),
			("Vend:", "vendedor", "Zona:", "zona"),
			("Almacen:", "set_warehouse", "Fletero:", "fletero"),
			("Cajas:", "cajas", "", ""),
		],
		columns=[
			{"fieldPath": "code_display", "label": "Codigo", "width": 30},
			{"fieldPath": "item_name", "label": "Detalle", "width": 72},
			{"fieldPath": "qty_display", "label": "Cantidad", "width": 18},
			{"fieldPath": "uom", "label": "Uni", "width": 12},
			{"fieldPath": "weight", "label": "Peso", "width": 16},
			{"fieldPath": "amount", "label": "Importe", "width": 22},
		],
		footer_kind="remito",
		items_id_suffix="v5",
		layout=layout,
	)


def _pr_remito_a4_elements(id_prefix: str = "starter-prrem", *, disclaimer: str | None = None):
	"""Purchase Receipt — compact header (supplier) + received qty columns."""
	return _compact_commercial_a4_elements(
		id_prefix=id_prefix,
		party_label="PROVEEDOR:",
		party_field="supplier_name",
		address_field="address_display",
		doc_badge_label="Remito:",
		meta_rows=[
			("Fecha:", "posting_date", "PO:", "pedido_ref"),
			("Almacen:", "set_warehouse", "CUIT:", "tax_id"),
			("Vend:", "vendedor", "Zona:", "zona"),
			("Horario:", "horario", "", ""),
		],
		columns=[
			{"fieldPath": "code_display", "label": "Codigo", "width": 28},
			{"fieldPath": "item_name", "label": "Detalle", "width": 72},
			{"fieldPath": "qty_display", "label": "Cantidad", "width": 20},
			{"fieldPath": "uom", "label": "Uni", "width": 10},
			{"fieldPath": "warehouse", "label": "Destino", "width": 24},
			{"fieldPath": "amount", "label": "Importe", "width": 18},
		],
		footer_kind="receipt",
		disclaimer=disclaimer,
		items_id_suffix="v3",
	)


def _en_sales_invoice_commercial_a4_elements(id_prefix: str = "starter-sien"):
	"""English A4 Sales Invoice matching the commercial paper form.

	Layout (top → bottom), dense vertical pitch (~4 mm rows) + larger type:
	- Title / Pedido / date (top-right)
	- Customer box: Customer, Address (no Cond. IVA / Tax status — not a factura)
	- Line table: Code, Description, Units, Quantity, UOM, Price, Disc., Total
	- Observations + totals near page bottom (no signature block)
	"""
	p = id_prefix
	# Tall items band pushes Observaciones / Totals toward the bottom of A4.
	y_title, y_nro, y_fecha = 5, 10, 14
	y_cli_box, h_cli_box = 19, 10
	y_cli, y_addr = 20, 24.5
	y_items = 32
	h_obs_box = 22
	h_tot_box = 16
	# Leave ~8mm under footer boxes on 297mm canvas.
	y_foot = 297 - 8 - h_obs_box  # 267
	h_items = y_foot - y_items - 2  # ~229
	y_obs_title = y_foot + 1
	y_vend, y_zona, y_hor, y_ped = y_foot + 5.5, y_foot + 9.5, y_foot + 13.5, y_foot + 17.5
	y_sub, y_tot = y_foot + 2, y_foot + 8.5
	return [
		# ── Header (top-right) ──────────────────────────────────────────
		{
			"id": f"{p}-title",
			"kind": "text",
			"x": 90,
			"y": y_title,
			"width": 105,
			"height": 5,
			"staticText": "SALES INVOICE",
			"fontSize": 14,
			"bold": True,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-nro-label",
			"kind": "text",
			"x": 114,
			"y": y_nro,
			"width": 32,
			"height": 4,
			"staticText": "Pedido:",
			"fontSize": 11,
			"bold": True,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-nro",
			"kind": "field",
			"x": 146,
			"y": y_nro,
			"width": 49,
			"height": 4,
			"fieldPath": "doc_no",
			"label": "Pedido",
			"fontSize": 11,
			"bold": True,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-fecha-label",
			"kind": "text",
			"x": 114,
			"y": y_fecha,
			"width": 32,
			"height": 4,
			"staticText": "Date:",
			"fontSize": 11,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-fecha",
			"kind": "field",
			"x": 146,
			"y": y_fecha,
			"width": 49,
			"height": 4,
			"fieldPath": "posting_date",
			"label": "Date",
			"fontSize": 11,
			"align": "right",
			"textColor": "#0f172a",
		},
		# ── Customer box ────────────────────────────────────────────────
		{
			"id": f"{p}-cli-box",
			"kind": "shape",
			"x": 12,
			"y": y_cli_box,
			"width": 186,
			"height": h_cli_box,
			"shapeType": "rect",
			"color": "#334155",
			"filled": False,
		},
		{
			"id": f"{p}-cli-label",
			"kind": "text",
			"x": 14,
			"y": y_cli,
			"width": 26,
			"height": 4,
			"staticText": "Customer:",
			"fontSize": 11,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-cli",
			"kind": "field",
			"x": 40,
			"y": y_cli,
			"width": 154,
			"height": 4,
			"fieldPath": "customer_name",
			"label": "Customer",
			"fontSize": 12,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-addr-label",
			"kind": "text",
			"x": 14,
			"y": y_addr,
			"width": 26,
			"height": 4,
			"staticText": "Address:",
			"fontSize": 11,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-addr",
			"kind": "field",
			"x": 40,
			"y": y_addr,
			"width": 154,
			"height": 4,
			"fieldPath": "customer_address",
			"label": "Address",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		# ── Line items (photo columns) ──────────────────────────────────
		{
			"id": f"{p}-items-v5",
			"kind": "line-items",
			"x": 12,
			"y": y_items,
			"width": 186,
			"height": h_items,
			"childTableFieldname": "items",
			"headerBg": "#64748b",
			"headerColor": "#ffffff",
			"columns": [
				{"fieldPath": "item_code", "label": "Code", "width": 18},
				{"fieldPath": "item_name", "label": "Description", "width": 68},
				{"fieldPath": "stock_qty", "label": "Units", "width": 12},
				{"fieldPath": "qty", "label": "Quantity", "width": 14},
				{"fieldPath": "uom", "label": "UOM", "width": 10},
				{"fieldPath": "rate", "label": "Price", "width": 16},
				{"fieldPath": "discount_percentage", "label": "Disc.", "width": 10},
				{"fieldPath": "amount", "label": "Total", "width": 16},
			],
		},
		# ── Observations (bottom-left) ──────────────────────────────────
		{
			"id": f"{p}-obs-box",
			"kind": "shape",
			"x": 12,
			"y": y_foot,
			"width": 100,
			"height": h_obs_box,
			"shapeType": "rect",
			"color": "#334155",
			"filled": False,
		},
		{
			"id": f"{p}-obs-title",
			"kind": "text",
			"x": 14,
			"y": y_obs_title,
			"width": 40,
			"height": 4,
			"staticText": "Observations",
			"fontSize": 10,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-vend-label",
			"kind": "text",
			"x": 14,
			"y": y_vend,
			"width": 26,
			"height": 3.8,
			"staticText": "Salesperson:",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-vend",
			"kind": "field",
			"x": 40,
			"y": y_vend,
			"width": 68,
			"height": 3.8,
			"fieldPath": "vendedor",
			"label": "Salesperson",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-zona-label",
			"kind": "text",
			"x": 14,
			"y": y_zona,
			"width": 26,
			"height": 3.8,
			"staticText": "Zone:",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-zona",
			"kind": "field",
			"x": 40,
			"y": y_zona,
			"width": 68,
			"height": 3.8,
			"fieldPath": "zona",
			"label": "Zone",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-hor-label",
			"kind": "text",
			"x": 14,
			"y": y_hor,
			"width": 26,
			"height": 3.8,
			"staticText": "Schedule:",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-hor",
			"kind": "field",
			"x": 40,
			"y": y_hor,
			"width": 68,
			"height": 3.8,
			"fieldPath": "horario",
			"label": "Schedule",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-ped-label",
			"kind": "text",
			"x": 14,
			"y": y_ped,
			"width": 26,
			"height": 3.8,
			"staticText": "Order:",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-ped",
			"kind": "field",
			"x": 40,
			"y": y_ped,
			"width": 68,
			"height": 3.8,
			"fieldPath": "pedido_ref",
			"label": "Order",
			"fontSize": 10,
			"align": "left",
			"textColor": "#0f172a",
		},
		# ── Totals (bottom-right, shaded) ───────────────────────────────
		{
			"id": f"{p}-tot-box",
			"kind": "shape",
			"x": 120,
			"y": y_foot,
			"width": 78,
			"height": h_tot_box,
			"shapeType": "rect",
			"color": "#cbd5e1",
			"filled": True,
			"bgColor": "#e2e8f0",
		},
		{
			"id": f"{p}-sub-label",
			"kind": "text",
			"x": 124,
			"y": y_sub,
			"width": 30,
			"height": 5,
			"staticText": "Subtotal",
			"fontSize": 11,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-sub",
			"kind": "field",
			"x": 154,
			"y": y_sub,
			"width": 40,
			"height": 5,
			"fieldPath": "net_total",
			"label": "Subtotal",
			"fontSize": 11,
			"align": "right",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-total-label",
			"kind": "text",
			"x": 124,
			"y": y_tot,
			"width": 30,
			"height": 5.5,
			"staticText": "TOTAL $",
			"fontSize": 13,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-total",
			"kind": "field",
			"x": 154,
			"y": y_tot,
			"width": 40,
			"height": 5.5,
			"fieldPath": "grand_total",
			"label": "TOTAL",
			"fontSize": 14,
			"bold": True,
			"align": "right",
			"textColor": "#0f172a",
		},
	]


def _en_sales_invoice_with_weights_a4_elements(id_prefix: str = "starter-sienw"):
	"""English non-fiscal Sales Invoice with Unid / Peso / UM (Uni|Kil).

	Photo form columns: Description, Units, Weight, UM, Price, Total.
	No Disc. column (empty numerals) and no Cond. IVA / Tax status
	(this is not a factura).
	Peso shows measured kg or '-' when the line is not sold by weight.
	UM is always 3 letters (Uni / Kil) — never NOS.

	Header title is only the non-fiscal line (no "SALES INVOICE" /
	"FACTURA DE VENTA" above it) — matches AR commercial paper.
	"""
	import copy

	elements = copy.deepcopy(_en_sales_invoice_commercial_a4_elements(id_prefix=id_prefix))
	# Replace commercial "SALES INVOICE" with the sole non-fiscal title.
	for el in elements:
		if not isinstance(el, dict):
			continue
		if el.get("id") == f"{id_prefix}-title":
			# Black invoice: no "not valid as invoice" banner in any language.
			el["staticText"] = ""
			el["fontSize"] = 13
			el["textColor"] = "#0f172a"
			break

	for el in elements:
		if not isinstance(el, dict) or el.get("kind") != "line-items":
			continue
		# v7: drop empty Disc. column; Detalle ~half the row via relative weights.
		el["id"] = f"{id_prefix}-items-v7"
		# Relative weights (renderer → %): Detalle gets ~half the row.
		el["columns"] = [
			{"fieldPath": "item_name", "label": "Description", "width": 90},
			{"fieldPath": "units_qty", "label": "Units", "width": 12},
			{"fieldPath": "peso_display", "label": "Weight", "width": 14},
			{"fieldPath": "um_display", "label": "UM", "width": 10},
			{"fieldPath": "rate", "label": "Price", "width": 16},
			{"fieldPath": "amount", "label": "Total", "width": 18},
		]
		break
	return elements


def _si_compact_a4_elements(
	id_prefix: str = "starter-sicomp",
	*,
	disclaimer: str | None = None,
	layout: str = "classic",
):
	"""Sales Invoice / non-fiscal compact — Armado header + money columns."""
	# Non-fiscal SI: never print Cond. IVA (Factura A/B/C keeps it).
	meta = [
		("Fecha:", "posting_date", "Pedido:", "pedido_ref"),
		("Vend:", "vendedor", "Zona:", "zona"),
		("CUIT:", "tax_id", "Fletero:", "fletero"),
		("Pago:", "mode_of_payment", "Horario:", "horario"),
	]
	return _compact_commercial_a4_elements(
		id_prefix=id_prefix,
		party_label="CLIENTE:",
		party_field="customer_name",
		doc_badge_label="Doc:",
		meta_rows=meta,
		columns=[
			{"fieldPath": "code_display", "label": "Codigo", "width": 26},
			{"fieldPath": "item_name", "label": "Detalle", "width": 70},
			{"fieldPath": "qty_display", "label": "Cant.", "width": 16},
			{"fieldPath": "rate", "label": "Precio", "width": 18},
			{"fieldPath": "discount_percentage", "label": "Desc%", "width": 12},
			{"fieldPath": "amount", "label": "Importe", "width": 20},
		],
		footer_kind="invoice",
		disclaimer=disclaimer,
		layout=layout,
		items_id_suffix="v2",
	)


def _ar_entregas_checklist_a4_elements(
	*,
	id_prefix: str,
	with_location: bool = False,
	with_map: bool = False,
	mode: str = "almacen",
	layout: str = "classic",
):
	"""A4 armado layouts.

	mode=peso_indefinido — Código, Descripción, Cantidad, Peso medido + ARMADO Uni/Cantidad.
	mode=almacen — warehouse/location focused + ARMADO confirmation columns.
	PEDIDO + ARMADO share one line-items table so row heights stay aligned.
	Compressed header; larger type; no ENTREGAS title block.

	``layout="tearoff"`` — totals in client box + cut-line stub strip (variant starters).
	"""
	p = id_prefix
	font = 12
	# Leave top strip for scannable EAN (left) so it does not cover Pedido meta.
	barcode_h = 16
	header_y0 = 3 + barcode_h + 3  # 22
	use_tear = layout == "tearoff"
	header_h = header_y0 + (42 if use_tear else 34)
	table_y = header_h + 4

	if mode == "peso_indefinido":
		# Single table: pedido cols + armado confirm cols (shared row height).
		cols = [
			{"fieldPath": "code_display", "label": "Codigo", "width": 28},
			{"fieldPath": "item_name", "label": "Detalle", "width": 64},
			{"fieldPath": "qty_display", "label": "Cantidad", "width": 18},
			{"fieldPath": "actual_weight", "label": "Peso medido", "width": 18, "fillIn": True},
			{"fieldPath": "confirm_uni", "label": "Uni", "width": 12, "fillIn": True},
			{"fieldPath": "confirm_qty", "label": "Cantidad", "width": 16, "fillIn": True},
		]
		table_w = 168
		# PEDIDO: Codigo+Detalle+Cantidad; ARMADO: Peso medido + confirm cols
		pedido_label_w = 112
		armado_label_x = 10 + 112
		armado_label_w = 56
	else:
		cols = [
			{"fieldPath": "code_display", "label": "Codigo", "width": 24},
			{"fieldPath": "item_name", "label": "Detalle", "width": 58},
			{"fieldPath": "qty", "label": "Cant.", "width": 12},
			{"fieldPath": "warehouse", "label": "Desde", "width": 20},
		]
		if with_location:
			cols.append({"fieldPath": "location", "label": "Ubic.", "width": 16})
		cols.append({"fieldPath": "barcode", "label": "Barras", "width": 18})
		cols.extend(
			[
				{"fieldPath": "confirm_uni", "label": "Uni", "width": 14, "fillIn": True},
				{"fieldPath": "confirm_qty", "label": "Cantidad", "width": 20, "fillIn": True},
			]
		)
		table_w = 176 if with_location else 160
		pedido_label_w = table_w - 34
		armado_label_x = 10 + pedido_label_w
		armado_label_w = 34

	page_h, margin_b, strip_h = 297, 8, 20
	if use_tear:
		# Pin cut strips near page bottom; stretch items into the free band.
		footer_pin = page_h - margin_b - strip_h
		map_h = 40 if with_map else 0
		items_h = max(40, footer_pin - table_y - (map_h + 8 if with_map else 3))
	else:
		items_h = 95 if with_map else 175

	elements = _armado_meta_header_elements(
		p, font=font, y0=header_y0, show_party_totals=use_tear
	)
	# Scannable armado EAN-13 (prefix 290…) — top-left so Pedido meta stays readable
	elements.append(
		{
			"id": f"{p}-order-ean13-left",
			"kind": "barcode",
			"x": 10,
			"y": 3,
			"width": 55,
			"height": barcode_h,
			"fieldPath": "order_ean13",
			"barcodeFormat": "EAN13",
			"displayValue": True,
		}
	)
	# PEDIDO / ARMADO section labels over the shared table column groups
	elements.append(
		{
			"id": f"{p}-sec-ped",
			"kind": "text",
			"x": 10,
			"y": table_y - 5,
			"width": pedido_label_w,
			"height": 5,
			"staticText": "PEDIDO",
			"fontSize": 9,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		}
	)
	elements.append(
		{
			"id": f"{p}-sec-arm",
			"kind": "text",
			"x": armado_label_x,
			"y": table_y - 5,
			"width": armado_label_w,
			"height": 5,
			"staticText": "ARMADO",
			"fontSize": 9,
			"bold": True,
			"align": "center",
			"textColor": "#0f172a",
		}
	)
	elements.append(
		{
			"id": f"{p}-items-v7",
			"kind": "line-items",
			"x": 10,
			"y": table_y,
			"width": table_w,
			"height": items_h,
			"childTableFieldname": "items",
			"headerBg": "#64748b",
			"headerColor": "#ffffff",
			"columns": cols,
		}
	)

	footer_y = table_y + items_h + (4 if use_tear else 6)
	if with_map:
		map_h = 40 if use_tear else 45
		elements.append(
			{
				"id": f"{p}-map",
				"kind": "warehouse-map",
				"x": 10,
				"y": footer_y,
				"width": 190,
				"height": map_h,
				"fieldPath": "_map",
			}
		)
		footer_y += map_h + (4 if use_tear else 5)

	if use_tear:
		footer_y = page_h - margin_b - strip_h
		elements.extend(
			_tear_off_strip_elements(
				p,
				y=footer_y,
				doc_field="name",
				fletero_field="fletero",
				date_field="posting_date",
				copies=5,
				marker_id=f"{p}-tear-cutbar-v7",
			)
		)
	else:
		elements.extend(
			[
				{
					"id": f"{p}-tw-label",
					"kind": "text",
					"x": 10,
					"y": footer_y,
					"width": 28,
					"height": 6,
					"staticText": "Peso tot:",
					"fontSize": 10,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-tw",
					"kind": "field",
					"x": 38,
					"y": footer_y,
					"width": 36,
					"height": 6,
					"fieldPath": "total_weight",
					"label": "Peso total",
					"fontSize": 11,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-label",
					"kind": "text",
					"x": 110,
					"y": footer_y,
					"width": 90,
					"height": 6,
					"staticText": "Recibi Conforme (Firma y Aclaración):",
					"fontSize": 9,
					"align": "left",
					"textColor": "#0f172a",
				},
				{
					"id": f"{p}-firma-line",
					"kind": "shape",
					"x": 110,
					"y": footer_y + 12,
					"width": 90,
					"height": 1,
					"shapeType": "line",
					"color": "#0f172a",
				},
			]
		)
	return elements




def _ar_factura_abc_a4_elements(
	*,
	letter: str = "A",
	cod: str = "01",
	id_prefix: str = "starter-fa",
	show_alic: bool = True,
):
	"""AFIP-style Factura A/B/C A4 matching commercial paper (letter box + CAE footer).

	``letter`` is A/B/C; ``cod`` is the AFIP tipo (01 / 06 / 11). Factura A shows
	% Alic.; B/C keep the same chrome with a simpler line table.
	"""
	p = id_prefix
	letter_u = cstr(letter or "A").strip().upper()[:1] or "A"
	cod_u = cstr(cod or "01").strip().zfill(2)[-2:]
	cols = [
		{"fieldPath": "item_code", "label": "Código", "width": 22},
		{"fieldPath": "item_name", "label": "Descripción", "width": 58 if show_alic else 70},
		{"fieldPath": "qty", "label": "Cantidad", "width": 18},
	]
	if show_alic:
		cols.append({"fieldPath": "tax_rate", "label": "% Alic", "width": 14})
	cols.extend(
		[
			{"fieldPath": "discount_percentage", "label": "% Desc", "width": 14},
			{"fieldPath": "discount_amount", "label": "Desc", "width": 16},
			{"fieldPath": "rate", "label": "Precio unitario", "width": 24},
			{"fieldPath": "amount", "label": "Precio total", "width": 24},
		]
	)
	y_items, y_obs, y_cae = 88, 228, 262
	h_items = y_obs - y_items - 2
	els = [
		# Logo placeholder
		{
			"id": f"{p}-logo",
			"kind": "shape",
			"x": 10,
			"y": 6,
			"width": 42,
			"height": 22,
			"shapeType": "rect",
			"color": "#e5e7eb",
			"filled": True,
		},
		{
			"id": f"{p}-logo-hint",
			"kind": "text",
			"x": 10,
			"y": 14,
			"width": 42,
			"height": 6,
			"staticText": "LOGO",
			"fontSize": 9,
			"align": "center",
			"textColor": "#9ca3af",
		},
		# Comprobante electrónico + letter box
		{
			"id": f"{p}-elec",
			"kind": "text",
			"x": 78,
			"y": 4,
			"width": 54,
			"height": 4,
			"staticText": "Comprobante electrónico",
			"fontSize": 7,
			"align": "center",
			"textColor": "#374151",
		},
		{
			"id": f"{p}-letter-box",
			"kind": "shape",
			"x": 90,
			"y": 9,
			"width": 30,
			"height": 22,
			"shapeType": "rect",
			"color": "#111827",
			"filled": False,
		},
		{
			"id": f"{p}-letter",
			"kind": "text",
			"x": 90,
			"y": 10,
			"width": 30,
			"height": 14,
			"staticText": letter_u,
			"fontSize": 28,
			"bold": True,
			"align": "center",
			"textColor": "#111827",
		},
		{
			"id": f"{p}-cod",
			"kind": "text",
			"x": 90,
			"y": 24,
			"width": 30,
			"height": 5,
			"staticText": f"Cod. {cod_u}",
			"fontSize": 8,
			"bold": True,
			"align": "center",
			"textColor": "#111827",
		},
		{
			"id": f"{p}-original",
			"kind": "text",
			"x": 78,
			"y": 32,
			"width": 54,
			"height": 4,
			"staticText": "ORIGINAL",
			"fontSize": 8,
			"bold": True,
			"align": "center",
			"textColor": "#111827",
		},
		# Title + meta (right)
		{
			"id": f"{p}-title",
			"kind": "text",
			"x": 140,
			"y": 6,
			"width": 60,
			"height": 8,
			"staticText": "FACTURA",
			"fontSize": 18,
			"bold": True,
			"align": "left",
			"textColor": "#111827",
		},
		{
			"id": f"{p}-fecha-l",
			"kind": "text",
			"x": 140,
			"y": 16,
			"width": 18,
			"height": 4,
			"staticText": "Fecha:",
			"fontSize": 8,
			"align": "left",
		},
		{
			"id": f"{p}-fecha",
			"kind": "field",
			"x": 158,
			"y": 16,
			"width": 42,
			"height": 4,
			"fieldPath": "posting_date",
			"label": "Fecha",
			"fontSize": 8,
			"align": "left",
		},
		{
			"id": f"{p}-nro",
			"kind": "field",
			"x": 140,
			"y": 21,
			"width": 60,
			"height": 5,
			"fieldPath": "name",
			"label": "N°",
			"fontSize": 10,
			"bold": True,
			"align": "left",
		},
		{
			"id": f"{p}-facturado-l",
			"kind": "text",
			"x": 140,
			"y": 27,
			"width": 22,
			"height": 4,
			"staticText": "Facturado:",
			"fontSize": 8,
			"align": "left",
		},
		{
			"id": f"{p}-facturado",
			"kind": "field",
			"x": 162,
			"y": 27,
			"width": 38,
			"height": 4,
			"fieldPath": "owner",
			"label": "Facturado",
			"fontSize": 8,
			"align": "left",
		},
		{
			"id": f"{p}-vend-l",
			"kind": "text",
			"x": 140,
			"y": 32,
			"width": 22,
			"height": 4,
			"staticText": "Vendedor:",
			"fontSize": 8,
			"align": "left",
		},
		{
			"id": f"{p}-vend",
			"kind": "field",
			"x": 162,
			"y": 32,
			"width": 38,
			"height": 4,
			"fieldPath": "vendedor",
			"label": "Vendedor",
			"fontSize": 8,
			"align": "left",
		},
		# Seller band
		{
			"id": f"{p}-seller-box",
			"kind": "shape",
			"x": 10,
			"y": 38,
			"width": 190,
			"height": 16,
			"shapeType": "rect",
			"color": "#111827",
			"filled": False,
		},
		{
			"id": f"{p}-company",
			"kind": "field",
			"x": 12,
			"y": 39,
			"width": 186,
			"height": 5,
			"fieldPath": "company",
			"label": "Empresa",
			"fontSize": 10,
			"bold": True,
			"align": "left",
		},
		{
			"id": f"{p}-company-addr",
			"kind": "field",
			"x": 12,
			"y": 45,
			"width": 186,
			"height": 7,
			"fieldPath": "company_address",
			"label": "Domicilio fiscal",
			"fontSize": 8,
			"align": "left",
		},
		# Cliente box
		{
			"id": f"{p}-cli-box",
			"kind": "shape",
			"x": 10,
			"y": 56,
			"width": 190,
			"height": 28,
			"shapeType": "rect",
			"color": "#111827",
			"filled": False,
		},
		{
			"id": f"{p}-cli-l",
			"kind": "text",
			"x": 12,
			"y": 58,
			"width": 22,
			"height": 4,
			"staticText": "Cliente:",
			"fontSize": 8,
			"bold": True,
		},
		{
			"id": f"{p}-cli",
			"kind": "field",
			"x": 34,
			"y": 58,
			"width": 90,
			"height": 4,
			"fieldPath": "customer_name",
			"label": "Cliente",
			"fontSize": 9,
			"bold": True,
		},
		{
			"id": f"{p}-dom-l",
			"kind": "text",
			"x": 12,
			"y": 64,
			"width": 22,
			"height": 4,
			"staticText": "Domicilio:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-dom",
			"kind": "field",
			"x": 34,
			"y": 64,
			"width": 90,
			"height": 4,
			"fieldPath": "customer_address",
			"label": "Domicilio",
			"fontSize": 8,
		},
		{
			"id": f"{p}-iva-l",
			"kind": "text",
			"x": 12,
			"y": 70,
			"width": 22,
			"height": 4,
			"staticText": "IVA:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-iva",
			"kind": "field",
			"x": 34,
			"y": 70,
			"width": 90,
			"height": 4,
			"fieldPath": "tax_category",
			"label": "IVA",
			"fontSize": 8,
		},
		{
			"id": f"{p}-cuit-l",
			"kind": "text",
			"x": 12,
			"y": 76,
			"width": 22,
			"height": 4,
			"staticText": "CUIT:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-cuit",
			"kind": "field",
			"x": 34,
			"y": 76,
			"width": 90,
			"height": 4,
			"fieldPath": "tax_id",
			"label": "CUIT",
			"fontSize": 8,
		},
		{
			"id": f"{p}-cond-l",
			"kind": "text",
			"x": 128,
			"y": 58,
			"width": 28,
			"height": 4,
			"staticText": "Cond. Venta:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-cond",
			"kind": "field",
			"x": 156,
			"y": 58,
			"width": 42,
			"height": 4,
			"fieldPath": "payment_terms_template",
			"label": "Cond. Venta",
			"fontSize": 8,
		},
		{
			"id": f"{p}-pedido-l",
			"kind": "text",
			"x": 128,
			"y": 70,
			"width": 28,
			"height": 4,
			"staticText": "Pedido:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-pedido",
			"kind": "field",
			"x": 156,
			"y": 70,
			"width": 42,
			"height": 4,
			"fieldPath": "pedido_ref",
			"label": "Pedido",
			"fontSize": 8,
		},
		# Items
		{
			"id": f"{p}-items-v2",
			"kind": "line-items",
			"x": 10,
			"y": y_items,
			"width": 190,
			"height": h_items,
			"childTableFieldname": "items",
			"headerBg": "#e5e7eb",
			"headerColor": "#111827",
			"fontSize": 8,
			"columns": cols,
		},
		# Observaciones + totals
		{
			"id": f"{p}-obs-box",
			"kind": "shape",
			"x": 10,
			"y": y_obs,
			"width": 110,
			"height": 30,
			"shapeType": "rect",
			"color": "#111827",
			"filled": False,
		},
		{
			"id": f"{p}-obs-l",
			"kind": "text",
			"x": 12,
			"y": y_obs + 1,
			"width": 30,
			"height": 4,
			"staticText": "Observ:",
			"fontSize": 8,
			"bold": True,
		},
		{
			"id": f"{p}-obs",
			"kind": "field",
			"x": 12,
			"y": y_obs + 6,
			"width": 106,
			"height": 12,
			"fieldPath": "remarks",
			"label": "Observ",
			"fontSize": 8,
		},
		{
			"id": f"{p}-son",
			"kind": "field",
			"x": 12,
			"y": y_obs + 22,
			"width": 106,
			"height": 5,
			"fieldPath": "in_words",
			"label": "Son Pesos",
			"fontSize": 8,
			"bold": True,
		},
		{
			"id": f"{p}-tot-box",
			"kind": "shape",
			"x": 122,
			"y": y_obs,
			"width": 78,
			"height": 30,
			"shapeType": "rect",
			"color": "#111827",
			"filled": False,
		},
		{
			"id": f"{p}-neto-l",
			"kind": "text",
			"x": 124,
			"y": y_obs + 2,
			"width": 30,
			"height": 4,
			"staticText": "Neto:",
			"fontSize": 8,
		},
		{
			"id": f"{p}-neto",
			"kind": "field",
			"x": 154,
			"y": y_obs + 2,
			"width": 44,
			"height": 4,
			"fieldPath": "net_total",
			"label": "Neto",
			"fontSize": 8,
			"align": "right",
		},
		{
			"id": f"{p}-total-l",
			"kind": "text",
			"x": 124,
			"y": y_obs + 20,
			"width": 30,
			"height": 6,
			"staticText": "Total:",
			"fontSize": 11,
			"bold": True,
		},
		{
			"id": f"{p}-total",
			"kind": "field",
			"x": 154,
			"y": y_obs + 20,
			"width": 44,
			"height": 6,
			"fieldPath": "grand_total",
			"label": "Total",
			"fontSize": 11,
			"bold": True,
			"align": "right",
		},
		# CAE footer
		{
			"id": f"{p}-afip",
			"kind": "text",
			"x": 10,
			"y": y_cae,
			"width": 70,
			"height": 4,
			"staticText": "Comprobante Autorizado",
			"fontSize": 8,
			"bold": True,
			"textColor": "#1d4ed8",
		},
		{
			"id": f"{p}-barcode",
			"kind": "barcode",
			"x": 10,
			"y": y_cae + 6,
			"width": 90,
			"height": 16,
			"fieldPath": "cae",
			"barcodeType": "code128",
		},
		{
			"id": f"{p}-cae-l",
			"kind": "text",
			"x": 120,
			"y": y_cae + 4,
			"width": 28,
			"height": 4,
			"staticText": "Nro. CAE:",
			"fontSize": 8,
			"bold": True,
		},
		{
			"id": f"{p}-cae",
			"kind": "field",
			"x": 148,
			"y": y_cae + 4,
			"width": 52,
			"height": 4,
			"fieldPath": "cae",
			"label": "CAE",
			"fontSize": 9,
			"bold": True,
		},
		{
			"id": f"{p}-cae-vto-l",
			"kind": "text",
			"x": 120,
			"y": y_cae + 12,
			"width": 28,
			"height": 4,
			"staticText": "Vto. CAE:",
			"fontSize": 8,
			"bold": True,
		},
		{
			"id": f"{p}-cae-vto",
			"kind": "field",
			"x": 148,
			"y": y_cae + 12,
			"width": 52,
			"height": 4,
			"fieldPath": "cae_vto",
			 "label": "Vto CAE",
			"fontSize": 9,
		},
		# Version marker for ensure_starter resync
		{
			"id": f"{p}-marker-v2",
			"kind": "shape",
			"x": 0,
			"y": 0,
			"width": 0.1,
			"height": 0.1,
			"shapeType": "rect",
			"color": "transparent",
			"filled": False,
		},
	]
	return els


def _ar_armado_weigh_codes_a4_elements(id_prefix: str = "starter-awcode"):
	"""A4 sheet of pack-then-weigh codes (QR + SKU) so pickers scan after packing."""
	p = id_prefix
	return [
		{
			"id": f"{p}-title",
			"kind": "text",
			"x": 10,
			"y": 8,
			"width": 190,
			"height": 7,
			"staticText": "Códigos de peso",
			"fontSize": 14,
			"bold": True,
			"align": "left",
			"textColor": "#0f172a",
		},
		{
			"id": f"{p}-ped-l",
			"kind": "text",
			"x": 10,
			"y": 16,
			"width": 22,
			"height": 5,
			"staticText": "Pedido:",
			"fontSize": 11,
			"bold": True,
		},
		{
			"id": f"{p}-ped",
			"kind": "field",
			"x": 32,
			"y": 16,
			"width": 80,
			"height": 5,
			"fieldPath": "name",
			"label": "Pedido",
			"fontSize": 11,
			"bold": True,
		},
		{
			"id": f"{p}-cli",
			"kind": "field",
			"x": 114,
			"y": 16,
			"width": 86,
			"height": 5,
			"fieldPath": "customer_name",
			"label": "Cliente",
			"fontSize": 11,
		},
		{
			"id": f"{p}-items-v1",
			"kind": "line-items",
			"x": 10,
			"y": 24,
			"width": 190,
			"height": 260,
			"childTableFieldname": "items",
			"headerBg": "#64748b",
			"headerColor": "#ffffff",
			"fontSize": 10,
			"columns": [
				{"fieldPath": "line_weigh_code", "label": "QR", "width": 28, "cellKind": "qrcode"},
				{"fieldPath": "item_code", "label": "Código", "width": 28},
				{"fieldPath": "item_name", "label": "Detalle", "width": 90},
				{"fieldPath": "qty_display", "label": "Cant.", "width": 22},
			],
		},
	]


# Classic paper-form column sets (páginas 1–3 from client photos).
_CLASSIC_SISTEMA_COLUMNS = [
	{"fieldPath": "item_code", "label": "Código", "width": 22},
	{"fieldPath": "item_name", "label": "Descripción", "width": 58},
	{"fieldPath": "uom", "label": "Unidades", "width": 18},
	{"fieldPath": "qty", "label": "Cantidad", "width": 18},
	{"fieldPath": "rate", "label": "Precio Unit", "width": 22},
	{"fieldPath": "discount_percentage", "label": "Bonificación", "width": 22},
	{"fieldPath": "amount", "label": "Importe", "width": 26},
]
_CLASSIC_FACTURA_KGU_COLUMNS = [
	{"fieldPath": "item_code", "label": "Código", "width": 18},
	{"fieldPath": "item_name", "label": "Descripción", "width": 48},
	{"fieldPath": "uom", "label": "Unidades", "width": 16},
	{"fieldPath": "qty", "label": "Cantidad", "width": 14},
	{"fieldPath": "precio_kg", "label": "Precio Kg.", "width": 20},
	{"fieldPath": "precio_u", "label": "Precio U.", "width": 20},
	{"fieldPath": "discount_percentage", "label": "Descuento", "width": 18},
	{"fieldPath": "amount", "label": "Importe", "width": 22},
]
_CLASSIC_REMITO_COLUMNS = [
	{"fieldPath": "item_code", "label": "Código", "width": 28},
	{"fieldPath": "item_name", "label": "Descripción", "width": 90},
	{"fieldPath": "uom", "label": "Unidades", "width": 28},
	{"fieldPath": "qty", "label": "Cantidad", "width": 28},
]


_STARTER_TEMPLATES = [
	# ── Classic paper forms (páginas 1–4) — additive; do not replace older starters ─
	{
		"template_name": "Classic · Documento sistema (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v2: denser header/footer + larger type
		"resync_if_missing_id": "starter-clssis-noiva-v5",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_documento_no_valido_a4_elements(
			party_label="Cliente",
			party_field="customer_name",
			id_prefix="starter-clssis",
			columns=_CLASSIC_SISTEMA_COLUMNS,
			title="",
			items_id="starter-clssis-items-v3",
		)
		+ [
			{
				"id": "starter-clssis-noiva-v5",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	{
		"template_name": "Classic · Factura Kg/U (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v2: denser header/footer + larger type
		"resync_if_missing_id": "starter-clsfac-noiva-v5",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_documento_no_valido_a4_elements(
			party_label="Cliente",
			party_field="customer_name",
			id_prefix="starter-clsfac",
			columns=_CLASSIC_FACTURA_KGU_COLUMNS,
			title="",
			items_id="starter-clsfac-items-v3",
		)
		+ [
			{
				"id": "starter-clsfac-noiva-v5",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	{
		"template_name": "Classic · Remito (A4)",
		"source_doctype": "Delivery Note",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v2: denser header/footer + larger type
		"resync_if_missing_id": "starter-clsrem-noiva-v5",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_documento_no_valido_a4_elements(
			party_label="Cliente",
			party_field="customer_name",
			id_prefix="starter-clsrem",
			columns=_CLASSIC_REMITO_COLUMNS,
			show_money_totals=False,
			items_id="starter-clsrem-items-v3",
		)
		+ [
			{
				"id": "starter-clsrem-noiva-v5",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	{
		"template_name": "Classic · Entregas / Armado (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v2: denser header/footer + larger type
		"resync_if_missing_id": "starter-clsent-items-v3",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _classic_entregas_armado_a4_elements(id_prefix="starter-clsent"),
	},
	# ── Sales Invoice · AFIP Factura A / B / C (letter-box commercial A4) ─
	{
		"template_name": "Factura A (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-fa-a-marker-v2",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_factura_abc_a4_elements(
			letter="A", cod="01", id_prefix="starter-fa-a", show_alic=True
		),
	},
	{
		"template_name": "Factura B (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-fa-b-marker-v2",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_factura_abc_a4_elements(
			letter="B", cod="06", id_prefix="starter-fa-b", show_alic=False
		),
	},
	{
		"template_name": "Factura C (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-fa-c-marker-v2",
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_factura_abc_a4_elements(
			letter="C", cod="11", id_prefix="starter-fa-c", show_alic=False
		),
	},
	# ── Sales Invoice · AR commercial A4 (gifted core, compact Armado header) ─
	{
		"template_name": "Documento no válido como factura (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v6: 50/50 CLIENTE|Pedido header (Cargado datetime).
		"resync_if_missing_id": "starter-siad-noiva-v8",
		"margin_mm": [8, 8, 8, 8],
		"elements": _si_compact_a4_elements(
			id_prefix="starter-siad",
			layout="classic",
		)
		+ [
			{
				"id": "starter-siad-noiva-v8",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# Variant: totals in client box + cut-line stub strip (does not replace classic).
	{
		"template_name": "Documento no válido como factura · tira (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-siadtear-noiva-v9",
		"margin_mm": [8, 8, 8, 8],
		"elements": _si_compact_a4_elements(
			id_prefix="starter-siadtear",
			layout="tearoff",
		)
		+ [
			{
				"id": "starter-siadtear-noiva-v9",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# ── Sales Invoice · English commercial A4 (photo form; locales on request) ─
	{
		"template_name": "Sales Invoice (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v6: no Tax status / Tax ID (not a factura); Pedido instead of empty No.
		"resync_if_missing_id": "starter-sien-noiva-v6",
		# English first — do not auto-clone ES/CH until explicitly approved.
		"skip_locale_expand": True,
		"margin_mm": [8, 8, 8, 8],
		"elements": _en_sales_invoice_commercial_a4_elements(id_prefix="starter-sien")
		+ [
			{
				"id": "starter-sien-noiva-v6",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# ── Sales Invoice · non-fiscal with Unid/Peso/UM (EN + ES + CH) ────
	{
		"template_name": "Invoice (no valid.) with weights",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v8: no Cond. IVA / Tax status; no Disc. column; Pedido instead of empty No.
		"resync_if_missing_id": "starter-sienw-noiva-v8",
		# Official locale names (seeded via gift_core / ensure_starter).
		"locale_names": {
			"es": "Factura No valid. Con pesos",
			"zh": "CH - Invoice (no valid.) with weights",
		},
		"margin_mm": [8, 8, 8, 8],
		"elements": _en_sales_invoice_with_weights_a4_elements(id_prefix="starter-sienw")
		+ [
			{
				"id": "starter-sienw-noiva-v8",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# ── Sales Invoice ──────────────────────────────────────────────────
	{
		"template_name": "Standard Invoice (A4)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "A4",
		"is_default": True,
		"resync": True,
		"resync_if_missing_id": "starter-inv-items-v3",
		"margin_mm": [15, 15, 15, 15],
		"elements": [
			{"id": "starter-inv-title", "kind": "text", "x": 15, "y": 15, "width": 110, "height": 12, "staticText": "INVOICE", "fontSize": 20, "bold": True, "align": "left"},
			{"id": "starter-inv-number-label", "kind": "text", "x": 140, "y": 15, "width": 55, "height": 6, "staticText": "Invoice #", "fontSize": 8, "align": "right"},
			{"id": "starter-inv-number", "kind": "field", "x": 140, "y": 21, "width": 55, "height": 8, "fieldPath": "name", "label": "Invoice #", "fontSize": 11, "bold": True, "align": "right"},
			{"id": "starter-inv-date-label", "kind": "text", "x": 140, "y": 31, "width": 55, "height": 6, "staticText": "Date", "fontSize": 8, "align": "right"},
			{"id": "starter-inv-date", "kind": "field", "x": 140, "y": 37, "width": 55, "height": 8, "fieldPath": "posting_date", "label": "Date", "fontSize": 10, "align": "right"},
			{"id": "starter-inv-bill-to-label", "kind": "text", "x": 15, "y": 32, "width": 90, "height": 6, "staticText": "Bill To", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-inv-customer", "kind": "field", "x": 15, "y": 38, "width": 100, "height": 8, "fieldPath": "customer_name", "label": "Customer", "fontSize": 11, "align": "left"},
			{
				"id": "starter-inv-items-v3",
				"kind": "line-items",
				"x": 15,
				"y": 60,
				"width": 180,
				"height": 90,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_code", "label": "Item", "width": 22},
					{"fieldPath": "item_name", "label": "Description", "width": 64},
					{"fieldPath": "qty", "label": "Qty", "width": 12},
					{"fieldPath": "weight", "label": "Weight", "width": 14},
					{"fieldPath": "rate", "label": "Rate", "width": 16},
					{"fieldPath": "amount", "label": "Amount", "width": 18},
				],
			},
			{"id": "starter-inv-total-label", "kind": "text", "x": 130, "y": 155, "width": 30, "height": 8, "staticText": "Total", "fontSize": 10, "bold": True, "align": "right"},
			{"id": "starter-inv-total", "kind": "field", "x": 160, "y": 155, "width": 35, "height": 10, "fieldPath": "grand_total", "label": "Total", "fontSize": 13, "bold": True, "align": "right"},
		],
	},
	# ── Sales Invoice · Thermal (POS cobro tickets) ─────────────────────
	{
		"template_name": "POS Ticket (80mm)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "Thermal 80mm",
		"is_default": True,
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-pos80-title", "kind": "text", "x": 4, "y": 4, "width": 72, "height": 8, "staticText": "RECIBO DE VENTA", "fontSize": 12, "bold": True, "align": "center"},
			{"id": "starter-pos80-nro-label", "kind": "text", "x": 4, "y": 14, "width": 20, "height": 5, "staticText": "N°", "fontSize": 7, "align": "left"},
			{"id": "starter-pos80-nro", "kind": "field", "x": 24, "y": 14, "width": 52, "height": 5, "fieldPath": "name", "label": "Receipt", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-pos80-date", "kind": "field", "x": 4, "y": 21, "width": 72, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 8, "align": "left"},
			{"id": "starter-pos80-mode", "kind": "field", "x": 4, "y": 28, "width": 72, "height": 5, "fieldPath": "custom_sale_mode", "label": "Mode", "fontSize": 8, "align": "left"},
			{"id": "starter-pos80-pay", "kind": "field", "x": 4, "y": 35, "width": 72, "height": 5, "fieldPath": "custom_payment_method", "label": "Payment", "fontSize": 8, "align": "left"},
			{
				"id": "starter-pos80-items",
				"kind": "line-items",
				"x": 4,
				"y": 43,
				"width": 72,
				"height": 55,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_name", "label": "Item", "width": 40},
					{"fieldPath": "qty", "label": "Cant", "width": 10},
					{"fieldPath": "weight", "label": "Peso", "width": 12},
					{"fieldPath": "amount", "label": "Monto", "width": 16},
				],
			},
			{"id": "starter-pos80-total-label", "kind": "text", "x": 4, "y": 102, "width": 28, "height": 7, "staticText": "TOTAL", "fontSize": 10, "bold": True, "align": "left"},
			{"id": "starter-pos80-total", "kind": "field", "x": 32, "y": 102, "width": 44, "height": 8, "fieldPath": "grand_total", "label": "Total", "fontSize": 12, "bold": True, "align": "right"},
		],
	},
	{
		"template_name": "POS Ticket (58mm)",
		"source_doctype": "Sales Invoice",
		"paper_kind": "Thermal 58mm",
		"is_default": True,
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{"id": "starter-pos58-title", "kind": "text", "x": 3, "y": 3, "width": 52, "height": 7, "staticText": "RECIBO", "fontSize": 11, "bold": True, "align": "center"},
			{"id": "starter-pos58-nro", "kind": "field", "x": 3, "y": 12, "width": 52, "height": 5, "fieldPath": "name", "label": "Receipt", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-pos58-date", "kind": "field", "x": 3, "y": 18, "width": 52, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 7, "align": "left"},
			{
				"id": "starter-pos58-items",
				"kind": "line-items",
				"x": 3,
				"y": 26,
				"width": 52,
				"height": 50,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_name", "label": "Item", "width": 34},
					{"fieldPath": "qty", "label": "Cant", "width": 8},
					{"fieldPath": "amount", "label": "$", "width": 12},
				],
			},
			{"id": "starter-pos58-total-label", "kind": "text", "x": 3, "y": 80, "width": 20, "height": 6, "staticText": "TOTAL", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-pos58-total", "kind": "field", "x": 23, "y": 80, "width": 32, "height": 7, "fieldPath": "grand_total", "label": "Total", "fontSize": 11, "bold": True, "align": "right"},
		],
	},
	# ── Item · A4 (2) ──────────────────────────────────────────────────
	{
		"template_name": "Product Catalog (A4)",
		"source_doctype": "Item",
		"paper_kind": "A4",
		"is_default": True,
		"margin_mm": [15, 15, 15, 15],
		"elements": [
			{"id": "starter-cat-image", "kind": "image", "x": 15, "y": 15, "width": 70, "height": 70, "fieldPath": "image"},
			{"id": "starter-cat-name", "kind": "field", "x": 95, "y": 15, "width": 100, "height": 12, "fieldPath": "item_name", "label": "Product", "fontSize": 16, "bold": True, "align": "left"},
			{"id": "starter-cat-code", "kind": "field", "x": 95, "y": 29, "width": 100, "height": 8, "fieldPath": "item_code", "label": "Code", "fontSize": 10, "align": "left"},
			{"id": "starter-cat-desc", "kind": "field", "x": 95, "y": 40, "width": 100, "height": 35, "fieldPath": "description", "label": "Description", "fontSize": 9, "align": "left"},
			{"id": "starter-cat-price-label", "kind": "text", "x": 15, "y": 92, "width": 40, "height": 6, "staticText": "Price", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-cat-price", "kind": "field", "x": 15, "y": 98, "width": 60, "height": 12, "fieldPath": "standard_rate", "label": "Price", "fontSize": 16, "bold": True, "align": "left"},
			{"id": "starter-cat-barcode", "kind": "barcode", "x": 95, "y": 92, "width": 65, "height": 20, "fieldPath": "item_code"},
		],
	},
	{
		"template_name": "Item Spec Sheet (A4)",
		"source_doctype": "Item",
		"paper_kind": "A4",
		"margin_mm": [15, 15, 15, 15],
		"elements": [
			{"id": "starter-ispec-title", "kind": "text", "x": 15, "y": 15, "width": 120, "height": 10, "staticText": "ITEM SPECIFICATION", "fontSize": 16, "bold": True, "align": "left"},
			{"id": "starter-ispec-code-label", "kind": "text", "x": 140, "y": 15, "width": 55, "height": 6, "staticText": "Item Code", "fontSize": 8, "align": "right"},
			{"id": "starter-ispec-code", "kind": "field", "x": 140, "y": 21, "width": 55, "height": 8, "fieldPath": "item_code", "label": "Code", "fontSize": 12, "bold": True, "align": "right"},
			{"id": "starter-ispec-name", "kind": "field", "x": 15, "y": 40, "width": 180, "height": 12, "fieldPath": "item_name", "label": "Name", "fontSize": 18, "bold": True, "align": "left"},
			{"id": "starter-ispec-desc", "kind": "field", "x": 15, "y": 56, "width": 180, "height": 40, "fieldPath": "description", "label": "Description", "fontSize": 10, "align": "left"},
			{"id": "starter-ispec-uom-label", "kind": "text", "x": 15, "y": 105, "width": 40, "height": 6, "staticText": "UOM", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-ispec-uom", "kind": "field", "x": 15, "y": 111, "width": 50, "height": 8, "fieldPath": "stock_uom", "label": "UOM", "fontSize": 11, "align": "left"},
			{"id": "starter-ispec-price-label", "kind": "text", "x": 80, "y": 105, "width": 40, "height": 6, "staticText": "Standard Rate", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-ispec-price", "kind": "field", "x": 80, "y": 111, "width": 50, "height": 8, "fieldPath": "standard_rate", "label": "Price", "fontSize": 11, "align": "left"},
			{"id": "starter-ispec-qr", "kind": "qrcode", "x": 155, "y": 100, "width": 40, "height": 40, "fieldPath": "item_code"},
			{"id": "starter-ispec-barcode", "kind": "barcode", "x": 15, "y": 130, "width": 120, "height": 25, "fieldPath": "item_code"},
		],
	},
	# ── Item · Thermal 58mm (2) ────────────────────────────────────────
	{
		"template_name": "Item Price Tag (58mm)",
		"source_doctype": "Item",
		"paper_kind": "Thermal 58mm",
		"is_default": True,
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{"id": "starter-i58a-name", "kind": "field", "x": 3, "y": 3, "width": 52, "height": 10, "fieldPath": "item_name", "label": "Name", "fontSize": 10, "bold": True, "align": "center"},
			{"id": "starter-i58a-code", "kind": "field", "x": 3, "y": 14, "width": 52, "height": 6, "fieldPath": "item_code", "label": "Code", "fontSize": 8, "align": "center"},
			{"id": "starter-i58a-price", "kind": "field", "x": 3, "y": 22, "width": 52, "height": 12, "fieldPath": "standard_rate", "label": "Price", "fontSize": 16, "bold": True, "align": "center"},
			{"id": "starter-i58a-barcode", "kind": "barcode", "x": 5, "y": 36, "width": 48, "height": 18, "fieldPath": "item_code"},
		],
	},
	{
		"template_name": "Item Shelf Label (58mm)",
		"source_doctype": "Item",
		"paper_kind": "Thermal 58mm",
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{"id": "starter-i58b-code", "kind": "field", "x": 3, "y": 3, "width": 52, "height": 7, "fieldPath": "item_code", "label": "Code", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-i58b-name", "kind": "field", "x": 3, "y": 11, "width": 34, "height": 16, "fieldPath": "item_name", "label": "Name", "fontSize": 9, "align": "left"},
			{"id": "starter-i58b-qr", "kind": "qrcode", "x": 38, "y": 11, "width": 17, "height": 17, "fieldPath": "item_code"},
			{"id": "starter-i58b-uom-label", "kind": "text", "x": 3, "y": 30, "width": 20, "height": 5, "staticText": "UOM", "fontSize": 7, "align": "left"},
			{"id": "starter-i58b-uom", "kind": "field", "x": 22, "y": 30, "width": 30, "height": 5, "fieldPath": "stock_uom", "label": "UOM", "fontSize": 8, "align": "left"},
			{"id": "starter-i58b-barcode", "kind": "barcode", "x": 5, "y": 38, "width": 48, "height": 16, "fieldPath": "item_code"},
		],
	},
	# ── Item · Thermal 80mm (2) ────────────────────────────────────────
	{
		"template_name": "Item Price Tag (80mm)",
		"source_doctype": "Item",
		"paper_kind": "Thermal 80mm",
		"is_default": True,
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-i80a-name", "kind": "field", "x": 4, "y": 4, "width": 72, "height": 10, "fieldPath": "item_name", "label": "Name", "fontSize": 12, "bold": True, "align": "center"},
			{"id": "starter-i80a-code", "kind": "field", "x": 4, "y": 15, "width": 72, "height": 7, "fieldPath": "item_code", "label": "Code", "fontSize": 9, "align": "center"},
			{"id": "starter-i80a-price", "kind": "field", "x": 4, "y": 24, "width": 72, "height": 14, "fieldPath": "standard_rate", "label": "Price", "fontSize": 18, "bold": True, "align": "center"},
			{"id": "starter-i80a-barcode", "kind": "barcode", "x": 8, "y": 40, "width": 64, "height": 20, "fieldPath": "item_code"},
		],
	},
	{
		"template_name": "Item Product Card (80mm)",
		"source_doctype": "Item",
		"paper_kind": "Thermal 80mm",
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-i80b-image", "kind": "image", "x": 4, "y": 4, "width": 28, "height": 28, "fieldPath": "image"},
			{"id": "starter-i80b-name", "kind": "field", "x": 34, "y": 4, "width": 42, "height": 12, "fieldPath": "item_name", "label": "Name", "fontSize": 10, "bold": True, "align": "left"},
			{"id": "starter-i80b-code", "kind": "field", "x": 34, "y": 17, "width": 42, "height": 6, "fieldPath": "item_code", "label": "Code", "fontSize": 8, "align": "left"},
			{"id": "starter-i80b-price", "kind": "field", "x": 34, "y": 24, "width": 42, "height": 8, "fieldPath": "standard_rate", "label": "Price", "fontSize": 12, "bold": True, "align": "left"},
			{"id": "starter-i80b-barcode", "kind": "barcode", "x": 8, "y": 36, "width": 64, "height": 18, "fieldPath": "item_code"},
			{"id": "starter-i80b-qr", "kind": "qrcode", "x": 58, "y": 56, "width": 18, "height": 18, "fieldPath": "item_code"},
		],
	},
	# ── Purchase Receipt · A4 (compact Armado-style; retire tall checklist) ─
	{
		"template_name": "Documento no válido como factura — Remito (A4)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-prad-items-v3",
		"margin_mm": [8, 8, 8, 8],
		"elements": _pr_remito_a4_elements(
			id_prefix="starter-prad",
			disclaimer="DOCUMENTO NO VALIDO COMO FACTURA",
		),
	},
	{
		"template_name": "Remito de compra (A4)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "A4",
		"is_default": True,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-prrem-items-v3",
		"margin_mm": [8, 8, 8, 8],
		"elements": _pr_remito_a4_elements(id_prefix="starter-prrem"),
	},
	# Legacy name kept for sites that already defaulted to Goods Receipt — same compact layout.
	{
		"template_name": "Goods Receipt (A4)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "A4",
		"is_default": False,
		"resync": True,
		"resync_if_missing_id": "starter-pra4a-items-v3",
		"margin_mm": [8, 8, 8, 8],
		"elements": _pr_remito_a4_elements(id_prefix="starter-pra4a"),
	},
	# ── Purchase Receipt · Thermal 58mm (2) ────────────────────────────
	{
		"template_name": "PR Compact Ticket (58mm)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "Thermal 58mm",
		"is_default": True,
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{"id": "starter-pr58a-title", "kind": "text", "x": 3, "y": 3, "width": 52, "height": 7, "staticText": "GOODS IN", "fontSize": 11, "bold": True, "align": "center"},
			{"id": "starter-pr58a-num", "kind": "field", "x": 3, "y": 11, "width": 52, "height": 6, "fieldPath": "name", "label": "Receipt #", "fontSize": 8, "bold": True, "align": "center"},
			{"id": "starter-pr58a-date", "kind": "field", "x": 3, "y": 18, "width": 52, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 7, "align": "center"},
			{"id": "starter-pr58a-sup", "kind": "field", "x": 3, "y": 25, "width": 52, "height": 8, "fieldPath": "supplier_name", "label": "Supplier", "fontSize": 8, "align": "left"},
			{
				"id": "starter-pr58a-items",
				"kind": "line-items",
				"x": 3,
				"y": 36,
				"width": 52,
				"height": 50,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_code", "label": "Item", "width": 34},
					{"fieldPath": "qty", "label": "Qty", "width": 18},
				],
			},
			{"id": "starter-pr58a-qty-label", "kind": "text", "x": 3, "y": 90, "width": 28, "height": 5, "staticText": "Total Qty", "fontSize": 7, "bold": True, "align": "left"},
			{"id": "starter-pr58a-qty", "kind": "field", "x": 30, "y": 90, "width": 25, "height": 5, "fieldPath": "total_qty", "label": "Qty", "fontSize": 8, "bold": True, "align": "right"},
			{"id": "starter-pr58a-barcode", "kind": "barcode", "x": 5, "y": 98, "width": 48, "height": 14, "fieldPath": "name"},
		],
	},
	{
		"template_name": "PR Receiving Stub (58mm)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "Thermal 58mm",
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{"id": "starter-pr58b-title", "kind": "text", "x": 3, "y": 3, "width": 52, "height": 6, "staticText": "RECEIVING", "fontSize": 10, "bold": True, "align": "left"},
			{"id": "starter-pr58b-num", "kind": "field", "x": 3, "y": 10, "width": 34, "height": 6, "fieldPath": "name", "label": "Receipt #", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-pr58b-qr", "kind": "qrcode", "x": 38, "y": 10, "width": 17, "height": 17, "fieldPath": "name"},
			{"id": "starter-pr58b-date", "kind": "field", "x": 3, "y": 18, "width": 34, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 7, "align": "left"},
			{"id": "starter-pr58b-sup", "kind": "field", "x": 3, "y": 30, "width": 52, "height": 8, "fieldPath": "supplier_name", "label": "Supplier", "fontSize": 8, "align": "left"},
			{"id": "starter-pr58b-wh", "kind": "field", "x": 3, "y": 40, "width": 52, "height": 6, "fieldPath": "set_warehouse", "label": "Warehouse", "fontSize": 7, "align": "left"},
			{"id": "starter-pr58b-qty-label", "kind": "text", "x": 3, "y": 50, "width": 28, "height": 5, "staticText": "Total Qty", "fontSize": 7, "align": "left"},
			{"id": "starter-pr58b-qty", "kind": "field", "x": 30, "y": 50, "width": 25, "height": 5, "fieldPath": "total_qty", "label": "Qty", "fontSize": 9, "bold": True, "align": "right"},
		],
	},
	# ── Purchase Receipt · Thermal 80mm (2) ────────────────────────────
	{
		"template_name": "PR Receiving Ticket (80mm)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "Thermal 80mm",
		"is_default": True,
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-pr80a-title", "kind": "text", "x": 4, "y": 4, "width": 72, "height": 8, "staticText": "PURCHASE RECEIPT", "fontSize": 11, "bold": True, "align": "center"},
			{"id": "starter-pr80a-num", "kind": "field", "x": 4, "y": 13, "width": 72, "height": 7, "fieldPath": "name", "label": "Receipt #", "fontSize": 10, "bold": True, "align": "center"},
			{"id": "starter-pr80a-date", "kind": "field", "x": 4, "y": 21, "width": 72, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 8, "align": "center"},
			{"id": "starter-pr80a-sup-label", "kind": "text", "x": 4, "y": 29, "width": 72, "height": 5, "staticText": "Supplier", "fontSize": 7, "bold": True, "align": "left"},
			{"id": "starter-pr80a-sup", "kind": "field", "x": 4, "y": 34, "width": 72, "height": 7, "fieldPath": "supplier_name", "label": "Supplier", "fontSize": 9, "align": "left"},
			{
				"id": "starter-pr80a-items",
				"kind": "line-items",
				"x": 4,
				"y": 44,
				"width": 72,
				"height": 55,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_code", "label": "Item", "width": 36},
					{"fieldPath": "qty", "label": "Qty", "width": 18},
					{"fieldPath": "uom", "label": "UOM", "width": 18},
				],
			},
			{"id": "starter-pr80a-qty-label", "kind": "text", "x": 4, "y": 104, "width": 36, "height": 6, "staticText": "Total Qty", "fontSize": 8, "bold": True, "align": "left"},
			{"id": "starter-pr80a-qty", "kind": "field", "x": 40, "y": 104, "width": 36, "height": 6, "fieldPath": "total_qty", "label": "Qty", "fontSize": 10, "bold": True, "align": "right"},
			{"id": "starter-pr80a-barcode", "kind": "barcode", "x": 8, "y": 114, "width": 64, "height": 16, "fieldPath": "name"},
		],
	},
	{
		"template_name": "PR Warehouse Stub (80mm)",
		"source_doctype": "Purchase Receipt",
		"paper_kind": "Thermal 80mm",
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-pr80b-title", "kind": "text", "x": 4, "y": 4, "width": 50, "height": 7, "staticText": "WAREHOUSE IN", "fontSize": 11, "bold": True, "align": "left"},
			{"id": "starter-pr80b-qr", "kind": "qrcode", "x": 56, "y": 4, "width": 20, "height": 20, "fieldPath": "name"},
			{"id": "starter-pr80b-num", "kind": "field", "x": 4, "y": 13, "width": 50, "height": 6, "fieldPath": "name", "label": "Receipt #", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-pr80b-date", "kind": "field", "x": 4, "y": 20, "width": 50, "height": 5, "fieldPath": "posting_date", "label": "Date", "fontSize": 8, "align": "left"},
			{"id": "starter-pr80b-wh-label", "kind": "text", "x": 4, "y": 28, "width": 72, "height": 5, "staticText": "Put-away warehouse", "fontSize": 7, "bold": True, "align": "left"},
			{"id": "starter-pr80b-wh", "kind": "field", "x": 4, "y": 33, "width": 72, "height": 7, "fieldPath": "set_warehouse", "label": "Warehouse", "fontSize": 9, "align": "left"},
			{"id": "starter-pr80b-sup", "kind": "field", "x": 4, "y": 42, "width": 72, "height": 7, "fieldPath": "supplier_name", "label": "Supplier", "fontSize": 8, "align": "left"},
			{"id": "starter-pr80b-qty-label", "kind": "text", "x": 4, "y": 52, "width": 36, "height": 6, "staticText": "Total Qty", "fontSize": 8, "align": "left"},
			{"id": "starter-pr80b-qty", "kind": "field", "x": 40, "y": 52, "width": 36, "height": 6, "fieldPath": "total_qty", "label": "Qty", "fontSize": 11, "bold": True, "align": "right"},
			{"id": "starter-pr80b-barcode", "kind": "barcode", "x": 8, "y": 62, "width": 64, "height": 16, "fieldPath": "name"},
		],
	},
	# ── Catalog Header (retail / ABIN-style banner) ─────────────────────
	{
		"template_name": "Default Catalog Header",
		"source_doctype": "Catalog Header",
		"paper_kind": "A4",
		"is_default": True,
		"resync": True,
		# Full A4 width (210mm) so export scales edge-to-edge without empty side gutters.
		"resync_if_missing_id": "starter-hdr-a4-fullwidth",
		"canvas_width_mm": 210,
		"canvas_height_mm": 46,
		"canvas_background_color": "",
		"margin_mm": [0, 0, 0, 0],
		"elements": [
			{
				"id": "starter-hdr-a4-fullwidth",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			},
			{
				"id": "starter-hdr-logo-circle",
				"kind": "shape",
				"x": 6,
				"y": 4,
				"width": 24,
				"height": 24,
				"shapeType": "rect",
				"color": "#9f1d1d",
				"filled": True,
				"bgColor": "#9f1d1d",
				"borderRadius": 999,
			},
			{
				"id": "starter-hdr-logo",
				"kind": "image",
				"x": 7,
				"y": 6,
				"width": 22,
				"height": 20,
				"fieldPath": "logo",
				"staticSrc": "/brand/abin-logo.png",
			},
			{"id": "starter-hdr-eyebrow", "kind": "field", "x": 36, "y": 4, "width": 100, "height": 5, "fieldPath": "eyebrow", "label": "Eyebrow", "fontSize": 7, "bold": True, "align": "left", "textColor": "#6b7280"},
			{"id": "starter-hdr-heading-lg", "kind": "field", "x": 36, "y": 10, "width": 108, "height": 18, "fieldPath": "heading", "label": "Heading", "fontSize": 36, "bold": True, "align": "left", "textColor": "#111827"},
			{"id": "starter-hdr-deadline-pill", "kind": "shape", "x": 150, "y": 4, "width": 54, "height": 7, "shapeType": "rect", "color": "#9f1d1d", "filled": True, "bgColor": "#9f1d1d", "borderRadius": 8},
			{"id": "starter-hdr-deadline", "kind": "field", "x": 150, "y": 4.5, "width": 54, "height": 6, "fieldPath": "deadline_label", "label": "Deadline", "fontSize": 7, "bold": True, "align": "center", "textColor": "#ffffff"},
			{"id": "starter-hdr-date", "kind": "field", "x": 148, "y": 13, "width": 56, "height": 5, "fieldPath": "export_date", "label": "Date", "fontSize": 7, "bold": True, "align": "right", "textColor": "#6b7280"},
			{"id": "starter-hdr-count", "kind": "field", "x": 148, "y": 19, "width": 56, "height": 5, "fieldPath": "product_count", "label": "Count", "fontSize": 7, "bold": True, "align": "right", "textColor": "#6b7280"},
			{"id": "starter-hdr-rule", "kind": "shape", "x": 0, "y": 38, "width": 210, "height": 2.2, "shapeType": "rect", "color": "#9f1d1d", "filled": True, "bgColor": "#9f1d1d"},
		],
	},
	# ── Staff Cred. (ID card, Labels-style) ────────────────────────────
	{
		"template_name": "Default Staff Cred.",
		"source_doctype": "Staff Cred.",
		"paper_kind": "A4",
		"is_default": True,
		"canvas_width_mm": 86,
		"canvas_height_mm": 54,
		"margin_mm": [0, 0, 0, 0],
		"elements": [
			{"id": "starter-sc-header", "kind": "shape", "x": 0, "y": 0, "width": 86, "height": 12, "shapeType": "rect", "color": "#1d4ed8", "filled": True, "bgColor": "#1d4ed8"},
			{"id": "starter-sc-org", "kind": "field", "x": 3, "y": 2, "width": 80, "height": 8, "fieldPath": "org_name", "label": "Organization", "fontSize": 10, "bold": True, "align": "center"},
			{"id": "starter-sc-photo", "kind": "image", "x": 3, "y": 14, "width": 22, "height": 26, "fieldPath": "image"},
			{"id": "starter-sc-name", "kind": "field", "x": 28, "y": 14, "width": 55, "height": 8, "fieldPath": "employee_name", "label": "Employee Name", "fontSize": 11, "bold": True, "align": "left"},
			{"id": "starter-sc-role", "kind": "field", "x": 28, "y": 22, "width": 55, "height": 6, "fieldPath": "designation", "label": "Designation", "fontSize": 8, "align": "left"},
			{"id": "starter-sc-id-label", "kind": "text", "x": 28, "y": 29, "width": 12, "height": 5, "staticText": "ID:", "fontSize": 7, "bold": True, "align": "left"},
			{"id": "starter-sc-id", "kind": "field", "x": 40, "y": 29, "width": 43, "height": 5, "fieldPath": "employee_id", "label": "Employee ID", "fontSize": 7, "align": "left"},
			{"id": "starter-sc-join-label", "kind": "text", "x": 28, "y": 34, "width": 14, "height": 5, "staticText": "Joined:", "fontSize": 7, "bold": True, "align": "left"},
			{"id": "starter-sc-join", "kind": "field", "x": 42, "y": 34, "width": 41, "height": 5, "fieldPath": "date_of_joining", "label": "Date of Joining", "fontSize": 7, "align": "left"},
			{"id": "starter-sc-barcode", "kind": "barcode", "x": 3, "y": 42, "width": 80, "height": 10, "fieldPath": "barcode"},
		],
	},
	# ── Menu · carta simple (restaurant; Empresa → Módulos → Diseñador de menú) ──
	{
		"template_name": "Carta simple (A4)",
		"source_doctype": "Menu",
		"paper_kind": "A4",
		"is_default": False,
		"skip_locale_expand": True,
		"margin_mm": [12, 12, 12, 12],
		"elements": [
			{"id": "starter-menu-company", "kind": "field", "x": 15, "y": 14, "width": 180, "height": 12, "fieldPath": "company_name", "label": "Company Name", "fontSize": 22, "bold": True, "align": "center", "textColor": "#111827"},
			{"id": "starter-menu-title", "kind": "field", "x": 15, "y": 27, "width": 180, "height": 7, "fieldPath": "title", "label": "Title", "fontSize": 11, "align": "center", "textColor": "#6b7280"},
			{"id": "starter-menu-rule", "kind": "shape", "x": 85, "y": 37, "width": 40, "height": 0.8, "shapeType": "rect", "color": "#111827", "filled": True, "bgColor": "#111827"},
			{
				"id": "starter-menu-items",
				"kind": "line-items",
				"x": 15,
				"y": 44,
				"width": 180,
				"height": 240,
				"childTableFieldname": "items",
				"fontSize": 10,
				"headerBg": "#ffffff",
				"headerColor": "#6b7280",
				"columns": [
					{"fieldPath": "group_heading", "label": "", "width": 22},
					{"fieldPath": "item_name", "label": "", "width": 50},
					{"fieldPath": "price_display", "label": "", "width": 18},
				],
			},
		],
	},
	# ── Catalog Card (retail / ABIN-style product card) ─────────────────
	{
		"template_name": "Default Catalog Card",
		"source_doctype": "Item",
		"paper_kind": "Catalog Card",
		"is_default": True,
		"resync": True,
		# Transparent canvas — no white frame slab over the catalog page background.
		"resync_if_missing_id": "starter-card-transparent-canvas",
		"canvas_width_mm": 58,
		"canvas_height_mm": 78,
		"canvas_background_color": "",
		"margin_mm": [0, 0, 0, 0],
		"elements": [
			{
				"id": "starter-card-transparent-canvas",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			},
			# Brand top accent only (no white card frame)
			{"id": "starter-card-accent", "kind": "shape", "x": 0, "y": 0, "width": 58, "height": 2.4, "shapeType": "rect", "color": "#9f1d1d", "filled": True, "bgColor": "#9f1d1d"},
			# Product image
			{"id": "starter-card-image", "kind": "image", "x": 4, "y": 5, "width": 50, "height": 36, "fieldPath": "image"},
			# Promo badge (hidden when no promo_label)
			{"id": "starter-card-promo-pill", "kind": "shape", "x": 34, "y": 5, "width": 20, "height": 8, "shapeType": "rect", "color": "#facc15", "filled": True, "bgColor": "#facc15", "borderRadius": 2, "hideWhenEmpty": "promo_label"},
			{"id": "starter-card-promo", "kind": "field", "x": 34, "y": 5.5, "width": 20, "height": 7, "fieldPath": "promo_label", "label": "Promo", "fontSize": 6, "bold": True, "align": "center", "textColor": "#9f1d1d"},
			# SKU pill
			{"id": "starter-card-sku-pill", "kind": "shape", "x": 16, "y": 43, "width": 26, "height": 5.5, "shapeType": "rect", "color": "#c4a484", "filled": True, "bgColor": "#c4a484", "borderRadius": 8},
			{"id": "starter-card-sku", "kind": "field", "x": 16, "y": 43.5, "width": 26, "height": 4.5, "fieldPath": "barcode", "label": "SKU", "fontSize": 7, "bold": True, "align": "center", "textColor": "#ffffff"},
			# Title + brand
			{"id": "starter-card-title", "kind": "field", "x": 3, "y": 50, "width": 52, "height": 9, "fieldPath": "normalized_title", "label": "Normalized Title", "fontSize": 8, "bold": True, "align": "center", "textColor": "#111827"},
			{"id": "starter-card-brand", "kind": "field", "x": 3, "y": 59, "width": 52, "height": 4, "fieldPath": "brand", "label": "Brand", "fontSize": 6, "align": "center", "textColor": "#6b7280"},
			# Price pill
			{"id": "starter-card-price-pill", "kind": "shape", "x": 12, "y": 66, "width": 34, "height": 8, "shapeType": "rect", "color": "#9f1d1d", "filled": True, "bgColor": "#9f1d1d", "borderRadius": 8},
			{"id": "starter-card-price", "kind": "field", "x": 12, "y": 67, "width": 34, "height": 6, "fieldPath": "display_price", "label": "Catalog Price", "fontSize": 11, "bold": True, "align": "center", "textColor": "#ffffff"},
		],
	},
	# ── Delivery Checklist · A4 (armado) ────────────────────────────────
	{
		"template_name": "Armado con Peso Indefinido (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": True,
		"gift": True,
		"resync": True,
		# v7: Armado/Facturado as empty hand-mark checkboxes (not SI/NO).
		"resync_if_missing_id": "starter-peso-noiva-v8",
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_entregas_checklist_a4_elements(
			id_prefix="starter-peso",
			with_location=False,
			with_map=False,
			mode="peso_indefinido",
			layout="classic",
		)
		+ [
			{
				"id": "starter-peso-noiva-v8",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	{
		"template_name": "Armado Almacen (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-alm-noiva-v8",
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_entregas_checklist_a4_elements(
			id_prefix="starter-alm",
			with_location=True,
			with_map=False,
			mode="almacen",
			layout="classic",
		)
		+ [
			{
				"id": "starter-alm-noiva-v8",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	{
		"template_name": "Armado Almacen + Mapa (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-almmap-noiva-v8",
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_entregas_checklist_a4_elements(
			id_prefix="starter-almmap",
			with_location=True,
			with_map=True,
			mode="almacen",
			layout="classic",
		)
		+ [
			{
				"id": "starter-almmap-noiva-v8",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# Variant: armado with client-box totals + cut-line stub strip.
	{
		"template_name": "Armado · tira recortable (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		# v9: empty Armado/Facturado checkboxes + tear strips near page bottom.
		"resync_if_missing_id": "starter-pesotear-noiva-v10",
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_entregas_checklist_a4_elements(
			id_prefix="starter-pesotear",
			with_location=False,
			with_map=False,
			mode="peso_indefinido",
			layout="tearoff",
		)
		+ [
			{
				"id": "starter-pesotear-noiva-v10",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# Empaque caja label — Thermal 80mm ticket (matches ArmadoBoxLabelTicket UI).
	{
		"template_name": "Armado Caja (80mm)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "Thermal 80mm",
		"is_default": True,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-armcaja-ean-v2",
		"canvas_width_mm": 80,
		"canvas_height_mm": 72,
		"margin_mm": [3, 3, 3, 3],
		"elements": [
			{
				"id": "starter-armcaja-kicker",
				"kind": "text",
				"x": 3,
				"y": 3,
				"width": 74,
				"height": 6,
				"staticText": "CAJA · ARMADO",
				"fontSize": 9,
				"bold": True,
				"align": "left",
			},
			{
				"id": "starter-armcaja-name",
				"kind": "field",
				"x": 3,
				"y": 11,
				"width": 74,
				"height": 10,
				"fieldPath": "name",
				"label": "Pedido",
				"fontSize": 14,
				"bold": True,
				"align": "left",
			},
			{
				"id": "starter-armcaja-customer",
				"kind": "field",
				"x": 3,
				"y": 22,
				"width": 74,
				"height": 8,
				"fieldPath": "customer_name",
				"label": "Cliente",
				"fontSize": 11,
				"align": "left",
			},
			{
				"id": "starter-armcaja-cajas",
				"kind": "field",
				"x": 3,
				"y": 31,
				"width": 36,
				"height": 7,
				"fieldPath": "cajas",
				"label": "Cajas",
				"fontSize": 12,
				"bold": True,
				"align": "left",
			},
			{
				"id": "starter-armcaja-ean-v2",
				"kind": "barcode",
				"x": 5,
				"y": 40,
				"width": 70,
				"height": 28,
				"fieldPath": "order_ean13",
				"barcodeFormat": "EAN13",
				"displayValue": True,
			},
		],
	},
	{
		"template_name": "Armado códigos peso (A4)",
		"source_doctype": "Delivery Checklist",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-awcode-v1",
		"margin_mm": [8, 8, 8, 8],
		"elements": _ar_armado_weigh_codes_a4_elements(id_prefix="starter-awcode")
		+ [
			{
				"id": "starter-awcode-v1",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# ── Delivery Note · A4 remito (compact Armado header) ───────────────
	{
		"template_name": "Remito (A4)",
		"source_doctype": "Delivery Note",
		"paper_kind": "A4",
		"is_default": True,
		"gift": True,
		"resync": True,
		# v12: no Cond. IVA on remito (not a factura).
		"resync_if_missing_id": "starter-dnrem-noiva-v12",
		"margin_mm": [8, 8, 8, 8],
		"elements": _dn_remito_a4_elements(id_prefix="starter-dnrem", layout="classic")
		+ [
			{
				"id": "starter-dnrem-noiva-v12",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# Variant: totals in client box + cut-line stub strip (does not replace classic).
	{
		"template_name": "Remito · tira recortable (A4)",
		"source_doctype": "Delivery Note",
		"paper_kind": "A4",
		"is_default": False,
		"gift": True,
		"resync": True,
		"resync_if_missing_id": "starter-dnremtear-noiva-v12",
		"margin_mm": [8, 8, 8, 8],
		"elements": _dn_remito_a4_elements(id_prefix="starter-dnremtear", layout="tearoff")
		+ [
			{
				"id": "starter-dnremtear-noiva-v12",
				"kind": "shape",
				"x": 0,
				"y": 0,
				"width": 0.1,
				"height": 0.1,
				"shapeType": "rect",
				"color": "transparent",
				"filled": False,
			}
		],
	},
	# ── TMS delivery tickets (Delivery Note · Thermal 80mm) ─────────────
	{
		"template_name": "Confirmación de Entrega (80mm)",
		"source_doctype": "Delivery Note",
		"paper_kind": "Thermal 80mm",
		"is_default": True,
		"resync": True,
		"resync_if_missing_id": "starter-dnconf-items-v3",
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-dnconf-title", "kind": "text", "x": 4, "y": 4, "width": 72, "height": 8, "staticText": "Confirmación de Entrega", "fontSize": 12, "bold": True, "align": "center"},
			{"id": "starter-dnconf-ref-label", "kind": "text", "x": 4, "y": 14, "width": 30, "height": 5, "staticText": "Comprobante", "fontSize": 7, "align": "left"},
			{"id": "starter-dnconf-ref", "kind": "field", "x": 4, "y": 19, "width": 72, "height": 6, "fieldPath": "name", "label": "Delivery Note", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-dnconf-customer-label", "kind": "text", "x": 4, "y": 27, "width": 30, "height": 5, "staticText": "Cliente", "fontSize": 7, "align": "left"},
			{"id": "starter-dnconf-customer", "kind": "field", "x": 4, "y": 32, "width": 72, "height": 6, "fieldPath": "customer_name", "label": "Customer", "fontSize": 9, "align": "left"},
			{"id": "starter-dnconf-date-label", "kind": "text", "x": 4, "y": 40, "width": 30, "height": 5, "staticText": "Fecha", "fontSize": 7, "align": "left"},
			{"id": "starter-dnconf-date", "kind": "field", "x": 4, "y": 45, "width": 72, "height": 6, "fieldPath": "posting_date", "label": "Date", "fontSize": 9, "align": "left"},
			{
				"id": "starter-dnconf-items-v3",
				"kind": "line-items",
				"x": 4,
				"y": 53,
				"width": 72,
				"height": 40,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_name", "label": "Item", "width": 36},
					{"fieldPath": "qty", "label": "Cant", "width": 10},
					{"fieldPath": "weight", "label": "Peso", "width": 10},
					{"fieldPath": "total_weight", "label": "P.tot", "width": 10},
					{"fieldPath": "amount", "label": "Monto", "width": 12},
				],
			},
			{"id": "starter-dnconf-tw-label", "kind": "text", "x": 4, "y": 96, "width": 30, "height": 5, "staticText": "Peso total", "fontSize": 7, "align": "left"},
			{"id": "starter-dnconf-tw", "kind": "field", "x": 34, "y": 96, "width": 42, "height": 6, "fieldPath": "total_weight", "label": "Peso total", "fontSize": 9, "align": "right"},
			{"id": "starter-dnconf-total-label", "kind": "text", "x": 4, "y": 104, "width": 30, "height": 6, "staticText": "Total", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-dnconf-total", "kind": "field", "x": 34, "y": 104, "width": 42, "height": 8, "fieldPath": "grand_total", "label": "Total", "fontSize": 11, "bold": True, "align": "right"},
			{"id": "starter-dnconf-tracking-label", "kind": "text", "x": 4, "y": 114, "width": 30, "height": 5, "staticText": "Seguimiento", "fontSize": 7, "align": "left"},
			{"id": "starter-dnconf-tracking", "kind": "field", "x": 4, "y": 119, "width": 72, "height": 6, "fieldPath": "custom_tracking_code", "label": "Tracking Code", "fontSize": 9, "align": "left"},
			{"id": "starter-dnconf-qr", "kind": "qrcode", "x": 4, "y": 127, "width": 30, "height": 30, "fieldPath": "custom_tracking_code"},
		],
	},
	{
		"template_name": "Recibo de Pago (80mm)",
		"source_doctype": "Delivery Note",
		"paper_kind": "Thermal 80mm",
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-dnpay-title", "kind": "text", "x": 4, "y": 4, "width": 72, "height": 8, "staticText": "Recibo de Pago", "fontSize": 12, "bold": True, "align": "center"},
			{"id": "starter-dnpay-ref", "kind": "field", "x": 4, "y": 15, "width": 72, "height": 6, "fieldPath": "name", "label": "Delivery Note", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-dnpay-customer", "kind": "field", "x": 4, "y": 23, "width": 72, "height": 6, "fieldPath": "customer_name", "label": "Customer", "fontSize": 9, "align": "left"},
			{"id": "starter-dnpay-date", "kind": "field", "x": 4, "y": 31, "width": 72, "height": 6, "fieldPath": "posting_date", "label": "Date", "fontSize": 9, "align": "left"},
			{"id": "starter-dnpay-tw-label", "kind": "text", "x": 4, "y": 41, "width": 30, "height": 5, "staticText": "Peso total", "fontSize": 7, "align": "left"},
			{"id": "starter-dnpay-tw", "kind": "field", "x": 34, "y": 41, "width": 42, "height": 6, "fieldPath": "total_weight", "label": "Peso total", "fontSize": 9, "align": "right"},
			{"id": "starter-dnpay-total-label", "kind": "text", "x": 4, "y": 49, "width": 30, "height": 6, "staticText": "Total", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-dnpay-total", "kind": "field", "x": 34, "y": 49, "width": 42, "height": 8, "fieldPath": "grand_total", "label": "Total", "fontSize": 11, "bold": True, "align": "right"},
		],
	},
	{
		"template_name": "Recibo de Devolución (80mm)",
		"source_doctype": "Delivery Note",
		"paper_kind": "Thermal 80mm",
		"resync": True,
		"resync_if_missing_id": "starter-dnret-items-v3",
		"margin_mm": [4, 4, 4, 4],
		"elements": [
			{"id": "starter-dnret-title", "kind": "text", "x": 4, "y": 4, "width": 72, "height": 8, "staticText": "Recibo de Devolución", "fontSize": 12, "bold": True, "align": "center"},
			{"id": "starter-dnret-ref", "kind": "field", "x": 4, "y": 15, "width": 72, "height": 6, "fieldPath": "name", "label": "Delivery Note", "fontSize": 9, "bold": True, "align": "left"},
			{"id": "starter-dnret-customer", "kind": "field", "x": 4, "y": 23, "width": 72, "height": 6, "fieldPath": "customer_name", "label": "Customer", "fontSize": 9, "align": "left"},
			{"id": "starter-dnret-date", "kind": "field", "x": 4, "y": 31, "width": 72, "height": 6, "fieldPath": "posting_date", "label": "Date", "fontSize": 9, "align": "left"},
			{
				"id": "starter-dnret-items-v3",
				"kind": "line-items",
				"x": 4,
				"y": 41,
				"width": 72,
				"height": 40,
				"childTableFieldname": "items",
				"columns": [
					{"fieldPath": "item_name", "label": "Item", "width": 42},
					{"fieldPath": "qty", "label": "Cant", "width": 12},
					{"fieldPath": "weight", "label": "Peso", "width": 12},
					{"fieldPath": "total_weight", "label": "P.tot", "width": 12},
				],
			},
		],
	},
]


def _localize_print_text(text: str, locale: str) -> str:
	"""Best-effort UI string localization for starter template copies."""
	if not text or locale not in ("es", "zh"):
		return text
	# Shared keys → (es, zh)
	table = {
		"INVOICE": ("FACTURA", "发票"),
		"Invoice #": ("Factura #", "发票号"),
		"Date": ("Fecha", "日期"),
		"Bill To": ("Facturar a", "收票方"),
		"Customer": ("Cliente", "客户"),
		"Item": ("Ítem", "商品"),
		"Qty": ("Cant.", "数量"),
		"Rate": ("Precio", "单价"),
		"Amount": ("Importe", "金额"),
		"TOTAL": ("TOTAL", "合计"),
		"Código": ("Código", "编码"),
		"Descripción": ("Descripción", "描述"),
		"Cantidad": ("Cantidad", "数量"),
		"Peso": ("Peso", "重量"),
		"Peso real": ("Peso medido", "实称重量"),
		"Peso medido": ("Peso medido", "实称重量"),
		"Peso total": ("Peso total", "总重量"),
		"Peso total:": ("Peso total:", "总重量："),
		"Total Importe:": ("Total Importe:", "总金额："),
		"Total Importe": ("Total Importe", "总金额"),
		"Total Peso:": ("Total Peso:", "总重量："),
		"Total Peso": ("Total Peso", "总重量"),
		"P.tot": ("P.tot", "总重"),
		"Desde": ("Desde", "库位"),
		"Ubicación": ("Ubicación", "位置"),
		"Codigo de Barras": ("Codigo de Barras", "条码"),
		"Códigos de peso": ("Códigos de peso", "称重码"),
		"Código de peso": ("Código de peso", "称重码"),
		"QR": ("QR", "二维码"),
		"Cliente": ("Cliente", "客户"),
		"Cliente :": ("Cliente :", "客户："),
		"Almacen": ("Almacen", "仓库"),
		"ENTREGAS": ("ENTREGAS", "发货单"),
		"PEDIDO": ("PEDIDO", "订单"),
		"Remito:": ("Remito:", "出库单："),
		"MAT:": ("MAT:", "MAT："),
		"Doc:": ("Doc:", "单据："),
		# English Sales Invoice commercial A4 (locale expand when approved)
		"SALES INVOICE": ("FACTURA DE VENTA", "销售发票"),
		"No.": ("N°", "编号"),
		"Invoice No.": ("N° Factura", "发票号"),
		"Date:": ("Fecha:", "日期："),
		"Customer:": ("Cliente:", "客户："),
		"Address:": ("Dirección:", "地址："),
		"Tax status:": ("Cond. IVA:", "IVA条件："),
		"Tax status": ("Cond. IVA", "IVA条件"),
		"Tax ID:": ("CUIT:", "税号："),
		"Tax ID": ("CUIT", "税号"),
		"Description": ("Detalle", "明细"),
		"Units": ("Unid", "件数"),
		"Quantity": ("Cantidad", "数量"),
		"Weight": ("Peso", "重量"),
		"UM": ("UM", "单位"),
		"Disc.": ("Dto", "折扣"),
		"Total": ("Total", "合计"),
		"DOCUMENT NOT VALID AS INVOICE": (
			"DOCUMENTO NO VALIDO COMO FACTURA",
			"非正式发票单据",
		),
		"Observations": ("Observaciones", "备注"),
		"Salesperson:": ("Vendedor:", "销售："),
		"Salesperson": ("Vendedor", "销售"),
		"Zone:": ("Zona:", "区域："),
		"Zone": ("Zona", "区域"),
		"Schedule:": ("Horario:", "时段："),
		"Schedule": ("Horario", "时段"),
		"Order:": ("Pedido:", "订单："),
		"Order": ("Pedido", "订单"),
		"Subtotal": ("Subtotal", "小计"),
		"TOTAL $": ("TOTAL $", "合计 $"),
		"Received in Good Order (Signature and Print Name):": (
			"Recibi Conforme (Firma y Aclaración):",
			"收货确认（签名）：",
		),
		"PROVEEDOR:": ("PROVEEDOR:", "供应商："),
		"Almacen:": ("Almacen:", "仓库："),
		"PO:": ("PO:", "采购单："),
		"Pago:": ("Pago:", "付款："),
		"Destino": ("Destino", "目的仓"),
		"Precio": ("Precio", "单价"),
		"Desc%": ("Desc%", "折扣%"),
		"Cant.": ("Cant.", "数量"),
		"DOCUMENTO NO VALIDO COMO FACTURA": (
			"DOCUMENTO NO VALIDO COMO FACTURA",
			"非正式发票单据",
		),
		"Recibido por / Firma:": ("Recibido por / Firma:", "收货人／签名："),
		"ARMADO": ("ARMADO", "配货"),
		"CLIENTE:": ("CLIENTE:", "客户："),
		"Pedido:": ("Pedido:", "订单："),
		"Codigo": ("Codigo", "编码"),
		"Detalle": ("Detalle", "明细"),
		"Peso Real": ("Peso medido", "实称重量"),
		"Peso tot:": ("Peso tot:", "总重："),
		"Importe tot:": ("Importe tot:", "金额合计："),
		"Importe total": ("Importe total", "金额合计"),
		"Ubic.": ("Ubic.", "库位"),
		"Barras": ("Barras", "条码"),
		"Uni": ("Unidad", "单位"),
		"Unidad": ("Unidad", "单位"),
		"Unit": ("Unidad", "件"),
		"Caja": ("Caja", "箱"),
		"Box": ("Caja", "箱"),
		"Vend:": ("Vend:", "销售："),
		"Zona:": ("Zona:", "区域："),
		"Horario:": ("Horario:", "时段："),
		"Fletero:": ("Fletero:", "司机："),
		"Cajas:": ("Cajas:", "箱数："),
		"Cargado:": ("Cargado:", "装载："),
		"Armado:": ("Armado:", "配货："),
		"Facturado:": ("Facturado:", "已开票："),
		"CUIT:": ("CUIT:", "税号："),
		"Cond. IVA:": ("Cond. IVA:", "IVA条件："),
		"Cond. IVA": ("Cond. IVA", "IVA条件"),
		"Fecha:": ("Fecha:", "日期："),
		"Nº": ("Nº", "编号"),
		"Numero de identificador:": ("Numero de identificador:", "税号："),
		"Fecha de Envio:": ("Fecha de Envio:", "发货日期："),
		"Fecha de Envio": ("Fecha de Envio", "发货日期"),
		"Recibi Conforme (Firma y Aclaración):": (
			"Recibi Conforme (Firma y Aclaración):",
			"收货确认（签名）：",
		),
		"Confirmación de Entrega": ("Confirmación de Entrega", "配送确认"),
		"Comprobante": ("Comprobante", "单据"),
		"Fecha": ("Fecha", "日期"),
		"Cant": ("Cant", "数量"),
		"Monto": ("Monto", "金额"),
		"Seguimiento": ("Seguimiento", "追踪"),
		"Recibo de Pago": ("Recibo de Pago", "付款收据"),
		"Recibo de Devolución": ("Recibo de Devolución", "退货收据"),
		"RECIBO DE VENTA": ("RECIBO DE VENTA", "销售小票"),
		"RECIBO": ("RECIBO", "小票"),
		"Price": ("Precio", "价格"),
		"Product": ("Producto", "产品"),
		"Code": ("Código", "编码"),
		"UOM": ("UOM", "单位"),
		"Standard Rate": ("Precio estándar", "标准价"),
		"ITEM SPECIFICATION": ("FICHA DE PRODUCTO", "商品规格"),
		"Name": ("Nombre", "名称"),
		"Unidades": ("Unidades", "单位"),
		"Precio Kg.": ("Precio Kg.", "公斤价"),
		"Precio U.": ("Precio U.", "单价"),
		"Descuento": ("Descuento", "折扣"),
		"Importe": ("Importe", "金额"),
		"Responsable Inscripto :": ("Responsable Inscripto :", "纳税人："),
		"Condición de Venta :": ("Condición de Venta :", "付款条件："),
		"Condición": ("Condición", "条件"),
	}
	pair = table.get(text)
	if not pair:
		return text
	return pair[0] if locale == "es" else pair[1]


def _localize_elements(elements, locale: str):
	import copy

	cloned = copy.deepcopy(elements)
	for el in cloned:
		if not isinstance(el, dict):
			continue
		if el.get("staticText"):
			el["staticText"] = _localize_print_text(el["staticText"], locale)
		if el.get("label"):
			el["label"] = _localize_print_text(el["label"], locale)
		cols = el.get("columns")
		if isinstance(cols, list):
			for c in cols:
				if isinstance(c, dict) and c.get("label"):
					c["label"] = _localize_print_text(c["label"], locale)
	return cloned


def _expand_locale_starter_templates(base_starters):
	"""Duplicate every starter as ES / CH localized copies.

	Default names are ``ES - {name}`` / ``CH - {name}``. Optional
	``locale_names: {es: …, zh: …}`` overrides those (e.g. official Spanish
	title). Starters with ``skip_locale_expand: True`` stay English-only.
	"""
	import copy

	out = list(base_starters)
	for starter in base_starters:
		name = starter.get("template_name") or ""
		if name.startswith("ES - ") or name.startswith("CH - "):
			continue
		# Official locale titles (e.g. Factura No valid. Con pesos) — skip prefix.
		locale_names = starter.get("locale_names") or {}
		if name in set(locale_names.values()):
			continue
		if starter.get("skip_locale_expand"):
			continue
		for locale, prefix in (("es", "ES"), ("zh", "CH")):
			clone = copy.deepcopy(starter)
			clone.pop("locale_names", None)
			clone.pop("skip_locale_expand", None)
			clone["template_name"] = locale_names.get(locale) or f"{prefix} - {name}"
			clone["is_default"] = False
			# Keep resync markers so localized copies pick up layout fixes
			# (element ids are not locale-specific).
			clone["elements"] = _localize_elements(clone.get("elements") or [], locale)
			out.append(clone)
	return out


_STARTER_TEMPLATES = _expand_locale_starter_templates(_STARTER_TEMPLATES)


@frappe.whitelist(allow_guest=True)
def ensure_starter_print_templates():
	"""Idempotently create built-in starter templates (core gifts for every site).

	New entries in `_STARTER_TEMPLATES` are created on every site the next time
	this runs (after_migrate, provision-tenant, or /logistica/prints open).
	Existing templates are never overwritten — unless the starter sets
	`resync: True` (catalog retail header/card), in which case canvas size +
	elements are refreshed so seed designs stay current.
	"""
	_ensure_source_doctype_select_options()
	created = []
	resynced = []
	for starter in _STARTER_TEMPLATES:
		exists = frappe.db.exists(
			"ECommerce Print Template",
			{
				"template_name": starter["template_name"],
				"source_doctype": starter["source_doctype"],
				"paper_kind": starter["paper_kind"],
			},
		)
		width_mm = starter.get("canvas_width_mm") or _PAPER_SIZE_MM.get(starter["paper_kind"], (210, 297))[0]
		height_mm = starter.get("canvas_height_mm") or _PAPER_SIZE_MM.get(starter["paper_kind"], (210, 297))[1]

		if exists:
			if starter.get("resync"):
				doc = frappe.get_doc("ECommerce Print Template", exists)
				try:
					current_els = json.loads(doc.elements_data or "[]")
				except Exception:
					current_els = []
				current_ids = {
					e.get("id") for e in current_els if isinstance(e, dict) and e.get("id")
				}
				marker = starter.get("resync_if_missing_id")
				# Skip if already on the target design (or customized past the old seed).
				if marker and marker in current_ids:
					continue
				frappe.flags.ignore_permissions = True
				doc.elements_data = json.dumps(starter["elements"])
				doc.margin_mm = json.dumps(starter["margin_mm"])
				doc.canvas_width_mm = width_mm
				doc.canvas_height_mm = height_mm
				if "canvas_background_color" in starter:
					doc.canvas_background_color = _normalize_canvas_background(
						starter.get("canvas_background_color")
					) or None
				doc.save(ignore_permissions=True)
				frappe.flags.ignore_permissions = False
				resynced.append(doc.name)
			continue

		want_default = bool(starter.get("is_default"))
		already_has_default = bool(
			frappe.db.exists(
				"ECommerce Print Template",
				{
					"source_doctype": starter["source_doctype"],
					"paper_kind": starter["paper_kind"],
					"is_default": 1,
				},
			)
		)
		make_default = want_default and not already_has_default

		doc = frappe.new_doc("ECommerce Print Template")
		doc.template_name = starter["template_name"]
		doc.source_doctype = starter["source_doctype"]
		doc.paper_kind = starter["paper_kind"]
		doc.status = "Production"
		doc.is_default = 1 if make_default else 0
		doc.margin_mm = json.dumps(starter["margin_mm"])
		doc.elements_data = json.dumps(starter["elements"])
		doc.notes_data = "[]"
		doc.canvas_width_mm = width_mm
		doc.canvas_height_mm = height_mm
		if "canvas_background_color" in starter:
			doc.canvas_background_color = _normalize_canvas_background(
				starter.get("canvas_background_color")
			) or None
		doc.insert(ignore_permissions=True)
		if make_default:
			_apply_default(doc.name, doc.source_doctype, doc.paper_kind)
		created.append(doc.name)

	if created or resynced:
		frappe.db.commit()

	# Promote renamed armado default when legacy ENTREGAS is still the only default.
	_promote_armado_default_if_legacy()
	retired = _retire_redundant_print_templates()
	return {
		"created": created,
		"gifted": created,
		"resynced": resynced,
		"retired": retired,
	}


# Tall / duplicate A4 seeds superseded by Armado-style Remito compact layouts.
_RETIRED_PRINT_TEMPLATE_NAMES = (
	"Receiving Checklist (A4)",
	"ES - Receiving Checklist (A4)",
	"CH - Receiving Checklist (A4)",
)


def _retire_redundant_print_templates() -> list:
	"""Hide obsolete starter clones from the print modal (status → Draft)."""
	retired = []
	for tname in _RETIRED_PRINT_TEMPLATE_NAMES:
		rows = frappe.get_all(
			"ECommerce Print Template",
			filters={"template_name": tname, "status": ["!=", "Draft"]},
			pluck="name",
			ignore_permissions=True,
		)
		for name in rows:
			frappe.db.set_value(
				"ECommerce Print Template",
				name,
				{"status": "Draft", "is_default": 0},
				update_modified=False,
			)
			retired.append(name)
	if retired:
		frappe.db.commit()
	return retired


def _promote_armado_default_if_legacy():
	"""If Delivery Checklist A4 default is still the old ENTREGAS seed, switch to Peso Indefinido."""
	cur = frappe.db.get_value(
		"ECommerce Print Template",
		{"source_doctype": "Delivery Checklist", "paper_kind": "A4", "is_default": 1},
		["name", "template_name"],
		as_dict=True,
	)
	if not cur:
		return
	tname = cur.template_name or ""
	if "ENTREGAS" not in tname:
		return
	new = frappe.db.get_value(
		"ECommerce Print Template",
		{
			"template_name": "Armado con Peso Indefinido (A4)",
			"source_doctype": "Delivery Checklist",
			"paper_kind": "A4",
		},
		"name",
	)
	if not new or new == cur.name:
		return
	frappe.db.set_value("ECommerce Print Template", cur.name, "is_default", 0)
	frappe.db.set_value("ECommerce Print Template", new, "is_default", 1)
	frappe.db.commit()


def gift_core_print_templates():
	"""after_migrate / hypervisor hook: ensure every site receives new core templates."""
	return ensure_starter_print_templates()


def dump_en_starter_fixture(out_path=None):
	"""Write English (non-locale) print templates to JSON for Playwright fixtures.

	Used by ``erpnext-ecommerce/scripts/dump-print-templates.sh``. Skips ``CH -`` /
	``ES -`` locale copies and ``__edge*`` test rows.
	"""
	import json
	from pathlib import Path

	rows = frappe.get_all(
		"ECommerce Print Template",
		fields=[
			"name",
			"template_name",
			"source_doctype",
			"paper_kind",
			"canvas_width_mm",
			"canvas_height_mm",
			"canvas_background_color",
			"margin_mm",
			"elements_data",
		],
		ignore_permissions=True,
	)
	out = []
	for r in rows:
		tn = r.template_name or ""
		if tn.startswith(("CH - ", "ES - ")) or tn.startswith("__edge"):
			continue
		els = r.elements_data
		if isinstance(els, str):
			try:
				els = json.loads(els)
			except Exception:
				els = []
		kinds = sorted(
			{e.get("kind") for e in (els or []) if isinstance(e, dict) and e.get("kind")}
		)
		out.append(
			{
				"id": r.name,
				"templateName": tn,
				"sourceDoctype": r.source_doctype,
				"paperKind": r.paper_kind,
				"canvasWidthMm": float(r.canvas_width_mm or 210),
				"canvasHeightMm": float(r.canvas_height_mm or 297),
				"canvasBackgroundColor": (
					r.canvas_background_color
					if r.canvas_background_color is not None
					else "#ffffff"
				),
				"marginMm": r.margin_mm,
				"elementKinds": kinds,
				"elements": els or [],
			}
		)
	seen = set()
	uniq = []
	for t in sorted(out, key=lambda x: (x["sourceDoctype"], x["paperKind"], x["templateName"])):
		if t["templateName"] in seen:
			continue
		seen.add(t["templateName"])
		uniq.append(t)

	payload = {"version": 1, "templates": uniq}
	if out_path:
		path = Path(out_path)
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
		return {"count": len(uniq), "path": str(path)}
	return payload
