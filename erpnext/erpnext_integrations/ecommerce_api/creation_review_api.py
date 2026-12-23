"""Admin soft-review queue for Customers and guest preorders created by non-admins.

Records are created live; ``custom_creation_review=Pending`` parks them in
Tables → Revisión until an admin confirms or deletes.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt


FIELDNAME = "custom_creation_review"
STATUS_PENDING = "Pending"
STATUS_CONFIRMED = "Confirmed"
_ADMIN_ROLES = {"Administrator", "System Manager"}
_FIELDS_READY = False


def ensure_creation_review_custom_fields():
	"""Idempotent Select field on Customer + Sales Order.

	Safe under API-key / non-admin sessions: Custom Field docs are inserted with
	``ignore_permissions=True`` (``frappe.flags.ignore_permissions`` alone does
	not bypass ``Document.insert`` permission checks).
	"""
	global _FIELDS_READY
	if frappe.db.has_column("Customer", FIELDNAME) and frappe.db.has_column(
		"Sales Order", FIELDNAME
	):
		_FIELDS_READY = True
		return
	if _FIELDS_READY:
		return

	defs = (
		(
			"Customer",
			{
				"fieldname": FIELDNAME,
				"label": "Creation Review",
				"fieldtype": "Select",
				"options": f"\n{STATUS_PENDING}\n{STATUS_CONFIRMED}",
				"insert_after": "disabled",
				"in_standard_filter": 1,
			},
		),
		(
			"Sales Order",
			{
				"fieldname": FIELDNAME,
				"label": "Creation Review",
				"fieldtype": "Select",
				"options": f"\n{STATUS_PENDING}\n{STATUS_CONFIRMED}",
				"insert_after": "status",
				"in_standard_filter": 1,
				"allow_on_submit": 1,
			},
		),
	)

	created = False
	for doctype, df in defs:
		if frappe.db.has_column(doctype, FIELDNAME):
			continue
		if frappe.db.exists("Custom Field", {"dt": doctype, "fieldname": FIELDNAME}):
			continue
		doc = frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": doctype,
				**df,
			}
		)
		doc.insert(ignore_permissions=True)
		created = True

	if created:
		# Schema change must survive even if the outer request later rolls back.
		frappe.db.commit()
		frappe.clear_cache(doctype="Customer")
		frappe.clear_cache(doctype="Sales Order")

	_FIELDS_READY = bool(
		frappe.db.has_column("Customer", FIELDNAME)
		and frappe.db.has_column("Sales Order", FIELDNAME)
	)


def _acting_or_session_user(explicit_user=None) -> str:
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _acting_username

	raw = cstr(explicit_user or "").strip() or _acting_username() or cstr(frappe.session.user or "").strip()
	return raw


def is_creation_review_admin(username=None) -> bool:
	"""True for Administrator / System Manager (desk admin accounts)."""
	user = _acting_or_session_user(username)
	if not user or user == "Guest":
		return False
	if user == "Administrator":
		return True
	roles = set(frappe.get_roles(user) or [])
	return bool(roles & _ADMIN_ROLES)


def maybe_mark_creation_review_pending(doctype: str, name: str, actor=None) -> bool:
	"""Set Pending when actor is non-admin. Returns True if marked."""
	if not doctype or not name:
		return False
	if is_creation_review_admin(actor):
		return False
	ensure_creation_review_custom_fields()
	if not frappe.db.has_column(doctype, FIELDNAME):
		return False
	if not frappe.db.exists(doctype, name):
		return False
	frappe.db.set_value(doctype, name, FIELDNAME, STATUS_PENDING, update_modified=False)
	# Stamp who parked it (Pedidos shows ``r:josefi`` from this tag).
	if doctype == "Sales Order":
		_stamp_so_review_actor(name, actor)
	return True


def _stamp_so_review_actor(name: str, actor=None) -> None:
	"""Write ``review_actor:<user>`` on the guest-preorder tag field."""
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_guest_preorder_tag_fieldname,
			_sanitize_guest_tag,
			_update_guest_preorder_tag,
		)
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import _acting_username

		who = (
			cstr(actor or "").strip()
			or cstr(_acting_username() or "").strip()
			or cstr(frappe.session.user or "").strip()
		)
		if not who or who == "Guest":
			return
		tag_fn = _guest_preorder_tag_fieldname()
		if not tag_fn or not frappe.db.exists("Sales Order", name):
			return
		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", name)
		frappe.flags.ignore_permissions = False
		_update_guest_preorder_tag(so, "review_actor", _sanitize_guest_tag(who)[:140])
		frappe.db.set_value("Sales Order", name, tag_fn, getattr(so, tag_fn, None), update_modified=False)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"stamp review_actor {name}")


def mark_seller_amend_for_review(name: str, actor=None, reason: str = "seller_amend") -> bool:
	"""Re-queue a guest preorder in Revisar after a non-admin seller amend/edit.

	Sets ``custom_creation_review=Pending`` and stamps ``review_reason:<reason>``
	on the guest-preorder tag field so admin Revisar can show why it returned.

	``seller_suggestion`` always parks the SO in Revisar (even if the actor is a
	desk admin testing the suggestion-only surface).
	"""
	name = cstr(name or "").strip()
	if not name:
		return False
	reason = cstr(reason or "seller_amend").strip() or "seller_amend"
	# seller_suggestion must always enter Revisar (constant defined below).
	if reason == "seller_suggestion":
		ensure_creation_review_custom_fields()
		if not frappe.db.has_column("Sales Order", FIELDNAME):
			return False
		if not frappe.db.exists("Sales Order", name):
			return False
		frappe.db.set_value("Sales Order", name, FIELDNAME, STATUS_PENDING, update_modified=False)
	elif not maybe_mark_creation_review_pending("Sales Order", name, actor=actor):
		return False
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_guest_preorder_tag_fieldname,
			_sanitize_guest_tag,
			_update_guest_preorder_tag,
		)

		tag_fn = _guest_preorder_tag_fieldname()
		if not tag_fn or not frappe.db.exists("Sales Order", name):
			return True
		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", name)
		frappe.flags.ignore_permissions = False
		_update_guest_preorder_tag(so, "review_reason", _sanitize_guest_tag(reason) or "seller_amend")
		who = cstr(actor or "").strip()
		if who and who != "Guest":
			_update_guest_preorder_tag(so, "review_actor", _sanitize_guest_tag(who)[:140])
		frappe.db.set_value("Sales Order", name, tag_fn, getattr(so, tag_fn, None), update_modified=False)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"mark_seller_amend_for_review tag {name}")
	return True


REASON_CLIENT_PORTAL = "client_portal"


def viewer_is_review_admin() -> bool:
	"""Desk Administrator / System Manager, or app admin (``*`` / permissionSource admin)."""
	if is_creation_review_admin():
		return True
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import _is_sales_admin

		return bool(_is_sales_admin())
	except Exception:
		return False


def viewer_can_see_review_order(customer: str | None) -> bool:
	"""Assigned salesman of this Customer, or any review admin."""
	if viewer_is_review_admin():
		return True
	cust = cstr(customer or "").strip()
	if not cust:
		return False
	me = _acting_or_session_user()
	if not me or me in ("Guest", "guest"):
		return False
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import customer_salesmen

		return me in set(customer_salesmen(cust) or [])
	except Exception:
		return False


def viewer_can_decide_creation_review(customer: str | None, pending_sug=None) -> bool:
	"""True when the acting staff may Confirm/Reject this parked order."""
	if not viewer_can_see_review_order(customer):
		return False
	if isinstance(pending_sug, dict) and cstr(pending_sug.get("reason") or "") == REASON_SELLER_SUGGESTION:
		actor = cstr(pending_sug.get("actor") or "").strip()
		me = _acting_or_session_user()
		if actor and me and actor == me and not is_creation_review_admin():
			return False
	return True


def mark_party_creation_review_pending(doctype: str, name: str) -> bool:
	"""Force ``Pending`` on Customer/Sales Order even when the API session is Administrator.

	Catalog “Crear cuenta” runs as the tenant API key (often Administrator), so
	``maybe_mark_creation_review_pending`` would skip — new clients never showed
	in Revisar → Clientes.
	"""
	doctype = cstr(doctype or "").strip()
	name = cstr(name or "").strip()
	if doctype not in ("Customer", "Sales Order") or not name:
		return False
	ensure_creation_review_custom_fields()
	if not frappe.db.has_column(doctype, FIELDNAME):
		return False
	if not frappe.db.exists(doctype, name):
		return False
	frappe.db.set_value(doctype, name, FIELDNAME, STATUS_PENDING, update_modified=False)
	return True


def mark_client_portal_order_for_review(name: str, customer: str | None = None) -> bool:
	"""Park a PIN-client catalog Orden in Revisar (even if the API session is Administrator).

	Yellow Pedidos badge + Revisar queue — same chrome as seller suggestions.
	``review_actor`` is always ``cliente`` (the shopper placed the order). Visibility
	for Confirm/Reject still uses assigned salesman / review-admin scope — do not
	stamp the salesman here or the banner says “creado por admin”.
	"""
	name = cstr(name or "").strip()
	if not name:
		return False
	ensure_creation_review_custom_fields()
	if not frappe.db.has_column("Sales Order", FIELDNAME):
		return False
	if not frappe.db.exists("Sales Order", name):
		return False
	frappe.db.set_value("Sales Order", name, FIELDNAME, STATUS_PENDING, update_modified=False)
	# Prefer explicit customer; Confirm/list scope still uses SO.customer + salesmen.
	if not cstr(customer or "").strip():
		customer = frappe.db.get_value("Sales Order", name, "customer")
	actor = "cliente"
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_guest_preorder_tag_fieldname,
			_sanitize_guest_tag,
			_update_guest_preorder_tag,
		)

		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn and frappe.db.exists("Sales Order", name):
			frappe.flags.ignore_permissions = True
			so = frappe.get_doc("Sales Order", name)
			frappe.flags.ignore_permissions = False
			_update_guest_preorder_tag(
				so, "review_reason", _sanitize_guest_tag(REASON_CLIENT_PORTAL)
			)
			_update_guest_preorder_tag(so, "review_actor", _sanitize_guest_tag(actor)[:140])
			frappe.db.set_value(
				"Sales Order", name, tag_fn, getattr(so, tag_fn, None), update_modified=False
			)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"mark_client_portal_order_for_review tag {name}")
	return True


# ── Seller suggestions (queue without applying until Revisar confirm) ─────────

SUGGESTION_KV_SCOPE = "guest_preorder.suggestion"
CUSTOMER_SUGGESTION_KV_SCOPE = "customer.suggestion"
# Per-actor one-shot “your request was approved” rows for the notification bell.
MY_OUTCOME_KV_SCOPE = "review.my_outcome"
REASON_SELLER_SUGGESTION = "seller_suggestion"
REASON_CLIENT_SUGGESTION = "client_suggestion"

_CUSTOMER_SUGGESTION_FIELDS = (
	"phone",
	"mobile_no",
	"email",
	"email_id",
	"tax_id",
	"tax_category",
	"address_line1",
	"preferred_hours",
	"preferred_hour_slots",
	"zone",
	"client_access_pin",
	"client_phone_e164",
	# Display rename — stored as customer_display_name so apply via
	# update_customer(docname, **change) does not collide with the lookup arg.
	"customer_name",
	"customer_display_name",
	"territory",
)


def _normalize_suggestion_change(change) -> dict:
	"""Accept JSON string / dict; keep only known suggestion sections."""
	import json as _json

	if change is None or change == "":
		return {}
	if isinstance(change, str):
		raw = change.strip()
		if not raw or raw.lower() in ("null", "undefined", "none"):
			return {}
		try:
			change = _json.loads(raw)
		except Exception:
			frappe.throw(_("Invalid suggestion change JSON"), frappe.ValidationError)
	if not isinstance(change, dict):
		frappe.throw(_("change must be an object"), frappe.ValidationError)

	out = {}
	details = change.get("details")
	if isinstance(details, dict) and details:
		out["details"] = details
	items = change.get("items")
	if isinstance(items, list) and items:
		out["items"] = items
	if "additional_discount_amount" in change and change.get("additional_discount_amount") is not None:
		try:
			out["additional_discount_amount"] = float(change.get("additional_discount_amount") or 0)
		except (TypeError, ValueError):
			out["additional_discount_amount"] = 0.0
	logistics = change.get("logistics")
	if isinstance(logistics, dict) and logistics:
		out["logistics"] = logistics
	# Pipeline / status is intentionally NOT accepted — sellers cannot suggest status moves.
	return out


def get_pending_suggestion(preorder_name: str) -> dict | None:
	"""Return stored suggestion payload or None.

	Legacy soft-rejected rows (status=rejected) are cleared and treated as absent
	so print / both parties only see the live Sales Order body.
	"""
	name = cstr(preorder_name or "").strip()
	if not name:
		return None
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	_doc, data = kv_get(SUGGESTION_KV_SCOPE, name)
	if not isinstance(data, dict):
		return None
	change = data.get("change")
	if not isinstance(change, dict) or not change:
		return None
	if cstr(data.get("status") or "pending").lower() == "rejected":
		clear_pending_suggestion(name)
		frappe.db.commit()
		return None
	return data


def clear_pending_suggestion(preorder_name: str) -> bool:
	"""Delete the suggestion KV row for a Sales Order."""
	name = cstr(preorder_name or "").strip()
	if not name:
		return False
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	docname, _ = kv_get(SUGGESTION_KV_SCOPE, name)
	if not docname:
		return False
	frappe.delete_doc("Table Extra Data", docname, ignore_permissions=True)
	return True


_DETAIL_FIELD_LABELS = {
	"guest_address": "dirección",
	"address_line1": "dirección",
	"address": "dirección",
	"guest_name": "nombre",
	"guest_phone": "teléfono",
	"guest_email": "email",
	"guest_cuil": "CUIT",
	"guest_notes": "notas",
	"guest_observation": "observación",
	"guest_preferred_hours": "horario",
	"guest_preferred_hour_slots": "franja horaria",
	"guest_vehicle": "patente",
	"customer": "cliente",
	"customer_name": "nombre cliente",
	"delivery_date": "fecha entrega",
	"cashier_user": "cajero",
	"seller_ref_user": "vendedor",
	"warehouse": "depósito",
	"trip_name": "MAT",
	"vehicle": "patente",
	"driver": "chofer",
	"phone": "teléfono",
	"mobile_no": "teléfono",
	"email": "email",
	"email_id": "email",
	"tax_id": "CUIT",
	"tax_category": "cond. fiscal",
	"preferred_hours": "horario",
	"preferred_hour_slots": "franja horaria",
	"zone": "zona",
	"territory": "territorio",
	"customer_display_name": "nombre cliente",
	"additional_discount_amount": "descuento",
}

# Keys that only control apply behavior — never show in admin summaries.
_DETAIL_NOISE_KEYS = {
	"update_customer_address",
	"delivery_date_forced",
	"new_name",
	"paid_amount",
	"advance_paid",
}


def _suggestion_summary(change: dict) -> str:
	parts = []
	if change.get("details"):
		parts.append("details")
	if change.get("items"):
		parts.append(f"items:{len(change['items'])}")
	if "additional_discount_amount" in change:
		parts.append("discount")
	if change.get("logistics"):
		parts.append("logistics")
	return ",".join(parts) if parts else "suggestion"


def _fmt_sug_num(v) -> str:
	try:
		n = float(v or 0)
	except (TypeError, ValueError):
		return cstr(v)
	if abs(n - round(n)) < 1e-9:
		return str(int(round(n)))
	return cstr(round(n, 3))


def _field_label(key: str) -> str:
	return _DETAIL_FIELD_LABELS.get(key) or key.replace("_", " ")


def _clip_val(v: str, limit: int = 48) -> str:
	s = cstr(v or "").strip()
	if not s:
		return "—"
	if len(s) > limit:
		return s[: limit - 1] + "…"
	return s


def _suggestion_live(preorder_name: str) -> dict:
	"""Live order detail used to diff a queued suggestion ({} when unreadable)."""
	name = cstr(preorder_name or "").strip()
	if not name:
		return {}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import get_guest_preorder

		return get_guest_preorder(name) or {}
	except Exception:
		return {}


def _live_detail_value(live: dict, key: str, details: dict | None = None) -> str:
	"""Value the Pedidos form shows for ``key`` — the correct "before" of a diff.

	The form prefills dirección from the client's address (and patente from the
	MAT) when the order has no own value, so the raw tag is not what the seller saw.
	"""
	raw = cstr(live.get(key) or "").strip()
	if raw:
		return raw
	if key == "guest_address":
		# Client reassigned in the same suggestion: the address does not come from them.
		if cstr((details or {}).get("customer") or "").strip() not in ("", cstr(live.get("customer"))):
			return ""
		from erpnext.erpnext_integrations.ecommerce_api.api import _is_bucket_customer

		if _is_bucket_customer(live.get("customer"), live.get("customer_name")):
			return ""
		return cstr(live.get("address") or "").strip()
	if key in ("guest_vehicle", "vehicle"):
		return cstr(live.get("vehicle_plate") or live.get("vehicle") or live.get("guest_vehicle") or "").strip()
	if key == "warehouse":
		return cstr(live.get("pickup_location") or "").strip()
	return ""


def _drop_prefilled_details(live: dict, change: dict) -> dict:
	"""Remove address / plate values that only echo what the form prefilled.

	Applying them would stamp the order (and, for address, the client profile)
	with a change nobody proposed.
	"""
	details = change.get("details")
	if not isinstance(details, dict) or not live:
		return change
	kept = dict(details)
	for key in ("guest_address", "guest_vehicle"):
		if key not in kept:
			continue
		if key == "guest_address" and cint(kept.get("update_customer_address")):
			continue  # explicit "save to client" — keep even when the text matches
		value = cstr(kept.get(key) or "").strip()
		if value and value == _live_detail_value(live, key, details):
			kept.pop(key)
	if not any(k not in _DETAIL_NOISE_KEYS or k == "new_name" for k in kept):
		kept.pop("update_customer_address", None)
	out = {k: v for k, v in change.items() if k != "details"}
	if kept:
		out["details"] = kept
	return out


def _suggestion_diff(live: dict, change: dict) -> list[dict]:
	"""Structured diff of an order suggestion vs the live order (Revisar detail).

	Rows: ``item_add`` / ``item_remove`` (label, code, qty, rate), ``item_change``
	(label, code, changes) and ``field`` (label, from, to).
	"""
	if not isinstance(change, dict):
		return []
	live = live or {}
	out = []
	items = change.get("items")
	if isinstance(items, list):
		live_by = {
			cstr(r.get("item_code") or "").strip(): r
			for r in (live.get("items") or [])
			if isinstance(r, dict) and cstr(r.get("item_code") or "").strip()
		}
		progress = live.get("armado_progress")
		max_by = {
			cstr(r.get("item_code") or "").strip(): flt(r.get("requested_qty") or r.get("ordered_qty"))
			for r in ((progress.get("lines") if isinstance(progress, dict) else None) or [])
			if isinstance(r, dict)
		}
		sug_codes = set()
		for row in items:
			if not isinstance(row, dict):
				continue
			code = cstr(row.get("item_code") or "").strip()
			if not code:
				continue
			sug_codes.add(code)
			cur = live_by.get(code)
			label = cstr(row.get("item_name") or (cur or {}).get("item_name") or code)
			if not cur:
				out.append(
					{
						"kind": "item_add",
						"code": code,
						"label": label,
						"qty": flt(row.get("qty")),
						"rate": flt(row.get("rate")),
					}
				)
				continue
			pairs = [
				("cant", cur.get("qty"), row.get("qty"), ""),
				("precio", cur.get("rate"), row.get("rate"), ""),
				("desc", cur.get("discount_percentage"), row.get("discount_percentage"), "%"),
			]
			if row.get("requested_qty") is not None:
				pairs.insert(1, ("pedido", max_by.get(code) or cur.get("qty"), row.get("requested_qty"), ""))
			if "total_weight" in row:
				pairs.append(("peso", cur.get("total_weight"), row.get("total_weight"), " kg"))
			changes = [
				{"label": lbl, "from": f"{_fmt_sug_num(flt(x))}{unit}", "to": f"{_fmt_sug_num(flt(y))}{unit}"}
				for lbl, x, y, unit in pairs
				if abs(flt(x) - flt(y)) > 1e-9
			]
			if changes:
				out.append({"kind": "item_change", "code": code, "label": label, "changes": changes})
		for code, cur in live_by.items():
			if code not in sug_codes:
				out.append(
					{
						"kind": "item_remove",
						"code": code,
						"label": cstr(cur.get("item_name") or code),
						"qty": flt(cur.get("qty")),
						"rate": flt(cur.get("rate")),
					}
				)

	def add_field(key, prev, nxt):
		if prev != nxt:
			out.append({"kind": "field", "key": key, "label": _field_label(key), "from": prev, "to": nxt})

	details = change.get("details")
	if isinstance(details, dict):
		for key, next_v in details.items():
			if key not in _DETAIL_NOISE_KEYS:
				add_field(key, _live_detail_value(live, key, details), cstr(next_v or "").strip())
	if "additional_discount_amount" in change:
		prev_amt = flt(live.get("additional_discount_amount"))
		next_amt = flt(change.get("additional_discount_amount"))
		if abs(prev_amt - next_amt) > 1e-9:
			add_field("additional_discount_amount", _fmt_sug_num(prev_amt), _fmt_sug_num(next_amt))
	logistics = change.get("logistics")
	if isinstance(logistics, dict):
		for key in ("warehouse", "trip_name", "vehicle", "driver"):
			if key == "trip_name" and cint(logistics.get("clear_trip")):
				add_field(key, _live_detail_value(live, key), "")
			elif key in logistics:
				add_field(key, _live_detail_value(live, key), cstr(logistics.get(key) or "").strip())
	return out


def _suggestion_diff_text(diff: list[dict]) -> str:
	"""One-line form of ``_suggestion_diff`` for lists, bell and activity."""
	parts = []
	for row in diff:
		label = cstr(row.get("label"))
		if row["kind"] != "field" and len(label) > 42:
			label = label[:40] + "…"
		if row["kind"] == "item_add":
			parts.append(f"agregar {label} cant {_fmt_sug_num(row.get('qty'))}")
		elif row["kind"] == "item_remove":
			parts.append(f"quitar {label}")
		elif row["kind"] == "item_change":
			parts.append(
				f"{label} " + ", ".join(f"{c['label']} {c['from']} → {c['to']}" for c in row["changes"])
			)
		else:
			parts.append(f"{label}: {_clip_val(row['from'])} → {_clip_val(row['to'])}")
	return "; ".join(parts)


def _human_suggestion_summary(preorder_name: str, change: dict, live: dict | None = None) -> str:
	"""Readable diffs vs live SO, e.g. ``agregar ARCOR cant 2; dirección: vieja → nueva``."""
	if not cstr(preorder_name or "").strip() or not isinstance(change, dict):
		return _suggestion_summary(change if isinstance(change, dict) else {})
	if live is None:
		live = _suggestion_live(preorder_name)
	return _suggestion_diff_text(_suggestion_diff(live, change)) or _suggestion_summary(change)


def _assert_can_decide_seller_suggestion(sug: dict | None) -> None:
	"""Non-admins cannot approve/reject their own seller suggestion."""
	if not isinstance(sug, dict):
		return
	if cstr(sug.get("reason") or "") != REASON_SELLER_SUGGESTION:
		return
	actor = cstr(sug.get("actor") or "").strip()
	if not actor:
		return
	if is_creation_review_admin():
		return
	me = _acting_or_session_user()
	if me and actor == me:
		frappe.throw(
			_("You cannot approve or reject your own suggestion — ask an admin (Revisar)."),
			frappe.PermissionError,
		)


def _log_suggestion_activity(preorder_name: str, text: str, *, user: str | None = None) -> None:
	"""Write an Activity Info line attributed to the acting user (not API-key Admin)."""
	name = cstr(preorder_name or "").strip()
	msg = cstr(text or "").strip()
	if not name or not msg:
		return
	try:
		from erpnext.erpnext_integrations.ecommerce_api.doc_activity import log_doc_activity_info

		log_doc_activity_info("Sales Order", name, msg, user=user)
		try:
			from erpnext.erpnext_integrations.ecommerce_api.api import stamp_order_trace_part

			low = msg.lower()
			if low.startswith("queued a suggestion"):
				stamp_order_trace_part(name, "venta", user=user)
			elif "approved seller suggestion" in low:
				stamp_order_trace_part(name, "pedidos", user=user)
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"suggestion trace stamp {name}")
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"suggestion activity {name}")


def suggest_guest_preorder_change(preorder_name=None, change=None):
	"""Queue a seller suggestion without mutating Sales Order body fields.

	Stores the patch in Table Extra Data and parks the SO in Revisar
	(``custom_creation_review=Pending``, ``review_reason:seller_suggestion``).
	Admin confirm applies the patch; reject/delete discards it.
	"""
	name = cstr(preorder_name or "").strip()
	if not name:
		frappe.throw(_("preorder_name is required"), frappe.ValidationError)
	if not frappe.db.exists("Sales Order", name):
		frappe.throw(_("Sales Order {0} not found").format(name), frappe.DoesNotExistError)

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_is_guest_preorder_sales_order,
		_require_guest_preorder_visible,
		get_guest_preorder,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Not a Guest Preorder"), frappe.ValidationError)
	_require_guest_preorder_visible(so)
	if cint(so.docstatus) == 2:
		frappe.throw(_("Cannot suggest changes on an archived order"), frappe.ValidationError)

	norm = _normalize_suggestion_change(change)
	if not norm:
		frappe.throw(_("Suggestion change is empty"), frappe.ValidationError)

	actor = _acting_or_session_user()
	# Merge with any existing pending suggestion (latest keys win). details /
	# logistics merge per field — a second suggestion (e.g. address) must not
	# drop the first (e.g. notes). items is a full list: latest replaces it.
	prev = get_pending_suggestion(name) or {}
	prev_change = prev.get("change") if isinstance(prev.get("change"), dict) else {}
	merged = dict(prev_change)
	for key, val in norm.items():
		if key in ("details", "logistics") and isinstance(val, dict) and isinstance(merged.get(key), dict):
			merged[key] = {**merged[key], **val}
		else:
			merged[key] = val

	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set

	live = _suggestion_live(name)
	cleaned = _drop_prefilled_details(live, merged)
	if cleaned:
		merged = cleaned
	elif not prev_change:
		frappe.throw(_("Suggestion change is empty"), frappe.ValidationError)
	human = _human_suggestion_summary(name, merged, live)
	payload = {
		"change": merged,
		"actor": actor,
		"reason": REASON_SELLER_SUGGESTION,
		"summary": human or _suggestion_summary(merged),
		"status": "pending",
		"modified": str(frappe.utils.now_datetime()),
	}
	kv_set(SUGGESTION_KV_SCOPE, name, payload)
	mark_seller_amend_for_review(name, actor=actor, reason=REASON_SELLER_SUGGESTION)
	_log_suggestion_activity(
		name,
		_("queued a suggestion ({summary})").format(
			summary=payload.get("summary") or "suggestion",
		),
		user=actor,
	)
	frappe.db.commit()

	detail = get_guest_preorder(name)
	return {
		"ok": True,
		"name": name,
		"review_status": STATUS_PENDING,
		"suggestion": payload,
		"detail": detail,
	}


def apply_pending_suggestion(preorder_name: str) -> dict | None:
	"""Apply a queued seller suggestion (admin Revisar confirm). Returns applied payload or None."""
	name = cstr(preorder_name or "").strip()
	sug = get_pending_suggestion(name)
	if not sug:
		return None
	change = sug.get("change") if isinstance(sug.get("change"), dict) else {}
	if not change:
		clear_pending_suggestion(name)
		return None

	from erpnext.erpnext_integrations.ecommerce_api import api as guest_api

	# Suggestions queued before this check may still carry a prefilled address.
	# Read directly: if this fails, confirm must fail too rather than lose kg/discount.
	live = guest_api.get_guest_preorder(name) or {}
	change = _drop_prefilled_details(live, change)
	diff_text = _suggestion_diff_text(_suggestion_diff(live, change))
	if diff_text:
		sug = {**sug, "summary": diff_text}

	frappe.flags.applying_creation_review_suggestion = True
	try:
		details = change.get("details")
		if isinstance(details, dict) and details:
			# The seller's "save to client" box is off unless sent; the API default is on.
			details = {"update_customer_address": 0, **details}
			guest_api.update_guest_preorder_details(name, details, source="pedidos")

		logistics = change.get("logistics")
		if isinstance(logistics, dict) and logistics:
			guest_api.update_guest_preorder_logistics(
				name,
				warehouse=logistics.get("warehouse"),
				trip_name=logistics.get("trip_name"),
				vehicle=logistics.get("vehicle"),
				driver=logistics.get("driver"),
				clear_trip=1 if logistics.get("clear_trip") else 0,
				source="pedidos",
			)

		items = change.get("items")
		has_items = isinstance(items, list) and bool(items)
		if has_items or "additional_discount_amount" in change:
			live_items = [r for r in (live.get("items") or []) if isinstance(r, dict)]
			if has_items:
				# Keep kg measured on the scale: the items API clears any it is not sent.
				kg_by_code = {cstr(r.get("item_code")): r.get("total_weight") for r in live_items}
				items = [
					{"total_weight": kg_by_code.get(cstr(r.get("item_code"))), **r}
					for r in items
					if isinstance(r, dict)
				]
			else:
				# Discount-only: the items API needs the current lines alongside it.
				items = [
					{
						k: r.get(k)
						for k in ("item_code", "qty", "rate", "discount_percentage", "total_weight")
					}
					for r in live_items
				]
			disc = change.get("additional_discount_amount")
			if disc is None:
				disc = live.get("additional_discount_amount") or 0
			if items:
				guest_api.update_guest_preorder_items(name, items, disc, source="pedidos")
	finally:
		frappe.flags.applying_creation_review_suggestion = False

	clear_pending_suggestion(name)
	_log_suggestion_activity(
		name,
		_("approved seller suggestion ({summary})").format(
			summary=(sug.get("summary") if isinstance(sug, dict) else None) or "suggestion",
		),
	)
	return sug


def _normalize_customer_suggestion_change(change) -> dict:
	"""Accept JSON string / dict; keep only Customer fields sellers may suggest."""
	import json as _json

	if change is None or change == "":
		return {}
	if isinstance(change, str):
		raw = change.strip()
		if not raw or raw.lower() in ("null", "undefined", "none"):
			return {}
		try:
			change = _json.loads(raw)
		except Exception:
			frappe.throw(_("Invalid suggestion change JSON"), frappe.ValidationError)
	if not isinstance(change, dict):
		frappe.throw(_("change must be an object"), frappe.ValidationError)

	out = {}
	for key in _CUSTOMER_SUGGESTION_FIELDS:
		if key not in change:
			continue
		val = change.get(key)
		if val is None:
			continue
		s = cstr(val).strip()
		if s.lower() in ("null", "undefined"):
			continue
		out[key] = s
	# Alias phone → mobile_no for update_customer
	if "phone" in out and "mobile_no" not in out:
		out["mobile_no"] = out.pop("phone")
	elif "phone" in out:
		out.pop("phone", None)
	# Alias email → email_id
	if "email" in out and "email_id" not in out:
		out["email_id"] = out.pop("email")
	elif "email" in out:
		out.pop("email", None)
	# customer_name in a suggestion is the display label, not the doc id
	if "customer_name" in out and "customer_display_name" not in out:
		out["customer_display_name"] = out.pop("customer_name")
	elif "customer_name" in out:
		out.pop("customer_name", None)
	return out


def _customer_suggestion_summary(change: dict) -> str:
	"""Fallback machine summary (keys only). Prefer ``_human_customer_suggestion_summary``."""
	parts = []
	for key in (
		"customer_display_name",
		"customer_name",
		"phone",
		"mobile_no",
		"email",
		"email_id",
		"tax_id",
		"tax_category",
		"address_line1",
		"preferred_hours",
		"preferred_hour_slots",
		"zone",
		"client_access_pin",
		"client_phone_e164",
		"territory",
	):
		if key in (change or {}):
			parts.append(_field_label(key))
	return ", ".join(parts) if parts else "suggestion"


def _human_customer_suggestion_summary(customer_name: str, change: dict) -> str:
	"""Readable Customer diffs, e.g. ``dirección: vieja → nueva``."""
	name = cstr(customer_name or "").strip()
	if not isinstance(change, dict) or not change:
		return "suggestion"
	live = {}
	if name and frappe.db.exists("Customer", name):
		try:
			live["customer_display_name"] = cstr(
				frappe.db.get_value("Customer", name, "customer_name") or ""
			).strip()
			live["phone"] = cstr(frappe.db.get_value("Customer", name, "mobile_no") or "").strip()
			live["mobile_no"] = live["phone"]
			live["email"] = cstr(frappe.db.get_value("Customer", name, "email_id") or "").strip()
			live["email_id"] = live["email"]
			live["tax_id"] = cstr(frappe.db.get_value("Customer", name, "tax_id") or "").strip()
			live["tax_category"] = cstr(
				frappe.db.get_value("Customer", name, "tax_category") or ""
			).strip()
			live["territory"] = cstr(frappe.db.get_value("Customer", name, "territory") or "").strip()
			live["address_line1"] = cstr(_primary_address_line(name) or "").strip()
			if frappe.db.has_column("Customer", "custom_preferred_hours"):
				live["preferred_hours"] = cstr(
					frappe.db.get_value("Customer", name, "custom_preferred_hours") or ""
				).strip()
			# Zone / preferred hours live on Address / custom fields — best-effort.
			try:
				from erpnext.erpnext_integrations.ecommerce_api.api import _customer_address_zone_map

				geo = (_customer_address_zone_map([name]) or {}).get(name) or {}
				live["zone"] = cstr(geo.get("zone") or geo.get("territory") or "").strip()
			except Exception:
				pass
		except Exception:
			live = {}
	parts = []
	for key, next_v in change.items():
		if key in _DETAIL_NOISE_KEYS or key in ("client_access_pin",):
			# PIN changes: say the field changed, not the value.
			if key == "client_access_pin":
				parts.append(f"{_field_label(key)}: (cambio)")
			continue
		a = cstr(live.get(key) or "").strip()
		b = cstr(next_v or "").strip()
		if a != b:
			parts.append(f"{_field_label(key)}: {_clip_val(a)} → {_clip_val(b)}")
	return "; ".join(parts) if parts else _customer_suggestion_summary(change)


def get_pending_customer_suggestion(customer_name: str) -> dict | None:
	"""Return stored Customer suggestion payload or None."""
	name = cstr(customer_name or "").strip()
	if not name:
		return None
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	_doc, data = kv_get(CUSTOMER_SUGGESTION_KV_SCOPE, name)
	if not isinstance(data, dict):
		return None
	change = data.get("change")
	if not isinstance(change, dict) or not change:
		return None
	if cstr(data.get("status") or "pending").lower() == "rejected":
		clear_pending_customer_suggestion(name)
		frappe.db.commit()
		return None
	return data


def clear_pending_customer_suggestion(customer_name: str) -> bool:
	"""Delete the suggestion KV row for a Customer."""
	name = cstr(customer_name or "").strip()
	if not name:
		return False
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	docname, _ = kv_get(CUSTOMER_SUGGESTION_KV_SCOPE, name)
	if not docname:
		return False
	frappe.delete_doc("Table Extra Data", docname, ignore_permissions=True)
	return True


def suggest_customer_change(customer_name=None, change=None, actor=None, reason=None):
	"""Queue a Customer patch without mutating the live Customer.

	Stores the patch in Table Extra Data and parks the Customer in Revisar
	(``custom_creation_review=Pending``). Admin / assigned sales confirm applies it.

	``actor`` / ``reason`` let the client portal stamp ``client:…`` /
	``client_suggestion`` instead of the seller defaults.
	"""
	name = cstr(customer_name or "").strip()
	if not name:
		frappe.throw(_("customer_name is required"), frappe.ValidationError)
	if not frappe.db.exists("Customer", name):
		frappe.throw(_("Customer {0} not found").format(name), frappe.DoesNotExistError)

	norm = _normalize_customer_suggestion_change(change)
	if not norm:
		frappe.throw(_("Suggestion change is empty"), frappe.ValidationError)

	actor_s = cstr(actor or "").strip() or _acting_or_session_user()
	reason_s = cstr(reason or "").strip() or REASON_SELLER_SUGGESTION
	prev = get_pending_customer_suggestion(name) or {}
	prev_change = prev.get("change") if isinstance(prev.get("change"), dict) else {}
	merged = dict(prev_change)
	merged.update(norm)

	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set

	summary = _human_customer_suggestion_summary(name, merged) or _customer_suggestion_summary(merged)
	payload = {
		"change": merged,
		"actor": actor_s,
		"reason": reason_s,
		"summary": summary,
		"status": "pending",
		"modified": str(frappe.utils.now_datetime()),
	}
	kv_set(CUSTOMER_SUGGESTION_KV_SCOPE, name, payload)

	ensure_creation_review_custom_fields()
	if frappe.db.has_column("Customer", FIELDNAME):
		frappe.db.set_value("Customer", name, FIELDNAME, STATUS_PENDING, update_modified=False)

	frappe.db.commit()
	return {
		"ok": True,
		"name": name,
		"review_status": STATUS_PENDING,
		"suggestion": payload,
	}


def apply_pending_customer_suggestion(customer_name: str) -> dict | None:
	"""Apply a queued Customer suggestion (admin Revisar confirm)."""
	name = cstr(customer_name or "").strip()
	sug = get_pending_customer_suggestion(name)
	lead_name = cstr(frappe.db.get_value("Customer", name, "lead_name") or "").strip()

	change = sug.get("change") if isinstance(sug, dict) and isinstance(sug.get("change"), dict) else {}
	if sug and change:
		from erpnext.erpnext_integrations.ecommerce_api import api as guest_api

		# Remap display rename so it never collides with update_customer lookup arg.
		apply_change = dict(change)
		if "customer_name" in apply_change and "customer_display_name" not in apply_change:
			apply_change["customer_display_name"] = apply_change.pop("customer_name")
		elif "customer_name" in apply_change:
			apply_change.pop("customer_name", None)

		frappe.flags.applying_creation_review_suggestion = True
		try:
			guest_api.update_customer(name, **apply_change)
		finally:
			frappe.flags.applying_creation_review_suggestion = False
		clear_pending_customer_suggestion(name)
	elif sug:
		clear_pending_customer_suggestion(name)

	# Preventa Cliente drawer may have queued Lead field patches alongside.
	if lead_name:
		try:
			from erpnext.erpnext_integrations.ecommerce_api import preventa_api as pa

			lead_sug = pa.apply_pending_lead_suggestion(lead_name)
			if lead_sug and not sug:
				sug = lead_sug
		except Exception:
			frappe.log_error(frappe.get_traceback(), "apply pending lead suggestion")

	return sug


def _owner_full_name(owner: str) -> str:
	owner = cstr(owner or "").strip()
	if not owner:
		return ""
	full = frappe.db.get_value("User", owner, "full_name")
	return cstr(full or owner)


def _primary_address_line(customer: str) -> str | None:
	customer = cstr(customer or "").strip()
	if not customer:
		return None
	# The primary first: one-off delivery addresses are linked to the client too.
	primary = frappe.db.get_value("Customer", customer, "customer_primary_address")
	line = frappe.db.get_value("Address", primary, "address_line1") if primary else None
	if cstr(line or "").strip():
		return cstr(line).strip()
	rows = frappe.get_all(
		"Dynamic Link",
		filters={"link_doctype": "Customer", "link_name": customer, "parenttype": "Address"},
		fields=["parent"],
		limit_page_length=5,
		ignore_permissions=True,
	)
	for row in rows or []:
		line = frappe.db.get_value("Address", row.parent, "address_line1")
		if cstr(line or "").strip():
			return cstr(line).strip()
	return None


def _normalize_kind(kind) -> str:
	raw = cstr(kind or "").strip().lower()
	if raw in ("customer", "client", "clients", "cliente", "clientes"):
		return "customer"
	if raw in ("order", "orders", "pedido", "pedidos", "preorder", "sales_order"):
		return "order"
	frappe.throw(_("kind must be customer or order"), frappe.ValidationError)


def _normalize_status(status) -> str | None:
	raw = cstr(status or "").strip()
	if not raw or raw.lower() in ("null", "undefined", "all", "*"):
		return None
	low = raw.lower()
	if low in ("pending", "open", "pendiente"):
		return STATUS_PENDING
	if low in ("confirmed", "done", "approved", "confirmado", "listo"):
		return STATUS_CONFIRMED
	if raw in (STATUS_PENDING, STATUS_CONFIRMED):
		return raw
	frappe.throw(_("Invalid status"), frappe.ValidationError)


def list_creation_reviews(kind="customer", status="Pending", limit=100, start=0):
	"""List pending/confirmed creation-review rows for Revisión tabs."""
	ensure_creation_review_custom_fields()
	kind = _normalize_kind(kind)
	status_filter = _normalize_status(status)
	limit = max(1, min(cint(limit) or 100, 500))
	start = max(0, cint(start) or 0)

	if not frappe.db.has_column(
		"Customer" if kind == "customer" else "Sales Order", FIELDNAME
	):
		return []

	if kind == "customer":
		filters = {"disabled": 0}
		if status_filter:
			filters[FIELDNAME] = status_filter
		else:
			filters[FIELDNAME] = ["in", [STATUS_PENDING, STATUS_CONFIRMED]]
		rows = frappe.get_all(
			"Customer",
			filters=filters,
			fields=[
				"name",
				"customer_name",
				"mobile_no",
				"email_id",
				"territory",
				"tax_id",
				"owner",
				"creation",
				"modified",
				FIELDNAME,
			],
			order_by="creation desc",
			limit_start=start,
			limit_page_length=limit,
			ignore_permissions=True,
		)
		out = []
		for r in rows:
			out.append(
				{
					"kind": "customer",
					"name": r.name,
					"customer_name": r.customer_name or r.name,
					"phone": r.mobile_no,
					"email": r.email_id,
					"territory": r.territory,
					"tax_id": r.tax_id,
					"address_line1": _primary_address_line(r.name),
					"owner": r.owner,
					"owner_full_name": _owner_full_name(r.owner),
					"creation": str(r.creation) if r.creation else None,
					"modified": str(r.modified) if r.modified else None,
					"review_status": getattr(r, FIELDNAME, None) or status_filter,
					"has_suggestion": False,
					"suggestion_summary": None,
					"suggestion_actor": None,
				}
			)
		# Batch-attach pending seller suggestions for Revisar UI.
		try:
			from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get_many

			names = [r["name"] for r in out if r.get("name")]
			sug_map = kv_get_many(CUSTOMER_SUGGESTION_KV_SCOPE, names) if names else {}
			for row in out:
				data = sug_map.get(row["name"]) or {}
				change = data.get("change") if isinstance(data, dict) else None
				status = cstr(data.get("status") or "pending").lower() if isinstance(data, dict) else ""
				if isinstance(change, dict) and change and status != "rejected":
					row["has_suggestion"] = True
					# Always recompute so Revisar shows field values, not stale "address_line1".
					row["suggestion_summary"] = (
						_human_customer_suggestion_summary(row["name"], change)
						or data.get("summary")
						or _customer_suggestion_summary(change)
					)
					row["suggestion_actor"] = cstr(data.get("actor") or "") or None
					row["suggestion_change"] = change
		except Exception:
			frappe.log_error(frappe.get_traceback(), "list_creation_reviews customer suggestion attach")
		if not viewer_is_review_admin():
			out = [row for row in out if viewer_can_see_review_order(row.get("name"))]
		return out

	# Orders = guest preorders only
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		GUEST_PREORDER_REMARKS_TAG,
		_display_status_from_row,
		_guest_preorder_tag_fieldname,
	)

	tag_fn = _guest_preorder_tag_fieldname()
	if not tag_fn:
		return []

	filters = {"docstatus": ["<", 2]}
	if status_filter:
		filters[FIELDNAME] = status_filter
	else:
		filters[FIELDNAME] = ["in", [STATUS_PENDING, STATUS_CONFIRMED]]
	filters[tag_fn] = ["like", f"%{GUEST_PREORDER_REMARKS_TAG}%"]

	rows = frappe.get_all(
		"Sales Order",
		filters=filters,
		fields=[
			"name",
			"customer",
			"customer_name",
			"grand_total",
			"currency",
			"status",
			"docstatus",
			"transaction_date",
			"delivery_date",
			"owner",
			"creation",
			"modified",
			"advance_paid",
			tag_fn,
			FIELDNAME,
		],
		order_by="creation desc",
		limit_start=start,
		limit_page_length=limit,
		ignore_permissions=True,
	)
	out = []
	for r in rows:
		tags = {}
		for part in str(getattr(r, tag_fn, None) or "").split("|"):
			part = part.strip()
			if ":" in part:
				key, val = part.split(":", 1)
				tags[key.strip()] = val.strip()
		out.append(
			{
				"kind": "order",
				"name": r.name,
				"customer": r.customer,
				"customer_name": r.customer_name
				or frappe.db.get_value("Customer", r.customer, "customer_name")
				or r.customer,
				"guest_name": tags.get("guest_name"),
				"guest_phone": tags.get("guest_phone"),
				"guest_address": tags.get("guest_address"),
				"grand_total": float(r.grand_total or 0),
				"currency": r.currency,
				"status": r.status,
				"display_status": _display_status_from_row(
					r.docstatus, r.status, r.grand_total, getattr(r, "advance_paid", 0)
				),
				"docstatus": r.docstatus,
				"transaction_date": str(r.transaction_date) if r.transaction_date else None,
				"delivery_date": str(r.delivery_date) if r.delivery_date else None,
				"owner": r.owner,
				"owner_full_name": _owner_full_name(r.owner),
				"creation": str(r.creation) if r.creation else None,
				"modified": str(r.modified) if r.modified else None,
				"review_status": getattr(r, FIELDNAME, None) or status_filter,
				"review_reason": tags.get("review_reason") or None,
				"seller_ref_user": tags.get("seller_ref") or None,
				"has_suggestion": False,
				"suggestion_summary": None,
				"suggestion_actor": None,
			}
		)

	# Batch-attach pending seller suggestions for Revisar UI.
	try:
		from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get_many

		names = [r["name"] for r in out if r.get("name")]
		sug_map = kv_get_many(SUGGESTION_KV_SCOPE, names) if names else {}
		for row in out:
			data = sug_map.get(row["name"]) or {}
			change = data.get("change") if isinstance(data, dict) else None
			status = cstr(data.get("status") or "pending").lower() if isinstance(data, dict) else ""
			if isinstance(change, dict) and change and status != "rejected":
				row["has_suggestion"] = True
				# Recompute human diffs so Revisar never shows only "details"/"suggestion".
				live = _suggestion_live(row["name"])
				row["suggestion_summary"] = _human_suggestion_summary(row["name"], change, live)
				row["suggestion_diff"] = _suggestion_diff(live, change)
				row["suggestion_actor"] = cstr(data.get("actor") or "") or None
				row["suggestion_change"] = change
	except Exception:
		frappe.log_error(frappe.get_traceback(), "list_creation_reviews suggestion attach")

	if not viewer_is_review_admin():
		out = [row for row in out if viewer_can_see_review_order(row.get("customer"))]
	return out


def confirm_creation_review(kind=None, name=None):
	"""Mark a pending creation as Confirmed (leave the Revisión queue).

	For orders/customers: applies any queued seller suggestion first, then confirms.
	"""
	ensure_creation_review_custom_fields()
	kind = _normalize_kind(kind)
	name = cstr(name or "").strip()
	if not name:
		frappe.throw(_("name is required"), frappe.ValidationError)

	doctype = "Customer" if kind == "customer" else "Sales Order"
	if not frappe.db.exists(doctype, name):
		frappe.throw(_("{0} {1} not found").format(doctype, name), frappe.DoesNotExistError)

	cust_for_scope = name if kind == "customer" else frappe.db.get_value("Sales Order", name, "customer")
	if not viewer_can_see_review_order(cust_for_scope):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	applied = None
	if kind == "order":
		from erpnext.erpnext_integrations.ecommerce_api.api import _is_guest_preorder_sales_order

		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", name)
		frappe.flags.ignore_permissions = False
		if not _is_guest_preorder_sales_order(so):
			frappe.throw(_("Not a Guest Preorder"), frappe.ValidationError)
		_assert_can_decide_seller_suggestion(get_pending_suggestion(name))
		applied = apply_pending_suggestion(name)
	elif kind == "customer":
		_assert_can_decide_seller_suggestion(get_pending_customer_suggestion(name))
		applied = apply_pending_customer_suggestion(name)

	frappe.flags.approving_creation_review = True
	try:
		frappe.db.set_value(doctype, name, FIELDNAME, STATUS_CONFIRMED)
		# Notify the suggestion actor once (bell → dismiss after seen).
		try:
			actor = ""
			summary = ""
			if isinstance(applied, dict):
				actor = cstr(applied.get("actor") or "").strip()
				summary = cstr(applied.get("summary") or "").strip()
			if not actor:
				# Creation without suggestion payload — use review_actor / owner when present.
				if kind == "order":
					from erpnext.erpnext_integrations.ecommerce_api.api import (
						_parse_remarks_tags,
						_guest_preorder_tag_text,
					)

					tags = _parse_remarks_tags(
						_guest_preorder_tag_text(frappe.get_doc("Sales Order", name))
					)
					actor = cstr(tags.get("review_actor") or tags.get("seller_ref") or "").strip()
				else:
					actor = cstr(frappe.db.get_value("Customer", name, "owner") or "").strip()
			if kind == "order":
				from erpnext.erpnext_integrations.ecommerce_api.doc_activity import (
					log_doc_activity_info,
					resolve_activity_actor,
				)

				approver = resolve_activity_actor()
				if actor and actor != approver:
					log_doc_activity_info(
						"Sales Order",
						name,
						_("approved this order (requested by {0})").format(actor),
						user=approver,
					)
				else:
					log_doc_activity_info(
						"Sales Order",
						name,
						_("approved this order"),
						user=approver,
					)
			if actor:
				_record_my_outcome(
					kind=kind,
					name=name,
					actor=actor,
					status="approved",
					summary=summary
					or (
						frappe.db.get_value("Customer", name, "customer_name")
						if kind == "customer"
						else name
					),
				)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "record my review outcome")
		frappe.db.commit()
	finally:
		frappe.flags.approving_creation_review = False
	return {
		"ok": True,
		"kind": kind,
		"name": name,
		"review_status": STATUS_CONFIRMED,
		"suggestion_applied": bool(applied),
	}


def delete_creation_review(kind=None, name=None):
	"""Delete (or disable/cancel) a pending creation and clear it from the queue."""
	ensure_creation_review_custom_fields()
	kind = _normalize_kind(kind)
	name = cstr(name or "").strip()
	if not name:
		frappe.throw(_("name is required"), frappe.ValidationError)

	if kind == "customer":
		if not frappe.db.exists("Customer", name):
			frappe.throw(_("Customer {0} not found").format(name), frappe.DoesNotExistError)
		if not viewer_can_see_review_order(name):
			frappe.throw(_("Not permitted"), frappe.PermissionError)

		# Seller suggestion reject: keep Customer body, discard queued patch.
		sug = get_pending_customer_suggestion(name)
		if (
			isinstance(sug, dict)
			and isinstance(sug.get("change"), dict)
			and sug.get("change")
			and cstr(sug.get("reason") or "") == REASON_SELLER_SUGGESTION
			and cstr(sug.get("status") or "pending").lower() != "rejected"
		):
			_assert_can_decide_seller_suggestion(sug)
			clear_pending_customer_suggestion(name)
			lead_name = cstr(frappe.db.get_value("Customer", name, "lead_name") or "").strip()
			if lead_name:
				try:
					from erpnext.erpnext_integrations.ecommerce_api import preventa_api as pa

					pa.clear_pending_lead_suggestion(lead_name)
				except Exception:
					frappe.log_error(frappe.get_traceback(), "clear pending lead suggestion")
			if frappe.db.has_column("Customer", FIELDNAME):
				frappe.db.set_value("Customer", name, FIELDNAME, STATUS_CONFIRMED)
			frappe.db.commit()
			return {
				"ok": True,
				"kind": kind,
				"name": name,
				"action": "suggestion_rejected",
				"suggestion": None,
			}

		# Linked transactional docs → disable instead of hard-delete.
		linked = False
		for dt in ("Sales Order", "Sales Invoice", "Delivery Note", "Payment Entry"):
			if frappe.db.exists(dt, {"customer": name, "docstatus": ["<", 2]}):
				linked = True
				break

		if linked:
			frappe.db.set_value("Customer", name, "disabled", 1)
			if frappe.db.has_column("Customer", FIELDNAME):
				frappe.db.set_value("Customer", name, FIELDNAME, STATUS_CONFIRMED)
			frappe.db.commit()
			return {
				"ok": True,
				"kind": kind,
				"name": name,
				"action": "disabled",
			}

		frappe.delete_doc("Customer", name, ignore_permissions=True, force=True)
		frappe.db.commit()
		return {"ok": True, "kind": kind, "name": name, "action": "deleted"}

	# Order → delete draft guest preorders; cancel submitted ones
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_is_guest_preorder_sales_order,
		cancel_guest_preorder,
	)

	if not frappe.db.exists("Sales Order", name):
		frappe.throw(_("Sales Order {0} not found").format(name), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Not a Guest Preorder"), frappe.ValidationError)
	if not viewer_can_see_review_order(so.customer):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	# Seller suggestion reject: keep the SO body as-is, discard the queued patch
	# (no red leftover state — printing / both parties see the live order only).
	sug = get_pending_suggestion(name)
	if (
		isinstance(sug, dict)
		and isinstance(sug.get("change"), dict)
		and sug.get("change")
		and cstr(sug.get("reason") or "") == REASON_SELLER_SUGGESTION
		and cstr(sug.get("status") or "pending").lower() != "rejected"
	):
		_assert_can_decide_seller_suggestion(sug)
		summary = sug.get("summary") or "suggestion"
		actor = sug.get("actor") or ""
		_log_suggestion_activity(
			name,
			_("Seller suggestion rejected / discarded ({summary}) — proposed by {actor}").format(
				summary=summary,
				actor=actor or "—",
			),
		)
		clear_pending_suggestion(name)
		if frappe.db.has_column("Sales Order", FIELDNAME):
			frappe.db.set_value("Sales Order", name, FIELDNAME, STATUS_CONFIRMED)
		frappe.db.commit()
		return {
			"ok": True,
			"kind": kind,
			"name": name,
			"action": "suggestion_rejected",
			"suggestion": None,
		}

	clear_pending_suggestion(name)

	if cint(so.docstatus) == 0:
		frappe.delete_doc("Sales Order", name, ignore_permissions=True, force=True)
		frappe.db.commit()
		return {"ok": True, "kind": kind, "name": name, "action": "deleted"}

	result = cancel_guest_preorder(name)
	if frappe.db.exists("Sales Order", name) and frappe.db.has_column("Sales Order", FIELDNAME):
		frappe.db.set_value("Sales Order", name, FIELDNAME, STATUS_CONFIRMED)
		frappe.db.commit()
	return {
		"ok": True,
		"kind": kind,
		"name": name,
		"action": "cancelled",
		"detail": result,
	}


def count_pending_creation_reviews():
	"""Lightweight counts for notification badges."""
	ensure_creation_review_custom_fields()
	out = {"customers": 0, "orders": 0}
	if frappe.db.has_column("Customer", FIELDNAME):
		out["customers"] = cint(
			frappe.db.count("Customer", {FIELDNAME: STATUS_PENDING, "disabled": 0})
		)
	if frappe.db.has_column("Sales Order", FIELDNAME):
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			GUEST_PREORDER_REMARKS_TAG,
			_guest_preorder_tag_fieldname,
		)

		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn:
			out["orders"] = cint(
				frappe.db.count(
					"Sales Order",
					{
						FIELDNAME: STATUS_PENDING,
						"docstatus": ["<", 2],
						tag_fn: ["like", f"%{GUEST_PREORDER_REMARKS_TAG}%"],
					},
				)
			)
	out["total"] = out["customers"] + out["orders"]
	if not viewer_is_review_admin():
		# Salesman: only assigned clients (same filter as list_creation_reviews).
		pending_orders = list_creation_reviews(kind="order", status=STATUS_PENDING, limit=500)
		pending_cust = list_creation_reviews(kind="customer", status=STATUS_PENDING, limit=500)
		out["orders"] = len(pending_orders or [])
		out["customers"] = len(pending_cust or [])
		out["total"] = out["customers"] + out["orders"]
	return out


def _record_my_outcome(kind: str, name: str, actor: str, status: str, summary: str) -> None:
	"""Persist a one-shot outcome for the requester’s notification bell."""
	actor = cstr(actor or "").strip()
	name = cstr(name or "").strip()
	kind = cstr(kind or "").strip()
	if not actor or not name or not kind:
		return
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set

	row_key = f"{kind}:{name}:{actor}"
	title = name
	if kind == "customer":
		title = cstr(frappe.db.get_value("Customer", name, "customer_name") or name)
	elif kind == "order":
		title = cstr(frappe.db.get_value("Sales Order", name, "customer_name") or name)
	kv_set(
		MY_OUTCOME_KV_SCOPE,
		row_key,
		{
			"kind": kind,
			"name": name,
			"actor": actor,
			"status": cstr(status or "approved"),
			"summary": cstr(summary or "")[:240],
			"title": title[:140],
			"at": str(frappe.utils.now_datetime()),
		},
	)
	# Re-amber the Preventa "Órdenes pendientes" tile for the requester.
	if kind == "order" and cstr(status or "").lower() == "approved":
		try:
			from erpnext.erpnext_integrations.ecommerce_api.preventa_api import (
				clear_order_attention_seen,
			)

			clear_order_attention_seen(actor, name)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "clear_order_attention_seen failed")


def _iter_suggestion_kv(scope: str, actor: str) -> list[dict]:
	"""Pending suggestion rows in ``scope`` owned by ``actor``."""
	actor = cstr(actor or "").strip()
	if not actor or not scope:
		return []
	rows = frappe.get_all(
		"Table Extra Data",
		filters={"scope": scope},
		fields=["row_key", "data_json"],
		limit_page_length=500,
		ignore_permissions=True,
	)
	import json

	out = []
	for row in rows or []:
		raw = row.get("data_json")
		try:
			data = json.loads(raw) if raw else {}
		except Exception:
			data = {}
		if not isinstance(data, dict):
			continue
		if cstr(data.get("actor") or "").strip() != actor:
			continue
		if cstr(data.get("status") or "pending").lower() == "rejected":
			continue
		change = data.get("change")
		if not isinstance(change, dict) or not change:
			continue
		out.append(
			{
				"row_key": cstr(row.get("row_key") or ""),
				"data": data,
			}
		)
	return out


@frappe.whitelist(allow_guest=True)
def list_my_review_requests():
	"""Bell inbox: my pending suggestions + one-shot approved outcomes.

	Reusable later for other operators (drivers, repositor, …) with the same shape.
	"""
	actor = _acting_or_session_user()
	if not actor or actor in ("Guest", "guest"):
		return {"pending": [], "approved": []}

	pending = []
	for item in _iter_suggestion_kv(CUSTOMER_SUGGESTION_KV_SCOPE, actor):
		name = item["row_key"]
		data = item["data"]
		title = cstr(frappe.db.get_value("Customer", name, "customer_name") or name)
		pending.append(
			{
				"id": f"customer:{name}",
				"kind": "customer",
				"name": name,
				"title": title,
				"summary": cstr(data.get("summary") or "")[:240],
				"status": "pending",
				"modified": cstr(data.get("modified") or ""),
			}
		)
	for item in _iter_suggestion_kv(SUGGESTION_KV_SCOPE, actor):
		name = item["row_key"]
		data = item["data"]
		title = cstr(frappe.db.get_value("Sales Order", name, "customer_name") or name)
		pending.append(
			{
				"id": f"order:{name}",
				"kind": "order",
				"name": name,
				"title": title,
				"summary": cstr(data.get("summary") or "")[:240],
				"status": "pending",
				"modified": cstr(data.get("modified") or ""),
			}
		)

	approved = []
	outcome_rows = frappe.get_all(
		"Table Extra Data",
		filters={"scope": MY_OUTCOME_KV_SCOPE},
		fields=["name", "row_key", "data_json"],
		limit_page_length=200,
		ignore_permissions=True,
	)
	import json

	for row in outcome_rows or []:
		raw = row.get("data_json")
		try:
			data = json.loads(raw) if raw else {}
		except Exception:
			data = {}
		if not isinstance(data, dict):
			continue
		if cstr(data.get("actor") or "").strip() != actor:
			continue
		if cstr(data.get("status") or "").lower() != "approved":
			continue
		kind = cstr(data.get("kind") or "")
		name = cstr(data.get("name") or "")
		if not kind or not name:
			continue
		approved.append(
			{
				"id": f"{kind}:{name}",
				"kind": kind,
				"name": name,
				"title": cstr(data.get("title") or name),
				"summary": cstr(data.get("summary") or "")[:240],
				"status": "approved",
				"modified": cstr(data.get("at") or ""),
				"outcome_key": cstr(row.get("row_key") or ""),
			}
		)

	pending.sort(key=lambda r: r.get("modified") or "", reverse=True)
	approved.sort(key=lambda r: r.get("modified") or "", reverse=True)
	return {"pending": pending, "approved": approved}


@frappe.whitelist(allow_guest=True)
def cancel_my_review_request(kind=None, name=None):
	"""Requester cancels their own pending suggestion (does not delete the live doc)."""
	kind = _normalize_kind(kind)
	name = cstr(name or "").strip()
	if not name:
		frappe.throw(_("name is required"), frappe.ValidationError)
	actor = _acting_or_session_user()

	if kind == "customer":
		sug = get_pending_customer_suggestion(name)
		if not sug:
			frappe.throw(_("No pending suggestion"), frappe.ValidationError)
		if cstr(sug.get("actor") or "").strip() != actor and not is_creation_review_admin(actor):
			frappe.throw(_("Not permitted"), frappe.PermissionError)
		clear_pending_customer_suggestion(name)
		# If parked only for this suggestion, clear Pending flag.
		if frappe.db.has_column("Customer", FIELDNAME):
			if frappe.db.get_value("Customer", name, FIELDNAME) == STATUS_PENDING:
				frappe.db.set_value("Customer", name, FIELDNAME, "", update_modified=False)
	else:
		sug = get_pending_suggestion(name)
		if not sug:
			frappe.throw(_("No pending suggestion"), frappe.ValidationError)
		if cstr(sug.get("actor") or "").strip() != actor and not is_creation_review_admin(actor):
			frappe.throw(_("Not permitted"), frappe.PermissionError)
		clear_pending_suggestion(name)
		if frappe.db.has_column("Sales Order", FIELDNAME):
			if frappe.db.get_value("Sales Order", name, FIELDNAME) == STATUS_PENDING:
				# Keep Pending if the SO itself was created as a review draft.
				from erpnext.erpnext_integrations.ecommerce_api.api import (
					_parse_remarks_tags,
					_guest_preorder_tag_text,
				)

				tags = _parse_remarks_tags(
					_guest_preorder_tag_text(frappe.get_doc("Sales Order", name))
				)
				if cstr(tags.get("review_reason") or "") == REASON_SELLER_SUGGESTION:
					frappe.db.set_value("Sales Order", name, FIELDNAME, "", update_modified=False)

	frappe.db.commit()
	return {"ok": True, "kind": kind, "name": name, "action": "cancelled"}


@frappe.whitelist(allow_guest=True)
def dismiss_my_review_outcome(kind=None, name=None):
	"""Dismiss a one-shot approved notice after the requester has seen it."""
	kind = _normalize_kind(kind)
	name = cstr(name or "").strip()
	actor = _acting_or_session_user()
	if not name or not actor:
		frappe.throw(_("name is required"), frappe.ValidationError)
	row_key = f"{kind}:{name}:{actor}"
	docname = frappe.db.get_value(
		"Table Extra Data", {"scope": MY_OUTCOME_KV_SCOPE, "row_key": row_key}, "name"
	)
	if docname:
		frappe.delete_doc("Table Extra Data", docname, ignore_permissions=True)
		frappe.db.commit()
	return {"ok": True, "kind": kind, "name": name, "action": "dismissed"}
