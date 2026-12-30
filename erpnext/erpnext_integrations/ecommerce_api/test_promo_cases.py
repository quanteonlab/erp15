"""Run test_promo_cases.json against the server promotion engine.

bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_promo_cases.run
The browser engines run the same file: cd erpnext-ecommerce && npm run test:promotions
"""

import json
import os
from unittest.mock import patch

from frappe.utils import flt

BASE_RULE = {
	"disable": 0, "apply_on": "Item Code", "price_or_product_discount": "Price",
	"rate_or_discount": "Discount Percentage", "discount_percentage": 0, "discount_amount": 0, "rate": 0,
	"min_qty": 0, "max_qty": 0, "min_amt": 0, "max_amt": 0, "same_item": 0, "free_item": None, "free_qty": 0,
	"threshold_percentage": 80, "rule_description": "", "title": "Promo", "for_price_list": None,
	"applicable_items": ["A", "B", "C"], "applicable_groups": [], "applicable_brands": [],
}


def run():
	from erpnext.erpnext_integrations.ecommerce_api import api

	path = os.path.join(os.path.dirname(__file__), "test_promo_cases.json")
	with open(path) as f:
		cases = json.load(f)["cases"]
	failed = 0
	for case in cases:
		rules = [{**BASE_RULE, "name": f"R{i}", **r} for i, r in enumerate(case["rules"])]
		cart = [
			{"item_code": c[0], "qty": c[1], "rate": c[2], "amount": c[1] * c[2], **(c[3] if len(c) > 3 else {})}
			for c in case["cart"]
		]
		bundles = [
			{"new_item_code": b["sku"], "bundle_price": b["price"],
			 "components": [{"item_code": c[0], "qty": c[1]} for c in b["components"]]}
			for b in case.get("bundles", [])
		]
		with (
			patch.object(api, "get_active_promotions", lambda price_list=None: rules),
			patch.object(api, "_live_product_bundles", lambda price_list=None: bundles),
		):
			res = api.apply_cart_promotions(cart, payment_methods=case.get("pay"))
			got = {d["item_code"]: flt(d["discount_amount"], 2) for d in res["line_discounts"]}
		want = {k: flt(v, 2) for k, v in case["till"].items()}
		ok = got.keys() == want.keys() and all(abs(got[k] - want[k]) < 0.02 for k in want)
		failed += not ok
		print("PASS" if ok else "FAIL", case["id"], "" if ok else f"want {want} got {got}")
	print(f"{len(cases) - failed}/{len(cases)}")
	failed += _run_money_checks(api)
	failed += _run_box_checks(api)
	assert not failed, f"{failed} promotion case(s) failed"


