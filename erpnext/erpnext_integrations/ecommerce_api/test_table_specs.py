"""Table specs (rentability / promotions): rules + saves, against a real site.

    bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_table_specs.run

Writes only temporary fixtures (a pricing rule, a coupon, a delivery promo — all
deleted at the end) and one product title edit that is restored.
"""

from __future__ import annotations

import traceback

import frappe
from frappe.utils import cstr, flt

from erpnext.erpnext_integrations.ecommerce_api.table_specs import get_table

_results: list[tuple[str, bool, str]] = []
FIX_RULE = "TBLSPEC-TEST-RULE"
FIX_COUPON = "TBLSPECTEST"


def _check(name: str, fn) -> None:
	try:
		fn()
		_results.append((name, True, ""))
		print(f"  PASS  {name}")
	except Exception as e:  # noqa: BLE001 - report every failure, keep going
		frappe.db.rollback()
		_results.append((name, False, f"{type(e).__name__}: {e}"))
		print(f"  FAIL  {name}: {type(e).__name__}: {e}")
		if frappe.conf.get("developer_mode"):
			traceback.print_exc()


def _refused(fn, *needles: str) -> None:
	try:
		fn()
	except (frappe.ValidationError, frappe.PermissionError, frappe.DoesNotExistError) as e:
		msg = cstr(e).lower()
		missing = [n for n in needles if n.lower() not in msg]
		assert not missing, f"refused, but message {msg!r} lacks {missing}"
		return
	raise AssertionError("expected a refusal, the edit was accepted")


# ---- spec ------------------------------------------------------------------


def t_describe():
	for tid in ("rentability", "promotions"):
		spec = get_table(tid).describe({})
		ids = [c["id"] for c in spec["columns"]]
		assert len(ids) == len(set(ids)), f"{tid}: duplicate column ids"
		for c in spec["columns"]:
			assert c.get("label"), f"{tid}.{c['id']}: no label"
			if not c.get("editable"):
				assert c.get("reason"), f"{tid}.{c['id']}: read-only without a reason"
	_refused(lambda: get_table("nope"), "unknown table")


def _any_warehouse() -> str:
	wh = frappe.db.get_value("Warehouse", {"is_group": 0, "disabled": 0}, "name")
	assert wh, "no warehouse on this site"
	return wh


def _any_item() -> str:
	code = frappe.db.get_value("Item", {"disabled": 0, "has_variants": 0, "is_stock_item": 1}, "name")
	assert code, "no stock item on this site"
	return code


def t_rentability_rules():
	t = get_table("rentability")
	code = _any_item()
	_refused(lambda: t.plan(code, {"stock": 5}, {}), "warehouse")
	_refused(lambda: t.plan(code, {"net": 5}, {}), "not editable")
	_refused(lambda: t.plan(code, {"margin": 5}, {}), "not editable")
	_refused(lambda: t.plan(code, {"cost": "abc"}, {}), "not a number")
	_refused(lambda: t.plan(code, {"cost": -1}, {}), "below")
	_refused(lambda: t.plan(code, {"title": "  "}, {}), "required")
	_refused(lambda: t.plan(code, {"bogus": 1}, {}), "no column")
	_refused(lambda: t.plan("NO-SUCH-ITEM-XYZ", {"title": "x"}, {}), "not found")
	plan = t.plan(code, {"title": "Probe"}, {})
	assert plan["diff"][0]["column"] == "title" and plan["diff"][0]["to"] == "Probe"
	cells = t.cells(t.load_row(code, {}), {})
	assert "stock" in cells["locked"] and "net" in cells["locked"] and "title" not in cells["locked"]


def t_rentability_title_roundtrip():
	t = get_table("rentability")
	code = _any_item()
	before = frappe.db.get_value("Item", code, "item_name")
	try:
		out = t.edit_row(code, {"title": f"{before} ·T"}, {})
		assert out["applied"], out
		assert frappe.db.get_value("Item", code, "item_name") == f"{before} ·T"
		assert out["row"]["source_title"] == f"{before} ·T"
		noop = t.edit_row(code, {"title": f"{before} ·T"}, {})
		assert noop["applied"] is False and noop.get("noop"), "same value must be a no-op"
	finally:
		t.edit_row(code, {"title": before}, {})
	assert frappe.db.get_value("Item", code, "item_name") == before


