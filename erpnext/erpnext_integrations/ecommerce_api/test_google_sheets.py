"""Google Sheets publisher against an in-memory fake of the Sheets API.

Real ERP data is read; the settings doc is restored afterwards.
Run: bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_google_sheets.run
"""

from __future__ import annotations

import re
import traceback
from unittest.mock import patch
from urllib.parse import unquote

import frappe
from frappe.utils import cstr, flt

from erpnext.erpnext_integrations.ecommerce_api import google_sheets_api as api
from erpnext.erpnext_integrations.ecommerce_api import google_sheets_client as gc

SHEET_ID = "1TestSheetAbCdEfGhIjKlMnOpQrStUv"
EMAIL = "sync@test.invalid"


def _col(letters: str) -> int:
	n = 0
	for ch in letters:
		n = n * 26 + ord(ch) - 64
	return n


class FakeGoogle:
	"""Just enough of spreadsheets.get / batchUpdate / values for the client."""

	def __init__(self):
		self.sheets = [self._sheet(0, "Productos", 5, 3)]  # the client's own tab, same name as ours
		self.sheets[0]["cells"] = {(1, 1): "mine"}
		self.fail_put_at = None
		self.puts = 0
		self.viewer = False

	@staticmethod
	def _sheet(sid, title, rows, cols):
		return {"id": sid, "title": title, "rows": rows, "cols": cols, "cells": {}, "meta": [], "protected": []}

	def by_id(self, sid):
		return next(s for s in self.sheets if s["id"] == sid)

	def grid(self, title):
		s = next(s for s in self.sheets if s["title"] == title)
		last = max((r for (r, _c), v in s["cells"].items() if v != ""), default=0)
		return [[s["cells"].get((r, c), "") for c in range(1, s["cols"] + 1)] for r in range(1, last + 1)]

	def _range(self, a1):
		title, c1, r1, c2, r2 = re.fullmatch(r"'(.+)'!([A-Z]+)(\d+):([A-Z]+)(\d+)", a1).groups()
		sheet = next(s for s in self.sheets if s["title"] == title.replace("''", "'"))
		r2, c2 = int(r2), _col(c2)
		assert r2 <= sheet["rows"] and c2 <= sheet["cols"], f"{a1} exceeds the grid"
		return sheet, int(r1), _col(c1), r2, c2

	def request(self, method, path="", params=None, body=None):
		if method == "GET" and "title" in params["fields"] and "sheets" not in params["fields"]:
			return {"properties": {"title": "Test"}}
		if method == "GET":
			return {
				"sheets": [
					{
						"properties": {
							"sheetId": s["id"],
							"title": s["title"],
							"gridProperties": {"rowCount": s["rows"], "columnCount": s["cols"]},
						},
						"developerMetadata": s["meta"],
						"protectedRanges": s["protected"],
					}
					for s in self.sheets
				]
			}
		if path == ":batchUpdate":
			if self.viewer:
				frappe.throw("No access", gc.GoogleSheetsError)
			for req in body["requests"]:
				((kind, arg),) = req.items()
				if kind == "addSheet":
					p = arg["properties"]
					g = p["gridProperties"]
					self.sheets.append(self._sheet(p["sheetId"], p["title"], g["rowCount"], g["columnCount"]))
				elif kind == "createDeveloperMetadata":
					m = arg["developerMetadata"]
					self.by_id(m["location"]["sheetId"])["meta"].append(m)
				elif kind == "addProtectedRange":
					p = arg["protectedRange"]
					assert p["editors"]["users"] == [EMAIL] and p["warningOnly"] is False
					self.by_id(p["range"]["sheetId"])["protected"].append(p)
				elif kind == "updateSheetProperties":
					p = arg["properties"]
					s = self.by_id(p["sheetId"])
					s["rows"], s["cols"] = p["gridProperties"]["rowCount"], p["gridProperties"]["columnCount"]
			return {}
		if method == "PUT":
			self.puts += 1
			if self.puts == self.fail_put_at:
				frappe.throw("quota", gc.GoogleSheetsError)
			assert params["valueInputOption"] == "RAW"
			sheet, r1, c1, r2, c2 = self._range(unquote(path[len("/values/") :]))
			assert len(body["values"]) == r2 - r1 + 1
			for i, row in enumerate(body["values"]):
				assert len(row) == c2 - c1 + 1 and None not in row
				for j, v in enumerate(row):
					sheet["cells"][(r1 + i, c1 + j)] = v
			return {}
		if path == "/values:batchClear":
			for a1 in body["ranges"]:
				sheet, r1, c1, r2, c2 = self._range(a1)
				for key in list(sheet["cells"]):
					if r1 <= key[0] <= r2 and c1 <= key[1] <= c2:
						del sheet["cells"][key]
			return {}
		raise AssertionError(f"unexpected call {method} {path}")


