"""Settings → Integraciones → Plataformas de delivery (PedidosYa first).

One adapter shape for every channel: credentials (server-side only), inbound order →
Pedido (Sales Order via ``create_guest_preorder``), status in the channel list.
Rappi / Uber Eats / iFood are listed as ``implemented: False`` so restaurant admins see
the map without fake pages.

Module gate: Empresa → Módulos → ``delivery_platforms``. When off, the settings API
answers ``enabled: false`` and the webhook ignores orders.

Webhook URL given to PedidosYa:
    https://<shop host>/api/delivery-platforms/pedidosya_webhook?key=<webhook_token>

(``key``, not ``token``: PedidosYa order bodies carry their own ``token`` field.)
"""

from __future__ import annotations

import json
import secrets

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, now_datetime

from erpnext.erpnext_integrations.ecommerce_api import business_modules as bm

SCOPE = "delivery_platforms_v1"
PEDIDOSYA_TOKEN_URL = "https://pedidosya.partner.deliveryhero.io/v2/oauth/token"
ORDER_TAG = "pedidosya"
MAX_SEEN_ORDERS = 500

CHANNELS = [
	{"id": "pedidosya", "label": "PedidosYa", "implemented": True},
	{"id": "rappi", "label": "Rappi", "implemented": False},
	{"id": "ubereats", "label": "Uber Eats", "implemented": False},
	{"id": "ifood", "label": "iFood", "implemented": False},
]


# ── storage ─────────────────────────────────────────────────────────────────


def _load() -> dict:
	if not frappe.db.exists("Table Extra Schema", SCOPE):
		return {}
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Table Extra Schema", SCOPE)
	frappe.flags.ignore_permissions = False
	try:
		data = json.loads(doc.columns_json or "{}")
	except Exception:
		data = {}
	return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
	payload = json.dumps(data or {}, ensure_ascii=False)
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", SCOPE):
		doc = frappe.get_doc("Table Extra Schema", SCOPE)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc(
			{"doctype": "Table Extra Schema", "scope": SCOPE, "columns_json": payload}
		).insert(ignore_permissions=True)
	frappe.flags.ignore_permissions = False
	frappe.db.commit()


def _clean(val, max_len: int = 200) -> str:
	s = cstr(val if val is not None else "").strip()
	if s.lower() in ("null", "none", "undefined"):
		return ""
	return s[:max_len]


def _encrypt(raw: str) -> str:
	from frappe.utils.password import encrypt

	return encrypt(raw) if raw else ""


def _decrypt(raw: str) -> str:
	if not raw:
		return ""
	from frappe.utils.password import decrypt

	try:
		return decrypt(raw)
	except Exception:
		return ""


def _require_settings() -> None:
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _can_app

	if not _can_app("tools.settings"):
		frappe.throw(_("Not permitted ({0})").format("tools.settings"), frappe.PermissionError)


def _pedidosya(data: dict | None = None) -> dict:
	data = data if data is not None else _load()
	row = data.get("pedidosya")
	return row if isinstance(row, dict) else {}


def _public_pedidosya(row: dict) -> dict:
	configured = bool(row.get("client_id") and row.get("client_secret_enc") and row.get("vendor_id"))
	return {
		"enabled": bool(row.get("enabled")),
		"configured": configured,
		"client_id": row.get("client_id") or "",
		"client_secret_set": bool(row.get("client_secret_enc")),
		"vendor_id": row.get("vendor_id") or "",
		"environment": row.get("environment") or "production",
		"webhook_token": row.get("webhook_token") or "",
		"last_order_at": row.get("last_order_at") or "",
		"last_error": row.get("last_error") or "",
		"orders_received": cint(row.get("orders_received")),
		"last_test_ok": row.get("last_test_ok"),
		"last_test_at": row.get("last_test_at") or "",
	}


# ── settings API ────────────────────────────────────────────────────────────


@frappe.whitelist(allow_guest=True)
def get_delivery_platforms():
	"""Channel list for Integraciones (secrets masked)."""
	_require_settings()
	if not bm.is_enabled("delivery_platforms"):
		return {"enabled": False, "channels": []}
	py = _public_pedidosya(_pedidosya())
	channels = []
	for ch in CHANNELS:
		row = dict(ch)
		if ch["id"] == "pedidosya":
			row["settings"] = py
			row["status"] = (
				"active" if py["enabled"] and py["configured"] else "configured" if py["configured"] else "not_configured"
			)
		else:
			row["status"] = "coming_soon"
		channels.append(row)
	return {
		"enabled": True,
		"channels": channels,
		"webhook_path": "/api/delivery-platforms/pedidosya_webhook",
	}