# ---- promotions --------------------------------------------------------------


def _make_rule():
	from erpnext.erpnext_integrations.ecommerce_api.api import save_pricing_rule

	if frappe.db.exists("Pricing Rule", FIX_RULE):
		frappe.delete_doc("Pricing Rule", FIX_RULE, ignore_permissions=True, force=1)
	item = _any_item()
	save_pricing_rule(
		data={
			"promo_sku": FIX_RULE,
			"title": "Table spec probe",
			"apply_on": "Item Code",
			"applicable_items": [item],
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 10,
			"max_amt": 5000,
			"min_qty": 2,
			"is_recursive": 1,
			"recurse_for": 3,
			"priority": "5",
			"payment_methods": ["Efectivo"],
		}
	)
	return item


def t_rule_edits_keep_unshown_fields():
	t = get_table("promotions")
	key = f"rule:{FIX_RULE}"
	_make_rule()
	desc_before = cstr(frappe.db.get_value("Pricing Rule", FIX_RULE, "rule_description"))
	assert "payment_methods=" in desc_before, desc_before
	try:
		out = t.edit_row(key, {"title": "Probe renamed", "value": 15}, {})
		assert out["applied"]
		row = frappe.db.get_value(
			"Pricing Rule",
			FIX_RULE,
			["title", "discount_percentage", "max_amt", "min_qty", "is_recursive", "recurse_for", "priority", "rule_description"],
			as_dict=True,
		)
		assert row.title == "Probe renamed" and flt(row.discount_percentage) == 15, row
		# The bug the spec fixes: these are not grid columns and must survive.
		assert flt(row.max_amt) == 5000 and flt(row.min_qty) == 2, row
		assert int(row.is_recursive) == 1 and flt(row.recurse_for) == 3, row
		assert cstr(row.priority) == "5", row
		assert cstr(row.rule_description) == desc_before, (desc_before, row.rule_description)

		t.edit_row(key, {"status": "inactive"}, {})
		assert int(frappe.db.get_value("Pricing Rule", FIX_RULE, "disable")) == 1
		t.edit_row(key, {"status": "Activa"}, {})  # a translated label is accepted
		assert int(frappe.db.get_value("Pricing Rule", FIX_RULE, "disable")) == 0

		t.edit_row(key, {"targets": "*"}, {})
		assert frappe.db.get_value("Pricing Rule", FIX_RULE, "apply_on") == "Transaction"
		_refused(lambda: t.edit_row(key, {"targets": _any_item()}, {}), "same edit")
		t.edit_row(key, {"apply": "Item Code", "targets": _any_item()}, {})
		assert frappe.db.get_value("Pricing Rule", FIX_RULE, "apply_on") == "Item Code"

		t.edit_row(key, {"valid_from": "2026-01-01", "valid_upto": "2026-12-31"}, {})
		assert cstr(frappe.db.get_value("Pricing Rule", FIX_RULE, "valid_upto")) == "2026-12-31"
		_refused(lambda: t.plan(key, {"valid_from": "31/12/2026"}, {}), "yyyy-mm-dd")
		_refused(lambda: t.plan(key, {"apply": "Everything"}, {}), "not an option")
		_refused(lambda: t.plan(key, {"type": "bundle"}, {}), "not editable")
	finally:
		frappe.delete_doc("Pricing Rule", FIX_RULE, ignore_permissions=True, force=1)
		frappe.db.commit()