def _row(key):
	return next(t for t in api.get_sheets_settings()["tables"] if t["key"] == key)


def check_parse_id():
	ok = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}"
	for url in (ok, ok + "/edit#gid=0", ok + "?usp=sharing", ok.replace("/d/", "/u/1/d/"), SHEET_ID):
		assert gc.parse_spreadsheet_id(url) == SHEET_ID, url
	for url in (None, "", [], "x", ok.replace("docs.google.com", "docs.google.com.evil.io"), "http://169.254.169.254/"):
		try:
			gc.parse_spreadsheet_id(url)
		except gc.GoogleSheetsError:
			continue
		raise AssertionError(f"accepted {url!r}")


def check_letters():
	assert [gc.column_letter(n) for n in (1, 26, 27, 52, 703)] == ["A", "Z", "AA", "AZ", "AAA"]


def check_products_match_erp(fake):
	api._run_sync(["products"])
	st = _row("products")
	assert st["status"] == "done", st
	grid = fake.grid("Productos (2)")
	head, body = grid[0], grid[1:]
	assert len(body) == st["last_row_count"] > 0
	assert not any("costo" in h.lower() or "cost" in h.lower() for h in head), head
	code_at = {r[0]: r for r in body}
	labels = api._unique_labels(
		[(w.name, w.warehouse_name) for w in frappe.get_all("Warehouse", {"disabled": 0, "is_group": 0}, ["name", "warehouse_name"])]
	)
	checked = 0
	for b in frappe.get_all("Bin", {"actual_qty": ["!=", 0]}, ["item_code", "warehouse", "actual_qty"], limit=200):
		if b.item_code in code_at and b.warehouse in labels:
			got = code_at[b.item_code][head.index(f"Stock · {labels[b.warehouse]}")]
			assert flt(got) == flt(b.actual_qty), (b, got)
			checked += 1
	assert checked, "no stock on this site to compare"
	stock_cols = [i for i, h in enumerate(head) if h.startswith("Stock · ")]
	for r in body:
		assert abs(sum(r[i] for i in stock_cols) - r[head.index("Stock total")]) < 1e-3, r
	priced = 0
	for p in frappe.get_all("Item Price", {"selling": 1}, ["item_code", "price_list"], limit=200):
		col = f"Precio · {p.price_list}"
		if p.item_code in code_at and col in head:
			want = frappe.db.sql(
				"select max(price_list_rate) from `tabItem Price` where item_code=%s and price_list=%s and selling=1",
				(p.item_code, p.price_list),
			)[0][0]
			assert flt(code_at[p.item_code][head.index(col)]) == flt(want), p
			priced += 1
	assert priced, "no prices on this site to compare"


def check_foreign_tab_untouched(fake):
	assert fake.by_id(0)["cells"] == {(1, 1): "mine"} and not fake.by_id(0)["protected"]


def check_customers_orders(fake):
	api._run_sync(["customers", "orders"])
	assert _row("customers")["status"] == _row("orders")["status"] == "done"
	assert _row("customers")["last_row_count"] == frappe.db.count("Customer")
	secrets = set()
	for field in ("custom_client_access_pin", "custom_client_password_hash"):
		if frappe.db.has_column("Customer", field):
			secrets |= {cstr(v) for v in frappe.get_all("Customer", {field: ["!=", ""]}, pluck=field) if v}
	cells = {cstr(v) for row in fake.grid("Clientes") for v in row}
	assert not secrets & cells, "a customer PIN / hash was exported"


def _with_export(headers, rows):
	return patch.dict(api.EXPORTERS, {"products": ("Productos", lambda company=None: (headers, rows))})


def check_shrink_and_raw(fake):
	with _with_export(["A", "B", "C"], [[f"x{i}", i, None] for i in range(4500)]):
		api._run_sync(["products"])
	assert len(fake.grid("Productos (2)")) == 4501
	with _with_export(["A", "B"], [["=1+1", "007"], [None, 0]]):
		api._run_sync(["products"])
	trimmed = [r[:2] for r in fake.grid("Productos (2)")]
	assert trimmed == [["A", "B"], ["=1+1", "007"], ["", 0]], trimmed
	assert all(v == "" for r in fake.grid("Productos (2)") for v in r[2:])


def check_empty_table(fake):
	with _with_export(["A"], []):
		api._run_sync(["products"])
	assert [r[0] for r in fake.grid("Productos (2)")] == ["A"]


def check_failure_keeps_data(fake):
	with _with_export(["A"], [["old"]]):
		api._run_sync(["products"])
	fake.fail_put_at = fake.puts + 1
	with _with_export(["A"], [["new"]]):
		api._run_sync(["products", "orders"])
	fake.fail_put_at = None
	assert [r[0] for r in fake.grid("Productos (2)")] == ["A", "old"]
	st = _row("products")
	assert st["status"] == "failed" and st["last_error"] == "quota" and st["last_synced_at"], st
	assert _row("orders")["status"] == "done", "one failure must not stop the other tables"