@frappe.whitelist(allow_guest=True)
def save_pedidosya_settings(
	client_id=None,
	client_secret=None,
	vendor_id=None,
	enabled=None,
	environment=None,
	rotate_webhook_token=0,
):
	"""Partial save. Empty ``client_secret`` keeps the stored one. Never 500s on dirty input."""
	_require_settings()
	data = _load()
	row = _pedidosya(data)
	if client_id is not None:
		row["client_id"] = _clean(client_id)
	if client_secret is not None and _clean(client_secret, 500):
		row["client_secret_enc"] = _encrypt(_clean(client_secret, 500))
	if vendor_id is not None:
		row["vendor_id"] = _clean(vendor_id)
	if environment is not None:
		env = _clean(environment).lower()
		row["environment"] = "sandbox" if env == "sandbox" else "production"
	if enabled is not None:
		row["enabled"] = cstr(enabled).strip().lower() in ("1", "true", "yes", "on")
	if not row.get("webhook_token") or cint(rotate_webhook_token):
		row["webhook_token"] = secrets.token_urlsafe(18)
	data["pedidosya"] = row
	_save(data)
	return {"ok": True, "settings": _public_pedidosya(row)}


@frappe.whitelist(allow_guest=True)
def test_pedidosya_connection():
	"""Client-credentials token request — proves client id/secret without touching orders."""
	_require_settings()
	data = _load()
	row = _pedidosya(data)
	client_id = row.get("client_id") or ""
	secret = _decrypt(row.get("client_secret_enc") or "")
	if not client_id or not secret:
		return {"ok": False, "error": _("Falta Client ID o Client secret.")}
	ok, err = False, ""
	try:
		import requests

		resp = requests.post(
			PEDIDOSYA_TOKEN_URL,
			data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
			headers={"Accept": "application/json"},
			timeout=12,
		)
		body = {}
		try:
			body = resp.json()
		except Exception:
			body = {}
		ok = resp.ok and bool(body.get("access_token"))
		if not ok:
			err = cstr(body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}")[:300]
	except Exception as exc:
		err = cstr(exc)[:300]
	row["last_test_ok"] = ok
	row["last_test_at"] = cstr(now_datetime())
	row["last_error"] = "" if ok else err
	data["pedidosya"] = row
	_save(data)
	return {"ok": ok, "error": err}


# ── inbound orders ──────────────────────────────────────────────────────────


def _first(d: dict, *keys, default=None):
	for k in keys:
		if isinstance(d, dict) and d.get(k) not in (None, ""):
			return d.get(k)
	return default


def _resolve_item_code(code: str) -> str | None:
	code = cstr(code).strip()
	if not code:
		return None
	if frappe.db.exists("Item", code):
		return code
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _item_codes_for_barcode

		alts = _item_codes_for_barcode(code)
		if alts:
			return alts[0]
	except Exception:
		pass
	return None


def parse_pedidosya_order(payload: dict) -> dict:
	"""Tolerant mapping of a PedidosYa order payload → lines + guest + notes."""
	order = payload.get("order") if isinstance(payload.get("order"), dict) else payload
	order_id = cstr(_first(order, "orderId", "order_id", "id", "code", "token", default="")).strip()
	products = _first(order, "products", "items", default=[]) or []
	if not isinstance(products, list):
		products = []
	lines, unmapped = [], []
	for p in products:
		if not isinstance(p, dict):
			continue
		sku = cstr(_first(p, "integrationCode", "remoteCode", "sku", "code", "barcode", default="")).strip()
		name = cstr(_first(p, "name", "title", default=sku))
		qty = flt(_first(p, "quantity", "qty", default=1)) or 1
		rate = flt(_first(p, "unitPrice", "unit_price", "price", default=0))
		item_code = _resolve_item_code(sku)
		if item_code:
			lines.append({"item_code": item_code, "qty": qty, "rate": rate})
		else:
			unmapped.append(f"{qty:g} × {name or sku or '?'}")
		comment = cstr(_first(p, "comment", "notes", default="")).strip()
		if comment:
			unmapped.append(f"↳ {name}: {comment}")
	customer = order.get("customer") if isinstance(order.get("customer"), dict) else {}
	guest_name = " ".join(
		x for x in (cstr(customer.get("firstName")), cstr(customer.get("lastName"))) if x
	).strip() or cstr(customer.get("name") or "PedidosYa")
	phone = cstr(_first(customer, "mobilePhone", "phone", "phoneNumber", default=""))
	comments = order.get("comments")
	customer_comment = cstr(comments.get("customerComment") if isinstance(comments, dict) else comments or "")
	expedition = cstr(_first(order, "expeditionType", "deliveryType", default="")).lower()
	return {
		"order_id": order_id,
		"lines": lines,
		"unmapped": unmapped,
		"guest_name": guest_name[:140],
		"guest_phone": phone[:40],
		"customer_comment": customer_comment[:500],
		"pickup": expedition in ("pickup", "takeaway", "take_away"),
	}