def t_coupon_and_delivery():
	from erpnext.erpnext_integrations.ecommerce_api.coupons_api import delete_coupon, save_coupon
	from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import delete_delivery_promo, save_delivery_promo

	t = get_table("promotions")
	save_coupon(data={"code": FIX_COUPON, "kind": "percent", "value": 5, "max_uses": 7, "label_es": "Probe"})
	promo_id = None
	try:
		key = f"coupon:{FIX_COUPON}"
		_refused(lambda: t.plan(key, {"title": "OTHER"}, {}), "identity")
		t.edit_row(key, {"value": 8, "targets": 1000, "apply": "public"}, {})
		cell = t.cells(t.load_row(key, {}), {})["values"]
		assert flt(cell["value"]) == 8 and flt(cell["targets"]) == 1000 and cell["apply"] == "public", cell
		doc = t.load_row(key, {})["doc"]
		assert doc["max_uses"] == 7 and doc["label_es"] == "Probe", doc  # unshown fields kept

		res = save_delivery_promo(data={"name": "Probe envío", "kind": "percent_off", "value": 10, "threshold": 0})
		promo_id = res["id"]
		dkey = f"delivery:{promo_id}"
		t.edit_row(dkey, {"value": 20, "targets": 5000}, {})
		cell = t.cells(t.load_row(dkey, {}), {})
		assert flt(cell["values"]["value"]) == 20 and flt(cell["values"]["targets"]) == 5000, cell
		t.edit_row(dkey, {"apply": "free_over"}, {})
		cell = t.cells(t.load_row(dkey, {}), {})
		assert "value" in cell["locked"], "free delivery must lock the value"
		_refused(lambda: t.plan(dkey, {"value": 3}, {}), "free delivery")
	finally:
		delete_coupon(FIX_COUPON)
		if promo_id:
			delete_delivery_promo(promo_id)
		frappe.db.commit()


def t_review_fixes_values_and_context():
	"""Bug review 2026-12-15: values / context the engine used to accept."""
	t = get_table("rentability")
	code = _any_item()
	for bad in ("nan", "inf", "-inf"):
		_refused(lambda bad=bad: t.plan(code, {"cost": bad}, {}), "not a number")
	_refused(lambda: t.plan(code, {"title": "x"}, {"warehouse": "NO-SUCH-WH-XYZ"}), "warehouse")
	_refused(lambda: t.plan(code, {"title": "x"}, {"price_list": "NO-SUCH-PL-XYZ"}), "price list")
	_refused(lambda: t.plan(code, {"title": "x", " title": "y"}, {}), "twice")
	p = get_table("promotions")
	_make_rule()
	try:
		key = f"rule:{FIX_RULE}"
		_refused(lambda: p.plan(key, {"valid_upto": "2026-13-45"}, {}), "real date")
		_refused(lambda: p.plan(key, {"value": 150}, {}), "100")
		_refused(lambda: p.plan(key, {"valid_from": "2026-12-31", "valid_upto": "2026-01-01"}, {}), "after")
		_refused(lambda: p.plan(key, {"targets": "NO-SUCH-ITEM-XYZ"}, {}), "not found")
		_refused(lambda: p.plan(key, {"apply": "Brand"}, {}), "same edit")
		assert p.plan(key, {"apply": "Transaction"}, {})["changes"]["apply"] == "Transaction"
	finally:
		frappe.delete_doc("Pricing Rule", FIX_RULE, ignore_permissions=True, force=1)
		frappe.db.commit()


def t_review_fixes_rentability_atomic():
	"""A failing step of a row save rolls the whole row back (was: title kept, price lost)."""
	from erpnext.erpnext_integrations.ecommerce_api import product_manager

	t = get_table("rentability")
	code = _any_item()
	pl = next(c["id"] for c in t.all_columns({}) if c["id"].startswith("pl:"))
	before = frappe.db.get_value("Item", code, "item_name")
	real = product_manager._save_product_row_impl

	def flaky(item_code, changes, **kw):
		if "list_price" in changes:
			frappe.throw("simulated price failure", frappe.ValidationError)
		return real(item_code, changes, **kw)

	product_manager._save_product_row_impl = flaky
	try:
		_refused(lambda: t.edit_row(code, {"title": f"{before} ·ATOMIC", pl: 123}, {}), "simulated")
	finally:
		product_manager._save_product_row_impl = real
	assert frappe.db.get_value("Item", code, "item_name") == before, "title must roll back with the failed price"


