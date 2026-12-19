"""Restaurant surfaces: public QR carta (/menu), mesas QR, menu board kiosk (/kiosk/menu).

All public reads are gated by Empresa → Módulos (``qr_menu`` / ``menu_kiosk`` /
``restaurant_floors``): a module that is off answers ``enabled: false`` instead of data.
Mesa QRs carry a stable opaque ``qr_token`` (see floor_map_api.assign_table_tokens) so
renaming "Mesa 4" never breaks a printed sticker.
"""

from __future__ import annotations

import json
import re

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from erpnext.erpnext_integrations.ecommerce_api import business_modules as bm
from erpnext.erpnext_integrations.ecommerce_api import menu_live_pdf

DEFAULT_MENU_PRICE_LIST = "Standard Selling"
MAX_BOARD_ITEMS = 200


def _clean_token(raw) -> str:
	tok = cstr(raw or "").strip()
	if not tok or tok.lower() in ("null", "none", "undefined"):
		return ""
	# Tokens are url-safe and short; anything else is noise from a hand-typed URL.
	tok = "".join(ch for ch in tok if ch.isalnum())[:24]
	return tok


def _restaurant_floors() -> list[dict]:
	if not frappe.db.has_column("ECommerce Floor Map", "custom_map_kind"):
		return []
	rows = frappe.get_all(
		"ECommerce Floor Map",
		filters={"custom_map_kind": "restaurant"},
		fields=["name", "location_name", "floor_name", "sections_data"],
		order_by="location_name asc, floor_name asc",
		ignore_permissions=True,
	)
	out = []
	for row in rows or []:
		try:
			sections = json.loads(row.sections_data or "[]")
		except Exception:
			sections = []
		tables = []
		for sec in sections if isinstance(sections, list) else []:
			if not isinstance(sec, dict) or not sec.get("qr_token"):
				continue
			label = cstr(sec.get("name") or sec.get("code") or "").strip() or _("Mesa")
			tables.append({"id": cstr(sec.get("id")), "label": label, "token": cstr(sec["qr_token"])})
		tables.sort(key=lambda t: _natural_key(t["label"]))
		out.append(
			{
				"floor_id": row.name,
				"location": cstr(row.location_name),
				"floor": cstr(row.floor_name),
				"tables": tables,
			}
		)
	return out


def _natural_key(label: str):
	import re

	return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", label or "")]


def find_table(token) -> dict | None:
	tok = _clean_token(token)
	if not tok:
		return None
	for floor in _restaurant_floors():
		for table in floor["tables"]:
			if table["token"] == tok:
				return {
					"token": tok,
					"label": table["label"],
					"floor": floor["floor"],
					"location": floor["location"],
					"floor_id": floor["floor_id"],
				}
	return None


def _ensure_order_table_fields() -> bool:
	if frappe.db.has_column("Sales Order", "custom_restaurant_table"):
		return True
	try:
		from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

		create_custom_fields(
			{
				"Sales Order": [
					{
						"fieldname": "custom_restaurant_table",
						"fieldtype": "Data",
						"label": "Mesa",
						"insert_after": "customer",
						"read_only": 1,
						"allow_on_submit": 1,
					},
					{
						"fieldname": "custom_restaurant_floor",
						"fieldtype": "Data",
						"label": "Piso / salón",
						"insert_after": "custom_restaurant_table",
						"read_only": 1,
						"allow_on_submit": 1,
					},
				]
			},
			ignore_validate=True,
			update=True,
		)
		frappe.clear_cache(doctype="Sales Order")
		frappe.get_meta("Sales Order", cached=False)
	except Exception:
		frappe.log_error(title="ensure Sales Order restaurant table fields")
	return bool(frappe.db.has_column("Sales Order", "custom_restaurant_table"))


def table_note_prefix(token) -> str:
	""""Mesa 4 (Salón / PB)" for the order note; empty when the token is unknown/off."""
	if not bm.is_enabled("restaurant_floors"):
		return ""
	table = find_table(token)
	if not table:
		return ""
	floor_label = " / ".join(x for x in (table["location"], table["floor"]) if x)
	return f"{table['label']} ({floor_label})" if floor_label else table["label"]