def check_reconnect_reuses_tabs(fake):
	before = len(fake.sheets)
	api.disconnect_sheet()
	assert not api.get_sheets_settings()["connected"]
	api.connect_sheet(f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit")
	api._run_sync(["orders"])
	assert len(fake.sheets) == before


def check_queue_rules(fake):
	with patch.object(frappe, "enqueue") as enqueue:
		out = api.sync_table("orders")
		assert next(t for t in out["tables"] if t["key"] == "orders")["status"] == "queued"
		for call in (lambda: api.sync_table("orders"), api.sync_all_tables, api.disconnect_sheet):
			try:
				call()
			except gc.GoogleSheetsError:
				continue
			raise AssertionError("allowed while a sync is queued")
		assert enqueue.call_count == 1
		# A worker that died must not block the button for ever.
		name = frappe.db.get_value(api.TABLE, {"parent": api.SETTINGS, "table_key": "orders"})
		frappe.db.set_value(api.TABLE, name, "status_at", "2020-01-01 00:00:00")
		assert _row("orders")["status"] == "failed"
		api.sync_table("orders")
	api._run_sync(["orders"])
	api.save_sheets_settings(enabled=0)
	try:
		api.sync_table("orders")
	except gc.GoogleSheetsError:
		pass
	else:
		raise AssertionError("synced while switched off")
	api.save_sheets_settings(enabled=1)


def check_viewer_refused(fake):
	fake.viewer = True
	try:
		api.connect_sheet(SHEET_ID)
	except gc.GoogleSheetsError:
		return
	finally:
		fake.viewer = False
	raise AssertionError("connected without write access")


def check_permission():
	from erpnext.erpnext_integrations.ecommerce_api import employee_api

	calls = [
		api.get_sheets_settings,
		api.save_sheets_settings,
		lambda: api.connect_sheet(SHEET_ID),
		api.disconnect_sheet,
		lambda: api.sync_table("orders"),
		api.sync_all_tables,
	]
	had = getattr(frappe.local, "request", None)
	frappe.local.request = object()
	try:
		for acting, allowed in (("", True), ("someone@test.invalid", False)):
			with (
				patch.object(employee_api, "_acting_username", return_value=acting),
				patch.object(employee_api, "_can_app", return_value=allowed),
			):
				for call in calls:
					try:
						call()
					except frappe.ValidationError as e:
						assert not isinstance(e, gc.GoogleSheetsError), e
					except frappe.PermissionError:
						pass
					else:
						raise AssertionError(f"not gated (acting={acting!r})")
	finally:
		frappe.local.request = had
	assert not employee_api._coarse_allows("Administrator", api.PERMISSION)


def run():
	doc = api._with_rows(api._settings())
	saved = {f: doc.get(f) for f in ("enabled", "spreadsheet_id", "spreadsheet_title", "company")}
	skip = ("name", "creation", "modified")
	saved_rows = [{k: v for k, v in r.as_dict().items() if k not in skip} for r in doc.tables]
	fake = FakeGoogle()

	def init(client, spreadsheet_id):
		client.spreadsheet_id, client.email = spreadsheet_id, EMAIL

	passed, failures = 0, []

	def check(fn, *args):
		nonlocal passed
		try:
			fn(*args)
			passed += 1
			print(f"  PASS {fn.__name__}")
		except Exception:
			frappe.db.rollback()
			failures.append(f"{fn.__name__}: {traceback.format_exc()[-600:]}")
			print(f"  FAIL {failures[-1]}")

	try:
		with (
			patch.object(gc.SheetsClient, "__init__", init),
			patch.object(gc.SheetsClient, "request", lambda _c, *a, **k: fake.request(*a, **k)),
			patch.object(api, "service_email", return_value=EMAIL),
		):
			check(check_parse_id)
			check(check_letters)
			for row in doc.tables:
				row.status, row.enabled = "idle", 1
			api._forget_tabs(doc)
			doc.enabled, doc.spreadsheet_id = 1, None
			doc.save(ignore_permissions=True)
			api.connect_sheet(SHEET_ID)
			for fn in (
				check_products_match_erp,
				check_foreign_tab_untouched,
				check_customers_orders,
				check_shrink_and_raw,
				check_empty_table,
				check_failure_keeps_data,
				check_reconnect_reuses_tabs,
				check_queue_rules,
				check_viewer_refused,
				check_foreign_tab_untouched,
			):
				check(fn, fake)
			check(check_permission)
	finally:
		doc = api._settings()
		doc.update(saved)
		doc.set("tables", saved_rows)
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	return {"passed": passed, "failed": len(failures), "failures": failures}
