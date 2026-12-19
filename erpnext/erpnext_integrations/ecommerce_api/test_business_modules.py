"""Empresa → Módulos smoke: presets, permission filtering, mesas QR, carta, kiosk, PedidosYa.

Run: bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_business_modules.run

Every test restores the tenant's module choice and removes what it created.
"""

from __future__ import annotations

import json

import frappe
from frappe.utils import cint

from erpnext.erpnext_integrations.ecommerce_api import business_modules as bm

PROBE_LOCATION = "SmokeModulesResto"
PROBE_ORDER = "SMOKE-PY-1"


def _modules_raw():
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _load_raw

	return (_load_raw() or {}).get("modules")


def _restore_modules(raw):
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _load_raw, _save_raw

	data = _load_raw() or {}
	if raw is None:
		data.pop("modules", None)
	else:
		data["modules"] = raw
	_save_raw(data)
	bm.clear_cache()


def _save(**settings):
	from erpnext.erpnext_integrations.ecommerce_api.company_settings import save_company_settings

	out = save_company_settings(settings=settings)
	bm.clear_cache()
	return out


def _order_tags(so: str) -> str:
	from erpnext.erpnext_integrations.ecommerce_api.api import _guest_preorder_tag_fieldname

	return frappe.db.get_value("Sales Order", so, _guest_preorder_tag_fieldname() or "terms") or ""


def _cleanup():
	for name in frappe.get_all(
		"ECommerce Floor Map", filters={"location_name": PROBE_LOCATION}, pluck="name", ignore_permissions=True
	):
		frappe.delete_doc("ECommerce Floor Map", name, ignore_permissions=True, force=True)
	frappe.db.commit()


def test_presets_round_trip_and_dirty():
	r = _save(enabled_modules=bm.PRESETS["restaurant"], qr_menu_allow_order=0)
	assert r["module_preset"] == "restaurant", r.get("module_preset")
	assert r["qr_menu_allow_order"] is False
	assert "armado" not in r["enabled_modules"] and "qr_menu" in r["enabled_modules"]
	# Unknown ids stripped, comma strings accepted, garbage never 500s.
	r = _save(enabled_modules='["pos","nope","crm"]')
	assert r["enabled_modules"] == ["pos", "crm"], r["enabled_modules"]
	r = _save(enabled_modules="pos,products")
	assert r["enabled_modules"] == ["pos", "products"]
	for dirty in (None, "null", "", {"x": 1}, 7):
		r = _save(enabled_modules=dirty)
		assert r["module_preset"] == "bazar", (dirty, r["module_preset"])
	r = _save(enabled_modules=[])
	assert r["enabled_modules"] == [] and r["module_preset"] == "custom"
	r = _save(menu_kiosk_video_url="javascript:alert(1)")
	assert r["menu_kiosk_video_url"] == ""


def test_new_catalog_page_defaults_by_bazar_rule():
	# Saved before a page existed → Store pages appear, Restaurant pages stay off.
	section = {"enabled": ["pos", "crm"], "known": ["pos", "crm", "armado"]}
	eff = bm.resolve_enabled(section)
	assert "armado" not in eff, "known + unticked must stay off"
	assert "receiving" in eff, "unknown Store page → Bazar default on"
	assert "qr_menu" not in eff, "unknown Restaurant page → off"


def test_other_settings_saves_keep_stored_module_shape():
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
		_load_raw,
		_normalize_bundle,
		_save_raw,
		get_shop_ui_settings,
	)

	_save(enabled_modules=None)
	# Any other settings save re-persists the bundle — must stay "default", not freeze a list.
	_save_raw(_normalize_bundle(_load_raw()))
	stored = _load_raw().get("modules") or {}
	assert "enabled" not in stored and "preset" not in stored, stored
	_save(enabled_modules=bm.PRESETS["services"])
	_save_raw(_normalize_bundle(_load_raw()))
	stored = _load_raw().get("modules") or {}
	assert stored.get("known") and "preset" not in stored, stored
	assert get_shop_ui_settings()["settings"]["modules"]["preset"] == "services"
	# Heal a blob already persisted in the public shape.
	healed = bm.normalize_section({"enabled": list(bm.DEFAULT_ENABLED), "preset": "bazar"})
	assert "enabled" not in healed