def _record(row: dict, *, error: str = "", order_id: str = "", so_name: str = "") -> None:
	row["last_error"] = error
	if so_name:
		seen = row.get("seen") if isinstance(row.get("seen"), dict) else {}
		seen[order_id] = so_name
		if len(seen) > MAX_SEEN_ORDERS:
			for k in list(seen.keys())[: len(seen) - MAX_SEEN_ORDERS]:
				seen.pop(k, None)
		row["seen"] = seen
		row["orders_received"] = cint(row.get("orders_received")) + 1
		row["last_order_at"] = cstr(now_datetime())


@frappe.whitelist(allow_guest=True)
def pedidosya_webhook(key=None, **kwargs):
	"""Inbound PedidosYa order → Pedido (Consulta, tag ``pedidosya``).

	Always answers 200 with ``ok`` so a malformed or duplicate push never triggers a
	retry storm; failures are visible in Integraciones (``last_error``).
	"""
	data = _load()
	row = _pedidosya(data)
	expected = cstr(row.get("webhook_token") or "")
	if not expected or not secrets.compare_digest(cstr(key or ""), expected):
		frappe.local.response["http_status_code"] = 401
		return {"ok": False, "reason": "bad_token"}
	if not bm.is_enabled("delivery_platforms") or not row.get("enabled"):
		return {"ok": False, "reason": "disabled"}

	payload = dict(kwargs)
	payload.pop("cmd", None)
	try:
		raw = frappe.request.get_data(as_text=True) if getattr(frappe, "request", None) else ""
		if raw:
			body = json.loads(raw)
			if isinstance(body, dict):
				payload = {**payload, **body}
	except Exception:
		pass

	parsed = parse_pedidosya_order(payload)
	order_id = parsed["order_id"]
	if not order_id:
		_record(row, error=_("Pedido PedidosYa sin id."))
		data["pedidosya"] = row
		_save(data)
		return {"ok": False, "reason": "missing_order_id"}
	seen = row.get("seen") if isinstance(row.get("seen"), dict) else {}
	if order_id in seen:
		return {"ok": True, "duplicate": True, "preorder_name": seen[order_id]}

	notes = [f"PedidosYa #{order_id}"]
	if parsed["pickup"]:
		notes.append(_("Retira el cliente"))
	if parsed["customer_comment"]:
		notes.append(parsed["customer_comment"])
	if parsed["unmapped"]:
		notes.append(_("Sin SKU en Productos:") + " " + "; ".join(parsed["unmapped"]))

	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import create_guest_preorder

		res = create_guest_preorder(
			items=parsed["lines"],
			guest_name=parsed["guest_name"],
			guest_phone=parsed["guest_phone"] or None,
			guest_notes="\n".join(notes),
			order_tag=ORDER_TAG,
			send_client_pin=0,
		)
		so_name = cstr((res or {}).get("preorder_name"))
	except Exception as exc:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), f"PedidosYa order {order_id}")
		data = _load()
		row = _pedidosya(data)
		_record(row, error=cstr(exc)[:300])
		data["pedidosya"] = row
		_save(data)
		return {"ok": False, "reason": "create_failed"}

	data = _load()
	row = _pedidosya(data)
	_record(row, order_id=order_id, so_name=so_name)
	data["pedidosya"] = row
	_save(data)
	return {"ok": True, "preorder_name": so_name, "unmapped": len(parsed["unmapped"])}
