"""Settings → Integraciones → Google Sheets: publish ERP tables to one Google Sheet.

One way only (ERP → Sheet) and only when staff click Sync; nothing is read back into
the ERP. Setup: ``local_docs/g016_google_sheets_sync.md``. To add a table, write an
exporter returning ``(headers, rows)`` and register it in ``EXPORTERS``.
"""

from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, cint, cstr, flt, get_datetime, now_datetime, nowdate, strip_html

from erpnext.erpnext_integrations.ecommerce_api.google_sheets_client import (
	GoogleSheetsError,
	SheetsClient,
	parse_spreadsheet_id,
	service_email,
)

SETTINGS = "Ecommerce Google Sheets Settings"
TABLE = "Ecommerce Google Sheets Table"
PERMISSION = "settings.manage_google_sheets"
ORDER_DAYS = 90
JOB_TIMEOUT = 20 * 60
BUSY = ("queued", "running")


# ---------------------------------------------------------------------------
# Exporters: company → (headers, rows). Never add cost prices, PINs or hashes.
# ---------------------------------------------------------------------------


def _unique_labels(names: list[tuple[str, str]]) -> dict[str, str]:
	"""{id: label}, using the id itself when two records share a label."""
	labels = [label for _id, label in names]
	return {i: (label if label and labels.count(label) == 1 else i) for i, label in names}


def _export_products(company=None):
	from erpnext.erpnext_integrations.ecommerce_api.catalog_system_items import is_system_catalog_sku
	from erpnext.erpnext_integrations.ecommerce_api.product_manager import get_product_rows

	price_lists = frappe.get_all(
		"Price List",
		filters={"selling": 1, "enabled": 1},
		pluck="name",
		order_by="name",
		ignore_permissions=True,
	)
	wh_filters = {"disabled": 0, "is_group": 0}
	if company:
		wh_filters["company"] = company
	warehouses = _unique_labels(
		[
			(w.name, w.warehouse_name)
			for w in frappe.get_all(
				"Warehouse",
				filters=wh_filters,
				fields=["name", "warehouse_name"],
				order_by="name",
				ignore_permissions=True,
			)
		]
	)
	stock: dict = {}
	for b in frappe.get_all(
		"Bin", fields=["item_code", "warehouse", "actual_qty"], limit_page_length=0, ignore_permissions=True
	):
		if b.warehouse in warehouses:
			stock.setdefault(b.item_code, {})[b.warehouse] = flt(b.actual_qty)

	headers = ["Código", "Nombre", "Categoría", "Marca", "Código de barras", "Unidad"]
	headers += ["Cant. por pack", "Tamaño", "Medida", "Estado"]
	headers += [f"Precio · {p}" for p in price_lists]
	headers += [f"Stock · {label}" for label in warehouses.values()]
	headers += ["Stock total"]

	rows = []
	for r in get_product_rows(filters={}, page=1, page_length=100000).get("rows") or []:
		code = r.get("client_sku")
		if is_system_catalog_sku(code):
			continue
		qty = [stock.get(code, {}).get(w, 0) for w in warehouses]
		status = "Borrador" if cint(r.get("is_draft")) else ("Activo" if cint(r.get("is_active")) else "Inactivo")
		rows.append(
			[
				code,
				r.get("source_title"),
				r.get("source_category"),
				r.get("brand"),
				r.get("barcode"),
				r.get("stock_uom"),
				r.get("pack_qty"),
				r.get("pack_size"),
				r.get("unit"),
				status,
				*[(r.get("prices") or {}).get(p) for p in price_lists],
				*qty,
				flt(sum(qty), 6),
			]
		)
	return headers, rows


def _plain_address(value) -> str:
	text = strip_html(re.sub(r"<br\s*/?>", "\n", cstr(value), flags=re.I))
	return ", ".join(part.strip() for part in text.splitlines() if part.strip())


def _export_customers(company=None):
	headers = ["Código", "Nombre", "Teléfono", "Email", "CUIT / DNI", "Grupo", "Dirección", "Lista de precios", "Estado"]
	rows = [
		[
			c.name,
			c.customer_name,
			c.mobile_no,
			c.email_id,
			c.tax_id,
			c.customer_group,
			_plain_address(c.primary_address),
			c.default_price_list,
			"Archivado" if cint(c.disabled) else "Activo",
		]
		for c in frappe.get_all(
			"Customer",
			fields=[
				"name",
				"customer_name",
				"mobile_no",
				"email_id",
				"tax_id",
				"customer_group",
				"primary_address",
				"default_price_list",
				"disabled",
			],
			order_by="customer_name",
			limit_page_length=0,
			ignore_permissions=True,
		)
	]
	return headers, rows