def t_mcp_gateway():
	"""MCP tools on the same engine: matrix locks, preview_id enforcement, apply."""
	from erpnext.erpnext_integrations.ecommerce_api import mcp_api

	real_ctx = mcp_api._ctx
	admin = "Administrator"

	def fake_ctx(_token, *, write=False):
		ctx = {"store": {}, "key_id": "test-table-specs", "actor": admin, "write": write}
		frappe.local._mcp_ctx = ctx
		return ctx

	mcp_api._ctx = fake_ctx
	_make_rule()
	try:
		spec = mcp_api.mcp_describe_table("x", "rentability")
		stock = next(c for c in spec["columns"] if c["id"] == "stock")
		assert stock.get("mcp_locked"), "stock edits are Stock Entries: view-only over MCP"

		rows = mcp_api.mcp_list_table_rows("x", "promotions", search=FIX_RULE, limit=5)["rows"]
		assert any(r["row_key"] == f"rule:{FIX_RULE}" for r in rows), rows

		code = _any_item()
		res = mcp_api.mcp_table_edit("x", "rentability", [{"row_key": code, "changes": {"stock": 3}}], {"warehouse": _any_warehouse()})
		assert res["issues"] and "view-only" in res["issues"][0]["error"].lower(), res

		edits = [{"row_key": f"rule:{FIX_RULE}", "changes": {"title": "Via MCP"}}]
		prev = mcp_api.mcp_table_edit("x", "promotions", edits)
		assert prev["requires_confirm"] and prev["preview_id"], prev
		assert prev["preview"][0]["changes"][0]["to"] == "Via MCP"
		assert frappe.db.get_value("Pricing Rule", FIX_RULE, "title") != "Via MCP", "preview must not write"

		other = [{"row_key": f"rule:{FIX_RULE}", "changes": {"title": "Sneaky"}}]
		_refused(lambda: mcp_api.mcp_table_edit("x", "promotions", other, confirm=1, preview_id=prev["preview_id"]), "differs")
		_refused(lambda: mcp_api.mcp_table_edit("x", "promotions", edits, confirm=1), "preview")

		prev = mcp_api.mcp_table_edit("x", "promotions", edits)
		done = mcp_api.mcp_table_edit("x", "promotions", edits, confirm=1, preview_id=prev["preview_id"])
		assert done["applied"] and done["results"][0]["ok"], done
		assert frappe.db.get_value("Pricing Rule", FIX_RULE, "title") == "Via MCP"
		_refused(
			lambda: mcp_api.mcp_table_edit("x", "promotions", edits, confirm=1, preview_id=prev["preview_id"]),
			"already used",
		)
	finally:
		mcp_api._ctx = real_ctx
		frappe.delete_doc("Pricing Rule", FIX_RULE, ignore_permissions=True, force=1)
		frappe.db.commit()


def run():
	_results.clear()
	print("table specs")
	_check("describe: every column labelled, read-only has a reason", t_describe)
	_check("rentability: locks, types, required, unknown column/item", t_rentability_rules)
	_check("rentability: title edit round-trip + no-op", t_rentability_title_roundtrip)
	_check("promotions/rule: edits keep fields the grid doesn't show", t_rule_edits_keep_unshown_fields)
	_check("promotions/coupon + delivery: kind-specific columns and locks", t_coupon_and_delivery)
	_check("mcp: matrix locks, preview_id enforced, apply", t_mcp_gateway)
	_check("review: NaN / fake dates / bad context / % > 100 / unknown targets refused", t_review_fixes_values_and_context)
	_check("review: rentability row save is one transaction", t_review_fixes_rentability_atomic)
	failed = [r for r in _results if not r[1]]
	print(f"\n{len(_results) - len(failed)}/{len(_results)} passed")
	if failed:
		raise SystemExit(1)