def _run_money_checks(api) -> int:
	"""Storefront price floor, sale total rounding and coupon counting (nothing is committed)."""
	import frappe

	from erpnext.erpnext_integrations.ecommerce_api import company_context

	prices = {"A": 200.0, "B": 50.0}
	promo = {"A": {"rate": 160.0, "promo": "R", "label": ""}}

	def refused(rows, shop=True) -> bool:
		with (
			patch.object(company_context, "is_anonymous_shop_request", lambda: shop),
			patch.object(api, "get_item_price", lambda code, pl, customer=None: prices.get(code, 0)),
			patch.object(api, "promo_net_rates", lambda lines, pl, customer=None: promo),
		):
			try:
				api._check_shop_rates(rows, "Standard Selling")
			except frappe.ValidationError:
				return True
		return False

	class Row(frappe._dict):
		pass

	class Invoice(frappe._dict):
		def calculate_taxes_and_totals(self):
			self.grand_total = flt(sum(flt(r.rate * r.qty, 2) for r in self["items_"]) - flt(self.discount_amount), 2)

		@property
		def items(self):
			return self["items_"]

	def absorbed(rate, qty, total) -> float:
		inv = Invoice(items_=[Row(rate=rate, qty=qty)])
		inv.calculate_taxes_and_totals()
		api._absorb_rate_rounding(inv, total)
		return inv.grand_total

	def coupon_counted() -> bool:
		code = frappe.db.get_value("Coupon Code", {}, "name")
		if not code:
			return True
		before = flt(frappe.db.get_value("Coupon Code", code, "used"))
		for dirty in (None, "", "null", "NO-SUCH-COUPON"):
			api._count_pos_coupon_use(dirty)
		api._count_pos_coupon_use(code)
		after = flt(frappe.db.get_value("Coupon Code", code, "used"))
		frappe.db.rollback()
		return after == before + 1

	checks = {
		"shop: promotion price accepted": not refused([{"item_code": "A", "qty": 2, "rate": 160}]),
		"shop: below the promotion refused": refused([{"item_code": "A", "qty": 2, "rate": 150}]),
		"shop: below list refused": refused([{"item_code": "B", "qty": 1, "rate": 1}]),
		"shop: rate 0 means list price": not refused([{"item_code": "B", "qty": 1, "rate": 0}]),
		"shop: negative rate refused": refused([{"item_code": "B", "qty": 1, "rate": -1}]),
		"shop: qty 0 refused": refused([{"item_code": "B", "qty": 0, "rate": 50}]),
		"staff: any price accepted": not refused([{"item_code": "B", "qty": 1, "rate": 1}], shop=False),
		"rounding: down": absorbed(33.34, 300, 10001) == 10001,
		"rounding: up": absorbed(33.33, 300, 10000) == 10000,
		"rounding: a real difference is left alone": absorbed(30, 300, 10000) == 9000,
		"coupon: counted once, dirty codes ignored": coupon_counted(),
	}
	for label, ok in checks.items():
		print("PASS" if ok else "FAIL", label)
	return sum(not ok for ok in checks.values())


def _run_box_checks(api) -> int:
	"""Full boxes in a shop order cost the linked box's price."""
	import frappe

	from erpnext.erpnext_integrations.ecommerce_api import company_context

	def priced(qty, box=45000.0, pct=0, bundles=(), sent=None):
		prices = {"A": 5500.0, "AC": box}
		rules = [{**BASE_RULE, "name": "R0", "discount_percentage": pct}] if pct else []
		with (
			patch.object(company_context, "is_anonymous_shop_request", lambda: True),
			patch.object(api, "get_item_price", lambda code, pl, customer=None: prices.get(code, 0)),
			patch.object(api, "_linked_boxes", lambda codes: {"A": ("AC", 10.0)} if "A" in codes else {}),
			patch.object(api, "get_active_promotions", lambda price_list=None: rules),
			patch.object(api, "_live_product_bundles", lambda price_list=None: list(bundles)),
		):
			if sent is None:
				hit = api.promo_net_rates([{"item_code": "A", "qty": qty, "rate": 5500.0}], "Standard Selling")
				return (hit.get("A") or {}).get("rate", 5500.0)
			try:
				api._check_shop_rates([{"item_code": "A", "qty": qty, "rate": sent}], "Standard Selling")
			except frappe.ValidationError:
				return False
			return True

	combo = {"new_item_code": "K", "bundle_price": 40000, "components": [{"item_code": "A", "qty": 10}]}
	checks = {
		"box: below one box stays at list": priced(9) == 5500,
		"box: one full box costs the box price": priced(10) == 4500,
		"box: loose units stay at list": priced(12) == 4666.67,
		"box: two boxes": priced(20) == 4500,
		"box: a dearer box is ignored": priced(10, box=60000.0) == 5500,
		"box: an unpriced box is ignored": priced(10, box=0.0) == 5500,
		"box: beats a smaller promotion": priced(10, pct=10) == 4500,
		"box: a better promotion wins": priced(10, pct=50) == 2750,
		"box: its units are not reused by a combo": priced(10, bundles=[combo]) == 4500,
		"box: shop accepts the box price": priced(10, sent=4500),
		"box: shop refuses it below one box": not priced(9, sent=4500),
		"box: lookup runs on real items": isinstance(api._linked_boxes(["NO-SUCH-ITEM"]), dict),
	}
	for label, ok in checks.items():
		print("PASS" if ok else "FAIL", label)
	return sum(not ok for ok in checks.values())