def stamp_restaurant_table(sales_order: str, token) -> dict | None:
	"""Write mesa + piso on an order placed from a mesa QR. Unknown tokens → None."""
	if not bm.is_enabled("restaurant_floors"):
		return None
	table = find_table(token)
	if not table or not sales_order or not frappe.db.exists("Sales Order", sales_order):
		return None
	if not _ensure_order_table_fields():
		return None
	floor_label = " / ".join(x for x in (table["location"], table["floor"]) if x)
	frappe.db.set_value(
		"Sales Order",
		sales_order,
		{"custom_restaurant_table": table["label"][:140], "custom_restaurant_floor": floor_label[:140]},
		update_modified=False,
	)
	frappe.db.commit()
	return {"label": table["label"], "floor": floor_label}


def _default_menu_template() -> str | None:
	if not bm.is_enabled("menu_designer"):
		return None
	if not frappe.db.exists("DocType", "ECommerce Print Template"):
		return None
	try:
		return frappe.db.get_value(
			"ECommerce Print Template",
			{"source_doctype": "Menu", "is_default": 1},
			"name",
		)
	except Exception:
		return None


def _brand() -> dict:
	try:
		from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _storefront_brand

		return _storefront_brand()
	except Exception:
		return {"companyName": "", "companyLogo": ""}


@frappe.whitelist(allow_guest=True)
def get_menu_context(m=None):
	"""Public /menu boot: is the carta on, can guests order, which mesa (from ?m=)."""
	enabled = set(bm.get_enabled_modules())
	if "qr_menu" not in enabled:
		return {"enabled": False}
	section = bm.public_state()
	table = find_table(m) if "restaurant_floors" in enabled else None
	brand = _brand()
	return {
		"enabled": True,
		"allow_order": bool(section.get("qr_menu_allow_order")),
		"table": (
			{
				"token": table["token"],
				"label": table["label"],
				"floor": " / ".join(x for x in (table["location"], table["floor"]) if x),
			}
			if table
			else None
		),
		"table_token_invalid": bool(_clean_token(m)) and not table,
		"menu_template": _default_menu_template(),
		"company_name": brand.get("companyName") or "",
		"company_logo": brand.get("companyLogo") or "",
	}


def _hidden_groups() -> set:
	try:
		from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _load_raw

		raw = _load_raw() or {}
		return {cstr(x) for x in ((raw.get("catalogDisplay") or {}).get("hiddenCatalogCategories") or [])}
	except Exception:
		return set()


def _menu_price_list(price_list=None) -> str:
	pl = cstr(price_list or "").strip()
	if pl and frappe.db.exists("Price List", pl):
		return pl
	try:
		pl = frappe.db.get_single_value("Selling Settings", "selling_price_list") or ""
	except Exception:
		pl = ""
	if pl and frappe.db.exists("Price List", pl):
		return pl
	return DEFAULT_MENU_PRICE_LIST


def menu_items(limit=MAX_BOARD_ITEMS, price_list=None, item_group=None) -> dict:
	"""Sellable items with a price on the menu price list (same as the carta)."""
	limit = max(1, min(MAX_BOARD_ITEMS, cint(limit) or MAX_BOARD_ITEMS))
	pl = _menu_price_list(price_list)
	hidden = _hidden_groups()
	params = {"pl": pl, "limit": limit * 2}
	group_sql = ""
	if cstr(item_group or "").strip():
		group_sql = "AND i.item_group = %(grp)s"
		params["grp"] = cstr(item_group).strip()
	rows = frappe.db.sql(
		f"""
		SELECT i.item_code, i.item_name, i.item_group, i.image, i.description,
		       ip.price_list_rate AS rate, ip.currency
		FROM `tabItem` i
		JOIN `tabItem Price` ip
		  ON ip.item_code = i.item_code AND ip.price_list = %(pl)s AND ip.selling = 1
		WHERE IFNULL(i.disabled, 0) = 0
		  AND IFNULL(i.is_sales_item, 1) = 1
		  AND IFNULL(i.has_variants, 0) = 0
		  AND IFNULL(ip.price_list_rate, 0) > 0
		  {group_sql}
		ORDER BY i.item_group ASC, i.item_name ASC
		LIMIT %(limit)s
		""",
		params,
		as_dict=True,
	)
	items = []
	seen = set()
	for r in rows or []:
		if r.item_code in seen or cstr(r.item_group) in hidden:
			continue
		seen.add(r.item_code)
		items.append(
			{
				"item_code": r.item_code,
				"item_name": cstr(r.item_name or r.item_code),
				"item_group": cstr(r.item_group),
				"image": cstr(r.image),
				"description": frappe.utils.strip_html(cstr(r.description or ""))[:280],
				"rate": flt(r.rate),
				"currency": cstr(r.currency),
			}
		)
		if len(items) >= limit:
			break
	return {"price_list": pl, "items": items}