def test_permissions_filtered_not_deleted():
	_save(enabled_modules=bm.PRESETS["services"])
	perms = ["ops.armado", "tables.lotes", "tables.products", "sales.see_all", "tables.orders.tag:caja", "log.sections"]
	kept = bm.filter_permission_ids(perms)
	assert "ops.armado" not in kept and "tables.lotes" not in kept and "log.sections" not in kept, kept
	assert {"tables.products", "sales.see_all", "tables.orders.tag:caja"} <= set(kept), kept
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import list_app_permissions

	cat = list_app_permissions()
	ids = {p["id"] for p in cat["permissions"]}
	assert "ops.armado" not in ids and "ops.armado" in cat["hidden_by_modules"]
	assert "tools.settings" in ids and "ops.preventa" in ids
	_save(enabled_modules=None)
	cat = list_app_permissions()
	assert "ops.armado" in {p["id"] for p in cat["permissions"]} and not cat["hidden_by_modules"]


def _probe_floor():
	from erpnext.erpnext_integrations.ecommerce_api.floor_map_api import save_floor_map

	secs = [
		{"id": "smk-t1", "name": "Mesa 1", "code": "M1", "x": 0, "y": 0, "width": 40, "height": 40, "color": "#111"},
		{"id": "smk-t2", "name": "Mesa 2", "code": "M2", "x": 60, "y": 0, "width": 40, "height": 40, "color": "#111"},
	]
	res = save_floor_map(PROBE_LOCATION, "PB", json.dumps(secs), "[]", map_kind="restaurant")
	stored = json.loads(frappe.db.get_value("ECommerce Floor Map", res["floor_id"], "sections_data"))
	return res["floor_id"], stored


def test_mesas_tokens_stable_and_scoped():
	from erpnext.erpnext_integrations.ecommerce_api.floor_map_api import get_floors, save_floor_map

	_save(enabled_modules=bm.PRESETS["restaurant"])
	fid, stored = _probe_floor()
	tokens = [s["qr_token"] for s in stored]
	assert len(set(tokens)) == 2 and all(tokens)
	# Rename + resave without tokens (editor never sends them) → same token.
	save_floor_map(
		PROBE_LOCATION,
		"PB",
		json.dumps([{"id": "smk-t1", "name": "Mesa Uno", "code": "M1", "x": 0, "y": 0, "width": 40, "height": 40, "color": "#111"}]),
		"[]",
		map_kind="restaurant",
	)
	again = json.loads(frappe.db.get_value("ECommerce Floor Map", fid, "sections_data"))
	assert again[0]["qr_token"] == tokens[0]
	assert fid not in {f["id"] for f in get_floors()["floors"]}, "mesas leaked into warehouse maps"
	assert fid in {f["id"] for f in get_floors(kind="restaurant")["floors"]}


def test_menu_context_order_toggle_and_table():
	from erpnext.erpnext_integrations.ecommerce_api import menu_api

	_save(enabled_modules=bm.PRESETS["restaurant"], qr_menu_allow_order=1)
	fid, stored = _probe_floor()
	tok = stored[0]["qr_token"]
	ctx = menu_api.get_menu_context(m=tok)
	assert ctx["enabled"] and ctx["allow_order"] and ctx["table"]["label"] == "Mesa 1", ctx
	assert menu_api.get_menu_context(m="zz-bad")["table_token_invalid"] is True
	assert menu_api.get_menu_context(m="null")["table_token_invalid"] is False
	_save(qr_menu_allow_order=0)
	assert menu_api.get_menu_context()["allow_order"] is False
	_save(enabled_modules=bm.PRESETS["bazar"])
	assert menu_api.get_menu_context(m=tok) == {"enabled": False}
	assert menu_api.get_menu_board()["enabled"] is False


def test_menu_board_and_print_source():
	from erpnext.erpnext_integrations.ecommerce_api import menu_api
	from erpnext.erpnext_integrations.ecommerce_api.print_templates_api import get_doctype_fields, get_print_data

	_save(enabled_modules=bm.PRESETS["restaurant"])
	board = menu_api.get_menu_board(limit="5")
	assert board["enabled"] and len(board["items"]) <= 5
	for it in board["items"]:
		assert it["rate"] > 0 and it["item_code"]
	assert menu_api.get_menu_board(limit="null")["enabled"]
	f = get_doctype_fields("Menu")
	assert f["childTableFieldname"] == "items" and any(c["fieldname"] == "price_display" for c in f["childTableFields"])
	pd = get_print_data("Menu", "anything")
	assert isinstance(pd["lineItems"], list) and "company_name" in pd["doc"]


