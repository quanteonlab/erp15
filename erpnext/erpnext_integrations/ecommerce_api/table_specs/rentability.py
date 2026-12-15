"""/tables/rentability — products with every selling price list, cost, tax, margin and stock.

Saves go through ``product_manager._save_product_row_impl`` (same as the
Products grid) and ``extra_fields.save_extra_row`` for the user's extra columns.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from erpnext.erpnext_integrations.ecommerce_api.table_specs import BaseTable

EXTRA_SCOPE = "tables.rentability"

_RO_COMPUTED = {
	"en": "Computed: edit the price or cost instead",
	"es": "Calculado: editá el precio o el costo",
	"zh": "计算值：请编辑价格或成本",
}


def _memo(key: str, fn):
	"""Per-request cache: the spec reads these once per column / row otherwise."""
	store = getattr(frappe.local, "_table_spec_memo", None)
	if store is None:
		store = {}
		frappe.local._table_spec_memo = store
	if key not in store:
		store[key] = fn()
	return store[key]


def _price_lists() -> list[str]:
	return _memo(
		"rent_price_lists",
		lambda: frappe.get_all(
			"Price List",
			filters={"selling": 1},  # same set get_pm_context gives the page
			pluck="name",
			order_by="name asc",
			ignore_permissions=True,
		),
	)


def _tax_catalog() -> list[dict]:
	from erpnext.erpnext_integrations.ecommerce_api.tax_api import list_taxes

	def load():
		try:
			return list_taxes().get("taxes") or []
		except Exception:
			return []

	return _memo("rent_tax_catalog", load)


def _forget_memo() -> None:
	"""After a save: prices / brands / taxes may have changed."""
	frappe.local._table_spec_memo = None


class RentabilityTable(BaseTable):
	id = "rentability"
	title = {"en": "Profitability (Rentabilidad)", "es": "Rentabilidad", "zh": "盈利能力"}
	permission = "tables.rentability"
	view_doctypes = ("Item", "Item Price")
	row_key_help = {
		"en": "Item code (SKU), e.g. ABC-001 — find it with list_table_rows(search=…).",
		"es": "Código de artículo (SKU), ej. ABC-001.",
	}
	context_help = [
		{
			"id": "price_list",
			"help": {
				"en": "Selling price list used for Neto / Margen (default: the shop's default list).",
				"es": "Lista de venta para Neto / Margen (por defecto la lista principal).",
			},
		},
		{
			"id": "warehouse",
			"help": {
				"en": "Warehouse for the Stock column. Stock is locked until one is given.",
				"es": "Depósito de la columna Stock. Stock queda bloqueado sin depósito.",
			},
		},
	]
	guide = {
		"en": (
			"One row per product. Edit prices in the `pl:<price list>` columns, cost in `cost` "
			"(writes the Standard Buying price), tax in `tax` (the IVA-type tax is replaced, other "
			"taxes stay). `net` and `margin` are computed from price, tax and cost. Stock sets the "
			"absolute quantity in the context warehouse."
		),
		"es": (
			"Una fila por producto. Precios en las columnas `pl:<lista>`, costo en `cost` (lista "
			"Standard Buying), impuesto en `tax` (reemplaza el IVA, mantiene los otros). Neto y "
			"Margen se calculan."
		),
	}
	columns = [
		{
			"id": "sku",
			"label": {"en": "SKU", "es": "SKU"},
			"type": "text",
			"editable": False,
			"reason": {
				"en": "Item code: the row key, not editable here",
				"es": "Código de artículo: clave de la fila, no se edita acá",
				"zh": "商品编码：行的主键，不能在此编辑",
			},
		},
		{
			"id": "title",
			"label": {"en": "Product", "es": "Producto"},
			"type": "text",
			"editable": True,
			"required": True,
			"doctype": "Item",
			"help": {"en": "Item name (Título fuente).", "es": "Nombre del artículo."},
		},
		{
			"id": "brand",
			"label": {"en": "Brand", "es": "Marca"},
			"type": "select",
			"editable": True,
			"options_source": "brands",
			"allow_create": True,
			"doctype": "Item",
			"help": {"en": "Brand name; a new brand is created if it doesn't exist. Empty clears it.", "es": "Marca; si no existe se crea."},
		},
		{
			"id": "tax",
			"label": {"en": "Tax", "es": "Impuesto"},
			"type": "select",
			"editable": True,
			"options_source": "base_taxes",
			"doctype": "Item",
			"locks": [
				{
					"when": {"fact": "has_tax_catalog", "truthy": False},
					"reason": {"en": "No tax catalog yet: set it up in Productos", "es": "Sin catálogo de impuestos: configuralo en Productos", "zh": "尚无税目录"},
				}
			],
			"help": {
				"en": "The IVA / exento / no-gravado tax. Picking one replaces the current one; 'other' taxes (internal taxes) are kept. Empty removes it.",
				"es": "IVA / exento / no gravado. Reemplaza el actual; los impuestos 'otros' se mantienen.",
			},
		},
		{
			"id": "net",
			"label": {"en": "Net", "es": "Neto"},
			"type": "number",
			"editable": False,
			"reason": {
				"en": "Computed: price without tax (price ÷ (1 + tax))",
				"es": "Calculado: precio sin impuesto (precio ÷ (1 + impuesto))",
				"zh": "计算值：不含税价格（价格 ÷ (1 + 税率)）",
			},
		},
		{
			"id": "cost",
			"label": {"en": "Cost", "es": "Costo"},
			"type": "number",
			"editable": True,
			"required": True,
			"min": 0,
			"doctype": "Item Price",
			"help": {
				"en": "Unit cost; saved as the Standard Buying price. Value is null while the cost is only an estimate.",
				"es": "Costo unitario; se guarda como precio Standard Buying.",
			},
		},
		{
			"id": "margin",
			"label": {"en": "Margin %", "es": "Margen %"},
			"type": "number",
			"editable": False,
			"reason": {
				"en": "Computed from price and cost: edit those instead",
				"es": "Calculado con precio y costo: editá esos",
				"zh": "由价格和成本计算：请编辑价格或成本",
			},
		},
		{
			"id": "return_qty",
			"label": {"en": "Returns", "es": "Devoluciones"},
			"type": "number",
			"editable": False,
			"reason": {
				"en": "Computed: sum of sales returns",
				"es": "Calculado: suma de devoluciones de venta",
				"zh": "计算值：销售退货合计",
			},
		},
		{
			"id": "stock",
			"label": {"en": "Stock", "es": "Stock"},
			"type": "number",
			"editable": True,
			"required": True,
			# Stock moves are Stock Entries: view-only over MCP by the matrix.
			"doctype": "Bin",
			"locks": [
				{
					"when": {"fact": "has_warehouse", "truthy": False},
					"reason": {
						"en": "Pick a warehouse to edit stock",
						"es": "Elegí un depósito para editar stock",
						"zh": "请选择仓库后再编辑库存",
					},
				}
			],
			"help": {"en": "Absolute on-hand quantity in the context warehouse.", "es": "Cantidad absoluta en el depósito."},
		},
	]

	# ---- spec -------------------------------------------------------------
	def dynamic_columns(self, ctx: dict) -> list[dict]:
		cols = [
			{
				"id": f"pl:{pl}",
				"label": {"en": pl, "es": pl},
				"type": "number",
				"editable": True,
				"required": True,
				"min": 0,
				"doctype": "Item Price",
				"help": {"en": f"Selling price in price list {pl}.", "es": f"Precio de venta en la lista {pl}."},
			}
			for pl in _price_lists()
		]
		from erpnext.erpnext_integrations.ecommerce_api.extra_fields import _get_columns

		type_map = {"number": "number", "date": "date", "boolean": "select"}
		for ec in _get_columns(EXTRA_SCOPE):
			if ec.get("hidden"):
				continue
			col = {
				"id": f"extra:{ec['id']}",
				"label": {"en": ec["label"], "es": ec["label"]},
				"type": type_map.get(ec.get("type"), "text"),
				"editable": True,
				"doctype": "Item",
				"extra_type": ec.get("type") or "string",
				"help": {"en": f"User-defined extra column ({ec.get('type') or 'string'}).", "es": "Campo extra."},
			}
			if ec.get("type") == "boolean":
				col["options"] = [
					{"value": "yes", "label": {"en": "Yes", "es": "Sí"}},
					{"value": "no", "label": {"en": "No", "es": "No"}},
				]
			cols.append(col)
		return cols

	def options(self, source: str, ctx: dict) -> list[dict]:
		if source == "brands":
			return [
				{"value": b, "label": b}
				for b in frappe.get_all("Brand", pluck="name", order_by="name asc", limit=1000, ignore_permissions=True)
			]
		if source == "base_taxes":
			return [{"value": t["title"], "label": t["title"]} for t in _tax_catalog() if t.get("kind") != "other"]
		return []

	def check_context(self, ctx: dict) -> None:
		wh = ctx.get("warehouse")
		if wh and not frappe.db.exists("Warehouse", wh):
			frappe.throw(_("Warehouse {0} not found").format(wh), frappe.ValidationError)
		pl = ctx.get("price_list")
		if pl and pl not in _price_lists():
			frappe.throw(
				_("{0} is not a selling price list ({1})").format(pl, ", ".join(_price_lists())),
				frappe.ValidationError,
			)

	# ---- rows -------------------------------------------------------------
	def _price_list(self, ctx: dict) -> str:
		from erpnext.erpnext_integrations.ecommerce_api.product_manager import _default_price_list

		return ctx.get("price_list") or _default_price_list()

	def _fetch(self, filters: dict, ctx: dict, limit: int) -> list[dict]:
		from erpnext.erpnext_integrations.ecommerce_api.extra_fields import _get_row_data
		from erpnext.erpnext_integrations.ecommerce_api.product_manager import get_product_rows

		res = get_product_rows(
			filters=filters,
			page=1,
			page_length=limit,
			price_list=self._price_list(ctx),
			warehouse=ctx.get("warehouse") or None,
			include_all_prices=1,
		)
		rows = (res or {}).get("rows") or []
		for r in rows:
			r["extra_values"] = _get_row_data(EXTRA_SCOPE, r["client_sku"])
		return rows

	def load_row(self, row_key: str, ctx: dict) -> dict:
		if not frappe.db.exists("Item", row_key):
			frappe.throw(_("Item {0} not found").format(row_key), frappe.DoesNotExistError)
		rows = self._fetch({"item_codes": [row_key]}, ctx, 1)
		if not rows:
			frappe.throw(_("Item {0} not found").format(row_key), frappe.DoesNotExistError)
		return rows[0]

	def list_rows(self, ctx: dict, search: str, limit: int) -> list[dict]:
		filters = {"active_only": 1}
		if search:
			filters["search"] = search
		return self._fetch(filters, ctx, limit)

	def row_key(self, row: dict) -> str:
		return row["client_sku"]

	def facts(self, row: dict, ctx: dict) -> dict:
		return {"has_warehouse": bool(ctx.get("warehouse")), "has_tax_catalog": bool(_tax_catalog())}

	def _base_tax(self, row: dict) -> str:
		kinds = {t["title"]: t.get("kind") for t in _tax_catalog()}
		return next((n for n in (row.get("tax_names") or []) if kinds.get(n) != "other"), "")

	def _price(self, row: dict, pl: str):
		prices = row.get("prices") or {}
		v = prices.get(pl)
		return flt(v) if v is not None else None

	def cell_value(self, row: dict, col_id: str, ctx: dict):
		pl = self._price_list(ctx)
		if col_id == "sku":
			return row.get("client_sku")
		if col_id == "title":
			return row.get("source_title") or ""
		if col_id == "brand":
			return row.get("brand") or ""
		if col_id == "tax":
			return self._base_tax(row)
		if col_id.startswith("pl:"):
			return self._price(row, col_id[3:])
		price = self._price(row, pl)
		if price is None:
			price = flt(row.get("list_price")) if row.get("list_price") is not None else None
		if col_id == "net":
			rate = row.get("tax_rate")
			if price is None:
				return None
			return round(price / (1 + flt(rate) / 100.0), 2) if rate else price
		if col_id == "cost":
			return flt(row.get("cost_price")) if cint(row.get("cost_from_buying")) else None
		if col_id == "margin":
			cost = flt(row.get("cost_price")) if cint(row.get("cost_from_buying")) else None
			if not price or cost is None:
				return None
			return round((price - cost) / price * 100.0, 2)
		if col_id == "return_qty":
			return flt(row.get("return_qty") or 0)
		if col_id == "stock":
			return flt(row.get("stock_qty")) if row.get("stock_qty") is not None and ctx.get("warehouse") else None
		if col_id.startswith("extra:"):
			v = (row.get("extra_values") or {}).get(col_id[6:])
			if isinstance(v, bool):
				return "yes" if v else "no"
			return v
		return None

	# ---- save -------------------------------------------------------------
	def save(self, row: dict, changes: dict, ctx: dict) -> dict:
		from erpnext.erpnext_integrations.ecommerce_api.product_manager import _save_product_row_impl

		code = row["client_sku"]
		pl = self._price_list(ctx)
		wh = ctx.get("warehouse") or None
		product: dict = {}
		if "title" in changes:
			product["source_title"] = changes["title"]
		if "brand" in changes:
			product["brand"] = changes["brand"] or ""
		if "cost" in changes:
			product["cost_price"] = changes["cost"]
		if "stock" in changes:
			if not wh:
				frappe.throw(_("Pick a warehouse to edit stock"), frappe.ValidationError)
			product["stock_qty"] = changes["stock"]
			product["stock_qty_mode"] = "set"
		if "tax" in changes:
			kinds = {t["title"]: t.get("kind") for t in _tax_catalog()}
			others = [n for n in (row.get("tax_names") or []) if kinds.get(n) == "other"]
			product["taxes"] = [*others, changes["tax"]] if changes["tax"] else others
		# One transaction for the whole row edit: a failing price list must not leave
		# the title / cost half-saved (each impl call commits by default).
		try:
			if product:
				_save_product_row_impl(code, product, price_list=pl, commit=False, warehouse=wh)
			for col_id, value in changes.items():
				if col_id.startswith("pl:"):
					_save_product_row_impl(code, {"list_price": value}, price_list=col_id[3:], commit=False, warehouse=wh)
			self._save_extras(code, changes, ctx)
		except Exception:
			frappe.db.rollback()
			raise
		frappe.db.commit()
		_forget_memo()
		return self.load_row(code, ctx)

	def _save_extras(self, code: str, changes: dict, ctx: dict) -> None:
		from erpnext.erpnext_integrations.ecommerce_api.extra_fields import save_extra_row

		extras = {}
		for col_id, value in changes.items():
			if not col_id.startswith("extra:"):
				continue
			col = self.column(col_id, ctx)
			if col.get("extra_type") == "boolean":
				extras[col_id[6:]] = "" if value == "" else value == "yes"
			elif col.get("extra_type") == "number":
				extras[col_id[6:]] = "" if value is None else value
			else:
				extras[col_id[6:]] = value
		if extras:
			save_extra_row(EXTRA_SCOPE, code, extras)


TABLE = RentabilityTable()