@frappe.whitelist(allow_guest=True)
def get_menu_board(limit=None, price_list=None):
	"""Public /kiosk/menu: video URL + live prices. Off module → ``enabled: false``."""
	if not bm.is_enabled("menu_kiosk"):
		return {"enabled": False, "items": []}
	state = bm.public_state()
	data = menu_items(limit=limit or 60, price_list=price_list)
	brand = _brand()
	return {
		"enabled": True,
		"video_url": state.get("menu_kiosk_video_url") or "",
		"company_name": brand.get("companyName") or "",
		"company_logo": brand.get("companyLogo") or "",
		**data,
	}


def _can_manage_tables() -> bool:
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _can_app

	return _can_app("tools.settings") or _can_app("log.sections")


@frappe.whitelist(allow_guest=True)
def list_restaurant_tables():
	"""Staff: mesas grouped by floor, with QR tokens (QR sheet + Empresa → Módulos)."""
	if not _can_manage_tables():
		frappe.throw(_("Not permitted ({0})").format("log.sections"), frappe.PermissionError)
	floors = _restaurant_floors()
	return {
		"enabled": bm.is_enabled("restaurant_floors"),
		"floors": floors,
		"table_count": sum(len(f["tables"]) for f in floors),
	}


def menu_print_data(price_list=None) -> dict:
	"""Synthetic ``Menu`` print source (Impresiones → Menú): header + one row per item."""
	data = menu_items(price_list=price_list)
	brand = _brand()
	from frappe.utils import fmt_money

	rows = []
	last_group = None
	for it in data["items"]:
		rows.append(
			{
				**it,
				"price_display": fmt_money(it["rate"], currency=it.get("currency") or None),
				"group_heading": it["item_group"] if it["item_group"] != last_group else "",
			}
		)
		last_group = it["item_group"]
	doc = {
		"name": "Menu",
		"company_name": brand.get("companyName") or "",
		"company_logo": brand.get("companyLogo") or "",
		"title": _("Carta"),
		"subtitle": "",
		"price_list": data["price_list"],
		"menu_url": "/menu",
		"date": frappe.utils.formatdate(frappe.utils.today()),
		"items": rows,
	}
	return {"doc": doc, "lineItems": rows}


# ── Hosted menu PDFs ─────────────────────────────────────────────────────────────
# The QR encodes /menu/pdf/<id>, never the file URL: replacing the file keeps the id,
# so printed QRs stay valid.

MAX_MENU_PDFS = 20
MAX_MENU_PDF_BYTES = 10 * 1024 * 1024  # Frappe refuses larger files anyway


def _menu_pdfs() -> list[dict]:
	return list(bm._load_section().get("menuPdfs") or [])


def _store_menu_pdfs(pdfs: list[dict]) -> None:
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import save_modules_section

	save_modules_section({"menuPdfs": pdfs})
	frappe.db.commit()


def _decode_pdf(filedata) -> bytes:
	import base64

	raw = filedata.strip() if isinstance(filedata, str) else ""
	if raw.startswith("data:"):
		raw = raw.partition(",")[2]
	if not raw or raw.lower() in ("null", "none", "undefined"):
		frappe.throw(_("Choose a PDF file"), frappe.ValidationError)
	try:
		content = base64.b64decode(raw)
	except Exception:
		frappe.throw(_("Invalid file data"), frappe.ValidationError)
	if len(content) > MAX_MENU_PDF_BYTES:
		frappe.throw(_("The PDF is too large (max 10 MB)"), frappe.ValidationError)
	if not content.startswith(b"%PDF-"):
		frappe.throw(_("That file is not a PDF"), frappe.ValidationError)
	from io import BytesIO

	from pypdf import PdfReader

	try:
		# Frappe opens every stored PDF this way; fail here with a clear message instead.
		PdfReader(BytesIO(content))
	except Exception:
		frappe.throw(_("That PDF is damaged. Export it again and retry"), frappe.ValidationError)
	return content


def _delete_pdf_file(url: str) -> None:
	for name in frappe.get_all(
		"File", filters={"file_url": url, "is_private": 0}, pluck="name", ignore_permissions=True
	):
		frappe.delete_doc("File", name, ignore_permissions=True, force=True)


@frappe.whitelist(allow_guest=True)
def get_menu_pdf(pdf_id=None):
	"""Public: what a printed QR opens now. Module off / unknown id → ``enabled: false``."""
	if bm.is_enabled("qr_menu"):
		for row in _menu_pdfs():
			if row["id"] == cstr(pdf_id):
				if row["target"] == "link":
					url = row["link"]
				elif row["target"] == "live":
					url = menu_live_pdf.current_url(row)
				else:
					url = row["url"]
				return {"enabled": True, "title": row["title"], "url": url}
	return {"enabled": False}