def _check_menu_targets(menu_api, pid, pdf_url, fails, b64):
	"""One QR switches between live prices, its PDF and a link without losing any of them."""
	from unittest.mock import patch

	from erpnext.erpnext_integrations.ecommerce_api import menu_live_pdf

	opens = lambda qr=pid: menu_api.get_menu_pdf(qr)["url"]  # noqa: E731
	for bad in ("", "null", "javascript:alert(1)", "//evil.com", "/\\evil.com", "http://", "https://a b.com", "https://javascript:alert(1)", "https://word", 7, {}):
		assert fails(pdf_id=pid, target="link", link=bad), bad
	for bad in ("", "null", "other", 7, [], "live"):  # no live version stored yet
		assert fails(pdf_id=pid, target=bad), bad
	assert fails(pdf_id=pid, target="link"), "a link target needs a link"
	assert opens() == pdf_url, "refused changes must not move the QR"

	menu_api.save_menu_pdf(pdf_id=pid, target="link", link=" https://example.com/promo?a=1 ")
	assert opens() == "https://example.com/promo?a=1"
	assert fails(pdf_id=pid, link=f"https://shop.test/menu/pdf/{pid}"), "a QR must not open itself"
	menu_api.save_menu_pdf(pdf_id=pid, target="pdf")
	assert opens() == pdf_url

	pdfs = menu_api._menu_pdfs()
	next(p for p in pdfs if p["id"] == pid).update(layout="/private/files/l.json")
	menu_api._store_menu_pdfs(pdfs)
	with patch.object(menu_live_pdf, "current_url", return_value="/files/live.pdf"):
		assert opens() == pdf_url, "adding a live version must not override a chosen PDF"
		menu_api.save_menu_pdf(pdf_id=pid, target="live")
		assert opens() == "/files/live.pdf"
		menu_api.save_menu_pdf(pdf_id=pid, title="Otro")
		assert opens() == "/files/live.pdf"
		menu_api.save_menu_pdf(pdf_id=pid, filedata=b64("new"))
		assert opens() not in (pdf_url, "/files/live.pdf"), "an upload shows the new file"
		menu_api.save_menu_pdf(pdf_id=pid, target="live")
		assert opens() == "/files/live.pdf", "live prices survive an upload"
	row = next(p for p in menu_api._menu_pdfs() if p["id"] == pid)
	assert row["link"] == "https://example.com/promo?a=1", "the link stays stored"

	other = menu_api.save_menu_pdf(title="B", filedata=b64("b"), target="link", link=f"/menu/pdf/{pid}")["id"]
	try:
		assert opens(other) == f"/menu/pdf/{pid}"
		assert fails(pdf_id=pid, target="link", link=f"/menu/pdf/{other}"), "two QRs must not loop"
	finally:
		menu_api.delete_menu_pdf(other)


def test_menu_pdf_keeps_address_when_replaced():
	import base64
	import io

	from pypdf import PdfWriter

	from erpnext.erpnext_integrations.ecommerce_api import menu_api, shop_ui_settings

	def b64(tag):
		# A real PDF: Frappe parses every PDF it stores.
		out, pdf = io.BytesIO(), PdfWriter()
		pdf.add_blank_page(width=72, height=72)
		pdf.add_metadata({"/Title": tag})
		pdf.write(out)
		return "data:application/pdf;base64," + base64.b64encode(out.getvalue()).decode()

	damaged = "data:application/pdf;base64," + base64.b64encode(b"%PDF-1.4 cut short").decode()

	def fails(**kw):
		try:
			menu_api.save_menu_pdf(**kw)
		except (frappe.ValidationError, frappe.PermissionError):
			return True
		return False

	real_gate = shop_ui_settings._require_settings_staff
	pid = None
	_save(enabled_modules=bm.PRESETS["restaurant"])
	before = len(menu_api._menu_pdfs())
	assert fails(title="x", filedata=b64("anon")), "upload must need a signed-in staff user"
	shop_ui_settings._require_settings_staff = lambda: None
	try:
		for dirty in (None, "", "null", 7, "bm90IGEgcGRm", damaged):
			assert fails(title="x", filedata=dirty), dirty
		assert fails(pdf_id="nope", filedata=b64("x"))
		pid = menu_api.save_menu_pdf(title="Almuerzo", filedata=b64(frappe.generate_hash()))["id"]
		first = menu_api.get_menu_pdf(pid)
		assert first["enabled"] and first["title"] == "Almuerzo", first
		menu_api.save_menu_pdf(pdf_id=pid, filedata=b64(frappe.generate_hash()))
		second = menu_api.get_menu_pdf(pid)
		assert second["url"] != first["url"] and second["title"] == "Almuerzo", second
		assert not frappe.db.exists("File", {"file_url": first["url"]}), "old file must be removed"
		# Other module settings saves must not drop the PDFs.
		_save(qr_menu_allow_order=0)
		assert menu_api.get_menu_pdf(pid)["url"] == second["url"]
		assert menu_api.get_menu_pdf("null") == {"enabled": False}
		_check_menu_targets(menu_api, pid, second["url"], fails, b64)
		_save(enabled_modules=bm.PRESETS["bazar"])
		assert menu_api.get_menu_pdf(pid) == {"enabled": False}
	finally:
		if pid:
			menu_api.delete_menu_pdf(pid)
		shop_ui_settings._require_settings_staff = real_gate
	assert len(menu_api._menu_pdfs()) == before