def _export_orders(company=None):
	filters = {"docstatus": ["<", 2], "transaction_date": [">=", add_days(nowdate(), -ORDER_DAYS)]}
	if company:
		filters["company"] = company
	headers = ["Número", "Fecha", "Fecha de entrega", "Cliente", "Estado", "Total", "Moneda"]
	rows = [
		[
			o.name,
			o.transaction_date,
			o.delivery_date,
			o.customer_name or o.customer,
			o.status,
			flt(o.grand_total),
			o.currency,
		]
		for o in frappe.get_all(
			"Sales Order",
			filters=filters,
			fields=[
				"name",
				"transaction_date",
				"delivery_date",
				"customer",
				"customer_name",
				"status",
				"grand_total",
				"currency",
			],
			order_by="transaction_date desc, creation desc",
			limit_page_length=0,
			ignore_permissions=True,
		)
	]
	return headers, rows


EXPORTERS = {
	"products": ("Productos", _export_products),
	"customers": ("Clientes", _export_customers),
	"orders": ("Pedidos", _export_orders),
}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _gate() -> None:
	"""Staff with the app permission. Reads too: the shop's proxy route is public."""
	if getattr(frappe.local, "request", None) is None:
		return  # jobs / console / tests
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
		_acting_username,
		_require_app_permission,
	)

	if not _acting_username():
		frappe.throw(_("Sign in as staff to do this"), frappe.PermissionError)
	_require_app_permission(PERMISSION)


def _settings():
	if not frappe.db.exists("DocType", SETTINGS):
		frappe.throw(_("Google Sheets settings are missing. Run bench migrate."), GoogleSheetsError)
	return frappe.get_single(SETTINGS)


def _with_rows(doc):
	"""Settings doc with one saved row per table."""
	have = {r.table_key for r in doc.tables}
	missing = [k for k in EXPORTERS if k not in have]
	for key in missing:
		doc.append("tables", {"table_key": key, "enabled": 1, "status": "idle"})
	if missing:
		doc.save(ignore_permissions=True)
	return doc


def _is_busy(row) -> bool:
	"""Queued or running. A job killed without reporting back stops counting after its timeout."""
	if row.status not in BUSY or not row.status_at:
		return False
	return get_datetime(row.status_at) > add_to_date(now_datetime(), seconds=-(JOB_TIMEOUT + 300))


def _payload(doc) -> dict:
	saved = {r.table_key: r for r in doc.tables}
	tables = []
	for key in EXPORTERS:
		r = saved.get(key) or frappe._dict(enabled=1, status="idle")
		stale = r.status in BUSY and not _is_busy(r)
		tables.append(
			{
				"key": key,
				"enabled": bool(cint(r.enabled)),
				"status": "failed" if stale else (r.status or "idle"),
				"last_synced_at": cstr(r.last_synced_at) or None,
				"last_row_count": cint(r.last_row_count),
				"last_error": _("The last sync did not finish") if stale else (cstr(r.last_error) or None),
				"tab_id": cstr(r.tab_id) or None,
			}
		)
	email = service_email()
	sid = cstr(doc.spreadsheet_id)
	return {
		"enabled": bool(cint(doc.enabled)),
		"configured": bool(email),
		"service_email": email or None,
		"connected": bool(sid),
		"spreadsheet_title": cstr(doc.spreadsheet_title) or None,
		"spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{sid}/edit" if sid else None,
		"order_days": ORDER_DAYS,
		"tables": tables,
	}


def _assert_idle(doc) -> None:
	if any(_is_busy(r) for r in doc.tables):
		frappe.throw(_("A sync is running. Wait for it to finish."), GoogleSheetsError)


@frappe.whitelist(allow_guest=True)
def get_sheets_settings():
	_gate()
	return _payload(_settings())


@frappe.whitelist(allow_guest=True)
def save_sheets_settings(enabled=None, tables=None):
	"""``enabled``: feature switch. ``tables``: {table key: on/off}. Omitted = unchanged."""
	_gate()
	try:
		tables = frappe.parse_json(tables) if isinstance(tables, str) and tables.strip() else tables
	except ValueError:
		frappe.throw(_("tables must be a JSON object"), GoogleSheetsError)
	doc = _with_rows(_settings())
	# Column writes, not doc.save(): a running job updates the status of these same rows.
	if enabled is not None and cstr(enabled).strip().lower() not in ("", "null", "undefined"):
		frappe.db.set_single_value(SETTINGS, "enabled", _check(enabled))
	if isinstance(tables, dict):
		for row in doc.tables:
			if tables.get(row.table_key) is not None:
				frappe.db.set_value(TABLE, row.name, "enabled", _check(tables[row.table_key]))
	frappe.db.commit()
	return _payload(_settings())


def _check(value) -> int:
	return 1 if value is True or cstr(value).strip().lower() in ("1", "true") else 0