@frappe.whitelist(allow_guest=True)
def list_menu_pdfs():
	"""Staff: hosted PDFs for Ajustes → Módulos and the printable QR sheet."""
	if not _can_manage_tables():
		frappe.throw(_("Not permitted ({0})").format("tools.settings"), frappe.PermissionError)
	return {"pdfs": _menu_pdfs()}


def _set_menu_target(row: dict, target, link, pdfs: list[dict]) -> None:
	"""Point a QR at its live menu, its PDF or a link. The other two stay stored."""
	if link is not None:
		clean = bm.clean_menu_link(link)
		if not clean:
			frappe.throw(_("Enter a full web address, for example https://example.com"), frappe.ValidationError)
		row["link"] = clean
	if target is not None:
		if target not in ("live", "pdf", "link"):
			frappe.throw(_("Choose what the QR opens"), frappe.ValidationError)
		if target == "live" and not row.get("layout"):
			frappe.throw(_("This menu has no live-price version"), frappe.ValidationError)
		if target == "link" and not row.get("link"):
			frappe.throw(_("Enter a full web address, for example https://example.com"), frappe.ValidationError)
		row["target"] = target
	if row["target"] == "link":
		# Another menu QR is fine as a link, unless that one is a link too: phones could loop forever.
		hit = re.search(r"/menu/pdf/([A-Za-z0-9]+)", row["link"])
		other = next((p for p in pdfs if hit and p["id"] == hit.group(1)), None)
		if other and other["target"] == "link":
			frappe.throw(_("That link leads to a QR that opens another link"), frappe.ValidationError)


@frappe.whitelist()
def save_menu_pdf(pdf_id=None, title=None, filedata=None, target=None, link=None):
	"""Add a PDF (no ``pdf_id``) or change the file / title / target of one, keeping its QR address."""
	from frappe.utils.file_manager import save_file

	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _require_settings_staff

	_require_settings_staff()
	pdfs = _menu_pdfs()
	pid = cstr(pdf_id).strip()
	row = None
	if pid and pid.lower() not in ("null", "none", "undefined"):
		row = next((p for p in pdfs if p["id"] == pid), None)
		if not row:
			frappe.throw(_("That menu no longer exists"), frappe.ValidationError)
	elif len(pdfs) >= MAX_MENU_PDFS:
		frappe.throw(_("You can host up to {0} PDFs").format(MAX_MENU_PDFS), frappe.ValidationError)

	old_url = ""
	if row is None or filedata is not None:
		content = _decode_pdf(filedata)
		if row is None:
			row = {"id": frappe.generate_hash(length=10), "title": "", "url": "", "target": "pdf"}
			pdfs.append(row)
		old_url = row["url"]
		# A fresh name per upload so phones never show a cached older menu.
		fname = f"menu-{row['id']}-{frappe.generate_hash(length=6)}.pdf"
		row["url"] = save_file(fname, content, None, None, is_private=0).file_url
		row["updated"] = cstr(frappe.utils.now())
		# Show the new file; a live-price version stays stored and can be chosen again.
		row["target"] = "pdf"
	if target is not None or link is not None:
		_set_menu_target(row, target, link, pdfs)
	if title is not None:
		row["title"] = cstr(title).strip()[:80]
	row["title"] = row["title"] or _("Menu")
	_store_menu_pdfs(pdfs)
	if old_url and old_url != row["url"] and not any(p["url"] == old_url for p in pdfs):
		_delete_pdf_file(old_url)
		frappe.db.commit()
	return {"pdfs": pdfs, "id": row["id"]}


@frappe.whitelist()
def delete_menu_pdf(pdf_id=None):
	"""Remove a hosted PDF; its printed QRs fall back to /menu."""
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _require_settings_staff

	_require_settings_staff()
	pdfs = _menu_pdfs()
	gone = [p for p in pdfs if p["id"] == cstr(pdf_id)]
	if gone:
		pdfs = [p for p in pdfs if p["id"] != cstr(pdf_id)]
		_store_menu_pdfs(pdfs)
		if gone[0].get("layout"):
			menu_live_pdf.remove_files(gone[0])
		if not any(p["url"] == gone[0]["url"] for p in pdfs):
			_delete_pdf_file(gone[0]["url"])
			frappe.db.commit()
	return {"pdfs": pdfs}