def test_image_search_uses_full_name():
	from erpnext.image_search.queue_manager import _compose_image_search_query as q

	assert q("", "Agua Villavicencio 水", "779") == "Agua Villavicencio 水"
	assert q("", "Albóndigas de mariscos (6u.) 铁板串烧海鲜丸", None) == "Albóndigas de mariscos 铁板串烧海鲜丸"
	assert q("", "Carne al comino - res", None) == "Carne al comino res"
	assert q("Tsingtao", "Cerveza Tsingtao", None) == "Cerveza Tsingtao"
	assert q("Corona", "Cerveza", None) == "Corona Cerveza"
	assert q("", "", "7790001") == "7790001"
	assert q("Corona", "", "7790001") == "Corona 7790001"
	assert q(None, None, None) == ""
	assert len(q("", "palabra " * 40, None)) <= 120


def test_live_menu_pdf_prices():
	from unittest.mock import patch

	from erpnext.erpnext_integrations.ecommerce_api import item_pricing, menu_live_pdf

	assert menu_live_pdf.slot_label([18000, 18000]) == "$18,000"
	assert menu_live_pdf.slot_label([18000, 19000]) == "$18,000+"
	assert menu_live_pdf.slot_label([1234.5]) == "$1,234.50"
	assert menu_live_pdf.slot_label([0, None]) == "–"

	layout = {
		"price_lists": ["cash", "other"],
		"slots": [
			{"items": ["A", "B"], "pair": True},
			{"items": ["D"], "pair": False},
			{"items": ["E"], "pair": False},
			{"items": ["OFF"], "pair": True},
			{"items": ["F"], "pair": True},
		],
	}
	rates = {
		"cash": {"A": 100, "B": 100, "D": 40, "E": 40, "F": 70, "OFF": 9},
		"other": {"A": 150, "B": 160, "D": 40, "E": 50, "OFF": 9},
	}
	with (
		patch.object(frappe, "get_all", return_value=["A", "B", "D", "E", "F"]),
		patch.object(
			item_pricing,
			"effective_item_rates",
			lambda codes, pl: {c: r for c, r in rates[pl].items() if c in codes},
		),
	):
		texts = menu_live_pdf.slot_texts(layout)
	assert texts == [["$100", "$150+"], ["$40"], ["$40", "$50"], ["–"], ["$70", "$70"]], texts

	base = {"id": "a1", "title": "M", "url": "/files/m.pdf"}
	assert bm.normalize_menu_pdfs([{**base, "layout": "/private/files/l.json"}])[0]["layout"]
	# Rows saved before the selector keep opening what they opened.
	assert bm.normalize_menu_pdfs([{**base, "layout": "/private/files/l.json"}])[0]["target"] == "live"
	assert bm.normalize_menu_pdfs([base])[0]["target"] == "pdf"
	assert bm.normalize_menu_pdfs([{**base, "target": "link", "link": "javascript:x"}])[0]["target"] == "pdf"
	for bad in ("/files/l.json", "/private/files/../../site_config.json", None, 7):
		assert "layout" not in bm.normalize_menu_pdfs([{**base, "layout": bad}])[0], bad


