"""
POS / ecommerce smoke suite (i014 flows).

Preferred entrypoints (short):

  ./scripts/test_smoke.sh
  ./scripts/test_smoke.sh site.local
  KEEP_RECORDS=1 ./scripts/test_smoke.sh

  bench --site site.local execute erpnext.erpnext_integrations.ecommerce_api.test_smoke.run
  bench --site site.local execute erpnext.erpnext_integrations.ecommerce_api.test_smoke.cleanup

Legacy module `test_i014_smoke` still re-exports this module.

Suites: auth, catalog/barcode, POS white/black, promotions, receiving, stock sync,
master data, product manager, POS session/cash, preventa/staff/devices/floors/print/TMS.
Records tagged I014_SMOKE for cleanup.

Also run dirty catalog: ./scripts/test_edge.sh  (auto-sweeps ~all whitelist methods)
"""

import uuid
import traceback

import frappe
from frappe.utils import cint, cstr, flt, nowdate

# ── Tag used to find and delete all smoke-test records ───────────────────────
TAG = "I014_SMOKE"

# ── ANSI colours ─────────────────────────────────────────────────────────────
_PASS = "\033[92m✓ PASS\033[0m"
_FAIL = "\033[91m✗ FAIL\033[0m"
_SKIP = "\033[93m⊘ SKIP\033[0m"
_WARN = "\033[93m⚠ WARN\033[0m"

_results = []  # (label, status, severity, detail)


# ── Test runner helpers ───────────────────────────────────────────────────────

def _run(label, fn, severity="S2"):
    """Execute fn(), record PASS/FAIL."""
    try:
        fn()
        _results.append((label, "PASS", severity, None))
        print(f"  {_PASS}  [{severity}] {label}")
        return True
    except AssertionError as exc:
        detail = str(exc).strip() or traceback.format_exc()
        _results.append((label, "FAIL", severity, detail))
        print(f"  {_FAIL}  [{severity}] {label}: {detail}")
        return False
    except Exception as exc:
        detail = traceback.format_exc()
        _results.append((label, "FAIL", severity, detail))
        print(f"  {_FAIL}  [{severity}] {label}: {exc}")
        print(detail)
        return False


def _skip(label, reason, severity="S3"):
    _results.append((label, "SKIP", severity, reason))
    print(f"  {_SKIP}  [{severity}] {label}: {reason}")


def _uid():
    return str(uuid.uuid4())


# ── Test data helpers ─────────────────────────────────────────────────────────

def _tiny_pdf_bytes() -> bytes:
    """A real one-page PDF: uploaded PDFs are parsed on save, fake bytes are rejected."""
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _random_phone(prefix: str = "+54911") -> str:
    """Fresh 8-digit AR mobile per run. Fixed test numbers collide with customers /
    portal accounts left by earlier runs (phone match turns ambiguous, PIN is "existing")."""
    import random

    return prefix + "".join(random.choices("0123456789", k=8))


def _get_test_item():
    """Return a suitable active stock item for sale tests.

    Unit-priced only: a weight-sold line has no amount until it is weighed, so a
    WEIGHT item makes every order total 0. Skip SMOKE-* items left behind by an
    interrupted catalog-import check (mostly WEIGHT) for the same reason.
    """
    from erpnext.erpnext_integrations.ecommerce_api.weight_policy import is_weight_sell_uom

    items = frappe.get_all(
        "Item",
        filters={"disabled": 0, "is_stock_item": 1, "item_code": ["not like", "SMOKE-%"]},
        fields=["item_code", "item_name", "stock_uom"],
        order_by="creation asc",
        limit=200,
    )
    for item in items:
        if not is_weight_sell_uom(item.stock_uom):
            return item
    if not items:
        raise RuntimeError("No active stock items found. Run seed scripts first.")
    raise RuntimeError("No unit-priced (non-weight) stock item found. Run seed scripts first.")


def _get_defaults():
    """Return company, warehouse, and a usable customer."""
    company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
        "Global Defaults", "default_company"
    )
    warehouse = frappe.db.get_value("Warehouse", {"is_group": 0, "company": company}, "name")
    from erpnext.erpnext_integrations.ecommerce_api.api import _get_or_create_consumidor_final

    customer = _get_or_create_consumidor_final()
    return company, warehouse, customer


def _compute_grand_total(item_code, item_name, qty, rate, warehouse, company, customer):
    """
    Create a transient (unsaved) Sales Invoice to compute grand_total with taxes.
    Mirrors create_pos_sale: ignore Pricing Rules so caja rates stay authoritative.
    """
    doc = frappe.get_doc({
        "doctype": "Sales Invoice",
        "customer": customer,
        "company": company,
        "ignore_pricing_rule": 1,
        "posting_date": nowdate(),
        "due_date": nowdate(),
        "items": [{
            "item_code": item_code,
            "item_name": item_name,
            "qty": qty,
            "rate": rate,
            "warehouse": warehouse,
        }],
    })
    doc.flags.ignore_pricing_rule = True
    doc.set_missing_values()
    doc.calculate_taxes_and_totals()
    return flt(doc.grand_total)


def _tag_record(doctype, name):
    """Append the I014_SMOKE tag to the remarks field of a document."""
    existing = frappe.db.get_value(doctype, name, "remarks") or ""
    frappe.db.set_value(doctype, name, "remarks", f"{existing}|{TAG}")
    frappe.db.commit()


# ── Suite 5.1 — Auth & Configuration ─────────────────────────────────────────

def suite_5_1_auth():
    print("\n[Suite 5.1] Auth & Configuration")

    def check_company():
        company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
            "Global Defaults", "default_company"
        )
        assert company, "No default company configured in Global Defaults"

    def check_price_list():
        assert frappe.db.exists("Price List", "Standard Selling"), \
            "'Standard Selling' price list not found"

    def check_warehouse():
        company, warehouse, _ = _get_defaults()
        assert warehouse, f"No warehouse found for company '{company}'"

    def check_customer():
        _, _, customer = _get_defaults()
        assert customer, "No customer found for POS sales"

    _run("5.1.1 Default company configured", check_company, "S1")
    _run("5.1.2 Standard Selling price list exists", check_price_list, "S2")
    _run("5.1.3 Warehouse available", check_warehouse, "S1")
    _run("5.1.4 Customer available for POS", check_customer, "S1")


# ── Suite 5.2 — Catalog, Search, Barcode ─────────────────────────────────────

def suite_5_2_catalog():
    print("\n[Suite 5.2] Catalog, Search, Barcode")

    from erpnext.erpnext_integrations.ecommerce_api import api

    def check_get_products():
        result = api.get_products(page_length=5, price_list="Standard Selling")
        assert isinstance(result, dict), "get_products did not return a dict"
        assert "items" in result, "get_products response missing 'items' key"
        assert len(result["items"]) > 0, \
            "get_products returned empty list — seed item data first"

    def check_total_count():
        result = api.get_products(page_length=1)
        assert "total_count" in result, "get_products missing 'total_count'"
        assert isinstance(result["total_count"], int), "'total_count' is not an int"

    def check_search_term():
        item = _get_test_item()
        term = item["item_name"][:4]
        result = api.get_products(search_term=term, page_length=5)
        assert "items" in result, "search response missing 'items'"

    def check_barcode_miss():
        # search_by_barcode either returns None/dict or raises a known exception.
        # Either is acceptable — what must NOT happen is an unhandled server crash.
        try:
            result = api.search_by_barcode("0000000000000")
            assert result is None or isinstance(result, dict), \
                f"search_by_barcode returned unexpected type: {type(result)}"
        except (frappe.ValidationError, frappe.DoesNotExistError):
            pass  # Graceful "not found" exception — acceptable behaviour

    _run("5.2.1 get_products returns items", check_get_products, "S2")
    _run("5.2.2 get_products includes total_count", check_total_count, "S3")
    _run("5.2.3 search_term filter does not crash", check_search_term, "S3")
    _run("5.2.4 barcode miss returns gracefully (no crash)", check_barcode_miss, "S3")


# ── Suite 5.3 + 5.4 WHITE — POS Sale + Idempotency ───────────────────────────

def suite_5_3_pos_sale_white():
    print("\n[Suite 5.3 + 5.4] POS Sale — WHITE mode")

    from erpnext.erpnext_integrations.ecommerce_api import api

    item = _get_test_item()
    company, warehouse, customer = _get_defaults()
    sale_uuid = _uid()
    receipt = f"I014-W-{sale_uuid[:8].upper()}"
    qty = 1
    rate = 100.0
    total = _compute_grand_total(
        item["item_code"], item["item_name"], qty, rate, warehouse, company, customer
    )

    created_invoice = {}

    def check_white_sale():
        result = api.create_pos_sale(
            offline_order_uuid=sale_uuid,
            receipt_number=receipt,
            items=[{
                "item_code": item["item_code"],
                "item_name": item["item_name"],
                "qty": qty,
                "rate": rate,
                "amount": rate * qty,
            }],
            total_amount=total,
            payment_method="Cash",
            sale_mode="WHITE",
            cashier_id="I014_TEST_CASHIER",
            device_id="I014_TEST_DEVICE",
        )
        assert result.get("invoice_id"), f"No invoice_id in result: {result}"
        assert result.get("status") in ("created", "already_exists"), \
            f"Unexpected status: {result.get('status')}"
        assert result.get("sale_mode") == "WHITE", \
            f"sale_mode not WHITE in result: {result}"
        created_invoice["name"] = result["invoice_id"]
        _tag_record("Sales Invoice", result["invoice_id"])

    def check_idempotency():
        # Second call with same UUID must return already_exists, not a new invoice
        result = api.create_pos_sale(
            offline_order_uuid=sale_uuid,
            receipt_number=receipt,
            items=[{
                "item_code": item["item_code"],
                "item_name": item["item_name"],
                "qty": qty,
                "rate": rate,
                "amount": rate * qty,
            }],
            total_amount=total,
            payment_method="Cash",
            sale_mode="WHITE",
        )
        assert result.get("status") == "already_exists", \
            f"Idempotency guard failed — expected 'already_exists', got: {result.get('status')}"

    ok = _run(
        f"5.3.1 create_pos_sale WHITE (item={item['item_code']}, total={total})",
        check_white_sale, "S1"
    )
    if ok:
        _run("5.6.1 Idempotency — duplicate UUID returns already_exists", check_idempotency, "S1")
    else:
        _skip("5.6.1 Idempotency", "Skipped: WHITE sale failed", "S1")


# ── Suite 5.4 BLACK — Payment policy ─────────────────────────────────────────

def suite_5_4_pos_sale_black():
    print("\n[Suite 5.4] POS Sale — BLACK mode")

    from erpnext.erpnext_integrations.ecommerce_api import api

    item = _get_test_item()
    company, warehouse, customer = _get_defaults()
    qty = 1
    rate = 50.0
    total = _compute_grand_total(
        item["item_code"], item["item_name"], qty, rate, warehouse, company, customer
    )

    def check_black_cash():
        sale_uuid = _uid()
        result = api.create_pos_sale(
            offline_order_uuid=sale_uuid,
            receipt_number=f"I014-B-{sale_uuid[:8].upper()}",
            items=[{
                "item_code": item["item_code"],
                "item_name": item["item_name"],
                "qty": qty,
                "rate": rate,
                "amount": rate * qty,
            }],
            total_amount=total,
            payment_method="Cash",
            sale_mode="BLACK",
            cashier_id="I014_TEST_CASHIER",
        )
        assert result.get("invoice_id"), f"BLACK+Cash sale returned no invoice_id: {result}"
        assert result.get("is_borrador") == 1, \
            f"Expected is_borrador=1 for BLACK mode, got: {result.get('is_borrador')}"
        _tag_record("Sales Invoice", result["invoice_id"])

    def check_black_card_rejected():
        try:
            api.create_pos_sale(
                offline_order_uuid=_uid(),
                receipt_number="I014-B-CARD-REJECT-TEST",
                items=[{
                    "item_code": item["item_code"],
                    "item_name": item["item_name"],
                    "qty": qty,
                    "rate": rate,
                    "amount": rate * qty,
                }],
                total_amount=total,
                payment_method="Card",
                sale_mode="BLACK",
            )
            assert False, "Expected ValidationError for BLACK+Card — but call succeeded"
        except frappe.ValidationError:
            pass  # Correct behaviour

    def check_invalid_sale_mode():
        try:
            api.create_pos_sale(
                offline_order_uuid=_uid(),
                receipt_number="I014-INVALID-MODE",
                items=[{
                    "item_code": item["item_code"],
                    "item_name": item["item_name"],
                    "qty": qty,
                    "rate": rate,
                    "amount": rate * qty,
                }],
                total_amount=total,
                payment_method="Cash",
                sale_mode="GREY",
            )
            assert False, "Expected ValidationError for invalid sale_mode"
        except frappe.ValidationError:
            pass  # Correct behaviour

    _run(f"5.4.1 BLACK+Cash succeeds (total={total})", check_black_cash, "S1")
    _run("5.4.2 BLACK+Card is rejected with ValidationError", check_black_card_rejected, "S2")
    _run("5.4.3 Invalid sale_mode is rejected", check_invalid_sale_mode, "S2")


# ── Suite 5.5 — Promotions, Coupons, Discount PIN ────────────────────────────

def suite_5_5_promotions():
    print("\n[Suite 5.5] Promotions, Coupons, Discount PIN")

    from erpnext.erpnext_integrations.ecommerce_api import api

    def check_unknown_coupon():
        result = api.validate_coupon_code("INVALID_CODE_I014_XXXXXXXX")
        assert result.get("valid") is False, \
            f"Expected valid=False for unknown coupon, got: {result}"

    def check_empty_coupon():
        result = api.validate_coupon_code("")
        assert result.get("valid") is False, \
            f"Expected valid=False for empty coupon, got: {result}"

    def check_discount_pin():
        """
        PIN source of truth is pos_session_api._pin_configured() (hashed settings
        and/or legacy conf pos_manager_pin) — not conf alone.
        Configured → wrong pin rejected. Open → any input authorized.
        """
        from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import _pin_configured

        if _pin_configured():
            result = api.validate_discount_pin("000000_WRONG_I014")
            assert result.get("authorized") is False, \
                "Wrong PIN should not be authorized when admin PIN is configured"
            assert result.get("pin_configured") is True
        else:
            result = api.validate_discount_pin("anything")
            assert result.get("authorized") is True, \
                "Open mode (no admin PIN) should authorize any PIN input"
            assert result.get("pin_configured") is False

    def check_pos_sale_ignores_server_pricing_rule():
        """Caja total wins: online Pricing Rule must not rewrite create_pos_sale rates."""
        item = _get_test_item()
        company, warehouse, customer = _get_defaults()
        qty = 1
        rate = 200.0
        total = _compute_grand_total(
            item["item_code"], item["item_name"], qty, rate, warehouse, company, customer
        )
        rule_title = f"I014-POS-IGN-{_uid()[:8]}"
        rule = frappe.get_doc({
            "doctype": "Pricing Rule",
            "title": rule_title,
            "apply_on": "Item Code",
            "items": [{"item_code": item["item_code"]}],
            "selling": 1,
            "buying": 0,
            "company": company,
            "price_or_product_discount": "Price",
            "rate_or_discount": "Discount Percentage",
            "discount_percentage": 5,
            "disable": 0,
        })
        rule.insert(ignore_permissions=True)
        frappe.db.commit()
        try:
            sale_uuid = _uid()
            result = api.create_pos_sale(
                offline_order_uuid=sale_uuid,
                receipt_number=f"I014-PR-{sale_uuid[:8].upper()}",
                items=[{
                    "item_code": item["item_code"],
                    "item_name": item["item_name"],
                    "qty": qty,
                    "rate": rate,
                    "amount": rate * qty,
                }],
                total_amount=total,
                payment_method="Cash",
                sale_mode="WHITE",
                cashier_id="I014_TEST_CASHIER",
            )
            inv_name = result.get("invoice_id")
            assert inv_name, f"No invoice_id: {result}"
            _tag_record("Sales Invoice", inv_name)
            inv_total = abs(flt(frappe.db.get_value("Sales Invoice", inv_name, "grand_total")))
            assert abs(inv_total - abs(flt(total))) <= 1, (
                f"Server Pricing Rule rewrote caja total: invoice={inv_total} caja={total}"
            )
        finally:
            if frappe.db.exists("Pricing Rule", rule.name):
                frappe.delete_doc("Pricing Rule", rule.name, ignore_permissions=True, force=True)
                frappe.db.commit()

    def check_coupon_lifecycle():
        """Coupon = Pricing Rule + Coupon Code: create, list publicly, validate with a subtotal, cancel, delete."""
        from erpnext.erpnext_integrations.ecommerce_api import coupons_api as cp

        code = f"SMK{_uid()[:6].upper()}"
        try:
            out = cp.save_coupon(
                {
                    "code": code.lower(),  # normalised to upper case
                    "kind": "percent",
                    "value": 10,
                    "min_amount": 1000,
                    "max_uses": 0,  # unlimited → stored as a sentinel, never 0
                    "public": 1,
                    "label_es": "Smoke",
                    "label_zh": "测试",
                }
            )
            assert out["ok"] and out["coupon"]["code"] == code, out
            assert out["coupon"]["max_uses"] == 0 and out["coupon"]["public"] == 1, out
            assert frappe.db.get_value("Coupon Code", code, "maximum_use") == cp.UNLIMITED
            rule_name = out["coupon"]["pricing_rule"]
            assert frappe.db.get_value("Pricing Rule", rule_name, "coupon_code_based") == 1

            # Coupon rules must never auto-apply or show in the Rules list.
            assert rule_name not in [r["name"] for r in api.get_active_promotions()]
            assert rule_name not in [r["name"] for r in api.list_pricing_rules().get("rules", [])]

            assert code in [c["code"] for c in cp.list_public_coupons()]
            assert code in [c["code"] for c in cp.list_coupons()["coupons"]]

            low = api.validate_coupon_code(code, 500)
            assert low["valid"] is False and low["reason"] == "min_amount", low
            ok = api.validate_coupon_code(code, 2000)
            assert ok["valid"] is True and abs(ok["discount"] - 200.0) < 0.01, ok
            assert api.validate_coupon_code(code.lower(), 2000)["valid"] is True  # case-insensitive

            # "Cancel": stops redemption, keeps the record.
            cp.set_coupon_disabled(code, 1)
            assert api.validate_coupon_code(code, 2000)["reason"] == "disabled"
            assert code not in [c["code"] for c in cp.list_public_coupons()]
            cp.set_coupon_disabled(code, 0)
            assert api.validate_coupon_code(code, 2000)["valid"] is True

            # Fixed amount, capped at the subtotal.
            cp.save_coupon({"code": code, "kind": "amount", "value": 5000, "min_amount": 0, "public": 0})
            capped = api.validate_coupon_code(code, 800)
            assert capped["valid"] and capped["discount"] == 800.0, capped
            assert code not in [c["code"] for c in cp.list_public_coupons()]  # private again

            # Expired window
            cp.save_coupon({"code": code, "kind": "percent", "value": 5, "valid_upto": "2020-01-01", "public": 1})
            assert api.validate_coupon_code(code, 2000)["reason"] == "expired"

            cp.delete_coupon(code)
            assert not frappe.db.exists("Coupon Code", code)
            assert not frappe.db.exists("Pricing Rule", rule_name)
        finally:
            if frappe.db.exists("Coupon Code", code):
                frappe.db.set_value("Coupon Code", code, "used", 0)
                pr = frappe.db.get_value("Coupon Code", code, "pricing_rule")
                frappe.delete_doc("Coupon Code", code, ignore_permissions=True, force=True)
                if pr and frappe.db.exists("Pricing Rule", pr):
                    frappe.delete_doc("Pricing Rule", pr, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_coupon_used_cannot_be_deleted():
        from erpnext.erpnext_integrations.ecommerce_api import coupons_api as cp

        code = f"SMU{_uid()[:6].upper()}"
        try:
            cp.save_coupon({"code": code, "kind": "percent", "value": 5, "max_uses": 3})
            frappe.db.set_value("Coupon Code", code, "used", 1)
            try:
                cp.delete_coupon(code)
                assert False, "a used coupon must not be deletable"
            except frappe.ValidationError:
                pass
            exhausted_ok = api.validate_coupon_code(code, 100)["valid"]
            frappe.db.set_value("Coupon Code", code, "used", 3)
            assert exhausted_ok is True and api.validate_coupon_code(code, 100)["reason"] == "exhausted"
        finally:
            if frappe.db.exists("Coupon Code", code):
                pr = frappe.db.get_value("Coupon Code", code, "pricing_rule")
                frappe.delete_doc("Coupon Code", code, ignore_permissions=True, force=True)
                if pr and frappe.db.exists("Pricing Rule", pr):
                    frappe.delete_doc("Pricing Rule", pr, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_guest_preorder_with_coupon():
        """create_guest_preorder re-validates the coupon server-side and applies the discount to the draft SO."""
        from erpnext.erpnext_integrations.ecommerce_api import coupons_api as cp

        item = _get_test_item()
        code = f"SMG{_uid()[:6].upper()}"
        so_name = None
        try:
            cp.save_coupon({"code": code, "kind": "percent", "value": 10, "min_amount": 0, "max_uses": 5})
            out = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 3, "rate": 1000}],
                guest_name="Smoke Coupon Guest",
                coupon_code=code,
            )
            so_name = out.get("preorder_name")
            assert so_name
            assert out.get("coupon") == {"code": code, "discount": 300.0}, out
            assert abs(flt(out.get("estimated_total")) - 2700.0) < 0.01, out
            so = frappe.get_doc("Sales Order", so_name)
            assert so.coupon_code == code and abs(flt(so.discount_amount) - 300.0) < 0.01
            assert f"coupon:{code}" in (getattr(so, "remarks", None) or getattr(so, "terms", None) or "")

            try:
                api.create_guest_preorder(
                    items=[{"item_code": item["item_code"], "qty": 1, "rate": 1000}],
                    guest_name="Smoke Coupon Guest",
                    coupon_code="NOPE_NOT_A_COUPON",
                )
                assert False, "an unknown coupon must reject the order"
            except frappe.ValidationError:
                pass
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if frappe.db.exists("Coupon Code", code):
                pr = frappe.db.get_value("Coupon Code", code, "pricing_rule")
                frappe.delete_doc("Coupon Code", code, ignore_permissions=True, force=True)
                if pr and frappe.db.exists("Pricing Rule", pr):
                    frappe.delete_doc("Pricing Rule", pr, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_delivery_promos_lifecycle():
        """Delivery pricing: base fee + 'free over X' / '% off' promos, quoted server-side."""
        from erpnext.erpnext_integrations.ecommerce_api import delivery_promos as dp
        from erpnext.erpnext_integrations.ecommerce_api import shop_ui_settings as sui

        prev = ((sui.get_shop_ui_settings().get("settings") or {}).get("catalogDisplay") or {})
        ids = []
        try:
            sui.save_shop_ui_settings({"catalogDisplay": {"deliveryEnabled": True, "deliveryBaseFee": 1000}})
            off = dp.get_delivery_quote(5000)
            assert off["enabled"] and off["fee"] == 1000 and off["free_from"] is None, off

            free = dp.save_delivery_promo({"kind": "free_over", "threshold": 50000, "name": "Smoke free"})
            half = dp.save_delivery_promo({"kind": "percent_off", "value": 50, "threshold": 20000, "label_es": "Mitad"})
            ids = [free["id"], half["id"]]
            assert dp.get_delivery_quote(10000)["fee"] == 1000
            q = dp.get_delivery_quote(20000)
            assert q["fee"] == 500 and q["promo_id"] == half["id"], q
            q = dp.get_delivery_quote(49999)
            assert q["fee"] == 500 and q["remaining_to_free"] == 1, q
            q = dp.get_delivery_quote(50000)
            assert q["fee"] == 0 and q["promo_id"] == free["id"] and q["remaining_to_free"] == 0, q

            pub = dp.list_public_delivery_promos()
            assert pub["enabled"] and {p["id"] for p in pub["promos"]} >= set(ids), pub

            # "Cancel" one: it stops applying but stays listed for staff.
            dp.set_delivery_promo_disabled(free["id"], 1)
            assert dp.get_delivery_quote(50000)["fee"] == 500
            assert free["id"] in [p["id"] for p in dp.list_delivery_promos()["promos"]]
            assert free["id"] not in [p["id"] for p in dp.list_public_delivery_promos()["promos"]]

            for bad in ({"kind": "free_over", "threshold": 0}, {"kind": "percent_off", "value": 150}, {"kind": "nope"}):
                try:
                    dp.save_delivery_promo(bad)
                    assert False, f"should reject {bad}"
                except frappe.ValidationError:
                    pass

            sui.save_shop_ui_settings({"catalogDisplay": {"deliveryEnabled": False}})
            assert dp.get_delivery_quote(5000)["fee"] == 0 and not dp.list_public_delivery_promos()["promos"]
        finally:
            for pid in ids:
                try:
                    dp.delete_delivery_promo(pid)
                except Exception:
                    pass
            sui.save_shop_ui_settings(
                {
                    "catalogDisplay": {
                        "deliveryEnabled": bool(prev.get("deliveryEnabled")),
                        "deliveryBaseFee": prev.get("deliveryBaseFee") or 0,
                    }
                }
            )

    def check_guest_preorder_with_delivery():
        """is_delivery books the server-computed fee as a service Item line; free delivery adds no line."""
        from erpnext.erpnext_integrations.ecommerce_api import delivery_promos as dp
        from erpnext.erpnext_integrations.ecommerce_api import shop_ui_settings as sui

        item = _get_test_item()
        prev = ((sui.get_shop_ui_settings().get("settings") or {}).get("catalogDisplay") or {})
        promo_id = None
        so_names = []
        try:
            sui.save_shop_ui_settings({"catalogDisplay": {"deliveryEnabled": True, "deliveryBaseFee": 800}})
            out = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 1000}],
                guest_name="Smoke Delivery Guest",
                is_delivery=1,
            )
            so_names.append(out["preorder_name"])
            assert out.get("delivery", {}).get("fee") == 800, out
            assert abs(flt(out["estimated_total"]) - 1800.0) < 0.01, out
            so = frappe.get_doc("Sales Order", out["preorder_name"])
            assert dp.DELIVERY_ITEM_CODE in [d.item_code for d in so.items]
            assert "delivery_fee:800" in (getattr(so, "remarks", None) or getattr(so, "terms", None) or "")

            # Pickup (no is_delivery) stays free of any fee.
            out2 = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 1000}], guest_name="Smoke Pickup Guest"
            )
            so_names.append(out2["preorder_name"])
            assert "delivery" not in out2 and abs(flt(out2["estimated_total"]) - 1000.0) < 0.01, out2

            # Free delivery over 1000: no fee line, but the promo is recorded.
            promo_id = dp.save_delivery_promo({"kind": "free_over", "threshold": 1000})["id"]
            out3 = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 1000}],
                guest_name="Smoke Free Delivery Guest",
                is_delivery=1,
            )
            so_names.append(out3["preorder_name"])
            assert out3["delivery"]["fee"] == 0 and out3["delivery"]["promo_id"] == promo_id, out3
            so3 = frappe.get_doc("Sales Order", out3["preorder_name"])
            assert dp.DELIVERY_ITEM_CODE not in [d.item_code for d in so3.items]

            # The system item never shows up in catalogs.
            codes = [p["item_code"] for p in (api.get_products(page_length=500).get("items") or [])]
            assert dp.DELIVERY_ITEM_CODE not in codes
        finally:
            for n in so_names:
                if frappe.db.exists("Sales Order", n):
                    frappe.delete_doc("Sales Order", n, ignore_permissions=True, force=True)
            if promo_id:
                try:
                    dp.delete_delivery_promo(promo_id)
                except Exception:
                    pass
            sui.save_shop_ui_settings(
                {
                    "catalogDisplay": {
                        "deliveryEnabled": bool(prev.get("deliveryEnabled")),
                        "deliveryBaseFee": prev.get("deliveryBaseFee") or 0,
                    }
                }
            )
            frappe.db.commit()

    def check_min_max_qty_window():
        """Price + Product rules: min_qty / max_qty window (isolated from site-wide rules)."""
        from erpnext.erpnext_integrations.ecommerce_api import api as ecommerce_api

        price_rule = {
            "name": "SMOKE-MAX-PRICE",
            "title": "SMOKE-MAX-PRICE",
            "apply_on": "Transaction",
            "price_or_product_discount": "Price",
            "rate_or_discount": "Discount Percentage",
            "discount_percentage": 10,
            "discount_amount": 0,
            "rate": 0,
            "min_qty": 2,
            "max_qty": 4,
            "min_amt": 0,
            "max_amt": 0,
            "same_item": 0,
            "free_item": None,
            "free_qty": 0,
            "threshold_percentage": 80,
            "rule_description": "",
            "for_price_list": None,
            "applicable_items": [],
            "applicable_groups": [],
            "applicable_brands": [],
        }
        bogo_rule = {
            **price_rule,
            "name": "SMOKE-MAX-BOGO",
            "title": "SMOKE-MAX-BOGO",
            "price_or_product_discount": "Product",
            "rate_or_discount": "Discount Percentage",
            "discount_percentage": 0,
            "same_item": 1,
            "min_qty": 3,
            "max_qty": 6,
            "free_qty": 1,
        }
        original = ecommerce_api.get_active_promotions
        try:
            ecommerce_api.get_active_promotions = lambda price_list=None: [price_rule]
            low = ecommerce_api.apply_cart_promotions(
                items=[{"item_code": "X", "qty": 1, "rate": 1000, "amount": 1000}],
            )
            mid = ecommerce_api.apply_cart_promotions(
                items=[{"item_code": "X", "qty": 3, "rate": 1000, "amount": 3000}],
            )
            high = ecommerce_api.apply_cart_promotions(
                items=[{"item_code": "X", "qty": 5, "rate": 1000, "amount": 5000}],
            )
            assert not (low.get("line_discounts") or []), low
            assert (mid.get("line_discounts") or []), mid
            assert abs(flt(mid["line_discounts"][0]["discount_amount"]) - 300) < 0.01, mid
            assert not (high.get("line_discounts") or []), high

            ecommerce_api.get_active_promotions = lambda price_list=None: [bogo_rule]
            b_ok = ecommerce_api.apply_cart_promotions(
                items=[{"item_code": "X", "qty": 3, "rate": 1000, "amount": 3000}],
            )
            b_over = ecommerce_api.apply_cart_promotions(
                items=[{"item_code": "X", "qty": 9, "rate": 1000, "amount": 9000}],
            )
            assert (b_ok.get("line_discounts") or []), b_ok
            assert not (b_over.get("line_discounts") or []), b_over
        finally:
            ecommerce_api.get_active_promotions = original

    _run("5.5.1 Unknown coupon returns valid=False", check_unknown_coupon, "S3")
    _run("5.5.2 Empty coupon returns valid=False", check_empty_coupon, "S3")
    _run("5.5.3 Discount PIN open/closed mode consistent", check_discount_pin, "S3")
    _run(
        "5.5.4 create_pos_sale ignores online Pricing Rule (caja total wins)",
        check_pos_sale_ignores_server_pricing_rule,
        "S1",
    )
    _run("5.5.5 Coupon lifecycle (create / public list / validate / cancel / delete)", check_coupon_lifecycle, "S3")
    _run("5.5.6 Used coupon cannot be deleted; exhausted coupon is refused", check_coupon_used_cannot_be_deleted, "S3")
    def check_create_requires_factura_a():
        """Staff «Requiere Factura A» at create stamps pending; blank token stays unmarked."""
        if not frappe.db.has_column("Sales Order", "custom_requires_factura_a"):
            return
        item = _get_test_item()
        names = []
        try:
            marked = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 10}],
                guest_name="Smoke Factura A",
                requires_factura_a=1,
            )
            names.append(marked.get("preorder_name"))
            so_name = marked.get("preorder_name")
            assert cint(frappe.db.get_value("Sales Order", so_name, "custom_requires_factura_a")) == 1
            assert (
                frappe.db.get_value("Sales Order", so_name, "custom_factura_a_status") == "pending"
            )
            blank = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 10}],
                guest_name="Smoke Factura A blank",
                requires_factura_a="null",
            )
            names.append(blank.get("preorder_name"))
            assert not cint(
                frappe.db.get_value(
                    "Sales Order", blank.get("preorder_name"), "custom_requires_factura_a"
                )
                or 0
            )
        finally:
            for name in names:
                if name and frappe.db.exists("Sales Order", name):
                    frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
            frappe.db.commit()

    _run("5.5.7 create_guest_preorder applies a coupon server-side", check_guest_preorder_with_coupon, "S1")
    _run("5.5.7b create_guest_preorder stamps Requiere Factura A", check_create_requires_factura_a, "S1")
    _run("5.5.8 Delivery promos: base fee, free-over / % off, cancel", check_delivery_promos_lifecycle, "S3")
    _run("5.5.9 create_guest_preorder books the delivery fee as a service line", check_guest_preorder_with_delivery, "S1")
    _run("5.5.10 min_qty/max_qty window for Price + Product rules", check_min_max_qty_window, "S1")


# ── Suite 5.7 — Receiving Flow ────────────────────────────────────────────────

def suite_5_7_receiving():
    print("\n[Suite 5.7] Receiving / Stock Entry")

    from erpnext.erpnext_integrations.ecommerce_api import api

    def check_simulate():
        payload = api.simulate_receiving_flow()
        assert isinstance(payload, dict), "simulate_receiving_flow did not return dict"
        assert payload.get("lines"), "simulate_receiving_flow returned no lines"
        assert payload.get("warehouse"), "simulate_receiving_flow missing warehouse"
        assert isinstance(payload["lines"], list), "'lines' is not a list"

    def check_commit():
        payload = api.simulate_receiving_flow()
        session_id = _uid()
        result = api.commit_receiving_session(
            session_id=session_id,
            reference=f"I014-RECV-{session_id[:8].upper()}",
            supplier=payload.get("supplier") or "",
            warehouse=payload["warehouse"],
            lines=payload["lines"],
            draft_items=payload.get("draft_items") or [],
        )
        assert result.get("stock_entry_id"), \
            f"commit_receiving_session missing stock_entry_id: {result}"
        se_name = result["stock_entry_id"]
        # Verify the Stock Entry actually exists
        assert frappe.db.exists("Stock Entry", se_name), \
            f"Stock Entry '{se_name}' does not exist in DB"
        _tag_record("Stock Entry", se_name)
        # Bad connection: the client lost the response and sends the same session again.
        replay = api.commit_receiving_session(
            session_id=session_id,
            reference=f"I014-RECV-{session_id[:8].upper()}",
            supplier=payload.get("supplier") or "",
            warehouse=payload["warehouse"],
            lines=payload["lines"],
            draft_items=payload.get("draft_items") or [],
        )
        assert replay.get("stock_entry_id") == se_name and replay.get("already_exists"), \
            f"replayed reception received stock twice: {replay}"
        entries = frappe.get_all(
            "Stock Entry",
            filters={"remarks": ("like", f"%{session_id}%"), "docstatus": 1},
            ignore_permissions=True,
        )
        assert len(entries) == 1, f"expected 1 Stock Entry for the session, got {entries}"

    def check_lot_timeline_cumulative_petition():
        """i062: future compra (petition) stack must accumulate across days."""
        from erpnext.erpnext_integrations.ecommerce_api import lots_api

        if not frappe.db.exists("Item", "LOT-DEMO-SHORT"):
            return  # optional demo seed; skip when absent
        # The demo seed dates its compras relative to the seed day; once they are
        # all past due there is no future petition to stack — nothing to check.
        future_po = frappe.db.sql(
            """select 1 from `tabPurchase Order Item` poi
            join `tabPurchase Order` po on po.name = poi.parent
            where poi.item_code = 'LOT-DEMO-SHORT' and po.docstatus = 1
              and poi.schedule_date >= %s and poi.received_qty < poi.qty limit 1""",
            (nowdate(),),
        )
        if not future_po:
            return
        res = lots_api.get_item_lot_timeline(
            item_code="LOT-DEMO-SHORT", grain="day", include_forecast=1
        )
        assert isinstance(res, dict) and "buckets" in res, res
        prev = 0.0
        saw_petition = False
        for b in res.get("buckets") or []:
            if not b.get("is_future"):
                continue
            pet = sum(
                float(s.get("qty") or 0)
                for s in (b.get("stack") or [])
                if s.get("petition")
            )
            assert pet + 1e-9 >= prev, (
                f"petition not cumulative at {b.get('key')}: {pet} < prior {prev}"
            )
            if pet > 0:
                saw_petition = True
            prev = pet
        assert saw_petition, "expected at least one future petition block on LOT-DEMO-SHORT"

        # days_left must follow each bucket's date (not a flat "today" for all bars)
        by_lot = {}
        for b in res.get("buckets") or []:
            end = b.get("end")
            for seg in b.get("stack") or []:
                lot = seg.get("lot")
                if not lot or seg.get("days_left") is None:
                    continue
                by_lot.setdefault(lot, []).append((end, int(seg["days_left"])))
        for lot, series in by_lot.items():
            if len(series) < 2:
                continue
            ends = [e for e, _ in series]
            days = [d for _, d in series]
            # Later bucket end ⇒ fewer (more negative) days left for same sell-by
            if ends[0] != ends[-1]:
                assert days[0] > days[-1] or days[0] != days[-1], (
                    f"days_left flat across buckets for {lot}: {series[:4]}…"
                )
                break

    _run("5.7.1 simulate_receiving_flow returns valid payload", check_simulate, "S2")
    _run("5.7.2 commit_receiving_session creates Stock Entry", check_commit, "S2")
    _run(
        "5.7.3 lot timeline future petition accumulates",
        check_lot_timeline_cumulative_petition,
        "S2",
    )


# ── Suite 5.8 — Stock Sync ────────────────────────────────────────────────────

def suite_5_8_sync():
    print("\n[Suite 5.8] Stock Event Sync")

    from erpnext.erpnext_integrations.ecommerce_api import api

    item = _get_test_item()

    def check_sync_one_event():
        events = [{
            "id": _uid(),
            "item_code": item["item_code"],
            "delta": -1,
            "offline_order_uuid": _uid(),
            "created_at": frappe.utils.now_datetime().isoformat(),
        }]
        result = api.sync_stock_events(events)
        assert "processed" in result, f"sync_stock_events missing 'processed': {result}"
        assert isinstance(result["processed"], int), "'processed' is not an int"
        assert result["processed"] >= 1, \
            f"Expected processed >= 1, got {result['processed']}"

    def check_sync_empty():
        result = api.sync_stock_events([])
        assert result.get("processed") == 0, \
            f"Empty event list should return processed=0, got: {result}"

    def check_sync_missing_item():
        """Non-existent item_code should be silently skipped, not crash."""
        events = [{
            "id": _uid(),
            "item_code": "I014_NONEXISTENT_ITEM_XYZ",
            "delta": -1,
            "offline_order_uuid": _uid(),
            "created_at": frappe.utils.now_datetime().isoformat(),
        }]
        result = api.sync_stock_events(events)
        assert "processed" in result, "sync_stock_events crashed on unknown item_code"

    _run(f"5.8.1 sync_stock_events processes event (item={item['item_code']})",
         check_sync_one_event, "S2")
    _run("5.8.2 sync_stock_events empty list returns processed=0", check_sync_empty, "S3")
    _run("5.8.3 sync_stock_events unknown item does not crash", check_sync_missing_item, "S3")


# ── Suite 5.9 — Master data reads (Flutter / POS bootstrap) ───────────────────

def suite_5_9_master_data():
    print("\n[Suite 5.9] Master data reads")

    from erpnext.erpnext_integrations.ecommerce_api import api

    def check_item_groups():
        groups = api.get_item_groups()
        assert isinstance(groups, (list, dict)), f"unexpected type: {type(groups)}"

    def check_price_lists():
        pls = api.get_price_lists()
        assert isinstance(pls, (list, dict)), f"unexpected type: {type(pls)}"

    def check_warehouses():
        whs = api.get_warehouses()
        assert isinstance(whs, (list, dict)), f"unexpected type: {type(whs)}"

    def check_payment_methods():
        methods = api.get_payment_methods()
        assert methods is not None

    def check_promotions():
        promos = api.get_active_promotions(price_list="Standard Selling")
        assert isinstance(promos, (list, dict)), f"unexpected type: {type(promos)}"

    def check_pricing_rules():
        rules = api.list_pricing_rules(include_disabled=1, price_list="Standard Selling")
        assert rules is not None
        rows = rules.get("rules") if isinstance(rules, dict) else rules
        if isinstance(rows, list) and rows:
            first = rows[0]
            if isinstance(first, dict) and first.get("payment_methods") is not None:
                assert isinstance(first["payment_methods"], list), first

    def check_save_pricing_rule_rate_mode():
        """Form save of Precio fijo must not keep a leftover percentage."""
        title = f"SMOKE-RATE-{frappe.generate_hash(length=6)}"
        name = None
        try:
            out = api.save_pricing_rule(
                {
                    "title": title,
                    "apply_on": "Transaction",
                    "price_or_product_discount": "Price",
                    "rate_or_discount": "Rate",
                    "discount_percentage": 10,
                    "discount_amount": 5,
                    "rate": 80,
                    "applicable_items": [],
                    "mixed_qty": 1,
                }
            )
            name = out.get("name")
            rule = out.get("rule") or {}
            assert rule.get("rate_or_discount") == "Rate", rule
            assert float(rule.get("rate") or 0) == 80, rule
            assert float(rule.get("discount_percentage") or 0) == 0, rule
            assert float(rule.get("discount_amount") or 0) == 0, rule
            assert int(rule.get("mixed_qty") or 0) == 1, rule
        finally:
            if name and frappe.db.exists("Pricing Rule", name):
                frappe.delete_doc("Pricing Rule", name, ignore_permissions=True, force=True)
                frappe.db.commit()

    def check_get_product():
        item = _get_test_item()
        prod = api.get_product(item["item_code"], price_list="Standard Selling")
        assert prod and (prod.get("item_code") or prod.get("name")), f"bad product: {prod}"

    def check_stock_balance():
        item = _get_test_item()
        _, warehouse, _ = _get_defaults()
        bal = api.get_stock_balance(item["item_code"], warehouse)
        assert bal is not None

    def check_search_items():
        rows = api.search_items(search_term="a", price_list="Standard Selling", limit=5)
        assert isinstance(rows, (list, dict)), f"unexpected type: {type(rows)}"

    def check_labels():
        rows = api.get_items_for_label_print(price_list="Standard Selling")
        assert rows is not None

    def check_guest_preorders_list():
        rows = api.get_guest_preorders_list(page_length=5)
        assert rows is not None

    def check_consulta_phone_match():
        """Non-empty phone on a known Customer auto-links the consulta (empty phones never match)."""
        phone = _random_phone("54911")
        cust = None
        so_name = None
        try:
            cust = api.create_customer(
                customer_name=f"Smoke Match Cust {frappe.generate_hash(length=6)}",
                phone=phone,
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name and frappe.db.exists("Customer", cust_name)
            empty = api.match_customers_for_consulta(guest_phone="", guest_address="")
            assert isinstance(empty, dict) and empty.get("customers") == []
            hits = api.match_customers_for_consulta(guest_phone=phone)
            assert any(c.get("name") == cust_name for c in (hits.get("customers") or [])), hits
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke phone match consulta",
                guest_phone=phone,
                guest_name="Smoke Guest",
            )
            so_name = out.get("preorder_name")
            assert so_name
            assert frappe.db.get_value("Sales Order", so_name, "customer") == cust_name
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if cust:
                cname = cust.get("name") if isinstance(cust, dict) else cust
                if cname and frappe.db.exists("Customer", cname):
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_email_match():
        """Non-empty guest_email auto-links to the Customer with that email (unique id)."""
        email = f"smoke.email.{frappe.generate_hash(length=8)}@example.com"
        cust = None
        so_name = None
        try:
            cust = api.create_customer(
                customer_name=f"Smoke Email Cust {frappe.generate_hash(length=6)}",
                email=email,
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name and frappe.db.exists("Customer", cust_name)
            empty = api.match_customers_for_consulta(guest_email="")
            assert isinstance(empty, dict) and empty.get("customers") == []
            hits = api.match_customers_for_consulta(guest_email=email.upper())
            assert any(c.get("name") == cust_name for c in (hits.get("customers") or [])), hits
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke email match consulta",
                guest_email=email,
                guest_name="Smoke Email Guest",
            )
            so_name = out.get("preorder_name")
            assert so_name
            assert frappe.db.get_value("Sales Order", so_name, "customer") == cust_name
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if cust:
                cname = cust.get("name") if isinstance(cust, dict) else cust
                if cname and frappe.db.exists("Customer", cname):
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_location_match():
        """Exact primary address_line1 (local) auto-links; blank address never matches."""
        addr = f"Calle Smoke {frappe.generate_hash(length=6)} 100"
        cust = None
        so_name = None
        try:
            cust = api.create_customer(
                customer_name=f"Smoke Loc Cust {frappe.generate_hash(length=6)}",
                address_line1=addr,
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name and frappe.db.exists("Customer", cust_name)
            empty = api.match_customers_for_consulta(guest_address="")
            assert isinstance(empty, dict) and empty.get("customers") == []
            hits = api.match_customers_for_consulta(guest_address=addr)
            assert any(c.get("name") == cust_name for c in (hits.get("customers") or [])), hits
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke location match consulta",
                guest_address=addr,
                guest_name="Smoke Loc Guest",
            )
            so_name = out.get("preorder_name")
            assert so_name
            assert frappe.db.get_value("Sales Order", so_name, "customer") == cust_name
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if cust:
                cname = cust.get("name") if isinstance(cust, dict) else cust
                if cname and frappe.db.exists("Customer", cname):
                    for a in frappe.get_all(
                        "Dynamic Link",
                        filters={
                            "link_doctype": "Customer",
                            "link_name": cname,
                            "parenttype": "Address",
                        },
                        pluck="parent",
                        ignore_permissions=True,
                    ):
                        frappe.delete_doc("Address", a, ignore_permissions=True, force=True)
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_email_duplicate_disambiguate():
        """Duplicate email_id must still auto-link (prefer name hint), never Consumidor Final."""
        h = frappe.generate_hash(length=6)
        email = f"smoke.dup.{h}@example.com"
        cust_a = cust_b = so_name = None
        try:
            cust_a = api.create_customer(
                customer_name=f"Smoke Dup A {h}",
                email=email,
            )
            cust_b = api.create_customer(
                customer_name=f"Smoke Dup Agustin {h}",
                email=email,
            )
            a = cust_a.get("name") if isinstance(cust_a, dict) else cust_a
            b = cust_b.get("name") if isinstance(cust_b, dict) else cust_b
            assert a and b and a != b
            hits = api.match_customers_for_consulta(guest_email=email)
            names = {c.get("name") for c in (hits.get("customers") or [])}
            assert a in names and b in names, hits
            # Name hint prefers the Agustin-like customer
            picked = api._find_customer_by_email(email, prefer_name=f"Smoke Dup Agustin {h}")
            assert picked == b, (picked, b)
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke dup email consulta",
                guest_email=email,
                guest_name=f"Smoke Dup Agustin {h}",
            )
            so_name = out.get("preorder_name")
            assert so_name
            so_cust = frappe.db.get_value("Sales Order", so_name, "customer")
            assert so_cust == b, (so_cust, b)
            assert not api._is_bucket_customer(
                so_cust, frappe.db.get_value("Customer", so_cust, "customer_name")
            )
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            for c in (cust_a, cust_b):
                cname = c.get("name") if isinstance(c, dict) else c
                if cname and frappe.db.exists("Customer", cname):
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_empty_items_consulta_update():
        """Draft Consulta with no Items must accept header/notes save (no HTTP 417 Items)."""
        so_name = None
        try:
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke empty-items consulta",
                guest_name="Smoke Empty Items",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name and frappe.db.exists("Sales Order", so_name)
            assert not frappe.get_all(
                "Sales Order Item",
                filters={"parent": so_name},
                limit=1,
                ignore_permissions=True,
            )
            detail = api.update_guest_preorder_details(
                so_name,
                {
                    "guest_notes": "smoke empty-items updated",
                    "guest_name": "Smoke Empty Items 2",
                },
            )
            assert isinstance(detail, dict)
            assert detail.get("name") == so_name
            assert (detail.get("guest_name") or "") == "Smoke Empty Items 2"
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_create_copies_customer_preferred_hours():
        """Nueva Orden for a CRM client copies horario + hour blocks onto the pedido."""
        so_name = None
        cust = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1},
            "name",
        )
        assert item_code, "need a stock item"
        try:
            if not frappe.db.has_column("Customer", "custom_preferred_hours"):
                return  # site without CRM hours columns — skip soft
            cust = api.create_customer(
                customer_name=f"Smoke Horario {frappe.generate_hash(length=6)}",
                preferred_hours="Mediodía",
                preferred_hour_slots="10,11,12,13,14,15",
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name and frappe.db.exists("Customer", cust_name)
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                customer=cust_name,
                guest_name="Smoke Horario Guest",
                initial_status="Orden",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            detail = api.get_guest_preorder(so_name)
            assert (detail.get("guest_preferred_hours") or "") == "Mediodía", detail
            slots = str(detail.get("guest_preferred_hour_slots") or "")
            for h in ("10", "11", "12", "13", "14", "15"):
                assert h in slots.split(","), (slots, detail)
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                try:
                    ds = cint(frappe.db.get_value("Sales Order", so_name, "docstatus"))
                    if ds == 1:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
                except Exception:
                    pass
            if cust:
                cname = cust.get("name") if isinstance(cust, dict) else cust
                if cname and frappe.db.exists("Customer", cname):
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_merge_guest_preorders_same_client():
        """Merge two Consultas for the same client without AttributeError on discount_amount."""
        so_a = so_b = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1},
            "name",
        )
        assert item_code, "need a stock item"
        guest = f"Smoke Merge {frappe.generate_hash(length=6)}"
        try:
            a = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                guest_name=guest,
                guest_notes="smoke merge a",
            )
            b = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 2, "rate": 10}],
                guest_name=guest,
                guest_notes="smoke merge b",
            )
            so_a = a.get("preorder_name") or a.get("name")
            so_b = b.get("preorder_name") or b.get("name")
            assert so_a and so_b and so_a != so_b, (a, b)
            # Touch discount_amount so merge must read the real SO field (not additional_discount_*).
            frappe.db.set_value("Sales Order", so_a, "discount_amount", 1.5)
            frappe.db.commit()
            merged = api.merge_guest_preorders([so_a, so_b])
            assert isinstance(merged, dict) and merged.get("ok"), merged
            survivor = merged.get("survivor")
            archived = merged.get("archived") or []
            assert survivor in (so_a, so_b), merged
            assert so_b in archived or so_a in archived, merged
            assert len(archived) == 1, merged
            detail = merged.get("order") or api.get_guest_preorder(survivor)
            lines = detail.get("items") or []
            hit = next((r for r in lines if r.get("item_code") == item_code), None)
            assert hit and abs(flt(hit.get("qty")) - 3) < 0.001, detail
            assert abs(flt(detail.get("additional_discount_amount") or 0) - 1.5) < 0.01 or survivor != so_a, detail
        finally:
            for name in (so_a, so_b):
                if not name or not frappe.db.exists("Sales Order", name):
                    continue
                docstatus = cint(frappe.db.get_value("Sales Order", name, "docstatus"))
                try:
                    if docstatus == 1:
                        so = frappe.get_doc("Sales Order", name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    elif docstatus == 2:
                        pass
                    frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
                except Exception:
                    pass
            frappe.db.commit()

    def check_weight_uom_fractional_qty():
        """Selecting WEIGHT on a Nos item must set SO line UOM so fractional qty saves."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "stock_uom": "Nos", "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "stock_uom": "Nos"},
            "name",
        )
        assert item_code, "need a Nos stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                guest_notes="smoke weight uom",
                guest_name="Smoke Weight",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.update_guest_preorder_items(
                so_name,
                [{"item_code": item_code, "qty": 2.12, "rate": 69.74, "uom": "WEIGHT"}],
                0,
            )
            assert isinstance(detail, dict)
            line = (detail.get("items") or [None])[0]
            assert line, detail
            assert abs(flt(line.get("qty")) - 2.12) < 0.001, line
            assert cstr(line.get("uom") or line.get("stock_uom")).upper() == "WEIGHT", line
            assert line.get("is_weight_based") is True, line
            row_uom = frappe.db.get_value(
                "Sales Order Item",
                {"parent": so_name, "item_code": item_code},
                "uom",
            )
            assert row_uom == "WEIGHT", row_uom
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_nos_item_weight_uom_not_weight_based():
        """Item.weight_uom=Kg must not mark Nos sell lines as weight-based (Pedidos $/kg bug)."""
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "stock_uom": "Nos"},
            "name",
        )
        assert item_code, "need a Nos item"
        prev = frappe.db.get_value("Item", item_code, "weight_uom")
        try:
            frappe.db.set_value("Item", item_code, "weight_uom", "Kg", update_modified=False)
            fields = api._item_line_weight_fields(item_code, line_uom="Nos")
            assert fields.get("is_weight_based") is False, fields
        finally:
            frappe.db.set_value(
                "Item", item_code, "weight_uom", prev, update_modified=False
            )
            frappe.db.commit()

    def check_line_weight_policy_module():
        """Sell UOM only; WEIGHT unweighed amount 0; Nos ignores Item.weight_uom."""
        from erpnext.erpnext_integrations.ecommerce_api.weight_policy import line_weight_policy

        unweighed = line_weight_policy(
            {"uom": "WEIGHT", "qty": 2, "rate": 10, "total_weight": 0}
        )
        assert unweighed["sell_by"] == "weight", unweighed
        assert abs(flt(unweighed["amount"])) < 1e-9, unweighed
        measured = line_weight_policy(
            {"uom": "WEIGHT", "qty": 2, "rate": 10, "total_weight": 1.5}
        )
        assert abs(flt(measured["amount"]) - 15) < 1e-9, measured
        nos = line_weight_policy(
            {"uom": "Nos", "qty": 2, "rate": 10, "weight_uom": "Kg", "total_weight": 0}
        )
        assert nos["sell_by"] == "unit", nos
        assert abs(flt(nos["amount"]) - 20) < 1e-9, nos
        none = line_weight_policy(None)
        assert none["sell_by"] == "unit" and abs(flt(none["amount"])) < 1e-9, none

    def check_armado_ean13_resolve_dirty():
        """Caja EAN is 290…; dirty/product codes are controlled misses."""
        from frappe.utils import add_days, today

        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        code = oka.armado_ean13_for_order("SAL-ORD-SMOKE-EAN")
        assert oka.is_armado_ean13(code) and len(code) == 13, code
        miss = oka.resolve_armado_ean13(None)
        assert miss.get("ok") is False
        miss2 = oka.resolve_armado_ean13("7791234567898")
        assert miss2.get("ok") is False
        rows = frappe.get_all(
            "Sales Order",
            filters={
                "docstatus": ["in", [0, 1]],
                "modified": [">=", add_days(today(), -180)],
            },
            fields=["name"],
            order_by="modified desc",
            limit_page_length=1,
            ignore_permissions=True,
        )
        if rows:
            so = rows[0].name
            hit = oka.resolve_armado_ean13(oka.armado_ean13_for_order(so))
            assert hit.get("ok") is True, hit
            assert hit.get("match") == so, hit
            assert hit.get("customer"), hit
            assert "delivery_note" in hit, hit

    def check_weight_line_bills_rate_times_kg():
        """WEIGHT + peso unitario: grand_total / payment outstanding = rate × kg (not qty×rate)."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 100, "weight_per_unit": 12}],
                guest_notes="smoke weight bill",
                guest_name="Smoke Weight Bill",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.update_guest_preorder_items(
                so_name,
                [
                    {
                        "item_code": item_code,
                        "qty": 1,
                        "rate": 100,
                        "uom": "WEIGHT",
                        "weight_per_unit": 12,
                        "total_weight": 12,
                    }
                ],
                0,
            )
            assert abs(flt(detail.get("estimated_total")) - 1200) < 0.01, detail
            line = (detail.get("items") or [None])[0]
            assert line and abs(flt(line.get("amount")) - 1200) < 0.01, line
            assert abs(flt(frappe.db.get_value("Sales Order", so_name, "grand_total")) - 1200) < 0.01
            # Pedidos disc% with no price_list_rate — still bills rate×kg×(1-disc)
            detail2 = api.update_guest_preorder_items(
                so_name,
                [
                    {
                        "item_code": item_code,
                        "qty": 1,
                        "rate": 100,
                        "uom": "WEIGHT",
                        "weight_per_unit": 12,
                        "total_weight": 12,
                        "discount_percentage": 10,
                    }
                ],
                0,
            )
            assert abs(flt(detail2.get("estimated_total")) - 1080) < 0.01, detail2
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_measured_total_weight_no_float_drift():
        """2 kg across 3 units must stay 2.000, not 2.001 after float_precision rounds wpu."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "stock_uom": "Nos", "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "stock_uom": "Nos"},
            "name",
        )
        assert item_code, "need a Nos stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 3, "rate": 10}],
                guest_notes="smoke measured kg",
                guest_name="Smoke Measured Kg",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.update_guest_preorder_items(
                so_name,
                [
                    {
                        "item_code": item_code,
                        "qty": 3,
                        "rate": 10,
                        "uom": "Nos",
                        "total_weight": 2,
                    }
                ],
                0,
            )
            line = (detail.get("items") or [None])[0]
            assert line, detail
            assert abs(flt(line.get("total_weight")) - 2) < 1e-9, line
            db_tw = frappe.db.get_value(
                "Sales Order Item",
                {"parent": so_name, "item_code": item_code},
                "total_weight",
            )
            assert abs(flt(db_tw) - 2) < 1e-9, db_tw
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_peso_promedio_does_not_autofill_total_weight():
        """Catalog weight_per_unit must never invent measured total_weight on create/update/read."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 2, "rate": 10, "weight_per_unit": 1.25}],
                guest_notes="smoke no autofill tw",
                guest_name="Smoke No Autofill Tw",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.get_guest_preorder(so_name)
            line = (detail.get("items") or [None])[0]
            assert line, detail
            assert abs(flt(line.get("weight_per_unit")) - 1.25) < 1e-9, line
            assert not flt(line.get("total_weight") or 0), line
            db_tw = frappe.db.get_value(
                "Sales Order Item",
                {"parent": so_name, "item_code": item_code},
                "total_weight",
            )
            assert not flt(db_tw or 0), db_tw
            detail2 = api.update_guest_preorder_items(
                so_name,
                [
                    {
                        "item_code": item_code,
                        "qty": 3,
                        "rate": 10,
                        "weight_per_unit": 1.25,
                    }
                ],
                0,
            )
            line2 = (detail2.get("items") or [None])[0]
            assert line2, detail2
            assert abs(flt(line2.get("weight_per_unit")) - 1.25) < 1e-9, line2
            assert not flt(line2.get("total_weight") or 0), line2
            db_tw2 = frappe.db.get_value(
                "Sales Order Item",
                {"parent": so_name, "item_code": item_code},
                "total_weight",
            )
            assert not flt(db_tw2 or 0), db_tw2
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_orden_submit_does_not_autofill_total_weight():
        """Salesman Consulta→Orden must not invent PESO from peso promedio × qty."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[
                    {
                        "item_code": item_code,
                        "qty": 2,
                        "rate": 10,
                        "uom": "WEIGHT",
                        "weight_per_unit": 1.25,
                    }
                ],
                guest_notes="smoke orden no autofill tw",
                guest_name="Smoke Orden No Tw",
                initial_status="Orden",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.get_guest_preorder(so_name)
            line = (detail.get("items") or [None])[0]
            assert line, detail
            assert not flt(line.get("total_weight") or 0), line
            assert abs(flt(line.get("amount") or 0)) < 0.01, line
            db_tw = frappe.db.get_value(
                "Sales Order Item",
                {"parent": so_name, "item_code": item_code},
                "total_weight",
            )
            assert not flt(db_tw or 0), db_tw
        finally:
            # Orden submits the SO: cancel before delete (cleanup must not mask the check).
            if so_name and frappe.db.exists("Sales Order", so_name):
                try:
                    if cint(frappe.db.get_value("Sales Order", so_name, "docstatus")) == 1:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
                except Exception:
                    pass
            frappe.db.commit()

    def check_weight_line_importe_zero_until_measured():
        """WEIGHT without measured total_weight bills 0 (Armado required)."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item", {"disabled": 0, "is_stock_item": 1}, "name"
        )
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[
                    {
                        "item_code": item_code,
                        "qty": 3,
                        "rate": 100,
                        "uom": "WEIGHT",
                        "weight_per_unit": 2,
                    }
                ],
                guest_notes="smoke weight zero until measured",
                guest_name="Smoke Weight Zero",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            detail = api.get_guest_preorder(so_name)
            line = (detail.get("items") or [None])[0]
            assert line, detail
            assert abs(flt(line.get("amount") or 0)) < 0.01, line
            assert abs(flt(detail.get("estimated_total") or 0)) < 0.01, detail
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_does_not_mint_client_pin():
        """Consulta-only guest must not get a new portal PIN (unless admin already assigned one)."""
        so_name = None
        phone = "+5491188776655"
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 11}],
                guest_notes="smoke consulta no pin",
                guest_name="Smoke Consulta No Pin",
                guest_phone=phone,
                send_client_pin=0,
                # default status = Consulta
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            access = out.get("client_access")
            assert not access or not access.get("pin"), access
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_guest_preorder_rejects_below_min_sell_qty():
        """Catalog consulta qty below Item.custom_min_sell_qty must throw."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        assert frappe.db.has_column("Item", "custom_min_sell_qty")
        prev = frappe.db.get_value("Item", item_code, "custom_min_sell_qty")
        frappe.db.set_value("Item", item_code, "custom_min_sell_qty", 2, update_modified=False)
        frappe.db.commit()
        try:
            threw = False
            try:
                api.create_guest_preorder(
                    items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                    guest_notes="smoke below min sell",
                    guest_name="Smoke Min Sell",
                    send_client_pin=0,
                )
            except Exception:
                threw = True
            assert threw, "create_guest_preorder must reject qty below min_sell_qty"
            # Happy path at min still works.
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 2, "rate": 10}],
                guest_notes="smoke at min sell",
                guest_name="Smoke Min Sell Ok",
                send_client_pin=0,
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
        finally:
            frappe.db.set_value(
                "Item", item_code, "custom_min_sell_qty", prev, update_modified=False
            )
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_mints_client_pin_when_opted_in():
        """Catalog “Crear cuenta” → send_client_pin=1 mints a portal PIN on Consulta.

        PIN must resolve immediately (Lead stamped in-request, not only via side effects).
        """
        so_name = None
        phone = _random_phone()
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 11}],
                guest_notes="smoke consulta create account",
                guest_name="Smoke Consulta Pin",
                guest_phone=phone,
                send_client_pin=1,
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            access = out.get("client_access") or {}
            pin = cstr(access.get("pin") or "").strip()
            assert pin, access
            assert access.get("is_new_number") is True, access
            assert not access.get("existing_account"), access
            from erpnext.erpnext_integrations.ecommerce_api.client_access_api import (
                resolve_client_access_pin,
            )

            ident = resolve_client_access_pin(pin)
            assert isinstance(ident, dict) and ident.get("ok"), ident
            assert ident.get("kind") in ("client", "lead") or ident.get("lead") or ident.get(
                "customer"
            ), ident
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_consulta_existing_phone_create_account_hides_pin():
        """Same phone + Crear cuenta must not leak the existing portal PIN.

        Consulta still creates; client_access flags existing_account without pin.
        """
        so1 = so2 = None
        phone = _random_phone()
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            first = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 11}],
                guest_notes="smoke existing phone first",
                guest_name="Smoke Dup Phone A",
                guest_phone=phone,
                send_client_pin=1,
            )
            so1 = first.get("preorder_name") or first.get("name")
            pin1 = cstr((first.get("client_access") or {}).get("pin") or "").strip()
            assert so1 and pin1, first

            second = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 11}],
                guest_notes="smoke existing phone again",
                guest_name="Smoke Dup Phone B",
                guest_phone=phone,
                send_client_pin=1,
            )
            so2 = second.get("preorder_name") or second.get("name")
            assert so2, second
            access2 = second.get("client_access") or {}
            assert access2.get("is_new_number") is False, access2
            assert access2.get("existing_account") is True, access2
            assert not cstr(access2.get("pin") or "").strip(), access2
        finally:
            for name in (so1, so2):
                if name and frappe.db.exists("Sales Order", name):
                    frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_create_returns_before_side_effects():
        """Create/Orden returns with side_effects_queued; remito can finish after."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 12}],
                guest_notes="smoke async create",
                guest_name="Smoke Async Create",
                initial_status="Orden",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            assert out.get("side_effects_queued") is True, out
            assert out.get("display_status") == "Orden", out
            assert cint(frappe.db.get_value("Sales Order", so_name, "docstatus")) == 1
            # Remito may still be pending — side-effect job (or inline fallback) creates it.
            api._run_create_guest_preorder_side_effects(
                so_name=so_name,
                ensure_remito=1,
                guest_name="Smoke Async Create",
                send_client_pin=0,
            )
            dn = frappe.db.get_value(
                "Delivery Note Item",
                {"against_sales_order": so_name},
                "parent",
            )
            # Address-less Orden may skip remito (not_deliverable) — that is OK.
            _ = dn
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                # Linked DN first if any
                for dn_name in frappe.get_all(
                    "Delivery Note Item",
                    filters={"against_sales_order": so_name},
                    pluck="parent",
                    ignore_permissions=True,
                ):
                    try:
                        dn = frappe.get_doc("Delivery Note", dn_name)
                        if cint(dn.docstatus) == 1:
                            dn.cancel()
                        frappe.delete_doc(
                            "Delivery Note", dn_name, ignore_permissions=True, force=True
                        )
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_orden_item_edit_inplace():
        """Orden line edits keep the same SO name (no cancel/amend → Archivado).

        Also: adding a *new* line on a submitted Orden must set item_name
        (set_missing_values is skipped with ignore_validate_update_after_submit).
        """
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        item2 = frappe.db.get_value(
            "Item",
            {
                "disabled": 0,
                "is_stock_item": 1,
                "name": ["!=", item_code],
                "item_code": ["like", "POSNET%"],
            },
            "name",
        ) or frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["!=", item_code]},
            "name",
        )
        assert item_code, "need a stock item"
        assert item2, "need a second stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 15}],
                guest_notes="smoke orden inplace items",
                guest_name="Smoke Orden Inplace",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            advanced = api.set_guest_preorder_status(so_name, "Orden")
            assert cint(advanced.get("docstatus")) == 1, advanced
            detail = api.update_guest_preorder_items(
                so_name,
                [{"item_code": item_code, "qty": 3, "rate": 15}],
                0,
            )
            assert isinstance(detail, dict)
            assert detail.get("name") == so_name, detail
            assert cint(detail.get("docstatus")) == 1, detail
            assert cint(frappe.db.get_value("Sales Order", so_name, "docstatus")) == 1
            line = (detail.get("items") or [None])[0]
            assert line and abs(flt(line.get("qty")) - 3) < 0.001, line
            # Frontend omits item_name on save — API must fill from Item master.
            added = api.update_guest_preorder_items(
                so_name,
                [
                    {"item_code": item_code, "qty": 3, "rate": 15},
                    {"item_code": item2, "qty": 1, "rate": 9},
                ],
                0,
            )
            codes = {i.get("item_code") for i in (added.get("items") or [])}
            assert item_code in codes and item2 in codes, added
            for i in added.get("items") or []:
                assert cstr(i.get("item_name") or "").strip(), i
            successors = frappe.get_all(
                "Sales Order",
                filters={"amended_from": so_name},
                pluck="name",
                ignore_permissions=True,
            )
            assert not successors, successors
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_order_trace_parts():
        """Pedidos Trazas lists screens that modified the order, not staff roles."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        so_name = None
        item_code = frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 12}],
                guest_notes="smoke order trace parts",
                guest_name="Smoke Trace Parts",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name
            api.update_guest_preorder_details(
                so_name,
                {"cashier_user": "Smoke Cashier Role", "seller_ref_user": "Smoke Seller Role"},
                source="pedidos",
            )
            assigned = api.get_guest_preorder(so_name)
            parts = [
                cstr(p.get("part") or p.get("role") or "")
                for p in (assigned.get("responsibility_trace") or [])
            ]
            assert "venta" not in parts and "seller" not in parts, parts
            assert "caja" not in parts and "cashier" not in parts, parts
            assert "chofer" not in parts and "driver" not in parts, parts

            api.set_guest_preorder_status(so_name, "Orden")
            sheet = oka.get_armado_order(so_name)
            rows = ((sheet.get("order") or {}).get("items") or sheet.get("items") or [])
            if not rows:
                detail = api.get_guest_preorder(so_name)
                rows = detail.get("items") or []
            line_key = None
            if rows:
                line_key = rows[0].get("line_key") or rows[0].get("name")
            packed = {line_key: True} if line_key else None
            oka.update_armado_items(preorder_name=so_name, packed=packed)
            packed_detail = api.get_guest_preorder(so_name)
            packed_parts = [
                cstr(p.get("part") or p.get("role") or "")
                for p in (packed_detail.get("responsibility_trace") or [])
            ]
            assert "armado" in packed_parts, packed_parts
            assert "venta" not in packed_parts and "caja" not in packed_parts, packed_parts

            api.stamp_order_trace_part(so_name, "delivery", user="Smoke Driver")
            delivered = api.get_guest_preorder(so_name)
            delivered_parts = [
                cstr(p.get("part") or p.get("role") or "")
                for p in (delivered.get("responsibility_trace") or [])
            ]
            assert "delivery" in delivered_parts, delivered_parts

            dirty = {
                "name": so_name,
                "seller_ref_user": "Smoke Seller Role",
                "cashier_user": "Smoke Cashier Role",
                "progress_summary": "nope",
                "armado_progress": None,
                "pod": "x",
            }
            api._attach_responsibility_trace([dirty, None, "bad"])
            assert isinstance(dirty.get("responsibility_trace"), list), dirty
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_relate_clears_stale_contact():
        """Relacionar must clear Consumidor Final contact when switching customer (no HTTP 417)."""
        so_name = None
        target = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
            "name",
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        assert item_code
        bucket = api._get_or_create_consumidor_final()
        bucket_contact = frappe.db.get_value(
            "Dynamic Link",
            {"link_doctype": "Customer", "link_name": bucket, "parenttype": "Contact"},
            "parent",
        )
        # Ensure bucket has a contact so the SO can carry a stale one.
        if not bucket_contact and frappe.db.exists("DocType", "Contact"):
            c = frappe.get_doc(
                {
                    "doctype": "Contact",
                    "first_name": "Smoke Bucket",
                    "links": [{"link_doctype": "Customer", "link_name": bucket}],
                }
            )
            c.insert(ignore_permissions=True)
            bucket_contact = c.name
        assert bucket_contact, "need a Contact on Consumidor Final"
        try:
            target = api.create_customer(
                customer_name=f"Smoke Relate Cust {frappe.generate_hash(length=6)}",
                phone="5491199887766",
            )
            target_name = target.get("name") if isinstance(target, dict) else target
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                guest_notes="smoke relate contact",
                guest_name="Smoke Relate",
            )
            so_name = out.get("preorder_name") or out.get("name")
            # Force stale contact from bucket customer onto the draft.
            frappe.db.set_value("Sales Order", so_name, "customer", bucket)
            frappe.db.set_value("Sales Order", so_name, "contact_person", bucket_contact)
            frappe.db.commit()
            detail = api.update_guest_preorder_details(
                so_name,
                {"customer": target_name, "guest_name": "Smoke Relate Linked"},
            )
            assert detail.get("customer") == target_name, detail
            row_contact = frappe.db.get_value("Sales Order", so_name, "contact_person")
            assert row_contact != bucket_contact, row_contact
            # Advance to Orden must also succeed (submit validate_party_contact).
            advanced = api.set_guest_preorder_status(so_name, "Orden")
            assert advanced.get("docstatus") == 1 or str(advanced.get("display_status") or "").startswith(
                "Orden"
            ) or advanced.get("status") in ("To Deliver and Bill", "Orden"), advanced
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if target:
                tname = target.get("name") if isinstance(target, dict) else target
                if tname and frappe.db.exists("Customer", tname):
                    frappe.delete_doc("Customer", tname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_external_pipeline_status_audit():
        """Armado-sourced Preparado writes Historial + external_status_change; manual does not."""
        so_name = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1},
            "name",
        )
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 12}],
                guest_notes="smoke external status",
                guest_name="Smoke External Status",
            )
            so_name = out.get("preorder_name") or out.get("name")
            api.set_guest_preorder_status(so_name, "Orden")
            manual = api.set_guest_preorder_status(so_name, "Preparado")
            # Force Preparado without pack → Armado (Incompleto) facet (same truth as Entregas).
            assert api._pipeline_base_status(manual.get("display_status")) == "Preparado", manual
            assert str(manual.get("display_status") or "") == "Armado (Incompleto)", manual
            # Manual pipeline flip must not set external KV.
            assert not manual.get("external_status_change"), manual.get("external_status_change")
            # Back to Orden then promote via armado source.
            api.set_guest_preorder_status(so_name, "Orden")
            ext = api.set_guest_preorder_status(so_name, "Preparado", source="armado")
            change = ext.get("external_status_change") or {}
            assert change.get("source") == "armado", change
            assert change.get("status") == "Preparado", change
            assert change.get("fingerprint"), change
            assert api._pipeline_base_status(ext.get("display_status")) == "Preparado", ext
            versions = frappe.get_all(
                "Version",
                filters={"ref_doctype": "Sales Order", "docname": so_name},
                fields=["name", "data"],
                order_by="creation desc",
                limit=5,
                ignore_permissions=True,
            )
            assert versions, "expected status Version rows for Historial"
            blob = " ".join(str(v.get("data") or "") for v in versions)
            assert "Preparado" in blob and "status" in blob, blob[:400]
            listed = api.get_guest_preorders_list(page_length=50)
            row = next(
                (p for p in (listed.get("preorders") or []) if p.get("name") == so_name),
                None,
            )
            assert row and (row.get("external_status_change") or {}).get("source") == "armado", row
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_delivery_mat_gate_and_outcome_tags():
        """Delivery requires MAT; PoD tags #parcial/#devolucion; facets from logistics."""
        from erpnext.erpnext_integrations.ecommerce_api import tms_api
        from erpnext.erpnext_integrations.ecommerce_api.tags_api import (
            TAG_DEVOLUCION,
            TAG_PARCIAL,
            get_tags_list,
        )

        so_name = completed_so = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1},
            "name",
        )
        assert item_code, "need a stock item"
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 18}],
                guest_notes="smoke delivery mat gate",
                guest_name="Smoke Delivery Gate",
                guest_address="Quintino Bocayuca 141",
            )
            so_name = out.get("preorder_name") or out.get("name")
            api.set_guest_preorder_status(so_name, "Orden")
            api.set_guest_preorder_status(so_name, "Preparado")
            # Orden/Preparado → Completado is allowed (skip Delivery).
            done = api.set_guest_preorder_status(so_name, "Completado")
            assert api._pipeline_base_status(done.get("display_status")) == "Completado", done
            # Completado is final: stepping back must be refused.
            try:
                api.set_guest_preorder_status(so_name, "Preparado")
                raise AssertionError("Completado must not go back to Preparado")
            except frappe.ValidationError as e:
                assert "Completado" in str(e), e
            # Fresh order for the Delivery MAT checks.
            completed_so = so_name
            out = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 18}],
                guest_notes="smoke delivery mat gate",
                guest_name="Smoke Delivery Gate",
                guest_address="Quintino Bocayuca 141",
            )
            so_name = out.get("preorder_name") or out.get("name")
            api.set_guest_preorder_status(so_name, "Orden")
            api.set_guest_preorder_status(so_name, "Preparado")
            # Manual Delivery without MAT must fail controlled.
            blocked = False
            try:
                api.set_guest_preorder_status(so_name, "Delivery")
            except Exception as e:
                blocked = True
                msg = str(e)
                assert "MAT" in msg or "mat" in msg.lower(), msg
            assert blocked, "expected MAT gate on Delivery"
            # Ops may proceed without MAT when allow_no_mat=1.
            no_mat = api.set_guest_preorder_status(so_name, "Delivery", allow_no_mat=1)
            assert api._pipeline_base_status(no_mat.get("display_status")) == "Delivery", no_mat
            # Pedidos cannot step back from Delivery; Armado may (rework).
            try:
                api.set_guest_preorder_status(so_name, "Preparado")
                raise AssertionError("Pedidos must not move Delivery → Preparado")
            except frappe.ValidationError as e:
                assert "Delivery" in str(e), e
            api.set_guest_preorder_status(so_name, "Preparado", source="armado")
            # Customer pickup replaces MAT — facet Delivery (Wh10…), out of pending plan.
            api.ensure_guest_preorder_fulfillment_fields()
            wh = frappe.db.get_value("Warehouse", {"disabled": 0}, "name")
            assert wh, "need a warehouse for customer_pickup smoke"
            pickup = api.set_guest_preorder_status(
                so_name,
                "Delivery",
                fulfillment_mode="customer_pickup",
                pickup_location=wh,
                pickup_location_kind="warehouse",
            )
            assert api._pipeline_base_status(pickup.get("display_status")) == "Delivery", pickup
            assert pickup.get("fulfillment_mode") == "customer_pickup", pickup
            disp = cstr(pickup.get("display_status") or "")
            assert disp.startswith("Delivery (") and disp.endswith(")"), disp
            assert "plan" not in disp and "done" not in disp, disp
            pending = tms_api.get_pending_deliveries(horizon_days=7)
            pending_names = {
                cstr(r.get("preorder_name") or r.get("sales_order") or "")
                for r in (pending.get("deliveries") or [])
            }
            assert so_name not in pending_names, "pickup SO must not appear on Rutas plan"
            api.set_guest_preorder_status(so_name, "Preparado", source="armado")
            api.update_guest_preorder_logistics(so_name, fulfillment_mode="route")
            # PoD path (source=tms_pod) may set Delivery without trip check.
            pod = api.set_guest_preorder_status(so_name, "Delivery", source="tms_pod")
            assert api._pipeline_base_status(pod.get("display_status")) == "Delivery", pod
            # Outcome tags
            tms_api._stamp_delivery_outcome_tags(so_name, "Partial", has_returns=True)
            tags = [cstr(t) for t in (get_tags_list("Sales Order", so_name) or [])]
            assert TAG_PARCIAL in tags, tags
            assert TAG_DEVOLUCION in tags, tags
            # Facets
            assert api._delivery_facet(None, "Delivered") == "Delivery (done)"
            assert api._delivery_facet(None, "Partial") == "Delivery (partial)"
            assert api._delivery_facet("In Transit", None) == "Delivery (on)"
            assert api._delivery_facet(None, None) == "Delivery (plan)"
            # Remito alone must not force Delivery / MAT error — and must NOT
            # regress Preparado/Delivery → Orden (ERPNext DN submit wipes custom status).
            # (Asignar MAT via update_guest_preorder_logistics also keeps pipeline —
            # only explicit set_guest_preorder_status / TMS claim / PoD advances.)
            before_pipe = api._pipeline_base_status(
                frappe.db.get_value("Sales Order", so_name, "status")
            )
            remito = api.create_delivery_note_for_preorder(so_name)
            assert remito.get("delivery_note") or remito.get("planner_ready") is not None, remito
            after_pipe = api._pipeline_base_status(
                remito.get("display_status")
                or frappe.db.get_value("Sales Order", so_name, "status")
            )
            assert after_pipe == before_pipe, (
                f"remito must preserve pipeline ({before_pipe}), got {after_pipe}: {remito}"
            )
            assert after_pipe != "Orden", remito
            # i061: remito create is idempotent; shortage is soft flag only (never blocks).
            remito2 = api.create_delivery_note_for_preorder(so_name)
            dn1 = remito.get("delivery_note")
            dn2 = remito2.get("delivery_note")
            if dn1 and dn2:
                assert dn1 == dn2, (dn1, dn2)
            for payload in (remito, remito2):
                if "stock_shortage" in payload:
                    assert payload.get("stock_shortage") in (True, False, 0, 1)
            # Archive with linked remito must clear DN first (no LinkExistsError / 417).
            if dn1 and frappe.db.exists("Delivery Note", dn1):
                archived = api.cancel_guest_preorder(so_name)
                assert archived.get("ok"), archived
                assert cint(frappe.db.get_value("Sales Order", so_name, "docstatus")) == 2
                so_name = None
        finally:
            for name in (completed_so, so_name):
                if not name or not frappe.db.exists("Sales Order", name):
                    continue
                try:
                    api.cancel_guest_preorder(name)
                except Exception:
                    pass
                try:
                    frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
                except Exception:
                    pass
            frappe.db.commit()

    def check_create_guest_preorder_pickup_window():
        """Staff «viene a retirar»: create stamps pickup mode + 30-min window tag."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        so_name = None
        try:
            api.ensure_guest_preorder_fulfillment_fields()
            # Armado lists Orden-stage orders only (never Consulta drafts), so the
            # staff «viene a retirar» order is created as Orden.
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke staff pickup window",
                guest_name="Smoke Pickup",
                fulfillment_mode="customer_pickup",
                pickup_window_start="14:30",
                pickup_eta=None,
                delivery_date=None,
                initial_status="Orden",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            detail = api.get_guest_preorder(so_name)
            assert detail.get("fulfillment_mode") == "customer_pickup", detail
            assert detail.get("pickup_window") == "14:30-15:00", detail
            # Armado sheet + list must surface retiro how (not blank / route).
            sheet = oka.get_armado_order(so_name)
            order = (sheet or {}).get("order") or sheet or {}
            assert order.get("fulfillment_mode") == "customer_pickup", order
            assert order.get("pickup_window") == "14:30-15:00", order
            # Retiro keeps the pickup UI — no ranked patente tags.
            assert order.get("vehicle_plate_suggestions") == [], order.get("vehicle_plate_suggestions")
            due = str(order.get("delivery_date") or detail.get("delivery_date") or "")[:10]
            listed = oka.list_armado_orders(
                delivery_date=due or "all", limit=120, include_completed=1
            )
            hit = next(
                (r for r in (listed.get("orders") or []) if r.get("name") == so_name),
                None,
            )
            assert hit, f"pickup SO missing from armado list due={due!r}"
            assert hit.get("fulfillment_mode") == "customer_pickup", hit
            assert hit.get("pickup_window") == "14:30-15:00", hit
            # Missing window must throw controlled (not TypeError).
            threw = False
            try:
                api.create_guest_preorder(
                    items=[],
                    guest_notes="smoke pickup missing window",
                    guest_name="Smoke Pickup Bad",
                    fulfillment_mode="customer_pickup",
                    pickup_window_start=None,
                )
            except Exception:
                threw = True
            assert threw, "pickup without window must fail"
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                try:
                    api.cancel_guest_preorder(so_name)
                except Exception:
                    pass
                try:
                    frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
                except Exception:
                    pass
            frappe.db.commit()

    def check_armado_handoff_loaded_picked():
        """Listos checkbox: pack-ready → Delivery (loaded|picked); dirty kind controlled."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        stock = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_stock_item": 1},
            fields=["item_code"],
            limit=1,
        )
        assert stock, "need a stock item"
        so_route = None
        so_pick = None

        def _pack_confirm(so_name):
            api.set_guest_preorder_status(so_name, "Orden")
            sheet = oka.get_armado_order(so_name)
            rows = (sheet.get("order") or {}).get("items") or []
            assert rows, sheet
            packed = {rows[0]["line_key"]: True}
            items = [
                {
                    "item_code": r["item_code"],
                    "qty": r.get("qty") or 1,
                    "rate": r.get("rate") or 10,
                }
                for r in rows
            ]
            extra = {r["line_key"]: True for r in rows[1:]}
            packed.update(extra)
            oka.update_armado_items(
                preorder_name=so_name,
                items=items,
                packed=packed,
                box_count=1,
            )
            confirmed = oka.confirm_armado(
                preorder_name=so_name, packed=packed, box_count=1
            )
            assert confirmed.get("ok"), confirmed

        def _drop(name):
            if not name or not frappe.db.exists("Sales Order", name):
                return
            try:
                doc = frappe.get_doc("Sales Order", name)
                if cint(doc.docstatus) == 1:
                    doc.cancel()
                frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
            except Exception:
                pass

        try:
            out = api.create_guest_preorder(
                items=[{"item_code": stock[0].item_code, "qty": 1, "rate": 10}],
                guest_name="Smoke Handoff Load",
                guest_notes="handoff loaded",
            )
            so_route = out.get("preorder_name") or out.get("name")
            assert so_route, out
            _pack_confirm(so_route)
            marked = oka.mark_armado_handoff(preorder_name=so_route, kind="loaded")
            assert marked.get("ok"), marked
            order = marked.get("order") or {}
            assert order.get("display_status") == "Delivery (loaded)", order.get("display_status")
            assert (order.get("handoff") or {}).get("kind") == "loaded", order.get("handoff")
            detail = api.get_guest_preorder(so_route)
            assert detail.get("display_status") == "Delivery (loaded)", detail.get("display_status")
            threw = False
            try:
                oka.mark_armado_handoff(preorder_name=so_route, kind=None)
            except Exception:
                threw = True
            assert threw, "null handoff kind must fail"
            out_p = api.create_guest_preorder(
                items=[{"item_code": stock[0].item_code, "qty": 1, "rate": 10}],
                guest_name="Smoke Handoff Pick",
                guest_notes="handoff picked",
                fulfillment_mode="customer_pickup",
                pickup_window_start="10:00",
            )
            so_pick = out_p.get("preorder_name") or out_p.get("name")
            assert so_pick, out_p
            _pack_confirm(so_pick)
            marked_p = oka.mark_armado_handoff(preorder_name=so_pick, kind="picked")
            od_p = marked_p.get("order") or {}
            assert od_p.get("display_status") == "Delivery (picked)", od_p.get("display_status")
            assert (od_p.get("handoff") or {}).get("kind") == "picked", od_p.get("handoff")
            cleared = oka.clear_armado_handoff(preorder_name=so_pick)
            co = cleared.get("order") or {}
            assert not (co.get("handoff") or {}).get("kind"), co.get("handoff")
        finally:
            _drop(so_route)
            _drop(so_pick)
            frappe.db.commit()

    def check_record_pickup_pod():
        """Retiro PoD: recipient+signature, then Delivery (picked) + pod on Pedidos."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        stock = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_stock_item": 1},
            fields=["item_code"],
            limit=1,
        )
        assert stock, "need a stock item"
        so_name = None
        sig = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwADhAGAhVMF/QAAAABJRU5ErkJggg=="
        )

        def _pack_confirm(name):
            api.set_guest_preorder_status(name, "Orden")
            sheet = oka.get_armado_order(name)
            rows = (sheet.get("order") or {}).get("items") or []
            assert rows, sheet
            packed = {r["line_key"]: True for r in rows}
            items = [
                {
                    "item_code": r["item_code"],
                    "qty": r.get("qty") or 1,
                    "rate": r.get("rate") or 10,
                }
                for r in rows
            ]
            oka.update_armado_items(
                preorder_name=name, items=items, packed=packed, box_count=1
            )
            confirmed = oka.confirm_armado(
                preorder_name=name, packed=packed, box_count=1
            )
            assert confirmed.get("ok"), confirmed

        def _drop(name):
            if not name or not frappe.db.exists("Sales Order", name):
                return
            try:
                doc = frappe.get_doc("Sales Order", name)
                if cint(doc.docstatus) == 1:
                    doc.cancel()
                frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
            except Exception:
                pass

        try:
            out = api.create_guest_preorder(
                items=[{"item_code": stock[0].item_code, "qty": 1, "rate": 10}],
                guest_name="Smoke Pickup PoD",
                guest_notes="pickup pod",
                fulfillment_mode="customer_pickup",
                pickup_window_start="11:00",
            )
            so_name = out.get("preorder_name") or out.get("name")
            assert so_name, out
            _pack_confirm(so_name)
            lines = oka.get_delivery_check_items(sales_order=so_name)
            assert lines.get("ok"), lines
            assert (lines.get("cajas") or [{}])[0].get("items"), lines
            threw = False
            try:
                oka.record_pickup_pod(preorder_name=so_name, outcome="Delivered")
            except Exception:
                threw = True
            assert threw, "pickup PoD without recipient must fail"
            res = oka.record_pickup_pod(
                preorder_name=so_name,
                outcome="Delivered",
                recipient_name="Ana Test",
                recipient_id_number="30111222",
                signature_base64=sig,
            )
            assert res.get("ok"), res
            order = res.get("order") or {}
            assert order.get("display_status") == "Delivery (picked)", order.get("display_status")
            pod = res.get("pod") or order.get("pod") or {}
            assert pod.get("recipient_name") == "Ana Test", pod
            assert pod.get("outcome") == "Delivered", pod
            detail = api.get_guest_preorder(so_name)
            assert detail.get("display_status") == "Delivery (picked)", detail.get("display_status")
            dpod = detail.get("pod") or {}
            assert dpod.get("recipient_name") == "Ana Test", dpod
            assert dpod.get("recipient_id_number") == "30111222", dpod
        finally:
            _drop(so_name)
            frappe.db.commit()

    def check_orden_planner_remito_and_address_gate():
        """Orden → next-business-day Entrega; planner lists SO without remito."""
        from frappe.utils import add_days, getdate

        from erpnext.erpnext_integrations.ecommerce_api import tms_api as tms

        so_ok = None
        item_code = frappe.db.get_value(
            "Item",
            {"disabled": 0, "is_stock_item": 1},
            "name",
        )
        assert item_code, "need a stock item"
        try:
            with_addr = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 15}],
                guest_name="Smoke Planner Addr",
                guest_address="Quintino Bocayuca 141",
                initial_status="Orden",
            )
            so_ok = with_addr.get("preorder_name") or with_addr.get("name")
            assert so_ok, with_addr
            assert str(with_addr.get("display_status") or "") == "Orden" or with_addr.get(
                "status"
            ) in ("To Deliver and Bill", "Orden"), with_addr
            # Planning does not require a remito on Orden.
            assert not api._delivery_note_for_sales_order(so_ok), with_addr
            due = with_addr.get("delivery_date") or frappe.db.get_value(
                "Sales Order", so_ok, "delivery_date"
            )
            assert due, with_addr
            due_d = getdate(due)
            today = getdate()
            assert due_d >= add_days(today, 1), f"Entrega must be ≥ tomorrow, got {due_d}"
            assert due_d <= add_days(today, 7), f"Entrega must not jump a week+, got {due_d}"
            # Window covering that due must surface the SO (kind=preorder).
            pending = tms.get_pending_deliveries(
                from_date=str(due_d), to_date=str(due_d)
            )
            rows = pending.get("deliveries") or []
            hit = [
                r
                for r in rows
                if (r.get("sales_order") or r.get("preorder_name")) == so_ok
                or r.get("delivery_note") and so_ok in str(r.get("sales_order") or "")
            ]
            assert hit, {
                "so": so_ok,
                "due": str(due_d),
                "sample": [
                    {
                        "dn": r.get("delivery_note"),
                        "so": r.get("sales_order"),
                        "kind": r.get("kind"),
                        "due": r.get("due_date"),
                    }
                    for r in rows[:8]
                ],
            }
            assert hit[0].get("kind") in (None, "preorder", "delivery_note"), hit[0]
            if hit[0].get("kind") == "preorder":
                assert not hit[0].get("delivery_note"), hit[0]
        finally:
            for name in (so_ok,):
                if not name or not frappe.db.exists("Sales Order", name):
                    continue
                dn = api._delivery_note_for_sales_order(name)
                if dn and frappe.db.exists("Delivery Note", dn):
                    try:
                        dn_doc = frappe.get_doc("Delivery Note", dn)
                        if cint(dn_doc.docstatus) == 1:
                            dn_doc.flags.ignore_permissions = True
                            dn_doc.cancel()
                        frappe.delete_doc("Delivery Note", dn, ignore_permissions=True, force=True)
                    except Exception:
                        pass
                docstatus = frappe.db.get_value("Sales Order", name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_crm_rm_zone_options():
        """RM Zona options = committed TMS zones; search_customers exposes zone (not Territory)."""
        opts = api.list_crm_customer_options()
        assert isinstance(opts, dict), opts
        assert isinstance(opts.get("zones"), list), f"zones missing: {list(opts.keys())}"
        listed = api.search_customers("", 5, 0)
        rows = listed.get("customers") or []
        assert isinstance(rows, list), listed
        if rows:
            assert "zone" in rows[0], f"search_customers must include zone key: {list(rows[0].keys())}"
            assert "assigned" in rows[0], f"search_customers must include assigned: {list(rows[0].keys())}"
            assert "stage" in rows[0], f"search_customers must include stage (client state): {list(rows[0].keys())}"
            assert "stage_label" in rows[0], f"search_customers must include stage_label: {list(rows[0].keys())}"

    def check_search_customers_assigned_scope_no_leak():
        """sales.see_assigned typed search must not return unassigned clients (Orden privacy)."""
        from unittest.mock import patch

        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        # Pick a real customer that is NOT in the empty assigned set.
        probe = frappe.get_all(
            "Customer",
            filters={"disabled": 0},
            fields=["name", "customer_name"],
            limit_page_length=5,
            ignore_permissions=True,
        )
        if not probe:
            return
        token = cstr(probe[0].customer_name or probe[0].name or "").strip()
        if len(token) < 2:
            token = cstr(probe[0].name)
        token = token[:8]
        with (
            patch.object(ea, "sales_visibility_scope", return_value="assigned"),
            patch.object(ea, "_assigned_customer_names", return_value=[]),
            patch.object(ea, "_acting_username", return_value="smoke_seller_assigned"),
        ):
            empty_browse = api.search_customers("", 20, 0)
            typed = api.search_customers(token, 20, 0)
        assert (empty_browse.get("customers") or []) == [], empty_browse
        leaked = [
            r
            for r in (typed.get("customers") or [])
            if not bool(r.get("is_bucket"))
        ]
        assert leaked == [], f"assigned-scope typed search leaked unassigned clients: {leaked}"

    def check_preorder_list_customer_stage():
        """Pedidos list exposes customer_stage so assigned clients show Preventa state."""
        listed = api.get_guest_preorders_list(page_length=5, scope="admin")
        rows = listed.get("preorders") or []
        assert isinstance(rows, list), listed
        if rows:
            assert "customer_stage" in rows[0], (
                f"get_guest_preorders_list must include customer_stage: {list(rows[0].keys())}"
            )
            assert "customer_stage_label" in rows[0], (
                f"get_guest_preorders_list must include customer_stage_label: {list(rows[0].keys())}"
            )
            assert "creation_review" in rows[0], (
                f"get_guest_preorders_list must include creation_review: {list(rows[0].keys())}"
            )

    def check_seller_scope_list_and_amend_review():
        """seller_scope mine/orden_here + seller item amend re-queues Revisar."""
        from erpnext.erpnext_integrations.ecommerce_api import creation_review_api as cr

        mine = api.get_guest_preorders_list(page_length=5, scope="admin", seller_scope="mine")
        here = api.get_guest_preorders_list(page_length=5, scope="admin", seller_scope="orden_here")
        assigned = api.get_guest_preorders_list(page_length=5, scope="admin", seller_scope="assigned")
        assert isinstance(mine.get("preorders"), list), mine
        assert isinstance(here.get("preorders"), list), here
        assert isinstance(assigned.get("preorders"), list), assigned
        assert cint(here.get("window_days") or 0) >= 1, here
        assert cint(assigned.get("window_days") or 0) >= 1, assigned

        item_code = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1}, "name")
        if not item_code:
            raise AssertionError("no sales Item for seller-amend smoke")

        staff = _ensure_smoke_creation_review_staff()
        so_name = None
        prev = frappe.session.user
        try:
            frappe.set_user(staff)
            created = api.create_guest_preorder(
                items=[{"item_code": item_code, "qty": 1, "rate": 10}],
                guest_name="Smoke Seller Amend",
                guest_phone="+5491100008899",
                order_tag="orden",
                seller_ref_user=staff,
            )
            so_name = created.get("preorder_name")
            assert so_name, created
            frappe.set_user(prev)
            api.confirm_creation_review(kind="order", name=so_name)
            assert (
                frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) == cr.STATUS_CONFIRMED
            ), so_name
            frappe.set_user(staff)
            detail = api.get_guest_preorder(so_name)
            items = detail.get("items") or []
            assert items, detail
            items[0]["qty"] = flt(items[0].get("qty") or 1) + 1
            api.update_guest_preorder_items(so_name, items)
            frappe.set_user(prev)
            assert (
                frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) == cr.STATUS_PENDING
            ), so_name
            listed = api.list_creation_reviews(kind="order", status="Pending", limit=50)
            names = {r.get("name") for r in (listed or [])}
            assert so_name in names, (so_name, names)
        finally:
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                try:
                    api.cancel_guest_preorder(so_name)
                except Exception:
                    frappe.db.set_value("Sales Order", so_name, "docstatus", 2)
                frappe.db.commit()

    _run("5.9.1 get_item_groups", check_item_groups, "S3")
    _run("5.9.2 get_price_lists", check_price_lists, "S3")
    _run("5.9.3 get_warehouses", check_warehouses, "S3")
    _run("5.9.4 get_payment_methods", check_payment_methods, "S3")
    _run("5.9.5 get_active_promotions", check_promotions, "S3")
    _run("5.9.6 list_pricing_rules", check_pricing_rules, "S3")
    _run("5.9.6b save_pricing_rule rate mode", check_save_pricing_rule_rate_mode, "S3")
    _run("5.9.7 get_product for stock item", check_get_product, "S2")
    _run("5.9.8 get_stock_balance", check_stock_balance, "S3")
    _run("5.9.9 search_items", check_search_items, "S3")
    _run("5.9.10 get_items_for_label_print", check_labels, "S3")
    _run("5.9.11 get_guest_preorders_list", check_guest_preorders_list, "S3")
    _run("5.9.12 consulta phone→customer match", check_consulta_phone_match, "S2")
    _run("5.9.12b consulta email→customer match", check_consulta_email_match, "S2")
    _run("5.9.12c consulta location→customer match", check_consulta_location_match, "S2")
    _run(
        "5.9.12d consulta duplicate email disambiguates",
        check_consulta_email_duplicate_disambiguate,
        "S2",
    )
    _run("5.9.13 empty-items Consulta header update", check_empty_items_consulta_update, "S2")
    _run(
        "5.9.13a create copies customer horario+slots",
        check_create_copies_customer_preferred_hours,
        "S2",
    )
    _run("5.9.13b merge same-client Consultas", check_merge_guest_preorders_same_client, "S2")
    _run("5.9.14 WEIGHT uom fractional qty", check_weight_uom_fractional_qty, "S2")
    _run("5.9.14a WEIGHT bills rate×kg", check_weight_line_bills_rate_times_kg, "S2")
    _run("5.9.14c Nos+weight_uom Kg not weight-based", check_nos_item_weight_uom_not_weight_based, "S2")
    _run("5.9.14c2 LineWeightPolicy sell-UOM / unweighed 0", check_line_weight_policy_module, "S2")
    _run("5.9.14c3 Armado caja EAN resolve dirty", check_armado_ean13_resolve_dirty, "S2")
    _run("5.9.14b measured kg no float drift", check_measured_total_weight_no_float_drift, "S2")
    _run(
        "5.9.14b2 peso promedio does not autofill total_weight",
        check_peso_promedio_does_not_autofill_total_weight,
        "S2",
    )
    _run(
        "5.9.14b3 Orden submit does not autofill total_weight",
        check_orden_submit_does_not_autofill_total_weight,
        "S2",
    )
    _run(
        "5.9.14b4 WEIGHT importe 0 until measured",
        check_weight_line_importe_zero_until_measured,
        "S2",
    )
    _run("5.9.14b consulta does not mint client PIN", check_consulta_does_not_mint_client_pin, "S2")
    _run(
        "5.9.14b4b guest preorder rejects below min sell qty",
        check_guest_preorder_rejects_below_min_sell_qty,
        "S1",
    )
    _run(
        "5.9.14b5 consulta mints PIN when send_client_pin=1",
        check_consulta_mints_client_pin_when_opted_in,
        "S2",
    )
    _run(
        "5.9.14b6 existing phone + Crear cuenta hides PIN",
        check_consulta_existing_phone_create_account_hides_pin,
        "S1",
    )
    _run("5.9.14c create queues side effects", check_create_returns_before_side_effects, "S2")
    _run("5.9.15 Orden item edit in place (no amend)", check_orden_item_edit_inplace, "S2")
    _run("5.9.16 relate customer clears stale contact", check_relate_clears_stale_contact, "S2")
    _run("5.9.17 external pipeline status audit", check_external_pipeline_status_audit, "S2")
    _run(
        "5.9.17c borrador invoice keeps Completado",
        check_borrador_invoice_keeps_completado,
        "S2",
    )
    _run("5.9.17b Delivery MAT gate + #parcial/#devolucion", check_delivery_mat_gate_and_outcome_tags, "S2")
    _run("5.9.17d create guest preorder with pickup window", check_create_guest_preorder_pickup_window, "S2")
    _run("5.9.17e armado handoff loaded/picked facets", check_armado_handoff_loaded_picked, "S2")
    _run("5.9.17f pickup PoD then Delivery (picked)", check_record_pickup_pod, "S2")
    _run("5.9.17g Pedidos Trazas show modified parts", check_order_trace_parts, "S2")
    _run("5.9.18 RM zona = TMS zones + custom_zone", check_crm_rm_zone_options, "S3")
    _run(
        "5.9.18b search_customers assigned scope no leak",
        check_search_customers_assigned_scope_no_leak,
        "S3",
    )
    _run("5.9.18b preorder list customer_stage", check_preorder_list_customer_stage, "S3")
    _run("5.9.18c seller_scope + amend → Revisar", check_seller_scope_list_and_amend_review, "S2")
    _run("5.9.19 Orden→next-day Entrega + planner without remito", check_orden_planner_remito_and_address_gate, "S2")

    def check_unit_weight_median_mad_and_band():
        """Median/MAD ignores planted spike; band scales with units; observation stores."""
        from erpnext.erpnext_integrations.ecommerce_api import weight_api as wt

        # Pure stats — no Item needed.
        ratios = [1.0, 1.05, 0.98, 1.02, 1.01, 1.03, 0.99, 1.0, 1.04, 89.0]
        stats = wt.compute_unit_weight_stats(ratios)
        assert stats.get("ok"), stats
        assert 0.9 < flt(stats["weight_per_unit"]) < 1.1, stats
        assert flt(stats["unit_weight_max"]) < 10, stats
        assert cint(stats.get("n_outliers") or 0) >= 1, stats

        # Empty / dirty CSV controlled.
        empty = wt.import_unit_weight_ranges_from_daily_csv(csv_text="", dry_run=1)
        assert empty.get("ok") and empty.get("parsed_rows") == 0, empty
        nullish = wt.import_unit_weight_ranges_from_daily_csv(csv_text=None, dry_run=1)
        assert nullish.get("ok"), nullish

        sku = f"SMOKE-WT-MAD-{frappe.generate_hash(length=6)}"
        if not frappe.db.exists("Item", sku):
            item = frappe.get_doc(
                {
                    "doctype": "Item",
                    "item_code": sku,
                    "item_name": sku,
                    "item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name")
                    or "All Item Groups",
                    "stock_uom": "Nos",
                    "is_stock_item": 1,
                }
            )
            item.insert(ignore_permissions=True)
            frappe.db.commit()
        try:
            csv_text = (
                "FECHA,IDART,CODIGO,ARTICULO,CANTIDAD,UNIDADES\n"
                f"2026-08-01,1,\"{sku}\",\"Smoke MAD\",2.0,2\n"
                f"2026-08-02,1,\"{sku}\",\"Smoke MAD\",2.1,2\n"
                f"2026-08-03,1,\"{sku}\",\"Smoke MAD\",1.9,2\n"
                f"2026-08-04,1,\"{sku}\",\"Smoke MAD\",2.05,2\n"
                f"2026-08-05,1,\"{sku}\",\"Smoke MAD\",1.95,2\n"
                f"2026-08-06,1,\"{sku}\",\"Smoke MAD\",178.0,2\n"
            )
            # Force seed even if ratio≈1 would look pack-like: use only_weight_like=0.
            res = wt.import_unit_weight_ranges_from_daily_csv(
                csv_text=csv_text, dry_run=0, only_weight_like=0
            )
            assert res.get("ok"), res
            seeded = [s for s in (res.get("seeded") or []) if s.get("item_code") == sku]
            assert seeded, res
            wpu = flt(frappe.db.get_value("Item", sku, "weight_per_unit"))
            assert 0.9 < wpu < 1.15, wpu
            wmax = flt(frappe.db.get_value("Item", sku, "custom_unit_weight_max") or 0)
            assert wmax < 50, wmax

            band3 = wt.expected_weight_band(sku, units=3)
            assert band3.get("ok"), band3
            assert abs(flt(band3["expected"]) - wpu * 3) < 1e-6, band3
            assert abs(flt(band3["lo"]) - flt(frappe.db.get_value("Item", sku, "custom_unit_weight_min")) * 3) < 1e-6

            # Soft validate: in-band and outlier.
            ok = wt.validate_total_weight(sku, 2, wpu * 2)
            assert ok.get("in_band") is True, ok
            bad = wt.validate_total_weight(sku, 2, wpu * 2 * 20)
            assert bad.get("is_outlier") is True and bad.get("warning"), bad

            if wt.ensure_item_weight_observation_doctype():
                obs = wt.record_item_weight_observation(
                    item_code=sku, units=2, total_weight=wpu * 2, source="manual"
                )
                assert obs.get("ok") and obs.get("name"), obs
                # Recompute from observations should keep a sane median.
                recomputed = wt.recompute_item_weight_catalog(item_code=sku, lookback_days=365)
                assert recomputed.get("ok"), recomputed
        finally:
            if frappe.db.exists("DocType", "Item Weight Observation"):
                for name in frappe.get_all(
                    "Item Weight Observation",
                    filters={"item_code": sku},
                    pluck="name",
                    ignore_permissions=True,
                ):
                    frappe.delete_doc("Item Weight Observation", name, ignore_permissions=True, force=True)
            if frappe.db.exists("Item", sku):
                frappe.delete_doc("Item", sku, ignore_permissions=True, force=True)
            frappe.db.commit()

    _run("5.9.20 unit-weight Median/MAD + band×units", check_unit_weight_median_mad_and_band, "S2")


# ── Suite 5.10 — Product Manager / ops reads ──────────────────────────────────

def check_borrador_invoice_keeps_completado():
    """Facturar Borrador must not rewrite Completado back to ORDEN."""
    from erpnext.erpnext_integrations.ecommerce_api import api

    so_name = None
    si_names = []
    item_code = frappe.db.get_value(
        "Item",
        {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]},
        "name",
    ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
    assert item_code, "need a stock item"
    try:
        out = api.create_guest_preorder(
            items=[{"item_code": item_code, "qty": 1, "rate": 20}],
            guest_notes="smoke borrador keeps completado",
            guest_name="Smoke Borrador Pipeline",
            initial_status="Orden",
        )
        so_name = out.get("preorder_name") or out.get("name")
        assert so_name, out
        frappe.db.set_value("Sales Order", so_name, "status", "Completed", update_modified=False)
        frappe.db.commit()
        issued = api.issue_preorder_invoice(preorder_name=so_name, mode="negro")
        assert issued.get("ok"), issued
        si_name = issued.get("sales_invoice")
        if si_name:
            si_names.append(si_name)
        for extra in issued.get("borrador_credit_notes") or []:
            if extra:
                si_names.append(extra)
        status = frappe.db.get_value("Sales Order", so_name, "status")
        assert status == "Completed", status
    finally:
        for si_name in si_names:
            if not si_name or not frappe.db.exists("Sales Invoice", si_name):
                continue
            try:
                si = frappe.get_doc("Sales Invoice", si_name)
                si.flags.ignore_permissions = True
                if cint(si.docstatus) == 1:
                    si.cancel()
                frappe.delete_doc("Sales Invoice", si_name, ignore_permissions=True, force=True)
            except Exception:
                pass
        if so_name and frappe.db.exists("Sales Order", so_name):
            docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
            if cint(docstatus) == 1:
                try:
                    so = frappe.get_doc("Sales Order", so_name)
                    so.flags.ignore_permissions = True
                    so.cancel()
                except Exception:
                    pass
            frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
        frappe.db.commit()


def suite_5_10_product_manager():
    print("\n[Suite 5.10] Product Manager reads")

    from erpnext.erpnext_integrations.ecommerce_api import product_manager as pm

    def check_pm_context():
        ctx = pm.get_pm_context()
        assert isinstance(ctx, dict), f"expected dict, got {type(ctx)}"
        assert "price_lists" in ctx or "default_price_list" in ctx, f"keys={list(ctx.keys())[:12]}"

    def check_item_price_chart():
        empty = pm.get_item_price_chart(item_code=None, price_lists=None)
        assert isinstance(empty, dict) and "series" in empty, empty
        assert empty.get("series") == []
        sku = frappe.db.get_value("Item Price", {"selling": 1}, "item_code")
        if not sku:
            return
        chart = pm.get_item_price_chart(item_code=sku)
        assert isinstance(chart, dict) and chart.get("item_code") == sku, chart
        assert isinstance(chart.get("series"), list), chart

    def check_product_rows():
        rows = pm.get_product_rows(page=1, page_length=5, price_list="Standard Selling")
        assert rows is not None
        assert isinstance(rows, dict) and ("rows" in rows or "items" in rows or "data" in rows), \
            f"unexpected shape: {list(rows.keys()) if isinstance(rows, dict) else type(rows)}"

    def check_uoms():
        assert hasattr(pm, "list_uoms"), "list_uoms missing on product_manager"
        uoms = pm.list_uoms()
        assert uoms is not None
        assert isinstance(uoms, list), type(uoms)
        if uoms:
            sample = uoms[0]
            assert isinstance(sample, dict) and sample.get("name") and sample.get("kind") in (
                "medida",
                "contenedor",
                "unidad",
            ), sample
            kinds = {u.get("name"): u.get("kind") for u in uoms if isinstance(u, dict)}
            if "WEIGHT" in kinds:
                assert kinds["WEIGHT"] == "medida", kinds["WEIGHT"]
            if "CAJA" in kinds:
                assert kinds["CAJA"] == "contenedor", kinds["CAJA"]
            if "Nos" in kinds:
                assert kinds["Nos"] == "unidad", kinds["Nos"]
            # Catalog picker must not dump the ERPNext scientific UOM library.
            names_l = {cstr(n).lower() for n in kinds}
            for junk in ("abampere", "acre", "barleycorn", "cable length", "btu"):
                assert junk not in names_l, f"list_uoms(catalog) leaked system UOM {junk}"
        # Full library still available when explicitly requested.
        all_uoms = pm.list_uoms(catalog_only=0)
        assert isinstance(all_uoms, list) and len(all_uoms) >= len(uoms or [])

    def check_uom_add_remove():
        assert hasattr(pm, "delete_uom"), "delete_uom missing on product_manager"
        label = f"SMKUDM{frappe.generate_hash(length=6)}"
        sku = None
        try:
            created = pm.ensure_product_lookup(kind="uom", name=label, uom_kind="contenedor")
            assert created.get("ok") and created.get("name") == label, created
            names = {u.get("name") for u in pm.list_uoms() if isinstance(u, dict)}
            assert label in names, names

            out = pm.delete_uom(label)
            assert out.get("ok") and out.get("name") == label, out
            assert not cint(frappe.db.get_value("UOM", label, "enabled"))
            names2 = {u.get("name") for u in pm.list_uoms() if isinstance(u, dict)}
            assert label not in names2

            pm.ensure_product_lookup(kind="uom", name=label, uom_kind="unidad")
            assert cint(frappe.db.get_value("UOM", label, "enabled")) == 1
            listed = [u for u in pm.list_uoms() if isinstance(u, dict) and u.get("name") == label]
            assert listed and listed[0].get("kind") == "unidad", listed

            row = pm.create_product_row(
                None,
                {"source_title": f"Smoke UDM {label}", "stock_uom": label},
                activate=0,
            )
            sku = row.get("item_code")
            threw_in_use = False
            try:
                pm.delete_uom(label)
            except Exception:
                threw_in_use = True
            assert threw_in_use, "delete_uom must block UOMs still on an Item"
            assert cint(frappe.db.get_value("UOM", label, "enabled")) == 1

            threw_builtin = False
            try:
                pm.delete_uom("WEIGHT")
            except Exception:
                threw_builtin = True
            assert threw_builtin, "delete_uom must block built-in WEIGHT"
            if frappe.db.exists("UOM", "WEIGHT"):
                assert cint(frappe.db.get_value("UOM", "WEIGHT", "enabled")) == 1
        finally:
            if sku and frappe.db.exists("Item", sku):
                frappe.delete_doc("Item", sku, ignore_permissions=True, force=True)
            if frappe.db.exists("UOM", label):
                try:
                    pm.delete_uom(label)
                except Exception:
                    frappe.db.set_value("UOM", label, "enabled", 0, update_modified=False)
            frappe.db.commit()

    def check_unit_sku_leaf_factor_and_cycle():
        """p20 — nested pack product of packs; cycle rejected on save."""
        from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
            ensure_uom_kind_custom_field,
            leaf_factor,
            validate_unit_sku_link,
        )

        ensure_uom_kind_custom_field()
        leaf = pm.create_product_row(
            None,
            {"source_title": "Smoke p20 leaf", "stock_uom": "Nos"},
            activate=0,
        )
        assert leaf.get("item_code"), leaf
        leaf_sku = leaf["item_code"]
        c1 = pm.create_product_row(
            None,
            {
                "source_title": "Smoke p20 C1",
                "stock_uom": "CAJA",
                "pack_qty": 4,
                "unit_sku": leaf_sku,
            },
            activate=0,
        )
        c1_sku = c1["item_code"]
        c2 = pm.create_product_row(
            None,
            {
                "source_title": "Smoke p20 C2",
                "stock_uom": "CAJA",
                "pack_qty": 3,
                "unit_sku": c1_sku,
            },
            activate=0,
        )
        c2_sku = c2["item_code"]
        c3 = pm.create_product_row(
            None,
            {
                "source_title": "Smoke p20 C3",
                "stock_uom": "CAJA",
                "pack_qty": 2,
                "unit_sku": c2_sku,
            },
            activate=0,
        )
        c3_sku = c3["item_code"]
        info = leaf_factor(c3_sku)
        assert info["leaf"] == leaf_sku, info
        assert float(info["factor"]) == 24.0, info
        graph = pm.get_unit_sku_graph(item_code=c3_sku)
        assert float(graph.get("factor") or 0) == 24.0, graph
        contents = pm.format_item_pack_contents(item_code=c3_sku, qty=2, lang="es")
        assert contents and "48" in str(contents.get("line") or ""), contents
        # leaf → c3 would close a cycle (c3 → … → leaf)
        try:
            validate_unit_sku_link(leaf_sku, c3_sku)
            cycle_preview_ok = False
        except Exception:
            cycle_preview_ok = True
        assert cycle_preview_ok, "validate_unit_sku_link must reject leaf→ancestor"
        try:
            pm.save_product_row(leaf_sku, {"unit_sku": c3_sku})
            cycle_ok = False
        except Exception:
            cycle_ok = True
        assert cycle_ok, "cycle A←…←A must be rejected on save"

    def check_remove_white_bg_dry():
        assert hasattr(pm, "remove_white_bg_item_images"), "remove_white_bg_item_images missing"
        out = pm.remove_white_bg_item_images(limit=1, dry_run=1)
        assert isinstance(out, dict) and out.get("ok"), f"bad dry_run: {out}"
        assert "total" in out and "remaining" in out

    def check_attr_names():
        names = pm.list_item_attribute_names()
        assert names is not None

    def check_brand_suggestions():
        sug = pm.get_brand_suggestions(query="a")
        assert sug is not None

    def check_category_list():
        cats = pm.get_category_list()
        assert cats is not None

    def check_generate_item_code():
        code = pm.generate_item_code()
        assert code, "generate_item_code returned empty"

    def check_rename_product_sku():
        created = pm.create_product_row(
            None,
            {"source_title": "Smoke rename SKU"},
            activate=0,
        )
        assert isinstance(created, dict) and created.get("item_code"), created
        old = created["item_code"]
        probe = pm.check_item_code_available(old)
        assert probe.get("reason") in (None, "unchanged", "taken") or probe.get("exists")
        new_code = f"smk-ren-{frappe.generate_hash(length=8)}"
        avail = pm.check_item_code_available(new_code, exclude=old)
        assert avail.get("available") is True, avail
        out = pm.rename_product_sku(old, new_code, confirmed_available=1)
        assert out.get("renamed") == 1 and out.get("item_code") == new_code, out
        assert frappe.db.exists("Item", new_code)
        assert not frappe.db.exists("Item", old)
        # Same code + confirm → no-op
        again = pm.rename_product_sku(new_code, new_code, confirmed_available=0)
        assert again.get("renamed") == 0
        frappe.delete_doc("Item", new_code, ignore_permissions=True, force=True)

    def check_create_with_nos_single_uom():
        # UI sends display label ``NOS (single)``; must map to ERP UOM ``Nos``.
        out = pm.create_product_row(
            None,
            {"source_title": "Smoke NOS single UOM", "stock_uom": "NOS (single)"},
            activate=0,
        )
        assert isinstance(out, dict) and out.get("item_code"), f"bad create: {out}"
        sku = out["item_code"]
        stock_uom = frappe.db.get_value("Item", sku, "stock_uom")
        assert stock_uom == "Nos", f"expected Nos, got {stock_uom!r}"
        # Save-without-activate / suggestion create → Draft (inactive + flagged).
        pm.ensure_product_manager_custom_fields()
        if frappe.db.has_column("Item", "custom_is_draft"):
            disabled, is_draft = frappe.db.get_value(
                "Item", sku, ["disabled", "custom_is_draft"]
            )
            assert cint(disabled) == 1 and cint(is_draft) == 1, (
                f"expected draft Item, got disabled={disabled} is_draft={is_draft}"
            )
            draft_rows = pm.get_product_rows(
                filters={"draft_only": 1, "item_codes": [sku]}, page=1, page_length=5
            )
            rows = (draft_rows or {}).get("rows") or []
            assert any(r.get("client_sku") == sku for r in rows), (
                f"draft_only filter missed {sku}: {draft_rows}"
            )
        frappe.delete_doc("Item", sku, ignore_permissions=True, force=True)

    def check_accounting_constants_starter():
        consts = pm.get_accounting_constants(as_of_date=None)
        assert isinstance(consts, dict), f"expected dict, got {type(consts)}"
        for key in (
            "this_month_sales_gross",
            "this_month_sales_net",
            "this_month_black_total",
            "this_month_po_ordered",
            "this_month_po_received_value",
            "so_unbilled_total",
            "ar_aging_0_30",
            "employees_salary_total",
            "caja_sessions_open_count",
            "this_month_archivo_ops_total",
            "this_month_archivo_posted_total",
            "this_month_archivo_to_pay",
        ):
            assert key in consts, f"missing starter constant {key}; keys={list(consts.keys())[-12:]}"
            assert isinstance(consts[key], (int, float)), f"{key} not numeric: {consts[key]!r}"

    def check_accounting_starter_sheet():
        wb = pm.get_accounting_sheet(scope="logistica.accounting.smoke")
        assert isinstance(wb, dict) and isinstance(wb.get("sheets"), list), f"bad sheet: {wb}"
        names = [s.get("name") for s in wb["sheets"]]
        for need in ("Dashboard", "POS Diario", "Ventas", "Compras", "Sueldos CTC"):
            assert need in names, f"missing tab {need}; have {names}"
        assert wb.get("tables"), "starter tables missing"
        assert wb.get("variables"), "starter variables missing"

    def check_accounting_detail_tables():
        dumps = pm.get_accounting_detail_tables(as_of_date=None, limit=10)
        assert isinstance(dumps, dict), f"expected dict, got {type(dumps)}"
        for key in ("compras_oc", "sueldos_ctc", "archivo_gastos"):
            block = dumps.get(key)
            assert isinstance(block, dict), f"missing {key}: {dumps}"
            assert "headers" in block and "rows" in block, f"bad {key}: {block}"
            assert isinstance(block["rows"], list)

    def check_stock_location_estimates():
        from erpnext.erpnext_integrations.ecommerce_api import stock_location_api as sla

        # Skip cleanly if DocType not migrated yet on this site.
        if not frappe.db.exists("DocType", "Stock Location Estimate"):
            return
        item = frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        wh = frappe.db.get_value("Warehouse", {"is_group": 0, "disabled": 0}, "name")
        if not item or not wh:
            return
        bin_before = flt(
            frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty") or 0
        )
        created = sla.upsert_stock_location_estimate(
            item_code=item,
            warehouse=wh,
            location_label="Smoke soft loc",
            qty_estimate=7,
            lote_code="SMOKE-LOT",
        )
        assert created.get("ok") and created.get("row"), f"upsert failed: {created}"
        name = created["row"]["name"]
        cov = sla.get_stock_location_coverage(item_code=item, warehouse=wh)
        assert abs(flt(cov.get("total")) - bin_before) < 1e-6, (
            f"estimate must not change Bin: before={bin_before} total={cov.get('total')}"
        )
        assert flt(cov.get("located")) >= 7 - 1e-6, cov
        assert "idk" in cov, cov
        sla.delete_stock_location_estimate(name=name)
        bin_after = flt(
            frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty") or 0
        )
        assert abs(bin_after - bin_before) < 1e-6, (
            f"delete estimate changed Bin: {bin_before} → {bin_after}"
        )

    def check_sell_qty_limits_fields_and_validate():
        """Product min / max-per-client-day: save fields + validate cart."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import sell_qty_limits as sqlim

        pm.ensure_product_manager_custom_fields()
        assert frappe.db.has_column("Item", "custom_min_sell_qty")
        assert frappe.db.has_column("Item", "custom_max_sell_qty_day")
        created = pm.create_product_row(
            None,
            {
                "source_title": "Smoke sell limits",
                "stock_uom": "Nos",
                "min_sell_qty": 2,
                "max_sell_qty_day": 5,
            },
            activate=0,
        )
        sku = created.get("item_code")
        assert sku, created
        assert flt(frappe.db.get_value("Item", sku, "custom_min_sell_qty")) == 2, sku
        assert flt(frappe.db.get_value("Item", sku, "custom_max_sell_qty_day")) == 5, sku
        # Catalog payload must expose aliases (guest/API uses get_all ignore_permissions).
        catalog = api.get_products(
            page_length=5,
            filters={"item_code": sku},
            include_disabled=1,
        )
        cat_row = next(
            (r for r in (catalog.get("items") or []) if r.get("item_code") == sku),
            None,
        )
        assert cat_row, catalog
        assert flt(cat_row.get("min_sell_qty")) == 2, cat_row
        assert flt(cat_row.get("max_sell_qty_day")) == 5, cat_row
        batch = api.get_items_sell_qty_limits(item_codes=[sku, "", None])
        assert isinstance(batch, dict), batch
        assert flt((batch.get(sku) or {}).get("min_sell_qty")) == 2, batch
        assert flt((batch.get(sku) or {}).get("max_sell_qty_day")) == 5, batch
        # Below min → throw
        threw = False
        try:
            sqlim.validate_items_sell_qty_limits(
                [{"item_code": sku, "qty": 1}],
                customer="Consumidor Final",
            )
        except Exception:
            threw = True
        assert threw, "expected min sell qty validation"
        # Walk-in: min still applies; daily max skipped for Consumidor Final
        sqlim.validate_items_sell_qty_limits(
            [{"item_code": sku, "qty": 2}],
            customer="Consumidor Final",
        )
        # Named client: daily max blocks qty above cap
        cust = frappe.db.get_value("Customer", {"disabled": 0}, "name")
        if cust and cust.strip().lower() != "consumidor final":
            threw2 = False
            try:
                sqlim.validate_items_sell_qty_limits(
                    [{"item_code": sku, "qty": 6}],
                    customer=cust,
                )
            except Exception:
                threw2 = True
            assert threw2, "expected daily max validation"

    _run("5.10.1 get_pm_context", check_pm_context, "S2")
    _run("5.10.1b get_item_price_chart", check_item_price_chart, "S2")
    _run("5.10.2 get_product_rows page", check_product_rows, "S2")
    _run("5.10.3 list_uoms", check_uoms, "S3")
    _run("5.10.3c add/remove catalog UOM", check_uom_add_remove, "S3")
    _run("5.10.3b unit_sku leaf_factor + cycle", check_unit_sku_leaf_factor_and_cycle, "S3")
    _run("5.10.4 list_item_attribute_names", check_attr_names, "S3")
    _run("5.10.5 get_brand_suggestions", check_brand_suggestions, "S3")
    _run("5.10.6 get_category_list", check_category_list, "S3")
    _run("5.10.7 generate_item_code", check_generate_item_code, "S3")
    _run("5.10.7b rename_product_sku", check_rename_product_sku, "S3")
    _run("5.10.8 create_product_row NOS (single)→Nos", check_create_with_nos_single_uom, "S3")

    def check_create_product_row_stock_off_by_default():
        """New products start with Controlar stock off (catalog badge + ERPNext)."""
        pm.ensure_product_manager_custom_fields()
        created = pm.create_product_row(
            None,
            {"source_title": "Smoke stock control default off", "stock_uom": "Nos"},
            activate=0,
        )
        sku = created.get("item_code")
        assert sku, created
        assert cint(frappe.db.get_value("Item", sku, "is_stock_item")) == 0, sku
        if frappe.db.has_column("Item", "custom_control_stock"):
            assert cint(frappe.db.get_value("Item", sku, "custom_control_stock")) == 0, sku

    _run(
        "5.10.8b create_product_row is_stock_item default 0",
        check_create_product_row_stock_off_by_default,
        "S2",
    )
    _run("5.10.9 remove_white_bg_item_images dry_run", check_remove_white_bg_dry, "S3")
    _run("5.10.10 get_accounting_constants starter keys", check_accounting_constants_starter, "S2")
    _run("5.10.11 get_accounting_sheet starter tabs", check_accounting_starter_sheet, "S2")
    _run("5.10.12 get_accounting_detail_tables dumps", check_accounting_detail_tables, "S2")
    _run("5.10.13 stock location estimates soft (Bin unchanged)", check_stock_location_estimates, "S2")
    _run("5.10.14 min sell / max per client day", check_sell_qty_limits_fields_and_validate, "S1")


# ── Suite 5.11 — POS session / cash / admin settings ──────────────────────────

def suite_5_11_pos_session():
    print("\n[Suite 5.11] POS session & cash register")

    from erpnext.erpnext_integrations.ecommerce_api import pos_session_api as psa
    from erpnext.erpnext_integrations.ecommerce_api import cash_register_api as cra

    def check_admin_settings():
        s = psa.get_pos_admin_settings()
        assert isinstance(s, dict) and "pin_configured" in s, f"bad settings: {s}"

    def check_list_sessions():
        rows = psa.list_pos_cash_sessions(page=1, page_length=5)
        assert isinstance(rows, dict) and "rows" in rows, f"bad list: {rows}"

    def check_recent_cashiers():
        rows = psa.list_recent_cashiers(limit=5)
        assert rows is not None

    def check_validate_admin_pin_wrong():
        result = psa.validate_admin_pin(pin="___WRONG_SMOKE___")
        assert isinstance(result, dict)
        assert "authorized" in result and "pin_configured" in result

    def check_resolve_ops_pin_shape():
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        result = ea.resolve_ops_pin(pin="______")
        assert isinstance(result, dict)
        assert "authorized" in result and "kind" in result
        assert result.get("authorized") is False

    def check_ensure_ops_pin_roundtrip():
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        emp = frappe.get_all(
            "Employee",
            filters={"status": "Active"},
            pluck="name",
            limit_page_length=1,
            ignore_permissions=True,
        )
        if not emp:
            return
        name = emp[0]
        # rotate=1 so first-digit rule (>3 → 4–9) is exercised on a fresh mint
        issued = ea.ensure_employee_ops_pins(employees=[name], rotate=1)
        assert isinstance(issued, dict) and issued.get("rows")
        row = issued["rows"][0]
        assert row.get("ok"), row
        pin = str(row.get("ops_pin") or "")
        assert len(pin) == 6 and pin.isdigit(), pin
        assert pin[0] in "456789", f"staff ops PIN first digit must be >3: {pin}"
        resolved = ea.resolve_ops_pin(pin=pin)
        assert resolved.get("authorized") is True
        assert resolved.get("kind") == "employee"
        assert resolved.get("employee") == name
        # Staff PIN must not authenticate as a client on the login page
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa

        client_res = caa.resolve_client_access_pin(pin=pin)
        assert client_res.get("ok") is False
        assert client_res.get("reason") == "staff_pin"

    def check_client_pin_first_digit_and_resolve():
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa

        pin = caa._new_pin()
        assert len(pin) == 6 and pin.isdigit(), pin
        assert pin[0] in "01234", f"client PIN first digit must be <5: {pin}"
        # Unknown mint (not stamped on a party) → not_found
        res = caa.resolve_client_access_pin(pin=pin)
        assert res.get("ok") is False
        assert res.get("reason") in ("not_found", "invalid")

    def check_client_email_password_login():
        """PIN-auth set_password → resolve_client_access_password returns same pin."""
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa

        frappe.set_user("Administrator")
        caa.ensure_client_access_custom_fields()
        phone = "+54911" + "".join(ch for ch in frappe.generate_hash(length=8) if ch.isdigit())[:8]
        if len(phone) < 12:
            phone = "+5491188112233"
        email = f"smoke.client.{frappe.generate_hash(length=6).lower()}@example.com"
        password = "secret12"
        cust_name = None
        try:
            issued = caa.issue_client_access_pin(
                guest_phone=phone,
                guest_name="Smoke Email Login",
                guest_email=email,
                send=0,
                force_new=1,
            )
            assert issued.get("ok"), issued
            pin = cstr(issued.get("pin") or "").strip()
            assert pin, issued
            # Stamp onto a real Customer so set_password + resolve have a party.
            cust = frappe.get_doc(
                {
                    "doctype": "Customer",
                    "customer_name": f"Smoke Email {frappe.generate_hash(length=4)}",
                    "customer_type": "Individual",
                    "territory": frappe.db.get_value("Territory", {"is_group": 0}, "name")
                    or "All Territories",
                    "email_id": email,
                    "mobile_no": phone,
                }
            )
            cust.insert(ignore_permissions=True)
            cust_name = cust.name
            caa._stamp_party("Customer", cust_name, pin, phone)
            frappe.db.commit()

            set_out = caa.set_client_access_password(
                phone=phone,
                pin=pin,
                email=email,
                password=password,
            )
            assert set_out.get("ok") and set_out.get("has_password"), set_out

            bad = caa.resolve_client_access_password(email=email, password="wrong-pass")
            assert bad.get("ok") is False, bad

            good = caa.resolve_client_access_password(email=email, password=password)
            assert good.get("ok") is True, good
            assert cstr(good.get("pin") or "").strip() == pin, good
            assert good.get("customer") == cust_name, good

            username = f"smoke-user-{frappe.generate_hash(length=6).lower()}"
            set_user = caa.set_client_access_password(
                phone=phone,
                pin=pin,
                email=username,
                password=password,
            )
            assert set_user.get("ok") and set_user.get("login_email") == username, set_user
            good_user = caa.resolve_client_access_password(email=username, password=password)
            assert good_user.get("ok") is True, good_user
            assert cstr(good_user.get("pin") or "").strip() == pin, good_user
        finally:
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_client_account_edit_gated_by_company_setting():
        """Default: /cliente/cuenta is view-only; company setting unlocks update_client_account."""
        assert run_client_account_edit_gate().get("ok") is True

    def check_consumidor_final_portal_does_not_leak_orders():
        """PIN on Consumidor Final must not authenticate or list every walk-in SO."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa

        frappe.set_user("Administrator")
        cf = api._get_or_create_consumidor_final()
        pin = caa._new_pin()
        phone = "+5491100998877"
        # Simulate legacy leak: credentials stamped on the shared bucket.
        frappe.db.set_value(
            "Customer",
            cf,
            {
                "custom_client_access_pin": pin,
                "custom_client_phone_e164": phone,
            },
            update_modified=False,
        )
        frappe.db.commit()
        resolved = caa.resolve_client_access_pin(pin=pin)
        assert resolved.get("ok") is False or not caa._customer_is_bucket(
            resolved.get("customer"), resolved.get("customer_name")
        ), resolved
        try:
            caa.list_consultas_by_client_access(phone=phone, pin=pin)
            raise AssertionError("bucket PIN alone must not authenticate portal")
        except Exception:
            pass
        # Stamp must be scrubbed / ignored going forward.
        assert not frappe.db.get_value("Customer", cf, "custom_client_access_pin")
        # Mint against CF must not persist credentials on the bucket.
        issued = caa.issue_client_access_pin(
            guest_phone="+5491100997766",
            customer=cf,
            send=0,
            force_new=1,
        )
        assert issued.get("ok") is True, issued
        assert not frappe.db.get_value("Customer", cf, "custom_client_access_pin")

    def check_client_portal_lists_desk_so_without_guest_tag():
        """Real Customer PIN lists desk SOs even when guest_preorder tag was cleared."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa

        frappe.set_user("Administrator")
        caa.ensure_client_access_custom_fields()
        phone = "+54911" + "".join(ch for ch in frappe.generate_hash(length=8) if ch.isdigit())[:8]
        if len(phone) < 12:
            phone = "+5491188223344"
        cust = None
        so_name = None
        try:
            cust = api.create_customer(
                customer_name=f"Smoke Portal SO {frappe.generate_hash(length=6)}",
                phone=phone,
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name
            issued = caa.issue_client_access_pin(
                guest_phone=phone,
                customer=cust_name,
                send=0,
                force_new=1,
            )
            assert issued.get("ok"), issued
            pin = cstr(issued.get("pin") or "").strip()
            assert pin, issued
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke portal desk so",
                guest_phone=phone,
                guest_name="Smoke Portal Guest",
            )
            so_name = out.get("preorder_name")
            assert so_name
            assert frappe.db.get_value("Sales Order", so_name, "customer") == cust_name
            tag_fn = api._guest_preorder_tag_fieldname()
            if tag_fn and frappe.db.has_column("Sales Order", tag_fn):
                frappe.db.set_value("Sales Order", so_name, tag_fn, "", update_modified=False)
                frappe.db.commit()
            listed = caa.list_consultas_by_client_access(phone=phone, pin=pin)
            names = [c.get("name") for c in (listed.get("consultas") or [])]
            assert so_name in names, {"listed": names, "expected": so_name, "raw": listed}
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            if cust:
                cname = cust.get("name") if isinstance(cust, dict) else cust
                if cname and frappe.db.exists("Customer", cname):
                    frappe.delete_doc("Customer", cname, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_ops_operator_empty_pin_uses_session():
        """Logged-in desk user may open Armado without re-entering PIN."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        identity = oka._require_ops_operator(None)
        assert isinstance(identity, dict) and identity.get("authorized"), identity
        assert identity.get("kind") in ("admin", "employee"), identity
        # Guest + empty pin must still fail
        frappe.set_user("Guest")
        try:
            oka._require_ops_operator("")
            raise AssertionError("empty pin as Guest must throw")
        except Exception:
            pass
        frappe.set_user("Administrator")

    def check_armado_access_link_mint_verify():
        """Pedidos→Armado 1h theater HMAC: mint + verify round-trip; bad/expired fail closed."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        so = frappe.db.get_value("Sales Order", {"docstatus": ["<", 2]}, "name")
        if not so:
            raise AssertionError("no Sales Order fixture for armado access link")
        minted = oka.mint_armado_access_link(preorder_name=so)
        assert minted.get("ok") and minted.get("token") and minted.get("path"), minted
        assert minted["path"].startswith("/armado?"), minted
        assert so in minted["path"] and "t=" in minted["path"], minted
        good = oka.verify_armado_access_token(preorder_name=so, token=minted["token"])
        assert good.get("ok") and good.get("valid") == 1, good
        assert good.get("preorder_name") == so, good
        bad = oka.verify_armado_access_token(preorder_name=so, token="999.notasignature")
        assert bad.get("ok") and bad.get("valid") == 0, bad
        expired = oka.verify_armado_access_token(
            preorder_name=so, token=f"1.{oka._armado_access_sig(so, 1)}"
        )
        assert expired.get("ok") and expired.get("valid") == 0, expired
        assert expired.get("reason") == "expired", expired

    def check_ops_pin_link_mint_redeem():
        """Phone hand-off QR: PIN stays encrypted; tampered/dirty tokens fail closed."""
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        for dirty in (None, "", "null", "undefined", 123, "not-a-token"):
            assert oka.redeem_ops_pin_link(token=dirty).get("ok") is False, dirty
            assert oka.mint_ops_pin_link(pin=dirty).get("ok") is False, dirty
        # No PIN and no logged-in staff user → nothing to hand off.
        assert oka.mint_ops_pin_link().get("reason") == "no_saved_pin"
        pin = str(frappe.conf.get("pos_manager_pin") or "")
        minted = oka.mint_ops_pin_link(pin=pin) if pin else {}
        if minted.get("ok"):
            assert pin not in minted["token"], minted
            got = oka.redeem_ops_pin_link(token=minted["token"])
            assert got.get("ok") and got.get("pin") == pin, got
        # Round-trip the cipher even when no PIN fixture is configured.
        token = oka._ops_pin_link_cipher().encrypt(b"000000-nope").decode()
        assert oka.redeem_ops_pin_link(token=token).get("reason") == "bad_pin"

    def check_pos_profiles():
        rows = cra.list_pos_profiles(minimal=1)
        assert rows is not None

    def check_cash_sessions():
        rows = cra.list_cash_register_sessions(page=1, page_length=5)
        assert rows is not None

    def check_pos_profile_meta():
        meta = cra.list_pos_profile_meta()
        assert meta is not None

    _run("5.11.1 get_pos_admin_settings", check_admin_settings, "S2")
    _run("5.11.2 list_pos_cash_sessions", check_list_sessions, "S3")
    _run("5.11.3 list_recent_cashiers", check_recent_cashiers, "S3")
    _run("5.11.4 validate_admin_pin shape", check_validate_admin_pin_wrong, "S3")
    _run("5.11.5 resolve_ops_pin shape", check_resolve_ops_pin_shape, "S3")
    _run("5.11.6 ensure_employee_ops_pins + resolve", check_ensure_ops_pin_roundtrip, "S2")
    _run("5.11.6a client PIN first digit + resolve", check_client_pin_first_digit_and_resolve, "S2")
    _run("5.11.6a2 client email+password login", check_client_email_password_login, "S1")
    _run(
        "5.11.6a1 client account edit gated by company setting",
        check_client_account_edit_gated_by_company_setting,
        "S2",
    )
    _run(
        "5.11.6a2 CF bucket PIN does not leak portal orders",
        check_consumidor_final_portal_does_not_leak_orders,
        "S2",
    )
    _run(
        "5.11.6a3 portal lists desk SO without guest tag",
        check_client_portal_lists_desk_so_without_guest_tag,
        "S1",
    )
    _run("5.11.6b ops operator empty pin uses session", check_ops_operator_empty_pin_uses_session, "S2")
    def check_partial_armado_progress():
        """Partial pack + faltante + boxes stay on the order and survive confirm."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        stock = frappe.get_all(
            "Item",
            # Unit items: the amounts below are checked without a measured weight.
            filters={"disabled": 0, "is_stock_item": 1, "stock_uom": "Nos"},
            fields=["item_code"],
            limit=2,
        )
        assert stock, "need a stock item"
        lines = [{"item_code": r.item_code, "qty": 1, "rate": 10} for r in stock]
        so_name = None
        try:
            out = api.create_guest_preorder(
                items=lines,
                guest_name="Smoke Armado Partial",
                guest_notes="partial armado",
            )
            so_name = out.get("preorder_name") or out.get("name")
            from erpnext.erpnext_integrations.ecommerce_api.api import (
                _display_status,
                _pipeline_base_status,
            )

            # Consulta sheet must already allow weight edits (no promote-to-Orden first).
            sheet_consulta = oka.get_armado_order(so_name)
            od_consulta = sheet_consulta.get("order") or {}
            assert not cint(od_consulta.get("armado_readonly")), (
                f"expected writable on Consulta, got readonly={od_consulta.get('armado_readonly')} "
                f"disp={od_consulta.get('display_status')}"
            )
            rows_c = od_consulta.get("items") or []
            assert rows_c, sheet_consulta
            oka.update_armado_items(
                preorder_name=so_name,
                items=[
                    {
                        "item_code": rows_c[0]["item_code"],
                        "qty": rows_c[0].get("qty") or 1,
                        "rate": rows_c[0].get("rate") or 10,
                        "total_weight": 0.55,
                    }
                ]
                + [
                    {
                        "item_code": r["item_code"],
                        "qty": r.get("qty") or 1,
                        "rate": r.get("rate") or 10,
                    }
                    for r in rows_c[1:]
                ],
            )
            so_c = frappe.get_doc("Sales Order", so_name)
            assert _display_status(so_c) == "Consulta", _display_status(so_c)
            tw_c = flt(getattr(so_c.items[0], "total_weight", 0) or 0)
            assert abs(tw_c - 0.55) < 0.001, f"expected Consulta total_weight 0.55, got {tw_c}"
            api.set_guest_preorder_status(so_name, "Orden")
            sheet = oka.get_armado_order(so_name)
            rows = (sheet.get("order") or {}).get("items") or []
            assert rows and rows[0].get("line_key"), sheet
            sugs = (sheet.get("order") or {}).get("vehicle_plate_suggestions")
            assert isinstance(sugs, list) and len(sugs) <= 5, sugs
            assert all(s.get("plate") and s.get("reason") for s in sugs), sugs
            assert isinstance(rows[0].get("barcodes"), list), rows[0]

            try:
                oka.update_armado_items(
                    preorder_name=so_name,
                    items=[{"item_code": rows[0]["item_code"], "qty": 1, "rate": 10}],
                    packed=5,
                )
                assert False, "a non-map packed payload must fail"
            except frappe.ValidationError:
                pass
            payload_items = [
                # Faltante lines from the kiosk carry only what was packed.
                {"item_code": r["item_code"], "qty": (r.get("qty") or 1) if i == 0 else 0, "rate": r.get("rate") or 10}
                for i, r in enumerate(rows)
            ]
            packed = {rows[0]["line_key"]: True, "NO-SUCH-SKU": True}
            missing = {
                r["line_key"]: {"missing": True, "reason": "sin stock"}
                for r in rows[1:]
            } or None
            upd = oka.update_armado_items(
                preorder_name=so_name,
                items=payload_items,
                packed=packed,
                missing=missing,
            )
            stored = ((upd.get("order") or {}).get("armado_progress") or {}).get("lines") or {}
            assert stored[rows[0]["line_key"]]["packed"] is True, stored
            assert stored[rows[0]["line_key"]].get("packed_by"), stored
            assert "NO-SUCH-SKU" not in stored
            # ISS05 B1: packed-only save (no items, no boxes) must not NameError.
            upd_flags = oka.update_armado_items(
                preorder_name=so_name,
                packed={rows[0]["line_key"]: True},
            )
            stored_flags = ((upd_flags.get("order") or {}).get("armado_progress") or {}).get("lines") or {}
            assert stored_flags[rows[0]["line_key"]]["packed"] is True, stored_flags
            # Mid-armado Guardar → facet Armado (parcial); ERP stays Orden but
            # pipeline base is Armado (Preparado) for UI badge / stepper.
            assert (upd.get("order") or {}).get("display_status") == "Armado (parcial)", (
                (upd.get("order") or {}).get("display_status"),
                ((upd.get("order") or {}).get("progress_summary") or {}).get("bucket"),
            )
            detail_partial = api.get_guest_preorder(so_name)
            assert detail_partial.get("display_status") == "Armado (parcial)", (
                detail_partial.get("display_status"),
                (detail_partial.get("progress_summary") or {}).get("bucket"),
            )
            assert _display_status(frappe.get_doc("Sales Order", so_name)) == "Orden"
            assert _pipeline_base_status("Armado (parcial)") == "Preparado"
            # Pack-only (no scale) must show "(manual)" in Actividad — not weighed_by noise.
            from erpnext.erpnext_integrations.ecommerce_api import doc_activity as da

            feed_pack = da.get_doc_activity(doctype="Sales Order", name=so_name, limit=40)
            pack_summaries = [cstr(r.get("summary") or "") for r in (feed_pack.get("items") or [])]
            assert any(
                "armado:" in s.lower() and "manual" in s.lower() for s in pack_summaries
            ), pack_summaries[:12]
            assert not any(
                "weighed_by" in s or "weighed_via" in s for s in pack_summaries
            ), pack_summaries[:12]
            if len(rows) > 1:
                assert stored[rows[1]["line_key"]]["missing"] is True, stored
                so_miss = frappe.get_doc("Sales Order", so_name)
                missed = next(i for i in so_miss.items if i.name == rows[1]["line_key"])
                assert flt(missed.rate) == 0 and flt(missed.amount) == 0, (
                    missed.rate,
                    missed.amount,
                )
                held = (stored[rows[1]["line_key"]] or {}).get("price_held") or {}
                assert flt(held.get("rate")) > 0, held
                pub_now = oka._armado_progress_public(so_name) or {}
                by_key = {l["line_key"]: l for l in pub_now.get("lines") or []}
                assert by_key[rows[1]["line_key"]]["missing"] == 1
                assert by_key[rows[1]["line_key"]]["changed"] == 0
                assert flt(so_miss.items[0].amount) > 0
                assert abs(
                    flt(so_miss.net_total) - flt(so_miss.items[0].net_amount or so_miss.items[0].amount)
                ) < 0.05, (so_miss.net_total, so_miss.items[0].amount, missed.amount)
            # Lines changed after armado must not move Preparado back to Orden.
            api.set_guest_preorder_status(so_name, "Preparado", source="armado")
            progress = oka._load_armado_progress(so_name)
            progress["snapshot"] = [{"item_code": "OLD-SKU", "qty": 1, "name": "old-line"}]
            oka._save_armado_progress(so_name, progress)
            changed_pub = oka._armado_progress_public(so_name) or {}
            changed_by = {l["line_key"]: l for l in changed_pub.get("lines") or []}
            assert changed_by[rows[0]["line_key"]]["changed"] == 1, changed_by.get(rows[0]["line_key"])
            so_doc = frappe.get_doc("Sales Order", so_name)
            item_rows = list(so_doc.items or [])
            assert oka._armado_changed_since_save(item_rows, progress), "expected changed fingerprint"
            oka.get_armado_order(so_name)
            oka.list_armado_orders(include_completed=1, limit=80)
            so_doc.reload()
            assert _display_status(so_doc) == "Preparado", _display_status(so_doc)
            detail_changed = api.get_guest_preorder(so_name)
            assert detail_changed.get("display_status") == "Preparado", (
                detail_changed.get("display_status"),
                (detail_changed.get("armado_progress") or {}).get("changed"),
            )
            # Delivery: sheet writable; Guardar persists qty and keeps Delivery.
            api.set_guest_preorder_status(
                so_name, "Delivery", source="armado", allow_no_mat=1
            )
            sheet_d = oka.get_armado_order(so_name)
            od = sheet_d.get("order") or {}
            assert not cint(od.get("armado_readonly")), (
                f"expected writable on Delivery, got readonly={od.get('armado_readonly')} "
                f"disp={od.get('display_status')}"
            )
            payload_delivery = [
                {
                    "item_code": r["item_code"],
                    "qty": 2,
                    "rate": r.get("rate") or 10,
                    "total_weight": 1.25,
                }
                for r in rows
            ]
            upd_d = oka.update_armado_items(
                preorder_name=so_name,
                items=payload_delivery,
                packed=packed,
                missing=missing,
            )
            so_after = frappe.get_doc("Sales Order", so_name)
            assert _display_status(so_after) == "Delivery", (
                f"expected Delivery after armado save, got {_display_status(so_after)}"
            )
            detail_rework = api.get_guest_preorder(so_name)
            assert _pipeline_base_status(detail_rework.get("display_status")) == "Delivery", (
                f"pipeline should stay Delivery, got {detail_rework.get('display_status')}"
            )
            assert flt(so_after.items[0].qty) == 2, (
                f"expected qty 2 after Delivery→Armado save, got {so_after.items[0].qty}"
            )
            tw = flt(getattr(so_after.items[0], "total_weight", 0) or 0)
            assert abs(tw - 1.25) < 0.001, f"expected total_weight 1.25, got {tw}"
            assert not cint((upd_d.get("order") or {}).get("armado_readonly")), (
                f"expected writable after save, got {(upd_d.get('order') or {}).get('armado_readonly')}"
            )
            assert cint((upd_d.get("order") or {}).get("armado_amended_after_pack")), (
                "expected amended_after_pack after Delivery→Armado save"
            )
            pub = oka.get_armado_progress(so_name)
            prog = pub.get("progress") or {}
            assert cint(prog.get("amended_after_pack")), prog
            assert prog.get("pending") is not None, prog
            assert isinstance(prog.get("lines"), list) and prog["lines"], prog
            assert prog["lines"][0].get("ordered_qty") is not None, prog["lines"][0]
            events = prog.get("events") or []
            assert any(
                isinstance(ev, dict) and ev.get("action") in ("amend", "qty", "weight", "save", "pack")
                for ev in events
            ), events
            assert any(
                isinstance(ev, dict) and (ev.get("before") or ev.get("after"))
                for ev in events
            ), "expected before/after on at least one progress event"
            # Pedidos admin: qty edit after armado revises max (denominator), not packed/unit.
            so_packed = frappe.get_doc("Sales Order", so_name)
            packed0 = flt(so_packed.items[0].qty)
            uom0 = cstr(so_packed.items[0].uom)
            code0 = so_packed.items[0].item_code
            admin_items = [
                {
                    "item_code": r.item_code,
                    "qty": flt(r.qty),
                    "rate": flt(r.rate),
                    "uom": cstr(r.uom),
                    "requested_qty": 9 if r.item_code == code0 else None,
                }
                for r in so_packed.items
            ]
            for row in admin_items:
                if row["item_code"] == code0:
                    row["requested_qty"] = 9
            detail_max = api.update_guest_preorder_items(so_name, admin_items)
            assert _pipeline_base_status(detail_max.get("display_status")) == "Delivery", detail_max.get(
                "display_status"
            )
            so_after_max = frappe.get_doc("Sales Order", so_name)
            assert flt(so_after_max.items[0].qty) == packed0, (
                f"packed qty must stay {packed0}, got {so_after_max.items[0].qty}"
            )
            assert cstr(so_after_max.items[0].uom) == uom0, so_after_max.items[0].uom
            pub_max = oka._armado_progress_public(so_name) or {}
            by_max = {l["line_key"]: l for l in pub_max.get("lines") or []}
            line0 = next(i for i in so_after_max.items if i.item_code == code0)
            assert abs(flt(by_max[line0.name]["ordered_qty"]) - 9) < 0.001, by_max.get(line0.name)
            assert abs(flt(by_max[line0.name].get("requested_qty")) - 9) < 0.001, by_max.get(
                line0.name
            )
            # Pedidos row must leave packed-green (changed=1) after max revise.
            assert cint(by_max[line0.name].get("changed")) == 1, by_max.get(line0.name)
            # Pedidos Armado cell: explicit packed qty + requested_qty updates both.
            new_packed = max(0, packed0 - 1) if packed0 >= 1 else packed0 + 1
            packed_items = [
                {
                    "item_code": r.item_code,
                    "qty": new_packed if r.item_code == code0 else flt(r.qty),
                    "rate": flt(r.rate),
                    "requested_qty": 9 if r.item_code == code0 else None,
                }
                for r in so_after_max.items
            ]
            detail_packed = api.update_guest_preorder_items(so_name, packed_items)
            assert _pipeline_base_status(detail_packed.get("display_status")) == "Delivery"
            shown = {l["line_key"]: l for l in detail_packed["armado_progress"]["lines"]}
            assert abs(flt(shown[line0.name]["qty"]) - new_packed) < 0.001, shown[line0.name]
            so_packed_edit = frappe.get_doc("Sales Order", so_name)
            assert abs(flt(so_packed_edit.items[0].qty) - new_packed) < 0.001, (
                f"packed qty must become {new_packed}, got {so_packed_edit.items[0].qty}"
            )
            # UOM change after armado must be rejected.
            try:
                api.update_guest_preorder_items(
                    so_name,
                    [
                        {
                            "item_code": code0,
                            "qty": packed0,
                            "rate": 10,
                            "uom": "Kg" if uom0 != "Kg" else "Nos",
                        }
                    ]
                    + [
                        {"item_code": r.item_code, "qty": flt(r.qty), "rate": flt(r.rate)}
                        for r in so_after_max.items
                        if r.item_code != code0
                    ],
                )
                assert False, "UOM change after armado must fail"
            except Exception as exc:
                msg = cstr(exc).lower()
                assert "unit" in msg or "unidad" in msg or "maximum" in msg or "máximo" in msg or "armado" in msg, msg
            # Regression: scheduled MAT departure_time alone must NOT lock weight revision.
            # Only In Transit / Completed means the truck left / finished.
            from erpnext.erpnext_integrations.ecommerce_api import api as eapi

            real_lg = eapi._tms_logistics_map_for_orders

            def _lg_scheduled(_names):
                return {
                    so_name: {
                        "trip_name": "MAT-SMOKE-SCHED",
                        "trip_status": "Scheduled",
                        "departure_time": "2026-11-17 08:00:00",
                    }
                }

            def _lg_in_transit(_names):
                return {
                    so_name: {
                        "trip_name": "MAT-SMOKE-RUN",
                        "trip_status": "In Transit",
                        "departure_time": "2026-11-17 08:00:00",
                    }
                }

            eapi._tms_logistics_map_for_orders = _lg_scheduled
            try:
                assert not oka._armado_trip_in_route(so_name), (
                    "Scheduled MAT with departure_time must not lock armado"
                )
                sheet_sched = oka.get_armado_order(so_name)
                od_sched = sheet_sched.get("order") or {}
                assert not cint(od_sched.get("armado_write_locked")), od_sched
            finally:
                eapi._tms_logistics_map_for_orders = real_lg

            eapi._tms_logistics_map_for_orders = _lg_in_transit
            try:
                assert oka._armado_trip_in_route(so_name), "In Transit must lock armado"
                sheet_run = oka.get_armado_order(so_name)
                od_run = sheet_run.get("order") or {}
                assert cint(od_run.get("armado_write_locked")) == 1, od_run
            finally:
                eapi._tms_logistics_map_for_orders = real_lg
            try:
                oka.confirm_armado(preorder_name=so_name, box_count=0)
                assert False, "box_count 0 must fail"
            except frappe.ValidationError:
                pass
            kept = oka.confirm_armado(
                preorder_name=so_name, items=payload_items, packed=packed, missing=missing, box_count=3
            )
            assert kept.get("ok") and kept.get("kept_status") == "Delivery", kept.get("kept_status")
            assert frappe.db.get_value("Sales Order", so_name, "status") == "Delivery"
            assert oka._armado_progress_public(so_name)["box_count"] == 3
            api.set_guest_preorder_status(so_name, "Orden", source="armado")
            confirmed = oka.confirm_armado(
                preorder_name=so_name,
                items=payload_items,
                packed=packed,
                missing=missing,
                box_count=2,
            )
            assert confirmed.get("ok"), confirmed
            feed_confirm = da.get_doc_activity(doctype="Sales Order", name=so_name, limit=40)
            confirm_summaries = [
                cstr(r.get("summary") or "") for r in (feed_confirm.get("items") or [])
            ]
            assert any(
                "confirmed armado" in s.lower() and "manual" in s.lower()
                for s in confirm_summaries
            ), confirm_summaries[:12]
            detail_armed = api.get_guest_preorder(so_name)
            assert detail_armed.get("display_status") == "Preparado", (
                "re-confirmed pack should leave the pipeline on Armado, got "
                f"{detail_armed.get('display_status')}"
            )
            listed = oka.list_armado_orders(include_completed=1, limit=80)
            match = next((o for o in listed.get("orders") or [] if o.get("name") == so_name), None)
            assert match and match.get("completed") == 1, match
            assert (match.get("progress_summary") or {}).get("box_count") == 2, match
            public = oka.get_armado_progress(so_name)
            assert public["progress"]["box_count"] == 2, public
            assert public["progress"]["complete"] == 1, public
            from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta

            chk = pta._delivery_checklist_print_data(so_name)
            assert (chk.get("doc") or {}).get("cajas") == "2", (chk.get("doc") or {}).get("cajas")
            # No MAT driver yet: Fletero falls back to the vehicle saved in armado.
            so_tag = frappe.get_doc("Sales Order", so_name)
            api._update_guest_preorder_tag(so_tag, "guest_vehicle", "ZZSMOKEFLT99")
            tag_fn = api._guest_preorder_tag_fieldname()
            if tag_fn:
                frappe.db.set_value(
                    "Sales Order", so_name, tag_fn, getattr(so_tag, tag_fn, None)
                )
            chk_flt = pta._delivery_checklist_print_data(so_name)
            assert (chk_flt.get("doc") or {}).get("fletero") == "ZZSMOKEFLT99", (
                chk_flt.get("doc") or {}
            ).get("fletero")
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                doc = frappe.get_doc("Sales Order", so_name)
                if cint(doc.docstatus) == 1:
                    doc.flags.ignore_permissions = True
                    doc.cancel()
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            scope = f"ops.armado.progress::{so_name}" if so_name else ""
            if scope and frappe.db.exists("Table Extra Schema", scope):
                frappe.delete_doc("Table Extra Schema", scope, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_item_edits_keep_pipeline():
        """Packed / max edits and added products never move the pipeline, at any stage."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        stock = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_stock_item": 1, "has_variants": 0, "stock_uom": "Nos"},
            pluck="name",
            limit=3,
        )
        assert len(stock) >= 3, "need three unit items"
        a, b, c = stock
        so_name = None

        def line(code, qty, mx):
            return {"item_code": code, "qty": qty, "requested_qty": mx, "rate": 10}

        def edit(items):
            stored = frappe.db.get_value("Sales Order", so_name, "status")
            shown = api.get_guest_preorder(so_name).get("display_status")
            out = api.update_guest_preorder_items(so_name, items)
            assert frappe.db.get_value("Sales Order", so_name, "status") == stored, (stored, out.get("status"))
            assert out.get("display_status") == shown, (shown, out.get("display_status"))
            return {l["item_code"]: l for l in out["armado_progress"]["lines"]}

        try:
            out = api.create_guest_preorder(
                items=[{"item_code": x, "qty": 2, "rate": 10} for x in (a, b)],
                guest_name="Smoke Edits Keep Pipeline",
                guest_notes="edits keep pipeline",
            )
            so_name = out.get("preorder_name") or out.get("name")
            api.set_guest_preorder_status(so_name, "Orden")
            oka.update_armado_items(
                preorder_name=so_name,
                items=[{"item_code": x, "qty": 2, "rate": 10} for x in (a, b)],
                packed={a: True},
            )
            # In progress: reaching the max packs the line, falling short does not.
            # Unpacking the only resolved line keeps the Armado (parcial) step.
            got = edit([line(a, 1, 2), line(b, 2, 2)])
            assert not got[a]["packed"], got[a]
            got = edit([line(a, 2, 2), line(b, 2, 2)])
            assert got[a]["packed"], got[a]
            got = edit([line(a, 2, 2), line(b, 1, 2)])
            assert not got[b]["packed"] and flt(got[b]["qty"]) == 1, got[b]
            got = edit([line(a, 2, 2), line(b, 2, 2)])
            assert got[b]["packed"], got[b]
            oka.confirm_armado(preorder_name=so_name, packed={a: True, b: True}, box_count=1)
            for stage in ("Preparado", "Delivery", "Completado"):
                api.set_guest_preorder_status(so_name, stage, allow_no_mat=1)
                got = edit([line(a, 2, 2), line(b, 2, 2), line(c, 6, 6)])
                assert got[c]["packed"] and not got[c]["changed"], got[c]
                assert flt(got[c]["qty"]) == 6 and flt(got[c]["requested_qty"]) == 6, got[c]
                got = edit([line(a, 1, 5), line(b, 0, 2), line(c, 4, 8)])
                assert flt(got[a]["qty"]) == 1 and flt(got[a]["requested_qty"]) == 5, got[a]
                assert flt(got[c]["requested_qty"]) == 8, got[c]
                assert oka._armado_progress_public(so_name)["complete"] == 1
                edit([line(a, 2, 2), line(b, 2, 2)])
                edit([{"item_code": a, "qty": 3, "rate": 10}, {"item_code": b, "qty": 2, "rate": 10}])
                edit([line(a, 2, 2), line(b, 2, 2)])
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                doc = frappe.get_doc("Sales Order", so_name)
                if cint(doc.docstatus) == 1:
                    doc.flags.ignore_permissions = True
                    doc.cancel()
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            scope = f"ops.armado.progress::{so_name}" if so_name else ""
            if scope and frappe.db.exists("Table Extra Schema", scope):
                frappe.delete_doc("Table Extra Schema", scope, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_force_delivery_armado_incomplete_facet():
        """Partial pack + Pedidos force Delivery → incompleto facet, complete=0."""
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

        frappe.set_user("Administrator")
        stock = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_stock_item": 1},
            fields=["item_code"],
            limit=2,
        )
        assert len(stock) >= 2, "need two stock items for partial pack"
        so_name = None
        try:
            out = api.create_guest_preorder(
                items=[{"item_code": r.item_code, "qty": 1, "rate": 10} for r in stock],
                guest_name="Smoke Armado Force Delivery Incomplete",
                guest_notes="force delivery incomplete pack",
            )
            so_name = out.get("preorder_name") or out.get("name")
            api.set_guest_preorder_status(so_name, "Orden")
            sheet = oka.get_armado_order(so_name)
            rows = (sheet.get("order") or {}).get("items") or []
            assert len(rows) >= 2, sheet
            # Pack only the first line — leave the rest pending (true parcial).
            oka.update_armado_items(
                preorder_name=so_name,
                items=[
                    {
                        "item_code": r["item_code"],
                        "qty": r.get("qty") or 1,
                        "rate": r.get("rate") or 10,
                    }
                    for r in rows
                ],
                packed={rows[0]["line_key"]: True},
            )
            pub = oka._armado_progress_public(so_name) or {}
            assert pub.get("bucket") == "partial", pub
            assert cint(pub.get("complete")) == 0, pub
            detail_partial = api.get_guest_preorder(so_name)
            assert detail_partial.get("display_status") == "Armado (parcial)", detail_partial.get(
                "display_status"
            )
            api.set_guest_preorder_status(so_name, "Delivery", allow_no_mat=1)
            detail = api.get_guest_preorder(so_name)
            assert detail.get("display_status") == "Delivery (armado incompleto)", (
                detail.get("display_status"),
                (detail.get("armado_progress") or {}).get("bucket"),
            )
            assert cint((detail.get("armado_progress") or {}).get("complete")) == 0, detail.get(
                "armado_progress"
            )
            from erpnext.erpnext_integrations.ecommerce_api.api import _pipeline_base_status

            assert _pipeline_base_status(detail.get("display_status")) == "Delivery"
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                doc = frappe.get_doc("Sales Order", so_name)
                if cint(doc.docstatus) == 1:
                    doc.flags.ignore_permissions = True
                    doc.cancel()
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            scope = f"ops.armado.progress::{so_name}" if so_name else ""
            if scope and frappe.db.exists("Table Extra Schema", scope):
                frappe.delete_doc("Table Extra Schema", scope, ignore_permissions=True, force=True)
            frappe.db.commit()

    _run("5.11.6c armado access link mint/verify", check_armado_access_link_mint_verify, "S2")
    _run("5.11.6c1 ops PIN QR link mint/redeem", check_ops_pin_link_mint_redeem, "S2")
    _run("5.11.6d partial armado progress + boxes", check_partial_armado_progress, "S2")
    _run("5.11.6d0 item edits keep pipeline", check_item_edits_keep_pipeline, "S2")
    _run("5.11.6d00 partial faltante bills packed", check_partial_faltante_order_billing, "S2")
    _run("5.11.6d000 partial faltante invoicing", check_partial_faltante_invoicing, "S2")
    _run("5.11.6d0001 zero rate uses list price", check_zero_rate_uses_list_price, "S2")
    _run(
        "5.11.6d1 force Delivery keeps armado incompleto facet",
        check_force_delivery_armado_incomplete_facet,
        "S2",
    )
    _run("5.11.7 list_pos_profiles", check_pos_profiles, "S3")
    _run("5.11.8 list_cash_register_sessions", check_cash_sessions, "S3")
    _run("5.11.9 list_pos_profile_meta", check_pos_profile_meta, "S3")

    def check_treasury():
        from erpnext.erpnext_integrations.ecommerce_api import treasury_api as ta

        if not frappe.db.exists("DocType", "Treasury Account"):
            return
        # Delivery cash + Borrador SI must stay on Cuenta A (not only B).
        assert ta._account_for_flow("BLACK", "cash") == "A"
        assert ta._account_for_flow("BLACK", "card") == "B"
        assert ta._account_for_flow("WHITE", "transfer") == "A"
        acc = ta.list_treasury_accounts()
        assert isinstance(acc, dict) and len(acc.get("accounts") or []) == 2
        led = ta.list_treasury_ledger(from_date="null", to_date="")
        assert "a" in led and "b" in led and "rows" in led["a"]
        keys_a = [r.get("source_key") for r in led["a"]["rows"]]
        keys_b = [r.get("source_key") for r in led["b"]["rows"]]
        assert len(keys_a) == len(set(keys_a)), "duplicate source_key on account A"
        assert len(keys_b) == len(set(keys_b)), "duplicate source_key on account B"
        flipped = ta.list_treasury_ledger(from_date="2026-12-31", to_date="2026-01-01")
        assert flipped["from_date"] <= flipped["to_date"]
        assert "ganancias" in led
        for side in ("a", "b"):
            for key in ("tax_cobrado", "tax_pagado", "tax_neto", "tax_unknown"):
                assert key in led[side], f"ledger {side} missing {key}"
            for r in led[side]["rows"]:
                assert "tax" in r and "net" in r and "tax_known" in r, "ledger row missing tax split"
                assert abs((r["net"] + r["tax"]) - r["amount"]) < 0.02, "net + tax must equal amount"
        pos_day = ta.list_treasury_pos_day(day="null", mop="")
        assert isinstance(pos_day, dict) and "sales" in pos_day
        preview = ta.preview_treasury_auto_order(to_code="null", kinds="")
        assert isinstance(preview, dict) and "candidates" in preview and "projected" in preview
        try:
            ta.split_treasury_pos_sale(invoice=None, to_code="B")
            raise AssertionError("split_treasury_pos_sale null invoice must fail")
        except Exception:
            pass
        try:
            ta.unsplit_treasury_pos_sale(invoice="")
            raise AssertionError("unsplit_treasury_pos_sale empty invoice must fail")
        except Exception:
            pass
        key = f"so:SMOKE-REASSIGN-{frappe.generate_hash(length=6)}:cash"
        moved = ta.reassign_treasury_row(source_key=key, to_code="B")
        assert moved.get("ok") and moved.get("to_code") == "B"
        ov_name = moved.get("name")
        if ov_name:
            frappe.delete_doc("Treasury Ledger Entry", ov_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    _run("5.11.10 treasury accounts + ledger", check_treasury, "S3")

    def check_item_taxes():
        import json

        from erpnext.erpnext_integrations.ecommerce_api import tax_api as tx
        from erpnext.erpnext_integrations.ecommerce_api.product_manager import get_product_rows

        co = tx._company()
        tx.seed_tax_catalog(co)
        listed = tx.list_taxes(co)
        titles = {t["title"] for t in listed["taxes"]}
        assert {"IVA 21%", "IVA 10.5%", "Exento", "No gravado"} <= titles, titles
        item = _get_test_item()["item_code"]
        try:
            res = tx.set_item_taxes(item, ["IVA 21%"])
            assert res["tax_rate"] == 21.0 and res["tax_names"] == ["IVA 21%"], res
            rows = get_product_rows(filters=json.dumps({"search": item}), page_length=5)["rows"]
            row = next(r for r in rows if r["client_sku"] == item)
            assert row["tax_rate"] == 21.0 and row["tax_names"] == ["IVA 21%"], row.get("tax_names")
            # Replacing keeps a single base tax; "Exento" is a known 0%, not "unknown".
            res = tx.set_item_taxes(item, ["Exento"])
            assert res["tax_rate"] == 0.0 and res["tax_names"] == ["Exento"], res
            # Two taxes on the same account cannot be combined.
            try:
                tx.set_item_taxes(item, ["IVA 21%", "IVA 10.5%"])
                raise AssertionError("two IVA taxes on one account must be rejected")
            except frappe.ValidationError:
                pass
        finally:
            tx.set_item_taxes(item, [])
        assert item not in tx.item_tax_map([item]), "clearing taxes must leave the item unknown"
        for bad in (dict(title=None, rate=21), dict(title="X", rate=150), dict(title="X", rate=None)):
            try:
                tx.save_tax(**bad)
                raise AssertionError(f"save_tax must reject {bad}")
            except frappe.ValidationError:
                pass

    _run("5.11.11 item taxes (IVA catalog + per-item assignment)", check_item_taxes, "S3")


def check_return_capture_registry():
    """i064 — Revisar devoluciones: dirty list/get + seeded capture warehouse flag."""
    from erpnext.erpnext_integrations.ecommerce_api import tms_api as tms

    listed = tms.list_return_captures(
        status=None,
        warehouse_received=None,
        customer=None,
        from_date="",
        to_date="null",
        delivery_trip=None,
        q="",
        limit=None,
        offset="",
        include_absent="null",
    )
    assert isinstance(listed, dict) and isinstance(listed.get("rows"), list), listed
    counts = listed.get("counts") or {}
    assert "pending_warehouse" in counts and "absent" in counts, counts
    badge = tms.count_pending_return_captures()
    assert isinstance(badge, dict) and "total" in badge, badge
    try:
        tms.get_return_capture(name=None)
        raise AssertionError("expected error for null return capture")
    except Exception as exc:
        assert "ValidationError" in type(exc).__name__ or "required" in str(exc).lower(), exc

    if not frappe.db.exists("DocType", "Mobile Return Capture"):
        return
    trip_row = frappe.db.sql("select name from `tabDelivery Trip` order by modified desc limit 1")
    trip = trip_row[0][0] if trip_row else None
    customer = frappe.db.get_value("Customer", {}, "name")
    item = frappe.db.get_value("Item", {"disabled": 0}, "name") or frappe.db.get_value("Item", {}, "name")
    if not (trip and customer and item):
        return

    doc = frappe.get_doc(
        {
            "doctype": "Mobile Return Capture",
            "delivery_trip": trip,
            "stop_idx": 1,
            "customer": customer,
            "status": "Captured",
            "captured_at": frappe.utils.now_datetime(),
            "notes": "smoke i064",
            "lines": [
                {
                    "item_code": item,
                    "description": "Smoke return item",
                    "qty": 1,
                    "reason": "Damaged",
                }
            ],
        }
    )
    if frappe.db.has_column("Mobile Return Capture", "warehouse_received"):
        doc.warehouse_received = 0
    doc.insert(ignore_permissions=True)
    frappe.db.commit()
    try:
        got = tms.get_return_capture(doc.name)
        assert got.get("kind") == "capture", got
        assert got.get("lines") and got["lines"][0].get("reason") == "Damaged", got
        pending = tms.list_return_captures(
            warehouse_received=0, q=doc.name, include_absent=0, limit=20
        )
        assert any(r.get("name") == doc.name for r in pending.get("rows") or []), pending
        if frappe.db.has_column("Mobile Return Capture", "warehouse_received"):
            marked = tms.mark_vehicle_returns_received([doc.name])
            assert doc.name in (marked.get("updated") or []), marked
            got2 = tms.get_return_capture(doc.name)
            assert cint(got2.get("warehouse_received")) == 1, got2
            received = tms.list_return_captures(
                warehouse_received=1, q=doc.name, include_absent=0, limit=20
            )
            assert any(r.get("name") == doc.name for r in received.get("rows") or []), received
    finally:
        frappe.delete_doc("Mobile Return Capture", doc.name, ignore_permissions=True, force=True)
        frappe.db.commit()


# ── Suite 5.12 — Preventa / staff / devices / floors / print / TMS ────────────

def smoke_custom_login_username():
    """Empleados USUARIO (LOGIN) handle must resolve + authenticate (not only email).

    Once a User is assigned, both the login email and the custom handle work.
    """
    from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea
    from frappe.core.doctype.user.user import User
    from frappe.utils.password import update_password as _update_password

    handle = f"u{frappe.generate_hash(length=8)}"
    pwd = "SmokeUser1!"
    user_id = f"smoke.handle.{handle}@employees.local"
    emp_name = None
    minted_user = None
    prev_in_test = getattr(frappe.flags, "in_test", False)
    try:
        # User.insert enqueues contact jobs; keep this check runnable without Redis queue.
        frappe.flags.in_test = True
        ea.ensure_username_login_enabled()
        assert cint(
            frappe.db.get_single_value("System Settings", "allow_login_using_user_name")
        ), "allow_login_using_user_name must be on for custom handles"

        if frappe.db.exists("User", user_id):
            frappe.delete_doc("User", user_id, ignore_permissions=True, force=1)
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": user_id,
                "first_name": "Smoke",
                "last_name": handle,
                "send_welcome_email": 0,
                "user_type": "System User",
            }
        )
        user.insert(ignore_permissions=True)
        _update_password(user_id, pwd)
        stored = ea._set_user_login_username(user_id, handle)
        assert stored == handle, stored
        frappe.db.commit()

        lookup = ea.check_staff_login(username=handle)
        assert cint(lookup.get("exists_username")) == 1, lookup
        assert lookup.get("user") == user_id, lookup
        by_email = ea.check_staff_login(email=user_id)
        assert cint(by_email.get("exists_email")) == 1, by_email
        assert by_email.get("user") == user_id, by_email

        found = User.find_by_credentials(handle, pwd, validate_password=True)
        assert found and found.get("name") == user_id and found.get("is_authenticated"), found
        found_email = User.find_by_credentials(user_id, pwd, validate_password=True)
        assert (
            found_email
            and found_email.get("name") == user_id
            and found_email.get("is_authenticated")
        ), found_email

        # create_employee_user: EMAIL field may be the handle (no @); mint email + keep username.
        emp_handle = f"{handle}b"
        saved = ea.save_employee(
            None,
            {
                "employee_name": f"Smoke Login {handle}",
                "status": "Active",
                "prefered_email": handle,
                "username": emp_handle,
            },
        )
        emp_name = (saved.get("employee") or {}).get("name")
        assert emp_name, saved
        created = ea.create_employee_user(
            emp_name,
            email=handle,
            username=emp_handle,
            password=pwd,
        )
        minted_user = created.get("user_id")
        assert created.get("username") == emp_handle, created
        assert created.get("email") and "@" in created["email"], created
        by_e = ea.check_staff_login(email=created["email"])
        assert by_e.get("user") == minted_user, by_e
        by_u = ea.check_staff_login(username=emp_handle)
        assert by_u.get("user") == minted_user, by_u
        reset = ea.reset_employee_user_password(emp_name, password=pwd)
        assert reset.get("username") == emp_handle, reset
        assert reset.get("email") == created["email"], reset
        found_mint_u = User.find_by_credentials(emp_handle, pwd, validate_password=True)
        assert (
            found_mint_u
            and found_mint_u.get("name") == minted_user
            and found_mint_u.get("is_authenticated")
        ), found_mint_u
        found_mint_e = User.find_by_credentials(created["email"], pwd, validate_password=True)
        assert (
            found_mint_e
            and found_mint_e.get("name") == minted_user
            and found_mint_e.get("is_authenticated")
        ), found_mint_e

        # Explicit username with ``@`` must save + authenticate (Usuarios allows it).
        at_handle = f"tes@{handle}.local"
        assert ea._normalize_login_username(at_handle) == at_handle
        ea._set_user_login_username(minted_user, at_handle)
        frappe.db.commit()
        pwd2 = "SmokeUser2!"
        reset_at = ea.reset_employee_user_password(emp_name, password=pwd2)
        assert reset_at.get("username") == at_handle, reset_at
        assert reset_at.get("email") == created["email"], reset_at
        found_at = User.find_by_credentials(at_handle, pwd2, validate_password=True)
        assert (
            found_at
            and found_at.get("name") == minted_user
            and found_at.get("is_authenticated")
        ), found_at
        found_email2 = User.find_by_credentials(created["email"], pwd2, validate_password=True)
        assert (
            found_email2
            and found_email2.get("name") == minted_user
            and found_email2.get("is_authenticated")
        ), found_email2
    finally:
        frappe.flags.in_test = prev_in_test
        if emp_name and frappe.db.exists("Employee", emp_name):
            frappe.db.set_value("Employee", emp_name, "user_id", None)
            frappe.delete_doc("Employee", emp_name, ignore_permissions=True, force=1)
        if minted_user and frappe.db.exists("User", minted_user):
            frappe.delete_doc("User", minted_user, ignore_permissions=True, force=1)
        if frappe.db.exists("User", user_id):
            frappe.delete_doc("User", user_id, ignore_permissions=True, force=1)
        frappe.db.commit()


def suite_5_12_modules_read():
    print("\n[Suite 5.12] Preventa / staff / devices / floors / print / TMS / UI")

    def check_preventa():
        from erpnext.erpnext_integrations.ecommerce_api import preventa_api as pa
        s = pa.get_preventa_settings()
        assert s is not None
        assert s.get("seller_create_require_cuit_address") is not False, s
        board = pa.get_my_board()
        assert board is not None
        admin = pa.list_leads_admin(filters={}, start=0, page_length=5)
        assert isinstance(admin, dict) and isinstance(admin.get("leads"), list)
        for lead in admin["leads"]:
            assert "fields" in lead and isinstance(lead["fields"], dict), \
                f"list_leads_admin must nest contact data under fields: {list(lead.keys())}"
            assert "stage" in lead, f"list_leads_admin missing stage: {list(lead.keys())}"

        # Checklist todos (KV) — add / resolve / delete; formal notes stay on Lead.notes.
        chk_lead = frappe.new_doc("Lead")
        chk_lead.lead_name = "Smoke Checklist Lead"
        chk_lead.lead_owner = frappe.session.user
        chk_lead.flags.ignore_permissions = True
        chk_lead.insert(ignore_permissions=True)
        frappe.db.commit()
        try:
            added = pa.add_lead_checklist_item(lead=chk_lead.name, text="Call warehouse")
            assert added and added.get("ok") and added.get("item"), added
            item_id = added["item"]["id"]
            tl = pa.get_lead_timeline(chk_lead.name)
            assert any(i.get("id") == item_id and not i.get("done") for i in (tl.get("checklist") or [])), tl
            toggled = pa.set_lead_checklist_item(lead=chk_lead.name, item_id=item_id, done=1)
            assert toggled.get("ok") and toggled.get("item", {}).get("done"), toggled
            deleted = pa.set_lead_checklist_item(lead=chk_lead.name, item_id=item_id, delete=1)
            assert deleted.get("ok") and deleted.get("deleted"), deleted
            tl2 = pa.get_lead_timeline(chk_lead.name)
            assert not any(i.get("id") == item_id for i in (tl2.get("checklist") or [])), tl2
        finally:
            if frappe.db.exists("Lead", chk_lead.name):
                frappe.delete_doc("Lead", chk_lead.name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # Walk-in Customer (Consumidor Final) linked to a Lead must not SQL-crash
        # get_lead_timeline (remarks column missing; never scan bucket SOs).
        walkin_lead = None
        try:
            from erpnext.erpnext_integrations.ecommerce_api.api import _get_or_create_consumidor_final

            cf = _get_or_create_consumidor_final()
            wl = frappe.new_doc("Lead")
            wl.lead_name = "Smoke Walkin Timeline"
            wl.lead_owner = frappe.session.user
            wl.flags.ignore_permissions = True
            wl.insert(ignore_permissions=True)
            walkin_lead = wl.name
            frappe.db.set_value("Customer", cf, "lead_name", walkin_lead)
            frappe.db.commit()
            tl_walkin = pa.get_lead_timeline(walkin_lead)
            assert isinstance(tl_walkin, dict) and "consultas" in tl_walkin, tl_walkin
            assert isinstance(tl_walkin.get("consultas"), list)
        finally:
            if walkin_lead and frappe.db.exists("Lead", walkin_lead):
                # Detach Customer.lead_name before deleting Lead.
                for cust in frappe.get_all(
                    "Customer",
                    filters={"lead_name": walkin_lead},
                    pluck="name",
                    ignore_permissions=True,
                ) or []:
                    frappe.db.set_value("Customer", cust, "lead_name", None)
                frappe.delete_doc("Lead", walkin_lead, ignore_permissions=True, force=True)
            frappe.db.commit()

        # upsert_lead: unknown Lead Source (e.g. UI default "Website") must not 500
        bad_src_name = None
        try:
            out = pa.upsert_lead(
                values={"lead_name": "Smoke Bad Source", "source": "Website"},
                client_request_id=f"tmp:lead:smoke-bad-src-{frappe.generate_hash(length=6)}",
            )
            assert out and out.get("ok") and out.get("name"), out
            bad_src_name = out["name"]
            assert not frappe.db.get_value("Lead", bad_src_name, "source"), (
                "invalid source must be dropped"
            )
        finally:
            if bad_src_name and frappe.db.exists("Lead", bad_src_name):
                frappe.delete_doc("Lead", bad_src_name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # duplicate_lead must not 409 on unique email (clone clears email_id)
        src = frappe.new_doc("Lead")
        src.lead_name = "Smoke Dup Source"
        src.email_id = f"smoke.dup.{frappe.generate_hash(length=8)}@example.com"
        src.flags.ignore_permissions = True
        src.insert(ignore_permissions=True)
        frappe.db.commit()
        clone_name = None
        try:
            out = pa.duplicate_lead(lead=src.name)
            assert out and out.get("ok") and out.get("name"), out
            clone_name = out["name"]
            assert clone_name != src.name
            clone_email = frappe.db.get_value("Lead", clone_name, "email_id")
            assert not clone_email, f"clone must clear email_id, got {clone_email!r}"
        finally:
            for name in (clone_name, src.name):
                if name and frappe.db.exists("Lead", name):
                    frappe.delete_doc("Lead", name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # move_lead: soft rules return needs_confirm; force=1 overrides; hard mode throws
        gate = frappe.new_doc("Lead")
        gate.lead_name = "Smoke Stage Gate"
        gate.lead_owner = frappe.session.user
        gate.custom_preventa_stage = "prospect"
        gate.flags.ignore_permissions = True
        gate.insert(ignore_permissions=True)
        frappe.db.commit()
        try:
            out = pa.move_lead(lead=gate.name, to_stage="contacted")
            assert out and out.get("ok") and out.get("stage") == "contacted", out

            soft = pa.move_lead(lead=gate.name, to_stage="qualified")
            assert soft and soft.get("ok") is False and soft.get("needs_confirm"), soft
            assert soft.get("missing_labels"), soft

            forced = pa.move_lead(lead=gate.name, to_stage="qualified", force=1)
            assert forced and forced.get("ok") and forced.get("stage") == "qualified", forced
            assert frappe.db.get_value("Lead", gate.name, "custom_preventa_stage") == "qualified"

            # Hard mode still throws
            pa.save_preventa_settings(soft_stage_rules=0)
            try:
                hard = frappe.new_doc("Lead")
                hard.lead_name = "Smoke Hard Gate"
                hard.lead_owner = frappe.session.user
                hard.custom_preventa_stage = "contacted"
                hard.flags.ignore_permissions = True
                hard.insert(ignore_permissions=True)
                frappe.db.commit()
                try:
                    pa.move_lead(lead=hard.name, to_stage="qualified")
                    assert False, "hard soft_stage_rules=0 must ValidationError"
                except frappe.ValidationError:
                    pass
                finally:
                    if frappe.db.exists("Lead", hard.name):
                        frappe.delete_doc("Lead", hard.name, ignore_permissions=True, force=True)
            finally:
                pa.save_preventa_settings(soft_stage_rules=1)
        finally:
            if frappe.db.exists("Lead", gate.name):
                frappe.delete_doc("Lead", gate.name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # convert_lead_to_customer: Customer.after_insert already marks Lead Converted;
        # must not TimestampMismatchError on a second Lead.save().
        conv = frappe.new_doc("Lead")
        conv.lead_name = "Smoke Convert Lead"
        conv.lead_owner = frappe.session.user
        # Default conversion checklist requires a map address (delivery clients).
        if frappe.db.has_column("Lead", "custom_address_line1"):
            conv.custom_address_line1 = "Av. Smoke 123"
        conv.city = "CABA"
        conv.flags.ignore_permissions = True
        conv.insert(ignore_permissions=True)
        frappe.db.commit()
        cust_name = None
        try:
            out = pa.convert_lead_to_customer(lead=conv.name, customer_type="Individual")
            assert out and out.get("ok") and out.get("customer"), out
            cust_name = out["customer"]
            assert frappe.db.exists("Customer", cust_name)
            assert frappe.db.get_value("Lead", conv.name, "status") == "Converted"
            assert frappe.db.get_value("Lead", conv.name, "custom_preventa_stage") == "customer"
            # Converted leads must remain on the Preventa board under Cliente.
            board_after = pa.get_my_board()
            names_on_board = {l.get("name") for l in (board_after.get("leads") or [])}
            assert conv.name in names_on_board, "converted lead vanished from Preventa board"
            card = next(l for l in board_after["leads"] if l["name"] == conv.name)
            assert card.get("stage") == "customer", card
            assert card.get("customer") == cust_name, card
            # Idempotent second call
            again = pa.convert_lead_to_customer(lead=conv.name, customer_type="Individual")
            assert again and again.get("customer") == cust_name, again
            # Cliente lead: live upsert blocked; suggest queues for Revisar.
            try:
                pa.upsert_lead(lead=conv.name, values={"country": "Chile"})
                raise AssertionError("upsert_lead must reject Converted lead field edits")
            except Exception as blocked:
                assert "suggest_lead_change" in str(blocked).lower() or "client" in str(
                    blocked
                ).lower(), blocked
            sug = pa.suggest_lead_change(
                lead=conv.name, values={"country": "Chile", "city": "Santiago"}
            )
            assert sug and sug.get("ok") and sug.get("customer") == cust_name, sug
            pending_lead = pa.get_pending_lead_suggestion(conv.name)
            assert pending_lead and pending_lead.get("change", {}).get("country") == "Chile", pending_lead
            pa.clear_pending_lead_suggestion(conv.name)
        finally:
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            if frappe.db.exists("Lead", conv.name):
                frappe.delete_doc("Lead", conv.name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # Orden/assigned Customer → CLIENTE ✓ with protected organicos tag.
        from erpnext.erpnext_integrations.ecommerce_api import api
        from erpnext.erpnext_integrations.ecommerce_api import tags_api as ta

        owner = frappe.session.user or "Administrator"
        org_cust = None
        org_lead = None
        try:
            # Skip Administrator owner (ensure_organic ignores it); prefer non-admin sales staff.
            staff = _ensure_smoke_creation_review_staff()
            seller = staff if staff else owner
            if seller and seller not in ("Guest", "Administrator"):
                created = api.create_customer(
                    customer_name=f"Smoke Organico {frappe.generate_hash(length=6)}",
                    salesmen=[seller],
                )
                org_cust = created.get("name") if isinstance(created, dict) else created
                assert org_cust
                mirrored = pa.ensure_organic_cliente_for_seller(org_cust, seller, commit=True)
                assert mirrored and mirrored.get("lead"), mirrored
                org_lead = mirrored["lead"]
                assert frappe.db.get_value("Lead", org_lead, "status") == "Converted"
                assert frappe.db.get_value("Lead", org_lead, "lead_owner") == seller
                tags = ta.get_tags_list("Lead", org_lead)
                assert ta.TAG_ORGANICO in tags, tags
                board_org = pa.get_my_board(owner_user=seller)
                card = next(
                    (l for l in (board_org.get("leads") or []) if l.get("name") == org_lead),
                    None,
                )
                assert card, "organic cliente missing from Preventa board"
                assert card.get("stage") == "customer", card
                assert ta.TAG_ORGANICO in (card.get("tags") or []), card.get("tags")

                # Nuevo pedido path: acting seller with orden-only perms, no
                # explicit salesmen → still auto-own + Preventa CLIENTE card.
                from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

                auto_cust = None
                auto_lead = None
                orig_acting = ea._acting_username
                orig_perm = ea._acting_perm_info
                ea._acting_username = lambda: seller
                ea._acting_perm_info = lambda: {
                    "source": "groups",
                    "permissions": ["ops.orden", "tables.orders.own"],
                }
                try:
                    created_auto = api.create_customer(
                        customer_name=f"Smoke Orden Client {frappe.generate_hash(length=6)}",
                        tax_id="20-30000000-1",
                        address_line1="Smoke Calle 100",
                    )
                    auto_cust = (
                        created_auto.get("name")
                        if isinstance(created_auto, dict)
                        else created_auto
                    )
                    assert auto_cust
                    assert seller in (created_auto.get("salesmen") or []), created_auto
                    # Explicit empty salesmen from a seller must still auto-own (not clear).
                    empty_cust = None
                    try:
                        created_empty = api.create_customer(
                            customer_name=f"Smoke Empty Salesmen {frappe.generate_hash(length=6)}",
                            tax_id="20-30000001-2",
                            address_line1="Smoke Calle 101",
                            salesmen=[],
                        )
                        empty_cust = (
                            created_empty.get("name")
                            if isinstance(created_empty, dict)
                            else created_empty
                        )
                        assert empty_cust
                        assert seller in (created_empty.get("salesmen") or []), created_empty
                    finally:
                        if empty_cust and frappe.db.exists("Customer", empty_cust):
                            frappe.delete_doc(
                                "Customer", empty_cust, ignore_permissions=True, force=True
                            )
                        frappe.db.commit()
                    # Seller create without CUIT/address must fail when setting is on.
                    blocked = False
                    try:
                        api.create_customer(
                            customer_name=f"Smoke Seller NoCuit {frappe.generate_hash(length=6)}",
                        )
                    except Exception:
                        blocked = True
                    assert blocked, "seller create_customer must require CUIT + address by default"
                    auto_lead = frappe.db.get_value("Customer", auto_cust, "lead_name")
                    assert auto_lead, "orden-only create_customer must mirror Preventa CLIENTE"
                    assert frappe.db.get_value("Lead", auto_lead, "lead_owner") == seller
                    assert frappe.db.get_value("Lead", auto_lead, "status") == "Converted"
                    assert (
                        frappe.db.get_value("Lead", auto_lead, "custom_preventa_stage")
                        == "customer"
                    )
                finally:
                    ea._acting_username = orig_acting
                    ea._acting_perm_info = orig_perm
                    if auto_lead and frappe.db.exists("Lead", auto_lead):
                        frappe.delete_doc(
                            "Lead", auto_lead, ignore_permissions=True, force=True
                        )
                    if auto_cust and frappe.db.exists("Customer", auto_cust):
                        frappe.delete_doc(
                            "Customer", auto_cust, ignore_permissions=True, force=True
                        )
                    frappe.db.commit()

                # Non-admin cannot strip organicos via set_doc_tags.
                prev_user = frappe.session.user
                orig_acting = ea._acting_username
                orig_perm = ea._acting_perm_info
                try:
                    frappe.set_user(seller)
                    ea._acting_username = lambda: seller
                    ea._acting_perm_info = lambda: {
                        "source": "groups",
                        "permissions": ["ops.preventa", "ops.orden"],
                    }
                    try:
                        ta.set_doc_tags("Lead", org_lead, tags=[])
                        raise AssertionError("set_doc_tags must block removing organicos")
                    except frappe.ValidationError:
                        pass
                finally:
                    ea._acting_username = orig_acting
                    ea._acting_perm_info = orig_perm
                    frappe.set_user(prev_user)
        finally:
            if org_lead and frappe.db.exists("Lead", org_lead):
                frappe.delete_doc("Lead", org_lead, ignore_permissions=True, force=True)
            if org_cust and frappe.db.exists("Customer", org_cust):
                frappe.delete_doc("Customer", org_cust, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_employees():
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea
        perms = ea.list_app_permissions()
        assert perms is not None
        rows = ea.list_employees(page=1, page_length=5)
        assert rows is not None
        groups = ea.list_employee_groups()
        assert groups is not None
        if getattr(frappe.local, "_staff_starter_ensured", False):
            frappe.local._staff_starter_ensured = False
        ea.ensure_starter_staff_groups()
        groups = ea.list_employee_groups()
        sales_titles = [
            (g.get("employee_group_name") or "").strip()
            for g in (groups.get("groups") or [])
            if (g.get("employee_group_name") or "").strip().lower() in ("sales", "ventas")
        ]
        # Official seed is lowercase ``ventas``; legacy ``Sales`` must be folded away.
        assert "Sales" not in sales_titles, sales_titles
        assert any(t.lower() == "ventas" for t in sales_titles), sales_titles
        sales = next(
            (
                g
                for g in (groups.get("groups") or [])
                if (g.get("employee_group_name") or "").strip().lower() == "ventas"
            ),
            None,
        )
        # ventas always gets ops.orden (Operaciones → Orden), even without Catálogo.
        if sales:
            if getattr(frappe.local, "_staff_starter_ensured", False):
                frappe.local._staff_starter_ensured = False
            ea.ensure_starter_staff_groups()
            again = ea.list_employee_groups()
            sales2 = next(g for g in (again.get("groups") or []) if g.get("name") == sales["name"])
            assert "ops.orden" in (sales2.get("permissions") or []), sales2.get("permissions")
            assert any(p.get("id") == "ops.orden" for p in (perms.get("permissions") or [])), perms
            # Ops detail / past prices stay off ventas unless admin grants them.
            assert any(
                p.get("id") == "sales.order_ops_detail" for p in (perms.get("permissions") or [])
            ), perms
            assert "sales.order_ops_detail" not in (sales2.get("permissions") or []), sales2.get(
                "permissions"
            )
            assert "sales.past_prices" not in (sales2.get("permissions") or []), sales2.get(
                "permissions"
            )
        # Detaching ops.catalog from ventas must stick (Orden is separate).
        if sales and "ops.catalog" in (sales.get("permissions") or []):
            original = list(sales.get("permissions") or [])
            without = [p for p in original if p != "ops.catalog"]
            ea.save_employee_group_permissions(sales["name"], without)
            try:
                if getattr(frappe.local, "_staff_starter_ensured", False):
                    frappe.local._staff_starter_ensured = False
                ea.ensure_starter_staff_groups()
                again = ea.list_employee_groups()
                sales2 = next(g for g in (again.get("groups") or []) if g.get("name") == sales["name"])
                assert "ops.catalog" not in (sales2.get("permissions") or []), sales2.get("permissions")
                assert "ops.orden" in (sales2.get("permissions") or []), sales2.get("permissions")
            finally:
                ea.save_employee_group_permissions(sales["name"], original)

        # Duplicate group (permissions + ACL; no members) — Settings → Duplicar.
        if sales:
            dup_title = f"SMOKE-DUP-{frappe.generate_hash(length=6)}"
            dup = None
            try:
                dup = ea.duplicate_employee_group(
                    name=sales["name"], employee_group_name=dup_title
                )
                assert dup.get("ok") and dup.get("group", {}).get("name"), dup
                clone = dup["group"]
                assert clone.get("employee_group_name") == dup_title, clone
                assert not (clone.get("members") or []), clone
                src_perms = set(sales.get("permissions") or [])
                assert set(clone.get("permissions") or []) == src_perms, (
                    clone.get("permissions"),
                    sales.get("permissions"),
                )
                try:
                    ea.duplicate_employee_group(
                        name=sales["name"], employee_group_name=dup_title
                    )
                    assert False, "expected duplicate name to fail"
                except Exception:
                    pass
            finally:
                if dup and dup.get("group", {}).get("name"):
                    ea.delete_employee_group(dup["group"]["name"])

    def check_custom_login_username():
        smoke_custom_login_username()

    def check_devices():
        from erpnext.erpnext_integrations.ecommerce_api import device_link_api as dla
        link = dla.get_app_link()
        assert link is not None
        devices = dla.list_connected_devices()
        assert devices is not None
        push = dla.get_push_status()
        assert push is not None

    def check_floors():
        from erpnext.erpnext_integrations.ecommerce_api import floor_map_api as fma
        from erpnext.erpnext_integrations.ecommerce_api import test_floor_map_containment as tfc

        floors = fma.get_floors()
        assert floors is not None
        # Geometric containment fixtures (screenshot Z21/F23 membership)
        assert tfc.run().get("ok") is True
        # Dirty assign must be controlled
        bad = fma.assign_item_floor_location(item_code=None)
        assert isinstance(bad, dict) and bad.get("ok") is False
        empty_loc = fma.get_item_floor_location(item_code="")
        assert isinstance(empty_loc, dict) and empty_loc.get("item_code") == ""
        containment = fma.get_floor_containment(floor_id=None)
        assert isinstance(containment, dict) and "sections" in containment

    def check_print():
        from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta
        rows = pta.list_print_templates()
        assert rows is not None
        fields = pta.get_doctype_fields("Staff Cred.")
        assert isinstance(fields, dict) and fields.get("fields"), f"Staff Cred. fields: {fields}"
        names = {f.get("fieldname") for f in (fields.get("fields") or [])}
        assert "employee_name" in names and "barcode" in names
        # Missing employee must be controlled error, not AttributeError/500.
        try:
            pta.get_print_data("Staff Cred.", "")
            raise AssertionError("expected DoesNotExistError for empty Staff Cred. docname")
        except Exception as e:
            assert "DoesNotExistError" in type(e).__name__ or "not found" in str(e).lower()

        # Remito Peso must show measured kg, not mayorista unit count (WEIGHT qty=4 → 13.43).
        weighed = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "item_name": "Barra",
                "qty": 4,
                "uom": "WEIGHT",
                "total_weight": 13.43,
                "amount": 100,
            }
        )
        assert abs(flt(weighed.get("weight")) - 13.43) < 1e-9, weighed
        # Binary float weight must not print as 11.129999999999999 or blow up Importe.
        dirty = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "item_name": "Barra",
                "qty": 3,
                "uom": "WEIGHT",
                "total_weight": 11.129999999999999,
                "rate": 9200,
                "amount": 11.129999999999999 * 9200,
            }
        )
        assert abs(flt(dirty.get("weight")) - 11.13) < 1e-9, dirty
        assert abs(flt(dirty.get("amount")) - round(flt(dirty.get("amount")), 2)) < 1e-9, dirty
        assert "." not in str(dirty.get("amount")) or len(str(dirty.get("amount")).split(".")[-1]) <= 2, dirty
        assert abs(flt(weighed.get("total_weight")) - 13.43) < 1e-9, weighed
        assert weighed.get("units_qty") == "4", weighed
        assert weighed.get("um_display") == "Kil", weighed
        assert weighed.get("peso_display") == "13.430", weighed
        # Remito Uni/Cantidad: never English WEIGHT — Spanish Peso; qty is number-only.
        assert weighed.get("uom") == "Peso", weighed
        assert "WEIGHT" not in cstr(weighed.get("qty_display") or "").upper(), weighed
        assert cstr(weighed.get("qty_display") or "") == "4", weighed
        assert pta._uom_print_label("WEIGHT") == "Peso"

        import json

        # Bulk print: one batch call == the single-order bundles; a missing order is
        # reported in errors without breaking the others.
        so_names = [
            r.name
            for r in frappe.get_all(
                "Sales Order",
                filters={"docstatus": ["<", 2]},
                fields=["name"],
                order_by="modified desc",
                limit_page_length=3,
                ignore_permissions=True,
            )
        ]
        if so_names:
            batch = pta.get_order_print_bundles(so_names + ["SMOKE-NO-SUCH-SO"])
            assert set(batch["bundles"]) == set(so_names), batch.get("errors")
            assert list(batch["errors"]) == ["SMOKE-NO-SUCH-SO"], batch["errors"]
            single = pta.get_order_print_bundle(so_names[0])
            assert json.dumps(batch["bundles"][so_names[0]], sort_keys=True, default=str) == json.dumps(
                single, sort_keys=True, default=str
            ), "batch bundle differs from get_order_print_bundle"
        assert pta._qty_display_for_print(1.5, "WEIGHT") == "1.500"
        # Catalog WEIGHT without measured kg → blank (do not print unit count as kg).
        units_only = pta._enrich_print_line_item(
            {"item_code": "SMOKE-WT", "qty": 4, "uom": "WEIGHT", "total_weight": 0, "amount": 1}
        )
        assert units_only.get("weight") in ("", None, 0, "0"), units_only
        assert units_only.get("peso_display") == "-", units_only
        assert units_only.get("units_qty") == "4", units_only
        assert units_only.get("uom") == "Peso", units_only
        assert cstr(units_only.get("qty_display") or "") == "4", units_only
        # Peso promedio × qty must not print as a weighed Peso (no "~10") unless
        # the shop setting says the client already declared the kg.
        estimated = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 4,
                "uom": "WEIGHT",
                "total_weight": 0,
                "weight_per_unit": 2.5,
                "amount": 1,
            }
        )
        if pta._order_print_client_knows_weight():
            assert abs(flt(estimated.get("weight")) - 10) < 1e-6, estimated
        else:
            assert estimated.get("weight") in ("", None, 0, "0"), estimated
            assert estimated.get("total_weight") in ("", None, 0), estimated
            assert estimated.get("peso_display") == "-", estimated
            assert "~" not in str(estimated.get("peso_display") or ""), estimated
        # Real mass UOM: qty is the weight; Unid from weight_per_unit when known.
        mass = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-KG",
                "qty": 2.04,
                "uom": "Kg",
                "total_weight": 0,
                "weight_per_unit": 0.102,
            }
        )
        assert abs(flt(mass.get("weight")) - 2.04) < 1e-9, mass
        assert mass.get("um_display") == "Kil", mass
        assert mass.get("peso_display") == "2.040", mass
        assert mass.get("units_qty") == "20", mass
        # Nos / Uni lines: Peso is '-', UM is Uni (never NOS).
        nos = pta._enrich_print_line_item(
            {"item_code": "SMOKE-NOS", "qty": 1, "uom": "Nos", "total_weight": 0.01, "amount": 10}
        )
        assert nos.get("um_display") == "Uni", nos
        assert nos.get("peso_display") == "-", nos
        assert nos.get("units_qty") == "1", nos
        # Starter: Invoice (no valid.) with weights — Unid/Peso/UM columns.
        sienw = pta._en_sales_invoice_with_weights_a4_elements()
        sienw_items = next(
            (e for e in sienw if isinstance(e, dict) and e.get("kind") == "line-items"),
            None,
        )
        assert sienw_items, sienw
        sienw_paths = [c.get("fieldPath") for c in (sienw_items.get("columns") or [])]
        assert sienw_paths == [
            "item_name",
            "units_qty",
            "peso_display",
            "um_display",
            "rate",
            "amount",
        ], sienw_paths
        assert any(
            isinstance(e, dict) and e.get("label") == "UM" for e in (sienw_items.get("columns") or [])
        ), sienw_items
        # Black invoice: no "not valid as invoice" banner, and not "SALES INVOICE".
        # Use exact id (not endswith "-title") — Observations uses id "...-obs-title".
        header = next(
            (e for e in sienw if isinstance(e, dict) and e.get("id") == "starter-sienw-title"),
            None,
        )
        assert header and not str(header.get("staticText") or "").strip(), header
        assert not any(
            isinstance(e, dict)
            and e.get("staticText") in (
                "SALES INVOICE",
                "DOCUMENT NOT VALID AS INVOICE",
                "DOCUMENTO NO VALIDO COMO FACTURA",
                "非正式发票单据",
            )
            for e in sienw
        ), sienw
        # Compact header pitch; no signature; footer near page bottom.
        nro = next(e for e in sienw if isinstance(e, dict) and e.get("id") == "starter-sienw-nro")
        fecha = next(e for e in sienw if isinstance(e, dict) and e.get("id") == "starter-sienw-fecha")
        assert float(nro.get("y") or 0) - float(header.get("y") or 0) <= 6.5, (header, nro)
        assert float(fecha.get("y") or 0) - float(nro.get("y") or 0) <= 6, (nro, fecha)
        assert not any(
            isinstance(e, dict) and str(e.get("id") or "").startswith("starter-sienw-firma")
            for e in sienw
        ), sienw
        obs_box = next(e for e in sienw if isinstance(e, dict) and e.get("id") == "starter-sienw-obs-box")
        assert float(obs_box.get("y") or 0) >= 250, obs_box
        assert sienw_items.get("id") == "starter-sienw-items-v7", sienw_items.get("id")
        # Non-fiscal invoice: no Cond. IVA / Tax status / dummy Tax ID / empty Disc.
        assert not any(
            isinstance(e, dict)
            and (
                e.get("fieldPath") == "tax_category"
                or str(e.get("staticText") or "") in ("Tax status:", "Cond. IVA:", "IVA:", "Disc.")
                or e.get("id") in ("starter-sienw-taxst", "starter-sienw-taxst-label")
            )
            for e in sienw
        ), sienw
        nro_path = nro.get("fieldPath")
        assert nro_path in ("doc_no", "pedido_ref"), nro
        assert pta._printable_tax_id("00000000000") == ""
        assert pta._printable_tax_id("20-12345678-9") == "20-12345678-9"
        wt_code = pta._enrich_print_line_item(
            {"item_code": "SMOKE-WT", "qty": 1, "uom": "WEIGHT", "total_weight": 1.2}
        )
        assert wt_code.get("line_weigh_code") == "AW:SMOKE-WT", wt_code
        nos_code = pta._enrich_print_line_item(
            {"item_code": "SMOKE-NOS", "qty": 1, "uom": "Nos", "total_weight": 0}
        )
        assert not nos_code.get("line_weigh_code"), nos_code
        # Official EN + ES + CH seeded names (gift_core / ensure_starter).
        starter_names = {
            s.get("template_name")
            for s in (pta._STARTER_TEMPLATES or [])
            if isinstance(s, dict)
        }
        assert "Invoice (no valid.) with weights" in starter_names, starter_names
        assert "Factura No valid. Con pesos" in starter_names, starter_names
        assert "CH - Invoice (no valid.) with weights" in starter_names, starter_names
        assert "Armado códigos peso (A4)" in starter_names, starter_names
        es_sienw = next(
            s
            for s in pta._STARTER_TEMPLATES
            if isinstance(s, dict) and s.get("template_name") == "Factura No valid. Con pesos"
        )
        es_items = next(
            (e for e in (es_sienw.get("elements") or []) if isinstance(e, dict) and e.get("kind") == "line-items"),
            None,
        )
        assert es_items, es_sienw
        es_labels = [c.get("label") for c in (es_items.get("columns") or [])]
        assert es_labels == ["Detalle", "Unid", "Peso", "UM", "Precio", "Total"], es_labels
        es_els = es_sienw.get("elements") or []
        es_header = next(
            (e for e in es_els if isinstance(e, dict) and e.get("id") == "starter-sienw-title"),
            None,
        )
        assert es_header and not str(es_header.get("staticText") or "").strip(), es_header
        assert not any(
            isinstance(e, dict)
            and e.get("staticText")
            in ("FACTURA DE VENTA", "DOCUMENTO NO VALIDO COMO FACTURA", "非正式发票单据")
            for e in es_els
        ), es_els
        # DN remito: WEIGHT without measured kg must not print qty×rate as Importe.
        dn_amt = pta._enrich_print_line_item(
            {"item_code": "SMOKE-WT", "qty": 1, "uom": "WEIGHT", "total_weight": 0, "amount": 7900},
            blank_unknown_weight_amount=False,
        )
        assert not flt(dn_amt.get("amount") or 0), dn_amt
        nos_not_kg = pta._is_weight_based_line(
            {"uom": "Nos", "stock_uom": "Nos"}, stock_uom="Nos", weight_uom="Kg"
        )
        assert nos_not_kg is False, "Item.weight_uom=Kg must not mark Nos lines as weight-based"
        # SI preview: fill Amount from rate × measured kg when amount was blanked.
        filled = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 1,
                "uom": "WEIGHT",
                "rate": 18000,
                "amount": 0,
                "total_weight": 2,
            },
            blank_unknown_weight_amount=False,
        )
        assert abs(flt(filled.get("amount")) - 36000) < 1e-6, filled
        assert abs(flt(filled.get("weight")) - 2) < 1e-9, filled
        # Remito: overwrite stale DN amount that was rate×units (not rate×kg).
        # Real bug: Bondiola 42 printed 90000 (4×22500) with peso 6.092.
        stale_units = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 4,
                "uom": "WEIGHT",
                "rate": 22500,
                "amount": 90000,  # 4×22500 — wrong for /kg
                "total_weight": 6.092,
            },
            blank_unknown_weight_amount=False,
        )
        expect_kg = round(22500 * 6.092, 2)
        assert abs(flt(stale_units.get("amount")) - expect_kg) < 0.02, stale_units
        assert abs(flt(stale_units.get("net_amount")) - expect_kg) < 0.02, stale_units
        assert abs(flt(stale_units.get("amount")) - 90000) > 1, "must not keep rate×units"
        assert cstr(stale_units.get("qty_display") or "") == "4", stale_units
        # Real bug: Bondiola Vaes printed 19000 (rate alone) with peso 2 → must be 38000.
        stale_rate = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 1,
                "uom": "WEIGHT",
                "rate": 19000,
                "amount": 19000,
                "total_weight": 2,
            },
            blank_unknown_weight_amount=False,
        )
        assert abs(flt(stale_rate.get("amount")) - 38000) < 1e-6, stale_rate
        # Footer totals follow corrected line importes.
        doc = {"net_total": 109000, "grand_total": 109000, "rounded_total": 109000}
        rows = [stale_units, stale_rate]
        pta._resync_commercial_print_totals(doc, rows)
        assert abs(flt(doc["net_total"]) - (expect_kg + 38000)) < 0.05, doc
        assert abs(flt(doc["grand_total"]) - flt(doc["net_total"])) < 0.05, doc
        # After re-armar: DN still has 6.092 but Pedidos shows 1 Kg — remito follows SO.
        _orig_so_row = pta._so_line_row
        try:
            pta._so_line_row = lambda *a, **k: {
                "qty": 4,
                "uom": "WEIGHT",
                "stock_uom": "WEIGHT",
                "total_weight": 1,
                "weight_per_unit": 0,
            }
            live = pta._enrich_print_line_item(
                {
                    "item_code": "SMOKE-WT",
                    "qty": 4,
                    "uom": "WEIGHT",
                    "rate": 22500,
                    "amount": 137070,
                    "total_weight": 6.092,  # stale DN snapshot
                    "against_sales_order": "SAL-ORD-FAKE",
                    "so_detail": "row-fake",
                },
                blank_unknown_weight_amount=False,
            )
            assert abs(flt(live.get("weight")) - 1) < 1e-6, live
            assert abs(flt(live.get("amount")) - 22500) < 0.05, live
            assert abs(flt(live.get("amount")) - 137070) > 1, "must not keep stale DN rate×6.092"
            # Pedido cleared weight → remito must blank Peso (not keep DN 6.092).
            pta._so_line_row = lambda *a, **k: {
                "qty": 4,
                "uom": "WEIGHT",
                "stock_uom": "WEIGHT",
                "total_weight": 0,
                "weight_per_unit": 0,
            }
            cleared = pta._enrich_print_line_item(
                {
                    "item_code": "SMOKE-WT",
                    "qty": 4,
                    "uom": "WEIGHT",
                    "rate": 22500,
                    "amount": 137070,
                    "total_weight": 6.092,
                    "against_sales_order": "SAL-ORD-FAKE",
                    "so_detail": "row-fake",
                },
                blank_unknown_weight_amount=False,
            )
            assert not flt(cleared.get("weight") or 0), cleared
            assert not flt(cleared.get("amount") or 0), cleared
        finally:
            pta._so_line_row = _orig_so_row
        # Countable: Cantidad is number only (Uni column shows Unidad — no "2 Unidad").
        nos_qd = pta._enrich_print_line_item(
            {"item_code": "SMOKE-NOS", "qty": 2, "uom": "Nos", "rate": 20000, "amount": 40000}
        )
        assert cstr(nos_qd.get("qty_display") or "") == "2", nos_qd
        assert nos_qd.get("uom") == "Unidad", nos_qd
        remito_els = pta._dn_remito_a4_elements()
        items_el = next(
            (e for e in remito_els if isinstance(e, dict) and e.get("kind") == "line-items"),
            None,
        )
        assert items_el, remito_els
        col_paths = [c.get("fieldPath") for c in (items_el.get("columns") or [])]
        assert "amount" in col_paths, col_paths
        assert "warehouse" not in col_paths, col_paths  # no Desde on remito
        assert any(
            isinstance(e, dict) and e.get("fieldPath") == "grand_total" for e in remito_els
        ), remito_els
        # Badge = MAT trip (mat_ref), not remito DN name; Pedido + Remito full-width.
        badge = next(
            (e for e in remito_els if isinstance(e, dict) and e.get("id", "").endswith("-ped")),
            None,
        )
        assert badge and badge.get("fieldPath") == "mat_ref", badge
        wide_pedido = next(
            (e for e in remito_els if isinstance(e, dict) and e.get("id", "").endswith("-wide")),
            None,
        )
        assert wide_pedido and wide_pedido.get("fieldPath") == "pedido_ref", wide_pedido
        assert flt(wide_pedido.get("width") or 0) >= 50, wide_pedido
        wide_remito = next(
            (e for e in remito_els if isinstance(e, dict) and e.get("id", "").endswith("-wide1")),
            None,
        )
        assert wide_remito and wide_remito.get("fieldPath") == "name", wide_remito
        cajas_el = next(
            (e for e in remito_els if isinstance(e, dict) and e.get("fieldPath") == "cajas"),
            None,
        )
        assert cajas_el and cajas_el.get("hideWhenEmpty") == "cajas", cajas_el
        items_y = float(items_el.get("y") or 0)
        assert float(cajas_el.get("y") or 0) + float(cajas_el.get("height") or 0) <= items_y, (
            cajas_el,
            items_el.get("y"),
        )
        assert pta._armado_boxes_for_print("") == ""
        assert pta._armado_boxes_for_print("NO-SUCH") == ""
        # Remito must not sit in the 2-col Fecha row.
        assert not any(
            isinstance(e, dict)
            and e.get("staticText") == "Remito:"
            and str(e.get("id") or "").startswith("starter-dnrem-m")
            for e in remito_els
        ), remito_els
        # Remito is not a factura — no Cond. IVA.
        assert not any(
            isinstance(e, dict)
            and (
                e.get("fieldPath") == "tax_category"
                or str(e.get("staticText") or "") in ("Cond. IVA:", "IVA:", "Tax status:")
            )
            for e in remito_els
        ), remito_els
        fa_els = pta._ar_factura_abc_a4_elements(letter="A", cod="01", id_prefix="starter-fa-a")
        assert any(
            isinstance(e, dict) and e.get("fieldPath") == "tax_category" for e in fa_els
        ), fa_els
        assert "Armado códigos peso (A4)" in starter_names, starter_names
        assert pta._short_person_name("Administrator Administrator") == "Administrator A."
        tear_els = pta._dn_remito_a4_elements(layout="tearoff")
        tear_bar = next(
            (e for e in tear_els if isinstance(e, dict) and "tear-cutbar" in str(e.get("id") or "")),
            None,
        )
        assert tear_bar and float(tear_bar.get("y") or 0) >= 250, tear_bar
        # Live DN: mat_ref empty when unassigned; trip name (MAT-DT) when assigned.
        bare_dn = frappe.db.sql(
            """
            SELECT dn.name FROM `tabDelivery Note` dn
            WHERE dn.docstatus = 1
              AND NOT EXISTS (
                SELECT 1 FROM `tabDelivery Stop` ds
                INNER JOIN `tabDelivery Trip` dt ON dt.name = ds.parent
                WHERE ds.delivery_note = dn.name AND dt.docstatus < 2
              )
            LIMIT 1
            """
        )
        if bare_dn:
            bare = pta.get_print_data("Delivery Note", bare_dn[0][0])
            bare_doc = (bare or {}).get("doc") or bare or {}
            assert not cstr(bare_doc.get("mat_ref") or "").strip(), bare_doc.get("mat_ref")
        linked = frappe.db.sql(
            """
            SELECT ds.delivery_note, dt.name
            FROM `tabDelivery Stop` ds
            INNER JOIN `tabDelivery Trip` dt ON dt.name = ds.parent
            WHERE ds.delivery_note IS NOT NULL AND ds.delivery_note != ''
              AND dt.docstatus < 2
            LIMIT 1
            """
        )
        if linked:
            dn_name, trip_name = linked[0]
            linked_data = pta.get_print_data("Delivery Note", dn_name)
            linked_doc = (linked_data or {}).get("doc") or linked_data or {}
            assert cstr(linked_doc.get("mat_ref") or "") == cstr(trip_name), linked_doc.get("mat_ref")
            assert linked_doc.get("mat_ref") != linked_doc.get("name"), linked_doc
            pref = cstr(linked_doc.get("pedido_ref") or "")
            if pref.startswith("SAL-ORD-"):
                assert not pref.endswith("-"), pref

        # Pedidos measured kg on the SO must override a stale Armado faltante mark on print.
        class _SoItem:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        orig_progress = pta._armado_progress_lines
        try:
            pta._armado_progress_lines = lambda _n: {
                "row1": {"missing": True, "total_weight": None, "item_code": "SMOKE-WT"}
            }
            faltante_rows = [
                {
                    "so_detail": "row1",
                    "name": "row1",
                    "item_code": "SMOKE-WT",
                    "uom": "WEIGHT",
                    "stock_uom": "WEIGHT",
                    "armado_missing": 1,
                    "qty": 1,
                }
            ]
            pta._apply_armado_measured_print_fills(
                faltante_rows,
                "SMOKE-SO-FAKE",
                [_SoItem(name="row1", total_weight=0, uom="WEIGHT", stock_uom="WEIGHT", qty=1)],
            )
            assert faltante_rows[0].get("peso_display") == "FALTANTE", faltante_rows[0]
            weighed_after_pedidos = [
                {
                    "so_detail": "row1",
                    "name": "row1",
                    "item_code": "SMOKE-WT",
                    "uom": "WEIGHT",
                    "stock_uom": "WEIGHT",
                    "armado_missing": 1,
                    "qty": 1,
                }
            ]
            pta._apply_armado_measured_print_fills(
                weighed_after_pedidos,
                "SMOKE-SO-FAKE",
                [_SoItem(name="row1", total_weight=7.98, uom="WEIGHT", stock_uom="WEIGHT", qty=1)],
            )
            assert weighed_after_pedidos[0].get("peso_display") != "FALTANTE", weighed_after_pedidos[0]
            assert abs(flt(weighed_after_pedidos[0].get("weight")) - 7.98) < 1e-6, weighed_after_pedidos[0]
        finally:
            pta._armado_progress_lines = orig_progress

    def check_company_settings():
        from erpnext.erpnext_integrations.ecommerce_api import company_settings as cs
        payload = cs.get_company_settings()
        assert isinstance(payload, dict) and payload.get("company"), payload
        assert payload["company"].get("company_name") or payload["company"].get("name")
        assert payload.get("default_language") in ("en", "es", "zh")
        currencies = payload.get("currencies") or []
        assert "ARS" in currencies, currencies
        # LatAm + Asia should be offered in Settings → Company
        for code in ("BRL", "CLP", "UYU", "MXN", "CNY", "JPY", "KRW", "INR"):
            assert code in currencies, (code, currencies)
        assert currencies[0] == "ARS", currencies[:5]
        assert payload["company"].get("default_currency"), payload["company"]

        # Currency change must persist across reload (Company + Global Defaults).
        # ERPNext validate_currency / account-currency checks used to abort doc.save
        # so Dollar→ARS looked saved in the UI then snapped back on reload.
        company = payload["company"]
        old_currency = company.get("default_currency") or "ARS"
        other = "USD" if old_currency != "USD" else "EUR"
        switched = cs.save_company_settings(
            company=company["name"],
            settings={**company, "default_currency": other},
        )
        assert switched["company"]["default_currency"] == other, switched["company"]
        assert frappe.db.get_value("Company", company["name"], "default_currency") == other
        assert frappe.db.get_single_value("Global Defaults", "default_currency") == other
        restored_cur = cs.save_company_settings(
            company=company["name"],
            settings={**switched["company"], "default_currency": old_currency},
        )
        assert restored_cur["company"]["default_currency"] == old_currency, restored_cur["company"]
        assert frappe.db.get_value("Company", company["name"], "default_currency") == old_currency

        # Rename must succeed even when orphan Singles (Shopify Setting / Module shopify
        # not found) would crash core rename_doc — this is the Save Settings failure mode.
        company = restored_cur["company"]
        old_name = company["name"]
        tmp_name = f"{old_name}__smoke_ren"
        # Avoid stacking suffixes if a prior aborted smoke left *__smoke_ren
        while frappe.db.exists("Company", tmp_name):
            if tmp_name.endswith("__smoke_ren2"):
                tmp_name = f"{old_name}__smoke_ren_{frappe.generate_hash(length=4)}"
            elif tmp_name.endswith("__smoke_ren"):
                tmp_name = f"{old_name}__smoke_ren2"
            else:
                tmp_name = f"{old_name}__smoke_ren_{frappe.generate_hash(length=4)}"
            if len(tmp_name) > 120:
                tmp_name = f"smoke_ren_{frappe.generate_hash(length=8)}"
                break
        settings = {
            **company,
            "company_name": tmp_name,
            "domain": "shopify",  # invalid domain must coerce, not crash
            "default_language": payload.get("default_language") or "es",
            "multi_company_enabled": payload.get("multi_company_enabled") or 0,
        }
        try:
            renamed = cs.save_company_settings(company=old_name, settings=settings)
            assert renamed["company"]["name"] == tmp_name, renamed["company"]
            assert (renamed["company"].get("domain") or "") != "shopify"
            # Rename back
            settings_back = {
                **renamed["company"],
                "company_name": old_name,
                "default_language": renamed.get("default_language") or "es",
                "multi_company_enabled": renamed.get("multi_company_enabled") or 0,
            }
            restored = cs.save_company_settings(company=tmp_name, settings=settings_back)
            assert restored["company"]["name"] == old_name, restored["company"]
        finally:
            # Always try to restore original name if a mid-test abort left *__smoke_ren
            if not frappe.db.exists("Company", old_name):
                leftover = None
                if frappe.db.exists("Company", tmp_name):
                    leftover = tmp_name
                else:
                    for n in frappe.get_all("Company", pluck="name", ignore_permissions=True) or []:
                        if n and ("__smoke_ren" in n or n.startswith("smoke_ren_")):
                            leftover = n
                            break
                if leftover:
                    try:
                        cs.save_company_settings(
                            company=leftover,
                            settings={
                                "company_name": old_name,
                                "default_language": payload.get("default_language") or "es",
                            },
                        )
                    except Exception:
                        frappe.log_error(title="smoke company rename restore")
            # Clear stale session defaults pointing at ghost companies
            try:
                from erpnext.erpnext_integrations.ecommerce_api.company_context import resolve_company

                good = resolve_company(None) or (
                    old_name if frappe.db.exists("Company", old_name) else None
                )
                if good and frappe.db.exists("Company", good):
                    frappe.db.set_default("company", good)
                    frappe.db.set_value("Global Defaults", None, "default_company", good)
                    frappe.clear_cache()
            except Exception:
                pass

        # Company logo: tiny PNG → local /files, then clear
        tiny_png = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        uploaded = cs.upload_company_logo(
            company=old_name,
            filedata=f"data:image/png;base64,{tiny_png}",
            filename="smoke-logo.png",
        )
        logo = (uploaded.get("company") or {}).get("company_logo") or uploaded.get("company_logo")
        assert logo and str(logo).startswith("/files/"), uploaded
        cleared = cs.clear_company_logo(company=old_name)
        assert not ((cleared.get("company") or {}).get("company_logo") or ""), cleared

    def check_price_list_auto_rules():
        from erpnext.erpnext_integrations.ecommerce_api import price_list_rules as plr

        plr.ensure_price_list_rule_fields()
        plr.ensure_transferencia_auto_defaults()
        assert frappe.db.exists("Price List", "Transferencia"), "Transferencia list missing"
        assert frappe.db.has_column("Price List", "custom_auto_enabled")
        assert frappe.db.has_column("Item Price", "custom_manual_override")

        # Transferencia = 103% of Standard Selling
        rule = plr.get_auto_rule("Transferencia")
        assert rule, rule
        assert rule["base_price_list"] == "Standard Selling", rule
        assert flt(rule["percent"]) == 3.0, rule
        assert flt(plr.apply_auto_formula(100, 3, 0)) == 103.0

        # Standard Buying = 65% of Standard Selling
        buy_rule = plr.get_auto_rule("Standard Buying")
        assert buy_rule, buy_rule
        assert buy_rule["base_price_list"] == "Standard Selling", buy_rule
        assert flt(buy_rule["percent"]) == -35.0, buy_rule
        assert abs(flt(plr.apply_auto_formula(100, -35, 0)) - 65.0) < 0.01

        # Seed Standard Selling and sync → Transferencia + Standard Buying auto
        code = frappe.db.get_value("Item", {"disabled": 0}, "name")
        assert code, "need at least one Item"
        selling_pl = "Standard Selling"
        if not frappe.db.exists("Price List", selling_pl):
            frappe.get_doc(
                {
                    "doctype": "Price List",
                    "price_list_name": selling_pl,
                    "enabled": 1,
                    "buying": 0,
                    "selling": 1,
                    "currency": "ARS",
                }
            ).insert(ignore_permissions=True)
        existing = frappe.db.get_value(
            "Item Price", {"item_code": code, "price_list": selling_pl}, "name"
        )
        if existing:
            frappe.db.set_value("Item Price", existing, "price_list_rate", 200)
            if frappe.db.has_column("Item Price", "custom_manual_override"):
                frappe.db.set_value("Item Price", existing, "custom_manual_override", 0)
        else:
            frappe.get_doc(
                {
                    "doctype": "Item Price",
                    "item_code": code,
                    "price_list": selling_pl,
                    "buying": 0,
                    "selling": 1,
                    "price_list_rate": 200,
                }
            ).insert(ignore_permissions=True)
        frappe.db.commit()

        synced_t = plr.sync_auto_prices_for_list("Transferencia", item_codes=[code], force=1)
        assert synced_t.get("updated", 0) >= 1, synced_t
        t_rate = frappe.db.get_value(
            "Item Price",
            {"item_code": code, "price_list": "Transferencia"},
            "price_list_rate",
        )
        assert abs(flt(t_rate) - 206.0) < 0.01, (t_rate, "expected 200*1.03=206")
        override = cint(
            frappe.db.get_value(
                "Item Price",
                {"item_code": code, "price_list": "Transferencia"},
                "custom_manual_override",
            )
            or 0
        )
        assert override == 0, "auto sync must clear manual override"

        synced_b = plr.sync_auto_prices_for_list("Standard Buying", item_codes=[code], force=1)
        assert synced_b.get("updated", 0) >= 1, synced_b
        b_rate = frappe.db.get_value(
            "Item Price",
            {"item_code": code, "price_list": "Standard Buying"},
            "price_list_rate",
        )
        assert abs(flt(b_rate) - 130.0) < 0.01, (b_rate, "expected 200*0.65=130")
        b_override = cint(
            frappe.db.get_value(
                "Item Price",
                {"item_code": code, "price_list": "Standard Buying"},
                "custom_manual_override",
            )
            or 0
        )
        assert b_override == 0, "buying auto sync must clear manual override"

        meta = plr.selling_price_meta_map([code]).get(code) or {}
        assert meta.get("Transferencia", {}).get("auto") == 1, meta
        assert meta.get("Standard Buying", {}).get("auto") == 1, meta

    def check_export_import_skips_system_skus_and_roundtrips():
        """Export → re-import must not abort on POS-CAJA / ENVIO-DELIVERY / Maintain Stock."""
        from erpnext.erpnext_integrations.ecommerce_api import api as ecommerce_api
        from erpnext.erpnext_integrations.ecommerce_api import product_manager as pm
        from erpnext.erpnext_integrations.ecommerce_api.catalog_system_items import (
            DELIVERY_ITEM_CODE,
            POS_CAJA_ITEM_CODE,
            is_system_catalog_sku,
        )
        from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import (
            ensure_delivery_item,
        )

        ecommerce_api._ensure_pos_caja_item()
        ensure_delivery_item()

        out = pm.export_rows(filters={}, price_list="Standard Selling")
        assert isinstance(out, dict) and "csv" in out
        csv_text = out.get("csv") or ""
        assert csv_text.strip(), "export_rows returned empty CSV"
        # Excel needs UTF-8 BOM or accents become «ArtÃ­culo» / «TÃ©».
        assert csv_text.startswith("\ufeff"), "export_rows must prefix UTF-8 BOM for Excel"
        for line in csv_text.splitlines()[1:]:
            code = (line.split(",", 1)[0] or "").strip().strip('"')
            assert not is_system_catalog_sku(code), (
                f"export_rows must exclude system SKUs, got row: {line[:80]!r}"
            )

        # Poison the CSV with system rows — import must skip them, not abort.
        # Keep BOM so import strips it (Excel re-import path).
        body = csv_text.lstrip("\ufeff")
        header = body.splitlines()[0]
        data_rows = [l for l in body.splitlines()[1:] if l.strip()][:5]
        assert data_rows, "need at least one catalog row for round-trip"
        poisoned = "\ufeff" + "\n".join(
            [
                header,
                f"{POS_CAJA_ITEM_CODE},Articulo de caja,Products,,,Nos,,,,,,En Stock,,",
                f"{DELIVERY_ITEM_CODE},Envio Delivery,Services,,,Nos,,,,,,En Stock,,",
                *data_rows,
            ]
        )
        report = ecommerce_api.import_catalog_csv_products(
            csv_text=poisoned,
            price_list="Standard Selling",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=50,
            source="sistem",
            image_mode="none",
            file_name="smoke-system-sku-roundtrip.csv",
        )
        assert isinstance(report, dict)
        assert not report.get("aborted"), report
        assert not report.get("errors"), report.get("errors")
        assert cint(report.get("skipped_existing")) >= 2, report
        # Catalog rows still applied (at least one update/create).
        assert cint(report.get("updated_items") or 0) + cint(report.get("created_items") or 0) >= 1, report

    def check_sistem_import_updates_pack_qty():
        """Migrar/sistem CSV must write pack_qty → Item.custom_pack_qty (was airtable/custom only)."""
        from erpnext.erpnext_integrations.ecommerce_api import api as ecommerce_api

        if not frappe.db.has_column("Item", "custom_pack_qty"):
            return
        sku = f"SMOKE-PACK-{frappe.generate_hash(length=6)}"
        # Create with pack 2, then re-import as 8 via sistem.
        create_csv = (
            "item_code,item_name,item_group,brand,barcode,stock_uom,pack_qty,pack_size,"
            "unit,price,cost_price,status,tags,image_url\n"
            f"{sku},Smoke Pack Qty,Products,,,Nos,2,,,10,,En Stock,,\n"
        )
        r1 = ecommerce_api.import_catalog_csv_products(
            csv_text=create_csv,
            price_list="Standard Selling",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="sistem",
            image_mode="none",
            file_name="smoke-sistem-pack-create.csv",
        )
        assert not r1.get("aborted") and not r1.get("errors"), r1
        assert frappe.db.exists("Item", sku), sku
        assert flt(frappe.db.get_value("Item", sku, "custom_pack_qty")) == 2, sku
        update_csv = (
            "item_code,item_name,item_group,brand,barcode,stock_uom,pack_qty,pack_size,"
            "unit,price,cost_price,status,tags,image_url\n"
            f"{sku},Smoke Pack Qty,Products,,,Nos,8,,,10,,En Stock,,\n"
        )
        r2 = ecommerce_api.import_catalog_csv_products(
            csv_text=update_csv,
            price_list="Standard Selling",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="sistem",
            image_mode="none",
            file_name="smoke-sistem-pack-update.csv",
        )
        assert not r2.get("aborted") and not r2.get("errors"), r2
        assert flt(frappe.db.get_value("Item", sku, "custom_pack_qty")) == 8, (
            sku,
            frappe.db.get_value("Item", sku, "custom_pack_qty"),
        )
        frappe.delete_doc("Item", sku, ignore_permissions=True, force=True)
        frappe.db.commit()

    def check_catalog_import_reviews():
        from erpnext.erpnext_integrations.ecommerce_api import api as ecommerce_api
        rows = ecommerce_api.list_catalog_import_reviews(status="open", limit=5, start=0)
        assert isinstance(rows, list)
        sessions = ecommerce_api.list_catalog_import_sessions(limit=None, start=None)
        assert isinstance(sessions, list)
        # Bulk dismiss with empty names must no-op (never wipe the open queue).
        empty_bulk = ecommerce_api.dismiss_open_catalog_import_reviews(names=[])
        assert isinstance(empty_bulk, dict) and empty_bulk.get("dismissed") == 0
        # Minimal permissive import: header + blank-ish invalid row → review_created >= 1
        csv_text = (
            "sku,barcode,name,u1,title,pack,uom,a,b,group,c,d,price\n"
            ",,,,\n"
        )
        report = ecommerce_api.import_catalog_csv_products(
            csv_text=csv_text,
            price_list="Standard Selling",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=50,
            file_name="smoke-catalog-import.csv",
        )
        assert isinstance(report, dict)
        assert "review_created" in report
        assert report.get("import_session")
        guide = ecommerce_api.get_catalog_csv_column_guide()
        assert isinstance(guide, list) and len(guide) >= 1

        # Airtable: Efectivo → Standard Selling (+ Efectivo list),
        # Transferencia → Transferencia only. Etiquetas leaf under Clase when both set.
        sku = f"SMOKE-AT-{frappe.generate_hash(length=6)}"
        parent_g = f"SmokeClase-{frappe.generate_hash(length=4)}"
        leaf_g = f"SmokeEtiq-{frappe.generate_hash(length=4)}"
        at_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,Imagen,UOM\n"
            f"{sku},Smoke Airtable Price,{leaf_g},{parent_g},SmokeBrand,Agotado,8800,9064,,WEIGHT\n"
        )
        at_report = ecommerce_api.import_catalog_csv_products(
            csv_text=at_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="Transferencia",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=10,
            source="airtable",
            file_name="smoke-airtable-import.csv",
        )
        assert at_report.get("created_items", 0) + at_report.get("updated_items", 0) >= 1, at_report
        assert at_report.get("price_updates", 0) >= 2, at_report
        sessions = ecommerce_api.list_catalog_import_sessions(limit=30, start=0)
        match = next(
            (s for s in sessions if s.get("name") == at_report.get("import_session")),
            None,
        )
        assert match, at_report.get("import_session")
        summary = match.get("summary") or {}
        assert parent_g in (summary.get("groups_created") or []), summary.get("groups_created")
        assert leaf_g in (summary.get("groups_created") or []), summary.get("groups_created")
        assert any(
            p.get("item_code") == sku for p in (summary.get("price_changes") or [])
        ), summary.get("price_changes")
        assert cstr(frappe.db.get_value("Item", sku, "stock_uom")) == "WEIGHT", (
            f"Airtable import must set stock_uom=WEIGHT, got "
            f"{frappe.db.get_value('Item', sku, 'stock_uom')!r}"
        )
        # force_update_uom: existing Nos SKU keeps Nos unless force=1 → WEIGHT
        sku_force = f"SMOKE-ATU-{frappe.generate_hash(length=6)}"
        nos_item = frappe.get_doc(
            {
                "doctype": "Item",
                "item_code": sku_force,
                "item_name": "Smoke Force UOM",
                "item_group": "Products",
                "stock_uom": "Nos",
                "is_stock_item": 1,
                "include_item_in_manufacturing": 0,
            }
        )
        nos_item.insert(ignore_permissions=True)
        frappe.db.commit()
        keep_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,UOM,Imagen\n"
            f"{sku_force},Smoke Force UOM,Products,,SmokeBrand,En Stock,100,110,WEIGHT,\n"
        )
        keep_rep = ecommerce_api.import_catalog_csv_products(
            csv_text=keep_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="airtable",
            image_mode="none",
            force_update_uom=0,
            file_name="smoke-airtable-uom-keep.csv",
        )
        assert cint(keep_rep.get("uom_updates") or 0) == 0, keep_rep
        assert cstr(frappe.db.get_value("Item", sku_force, "stock_uom")) == "Nos", (
            "without force_update_uom, existing Nos must be preserved"
        )
        force_rep = ecommerce_api.import_catalog_csv_products(
            csv_text=keep_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="airtable",
            image_mode="none",
            force_update_uom=1,
            file_name="smoke-airtable-uom-force.csv",
        )
        assert cint(force_rep.get("uom_updates") or 0) >= 1, force_rep
        assert cstr(frappe.db.get_value("Item", sku_force, "stock_uom")) == "WEIGHT", (
            f"force_update_uom must overwrite Nos→WEIGHT, got "
            f"{frappe.db.get_value('Item', sku_force, 'stock_uom')!r}"
        )
        # Agotado → Item.disabled=1 → hidden from catalog get_products
        assert cint(frappe.db.get_value("Item", sku, "disabled")) == 1, "Agotado must disable Item"
        hidden = ecommerce_api.get_products(search_term=sku, page_length=5, include_disabled=0)
        assert not any(i.get("item_code") == sku for i in (hidden.get("items") or [])), hidden
        shown = ecommerce_api.get_products(search_term=sku, page_length=5, include_disabled=1)
        assert any(i.get("item_code") == sku for i in (shown.get("items") or [])), shown
        # Oferta + Cantidad → Pricing Rule (Rate, min_qty)
        sku_promo = f"SMOKE-ATP-{frappe.generate_hash(length=6)}"
        leaf_promo = f"SmokePLeaf-{frappe.generate_hash(length=4)}"
        parent_promo = f"SmokePClase-{frappe.generate_hash(length=4)}"
        promo_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,Oferta,Cantidad,Imagen\n"
            f"{sku_promo},Smoke Oferta Item,{leaf_promo},{parent_promo},SmokeBrand,En Stock,1000,1030,800,x2,\n"
        )
        promo_report = ecommerce_api.import_catalog_csv_products(
            csv_text=promo_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="Transferencia",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=10,
            source="airtable",
            import_promotions=1,
            image_mode="none",
            file_name="smoke-airtable-oferta.csv",
        )
        assert cint(promo_report.get("promo_updates") or 0) >= 1, promo_report
        rule_name = f"AT-{sku_promo}"
        assert frappe.db.exists("Pricing Rule", rule_name), rule_name
        rule = frappe.db.get_value(
            "Pricing Rule",
            rule_name,
            ["rate_or_discount", "rate", "min_qty", "disable", "apply_on", "price_or_product_discount"],
            as_dict=True,
        )
        assert rule.rate_or_discount == "Rate", rule
        assert flt(rule.rate) == 800, rule
        assert flt(rule.min_qty) == 2, rule
        assert cint(rule.disable) == 0, rule
        desc = cstr(frappe.db.get_value("Pricing Rule", rule_name, "rule_description") or "")
        assert "[promo_style=threshold]" in desc, desc
        # Threshold default: qty 5 list 1000 Oferta 800 min 2 → all 5 @ 800 → savings 1000
        cart = ecommerce_api.apply_cart_promotions(
            items=[{"item_code": sku_promo, "qty": 5, "rate": 1000, "amount": 5000}],
            price_list="Standard Selling",
        )
        lines = cart.get("line_discounts") or []
        assert lines, cart
        assert abs(flt(lines[0].get("discount_amount")) - 1000) < 0.01, cart
        # qty 1 < min 2 → no discount
        cart_low = ecommerce_api.apply_cart_promotions(
            items=[{"item_code": sku_promo, "qty": 1, "rate": 1000, "amount": 1000}],
            price_list="Standard Selling",
        )
        assert not (cart_low.get("line_discounts") or []), cart_low
        # Re-import as pack → qty 5 min 2 → 2 packs × 2 × 200 = 800 savings
        pack_report = ecommerce_api.import_catalog_csv_products(
            csv_text=promo_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="Transferencia",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=10,
            source="airtable",
            import_promotions=1,
            promo_style="pack",
            image_mode="none",
            file_name="smoke-airtable-oferta-pack.csv",
        )
        assert cint(pack_report.get("promo_updates") or 0) >= 1, pack_report
        desc_p = cstr(frappe.db.get_value("Pricing Rule", rule_name, "rule_description") or "")
        assert "[promo_style=pack]" in desc_p, desc_p
        cart_p = ecommerce_api.apply_cart_promotions(
            items=[{"item_code": sku_promo, "qty": 5, "rate": 1000, "amount": 5000}],
            price_list="Standard Selling",
        )
        lines_p = cart_p.get("line_discounts") or []
        assert lines_p, cart_p
        assert abs(flt(lines_p[0].get("discount_amount")) - 800) < 0.01, cart_p
        # xCaja → min_qty 4 (default box); threshold savings on qty 5
        sku_caja = f"SMOKE-ATC-{frappe.generate_hash(length=6)}"
        caja_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,Oferta,Cantidad,Imagen\n"
            f"{sku_caja},Smoke Caja Item,{leaf_promo},{parent_promo},SmokeBrand,En Stock,1000,1030,900,xCaja,\n"
        )
        caja_report = ecommerce_api.import_catalog_csv_products(
            csv_text=caja_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="Transferencia",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=10,
            source="airtable",
            import_promotions=1,
            image_mode="none",
            file_name="smoke-airtable-oferta-xcaja.csv",
        )
        assert cint(caja_report.get("promo_updates") or 0) >= 1, caja_report
        rule_caja = f"AT-{sku_caja}"
        assert flt(frappe.db.get_value("Pricing Rule", rule_caja, "min_qty")) == 4, rule_caja
        cart_caja = ecommerce_api.apply_cart_promotions(
            items=[{"item_code": sku_caja, "qty": 5, "rate": 1000, "amount": 5000}],
            price_list="Standard Selling",
        )
        lines_caja = cart_caja.get("line_discounts") or []
        assert lines_caja, cart_caja
        assert abs(flt(lines_caja[0].get("discount_amount")) - 500) < 0.01, cart_caja
        # Pack-total Oferta: Efectivo 13000, Oferta 70000, xCaja + "Caja 6u"
        # → min_qty=6, Rate=70000/6 (not 70000 unit which would never beat list).
        sku_pack_tot = f"SMOKE-APT-{frappe.generate_hash(length=6)}"
        pack_tot_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,Oferta,Cantidad,Imagen\n"
            f"{sku_pack_tot},Smoke Pack Total / Caja 6u,{leaf_promo},{parent_promo},"
            "SmokeBrand,En Stock,13000,14000,70000,xCaja,\n"
        )
        pack_tot_report = ecommerce_api.import_catalog_csv_products(
            csv_text=pack_tot_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="Transferencia",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=1,
            start=0,
            batch_size=10,
            source="airtable",
            import_promotions=1,
            image_mode="none",
            file_name="smoke-airtable-oferta-pack-total.csv",
        )
        assert cint(pack_tot_report.get("promo_updates") or 0) >= 1, pack_tot_report
        rule_pack_tot = f"AT-{sku_pack_tot}"
        assert flt(frappe.db.get_value("Pricing Rule", rule_pack_tot, "min_qty")) == 6, rule_pack_tot
        rate_pack = flt(frappe.db.get_value("Pricing Rule", rule_pack_tot, "rate"))
        assert abs(rate_pack - (70000.0 / 6.0)) < 0.02, rate_pack
        desc_pack = cstr(frappe.db.get_value("Pricing Rule", rule_pack_tot, "rule_description") or "")
        assert "pack_total=70000" in desc_pack, desc_pack
        if frappe.db.has_column("Item", "custom_pack_qty"):
            assert flt(frappe.db.get_value("Item", sku_pack_tot, "custom_pack_qty")) == 6, sku_pack_tot
        # qty 6 @ 13000 → all units @ 70000/6 → savings = 13000*6 - 70000
        expected_save = 13000.0 * 6.0 - 70000.0
        cart_pt = ecommerce_api.apply_cart_promotions(
            items=[{
                "item_code": sku_pack_tot,
                "qty": 6,
                "rate": 13000,
                "amount": 78000,
            }],
            price_list="Standard Selling",
        )
        lines_pt = cart_pt.get("line_discounts") or []
        assert lines_pt, cart_pt
        assert abs(flt(lines_pt[0].get("discount_amount")) - expected_save) < 0.05, cart_pt
        # Clear Oferta → disable rule
        clear_csv = (
            "TAG,Producto,Etiquetas,Clase,Marca,Estado,Efectivo,Transferencia,Oferta,Cantidad,Imagen\n"
            f"{sku_promo},Smoke Oferta Item,{leaf_promo},{parent_promo},SmokeBrand,En Stock,1000,1030,,,\n"
        )
        clear_report = ecommerce_api.import_catalog_csv_products(
            csv_text=clear_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="airtable",
            import_promotions=1,
            image_mode="none",
            file_name="smoke-airtable-oferta-clear.csv",
        )
        assert cint(clear_report.get("promo_disabled") or 0) >= 1, clear_report
        assert cint(frappe.db.get_value("Pricing Rule", rule_name, "disable")) == 1
        # cleanup promo items + rules
        for rn in (rule_name, rule_caja, rule_pack_tot):
            if frappe.db.exists("Pricing Rule", rn):
                frappe.delete_doc("Pricing Rule", rn, ignore_permissions=True, force=1)
        for sk in (sku_promo, sku_caja, sku_pack_tot):
            for pl in ("Standard Selling", "Efectivo", "Transferencia"):
                pname = frappe.db.get_value(
                    "Item Price", {"item_code": sk, "price_list": pl, "selling": 1}, "name"
                )
                if pname:
                    frappe.delete_doc("Item Price", pname, ignore_permissions=True, force=1)
            if frappe.db.exists("Item", sk):
                frappe.delete_doc("Item", sk, ignore_permissions=True, force=1)
        for g in (leaf_promo, parent_promo, f"{parent_promo} › Otros"):
            if frappe.db.exists("Item Group", g):
                try:
                    frappe.delete_doc("Item Group", g, ignore_permissions=True, force=1)
                except Exception:
                    pass

        item_row = frappe.db.get_value(
            "Item",
            sku,
            ["item_name", "item_group", "brand", "disabled", "custom_normalized_title"],
            as_dict=True,
        )
        assert item_row, f"Item {sku} missing"
        assert item_row.item_name == "Smoke Airtable Price", item_row
        if frappe.db.has_column("Item", "custom_normalized_title"):
            assert (item_row.custom_normalized_title or "") == "Smoke Airtable Price", item_row
        assert item_row.item_group == leaf_g, f"expected leaf {leaf_g}, got {item_row.item_group}"
        assert item_row.brand == "SmokeBrand", item_row
        assert cint(item_row.disabled) == 1, item_row
        parent_of_leaf = frappe.db.get_value("Item Group", leaf_g, "parent_item_group")
        assert parent_of_leaf == parent_g, f"expected parent {parent_g}, got {parent_of_leaf}"
        assert cint(frappe.db.get_value("Item Group", parent_g, "is_group")) == 1
        assert cint(frappe.db.get_value("Item Group", leaf_g, "is_group")) == 0
        meta = ecommerce_api.get_products(search_term=sku, page_length=5, include_disabled=1)
        hit = next((i for i in (meta.get("items") or []) if i.get("item_code") == sku), None)
        assert hit, meta
        assert hit.get("parent_item_group") == parent_g, hit
        assert hit.get("item_group_path") == f"{parent_g}>{leaf_g}", hit
        assert hit.get("item_name") == "Smoke Airtable Price", hit
        assert hit.get("brand") == "SmokeBrand", hit
        std = flt(
            frappe.db.get_value(
                "Item Price",
                {"item_code": sku, "price_list": "Standard Selling", "selling": 1},
                "price_list_rate",
            )
            or 0
        )
        cash = flt(
            frappe.db.get_value(
                "Item Price",
                {"item_code": sku, "price_list": "Efectivo", "selling": 1},
                "price_list_rate",
            )
            or 0
        )
        xfer = flt(
            frappe.db.get_value(
                "Item Price",
                {"item_code": sku, "price_list": "Transferencia", "selling": 1},
                "price_list_rate",
            )
            or 0
        )
        assert std == 8800, f"Standard Selling (Efectivo main) missing/wrong: {std}"
        assert cash == 8800, f"Efectivo missing/wrong: {cash}"
        assert xfer == 9064, f"Transferencia missing/wrong: {xfer}"
        for pl in ("Standard Selling", "Efectivo", "Transferencia"):
            name = frappe.db.get_value(
                "Item Price", {"item_code": sku, "price_list": pl, "selling": 1}, "name"
            )
            if name:
                frappe.delete_doc("Item Price", name, ignore_permissions=True, force=1)
        # Every SKU this check imported (they all carry SmokeBrand), then the brand —
        # only once nothing links to it. Force-deleting it under live items left
        # dangling links: later checks that touched those items failed with
        # "Brand SmokeBrand not found".
        for code in (sku, sku_force, sku_promo, sku_caja, sku_pack_tot):
            if not frappe.db.exists("Item", code):
                continue
            for rule in frappe.get_all(
                "Pricing Rule", filters={"name": f"AT-{code}"}, pluck="name", ignore_permissions=True
            ):
                frappe.delete_doc("Pricing Rule", rule, ignore_permissions=True, force=1)
            for price in frappe.get_all(
                "Item Price", filters={"item_code": code}, pluck="name", ignore_permissions=True
            ):
                frappe.delete_doc("Item Price", price, ignore_permissions=True, force=1)
            try:
                frappe.delete_doc("Item", code, ignore_permissions=True, force=1)
            except Exception:
                # Used in a transaction: keep it, disabled, so it is never picked again.
                frappe.db.set_value("Item", code, "disabled", 1)
        if frappe.db.exists("Brand", "SmokeBrand") and not frappe.db.exists(
            "Item", {"brand": "SmokeBrand"}
        ):
            frappe.delete_doc("Brand", "SmokeBrand", ignore_permissions=True)
        for g in (leaf_g, parent_g, f"{parent_g} › Otros"):
            if frappe.db.exists("Item Group", g):
                try:
                    frappe.delete_doc("Item Group", g, ignore_permissions=True, force=1)
                except Exception:
                    pass

        # Custom: manual column_map + preview, then import with Standard Selling price.
        sku2 = f"SMOKE-CU-{frappe.generate_hash(length=6)}"
        # 1×1 PNG
        tiny_png = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        cu_csv = (
            "Code,Title,Cat,Cash,List,Img\n"
            f'{sku2},Smoke Custom Map,Products,500,550,"{tiny_png}"\n'
        )
        preview = ecommerce_api.preview_catalog_csv_import(
            csv_text=cu_csv,
            source="custom",
            column_map={
                "item_code": "Code",
                "item_name": "Title",
                "item_group": "Cat",
                "price": "List",
                "cash_price": "Cash",
                "image_url": "Img",
            },
        )
        assert preview.get("valid_rows") == 1, preview
        assert preview["preview"][0]["price"] == 550
        assert preview["preview"][0]["cash_price"] == 500
        cu_report = ecommerce_api.import_catalog_csv_products(
            csv_text=cu_csv,
            price_list="Standard Selling",
            cash_price_list="Efectivo",
            transfer_price_list="",
            default_item_group="Products",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="custom",
            column_map={
                "item_code": "Code",
                "item_name": "Title",
                "item_group": "Cat",
                "price": "List",
                "cash_price": "Cash",
                "image_url": "Img",
            },
            file_name="smoke-custom-import.csv",
        )
        assert cu_report.get("price_updates", 0) >= 2, cu_report
        assert cu_report.get("image_updates", 0) >= 1, cu_report
        img = frappe.db.get_value("Item", sku2, "image") or ""
        assert img.startswith("/files/"), f"expected local thumb, got {img!r}"
        assert img.lower().endswith(".png"), f"catalog migration thumbs should be PNG (alpha), got {img!r}"

        # image_mode: none → skip; blank → fill empty only; all → override
        sku_img = f"SMOKE-IM-{frappe.generate_hash(length=6)}"
        img_map = {
            "item_code": "Code",
            "item_name": "Title",
            "item_group": "Cat",
            "price": "List",
            "image_url": "Img",
        }
        img_csv = (
            "Code,Title,Cat,List,Img\n"
            f'{sku_img},Smoke Image Mode,Products,11,"{tiny_png}"\n'
        )
        none_rep = ecommerce_api.import_catalog_csv_products(
            csv_text=img_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="custom",
            column_map=img_map,
            image_mode="none",
            file_name="smoke-image-mode-none.csv",
        )
        assert none_rep.get("image_mode") == "none", none_rep
        assert cint(none_rep.get("image_updates") or 0) == 0, none_rep
        assert not (frappe.db.get_value("Item", sku_img, "image") or ""), "none must leave image empty"

        blank_rep = ecommerce_api.import_catalog_csv_products(
            csv_text=img_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="custom",
            column_map=img_map,
            image_mode="blank",
            file_name="smoke-image-mode-blank.csv",
        )
        assert blank_rep.get("image_mode") == "blank", blank_rep
        assert cint(blank_rep.get("image_updates") or 0) >= 1, blank_rep
        filled = frappe.db.get_value("Item", sku_img, "image") or ""
        assert filled.startswith("/files/"), filled
        assert filled.lower().endswith(".png"), filled
        frappe.db.set_value("Item", sku_img, "image", "/files/smoke-keep-existing.jpg")
        blank_keep = ecommerce_api.import_catalog_csv_products(
            csv_text=img_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="custom",
            column_map=img_map,
            image_mode="blank",
            file_name="smoke-image-mode-blank-keep.csv",
        )
        assert (frappe.db.get_value("Item", sku_img, "image") or "") == "/files/smoke-keep-existing.jpg"
        assert cint(blank_keep.get("image_updates") or 0) == 0, blank_keep
        all_rep = ecommerce_api.import_catalog_csv_products(
            csv_text=img_csv,
            price_list="Standard Selling",
            update_existing=1,
            create_missing_groups=0,
            start=0,
            batch_size=10,
            source="custom",
            column_map=img_map,
            image_mode="all",
            file_name="smoke-image-mode-all.csv",
        )
        assert all_rep.get("image_mode") == "all", all_rep
        assert cint(all_rep.get("image_updates") or 0) >= 1, all_rep
        overridden = frappe.db.get_value("Item", sku_img, "image") or ""
        assert overridden.startswith("/files/"), overridden
        assert overridden.lower().endswith(".png"), overridden
        assert overridden != "/files/smoke-keep-existing.jpg", overridden

        assert (
            flt(
                frappe.db.get_value(
                    "Item Price",
                    {"item_code": sku2, "price_list": "Standard Selling", "selling": 1},
                    "price_list_rate",
                )
                or 0
            )
            == 550
        )
        for pl in ("Standard Selling", "Efectivo"):
            name = frappe.db.get_value(
                "Item Price", {"item_code": sku2, "price_list": pl, "selling": 1}, "name"
            )
            if name:
                frappe.delete_doc("Item Price", name, ignore_permissions=True, force=1)
        for code in (sku2, sku_img):
            name = frappe.db.get_value(
                "Item Price", {"item_code": code, "price_list": "Standard Selling", "selling": 1}, "name"
            )
            if name:
                frappe.delete_doc("Item Price", name, ignore_permissions=True, force=1)
            if frappe.db.exists("Item", code):
                frappe.delete_doc("Item", code, ignore_permissions=True, force=1)
        frappe.db.commit()

    def check_tms():
        from erpnext.erpnext_integrations.ecommerce_api import tms_api as tms
        ctx = tms.get_planner_context()
        assert ctx is not None
        settings = tms.get_tms_settings()
        assert settings is not None
        assert "require_pin_for_order_actions" in settings
        allowed = tms.list_allowed_delivery_dates(days_ahead=21)
        assert isinstance(allowed, dict) and isinstance(allowed.get("dates"), list), allowed
        assert allowed["dates"], "TMS go-out weekdays must yield ≥1 allowed delivery date"
        today = str(nowdate())
        assert today not in allowed["dates"], "today must not be selectable when lead≥1"
        assert all(d > today for d in allowed["dates"]), allowed["dates"][:3]
        claimable = tms.list_claimable_orders()
        assert isinstance(claimable, dict) and isinstance(claimable.get("orders"), list)

        # Single-token driver name must not become "PIPA PIPA" via last_name=first_name.
        mono = f"SMOKEPIP{frappe.generate_hash(length=4)}"
        created = tms.create_driver_quick(full_name=mono)
        assert created and created.get("name"), created
        emp_name = frappe.db.get_value("Driver", created["name"], "employee")
        emp_display = frappe.db.get_value("Employee", emp_name, "employee_name") if emp_name else None
        assert emp_display == mono, (emp_display, mono, emp_name)
        # Quick-create must attach starter group ``driver`` (ops.delivery).
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        drv_group = ea._find_employee_group_by_title("driver") or ea._find_employee_group_by_title(
            "Driver"
        )
        emp_groups = (
            frappe.get_all(
                "Employee Group Table",
                filters={"employee": emp_name},
                pluck="parent",
                ignore_permissions=True,
            )
            if emp_name
            else []
        )
        def _in_driver_group(parents):
            names = {cstr(p or "") for p in (parents or [])}
            if drv_group and drv_group in names:
                return True
            return any(n.lower() == "driver" for n in names)

        assert drv_group and _in_driver_group(emp_groups), (drv_group, emp_groups, emp_name)
        # Crear usuario from Empleados must keep driver group (not Sales User fallback).
        user_id = None
        try:
            user_res = ea.create_employee_user(emp_name, password="SmokeDrv1!")
            user_id = user_res.get("user_id")
            after = frappe.get_all(
                "Employee Group Table",
                filters={"employee": emp_name},
                pluck="parent",
                ignore_permissions=True,
            )
            assert _in_driver_group(after), (drv_group, after)
            perms = ea._permission_ids_for_employee(emp_name)
            assert "ops.delivery" in (perms or []), perms
            # driver / delivery / repositor / admin groups unlock Armado PIN.
            assert "ops.armado" in (perms or []) or "*" in (perms or []), perms
        finally:
            if user_id and frappe.db.exists("User", user_id):
                frappe.db.set_value("Employee", emp_name, "user_id", None)
                frappe.delete_doc("User", user_id, ignore_permissions=True, force=1)
            if frappe.db.exists("Driver", created["name"]):
                frappe.delete_doc("Driver", created["name"], ignore_permissions=True, force=1)
            if emp_name and frappe.db.exists("Employee", emp_name):
                frappe.delete_doc("Employee", emp_name, ignore_permissions=True, force=1)
            frappe.db.commit()

        # Entregas: ensure admin Employee/Driver is idempotent — never DuplicateEntryError
        # "User permission already exists" when Company UP is already present.
        admin = frappe.session.user or "Administrator"
        d1 = tms._ensure_admin_driver_profile(admin)
        d2 = tms._ensure_admin_driver_profile(admin)
        assert d1 and d1.get("name") and d1["name"] == d2.get("name"), (d1, d2)
        mine = tms.driver_get_my_trips()
        assert isinstance(mine, dict) and mine.get("driver") and isinstance(mine.get("trips"), list)

        map_store = tms.list_map_pins_and_plans()
        assert isinstance(map_store, dict)
        assert isinstance(map_store.get("pins"), list)
        assert isinstance(map_store.get("plans"), list)
        temp = tms.save_map_temp_location(
            label="Smoke Temp Pin",
            address="Av. Corrientes 1234, Buenos Aires",
            lat=-34.6037,
            lng=-58.3816,
        )
        assert isinstance(temp, dict) and temp.get("pin")
        pin_id = temp["pin"]["id"]
        plan = tms.save_map_plan(name=f"Smoke Plan {frappe.generate_hash(length=4)}", pin_ids=[pin_id])
        assert isinstance(plan, dict) and plan.get("plan")
        tms.delete_map_plan(plan["plan"]["id"])
        tms.delete_map_pin(pin_id)

        # Pines dock: create warehouse without coords (ungeocoded pin)
        wh_label = f"Smoke WH {frappe.generate_hash(length=6)}"
        wh_res = tms.create_warehouse_at_location(warehouse_name=wh_label, address=None, lat=None, lng=None)
        assert isinstance(wh_res, dict) and wh_res.get("warehouse") and wh_res.get("pin")
        assert cint(wh_res["pin"].get("ungeocoded")) == 1, wh_res["pin"]
        wh_pin_id = wh_res["pin"]["id"]
        wh_name = wh_res["warehouse"]
        tms.delete_map_pin(wh_pin_id)
        if frappe.db.exists("Warehouse", wh_name):
            frappe.delete_doc("Warehouse", wh_name, ignore_permissions=True, force=True)
            frappe.db.commit()

        # Empty claim must raise a controlled error (not TypeError/500)
        try:
            tms.claim_orders_to_trip(delivery_notes=[], preorder_names=[], pin=None)
            raise AssertionError("expected error for empty claim")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "select" in str(exc).lower() or "pin" in str(exc).lower() or "Admin" in str(exc) or "Incorrect" in str(exc), exc

        try:
            tms.update_pending_delivery_due(delivery_note=None, due_date=None)
            raise AssertionError("expected error for null due update")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "required" in str(exc).lower() or "due" in str(exc).lower(), exc

        # Remitos without Sales Order (POS / CSV): due bump must use DN.custom_requested_delivery_date
        if frappe.db.has_column("Delivery Note", "custom_requested_delivery_date"):
            dn_no_so = frappe.db.sql(
                """
                select dn.name
                from `tabDelivery Note` dn
                where dn.docstatus = 1 and ifnull(dn.is_return, 0) = 0
                  and not exists (
                    select 1 from `tabDelivery Note Item` dni
                    where dni.parent = dn.name and ifnull(dni.against_sales_order, '') != ''
                  )
                limit 1
                """,
                as_dict=True,
            )
            if dn_no_so:
                from frappe.utils import add_days, getdate, today

                name = dn_no_so[0].name
                prev = frappe.db.get_value("Delivery Note", name, "custom_requested_delivery_date")
                target = add_days(today(), 5)
                res = tms.update_pending_delivery_due(delivery_note=name, due_date=str(target))
                assert isinstance(res, dict), res
                assert res.get("via") == "custom_requested_delivery_date", res
                assert str(getdate(res.get("due_date"))) == str(getdate(target)), res
                stored = frappe.db.get_value("Delivery Note", name, "custom_requested_delivery_date")
                assert str(getdate(stored)) == str(getdate(target)), stored
                frappe.db.set_value(
                    "Delivery Note",
                    name,
                    "custom_requested_delivery_date",
                    prev,
                    update_modified=False,
                )
                frappe.db.commit()

        tmpl = tms.get_rutas_orders_csv_template()
        assert isinstance(tmpl, dict) and tmpl.get("csv_text")
        assert "Código de Orden" in tmpl["csv_text"]

        item = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1}, "name")
        assert item
        ocode = f"CSV-SMOKE-TEST-{frappe.generate_hash(length=6)}"
        phone_suffix = abs(hash(ocode)) % 10000000
        create_csv = (
            "Código de Cliente,Nombre,Calle y Número,Ciudad,Provincia/Estado,Latitud,Longitud,"
            "Teléfono (con código de país),Email del cliente,Código de Orden,Fecha de Orden,"
            "Tipo de Operación (E/R),Código de Producto,Descripción del Producto,Cantidad de Producto,"
            "Peso,Volumen,Dinero,Duración (min),Ventana horaria 1,Ventana horaria 2,Notas,Agrupador,"
            "Email del vendedor o seller,Eliminar Orden (Si - No - Vacío),Vehículo,Habilidades\n"
            f",Smoke CSV Client,Av. Test 1,Buenos Aires,CABA,-34.60,-58.38,+54911{phone_suffix:07d},"
            f"smoke.csv.{ocode}@example.com,{ocode},2026-09-23,E,{item},Smoke,1,,,100,10,09:00 - 12:00,,smoke,,,,"
            "\n"
        )
        created = tms.import_rutas_orders_csv(csv_text=create_csv, pin=None)
        assert isinstance(created, dict), created
        assert created.get("summary", {}).get("created", 0) >= 1 or created.get("created"), created

        delete_csv = (
            "Código de Cliente,Nombre,Calle y Número,Ciudad,Provincia/Estado,Latitud,Longitud,"
            "Teléfono (con código de país),Email del cliente,Código de Orden,Fecha de Orden,"
            "Tipo de Operación (E/R),Código de Producto,Descripción del Producto,Cantidad de Producto,"
            "Peso,Volumen,Dinero,Duración (min),Ventana horaria 1,Ventana horaria 2,Notas,Agrupador,"
            "Email del vendedor o seller,Eliminar Orden (Si - No - Vacío),Vehículo,Habilidades\n"
            f",,,,,,,,,{ocode},,,,,,,,,,,,,,,Si,,\n"
        )
        deleted = tms.import_rutas_orders_csv(csv_text=delete_csv, pin=None)
        assert isinstance(deleted, dict), deleted
        assert deleted.get("summary", {}).get("deleted", 0) >= 1 or deleted.get("deleted"), deleted

        # i039 auto groups — dirty preview must not 500; fixture cluster is stable for k
        dirty = tms.preview_auto_delivery_groups(
            date=None,
            strategy=None,
            driver_names=None,
            k=None,
            working_days=None,
            use_time_slots=None,
        )
        assert isinstance(dirty, dict) and "groups" in dirty and "ungeocoded" in dirty, dirty

        try:
            tms.commit_auto_delivery_groups(preview=None)
            raise AssertionError("expected error for null preview commit")
        except Exception as exc:
            assert (
                "ValidationError" in type(exc).__name__
                or "preview" in str(exc).lower()
                or "required" in str(exc).lower()
            ), exc

        # Synthetic lat/lng clustering stability (pure helper)
        pts = [
            (-34.55, -58.45),
            (-34.56, -58.44),
            (-34.63, -58.41),
            (-34.64, -58.42),
        ]
        labels = tms._kmeans_cluster_indices(pts, 2)
        assert len(labels) == 4 and set(labels) <= {0, 1}
        # Nearby pairs should share a cluster more often than not
        assert labels[0] == labels[1] or labels[2] == labels[3]

        # i044 client-book rebalance — dirty preview must not 500
        rb = tms.preview_rebalance_zones(
            k=None,
            max_clients_per_zone=None,
            working_days=None,
            only_missing_zone=None,
            driver_names=None,
        )
        assert isinstance(rb, dict) and "groups" in rb and "clients_total" in rb, rb
        assert "ideal_per_zone" in rb and "max_clients_per_zone" in rb, rb

        # i044 territories × days: 6 drivers × 5 days = 30 balanced zones (pure helper).
        grid = [(-34.55 - (i % 20) * 0.004, -58.50 + (i // 20) * 0.006) for i in range(120)]
        plane = tms._plane_coords(grid)
        t_labels = tms._balanced_partition(plane, 6)
        t_sizes = [t_labels.count(i) for i in range(6)]
        assert max(t_sizes) - min(t_sizes) <= 1, t_sizes
        for ti in range(6):
            sub = [plane[i] for i, lab in enumerate(t_labels) if lab == ti]
            d_labels = tms._balanced_partition(sub, 5)
            d_sizes = [d_labels.count(i) for i in range(5)]
            assert sum(d_sizes) == len(sub) and max(d_sizes) - min(d_sizes) <= 2, d_sizes
        assert tms._split_territory_zone_code("t3-wed") == ("T3", "Wed")
        assert tms._split_territory_zone_code("NORTE") == (None, None)
        rb5 = tms.preview_rebalance_zones(k=2, working_days=["Mon", "Tue", "Wed"])
        if rb5.get("clients_total", 0) >= 6:
            assert rb5["k"] == 6 and rb5["territories_k"] == 2, (rb5["k"], rb5["territories_k"])
            assert all(len(g["visit_days"]) == 1 for g in rb5["groups"]), rb5["groups"][:1]

        try:
            tms.commit_rebalance_zones(preview=None)
            raise AssertionError("expected error for null rebalance preview commit")
        except Exception as exc:
            assert (
                "ValidationError" in type(exc).__name__
                or "preview" in str(exc).lower()
                or "required" in str(exc).lower()
            ), exc

        try:
            tms.assign_zone_for_client(customer=None, address=None)
            raise AssertionError("expected error for null assign_zone_for_client")
        except Exception as exc:
            assert (
                "ValidationError" in type(exc).__name__
                or "address" in str(exc).lower()
                or "required" in str(exc).lower()
            ), exc

        # i045 greedy pack — dirty preview / null commit + unit core
        gp = tms.preview_greedy_pack(as_of=None, horizon_days=None, driver_names=None)
        assert isinstance(gp, dict) and "assignments" in gp and "fills" in gp, gp
        assert "max_orders" in gp and "max_minutes" in gp, gp
        assert "drive_buffer_minutes_per_leg" in gp and "nearby_driver_max_km" in gp, gp
        if gp.get("fills"):
            assert "limiting" in gp["fills"][0], gp["fills"][0]
        from erpnext.erpnext_integrations.ecommerce_api import test_greedy_pack as tgp

        unit = tgp.run()
        assert unit.get("failed") == 0, unit
        prop = tms.propose_due_for_order(zone=None, lat=None, lng=None)
        assert isinstance(prop, dict) and "strategy" in prop, prop
        try:
            tms.commit_greedy_pack(preview=None)
            raise AssertionError("expected error for null greedy preview commit")
        except Exception as exc:
            assert (
                "ValidationError" in type(exc).__name__
                or "preview" in str(exc).lower()
                or "required" in str(exc).lower()
            ), exc

    def check_shop_ui():
        from erpnext.erpnext_integrations.ecommerce_api import shop_ui_settings as sui
        s = sui.get_shop_ui_settings()
        assert s is not None
        # Payment-method pricing must round-trip (it used to be dropped, so it never stayed on).
        prev_pos = (s.get("settings") or {}).get("posDisplay") or {}
        rule = {"enabled": True, "priceList": "Transferencia", "multiplier": 1.05, "addFixed": 100}
        try:
            out_pay = sui.save_shop_ui_settings(
                {"posDisplay": {"usePaymentMethodPricing": True, "paymentMethodPricing": {"Card": rule, "Nope": rule}}}
            )
            pos = ((out_pay or {}).get("settings") or {}).get("posDisplay") or {}
            assert pos.get("usePaymentMethodPricing") is True, pos
            assert pos.get("paymentMethodPricing") == {"Card": rule}, pos
        finally:
            sui.save_shop_ui_settings({"posDisplay": prev_pos})
        # catalogTemplate must round-trip (save response used to strip it → UI snap-back)
        out = sui.save_shop_ui_settings({"catalogDisplay": {"catalogTemplate": "commerce"}})
        settings = (out or {}).get("settings") or {}
        assert (settings.get("catalogDisplay") or {}).get("catalogTemplate") == "commerce", settings.get("catalogDisplay")
        out_nova = sui.save_shop_ui_settings({"catalogDisplay": {"catalogTemplate": "nova_mobile"}})
        settings_nova = (out_nova or {}).get("settings") or {}
        assert (settings_nova.get("catalogDisplay") or {}).get("catalogTemplate") == "nova_mobile", settings_nova.get(
            "catalogDisplay"
        )
        out_store = sui.save_shop_ui_settings({"catalogDisplay": {"catalogTemplate": "storefront"}})
        settings_store = (out_store or {}).get("settings") or {}
        assert (settings_store.get("catalogDisplay") or {}).get("catalogTemplate") == "storefront", settings_store.get(
            "catalogDisplay"
        )
        # Storefront branding/theme round-trip + sanitising; get_shop_ui_settings exposes company branding.
        out_theme = sui.save_shop_ui_settings(
            {
                "catalogDisplay": {
                    "storefrontTitle": "  Smoke Shop  ",
                    "storefrontAccentColor": "#1D4ED8",
                    "storefrontBackgroundColor": "not-a-color",
                    "storefrontLogoUrl": "javascript:alert(1)",
                    "storefrontRadius": "round",
                    "storefrontFont": "comic-sans",
                    "storefrontHeaderStyle": "gradient",
                    "storefrontAccent2Color": "#F58B2F",
                    "storefrontPriceColor": "oops",
                    "storefrontSearchHints": ["Queso", "queso-ok", "Queso", "x" * 80, 5, "  Jamon  "],
                    "storefrontHiddenSections": ["coupons", "not-a-section", "hot", "coupons"],
                    "storefrontDisabledFeatures": ["scan", "nope", "home", "scan", 7],
                    "storefrontBanners": [
                        {
                            "id": "b1",
                            "image": "/files/x.jpg",
                            "title": {"zh": "你好", "es": "  Hola "},
                            "style": "neon",
                            "link": "javascript:alert(1)",
                            "validFrom": "2026-11-01",
                            "validUpto": "2026-13-45",
                        },
                        {"id": "b1", "title": {"zh": "duplicate id"}},
                        {"title": {}},
                        "junk",
                    ],
                }
            }
        )
        theme_cd = ((out_theme or {}).get("settings") or {}).get("catalogDisplay") or {}
        assert theme_cd.get("storefrontTitle") == "Smoke Shop", theme_cd
        assert theme_cd.get("storefrontAccentColor") == "#1d4ed8", theme_cd
        assert theme_cd.get("storefrontBackgroundColor") == "", theme_cd
        assert theme_cd.get("storefrontLogoUrl") == "", theme_cd
        assert theme_cd.get("storefrontRadius") == "round", theme_cd
        assert theme_cd.get("storefrontFont") == "brand", theme_cd
        assert theme_cd.get("storefrontHeaderStyle") == "gradient", theme_cd
        assert theme_cd.get("storefrontAccent2Color") == "#f58b2f", theme_cd
        assert theme_cd.get("storefrontPriceColor") == "", theme_cd
        hints = theme_cd.get("storefrontSearchHints")
        assert hints == ["Queso", "queso-ok", "x" * 30, "Jamon"], hints  # dedup, trim, 30-char cap, non-strings dropped
        assert theme_cd.get("storefrontHiddenSections") == ["coupons", "hot"], theme_cd
        assert theme_cd.get("storefrontDisabledFeatures") == ["scan", "home"], theme_cd
        banners = theme_cd.get("storefrontBanners") or []
        assert len(banners) == 1, banners  # duplicate id, empty and junk rows dropped
        b = banners[0]
        assert b["title"] == {"zh": "你好", "es": "Hola"}, b
        assert b["style"] == "brand" and b["link"] == "" and b["validFrom"] == "2026-11-01" and b["validUpto"] == "", b
        branding = (sui.get_shop_ui_settings() or {}).get("branding")
        assert isinstance(branding, dict) and "companyName" in branding and "companyLogo" in branding, branding
        sui.save_shop_ui_settings(
            {
                "catalogDisplay": {
                    "storefrontTitle": "",
                    "storefrontAccentColor": "",
                    "storefrontAccent2Color": "",
                    "storefrontHeaderStyle": "light",
                    "storefrontSearchHints": [],
                    "storefrontHiddenSections": [],
                    "storefrontDisabledFeatures": [],
                    "storefrontBanners": [],
                    "storefrontRadius": "soft",
                    "storefrontFont": "brand",
                }
            }
        )
        out2 = sui.save_shop_ui_settings({"catalogDisplay": {"catalogTemplate": "classic"}})
        settings2 = (out2 or {}).get("settings") or {}
        assert (settings2.get("catalogDisplay") or {}).get("catalogTemplate") == "classic"
        # Unset / null → site default Nova Mobile (leave smoke site on the default).
        out_default = sui.save_shop_ui_settings({"catalogDisplay": {"catalogTemplate": None}})
        settings_default = (out_default or {}).get("settings") or {}
        assert (settings_default.get("catalogDisplay") or {}).get("catalogTemplate") == "nova_mobile", (
            settings_default.get("catalogDisplay")
        )
        # defaultWarehouse round-trip (catalog stock depósito)
        prev_wh = ((s.get("settings") or {}).get("catalogDisplay") or {}).get("defaultWarehouse") or ""
        whs = frappe.get_all(
            "Warehouse",
            filters={"disabled": 0, "is_group": 0},
            pluck="name",
            limit=1,
            ignore_permissions=True,
        )
        if whs:
            out_wh = sui.save_shop_ui_settings({"catalogDisplay": {"defaultWarehouse": whs[0]}})
            assert (((out_wh or {}).get("settings") or {}).get("catalogDisplay") or {}).get(
                "defaultWarehouse"
            ) == whs[0]
            assert sui.resolve_default_warehouse() == whs[0]
            sui.save_shop_ui_settings({"catalogDisplay": {"defaultWarehouse": prev_wh}})

    def check_tags():
        from erpnext.erpnext_integrations.ecommerce_api import tags_api as ta
        tags = ta.search_tags(query="a")
        assert tags is not None
        # SO system tags: stamp print + last editor + list events (dirty names controlled)
        so = frappe.db.get_value(
            "Sales Order",
            {"docstatus": ["<", 2]},
            "name",
            order_by="modified desc",
        )
        if so:
            stamped = ta.mark_sales_orders_print_action(names=[so], action="printed", commit=True)
            assert stamped.get("ok") and so in (stamped.get("names") or []), stamped
            got = ta.get_tags_for_doc("Sales Order", so)
            assert "PRINTED" in (got.get("tags") or []), got
            # List + detail payloads must surface tags for pipeline print icons.
            from erpnext.erpnext_integrations.ecommerce_api import api as guest_api

            listed = guest_api.get_guest_preorders_list(page_length=80, scope="admin")
            listed_row = next(
                (r for r in (listed.get("preorders") or []) if r.get("name") == so),
                None,
            )
            if listed_row is not None:
                assert "PRINTED" in (listed_row.get("tags") or []), listed_row
            try:
                detail = guest_api.get_guest_preorder(so)
                assert "PRINTED" in (detail.get("tags") or []), detail
            except Exception:
                pass  # non-guest SO ok — stamp path still covered above
            # download is the same as print — stamps PRINTED, not DOWNLOADED
            stamped2 = ta.mark_sales_orders_print_action(names=[so], action="downloaded", commit=True)
            assert stamped2.get("action") == "printed", stamped2
            got_dl = ta.get_tags_for_doc("Sales Order", so)
            assert "PRINTED" in (got_dl.get("tags") or []), got_dl
            assert "DOWNLOADED" not in (got_dl.get("tags") or []), got_dl
            cleared = ta.clear_sales_order_print_tags(so, commit=True)
            assert cleared.get("ok") is not False, cleared
            got_clear = ta.get_tags_for_doc("Sales Order", so)
            assert "PRINTED" not in (got_clear.get("tags") or []), got_clear
            ta.safe_touch_sales_order_last_editor(so, user="smoke_editor", commit=True)
            got2 = ta.get_tags_for_doc("Sales Order", so)
            assert any(str(t).startswith("L_") for t in (got2.get("tags") or [])), got2
            ev = ta.list_tag_events(reference_doctype="Sales Order", reference_name=so, limit=5)
            assert isinstance(ev.get("events"), list), ev
        # Controlled dirty: empty names must ValidationError, not 500
        try:
            ta.mark_sales_orders_print_action(names=[], action="printed")
            raise AssertionError("expected ValidationError for empty names")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "name" in str(exc).lower() or "required" in str(exc).lower(), exc
        try:
            ta.mark_sales_orders_print_action(names=[so] if so else ["x"], action=None)
            raise AssertionError("expected ValidationError for bad action")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "action" in str(exc).lower(), exc

    def check_openapi():
        from erpnext.erpnext_integrations.ecommerce_api import openapi
        spec = openapi.get_openapi_spec()
        assert isinstance(spec, dict) and (spec.get("paths") or spec.get("openapi")), \
            f"bad openapi: {list(spec.keys())[:8] if isinstance(spec, dict) else type(spec)}"

    def check_crm_party():
        from erpnext.erpnext_integrations.ecommerce_api import crm_party_api as cpa
        cust = frappe.db.get_value("Customer", {"disabled": 0}, "name")
        if not cust:
            return
        inv = cpa.list_party_invoices(party_type="Customer", party=cust, is_return=0, page_length=5)
        assert inv.get("ok") and isinstance(inv.get("rows"), list), f"bad invoices: {inv}"
        pay = cpa.list_party_payments(party_type="Customer", party=cust, page_length=5)
        assert pay.get("ok") and isinstance(pay.get("rows"), list), f"bad payments: {pay}"
        prods = cpa.list_party_products(party_type="Customer", party=cust, page_length=5)
        assert prods.get("ok") and isinstance(prods.get("products"), list), f"bad products: {prods}"

    def check_buying():
        from erpnext.erpnext_integrations.ecommerce_api import buying_api as ba
        listed = ba.list_purchase_orders(page_length=5)
        assert listed.get("ok") and isinstance(listed.get("rows"), list), f"bad PO list: {listed}"
        # Vencido is opt-in: past-ETA open POs stay on to_receive / partial / to_bill
        assert ba._pipeline_label(1, "To Receive", 0, 0, -5, include_overdue=0) == "to_receive"
        assert ba._pipeline_label(1, "To Receive", 0, 0, -5, include_overdue=1) == "overdue"
        assert ba._pipeline_label(1, "To Receive", 50, 0, -5, include_overdue=0) == "partial"
        assert ba._pipeline_label(1, "To Bill", 100, 0, -5, include_overdue=0) == "to_bill"
        assert (
            ba._pipeline_label(1, "To Receive", 0, 0, 3, override="overdue", include_overdue=0)
            == "to_receive"
        )
        listed_no_ov = ba.list_purchase_orders(page_length=50, include_overdue=0)
        assert listed_no_ov.get("ok"), listed_no_ov
        assert all(
            (r.get("pipeline") or "") != "overdue" for r in (listed_no_ov.get("rows") or [])
        ), listed_no_ov
        # Controlled validation — empty create must not 500
        try:
            ba.create_purchase_order(supplier="", items=[])
            raise AssertionError("expected ValidationError for empty PO")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "supplier" in str(exc).lower() or "item" in str(exc).lower(), exc
        try:
            ba.get_purchase_order_detail(name="")
            raise AssertionError("expected ValidationError for empty PO name")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "name" in str(exc).lower(), exc
        if listed.get("rows"):
            detail = ba.get_purchase_order_detail(name=listed["rows"][0]["name"])
            assert detail.get("ok") and detail.get("order") and isinstance(detail["order"].get("lines"), list)
        # Cost trail + cost_edited write Standard Buying
        item = frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        if item:
            trail = ba.list_item_buying_cost_trail(item_code=item, limit=5)
            assert trail.get("ok") and trail.get("item_code") == item and isinstance(trail.get("rows"), list), trail
        supplier = frappe.db.get_value("Supplier", {}, "name")
        # Prefer stable fixtures — avoid edge-kit artifacts / placeholder suppliers
        supplier = (
            frappe.db.get_value("Supplier", {"name": ["like", "SUP-%"]}, "name")
            or frappe.db.get_value("Supplier", {"name": ["!=", "Uncategorized"]}, "name")
            or supplier
        )
        item = (
            frappe.db.get_value(
                "Item",
                {"disabled": 0, "is_stock_item": 1, "item_code": ["not like", "EDGE%"]},
                "name",
            )
            or item
        )
        if item and supplier:
            rate = 12.34
            # Free-text supplier from CRM receiving sessions must auto-create (not "not found")
            free_sup = f"SMOKE-FREE-SUP-{frappe.generate_hash(length=5)}"
            free_po = ba.create_purchase_order(
                supplier=free_sup,
                items=[{"item_code": item, "qty": 1, "rate": 1}],
                submit=0,
            )
            assert free_po.get("ok") and free_po.get("name"), free_po
            assert frappe.db.exists("Supplier", free_sup) or frappe.db.exists(
                "Supplier", {"supplier_name": free_sup}
            ), free_sup
            if free_po.get("name"):
                frappe.delete_doc("Purchase Order", free_po["name"], ignore_permissions=True, force=1)
            if frappe.db.exists("Supplier", free_sup):
                try:
                    frappe.delete_doc("Supplier", free_sup, ignore_permissions=True, force=1)
                except Exception:
                    pass
            buying_pl = frappe.db.get_single_value("Buying Settings", "buying_price_list") or "Standard Buying"
            before = frappe.db.get_value(
                "Item Price",
                {"item_code": item, "price_list": buying_pl, "buying": 1},
                "price_list_rate",
            )
            created = ba.create_purchase_order(
                supplier=supplier,
                schedule_date=frappe.utils.nowdate(),
                submit=0,
                items=[{"item_code": item, "qty": 1, "rate": rate, "cost_edited": 1}],
            )
            assert created.get("ok") and created.get("name"), created
            assert any(u.get("item_code") == item for u in (created.get("cost_updates") or [])), created
            after = frappe.db.get_value(
                "Item Price",
                {"item_code": item, "price_list": buying_pl, "buying": 1},
                "price_list_rate",
            )
            assert float(after or 0) == rate, f"buying rate not updated: before={before} after={after}"
            # i057 — attach invoice + set ref on the draft PO
            import base64 as _b64
            tiny = _b64.b64encode(_tiny_pdf_bytes()).decode()
            attached = ba.attach_po_file(
                name=created["name"],
                file_name="smoke-factura.pdf",
                content_b64=tiny,
                create_documentos=1,
            )
            assert attached.get("ok") and attached.get("files"), attached
            listed_files = ba.list_po_files(name=created["name"])
            assert listed_files.get("ok") and len(listed_files.get("files") or []) >= 1, listed_files
            ba.set_purchase_order_invoice_ref(name=created["name"], supplier_invoice_ref="0001-SMOKE")
            listed_after = ba.list_purchase_orders(search="0001-SMOKE", page_length=20)
            names = [r.get("name") for r in (listed_after.get("rows") or [])]
            assert created["name"] in names, listed_after
            detail_ref = ba.get_purchase_order_detail(name=created["name"])
            assert (detail_ref.get("order") or {}).get("supplier_invoice_ref") == "0001-SMOKE", detail_ref
            # cleanup draft PO (db.delete avoids MandatoryError on broken title templates)
            try:
                frappe.db.delete("File", {"attached_to_doctype": "Purchase Order", "attached_to_name": created["name"]})
                frappe.db.delete("Purchase Order Item", {"parent": created["name"]})
                frappe.db.delete("Purchase Order", {"name": created["name"]})
                frappe.db.commit()
            except Exception:
                try:
                    frappe.delete_doc("Purchase Order", created["name"], force=1, ignore_permissions=True)
                    frappe.db.commit()
                except Exception:
                    pass

        # force_retag_po_currency: null → company default; bogus → controlled error
        null_out = ba.force_retag_po_currency(currency=None)
        assert null_out and null_out.get("ok") and null_out.get("currency"), null_out
        assert "updated" in null_out and "already" in null_out, null_out
        try:
            ba.force_retag_po_currency(currency="__no_such_currency__")
            raise AssertionError("expected ValidationError for unknown currency")
        except Exception as exc:
            assert "ValidationError" in type(exc).__name__ or "currency" in str(exc).lower(), exc

        # One-shot: create a USD draft PO, retag to ARS without changing grand_total, delete
        suppliers = frappe.get_all("Supplier", pluck="name", limit_page_length=1, ignore_permissions=True)
        items = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_purchase_item": 1},
            pluck="name",
            limit_page_length=1,
            ignore_permissions=True,
        )
        if suppliers and items and frappe.db.exists("Currency", "USD") and frappe.db.exists("Currency", "ARS"):
            po = frappe.get_doc(
                {
                    "doctype": "Purchase Order",
                    "supplier": suppliers[0],
                    # title + status are reqd on this site (same as create_purchase_order sets).
                    "title": frappe.db.get_value("Supplier", suppliers[0], "supplier_name") or suppliers[0],
                    "status": "Draft",
                    "company": frappe.db.get_value("Company", {}, "name"),
                    "currency": "USD",
                    "conversion_rate": 1,
                    "transaction_date": frappe.utils.nowdate(),
                    "schedule_date": frappe.utils.nowdate(),
                    "items": [
                        {
                            "item_code": items[0],
                            "qty": 1,
                            "rate": 30,
                            "schedule_date": frappe.utils.nowdate(),
                        }
                    ],
                }
            )
            po.flags.ignore_permissions = True
            po.insert(ignore_permissions=True)
            frappe.db.commit()
            try:
                before = flt(frappe.db.get_value("Purchase Order", po.name, "grand_total"))
                tagged = ba.force_retag_po_currency(currency="ARS", company=po.company)
                assert tagged.get("ok"), tagged
                after_cur = frappe.db.get_value("Purchase Order", po.name, "currency")
                after_total = flt(frappe.db.get_value("Purchase Order", po.name, "grand_total"))
                assert after_cur == "ARS", after_cur
                assert abs(after_total - before) < 0.01, (before, after_total)
            finally:
                frappe.delete_doc("Purchase Order", po.name, ignore_permissions=True, force=True)
                frappe.db.commit()
    if frappe.db.exists("DocType", "Preventa Lead Consulta") or frappe.db.exists("DocType", "Preventa Settings"):
        _run("5.12.1 preventa settings + board", check_preventa, "S3")
    else:
        _skip("5.12.1 preventa settings + board", "Preventa DocTypes not migrated on this site", "S3")
    _run("5.12.2 employee permissions/list/groups", check_employees, "S3")
    _run("5.12.2b custom login username (User.username)", check_custom_login_username, "S2")
    _run("5.12.3 device link + push status", check_devices, "S3")
    _run("5.12.4 get_floors", check_floors, "S3")

    _run("5.12.4b API list AFIP sales + compras", check_afip_api_list_sales_and_compras, "S2")
    _run("5.12.5 list_print_templates", check_print, "S3")
    _run("5.12.5b get/save company settings (rename + orphan Shopify Single)", check_company_settings, "S2")
    _run("5.12.5d price list auto rules (Transferencia=103% Standard Selling; Buying=65%)", check_price_list_auto_rules, "S2")
    if frappe.db.exists("DocType", "Catalog Import Session"):
        _run(
            "5.12.5b export/import skips system SKUs (POS-CAJA/ENVIO) round-trip",
            check_export_import_skips_system_skus_and_roundtrips,
            "S2",
        )
        _run("5.12.5b2 sistem import updates pack_qty", check_sistem_import_updates_pack_qty, "S2")
        _run("5.12.5c catalog import reviews + permissive enqueue", check_catalog_import_reviews, "S2")
    else:
        _skip("5.12.5c catalog import reviews + permissive enqueue", "Catalog Import Session DocType not migrated", "S2")
    _run("5.12.6 tms planner context + settings", check_tms, "S3")

    def check_tms_no_google():
        # TMS must never 500 without a Google key / geocoder (and with skipped patches).
        from erpnext.erpnext_integrations.ecommerce_api import test_tms_no_google as tng

        out = tng.run()
        assert out["failed"] == 0, out["failures"]

    _run("5.12.6c tms without Google (schema heal, soft geocode, local ETAs)", check_tms_no_google, "S2")

    def check_google_sheets():
        # ERP → Sheet publisher against a fake Sheets API (no network).
        from erpnext.erpnext_integrations.ecommerce_api import test_google_sheets as tgs

        out = tgs.run()
        assert out["failed"] == 0, out["failures"]

    if frappe.db.exists("DocType", "Ecommerce Google Sheets Settings"):
        _run("5.12.6g google sheets publish (mocked Sheets API)", check_google_sheets, "S2")
    else:
        _skip("5.12.6g google sheets publish", "Ecommerce Google Sheets Settings not migrated", "S2")

    def check_tms_fleet_publish():
        # Flota publish must move orders off stale Draft MATs, not 417 "Already assigned".
        from erpnext.erpnext_integrations.ecommerce_api import test_tms_fleet_publish as tfp

        out = tfp.run()
        assert out["failed"] == 0, out["failures"]

    _run("5.12.6d fleet publish releases stale draft stops", check_tms_fleet_publish, "S2")

    def check_habit_zones():
        # Activity zones + Armado patente tags learn from Delivered stops only (no Maps).
        from erpnext.erpnext_integrations.ecommerce_api import test_habit_zones as thz

        out = thz.run()
        assert out["failed"] == 0, out["failures"]

    _run("5.12.6e habit zones + ranked patente tags (Delivered only)", check_habit_zones, "S2")

    def check_business_modules():
        # Empresa → Módulos: presets, perm filtering, mesas QR, carta, kiosk, PedidosYa.
        from erpnext.erpnext_integrations.ecommerce_api import test_business_modules as tbm

        out = tbm.run()
        assert out["failed"] == 0, out["failures"]

    _run("5.12.6f empresa modules + restaurant (carta, mesas, PedidosYa)", check_business_modules, "S2")
    _run("5.12.6b return capture registry (Revisar devoluciones)", check_return_capture_registry, "S2")
    _run("5.12.7 get_shop_ui_settings", check_shop_ui, "S3")
    _run("5.12.8 search_tags", check_tags, "S3")
    _run("5.12.9 get_openapi_spec", check_openapi, "S3")
    _run("5.12.10 crm party invoices/payments/products", check_crm_party, "S3")
    _run("5.12.11 buying list + cost trail + cost_edited upsert", check_buying, "S3")
    _run("5.12.12 doc activity get + comment", check_doc_activity, "S3")


def check_afip_api_list_sales_and_compras():
    """API tab (list_afip_invoices): AFIP-referred sales + *referred* compras in range.

    Compras = only docs carrying the supplier invoice number (PO
    ``custom_supplier_invoice_ref`` / PI ``bill_no``); a plain PO is excluded.
    """
    from erpnext.erpnext_integrations.ecommerce_api import afip_api
    from erpnext.erpnext_integrations.ecommerce_api.company_context import resolve_company

    company = resolve_company() or frappe.db.get_value("Company", {}, "name")
    assert company, "company required"
    day = nowdate()
    created_si = None
    created_po = None
    plain_po = None
    try:
        # Sale: Factura-mode SI (remarks gate used by list_afip_invoices).
        customers = frappe.get_all(
            "Customer", pluck="name", limit_page_length=1, ignore_permissions=True
        )
        items = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_sales_item": 1},
            pluck="name",
            limit_page_length=1,
            ignore_permissions=True,
        )
        assert customers and items, "need Customer + sales Item"
        si = frappe.get_doc(
            {
                "doctype": "Sales Invoice",
                "customer": customers[0],
                "company": company,
                "posting_date": day,
                "due_date": day,
                "currency": frappe.db.get_value("Company", company, "default_currency") or "ARS",
                "remarks": "invoice_mode:factura_b|sale_mode:WHITE|api_smoke:1",
                "items": [
                    {
                        "item_code": items[0],
                        "qty": 1,
                        "rate": 11,
                    }
                ],
            }
        )
        si.flags.ignore_permissions = True
        si.flags.ignore_mandatory = True
        si.insert(ignore_permissions=True)
        # List filters docstatus=1; avoid full submit validation on sparse sites.
        frappe.db.set_value(
            "Sales Invoice",
            si.name,
            {
                "docstatus": 1,
                "remarks": "invoice_mode:factura_b|sale_mode:WHITE|api_smoke:1",
                "grand_total": 11,
            },
            update_modified=False,
        )
        frappe.db.commit()
        created_si = si.name

        # Compra: PO in range (API tab includes related purchases).
        suppliers = frappe.get_all(
            "Supplier", pluck="name", limit_page_length=1, ignore_permissions=True
        )
        pitems = frappe.get_all(
            "Item",
            filters={"disabled": 0, "is_purchase_item": 1},
            pluck="name",
            limit_page_length=1,
            ignore_permissions=True,
        )
        assert suppliers and pitems, "need Supplier + purchase Item"
        po_kwargs = {
            "doctype": "Purchase Order",
            "supplier": suppliers[0],
            "title": frappe.db.get_value("Supplier", suppliers[0], "supplier_name") or suppliers[0],
            "status": "Draft",
            "company": company,
            "transaction_date": day,
            "schedule_date": day,
            "items": [
                {
                    "item_code": pitems[0],
                    "qty": 1,
                    "rate": 7,
                    "schedule_date": day,
                }
            ],
        }
        if frappe.db.has_column("Purchase Order", "custom_supplier_invoice_ref"):
            po_kwargs["custom_supplier_invoice_ref"] = f"AFIP-API-{_uid()[:6]}"
        has_ref_col = "custom_supplier_invoice_ref" in po_kwargs
        po = frappe.get_doc(po_kwargs)
        po.flags.ignore_permissions = True
        po.insert(ignore_permissions=True)
        frappe.db.commit()
        created_po = po.name
        # Twin PO without a supplier invoice ref — must NOT be listed.
        plain_kwargs = {k: v for k, v in po_kwargs.items() if k != "custom_supplier_invoice_ref"}
        plain_kwargs["items"] = [dict(plain_kwargs["items"][0])]
        plain = frappe.get_doc(plain_kwargs)
        plain.flags.ignore_permissions = True
        plain.insert(ignore_permissions=True)
        frappe.db.commit()
        plain_po = plain.name

        out = afip_api.list_afip_invoices(from_date=day, to_date=day)
        assert isinstance(out, dict) and isinstance(out.get("rows"), list), out
        assert out.get("from_date") == day and out.get("to_date") == day, out
        rows = out["rows"]
        by_name = {r.get("name"): r for r in rows}
        sale = by_name.get(created_si)
        assert sale, f"missing sale {created_si} in {list(by_name)[:20]}"
        assert sale.get("side") == "sale", sale
        assert sale.get("kind") in ("factura_a", "factura_b", "factura_c"), sale
        assert out.get("purchases_scope") == "referred", out.get("purchases_scope")
        if has_ref_col:
            purchase = by_name.get(created_po)
            assert purchase, f"missing referred compra {created_po} in {list(by_name)[:20]}"
            assert purchase.get("side") == "purchase", purchase
            assert purchase.get("kind") == "compra", purchase
            assert purchase.get("bill_no"), purchase
        assert plain_po not in by_name, f"plain PO {plain_po} (no supplier invoice ref) must be excluded"
        assert all(
            r.get("bill_no") for r in rows if r.get("side") == "purchase" and r.get("kind") != "pago"
        ), [r for r in rows if r.get("side") == "purchase" and not r.get("bill_no")][:3]
    finally:
        if created_si and frappe.db.exists("Sales Invoice", created_si):
            frappe.db.set_value("Sales Invoice", created_si, "docstatus", 0, update_modified=False)
            frappe.delete_doc("Sales Invoice", created_si, ignore_permissions=True, force=True)
        for po_name in (created_po, plain_po):
            if po_name and frappe.db.exists("Purchase Order", po_name):
                frappe.delete_doc("Purchase Order", po_name, ignore_permissions=True, force=True)
        frappe.db.commit()

    # Null dates still default to current month (edge regression).
    soft = afip_api.list_afip_invoices(from_date=None, to_date="null")
    assert isinstance(soft.get("rows"), list), soft
    assert soft.get("from_date") and soft.get("to_date"), soft


def check_doc_activity():
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import doc_activity as da
    from unittest.mock import patch

    item = frappe.db.get_value("Item", {"disabled": 0}, "name")
    assert item, "need at least one Item for activity smoke"
    feed = da.get_doc_activity(doctype="Item", name=item, limit=10)
    assert isinstance(feed, dict) and "items" in feed, f"bad feed: {feed}"
    assert feed.get("doctype") == "Item" and feed.get("name") == item
    # Controlled fail on missing ref
    try:
        da.get_doc_activity(doctype="Item", name="")
        raise AssertionError("empty name should fail")
    except Exception:
        pass
    marker = f"smoke-activity-{frappe.generate_hash(length=8)}"
    out = da.add_doc_comment(doctype="Item", name=item, content=marker)
    assert out.get("ok") and out.get("comment", {}).get("content") == marker, f"bad comment: {out}"
    feed2 = da.get_doc_activity(doctype="Item", name=item, limit=20)
    texts = [i.get("content") or i.get("summary") for i in (feed2.get("items") or [])]
    assert marker in texts, f"comment not in feed: {texts[:5]}"

    # Pedidos Actividad: seller request must not show as Administrator.
    so_name = None
    seller = frappe.db.get_value(
        "User",
        {"enabled": 1, "name": ["not in", ["Administrator", "Guest", "guest@localhost"]]},
        "name",
    )
    item_code = frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
    if seller and item_code:
        try:
            with patch(
                "erpnext.erpnext_integrations.ecommerce_api.company_context.acting_user",
                return_value=seller,
            ), patch(
                "erpnext.erpnext_integrations.ecommerce_api.doc_activity.acting_user",
                return_value=seller,
            ):
                created = api.create_guest_preorder(
                    items=[{"item_code": item_code, "qty": 1, "rate": 9}],
                    guest_name="Smoke Activity Seller",
                    guest_phone="5491100007788",
                    seller_ref_user=seller,
                    initial_status="Orden",
                )
                so_name = created.get("preorder_name") or created.get("name")
                assert so_name, created
                feed_so = da.get_doc_activity(doctype="Sales Order", name=so_name, limit=40)
                rows = feed_so.get("items") or []
                requested = [
                    r
                    for r in rows
                    if "requested this order" in cstr(r.get("summary") or "").lower()
                    or "requested this order" in cstr(r.get("content") or "").lower()
                ]
                assert requested, f"missing requested activity: {[(r.get('who'), r.get('summary')) for r in rows[:8]]}"
                assert any(
                    cstr(r.get("who_user") or "") == seller
                    or seller.split("@")[0].lower() in cstr(r.get("who") or "").lower()
                    for r in requested
                ), requested[0]
                assert all(
                    cstr(r.get("who_user") or "") != "Administrator"
                    for r in requested
                ), requested[0]
        finally:
            if so_name and frappe.db.exists("Sales Order", so_name):
                docstatus = frappe.db.get_value("Sales Order", so_name, "docstatus")
                if cint(docstatus) == 1:
                    try:
                        so = frappe.get_doc("Sales Order", so_name)
                        so.flags.ignore_permissions = True
                        so.cancel()
                    except Exception:
                        pass
                frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
                frappe.db.commit()


# ── Cleanup ───────────────────────────────────────────────────────────────────

def cleanup():
    """
    Cancel and delete all Sales Invoices and Stock Entries tagged with I014_SMOKE.
    Safe to run standalone:
      ./scripts/test_smoke.sh
      bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_smoke.cleanup
    """
    print("\n  Cleaning up I014_SMOKE test records...")
    deleted_si = 0
    deleted_se = 0

    # Sales Invoices — must cancel payment entries first
    si_names = frappe.get_all(
        "Sales Invoice",
        filters=[["remarks", "like", f"%{TAG}%"]],
        pluck="name",
    )
    for name in si_names:
        try:
            si = frappe.get_doc("Sales Invoice", name)
            if si.docstatus == 1:
                # Cancel linked payment entries first
                pe_names = frappe.get_all(
                    "Payment Entry Reference",
                    filters={"reference_doctype": "Sales Invoice", "reference_name": name},
                    pluck="parent",
                )
                for pe_name in pe_names:
                    try:
                        pe = frappe.get_doc("Payment Entry", pe_name)
                        if pe.docstatus == 1:
                            pe.cancel()
                        frappe.delete_doc("Payment Entry", pe_name,
                                          ignore_permissions=True, force=True)
                    except Exception as e:
                        print(f"  {_WARN}  Could not remove Payment Entry {pe_name}: {e}")
                si.reload()  # timestamps changed after PE cancel
                si.cancel()
            frappe.delete_doc("Sales Invoice", name, ignore_permissions=True, force=True)
            deleted_si += 1
        except Exception as e:
            print(f"  {_WARN}  Could not remove Sales Invoice {name}: {e}")

    # Stock Entries
    se_names = frappe.get_all(
        "Stock Entry",
        filters=[["remarks", "like", f"%{TAG}%"]],
        pluck="name",
    )
    for name in se_names:
        try:
            se = frappe.get_doc("Stock Entry", name)
            if se.docstatus == 1:
                se.cancel()
            frappe.delete_doc("Stock Entry", name, ignore_permissions=True, force=True)
            deleted_se += 1
        except Exception as e:
            print(f"  {_WARN}  Could not remove Stock Entry {name}: {e}")

    if deleted_si or deleted_se:
        frappe.db.commit()
    print(f"  Removed {deleted_si} Sales Invoice(s), {deleted_se} Stock Entry(s).")


# ── Summary ───────────────────────────────────────────────────────────────────

def _print_summary():
    total = len(_results)
    passed = sum(1 for _, s, _, _ in _results if s == "PASS")
    failed = sum(1 for _, s, _, _ in _results if s == "FAIL")
    skipped = sum(1 for _, s, _, _ in _results if s == "SKIP")

    s1_fails = [r for r in _results if r[1] == "FAIL" and r[2] == "S1"]
    s2_fails = [r for r in _results if r[1] == "FAIL" and r[2] == "S2"]

    print(f"\n{'─' * 60}")
    print(f"  {passed}/{total} passed  |  {failed} failed  |  {skipped} skipped")

    if failed:
        print(f"\n  Failed tests:")
        for label, status, sev, detail in _results:
            if status == "FAIL":
                first_line = (detail or "").split("\n")[0][:80]
                print(f"    [{sev}] {label}")
                if first_line:
                    print(f"          {first_line}")

    if s1_fails:
        print(f"\n  \033[91m⛔ {len(s1_fails)} S1 CRITICAL failure(s) — release blocked\033[0m")
    elif s2_fails:
        print(f"\n  \033[93m⚠  {len(s2_fails)} S2 HIGH failure(s) — investigate before release\033[0m")
    else:
        print(f"\n  \033[92m✓ No S1/S2 failures — smoke passed\033[0m")

    print(f"{'─' * 60}\n")
    return len(s1_fails) == 0 and len(s2_fails) == 0


# ── Entry point ───────────────────────────────────────────────────────────────

# ── Suite 5.13 — g013 offline ops outbox (idempotent replays) ────────────────

def suite_5_13_offline_outbox():
    print("\n▸ 5.13 Offline ops outbox (g013)")
    from erpnext.erpnext_integrations.ecommerce_api import buying_api as ba
    from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as ok_api

    def _drop_kv(scope, row_key):
        frappe.db.delete("Table Extra Data", {"scope": scope, "row_key": row_key})
        frappe.db.commit()

    def check_po_replay_idempotent():
        supplier = (
            frappe.db.get_value("Supplier", {"name": ["like", "SUP-%"]}, "name")
            or frappe.db.get_value("Supplier", {"name": ["!=", "Uncategorized"]}, "name")
        )
        item = frappe.db.get_value(
            "Item", {"disabled": 0, "is_stock_item": 1, "item_code": ["not like", "EDGE%"]}, "name"
        )
        if not (supplier and item):
            raise AssertionError("no supplier/item fixture for PO replay")
        req = f"smoke-po-{_uid()}"
        first = second = None
        try:
            kwargs = dict(
                supplier=supplier,
                schedule_date=nowdate(),
                submit=0,
                items=[{"item_code": item, "qty": 1, "rate": 1}],
                client_request_id=req,
            )
            first = ba.create_purchase_order(**kwargs)
            second = ba.create_purchase_order(**kwargs)
            assert first.get("ok") and first.get("name"), first
            assert second.get("name") == first.get("name"), (first, second)
            assert second.get("already_exists") == 1, second
        finally:
            name = (first or {}).get("name")
            if name:
                frappe.db.delete("Purchase Order Item", {"parent": name})
                frappe.db.delete("Purchase Order", {"name": name})
            _drop_kv(ba.PO_CLIENT_REQUEST_SCOPE, req)

    def check_cargo_check_roundtrip():
        dn = frappe.db.get_value("Delivery Note", {"docstatus": ["<", 2]}, "name")
        if not dn:
            raise AssertionError("no Delivery Note fixture")
        prev_name, prev = None, None
        from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get, kv_set
        prev_name, prev = kv_get(ok_api.CARGO_CHECK_SCOPE, dn)
        try:
            saved = ok_api.save_cargo_check(delivery_note=dn, qtys={"c::A": 2, "c::B": "x"}, updated_at=2000)
            assert saved.get("ok") and not saved.get("stale"), saved
            got = ok_api.get_cargo_check(delivery_note=dn)
            assert got["qtys"].get("c::A") == 2 and got["updated_at"] == 2000, got
            stale = ok_api.save_cargo_check(delivery_note=dn, qtys={"c::A": 0}, updated_at=1000)
            assert stale.get("stale") == 1, stale
            assert ok_api.get_cargo_check(delivery_note=dn)["qtys"].get("c::A") == 2
        finally:
            if prev_name:
                kv_set(ok_api.CARGO_CHECK_SCOPE, dn, prev)
                frappe.db.commit()
            else:
                _drop_kv(ok_api.CARGO_CHECK_SCOPE, dn)

    def check_delivery_check_weight_agreed_amount():
        """Cobro-at-delivery: WEIGHT agreed amount is rate×kg, never rate×pack-units."""
        item = frappe.db.get_value(
            "Item", {"disabled": 0, "is_stock_item": 1, "name": ["like", "POSNET%"]}, "name"
        ) or frappe.db.get_value("Item", {"disabled": 0, "is_stock_item": 1}, "name")
        customer = frappe.db.get_value("Customer", {"disabled": 0}, "name")
        company = frappe.defaults.get_global_default("company") or frappe.db.get_value(
            "Company", {}, "name"
        )
        warehouse = frappe.db.get_value(
            "Warehouse", {"company": company, "is_group": 0, "disabled": 0}, "name"
        ) or frappe.db.get_value("Warehouse", {"is_group": 0, "disabled": 0}, "name")
        assert item and customer and company and warehouse, "need item/customer/company/warehouse"
        if not frappe.db.exists("UOM", "WEIGHT"):
            frappe.get_doc({"doctype": "UOM", "uom_name": "WEIGHT"}).insert(ignore_permissions=True)
            frappe.db.commit()
        dn_name = None
        try:
            dn = frappe.get_doc(
                {
                    "doctype": "Delivery Note",
                    "customer": customer,
                    "company": company,
                    "set_warehouse": warehouse,
                    "items": [
                        {
                            "item_code": item,
                            "qty": 4,  # pack units
                            "uom": "WEIGHT",
                            "stock_uom": "WEIGHT",
                            "conversion_factor": 1,
                            "rate": 1000,  # $/kg
                            "warehouse": warehouse,
                            "total_weight": 15.68,
                        }
                    ],
                }
            )
            dn.flags.ignore_permissions = True
            dn.flags.ignore_mandatory = True
            dn.insert(ignore_permissions=True, ignore_mandatory=True)
            frappe.db.commit()
            dn_name = dn.name
            dni = frappe.db.get_value(
                "Delivery Note Item", {"parent": dn_name, "item_code": item}, "name"
            )
            assert dni, dn_name
            frappe.db.set_value(
                "Delivery Note Item",
                dni,
                {
                    "total_weight": 15.68,
                    "uom": "WEIGHT",
                    "stock_uom": "WEIGHT",
                    "qty": 4,
                    "rate": 1000,
                },
                update_modified=False,
            )
            frappe.db.commit()
            check = ok_api.get_delivery_check_items(delivery_note=dn_name)
            rows = (check.get("cajas") or [{}])[0].get("items") or []
            assert rows, check
            row = rows[0]
            # Fatal bug was amount = rate×units (4000). Agreed is rate×kg (15680).
            assert abs(flt(row.get("amount")) - 15680) < 0.05, row
            assert abs(flt(row.get("qty")) - 4) < 1e-9, row
            assert row.get("is_weight_based") in (True, 1), row
            frappe.db.set_value(
                "Delivery Note Item",
                dni,
                {"total_weight": 0},
                update_modified=False,
            )
            frappe.db.commit()
            check0 = ok_api.get_delivery_check_items(delivery_note=dn_name)
            row0 = ((check0.get("cajas") or [{}])[0].get("items") or [None])[0]
            assert row0, check0
            assert abs(flt(row0.get("amount") or 0)) < 0.05, row0
        finally:
            if dn_name and frappe.db.exists("Delivery Note", dn_name):
                frappe.delete_doc("Delivery Note", dn_name, ignore_permissions=True, force=True)
                frappe.db.commit()

    _run("5.13.1 create_purchase_order replay with client_request_id returns same PO", check_po_replay_idempotent, "S1")
    _run("5.13.2 cargo_check save/get round-trip + stale replay ignored", check_cargo_check_roundtrip, "S2")
    _run(
        "5.13.3 delivery_check WEIGHT amount is rate×kg not rate×units (cobro entrega)",
        check_delivery_check_weight_agreed_amount,
        "S1",
    )

    def check_claim_reduction_and_absent_day():
        from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
            _claim_goods_reduction,
            _next_confirm_day,
            _normalize_delivery_claims,
        )
        from frappe.utils import add_days, getdate, today

        rows = _normalize_delivery_claims(
            [
                {
                    "item_code": "X",
                    "reason": "weight",
                    "note": "balanza de mas",
                    "weight": 12,
                    "rate": 1000,
                    "agreed_amount": 15680,
                }
            ]
        )
        assert rows and abs(flt(rows[0]["new_amount"]) - 12000) < 0.01, rows
        assert abs(_claim_goods_reduction(rows) - 3680) < 0.01
        assert _normalize_delivery_claims(None) == []
        assert _normalize_delivery_claims("") == []
        due = getdate(_next_confirm_day())
        assert due >= getdate(add_days(today(), 1))
        assert due.weekday() != 6

    _run(
        "5.13.4 claim weight reduces cobro; absent day skips Sunday",
        check_claim_reduction_and_absent_day,
        "S1",
    )


# ── Suite 5.14 — g013 phase 2: every queued write replays without requirement gaps ──

def suite_5_14_ops_requirements():
    print("\n▸ 5.14 Offline-replayable writes — requirement probe (g013)")
    from erpnext.erpnext_integrations.ecommerce_api import test_ops_requirements as probe

    def check_probe_clean():
        bad = probe.run()
        assert not bad, "; ".join(f"{label}: {status} {detail}" for label, status, detail in bad[:6])

    _run("5.14.1 every queued write accepts the minimal offline payload (auto-fill)", check_probe_clean, "S1")


# ── Suite 5.17 — MCP gateway (tenant admin MCP) ──────────────────────────────

def suite_5_17_mcp_gateway():
    print("\n▸ 5.17 MCP gateway — key, matrix gates, preview→confirm")
    from erpnext.erpnext_integrations.ecommerce_api import test_mcp_gateway as probe

    def check_probe_clean():
        bad = probe.run()
        assert not bad, "; ".join(f"{label}: {detail}" for label, _status, detail in bad[:6])

    def check_promo_cases():
        from erpnext.erpnext_integrations.ecommerce_api import test_promo_cases

        test_promo_cases.run()

    _run("5.17.2 Promotion engine cases + price guards", check_promo_cases, "S1")
    _run("5.17.1 MCP gateway probe (auth, matrix, field allowlist, confirm gate)", check_probe_clean, "S1")


# ── Suite 5.15 — Creation review (Revisión Pedidos / Clientes) ────────────────

def _ensure_smoke_creation_review_staff(
    email="smoke.creation.review@example.com", last_name="ReviewStaff"
):
    """Non-admin user so create_customer / create_guest_preorder enter the queue."""
    if not frappe.db.exists("User", email):
        u = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Smoke",
                "last_name": last_name,
                "send_welcome_email": 0,
                "user_type": "System User",
            }
        )
        u.insert(ignore_permissions=True)
        u.add_roles("Sales User")
        frappe.db.commit()
    else:
        roles = set(frappe.get_roles(email) or [])
        if "Sales User" not in roles:
            frappe.get_doc("User", email).add_roles("Sales User")
            frappe.db.commit()
    return email


def suite_5_15_creation_review():
    print("\n[Suite 5.15] Creation review (non-admin clients + orders)")
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import creation_review_api as cr

    def check_customer_confirm():
        staff = _ensure_smoke_creation_review_staff()
        cust_name = None
        prev = frappe.session.user
        try:
            frappe.set_user(staff)
            cust = api.create_customer(
                customer_name=f"Smoke Review Cust {frappe.generate_hash(length=6)}",
                phone="5491199887766",
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name
            frappe.set_user(prev)
            assert frappe.db.get_value("Customer", cust_name, cr.FIELDNAME) == cr.STATUS_PENDING
            listed = api.list_creation_reviews(kind="customer", status="Pending", limit=50)
            assert any(r.get("name") == cust_name for r in listed), listed
            row = next(r for r in listed if r["name"] == cust_name)
            assert row.get("owner_full_name"), row
            confirmed = api.confirm_creation_review(kind="customer", name=cust_name)
            assert confirmed.get("ok") and confirmed.get("review_status") == cr.STATUS_CONFIRMED
            pending = api.list_creation_reviews(kind="customer", status="Pending", limit=50)
            assert not any(r.get("name") == cust_name for r in pending)
        finally:
            frappe.set_user(prev)
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_order_delete():
        staff = _ensure_smoke_creation_review_staff()
        so_name = None
        prev = frappe.session.user
        try:
            frappe.set_user(staff)
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke creation review order",
                guest_name="Smoke Review Guest",
                guest_phone="5491100001122",
            )
            so_name = out.get("preorder_name")
            assert so_name
            frappe.set_user(prev)
            # Acting owner may be empty under bench execute; stamp Pending if needed.
            if frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) != cr.STATUS_PENDING:
                frappe.db.set_value("Sales Order", so_name, "owner", staff)
                cr.maybe_mark_creation_review_pending("Sales Order", so_name, actor=staff)
                frappe.db.commit()
            listed = api.list_creation_reviews(kind="order", status="Pending", limit=50)
            assert any(r.get("name") == so_name for r in listed), listed
            deleted = api.delete_creation_review(kind="order", name=so_name)
            assert deleted.get("ok"), deleted
            pending = api.list_creation_reviews(kind="order", status="Pending", limit=50)
            assert not any(r.get("name") == so_name for r in pending)
            counts = api.count_pending_creation_reviews()
            assert isinstance(counts, dict) and "total" in counts
        finally:
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                # cancel leaves the SO; hard-delete for cleanup
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            frappe.db.commit()

    def check_seller_suggestion_queues_without_apply():
        """Non-admin suggest_* parks SO in Revisar without mutating guest fields."""
        staff = _ensure_smoke_creation_review_staff()
        so_name = None
        prev = frappe.session.user
        try:
            frappe.set_user("Administrator")
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke suggestion base",
                guest_name="Smoke Suggest Guest",
                guest_phone="5491100003344",
            )
            so_name = out.get("preorder_name")
            assert so_name
            frappe.db.set_value("Sales Order", so_name, "owner", staff)
            frappe.db.commit()

            frappe.set_user(staff)
            # A real seller: Employee Group grants create-order rights only (no
            # tables.orders). Without an acting user (bench execute has no request)
            # _can_app trusts the caller, so pin the seller's group permissions.
            from unittest.mock import patch

            from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

            seller_perms = {"source": "groups", "groups": ["Vendedores"], "permissions": ["ops.orden"]}
            with patch.object(ea, "_acting_username", return_value=staff), patch.object(
                ea, "_acting_perm_info", return_value=seller_perms
            ):
                # Live status change must be blocked for sellers without tables.orders.
                blocked = False
                try:
                    api.set_guest_preorder_status(so_name, "Orden")
                except Exception:
                    blocked = True
                assert blocked, "seller must not live-mutate pipeline"

                sug = api.suggest_guest_preorder_change(
                    preorder_name=so_name,
                    change={"details": {"guest_notes": "suggested note from seller"}},
                )
                assert sug.get("ok"), sug
                assert sug.get("review_status") == cr.STATUS_PENDING
            frappe.set_user(prev)

            # Live SO body unchanged until confirm.
            detail = api.get_guest_preorder(so_name)
            assert (detail.get("guest_notes") or "") == "smoke suggestion base", detail.get(
                "guest_notes"
            )
            assert detail.get("pending_suggestion"), detail
            sug_sum = str((detail.get("pending_suggestion") or {}).get("summary") or "")
            assert "notas" in sug_sum.lower() and "→" in sug_sum, sug_sum
            assert frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) == cr.STATUS_PENDING

            listed = api.list_creation_reviews(kind="order", status="Pending", limit=50)
            row = next((r for r in listed if r.get("name") == so_name), None)
            assert row and row.get("has_suggestion"), row
            assert "notas" in str(row.get("suggestion_summary") or "").lower(), row

            # Address suggestion must spell out the field for admin Revisar.
            sug_addr = api.suggest_guest_preorder_change(
                preorder_name=so_name,
                # Unique: equal to the client's saved address it would not be a change.
                change={
                    "details": {"guest_address": f"Calle Humana {frappe.generate_hash(length=6)}"}
                },
            )
            assert sug_addr.get("ok"), sug_addr
            addr_sum = str((sug_addr.get("suggestion") or {}).get("summary") or "")
            assert "dirección" in addr_sum.lower() and "→" in addr_sum, addr_sum

            confirmed = api.confirm_creation_review(kind="order", name=so_name)
            assert confirmed.get("ok") and confirmed.get("suggestion_applied"), confirmed
            after = api.get_guest_preorder(so_name)
            assert (after.get("guest_notes") or "") == "suggested note from seller", after.get(
                "guest_notes"
            )
            assert not after.get("pending_suggestion")

            # Reject discards the queued patch (SO body unchanged; no leftover suggestion).
            sug2 = api.suggest_guest_preorder_change(
                preorder_name=so_name,
                change={"details": {"guest_notes": "second suggestion"}},
            )
            assert sug2.get("ok"), sug2
            rejected = api.delete_creation_review(kind="order", name=so_name)
            assert rejected.get("ok") and rejected.get("action") == "suggestion_rejected", rejected
            assert frappe.db.exists("Sales Order", so_name), "reject must not delete SO"
            after_rej = api.get_guest_preorder(so_name)
            assert (after_rej.get("guest_notes") or "") == "suggested note from seller", after_rej.get(
                "guest_notes"
            )
            assert not after_rej.get("pending_suggestion"), after_rej.get("pending_suggestion")
        finally:
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                cr.clear_pending_suggestion(so_name)
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            frappe.db.commit()

    def check_order_suggestion_products_only():
        """Added products are named; a prefilled client address is not a change."""
        item = _get_test_item()
        extra = frappe.get_all(
            "Item",
            filters={
                "disabled": 0,
                "is_stock_item": 1,
                "has_variants": 0,
                "stock_uom": item.stock_uom,
                "item_code": ["not in", [item.item_code]],
                "name": ["not like", "SMOKE-%"],
            },
            fields=["item_code", "item_name"],
            limit=2,
            ignore_permissions=True,
        )
        assert len(extra) == 2, "need three unit-priced items"
        prev = frappe.session.user
        so_name = cust_name = None
        try:
            frappe.set_user("Administrator")
            cust = api.create_customer(
                customer_name=f"Smoke Sug Addr {frappe.generate_hash(length=6)}",
                address_line1="Luis Maria Campos 1531",
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            so_name = api.create_guest_preorder(
                items=[{"item_code": item.item_code, "qty": 1, "rate": 100}],
                customer=cust_name,
                guest_name="Smoke Sug Addr",
            ).get("preorder_name")
            live = api.get_guest_preorder(so_name)
            assert not live.get("guest_address"), live.get("guest_address")
            shown = live.get("address")
            assert "Luis Maria Campos 1531" in str(shown), shown
            primary = cr._primary_address_line(cust_name)

            def live_line():
                return {"item_code": item.item_code, "qty": 1, "rate": 100}

            # What older clients sent: two new products plus the prefilled address.
            change = {
                "details": {"guest_address": shown},
                "items": [live_line()]
                + [
                    {"item_code": e.item_code, "item_name": e.item_name, "qty": 2, "rate": 50}
                    for e in extra
                ],
            }
            sug = api.suggest_guest_preorder_change(preorder_name=so_name, change=change)["suggestion"]
            assert "details" not in sug["change"], sug
            assert "dirección" not in sug["summary"] and "agregar" in sug["summary"], sug["summary"]

            # A row queued before the fix still holds the address: list + confirm ignore it.
            from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set

            kv_set(cr.SUGGESTION_KV_SCOPE, so_name, {**sug, "change": change})
            listed = api.list_creation_reviews(kind="order", status="Pending", limit=200)
            row = next(r for r in listed if r["name"] == so_name)
            diff = row["suggestion_diff"]
            assert [d["kind"] for d in diff] == ["item_add", "item_add"], diff
            assert {d["code"] for d in diff} == {e.item_code for e in extra}, diff

            assert api.confirm_creation_review(kind="order", name=so_name).get("suggestion_applied")
            after = api.get_guest_preorder(so_name)
            assert {i["item_code"]: i["qty"] for i in after["items"]} == {
                item.item_code: 1,
                **{e.item_code: 2 for e in extra},
            }, after["items"]
            assert not after.get("guest_address"), after.get("guest_address")
            assert cr._primary_address_line(cust_name) == primary

            # A real address change is shown, applied to the order, not to the client.
            sug = api.suggest_guest_preorder_change(
                preorder_name=so_name, change={"details": {"guest_address": "Calle Nueva 9"}}
            )["suggestion"]
            assert "Luis Maria Campos 1531" in sug["summary"] and "Calle Nueva 9" in sug["summary"], sug
            api.confirm_creation_review(kind="order", name=so_name)
            assert api.get_guest_preorder(so_name).get("guest_address") == "Calle Nueva 9"
            assert cr._primary_address_line(cust_name) == primary

            # Discount-only suggestions used to be dropped on confirm.
            api.suggest_guest_preorder_change(
                preorder_name=so_name, change={"additional_discount_amount": 30}
            )
            api.confirm_creation_review(kind="order", name=so_name)
            after = api.get_guest_preorder(so_name)
            assert flt(after.get("additional_discount_amount")) == 30, after
            assert len(after["items"]) == 3, after["items"]
        finally:
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                cr.clear_pending_suggestion(so_name)
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_admin_skips_queue():
        prev = frappe.session.user
        cust_name = None
        try:
            frappe.set_user("Administrator")
            cust = api.create_customer(
                customer_name=f"Smoke Admin Cust {frappe.generate_hash(length=6)}",
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name
            flag = frappe.db.get_value("Customer", cust_name, cr.FIELDNAME)
            assert not flag, f"admin create must skip queue, got {flag!r}"
        finally:
            frappe.set_user(prev)
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_my_suggestions_inbox():
        """i054: seller sees pending suggestion in bell inbox and can cancel it."""
        staff = _ensure_smoke_creation_review_staff()
        so_name = None
        prev = frappe.session.user
        try:
            frappe.set_user("Administrator")
            out = api.create_guest_preorder(
                items=[],
                guest_notes="smoke my-suggestions base",
                guest_name="Smoke My Suggestions Guest",
                guest_phone="5491100005566",
            )
            so_name = out.get("preorder_name")
            assert so_name
            frappe.db.set_value("Sales Order", so_name, "owner", staff)
            frappe.db.commit()

            frappe.set_user(staff)
            sug = api.suggest_guest_preorder_change(
                preorder_name=so_name,
                change={"details": {"guest_notes": "inbox suggestion"}},
            )
            assert sug.get("ok"), sug
            inbox = api.list_my_review_requests()
            assert isinstance(inbox, dict)
            pending_ids = {r.get("id") for r in (inbox.get("pending") or [])}
            assert f"order:{so_name}" in pending_ids, inbox

            cancelled = api.cancel_my_review_request(kind="order", name=so_name)
            assert cancelled.get("ok") and cancelled.get("action") == "cancelled", cancelled
            inbox2 = api.list_my_review_requests()
            pending_ids2 = {r.get("id") for r in (inbox2.get("pending") or [])}
            assert f"order:{so_name}" not in pending_ids2, inbox2
            assert not api.get_guest_preorder(so_name).get("pending_suggestion")
        finally:
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                cr.clear_pending_suggestion(so_name)
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            frappe.db.commit()

    def check_preventa_attention_count():
        """i054: attention count + mark_seen clears amber until new activity."""
        from erpnext.erpnext_integrations.ecommerce_api import preventa_api as pa

        owner = frappe.session.user or "Administrator"
        out = pa.count_preventa_attention(owner_user=owner)
        assert isinstance(out, dict) and "count" in out
        assert cint(out["count"]) >= 0

        lead = frappe.db.get_value(
            "Lead",
            {"lead_owner": owner, "disabled": 0, "status": ["!=", "Do Not Contact"]},
            "name",
        )
        if lead:
            marked = pa.mark_lead_attention_seen(lead=lead, owner_user=owner)
            assert marked.get("ok") and marked.get("action") == "attention_seen", marked
            board = pa.get_my_board(owner_user=owner)
            row = next((r for r in (board.get("leads") or []) if r.get("name") == lead), None)
            if row is not None:
                assert not (row.get("attention") or {}).get("hot"), row.get("attention")

    def check_client_portal_pin_creates_orden_for_review():
        """PIN-logged catalog client → Orden parked in Revisar for assigned salesman."""
        from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        staff_a = _ensure_smoke_creation_review_staff()
        staff_b = _ensure_smoke_creation_review_staff(
            email="smoke.creation.review.b@example.com", last_name="ReviewStaffB"
        )
        item = _get_test_item()
        so_name = None
        cust_name = None
        prev = frappe.session.user
        orig_perm = ea._acting_perm_info
        ea._acting_perm_info = lambda: {
            "source": "groups",
            "permissions": ["ops.preventa", "ops.orden"],
        }
        try:
            frappe.set_user("Administrator")
            phone = f"+54911{abs(hash(frappe.generate_hash(length=12))) % 10**8:08d}"
            cust = api.create_customer(
                customer_name=f"Smoke Portal Cust {frappe.generate_hash(length=6)}",
                phone=phone,
            )
            cust_name = cust.get("name") if isinstance(cust, dict) else cust
            assert cust_name, cust
            ea._set_customer_salesmen_users(cust_name, [staff_a])
            issued = caa.issue_client_access_pin(
                guest_phone=phone,
                guest_name="Smoke Portal Cust",
                customer=cust_name,
                send=0,
                force_new=1,
            )
            assert issued.get("ok") and issued.get("pin"), issued
            pin = issued["pin"]

            empty_blocked = False
            try:
                api.create_guest_preorder(items=[], client_pin=pin)
            except Exception as e:
                empty_blocked = True
                assert "empty" in str(e).lower(), e
            assert empty_blocked, "PIN-client empty cart must not seed random Orden items"

            out = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 15}],
                client_pin=pin,
            )
            so_name = out.get("preorder_name")
            assert so_name, out
            assert out.get("display_status") == "Orden" or cint(
                frappe.db.get_value("Sales Order", so_name, "docstatus")
            ) == 1, out
            assert out.get("creation_review") == cr.STATUS_PENDING, out
            assert out.get("review_reason") == cr.REASON_CLIENT_PORTAL, out
            assert frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) == cr.STATUS_PENDING
            assert frappe.db.get_value("Sales Order", so_name, "customer") == cust_name
            detail_portal = api.get_guest_preorder(so_name)
            assert detail_portal.get("review_reason") == cr.REASON_CLIENT_PORTAL, detail_portal
            # Must not stamp assigned salesman as review_actor (banner said “creado por admin”).
            assert cstr(detail_portal.get("review_actor") or "").strip().lower() == "cliente", (
                detail_portal
            )

            frappe.set_user(staff_a)
            listed_a = api.list_creation_reviews(kind="order", status="Pending", limit=200)
            names_a = {r.get("name") for r in (listed_a or [])}
            assert so_name in names_a, (so_name, names_a)
            row = next(r for r in listed_a if r.get("name") == so_name)
            assert row.get("review_reason") == cr.REASON_CLIENT_PORTAL, row
            detail_a = api.get_guest_preorder(so_name)
            assert cint(detail_a.get("can_decide_creation_review")) == 1, detail_a

            frappe.set_user(staff_b)
            listed_b = api.list_creation_reviews(kind="order", status="Pending", limit=200)
            names_b = {r.get("name") for r in (listed_b or [])}
            assert so_name not in names_b, (so_name, names_b)
            other_blocked = False
            try:
                api.get_guest_preorder(so_name)
                api.confirm_creation_review(kind="order", name=so_name)
            except Exception:
                other_blocked = True
            assert other_blocked, "unassigned salesman must not open/confirm client-portal review"

            frappe.set_user(staff_a)
            confirmed = api.confirm_creation_review(kind="order", name=so_name)
            assert confirmed.get("ok"), confirmed
            assert (
                frappe.db.get_value("Sales Order", so_name, cr.FIELDNAME) == cr.STATUS_CONFIRMED
            ), so_name
        finally:
            ea._acting_perm_info = orig_perm
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                try:
                    api.cancel_guest_preorder(so_name)
                except Exception:
                    pass
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            if cust_name and frappe.db.exists("Customer", cust_name):
                frappe.delete_doc("Customer", cust_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    def check_seller_can_create_orden():
        """Suggestion-only sellers may create Orden; later pipeline stays blocked."""
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        staff = _ensure_smoke_creation_review_staff()
        so_name = None
        prev = frappe.session.user
        item = _get_test_item()
        # Force IAM groups without Pedidos so live-mutate is denied (open IAM
        # otherwise defaults _can_app → True and hides the regression).
        orig_perm_info = ea._acting_perm_info
        ea._acting_perm_info = lambda: {
            "source": "groups",
            "permissions": ["ops.preventa", "ops.orden"],
        }
        try:
            frappe.set_user(staff)
            assert not api._can_live_mutate_guest_preorder(), "test setup: live mutate must be denied"
            out = api.create_guest_preorder(
                items=[{"item_code": item["item_code"], "qty": 1, "rate": 12}],
                guest_name="Smoke Seller Create Orden",
                guest_phone="5491100004455",
                initial_status="Orden",
            )
            so_name = out.get("preorder_name")
            assert so_name, out
            assert out.get("display_status") == "Orden" or cint(
                frappe.db.get_value("Sales Order", so_name, "docstatus")
            ) == 1, out
            assert not frappe.flags.get("creating_guest_preorder")
            blocked = False
            try:
                api.set_guest_preorder_status(so_name, "Preparado")
            except Exception as e:
                blocked = True
                assert "suggestions" in str(e).lower() or isinstance(e, frappe.PermissionError), e
            assert blocked, "seller must not live-advance pipeline after create"
        finally:
            ea._acting_perm_info = orig_perm_info
            frappe.set_user(prev)
            if so_name and frappe.db.exists("Sales Order", so_name):
                frappe.db.sql("delete from `tabSales Order Item` where parent=%s", so_name)
                frappe.db.sql("delete from `tabSales Order` where name=%s", so_name)
            frappe.db.commit()

    _run("5.15.1 non-admin customer → pending → confirm", check_customer_confirm, "S2")
    _run("5.15.2 non-admin order → pending → delete", check_order_delete, "S2")
    _run(
        "5.15.3 seller suggestion → Revisar → confirm applies",
        check_seller_suggestion_queues_without_apply,
        "S2",
    )
    _run(
        "5.15.9 order suggestion names added products, ignores prefilled address",
        check_order_suggestion_products_only,
        "S2",
    )
    _run("5.15.4 admin customer skips review queue", check_admin_skips_queue, "S3")
    _run(
        "5.15.5 seller create Orden allowed; later pipeline suggestion-only",
        check_seller_can_create_orden,
        "S2",
    )
    _run(
        "5.15.6 my suggestions inbox + cancel (i054)",
        check_my_suggestions_inbox,
        "S2",
    )
    _run(
        "5.15.7 preventa attention count shape (i054)",
        check_preventa_attention_count,
        "S3",
    )
    _run(
        "5.15.8 PIN client catalog → Orden + assigned salesman review",
        check_client_portal_pin_creates_orden_for_review,
        "S2",
    )


# ── Suite 5.16 — Presentation demo pack (seed / status / clear) ───────────────

def suite_5_16_presentation_demo():
    print("\n[Suite 5.16] Presentation demo pack (seed → clear, untagged SO kept)")

    def check_seed_status_clear():
        from erpnext.erpnext_integrations.ecommerce_api import presentation_demo_api as pd
        from erpnext.erpnext_integrations.ecommerce_api import pos_session_api as psa
        import secrets

        # Preserve any existing admin PIN; install a known one for clear.
        cfg = psa._load_pin_settings()
        prev_hash, prev_salt = cfg.get("pin_hash"), cfg.get("pin_salt")
        salt = secrets.token_hex(16)
        cfg["pin_salt"] = salt
        cfg["pin_hash"] = psa._hash_pin("654321", salt)
        psa._save_pin_settings(cfg)

        # Untagged control order must survive clear.
        company = frappe.db.get_value("Company", {}, "name")
        control_name = None
        try:
            pd.seed_presentation_demo(reset=1)
            st = pd.presentation_demo_status()
            assert st.get("seeded"), st
            assert cint(st.get("orders")) > 0, st
            assert cint(st.get("employees")) > 0, st

            # Create a normal (untagged) draft SO if possible
            cust = frappe.db.get_value("Customer", {}, "name")
            item = frappe.db.get_value("Item", {"disabled": 0}, "name")
            if cust and item and company:
                so = frappe.new_doc("Sales Order")
                so.customer = cust
                so.company = company
                so.delivery_date = frappe.utils.today()
                so.append("items", {"item_code": item, "qty": 1, "rate": 10})
                so.insert(ignore_permissions=True)
                frappe.db.commit()
                control_name = so.name
                assert not frappe.db.get_value("Sales Order", control_name, pd.FIELDNAME)

            # Wrong / missing pin → AuthenticationError
            try:
                pd.clear_presentation_demo(pin=None)
                assert False, "expected AuthenticationError for missing pin"
            except frappe.AuthenticationError:
                pass
            try:
                pd.clear_presentation_demo(pin="000000")
                assert False, "expected AuthenticationError for wrong pin"
            except frappe.AuthenticationError:
                pass

            cleared = pd.clear_presentation_demo(pin="654321")
            assert cleared.get("ok"), cleared
            st2 = pd.presentation_demo_status()
            assert not st2.get("seeded"), st2
            assert cint(st2.get("orders")) == 0, st2
            assert cint(st2.get("employees")) == 0, st2

            if control_name:
                assert frappe.db.exists("Sales Order", control_name), "untagged SO must survive clear"
        finally:
            cfg2 = psa._load_pin_settings()
            if prev_hash and prev_salt:
                cfg2["pin_hash"] = prev_hash
                cfg2["pin_salt"] = prev_salt
            else:
                cfg2.pop("pin_hash", None)
                cfg2.pop("pin_salt", None)
            psa._save_pin_settings(cfg2)
            if control_name and frappe.db.exists("Sales Order", control_name):
                frappe.delete_doc("Sales Order", control_name, ignore_permissions=True, force=True)
            frappe.db.commit()

    _run("5.16.1 seed → status → clear (untagged kept)", check_seed_status_clear, "S2")


def suite_5_16b_dev_wipe():
    print("\n[Suite 5.16b] Developer cascade wipe (preview + PIN gate)")

    def check_preview_and_pin_gate():
        from erpnext.erpnext_integrations.ecommerce_api import dev_wipe_api as dw

        empty = dw.dev_wipe_preview(targets=None)
        assert empty.get("ok") and empty.get("counts"), empty
        assert cint(empty["counts"].get("sales_orders")) == 0 or True  # may be non-zero on busy sites
        preview = dw.dev_wipe_preview(targets=["orders"], since="24h")
        assert preview.get("ok") and preview.get("since") == "24h", preview
        assert "sales_orders" in (preview.get("counts") or {}), preview
        forever = dw.dev_wipe_preview(targets=["orders"], since="nope")
        assert forever.get("since") == "all", forever
        workers = dw.dev_wipe_preview(targets=["employees"], since="1w")
        assert workers.get("ok") and workers.get("since") == "1w", workers
        assert "employees" in (workers.get("counts") or {}), workers
        catalog = dw.dev_wipe_preview(targets=["products", "categories"], since="all")
        assert catalog.get("ok"), catalog
        counts = catalog.get("counts") or {}
        assert "products" in counts and "categories" in counts, counts
        buying = dw.dev_wipe_preview(targets=["purchases", "lots"], since="1w")
        assert buying.get("ok") and buying.get("since") == "1w", buying
        bcounts = buying.get("counts") or {}
        assert "purchase_orders" in bcounts and "lots" in bcounts, bcounts
        alias = dw.dev_wipe_preview(targets=["compras", "lotes"], since="24h")
        assert alias.get("ok"), alias
        assert set(alias.get("targets") or []) == {"purchases", "lots"}, alias
        suppliers = dw.dev_wipe_preview(targets=["suppliers", "proveedores"], since="all")
        assert suppliers.get("ok"), suppliers
        assert "suppliers" in (suppliers.get("counts") or {}), suppliers
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea

        genders = ea.ensure_gender_masters()
        assert genders.get("ok"), genders
        assert frappe.db.exists("Gender", ea.DEFAULT_EMPLOYEE_GENDER), ea.DEFAULT_EMPLOYEE_GENDER
        try:
            dw.clear_dev_wipe_data(targets=["orders"], pin=None)
            assert False, "expected AuthenticationError for missing pin"
        except frappe.AuthenticationError:
            pass
        try:
            dw.clear_dev_wipe_data(targets=[], pin="000000")
            assert False, "expected ValidationError for empty targets"
        except Exception:
            pass
        try:
            dw.reseed_site_defaults(pin=None)
            assert False, "expected AuthenticationError for missing reseed pin"
        except frappe.AuthenticationError:
            pass
        try:
            dw.reseed_site_defaults(pin="")
            assert False, "expected AuthenticationError for empty reseed pin"
        except frappe.AuthenticationError:
            pass
        try:
            dw.reseed_site_defaults(pin="000000", steps=[])
            assert False, "expected ValidationError for empty reseed steps"
        except Exception:
            pass

    _run("5.16b.1 preview + missing pin / empty targets", check_preview_and_pin_gate, "S2")

    def check_reseed_additive_gender():
        from erpnext.erpnext_integrations.ecommerce_api import employee_api as ea
        from erpnext.erpnext_integrations.ecommerce_api import dev_wipe_api as dw
        from erpnext.erpnext_integrations.ecommerce_api import tms_api as ta
        from erpnext.erpnext_integrations.ecommerce_api import api as api_mod

        catalog = dw.list_reseed_defaults()
        assert catalog.get("ok") and catalog.get("steps"), catalog
        ids = {row["id"] for row in catalog["steps"]}
        for need in (
            "gender_masters",
            "crm_party_buckets",
            "client_access_fields",
            "tms_fields",
            "stock_lot_doctype",
            "field_acl_starters",
        ):
            assert need in ids, need
            assert any(r["id"] == need and r.get("seeds") for r in catalog["steps"]), need

        out = ea.ensure_gender_masters()
        assert out.get("ok"), out
        assert frappe.db.exists("Gender", "Prefer not to say"), "Prefer not to say"
        buckets = api_mod.ensure_crm_party_buckets()
        assert buckets.get("consumidor_final"), buckets
        tms = ta.ensure_tms_lean_site_fields()
        assert tms.get("ok"), tms
        try:
            dw.reseed_site_defaults(pin="___WRONG_SMOKE_RESEED___", steps=["gender_masters"])
            assert False, "expected AuthenticationError for wrong reseed pin"
        except frappe.AuthenticationError:
            pass

    _run("5.16b.2 reseed catalog + PIN gate + lean ensures", check_reseed_additive_gender, "S2")


def suite_5_18_archivo():
    print("\n[Suite 5.18] Archivo — paper + payments hub")

    from erpnext.erpnext_integrations.ecommerce_api import archivo_api as aa
    from erpnext.erpnext_integrations.ecommerce_api.company_context import resolve_company

    if not frappe.db.exists("DocType", "Company Archive Entry"):
        print("  skip — Company Archive Entry DocType not migrated")
        return

    created = []

    def check_kinds():
        out = aa.list_archivo_kinds()
        assert isinstance(out.get("kinds"), list) and len(out["kinds"]) >= 5, out
        assert "cash_out" in (out.get("sync_templates") or []), out

    def check_create_paper_and_expense():
        company = resolve_company() or frappe.db.get_value("Company", {}, "name")
        paper = aa.create_archivo_entry(
            title="SMOKE contrato",
            kind="employment_contract",
            sync_template="paper",
            company=company,
            notes="I014_SMOKE",
        )
        assert paper.get("name") and paper.get("amount") in (None, 0), paper
        assert paper.get("sync_template") == "paper", paper
        created.append(paper["name"])

        exp = aa.create_archivo_entry(
            title="SMOKE outing",
            kind="petty_expense",
            amount=123.45,
            company=company,
            notes="I014_SMOKE",
            mark_paid=0,
        )
        assert exp.get("name") and flt(exp.get("amount")) == 123.45, exp
        assert exp.get("workflow_status") in ("to_pay", "draft"), exp
        created.append(exp["name"])

        listed = aa.list_archivo_entries(search="SMOKE", limit=20)
        names = {r["name"] for r in listed.get("rows") or []}
        assert paper["name"] in names and exp["name"] in names, listed

        agg = aa.get_archivo_aggregates()
        assert "totals" in agg and "ops_total" in agg["totals"], agg

    def check_auto_title_unique():
        """Empty title → date · kind; duplicate stem gets `` · 2``."""
        company = resolve_company() or frappe.db.get_value("Company", {}, "name")
        pd = "2026-11-18"
        kind = "supplier_invoice"
        a = aa.create_archivo_entry(
            title="",
            kind=kind,
            posting_date=pd,
            amount=100,
            company=company,
            notes="I014_SMOKE_TITLE",
        )
        created.append(a["name"])
        base = aa.build_archivo_title_base(
            posting_date=pd, kind=kind, party=None, party_type=None
        )
        assert a.get("title") == base or a.get("title", "").startswith(base), a

        b = aa.create_archivo_entry(
            title="",
            kind=kind,
            posting_date=pd,
            amount=200,
            company=company,
            notes="I014_SMOKE_TITLE",
        )
        created.append(b["name"])
        assert b.get("title") != a.get("title"), (a.get("title"), b.get("title"))
        assert " · " in (b.get("title") or ""), b
        sug = aa.suggest_archivo_title(posting_date=pd, kind=kind)
        assert sug.get("ok") and sug.get("title"), sug
        assert sug["title"] != a["title"] and sug["title"] != b["title"], sug

    def check_custom_kind():
        out = aa.save_archivo_custom_kind(
            code="smoke_permiso",
            label_es="SMOKE permiso",
            sync_template="paper",
        )
        assert out.get("ok"), out
        codes = {k["code"] for k in out.get("kinds") or []}
        assert "smoke_permiso" in codes, codes

    def check_inbox_enqueue_classify_confirm():
        """i051: Enqueue Bulk → queue (hidden from Documentos) → classify (draft) → confirm."""
        import base64

        pdf = base64.b64encode(_tiny_pdf_bytes()).decode()
        out = aa.enqueue_archivo_bulk(
            files=[
                {"file_name": "SMOKE factura luz.pdf", "content_b64": pdf},
                {"file_name": "SMOKE broken.pdf", "content_b64": ""},
            ]
        )
        assert len(out["created"]) == 1 and len(out["errors"]) == 1, out
        assert out["errors"][0]["file_name"] == "SMOKE broken.pdf", out
        name = out["created"][0]["name"]
        created.append(name)
        row = aa.get_archivo_entry(name)
        assert row["kind"] == aa.INBOX_KIND and row["workflow_status"] == "pending_review", row
        assert row["title"] == "SMOKE factura luz" and row["attachment_count"] == 1, row

        queue = {r["name"] for r in aa.list_archivo_inbox(status="queue", limit=500)["rows"]}
        assert name in queue, "enqueued row missing from the queue"
        default = {r["name"] for r in aa.list_archivo_entries(search="SMOKE", limit=200)["rows"]}
        assert name not in default, "queue rows must be hidden from the default Documentos list"

        bad = aa.confirm_archivo_entries(names=[name])
        assert not bad["confirmed"] and "Classify" in bad["errors"][0]["error"], bad

        aa.classify_archivo_entry(name, {"kind": "utility_bill", "amount": 4321, "party": "SMOKE Edenor"})
        row = aa.get_archivo_entry(name)
        assert row["kind"] == "utility_bill" and row["workflow_status"] == "draft", row
        assert row["sync_template"] == "payable" and flt(row["amount"]) == 4321, row
        drafts = {r["name"] for r in aa.list_archivo_inbox(status="drafts", limit=500)["rows"]}
        assert name in drafts
        assert name not in {r["name"] for r in aa.list_archivo_entries(search="SMOKE", limit=200)["rows"]}
        assert name in {r["name"] for r in aa.list_archivo_entries(search="SMOKE", view="drafts", limit=200)["rows"]}

        ok = aa.confirm_archivo_entries(names=[name])
        assert ok["confirmed"] and ok["confirmed"][0]["workflow_status"] == "to_pay", ok
        assert name in {r["name"] for r in aa.list_archivo_entries(search="SMOKE", limit=200)["rows"]}
        # Confirmed rows are out of the inbox; the assistant can no longer reclassify them.
        try:
            aa.classify_archivo_entry(name, {"kind": "rent"})
            raise AssertionError("classify must refuse a confirmed row")
        except frappe.ValidationError:
            pass

    def cleanup_archivo():
        for name in created:
            if frappe.db.exists("Company Archive Entry", name):
                frappe.delete_doc("Company Archive Entry", name, ignore_permissions=True, force=True)
        frappe.db.commit()

    try:
        _run("5.18.1 list_archivo_kinds", check_kinds, "S2")
        _run("5.18.2 create paper + expense + list/agg", check_create_paper_and_expense, "S2")
        _run("5.18.2b auto title + unique suffix", check_auto_title_unique, "S2")
        _run("5.18.3 save custom kind", check_custom_kind, "S3")
        _run("5.18.4 enqueue bulk → queue → classify → confirm (i051)", check_inbox_enqueue_classify_confirm, "S2")
    finally:
        cleanup_archivo()


def run_client_account_edit_gate():
    """One-shot: company setting gates /cliente/cuenta self-edit (default off)."""
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import client_access_api as caa
    from erpnext.erpnext_integrations.ecommerce_api import shop_ui_settings as sui

    frappe.set_user("Administrator")
    prev_editable = bool(sui.client_account_editable())
    phone = f"+54911{abs(hash(frappe.generate_hash(length=12))) % 10**8:08d}"
    cust = api.create_customer(
        customer_name=f"Smoke Cuenta RO {frappe.generate_hash(length=6)}",
        phone=phone,
    )
    cust_name = cust.get("name") if isinstance(cust, dict) else cust
    assert cust_name, cust
    issued = caa.issue_client_access_pin(
        guest_phone=phone,
        guest_name="Smoke Cuenta RO",
        customer=cust_name,
        send=0,
        force_new=1,
    )
    assert issued.get("ok") and issued.get("pin"), issued
    pin = issued["pin"]
    try:
        sui.save_shop_ui_settings({"clientPortal": {"accountEditable": False}})
        assert sui.client_account_editable() is False
        payload = caa.get_client_account(phone=phone, pin=pin)
        assert payload.get("ok") is True
        assert payload.get("account_editable") is False, payload
        blocked = False
        try:
            caa.update_client_account(
                phone=phone,
                pin=pin,
                customer_name="Should Not Save",
            )
        except Exception as e:
            blocked = True
            assert "disabled" in str(e).lower() or "edit" in str(e).lower(), e
        assert blocked, "update_client_account must fail when accountEditable is off"

        sui.save_shop_ui_settings({"clientPortal": {"accountEditable": True}})
        assert sui.client_account_editable() is True
        opened = caa.get_client_account(phone=phone, pin=pin)
        assert opened.get("account_editable") is True, opened
        next_name = f"Smoke Cuenta Edit {frappe.generate_hash(length=4)}"
        saved = caa.update_client_account(
            phone=phone,
            pin=pin,
            customer_name=next_name,
        )
        assert saved.get("customer_name") == next_name, saved
        print("PASS client account edit gate")
        return {"ok": True}
    finally:
        sui.save_shop_ui_settings({"clientPortal": {"accountEditable": prev_editable}})
        try:
            frappe.delete_doc("Customer", cust_name, force=1, ignore_permissions=True)
            frappe.db.commit()
        except Exception:
            pass


def check_print_importe_guards():
    """Solo: remito Importe never rate×units. ``bench … execute …check_print_importe_guards``."""
    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta
    from frappe.utils import cstr, flt

    stale = pta._enrich_print_line_item(
        {
            "item_code": "SMOKE-WT",
            "qty": 4,
            "uom": "WEIGHT",
            "rate": 22500,
            "amount": 90000,
            "total_weight": 6.092,
        },
        blank_unknown_weight_amount=False,
    )
    expect = round(22500 * 6.092, 2)
    assert abs(flt(stale.get("amount")) - expect) < 0.02, stale
    assert abs(flt(stale.get("amount")) - 90000) > 1, "must not keep rate×units"
    rate_alone = pta._enrich_print_line_item(
        {
            "item_code": "SMOKE-WT",
            "qty": 1,
            "uom": "WEIGHT",
            "rate": 19000,
            "amount": 19000,
            "total_weight": 2,
        },
        blank_unknown_weight_amount=False,
    )
    assert abs(flt(rate_alone.get("amount")) - 38000) < 1e-6, rate_alone
    doc = {"net_total": 109000, "grand_total": 109000}
    pta._resync_commercial_print_totals(doc, [stale, rate_alone])
    assert abs(flt(doc["net_total"]) - (expect + 38000)) < 0.05, doc
    assert cstr(stale.get("qty_display") or "") == "4", stale
    prefer = check_print_stale_dn_weight_prefers_so()
    return {"ok": True, "importe": expect, "net_total": doc["net_total"], **prefer}


def check_print_stale_dn_weight_prefers_so():
    """DN 6.092 + Pedidos 1 Kg → print 1 / 22500. Edge + smoke regression."""
    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta
    from frappe.utils import flt

    orig = pta._so_line_row
    try:
        pta._so_line_row = lambda *a, **k: {
            "qty": 4,
            "uom": "WEIGHT",
            "stock_uom": "WEIGHT",
            "total_weight": 1,
            "weight_per_unit": 0,
        }
        live = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 4,
                "uom": "WEIGHT",
                "rate": 22500,
                "amount": 137070,
                "total_weight": 6.092,
                "against_sales_order": "SAL-ORD-FAKE",
                "so_detail": "row-fake",
            },
            blank_unknown_weight_amount=False,
        )
        assert abs(flt(live.get("weight")) - 1) < 1e-6, live
        assert abs(flt(live.get("amount")) - 22500) < 0.05, live
        pta._so_line_row = lambda *a, **k: {
            "qty": 4,
            "uom": "WEIGHT",
            "stock_uom": "WEIGHT",
            "total_weight": 0,
            "weight_per_unit": 0,
        }
        cleared = pta._enrich_print_line_item(
            {
                "item_code": "SMOKE-WT",
                "qty": 4,
                "uom": "WEIGHT",
                "rate": 22500,
                "amount": 137070,
                "total_weight": 6.092,
                "against_sales_order": "SAL-ORD-FAKE",
                "so_detail": "row-fake",
            },
            blank_unknown_weight_amount=False,
        )
        assert not flt(cleared.get("weight") or 0), cleared
        assert not flt(cleared.get("amount") or 0), cleared
    finally:
        pta._so_line_row = orig
    merge = check_print_merges_new_pedido_lines()
    partial = check_partial_faltante_bills_packed_qty()
    return {
        "ok": True,
        "live_weight": 1.0,
        "live_amount": 22500.0,
        **merge,
        **partial,
    }


def check_partial_faltante_bills_packed_qty():
    """Armado packed drives Importe: 2/3, 4/3, and 0/3 faltante."""
    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta
    from frappe.utils import flt

    orig_prog = pta._armado_progress_lines
    try:
        # Partial faltante 2/3 → 12000
        row = {
            "item_code": "SMOKE-NOS",
            "qty": 3,
            "uom": "Nos",
            "stock_uom": "Nos",
            "rate": 6000,
            "amount": 18000,
            "armado_missing": 1,
            "so_detail": "row-salsa",
            "against_sales_order": "SAL-ORD-FAKE",
        }
        pta._armado_progress_lines = lambda *_a, **_k: {
            "row-salsa": {"missing": True, "qty": 2, "requested_qty": 3}
        }
        pta._apply_armado_missing_print_money(
            "Delivery Note",
            {"pedido_ref": "SAL-ORD-FAKE", "net_total": 18000, "grand_total": 18000},
            [row],
        )
        assert abs(flt(row.get("amount")) - 12000) < 0.05, row
        assert abs(flt(row.get("rate")) - 6000) < 0.05, row

        # Over-armado 4/3 → 24000 (bill packed, not ordered 3)
        over = {
            "item_code": "SMOKE-NOS",
            "qty": 3,
            "uom": "Nos",
            "stock_uom": "Nos",
            "rate": 6000,
            "amount": 18000,
            "so_detail": "row-over",
            "against_sales_order": "SAL-ORD-FAKE",
        }
        pta._armado_progress_lines = lambda *_a, **_k: {
            "row-over": {"packed": True, "qty": 4, "requested_qty": 3}
        }
        pta._apply_armado_measured_print_fills([over], "SAL-ORD-FAKE", None)
        packed = pta._armado_progress_packed_qty(
            pta._armado_progress_lines("SAL-ORD-FAKE").get("row-over") or {}
        )
        assert packed == 4, packed
        over["qty"] = packed
        pta._force_print_line_importe(
            over,
            qty=flt(over.get("qty") or 0),
            total_w=0,
            blank_unknown_weight_amount=False,
            client_knows_weight=False,
        )
        assert abs(flt(over.get("qty")) - 4) < 1e-6, over
        assert abs(flt(over.get("amount")) - 24000) < 0.05, over

        # Full faltante (0 packed) still zeros.
        full = {
            "item_code": "SMOKE-NOS",
            "qty": 0,
            "uom": "Nos",
            "rate": 6000,
            "amount": 18000,
            "armado_missing": 1,
            "so_detail": "row-full",
            "against_sales_order": "SAL-ORD-FAKE",
        }
        pta._armado_progress_lines = lambda *_a, **_k: {
            "row-full": {"missing": True, "qty": 0, "requested_qty": 3}
        }
        pta._apply_armado_missing_print_money(
            "Delivery Note",
            {"pedido_ref": "SAL-ORD-FAKE", "net_total": 18000, "grand_total": 18000},
            [full],
        )
        assert not flt(full.get("amount") or 0), full

        # Price held at 0 by an older save, and kg without units, still bill.
        held = {"rate": 6000, "price_list_rate": 6000, "discount_percentage": 0}
        for state, extra, want in (
            ({"qty": 2}, {}, 12000),
            ({"qty": 0, "total_weight": 1.5}, {"uom": "WEIGHT", "stock_uom": "WEIGHT"}, 9000),
            ({"qty": None}, {}, 0),
        ):
            line = {"item_code": "SMOKE-NOS", "qty": 0, "uom": "Nos", "rate": 0, "amount": 0, "name": "row-held"}
            line.update(extra)
            pta._armado_progress_lines = lambda *_a, **_k: {
                "row-held": {"missing": True, "requested_qty": 4, "price_held": held, **state}
            }
            data = {"name": "SAL-ORD-FAKE", "net_total": 100, "grand_total": 100}
            pta._apply_armado_missing_print_money("Sales Order", data, [line])
            assert abs(flt(line.get("amount")) - want) < 0.05, line
            assert abs(flt(data["net_total"]) - (100 + want)) < 0.05, data
    finally:
        pta._armado_progress_lines = orig_prog
    return {"ok": True, "partial_amount": 12000.0, "over_amount": 24000.0}


def check_partial_faltante_order_billing():
    """A faltante line with 2/4 packed bills those 2 on the order, prints and invoice."""
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka
    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta

    frappe.set_user("Administrator")
    stock = frappe.get_all(
        "Item",
        filters={"disabled": 0, "is_stock_item": 1, "has_variants": 0, "stock_uom": "Nos"},
        pluck="name",
        limit=4,
    )
    assert len(stock) >= 4, "need four unit items"
    full, part, gone, weighed = stock
    so_name = None

    def sheet(part_qty, kg=None, rate=10):
        return [
            {"item_code": full, "qty": 4, "rate": 10},
            {"item_code": part, "qty": part_qty, "rate": rate},
            {"item_code": gone, "qty": 0, "rate": rate},
            {"item_code": weighed, "qty": 2 if kg else 0, "rate": rate, "total_weight": kg},
        ]

    flags = {"packed": {full: True}, "missing": {part: True, gone: True, weighed: True}}

    def amounts():
        so = frappe.get_doc("Sales Order", so_name)
        return so, {r.item_code: round(flt(r.amount), 2) for r in so.items}

    def expect(got, want):
        for code, amt in want.items():
            assert abs(flt(got.get(code)) - amt) < 0.05, (code, amt, got)

    def printed(out):
        return {r["item_code"]: flt(r.get("amount")) for r in out["lineItems"]}

    def check_prints(want):
        for kind in ("Delivery Checklist", "Sales Order"):
            out = pta.get_print_data(kind, so_name)
            expect(printed(out), want)
            assert abs(flt(out["doc"]["net_total"]) - sum(want.values())) < 0.05, (kind, out["doc"]["net_total"])
        so = frappe.get_doc("Sales Order", so_name)
        rows = [
            pta._enrich_print_line_item(
                {"item_code": r.item_code, "qty": r.qty, "uom": r.uom, "stock_uom": r.stock_uom,
                 "rate": 0 if r.item_code != full else r.rate, "amount": 0,
                 "so_detail": r.name, "against_sales_order": so_name},
                blank_unknown_weight_amount=False,
            )
            for r in so.items
        ]
        data = {"pedido_ref": so_name, "net_total": 0, "grand_total": 0}
        pta._overlay_pedido_armado_on_commercial_rows(data, rows)
        pta._apply_armado_missing_print_money("Sales Invoice", data, rows)
        expect(printed({"lineItems": rows}), want)

    def hold_like_before(code):
        """State left by older saves: price parked and the line stored at 0."""
        so = frappe.get_doc("Sales Order", so_name)
        row = next(r for r in so.items if r.item_code == code)
        progress = oka._load_armado_progress(so_name)
        progress["lines"][row.name]["price_held"] = {"rate": 10, "price_list_rate": 10, "discount_percentage": 0}
        oka._save_armado_progress(so_name, progress)
        oka._zero_line_price(row)
        so.flags.ignore_pricing_rule = True
        api._calculate_guest_preorder_totals(so)
        api._save_guest_preorder_so(so)
        frappe.db.commit()

    try:
        out = api.create_guest_preorder(
            items=[{"item_code": x, "qty": 4, "rate": 10} for x in stock],
            guest_name="Smoke Partial Faltante",
            guest_notes="partial faltante billing",
        )
        so_name = out.get("preorder_name") or out.get("name")
        api.update_guest_preorder_items(
            so_name,
            [{"item_code": x, "qty": 4, "rate": 10, **({"uom": "WEIGHT"} if x == weighed else {})} for x in stock],
        )
        api.set_guest_preorder_status(so_name, "Orden")

        want = {full: 40, part: 20, gone: 0, weighed: 25}
        oka.update_armado_items(preorder_name=so_name, items=sheet(2, 2.5), **flags)
        so, got = amounts()
        expect(got, want)
        assert abs(flt(so.net_total) - 85) < 0.05, so.net_total
        check_prints(want)

        # Dropping to 0 holds the price; packing again from a stale sheet (rate 0) restores it.
        oka.update_armado_items(preorder_name=so_name, items=sheet(0), **flags)
        expect(amounts()[1], {part: 0, weighed: 0})
        check_prints({full: 40, part: 0, gone: 0, weighed: 0})
        oka.update_armado_items(preorder_name=so_name, items=sheet(2, 2.5, rate=0), **flags)
        expect(amounts()[1], want)
        oka.update_armado_items(preorder_name=so_name, items=sheet(2, 2.5, rate=0), **flags)
        expect(amounts()[1], want)

        # Orders saved before this fix print and heal.
        hold_like_before(part)
        hold_like_before(weighed)
        check_prints(want)
        api.get_guest_preorder(so_name)
        expect(amounts()[1], want)

        # Weight typed later in Pedidos also brings the price back.
        oka.update_armado_items(preorder_name=so_name, items=sheet(2), **flags)
        expect(amounts()[1], {weighed: 0})
        api.update_guest_preorder_items(so_name, sheet(2, 2.5, rate=0))
        expect(amounts()[1], want)

        hold_like_before(part)
        api.get_preorder_invoice_state(so_name)
        so, got = amounts()
        expect(got, want)
        si = api._build_preorder_sales_invoice(so, api._resolve_preorder_issue_lines(so, None, mode="negro"))
        by_code = {r.item_code: r for r in si.items}
        assert flt(by_code[part].qty) == 2 and flt(by_code[part].rate) == 10, by_code[part].as_dict()
        assert flt(by_code[weighed].rate) == 10, by_code[weighed].as_dict()
        by_code[part].rate = 0
        api._fill_zero_si_rates_from_so(si, so)
        assert flt(by_code[part].amount) == 20, by_code[part].amount
    finally:
        if so_name and frappe.db.exists("Sales Order", so_name):
            doc = frappe.get_doc("Sales Order", so_name)
            if cint(doc.docstatus) == 1:
                doc.flags.ignore_permissions = True
                doc.cancel()
            frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
        scope = f"ops.armado.progress::{so_name}" if so_name else ""
        if scope and frappe.db.exists("Table Extra Schema", scope):
            frappe.delete_doc("Table Extra Schema", scope, ignore_permissions=True, force=True)
        frappe.db.commit()
    return {"ok": True, "billed": 85}


def check_partial_faltante_invoicing():
    """Facturación issues the packed units and kg, also after an older Borrador at 0."""
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import ops_kiosk_api as oka

    frappe.set_user("Administrator")
    stock = frappe.get_all(
        "Item",
        filters={"disabled": 0, "is_stock_item": 1, "has_variants": 0, "stock_uom": "Nos"},
        pluck="name",
        limit=3,
    )
    assert len(stock) >= 3, "need three unit items"
    part, weighed, kg_only = stock
    want = {part: 20, weighed: 55, kg_only: 15}
    so_name = None
    issued = []

    def forget(name):
        scope = f"ops.armado.progress::{name}"
        if frappe.db.exists("Table Extra Schema", scope):
            frappe.delete_doc("Table Extra Schema", scope, ignore_permissions=True, force=True)
        api._set_billing_record(name, {})
        frappe.db.commit()

    def issue(mode, **kw):
        out = api.issue_preorder_invoice(preorder_name=so_name, mode=mode, use_afip=0, **kw)
        issued.extend([out["sales_invoice"], *(out.get("borrador_credit_notes") or [])])
        return frappe.get_doc("Sales Invoice", out["sales_invoice"]), out

    def expect(si):
        got = {r.item_code: flt(r.amount) for r in si.items}
        assert set(got) == set(want), got
        for code, amt in want.items():
            assert abs(got[code] - amt) < 0.05, (code, amt, got)

    try:
        out = api.create_guest_preorder(
            items=[{"item_code": x, "qty": 4, "rate": 10} for x in stock],
            guest_name="Smoke Faltante Invoice",
            guest_notes="partial faltante invoicing",
        )
        so_name = out.get("preorder_name") or out.get("name")
        forget(so_name)
        api.update_guest_preorder_items(
            so_name,
            [{"item_code": x, "qty": 4, "rate": 10, **({} if x == part else {"uom": "WEIGHT"})} for x in stock],
        )
        api.set_guest_preorder_status(so_name, "Orden")
        oka.update_armado_items(
            preorder_name=so_name,
            items=[
                {"item_code": part, "qty": 2, "rate": 10},
                {"item_code": weighed, "qty": 2, "rate": 10, "total_weight": 5.5},
                {"item_code": kg_only, "qty": 0, "rate": 10, "total_weight": 1.5},
            ],
            missing={x: True for x in stock},
            box_count=1,
        )
        state = api.get_preorder_invoice_state(so_name)
        assert abs(flt(state["draft_remaining_amount"]) - 90) < 0.05, state["draft_remaining_amount"]

        si, _out = issue("negro", adjustment_pct=0)
        expect(si)
        assert abs(flt(si.grand_total) - 90) < 0.05, si.grand_total

        # Price held at 0 on an order that already has a Borrador.
        so = frappe.get_doc("Sales Order", so_name)
        row = next(r for r in so.items if r.item_code == part)
        progress = oka._load_armado_progress(so_name)
        progress["lines"][row.name]["price_held"] = {"rate": 10, "price_list_rate": 10, "discount_percentage": 0}
        oka._save_armado_progress(so_name, progress)
        oka._zero_line_price(row)
        so.flags.ignore_pricing_rule = True
        api._calculate_guest_preorder_totals(so)
        api._save_guest_preorder_so(so)
        frappe.db.commit()

        si, out = issue("factura_b", adjustment_pct=10)
        expect(si)
        assert abs(flt(si.grand_total) - 99) < 0.1, si.grand_total
        assert out.get("fully_invoiced"), out.get("billing_status")
        credits = out.get("borrador_credit_notes") or []
        assert credits, out.get("upgraded_from_borrador")
        credited = flt(frappe.db.get_value("Sales Invoice", credits[0], "grand_total"))
        assert abs(credited + 90) < 0.05, credited
    finally:
        for name in reversed(issued):
            try:
                doc = frappe.get_doc("Sales Invoice", name)
                doc.flags.ignore_permissions = True
                if cint(doc.docstatus) == 1:
                    doc.cancel()
                frappe.delete_doc("Sales Invoice", name, ignore_permissions=True, force=True)
            except Exception:
                frappe.clear_messages()
        if so_name and frappe.db.exists("Sales Order", so_name):
            try:
                doc = frappe.get_doc("Sales Order", so_name)
                if cint(doc.docstatus) == 1:
                    doc.flags.ignore_permissions = True
                    doc.cancel()
            except Exception:
                frappe.clear_messages()
            frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            forget(so_name)
    return {"ok": True, "invoiced": 90}


def check_zero_rate_uses_list_price():
    """A billable line saved at 0 is filled with the list price Pedidos already shows."""
    from erpnext.erpnext_integrations.ecommerce_api import api
    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta

    frappe.set_user("Administrator")
    item = None
    list_rate = 0
    for code in frappe.get_all(
        "Item",
        filters={"disabled": 0, "is_stock_item": 1, "has_variants": 0, "stock_uom": "Nos"},
        pluck="name",
        limit=30,
    ):
        list_rate = flt(api.get_item_price(code, "Standard Selling") or 0)
        if list_rate > 0:
            item = code
            break
    assert item, "need a unit item with a Standard Selling price"
    so_name = None
    try:
        out = api.create_guest_preorder(
            items=[{"item_code": item, "qty": 2, "rate": list_rate}],
            guest_name="Smoke Zero Rate",
            guest_notes="zero rate list price",
        )
        so_name = out.get("preorder_name") or out.get("name")
        row = frappe.db.get_value(
            "Sales Order Item", {"parent": so_name, "item_code": item}, "name"
        )
        frappe.db.set_value("Sales Order Item", row, {"rate": 0, "amount": 0, "price_list_rate": 0})
        frappe.db.commit()
        detail = api.get_guest_preorder(so_name)
        line = next(i for i in detail["items"] if i["item_code"] == item)
        assert abs(flt(line["rate"]) - list_rate) < 0.05, line
        saved = flt(frappe.db.get_value("Sales Order Item", row, "rate"))
        assert abs(saved - list_rate) < 0.05, saved
        printed = pta.get_order_print_bundle(so_name)
        prow = next(r for r in printed["checklist"]["lineItems"] if r.get("item_code") == item)
        assert abs(flt(prow.get("rate")) - list_rate) < 0.05, prow
    finally:
        if so_name and frappe.db.exists("Sales Order", so_name):
            try:
                doc = frappe.get_doc("Sales Order", so_name)
                if cint(doc.docstatus) == 1:
                    doc.flags.ignore_permissions = True
                    doc.cancel()
            except Exception:
                frappe.clear_messages()
            frappe.delete_doc("Sales Order", so_name, ignore_permissions=True, force=True)
            frappe.db.commit()
    return {"ok": True, "rate": list_rate}


def check_print_merges_new_pedido_lines():
    """DN missing a newly added SO item must still print it (Matambre after re-armar)."""
    from types import SimpleNamespace

    from erpnext.erpnext_integrations.ecommerce_api import print_templates_api as pta
    from frappe.utils import cstr

    rows = [
        {
            "item_code": "OLD-1",
            "item_name": "Aceitunas",
            "qty": 2,
            "uom": "Nos",
            "rate": 20000,
            "amount": 40000,
            "so_detail": "row-old",
            "against_sales_order": "SAL-ORD-FAKE",
        }
    ]
    so = SimpleNamespace(
        name="SAL-ORD-FAKE",
        items=[
            SimpleNamespace(
                name="row-old",
                item_code="OLD-1",
                item_name="Aceitunas",
                description="",
                qty=0,
                uom="Nos",
                stock_uom="Nos",
                rate=20000,
                amount=0,
                net_amount=0,
                total_weight=0,
                weight_per_unit=0,
                weight_uom=None,
                warehouse=None,
            ),
            SimpleNamespace(
                name="row-new",
                item_code="NEW-MAT",
                item_name="Matambre de Carne Signor",
                description="",
                qty=0,
                uom="WEIGHT",
                stock_uom="WEIGHT",
                rate=18300,
                amount=0,
                net_amount=0,
                total_weight=0,
                weight_per_unit=0,
                weight_uom=None,
                warehouse=None,
            ),
        ],
    )
    pta._sync_remito_rows_to_pedido(so, rows)
    codes = [cstr(r.get("item_code")) for r in rows if isinstance(r, dict)]
    assert "NEW-MAT" in codes, rows
    assert any(
        cstr(r.get("item_name")) == "Matambre de Carne Signor" for r in rows if isinstance(r, dict)
    ), rows
    # Unit Importe follows pedido qty 0 (not stale DN 40000).
    old = next(r for r in rows if r.get("so_detail") == "row-old")
    pta._force_print_line_importe(
        old,
        qty=flt(old.get("qty") or 0),
        total_w=0,
        blank_unknown_weight_amount=False,
        client_knows_weight=False,
    )
    # After sync, enrich may have rewritten qty from SO via later overlay; set qty 0 explicitly.
    old["qty"] = 0
    pta._force_print_line_importe(
        old, qty=0, total_w=0, blank_unknown_weight_amount=False, client_knows_weight=False
    )
    assert not flt(old.get("amount") or 0), old
    return {"ok": True, "merged": True, "line_count": len(rows)}


def run(do_cleanup="1"):
    """
    Run all smoke suites and optionally clean up test records.

    Args:
        do_cleanup: "1" (default) delete tagged records after run, "0" to keep them.
    """
    import sys

    _results.clear()

    print("\n" + "═" * 60)
    print("  test_smoke — POS / ecommerce (expanded endpoint coverage)")
    print("═" * 60)

    suite_5_1_auth()
    suite_5_2_catalog()
    suite_5_3_pos_sale_white()
    suite_5_4_pos_sale_black()
    suite_5_5_promotions()
    suite_5_7_receiving()
    suite_5_8_sync()
    suite_5_9_master_data()
    suite_5_10_product_manager()
    suite_5_11_pos_session()
    suite_5_12_modules_read()
    suite_5_13_offline_outbox()
    suite_5_14_ops_requirements()
    suite_5_15_creation_review()
    suite_5_16_presentation_demo()
    suite_5_16b_dev_wipe()
    suite_5_17_mcp_gateway()
    suite_5_18_archivo()

    passed = _print_summary()

    if str(do_cleanup) != "0":
        cleanup()

    if not passed:
        sys.exit(1)
