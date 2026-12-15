"""/tables/promotions — pricing rules, bundles (combos), coupons and delivery promos in one list.

Row keys carry the kind: ``rule:<Pricing Rule>``, ``bundle:<Product Bundle>``,
``coupon:<CODE>``, ``delivery:<id>`` (the same keys the React table uses).

Every save starts from the full stored record and changes only the edited
columns, then calls the same domain save the detail panel uses
(``save_pricing_rule`` / ``save_product_bundle`` / ``save_coupon`` /
``save_delivery_promo``). Those saves rebuild the whole record from their
payload, so sending a partial payload would reset the fields not sent
(max_amt, priority, happy hours, recursion, payment methods…).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from erpnext.erpnext_integrations.ecommerce_api.table_specs import BaseTable

KINDS = ("rule", "bundle", "coupon", "delivery")

STATUS_OPTIONS = [
	{"value": "active", "label": {"en": "Active", "es": "Activa", "zh": "启用"}},
	{"value": "inactive", "label": {"en": "Inactive", "es": "Inactiva", "zh": "停用"}},
]
RULE_APPLY_OPTIONS = [
	{"value": "Item Code", "label": {"en": "Item Code", "es": "Item Code"}},
	{"value": "Item Group", "label": {"en": "Item Group", "es": "Item Group"}},
	{"value": "Brand", "label": {"en": "Brand", "es": "Brand"}},
	{"value": "Transaction", "label": {"en": "Transaction (whole order)", "es": "Transaction (todo el pedido)"}},
]
COUPON_APPLY_OPTIONS = [
	{"value": "public", "label": {"en": "Public", "es": "Público", "zh": "公开"}},
	{"value": "private", "label": {"en": "Private", "es": "Privado", "zh": "私有"}},
]
DELIVERY_APPLY_OPTIONS = [
	{"value": "free_over", "label": {"en": "Free delivery", "es": "Envío gratis", "zh": "免运费"}},
	{"value": "percent_off", "label": {"en": "% off delivery", "es": "% de descuento en envío"}},
	{"value": "amount_off", "label": {"en": "Amount off delivery", "es": "Monto de descuento en envío"}},
]
_ALL_MARKERS = {"*", "ALL", "TODOS"}


def _day(v) -> str:
	return cstr(v or "")[:10]


class PromotionsTable(BaseTable):
	id = "promotions"
	title = {"en": "Promotions", "es": "Promociones", "zh": "促销"}
	permission = "tables.promotions"
	view_doctypes = ("Pricing Rule",)
	row_key_help = {
		"en": "Kind + name: rule:<Pricing Rule name>, bundle:<bundle SKU>, coupon:<CODE>, delivery:<id>.",
		"es": "Tipo + nombre: rule:<regla>, bundle:<SKU del combo>, coupon:<CÓDIGO>, delivery:<id>.",
	}
	context_help = [
		{
			"id": "price_list",
			"help": {
				"en": "Selling price list for combo prices (default: the shop's default list).",
				"es": "Lista de venta para precios de combos.",
			},
		}
	]
	guide = {
		"en": (
			"Four kinds share the columns; what `apply`, `value` and `targets` mean depends on the "
			"kind (see each column's help). Rule value is the % / amount / rate per its discount "
			"type; free-product rules and combo components are edited in the detail panel. To "
			"switch a rule's `apply` away from Transaction, send `apply` and `targets` together in "
			"one row edit."
		),
		"es": (
			"Cuatro tipos comparten columnas; `apply`, `value` y `targets` dependen del tipo. "
			"Reglas de producto gratis y componentes de combos se editan en el panel."
		),
	}
	columns = [
		{
			"id": "type",
			"label": {"en": "Type", "es": "Tipo"},
			"type": "text",
			"editable": False,
			"reason": {
				"en": "Promotion kind: fixed once created",
				"es": "Tipo de promoción: fijo una vez creada",
				"zh": "促销类型：创建后不可更改",
			},
		},
		{
			"id": "status",
			"label": {"en": "Status", "es": "Estado"},
			"type": "select",
			"editable": True,
			"options": STATUS_OPTIONS,
			"required": True,
			"help": {
				"en": "active / inactive. The grid also shows 'scheduled' and 'expired', computed from the dates.",
				"es": "active / inactive. 'Programada' y 'vencida' salen de las fechas.",
			},
		},
		{
			"id": "title",
			"label": {"en": "Name", "es": "Nombre"},
			"type": "text",
			"editable": True,
			"required": True,
			"locks": [
				{
					"when": {"fact": "kind", "eq": "coupon"},
					"reason": {
						"en": "A coupon's code is its identity and cannot change",
						"es": "El código del cupón es su identidad y no cambia",
						"zh": "优惠券代码不可更改",
					},
				}
			],
			"help": {"en": "Rule title, combo name or delivery promo name.", "es": "Título / nombre."},
		},
		{
			"id": "apply",
			"label": {"en": "Applies to", "es": "Aplica"},
			"type": "select",
			"editable": True,
			"required": True,
			"options_by": {
				"fact": "kind",
				"map": {"rule": RULE_APPLY_OPTIONS, "coupon": COUPON_APPLY_OPTIONS, "delivery": DELIVERY_APPLY_OPTIONS},
			},
			"locks": [
				{
					"when": {"fact": "kind", "eq": "bundle"},
					"reason": {"en": "Bundles always apply as a pack", "es": "Los combos siempre aplican como pack", "zh": "组合始终按套装应用"},
				}
			],
			"help": {
				"en": "Rule: Item Code / Item Group / Brand / Transaction. Coupon: public / private (listed in the shop or not). Delivery: free_over / percent_off / amount_off.",
				"es": "Regla: apply_on. Cupón: público / privado. Envío: tipo.",
			},
		},
		{
			"id": "value",
			"label": {"en": "Value", "es": "Valor"},
			"type": "number",
			"editable": True,
			"required": True,
			"min": 0,
			"locks": [
				{
					"when": {"fact": "free_item_rule", "truthy": True},
					"reason": {
						"en": "Free-product rules: edit in the detail panel",
						"es": "Reglas de producto gratis: editá en el panel de detalle",
						"zh": "赠品规则：请在详情面板中编辑",
					},
				},
				{
					"when": {"fact": "delivery_kind", "eq": "free_over"},
					"reason": {"en": "Free delivery has no value", "es": "El envío gratis no tiene valor", "zh": "免运费没有数值"},
				},
			],
			"help": {
				"en": "Rule: discount % / discount amount / fixed rate (per its discount type). Combo: pack price. Coupon: % or amount (per its kind). Delivery: % or amount off the fee.",
				"es": "Regla: % / monto / precio. Combo: precio. Cupón: % o monto. Envío: % o monto.",
			},
		},
		{
			"id": "targets",
			"label": {"en": "Targets", "es": "Objetivos"},
			"type": "text",
			"type_by": {"fact": "kind", "map": {"coupon": "number", "delivery": "number"}},
			"editable": True,
			"locks": [
				{
					"when": {"fact": "kind", "eq": "bundle"},
					"reason": {
						"en": "Edit the bundle components in the detail panel",
						"es": "Editá los componentes del combo en el panel de detalle",
						"zh": "请在详情面板中编辑组合商品",
					},
				}
			],
			"help": {
				"en": "Rule: comma list of item codes / groups / brands (per apply), or * for all products. Coupon: minimum order amount. Delivery: order amount from which it applies.",
				"es": "Regla: lista separada por comas, o * para todo. Cupón: compra mínima. Envío: monto desde.",
			},
		},
		{
			"id": "valid_from",
			"label": {"en": "From", "es": "Desde"},
			"type": "date",
			"editable": True,
			"help": {"en": "YYYY-MM-DD, empty = no start.", "es": "AAAA-MM-DD, vacío = sin inicio."},
		},
		{
			"id": "valid_upto",
			"label": {"en": "Until", "es": "Hasta"},
			"type": "date",
			"editable": True,
			"help": {"en": "YYYY-MM-DD, empty = no end.", "es": "AAAA-MM-DD, vacío = sin fin."},
		},
	]

	DOCTYPE_BY_KIND = {
		"rule": "Pricing Rule",
		"bundle": "Product Bundle",
		"coupon": "Coupon Code",
		"delivery": "Pricing Rule",
	}

	def row_doctype(self, facts: dict) -> str:
		return self.DOCTYPE_BY_KIND.get(facts.get("kind"), "Pricing Rule")

	# ---- rows -------------------------------------------------------------
	def _price_list(self, ctx: dict) -> str | None:
		return ctx.get("price_list") or None

	def load_row(self, row_key: str, ctx: dict) -> dict:
		kind, _sep, name = cstr(row_key).partition(":")
		name = name.strip()
		if kind not in KINDS or not name:
			frappe.throw(
				_("row_key must look like rule:<name>, bundle:<sku>, coupon:<CODE> or delivery:<id>"),
				frappe.ValidationError,
			)
		if kind == "rule":
			from erpnext.erpnext_integrations.ecommerce_api.api import get_pricing_rule

			if not frappe.db.exists("Pricing Rule", name):
				frappe.throw(_("Pricing Rule {0} not found").format(name), frappe.DoesNotExistError)
			if frappe.db.has_column("Pricing Rule", "coupon_code_based") and cint(
				frappe.db.get_value("Pricing Rule", name, "coupon_code_based")
			):
				frappe.throw(_("{0} belongs to a coupon: use coupon:<CODE>").format(name), frappe.ValidationError)
			doc = get_pricing_rule(name)
		elif kind == "bundle":
			from erpnext.erpnext_integrations.ecommerce_api.api import get_product_bundle

			if not frappe.db.exists("Product Bundle", name):
				frappe.throw(_("Product Bundle {0} not found").format(name), frappe.DoesNotExistError)
			doc = get_product_bundle(name, price_list=self._price_list(ctx))
		elif kind == "coupon":
			from erpnext.erpnext_integrations.ecommerce_api.coupons_api import _cc_fields, _staff_payload

			code = name.upper()
			cc = frappe.db.get_value("Coupon Code", code, _cc_fields() + ["modified"], as_dict=True)
			if not cc or cc.get("coupon_type") != "Promotional":
				frappe.throw(_("Coupon {0} not found").format(code), frappe.DoesNotExistError)
			doc = _staff_payload(cc)
			name = code
		else:
			from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import _load

			doc = next((p for p in _load() if p["id"] == name), None)
			if not doc:
				frappe.throw(_("Delivery promotion {0} not found").format(name), frappe.DoesNotExistError)
		return {"kind": kind, "name": name, "doc": dict(doc)}

	def list_rows(self, ctx: dict, search: str, limit: int) -> list[dict]:
		from erpnext.erpnext_integrations.ecommerce_api.api import list_pricing_rules, list_product_bundles
		from erpnext.erpnext_integrations.ecommerce_api.coupons_api import list_coupons
		from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import list_delivery_promos

		pl = self._price_list(ctx)
		rows = [{"kind": "rule", "name": r["name"], "doc": r} for r in list_pricing_rules(1, pl)["rules"]]
		rows += [{"kind": "bundle", "name": b["name"], "doc": b} for b in list_product_bundles(1, pl)["bundles"]]
		rows += [{"kind": "coupon", "name": c["name"], "doc": c} for c in list_coupons()["coupons"]]
		rows += [{"kind": "delivery", "name": d["id"], "doc": d} for d in list_delivery_promos()["promos"]]
		q = cstr(search).strip().lower()
		if q:
			rows = [
				r
				for r in rows
				if q in self.row_key(r).lower() or q in cstr(self.cell_value(r, "title", ctx)).lower()
			]
		return rows[:limit]

	def row_key(self, row: dict) -> str:
		return f"{row['kind']}:{row['name']}"

	def facts(self, row: dict, ctx: dict) -> dict:
		doc = row["doc"]
		return {
			"kind": row["kind"],
			"free_item_rule": row["kind"] == "rule" and doc.get("price_or_product_discount") == "Product",
			"delivery_kind": doc.get("kind") if row["kind"] == "delivery" else None,
		}

	def _rule_targets(self, doc: dict) -> str:
		ao = doc.get("apply_on")
		if ao == "Transaction":
			return "*"
		key = {"Item Code": "applicable_items", "Item Group": "applicable_groups", "Brand": "applicable_brands"}.get(ao)
		return ", ".join(doc.get(key) or []) if key else ""

	def cell_value(self, row: dict, col_id: str, ctx: dict):
		kind, doc = row["kind"], row["doc"]
		if col_id == "type":
			return kind
		if col_id == "status":
			off = doc.get("disable") if kind == "rule" else doc.get("disabled")
			return "inactive" if cint(off) else "active"
		if col_id == "title":
			return {
				"rule": doc.get("title") or row["name"],
				"bundle": doc.get("bundle_name") or doc.get("new_item_code"),
				"coupon": doc.get("code"),
				"delivery": doc.get("name") or "",
			}[kind]
		if col_id == "apply":
			if kind == "rule":
				return doc.get("apply_on")
			if kind == "coupon":
				return "public" if cint(doc.get("public")) else "private"
			if kind == "delivery":
				return doc.get("kind")
			return "pack"
		if col_id == "value":
			if kind == "rule":
				rod = doc.get("rate_or_discount")
				if rod == "Discount Amount":
					return flt(doc.get("discount_amount"))
				if rod == "Rate":
					return flt(doc.get("rate"))
				return flt(doc.get("discount_percentage"))
			if kind == "bundle":
				return flt(doc.get("bundle_price")) if doc.get("bundle_price") is not None else None
			return flt(doc.get("value"))
		if col_id == "targets":
			if kind == "rule":
				return self._rule_targets(doc)
			if kind == "bundle":
				return ", ".join(f"{c.get('item_code')}×{flt(c.get('qty')):g}" for c in doc.get("components") or [])
			if kind == "coupon":
				return flt(doc.get("min_amount"))
			return flt(doc.get("threshold"))
		if col_id in ("valid_from", "valid_upto"):
			return _day(doc.get(col_id))
		return None

	# ---- checks (run in plan: a preview reports what the save would refuse) ----
	def _rule_target_key(self, apply_on) -> str | None:
		return {"Item Code": "applicable_items", "Item Group": "applicable_groups", "Brand": "applicable_brands"}.get(apply_on)

	def validate(self, row: dict, changes: dict, facts: dict, ctx: dict) -> None:
		kind, doc = row["kind"], row["doc"]

		def after(col):
			return changes[col] if col in changes else self.cell_value(row, col, ctx)

		vf, vu = after("valid_from"), after("valid_upto")
		if vf and vu and cstr(vf) > cstr(vu):
			frappe.throw(_("From ({0}) is after Until ({1})").format(vf, vu), frappe.ValidationError)

		if "value" in changes and changes["value"] is not None:
			v = flt(changes["value"])
			percent = (kind == "rule" and (doc.get("rate_or_discount") or "Discount Percentage") == "Discount Percentage") or (
				kind == "coupon" and doc.get("kind") == "percent"
			) or (kind == "delivery" and doc.get("kind") == "percent_off")
			if percent and v > 100:
				frappe.throw(_("A percentage cannot exceed 100 (got {0})").format(v), frappe.ValidationError)
			if kind in ("coupon", "delivery") and v <= 0 and not (kind == "delivery" and after("apply") == "free_over"):
				frappe.throw(_("Value must be greater than 0"), frappe.ValidationError)
			if kind == "bundle" and v <= 0:
				frappe.throw(_("Combo price must be greater than 0"), frappe.ValidationError)

		if kind == "delivery" and "apply" in changes and changes["apply"] == "percent_off":
			if flt(after("value")) > 100:
				frappe.throw(_("A percentage cannot exceed 100 (got {0})").format(after("value")), frappe.ValidationError)

		if kind == "rule" and ("targets" in changes or "apply" in changes):
			apply_on = after("apply")
			if "targets" in changes:
				tokens = [t.strip() for t in cstr(changes["targets"]).split(",") if t.strip()]
			else:
				# apply changed alone: the old targets were for the old apply_on.
				tokens = [] if apply_on == "Transaction" else None
				if tokens is None:
					frappe.throw(
						_("Changing Applies to needs the new Targets in the same edit (the old ones were for {0}) — or change it in the detail panel").format(
							doc.get("apply_on")
						),
						frappe.ValidationError,
					)
			if tokens and any(t.upper() in _ALL_MARKERS for t in tokens):
				return
			key = self._rule_target_key(apply_on)
			if not key:
				if tokens:
					frappe.throw(
						_("This rule applies to the whole order: set Applies to (Item Code / Item Group / Brand) in the same edit to target specific products"),
						frappe.ValidationError,
					)
				return
			if not tokens:
				frappe.throw(_("Targets: add at least one {0}, or * for the whole order").format(apply_on), frappe.ValidationError)
			doctype = {"applicable_items": "Item", "applicable_groups": "Item Group", "applicable_brands": "Brand"}[key]
			missing = [t for t in tokens if not frappe.db.exists(doctype, t)]
			if missing:
				frappe.throw(_("Targets: {0} not found: {1}").format(doctype, ", ".join(missing[:10])), frappe.ValidationError)

	def client_row(self, row: dict) -> dict:
		return {"kind": row["kind"], "name": row["name"], "doc": row["doc"]}

	# ---- save -------------------------------------------------------------
	def save(self, row: dict, changes: dict, ctx: dict) -> dict:
		kind, name, doc = row["kind"], row["name"], dict(row["doc"])
		inactive = changes.get("status") == "inactive" if "status" in changes else None
		status_only = set(changes) == {"status"}

		if kind == "rule":
			if status_only:
				from erpnext.erpnext_integrations.ecommerce_api.api import set_pricing_rule_disabled

				set_pricing_rule_disabled(name, 1 if inactive else 0)
			else:
				self._save_rule(doc, changes, inactive)
		elif kind == "bundle":
			self._save_bundle(doc, changes, inactive)
		elif kind == "coupon":
			from erpnext.erpnext_integrations.ecommerce_api.coupons_api import save_coupon, set_coupon_disabled

			if status_only:
				set_coupon_disabled(name, 1 if inactive else 0)
			else:
				payload = {
					"code": doc["code"],
					"kind": doc.get("kind"),
					"value": changes.get("value", doc.get("value")),
					"min_amount": changes.get("targets", doc.get("min_amount")) or 0,
					"valid_from": changes.get("valid_from", _day(doc.get("valid_from"))),
					"valid_upto": changes.get("valid_upto", _day(doc.get("valid_upto"))),
					"max_uses": doc.get("max_uses") or 0,
					"public": (changes["apply"] == "public") if "apply" in changes else cint(doc.get("public")),
					"label_es": doc.get("label_es") or "",
					"label_zh": doc.get("label_zh") or "",
					"disabled": inactive if inactive is not None else cint(doc.get("disabled")),
				}
				save_coupon(data=payload)
		else:
			from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import (
				save_delivery_promo,
				set_delivery_promo_disabled,
			)

			if status_only:
				set_delivery_promo_disabled(name, 1 if inactive else 0)
			else:
				payload = dict(doc)
				if "title" in changes:
					payload["name"] = changes["title"]
				if "apply" in changes:
					payload["kind"] = changes["apply"]
				if "value" in changes:
					payload["value"] = changes["value"]
				if "targets" in changes:
					payload["threshold"] = changes["targets"] or 0
				for f in ("valid_from", "valid_upto"):
					if f in changes:
						payload[f] = changes[f]
				if inactive is not None:
					payload["disabled"] = 1 if inactive else 0
				save_delivery_promo(data=payload)
		return self.load_row(f"{kind}:{name}", ctx)

	def _save_rule(self, doc: dict, changes: dict, inactive) -> None:
		from erpnext.erpnext_integrations.ecommerce_api.api import save_pricing_rule

		data = dict(doc)  # full stored rule: every field the save would otherwise reset
		if "title" in changes:
			data["title"] = changes["title"]
		if inactive is not None:
			data["disable"] = 1 if inactive else 0
		if "value" in changes:
			rod = data.get("rate_or_discount") or "Discount Percentage"
			field = {"Discount Amount": "discount_amount", "Rate": "rate"}.get(rod, "discount_percentage")
			data[field] = changes["value"]
		for f in ("valid_from", "valid_upto"):
			if f in changes:
				data[f] = changes[f] or None
		if "apply" in changes:
			data["apply_on"] = changes["apply"]
			if changes["apply"] == "Transaction":
				data["applicable_items"], data["applicable_groups"], data["applicable_brands"] = [], [], []
		if "targets" in changes:
			tokens = [t.strip() for t in cstr(changes["targets"]).split(",") if t.strip()]
			if any(t.upper() in _ALL_MARKERS for t in tokens):
				data["apply_on"] = "Transaction"
				data["applicable_items"], data["applicable_groups"], data["applicable_brands"] = [], [], []
			else:
				key = {"Item Code": "applicable_items", "Item Group": "applicable_groups", "Brand": "applicable_brands"}.get(
					data.get("apply_on")
				)
				if not key:
					frappe.throw(
						_("This rule applies to the whole order: set Applies to (Item Code / Item Group / Brand) in the same edit to target specific products"),
						frappe.ValidationError,
					)
				data["applicable_items"], data["applicable_groups"], data["applicable_brands"] = [], [], []
				data[key] = tokens
		save_pricing_rule(data=data)

	def _save_bundle(self, doc: dict, changes: dict, inactive) -> None:
		from erpnext.erpnext_integrations.ecommerce_api.api import save_product_bundle

		payload = {
			"name": doc.get("name"),
			"new_item_code": doc.get("new_item_code"),
			"bundle_name": changes.get("title", doc.get("bundle_name")),
			"description": doc.get("description") or "",
			"disabled": (1 if inactive else 0) if inactive is not None else cint(doc.get("disabled")),
			"price_list": doc.get("for_price_list") or None,
			"valid_from": changes.get("valid_from", _day(doc.get("valid_from"))) or None,
			"valid_upto": changes.get("valid_upto", _day(doc.get("valid_upto"))) or None,
			"items": [{"item_code": c.get("item_code"), "qty": c.get("qty")} for c in doc.get("components") or []],
		}
		# Only a price edit rewrites Item Prices; other edits leave them alone.
		if "value" in changes:
			payload["bundle_price"] = changes["value"]
		save_product_bundle(data=payload)


TABLE = PromotionsTable()