@frappe.whitelist(allow_guest=True)
def connect_sheet(url=None):
	"""Link the pasted sheet after checking that we can write to it."""
	_gate()
	spreadsheet_id = parse_spreadsheet_id(url)
	doc = _with_rows(_settings())
	_assert_idle(doc)
	title = SheetsClient(spreadsheet_id).check_access()

	from erpnext.erpnext_integrations.ecommerce_api.company_context import company_scope

	if doc.spreadsheet_id != spreadsheet_id:
		_forget_tabs(doc)
	doc.spreadsheet_id = spreadsheet_id
	doc.spreadsheet_title = title[:140]
	doc.company = company_scope()
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _payload(doc)


@frappe.whitelist(allow_guest=True)
def disconnect_sheet():
	"""Forget the sheet. Its contents stay as they are."""
	_gate()
	doc = _with_rows(_settings())
	_assert_idle(doc)
	_forget_tabs(doc)
	doc.spreadsheet_id = doc.spreadsheet_title = doc.company = None
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _payload(doc)


def _forget_tabs(doc) -> None:
	for row in doc.tables:
		row.update(
			{
				"tab_id": None,
				"status": "idle",
				"status_at": None,
				"last_synced_at": None,
				"last_row_count": 0,
				"last_error": None,
			}
		)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True)
def sync_table(table=None):
	"""Queue one table."""
	_gate()
	key = cstr(table).strip()
	if key not in EXPORTERS:
		frappe.throw(_("Unknown table {0}").format(key or "(empty)"), GoogleSheetsError)
	return _queue([key])


@frappe.whitelist(allow_guest=True)
def sync_all_tables():
	"""Queue every table that is switched on."""
	_gate()
	keys = [r.table_key for r in _with_rows(_settings()).tables if cint(r.enabled) and r.table_key in EXPORTERS]
	if not keys:
		frappe.throw(_("Turn on at least one table"), GoogleSheetsError)
	return _queue(keys)


def _queue(keys: list[str]) -> dict:
	doc = _with_rows(_settings())
	if not cint(doc.enabled):
		frappe.throw(_("Turn on Google Sheets sync first"), GoogleSheetsError)
	if not doc.spreadsheet_id:
		frappe.throw(_("Connect a Google Sheet first"), GoogleSheetsError)
	if not service_email():
		frappe.throw(_("Google Sheets is not configured on this site yet"), GoogleSheetsError)

	# Row locks: two simultaneous clicks must not both pass the busy check.
	rows = frappe.db.sql(
		f"SELECT name, table_key, enabled, status, status_at FROM `tab{TABLE}` WHERE parent = %s ORDER BY name FOR UPDATE",
		SETTINGS,
		as_dict=True,
	)
	if any(_is_busy(r) for r in rows):
		frappe.throw(_("A sync is already running"), GoogleSheetsError)
	for r in rows:
		if r.table_key in keys:
			if not cint(r.enabled):
				frappe.throw(_("Turn on this table first"), GoogleSheetsError)
			_set_row(r.name, status="queued", last_error=None)
	frappe.enqueue(
		"erpnext.erpnext_integrations.ecommerce_api.google_sheets_api._run_sync",
		queue="long",
		timeout=JOB_TIMEOUT,
		enqueue_after_commit=True,
		tables=keys,
	)
	frappe.db.commit()
	return _payload(_settings())


def _set_row(name: str, **values) -> None:
	if "status" in values:
		values["status_at"] = now_datetime()
	frappe.db.set_value(TABLE, name, values, update_modified=False)


def _run_sync(tables: list[str]) -> None:
	"""Background job. Each table reports its own result, so one failure does not stop the rest."""
	doc = _settings()
	names = {r.table_key: r for r in doc.tables}
	for key in tables:
		row = names[key]
		_set_row(row.name, status="running")
		# Restart the clock of the tables still waiting behind this one.
		for later in tables[tables.index(key) + 1 :]:
			_set_row(names[later].name, status="queued")
		frappe.db.commit()
		try:
			title, exporter = EXPORTERS[key]
			headers, rows = exporter(doc.company or None)
			client = SheetsClient(doc.spreadsheet_id)
			tab = client.ensure_tab(key, title, row.tab_id)
			# Saved before writing: a failed first write must reuse this tab next time.
			_set_row(row.name, tab_id=cstr(tab["sheetId"]))
			frappe.db.commit()
			client.write_tab(tab, headers, rows)
		except Exception as e:
			frappe.db.rollback()
			known = isinstance(e, GoogleSheetsError)
			if not known:
				frappe.log_error(title=f"Google Sheets sync failed: {key}")
			_set_row(
				row.name,
				status="failed",
				last_error=cstr(e)[:500] if known else _("Unexpected error. See the Error Log."),
			)
		else:
			_set_row(
				row.name,
				status="done",
				last_synced_at=now_datetime(),
				last_row_count=len(rows),
				last_error=None,
			)
		frappe.db.commit()