def test_pedidosya_webhook_creates_dedupes_and_guards():
	from erpnext.erpnext_integrations.ecommerce_api import delivery_platforms_api as dp
	from erpnext.erpnext_integrations.ecommerce_api import menu_api

	saved = dp._load()
	try:
		_save(enabled_modules=bm.PRESETS["restaurant"])
		dp.save_pedidosya_settings(client_id="cid", client_secret="sec", vendor_id="v1", enabled="true")
		row = dp._pedidosya()
		assert row["client_secret_enc"] != "sec", "secret must be encrypted at rest"
		pub = dp.get_delivery_platforms()["channels"][0]["settings"]
		assert pub["client_secret_set"] and "client_secret_enc" not in pub
		key = row["webhook_token"]
		items = menu_api.menu_items(limit=1)["items"]
		code = items[0]["item_code"] if items else "NOPE"
		payload = {
			"orderId": PROBE_ORDER,
			"token": "platform-token-field",
			"products": [
				{"integrationCode": code, "name": "Plato", "quantity": 2, "unitPrice": 10},
				{"integrationCode": "NOT-A-SKU", "name": "Misterio", "quantity": 1, "comment": "sin sal"},
			],
			"customer": {"firstName": "Ana", "lastName": "Smoke", "mobilePhone": ""},
		}
		assert dp.pedidosya_webhook(key="wrong", **payload)["ok"] is False
		frappe.local.response["http_status_code"] = 200
		res = dp.pedidosya_webhook(key=key, **payload)
		assert res["ok"] and res["preorder_name"], res
		so = res["preorder_name"]
		remarks = _order_tags(so)
		assert "PedidosYa #" in remarks and "order_tag:pedidosya" in remarks, remarks
		assert dp.pedidosya_webhook(key=key, **payload).get("duplicate") is True
		assert dp.pedidosya_webhook(key=key, products="null")["ok"] is False  # no order id
		frappe.delete_doc("Sales Order", so, ignore_permissions=True, force=True)
		_save(enabled_modules=bm.PRESETS["bazar"])
		assert dp.pedidosya_webhook(key=key, **payload)["reason"] == "disabled"
	finally:
		dp._save(saved)


def test_guest_order_from_table_qr_stamps_mesa():
	from erpnext.erpnext_integrations.ecommerce_api import menu_api
	from erpnext.erpnext_integrations.ecommerce_api.api import create_guest_preorder

	_save(enabled_modules=bm.PRESETS["restaurant"])
	fid, stored = _probe_floor()
	items = menu_api.menu_items(limit=1)["items"]
	if not items:
		return
	res = create_guest_preorder(
		items=[{"item_code": items[0]["item_code"], "qty": 1}],
		guest_name="Smoke Mesa",
		send_client_pin=0,
		restaurant_table=stored[1]["qr_token"],
	)
	so = res["preorder_name"]
	try:
		assert (res.get("restaurant_table") or {}).get("label") == "Mesa 2", res.get("restaurant_table")
		assert frappe.db.get_value("Sales Order", so, "custom_restaurant_table") == "Mesa 2"
		assert "Mesa 2" in _order_tags(so)
		# Stale token → order still created, no mesa.
		res2 = create_guest_preorder(
			items=[{"item_code": items[0]["item_code"], "qty": 1}],
			guest_name="Smoke Mesa",
			send_client_pin=0,
			restaurant_table="stale",
		)
		assert not res2.get("restaurant_table")
		frappe.delete_doc("Sales Order", res2["preorder_name"], ignore_permissions=True, force=True)
	finally:
		frappe.delete_doc("Sales Order", so, ignore_permissions=True, force=True)


def run():
	tests = [
		test_presets_round_trip_and_dirty,
		test_new_catalog_page_defaults_by_bazar_rule,
		test_other_settings_saves_keep_stored_module_shape,
		test_permissions_filtered_not_deleted,
		test_mesas_tokens_stable_and_scoped,
		test_menu_context_order_toggle_and_table,
		test_menu_board_and_print_source,
		test_menu_pdf_keeps_address_when_replaced,
		test_live_menu_pdf_prices,
		test_image_search_uses_full_name,
		test_pedidosya_webhook_creates_dedupes_and_guards,
		test_guest_order_from_table_qr_stamps_mesa,
	]
	original = _modules_raw()
	failed = []
	try:
		for fn in tests:
			_cleanup()
			try:
				fn()
				print(f"PASS  {fn.__name__}")
			except Exception as e:
				frappe.db.rollback()
				failed.append((fn.__name__, repr(e)))
				print(f"FAIL  {fn.__name__}: {e!r}")
			finally:
				_restore_modules(original)
				_cleanup()
	finally:
		_restore_modules(original)
		frappe.db.commit()
	print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
	return {
		"passed": len(tests) - len(failed),
		"failed": len(failed),
		"failures": failed,
		"total": len(tests),
		"ok": cint(not failed),
	}
