# Copyright (c) 2026, SilkOS and contributors
"""Public ops kiosk APIs for /check (showcase) and /armado (pick sheet).

PIN gating is enforced in the Next.js UI (Admin PIN). These endpoints are
allow_guest so kiosk tablets can call through the Next proxy without a
staff login session — same pattern as catalog.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, getdate, today

from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get, kv_set


# Internal EAN-13 prefix for armado sheets. Retail product barcodes must not use
# 290… (in-store / internal range). Lookup on /armado prefers this prefix.
ARMADO_EAN13_PREFIX = "290"

# Pedidos → /armado deep-link (theater hash). Opens any SO for ~1h even outside list filters.
ARMADO_ACCESS_TTL_SECONDS = 3600


def _ean13_check_digit(body12: str) -> str:
	odds = sum(int(body12[i]) for i in range(0, 12, 2))
	evens = sum(int(body12[i]) for i in range(1, 12, 2))
	return str((10 - ((odds + evens * 3) % 10)) % 10)


def armado_ean13_for_order(so_name: str) -> str:
	"""Deterministic EAN-13 for a Sales Order — never collides with product barcodes (290…)."""
	digest = hashlib.sha1((so_name or "").encode("utf-8")).hexdigest()
	n = int(digest[:12], 16) % (10**9)
	body = f"{ARMADO_EAN13_PREFIX}{n:09d}"[:12]
	return body + _ean13_check_digit(body)


def is_armado_ean13(code: str) -> bool:
	raw = str(code or "").strip()
	return len(raw) == 13 and raw.isdigit() and raw.startswith(ARMADO_EAN13_PREFIX)


def _guest_tag_field():
	from erpnext.erpnext_integrations.ecommerce_api.api import _guest_preorder_tag_fieldname

	return _guest_preorder_tag_fieldname()


def _require_pin(pin: str | None) -> None:
	"""Optional hardening for writes — validate POS admin PIN when provided."""
	pin = str(pin or "").strip()
	if not pin:
		return
	from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import validate_admin_pin

	res = validate_admin_pin(pin)
	if not (isinstance(res, dict) and res.get("authorized")):
		frappe.throw(_("Incorrect admin PIN"), frappe.AuthenticationError)


def _require_admin_pin(pin: str | None) -> None:
	"""Mandatory company admin PIN (archive / destructive kiosk actions)."""
	pin = str(pin or "").strip()
	if not pin:
		frappe.throw(_("Admin PIN required"), frappe.AuthenticationError)
	from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import validate_admin_pin

	res = validate_admin_pin(pin)
	if not (isinstance(res, dict) and res.get("authorized")):
		frappe.throw(_("Incorrect admin PIN"), frappe.AuthenticationError)


def _ops_identity_from_acting_user() -> dict | None:
	"""Build an ops-operator identity from the shop session (no PIN).

	Used when a logged-in staff user opens Armado / ops pages without re-entering PIN.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.company_context import is_desk_admin
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
		_acting_username,
		get_user_app_permissions,
	)

	user = (_acting_username() or "").strip()
	if not user or user.lower() in ("guest", "null", "none", "undefined"):
		user = (frappe.session.user or "").strip()
	if not user or user.lower() in ("guest", "null", "none", "undefined"):
		return None

	if is_desk_admin(user):
		return {
			"authorized": True,
			"kind": "admin",
			"employee": None,
			"employee_name": None,
			"user_id": user,
			"permissions": ["*"],
			"pin_configured": True,
		}

	info = None
	try:
		info = get_user_app_permissions(user)
	except Exception:
		info = None
	perms = list((info or {}).get("permissions") or [])
	source = (info or {}).get("source") or "roles"
	if source == "admin" or "*" in perms:
		return {
			"authorized": True,
			"kind": "admin",
			"employee": None,
			"employee_name": None,
			"user_id": user,
			"permissions": ["*"],
			"pin_configured": True,
		}

	emp = frappe.db.get_value(
		"Employee",
		{"user_id": user},
		["name", "employee_name", "status"],
		as_dict=True,
	)
	if emp and (emp.status or "") != "Active":
		emp = None
	return {
		"authorized": True,
		"kind": "employee",
		"employee": emp.name if emp else None,
		"employee_name": (emp.employee_name if emp else None) or user,
		"user_id": user,
		"permissions": perms,
		"pin_configured": True,
	}


def _attribute_activity_to(identity: dict | None) -> None:
	"""Activity (Version / Comment) of this request belongs to the PIN employee."""
	user = cstr((identity or {}).get("user_id") or "").strip() if isinstance(identity, dict) else ""
	if user:
		from erpnext.erpnext_integrations.ecommerce_api.doc_activity import set_request_activity_actor

		set_request_activity_actor(user)


def _require_ops_operator(pin: str | None) -> dict:
	"""Require admin/employee 6-digit PIN, or a logged-in acting user (empty pin)."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import resolve_ops_pin

	raw = str(pin or "").strip()
	if raw:
		res = resolve_ops_pin(raw)
		if not (isinstance(res, dict) and res.get("authorized")):
			frappe.throw(_("Incorrect PIN"), frappe.AuthenticationError)
		_attribute_activity_to(res)
		return res

	identity = _ops_identity_from_acting_user()
	if identity and identity.get("authorized"):
		return identity
	frappe.throw(_("PIN required"), frappe.AuthenticationError)


def _operator_label(identity: dict | None) -> str:
	if not isinstance(identity, dict):
		return "—"
	if identity.get("kind") == "admin":
		return "Admin"
	name = str(identity.get("employee_name") or identity.get("employee") or "").strip()
	return name or "—"


def _log_armado_operator(so_name: str, identity: dict, *, via: str = "armado") -> None:
	"""Operator is already stamped on armado progress + Info activity actor.

	Formerly wrote Version rows for ``weighed_by`` / ``weighed_via`` which flooded
	Actividad with technical null→armado_items noise. Kept as a no-op so callers
	do not need to change.
	"""
	return


def _armado_mode_label(sources) -> str:
	"""Human label for Activity: manual / automático / both."""
	srcs = {cstr(s).strip() for s in (sources or []) if cstr(s).strip()}
	has_scale = "scale" in srcs
	has_manual = "manual" in srcs
	if has_scale and has_manual:
		return f"{_('manual')} + {_('automático')}"
	if has_scale:
		return _("automático")
	if has_manual:
		return _("manual")
	return ""


ARMADO_PROGRESS_EVENT_CAP = 100


def _armado_progress_scope(so_name: str) -> str:
	return f"ops.armado.progress::{so_name}"


def _empty_armado_progress() -> dict:
	return {"lines": {}, "boxes": {"count": 0, "by": "", "at": ""}, "events": []}


def _handoff_public(progress: dict | None) -> dict | None:
	h = (progress or {}).get("handoff") if isinstance(progress, dict) else None
	if not isinstance(h, dict):
		return None
	from erpnext.erpnext_integrations.ecommerce_api.api import _normalize_handoff_kind

	kind = _normalize_handoff_kind(h.get("kind"))
	if not kind:
		return None
	return {
		"kind": kind,
		"at": cstr(h.get("at") or "").strip() or None,
		"by": cstr(h.get("by") or "").strip() or None,
	}


def _blankish(raw) -> bool:
	s = cstr(raw or "").strip().lower()
	return s in ("", "null", "undefined", "none")


def _pod_public(progress: dict | None) -> dict | None:
	"""Warehouse pickup PoD (same fields Pedidos shows for route delivery)."""
	p = (progress or {}).get("pod") if isinstance(progress, dict) else None
	if not isinstance(p, dict):
		return None
	outcome = cstr(p.get("outcome") or "").strip()
	if outcome not in ("Delivered", "Partial"):
		return None
	photos = p.get("photo_urls") if isinstance(p.get("photo_urls"), list) else []
	payments = p.get("payments") if isinstance(p.get("payments"), list) else []
	return {
		"recipient_name": cstr(p.get("recipient_name") or "").strip() or None,
		"recipient_id_number": cstr(p.get("recipient_id_number") or "").strip() or None,
		"signature": cstr(p.get("signature") or "").strip() or None,
		"notes": cstr(p.get("notes") or "").strip() or None,
		"captured_at": cstr(p.get("captured_at") or "").strip() or None,
		"outcome": outcome,
		"photo_urls": [cstr(u).strip() for u in photos if cstr(u).strip()][:12],
		"amount_collected": flt(p.get("amount_collected") or 0) or None,
		"payment_method": cstr(p.get("payment_method") or "").strip() or None,
		"payments": payments,
		"credit_note": cstr(p.get("credit_note") or "").strip() or None,
		"via": cstr(p.get("via") or "pickup").strip() or "pickup",
	}


def _apply_handoff_list_facet(order: dict) -> None:
	"""Stamp Delivery (loaded|picked) on list rows when the handoff is set."""
	if not isinstance(order, dict):
		return
	h = order.get("handoff") if isinstance(order.get("handoff"), dict) else None
	kind = cstr((h or {}).get("kind") or order.get("handoff_kind") or "").strip().lower()
	if kind not in ("loaded", "picked"):
		return
	disp = cstr(order.get("display_status") or order.get("status") or "")
	if not (disp.startswith("Delivery") or disp in ("En Delivery", "Preparado")):
		return
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		DELIVERY_LOADED_LABEL,
		DELIVERY_PICKED_LABEL,
	)

	order["display_status"] = DELIVERY_LOADED_LABEL if kind == "loaded" else DELIVERY_PICKED_LABEL


def _clear_armado_progress(so_name: str) -> bool:
	"""Wipe pack progress when Pedidos explicitly reverts Armado/Preparado → Orden.

	Returns True when something was cleared. Does not touch Sales Order lines.
	"""
	so_name = cstr(so_name or "").strip()
	if not so_name:
		return False
	scope = _armado_progress_scope(so_name)
	if not frappe.db.exists("Table Extra Schema", scope):
		return False
	_save_armado_progress(so_name, _empty_armado_progress())
	return True


def _load_armado_progress(so_name: str) -> dict:
	scope = _armado_progress_scope(so_name)
	base = _empty_armado_progress()
	if not so_name or not frappe.db.exists("Table Extra Schema", scope):
		return base
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Table Extra Schema", scope)
	data = {}
	try:
		data = json.loads(doc.columns_json or "{}")
	except Exception:
		data = {}
	if not isinstance(data, dict):
		return base
	lines = data.get("lines") if isinstance(data.get("lines"), dict) else {}
	boxes = data.get("boxes") if isinstance(data.get("boxes"), dict) else {}
	events = data.get("events") if isinstance(data.get("events"), list) else []
	base["snapshot"] = data.get("snapshot") if isinstance(data.get("snapshot"), list) else []
	base["last_saved_at"] = str(data.get("last_saved_at") or "")
	base["last_saved_by"] = str(data.get("last_saved_by") or "")
	base["amended_after_pack"] = 1 if cint(data.get("amended_after_pack")) else 0
	base["remito_desynced"] = 1 if cint(data.get("remito_desynced")) else 0
	base["awaiting_rearm"] = 1 if cint(data.get("awaiting_rearm")) else 0
	if data.get("manual_edit_at"):
		base["manual_edit_at"] = cstr(data.get("manual_edit_at"))
	if cint(data.get("keep_partial")):
		base["keep_partial"] = 1
	h = data.get("handoff") if isinstance(data.get("handoff"), dict) else None
	if h:
		base["handoff"] = h
	pod = data.get("pod") if isinstance(data.get("pod"), dict) else None
	if pod:
		base["pod"] = pod
	base["lines"] = lines
	base["boxes"] = {
		"count": cint(boxes.get("count")),
		"by": str(boxes.get("by") or ""),
		"at": str(boxes.get("at") or ""),
	}
	base["events"] = events[-ARMADO_PROGRESS_EVENT_CAP:]
	return base


def _save_armado_progress(so_name: str, progress: dict) -> None:
	scope = _armado_progress_scope(so_name)
	events = progress.get("events") if isinstance(progress.get("events"), list) else []
	progress["events"] = events[-ARMADO_PROGRESS_EVENT_CAP:]
	payload = json.dumps(progress, ensure_ascii=False, default=str)
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		doc = frappe.get_doc(
			{"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload}
		)
		doc.insert(ignore_permissions=True)
	frappe.db.commit()


def clear_armado_missing_for_measured_weights(so_name: str, measured_by_code: dict | None) -> bool:
	"""Pedidos saved measured kg → clear Armado faltante for those lines (print uses progress).

	Returns True when progress was updated.
	"""
	so_name = cstr(so_name or "").strip()
	measured = {
		cstr(k): flt(v)
		for k, v in (measured_by_code or {}).items()
		if cstr(k).strip() and flt(v) > 0
	}
	if not so_name or not measured:
		return False
	progress = _load_armado_progress(so_name)
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	if not lines:
		return False
	# Map item_code → SO child names that currently carry progress.
	code_to_keys: dict[str, list[str]] = {}
	for key, entry in lines.items():
		if not isinstance(entry, dict):
			continue
		code = cstr(entry.get("item_code") or "").strip()
		if not code:
			continue
		code_to_keys.setdefault(code, []).append(str(key))
	changed = False
	for code, kg in measured.items():
		for key in code_to_keys.get(code) or []:
			entry = lines.get(key)
			if not isinstance(entry, dict):
				continue
			if entry.get("missing") or entry.get("total_weight") != kg:
				entry["missing"] = False
				entry["missing_reason"] = ""
				entry["missing_by"] = ""
				entry["missing_by_employee"] = ""
				entry["missing_at"] = ""
				entry["total_weight"] = kg
				changed = True
	if not changed:
		return False
	progress["lines"] = lines
	progress["last_saved_at"] = cstr(frappe.utils.now())
	_save_armado_progress(so_name, progress)
	return True


def _merge_armado_progress_line_keys(progress: dict, remap: dict) -> bool:
	"""Fold progress for removed duplicate SO child rows into the survivor key."""
	if not isinstance(progress, dict) or not remap:
		return False
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	changed = False
	for removed, survivor in remap.items():
		removed = cstr(removed or "").strip()
		survivor = cstr(survivor or "").strip()
		if not removed or not survivor or removed == survivor:
			continue
		src = lines.get(removed) if isinstance(lines.get(removed), dict) else None
		if not src:
			continue
		dst = lines.get(survivor) if isinstance(lines.get(survivor), dict) else None
		if not isinstance(dst, dict):
			lines[survivor] = dict(src)
			dst = lines[survivor]
			changed = True
		else:
			dst["qty"] = flt(dst.get("qty")) + flt(src.get("qty"))
			req_a = dst.get("requested_qty")
			req_b = src.get("requested_qty")
			if req_a is not None or req_b is not None:
				dst["requested_qty"] = flt(req_a or 0) + flt(req_b or 0)
			tw_a = flt(dst.get("total_weight") or 0)
			tw_b = flt(src.get("total_weight") or 0)
			if tw_a or tw_b:
				dst["total_weight"] = tw_a + tw_b
			# Packed if either side was packed (qty already summed).
			if src.get("packed") and not dst.get("missing"):
				dst["packed"] = True
			if src.get("missing") and not dst.get("packed"):
				dst["missing"] = True
			changed = True
		lines.pop(removed, None)
		changed = True
	# Snapshot rows keyed like progress lines
	snap = progress.get("snapshot") if isinstance(progress.get("snapshot"), list) else []
	if snap and remap:
		kept = []
		by_key = {}
		for s in snap:
			if not isinstance(s, dict):
				continue
			key = cstr(s.get("key") or s.get("name") or "").strip()
			if key in remap:
				key = remap[key]
				s = dict(s)
				s["key"] = key
				if s.get("name"):
					s["name"] = key
				changed = True
			prev = by_key.get(key)
			if prev is None:
				by_key[key] = dict(s)
				kept.append(key)
				continue
			prev["qty"] = flt(prev.get("qty")) + flt(s.get("qty"))
			req_a = prev.get("requested_qty")
			req_b = s.get("requested_qty")
			if req_a is not None or req_b is not None:
				prev["requested_qty"] = flt(req_a or 0) + flt(req_b or 0)
			changed = True
		progress["snapshot"] = [by_key[k] for k in kept if k in by_key]
	progress["lines"] = lines
	return changed


def _heal_duplicate_so_item_rows(so_name: str):
	"""Collapse same-SKU Sales Order Item rows + remap armado progress. Returns SO doc."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_calculate_guest_preorder_totals,
		_collapse_duplicate_sales_order_item_rows,
		_is_guest_preorder_sales_order,
		_save_guest_preorder_so,
	)

	so_name = cstr(so_name or "").strip()
	if not so_name or not frappe.db.exists("Sales Order", so_name):
		return None
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", so_name)
	codes = [cstr(r.item_code) for r in (so.items or [])]
	if len(codes) == len(set(codes)):
		return so
	remap = _collapse_duplicate_sales_order_item_rows(so)
	try:
		_calculate_guest_preorder_totals(so)
		if _is_guest_preorder_sales_order(so):
			_save_guest_preorder_so(so)
		else:
			if cint(so.docstatus) == 1:
				so.flags.ignore_validate_update_after_submit = True
			so.flags.ignore_permissions = True
			so.save(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"heal duplicate SO items {so_name}")
		frappe.flags.ignore_permissions = True
		return frappe.get_doc("Sales Order", so_name)
	if remap:
		progress = _load_armado_progress(so_name)
		if _merge_armado_progress_line_keys(progress, remap):
			_save_armado_progress(so_name, progress)
	frappe.flags.ignore_permissions = True
	return frappe.get_doc("Sales Order", so_name)


def _normalize_weight_source(raw) -> str:
	"""``scale`` (automático / balanza) or ``manual`` (typed). Empty if unknown."""
	s = cstr(raw or "").strip().lower()
	if s in ("scale", "auto", "automatico", "automático", "balanza", "pesa"):
		return "scale"
	if s in ("manual", "typed", "numpad", "teclado"):
		return "manual"
	return ""


def _weight_source_label(src: str) -> str:
	if src == "scale":
		return _("automático")
	if src == "manual":
		return _("manual")
	return ""


def _blank_progress_line(item_code: str) -> dict:
	return {
		"item_code": item_code,
		"packed": False,
		"missing": False,
		"missing_reason": "",
		"packed_by": "",
		"packed_by_employee": "",
		"packed_at": "",
		"missing_by": "",
		"missing_by_employee": "",
		"missing_at": "",
		"qty": None,
		"total_weight": None,
		"weight_source": "",
		# Frozen on first armado activity — Pedidos denominator (p20/armado qty UX).
		"requested_qty": None,
	}


def _coerce_progress_map(raw, label: str):
	"""None when the arg was omitted. Non-maps are a controlled error."""
	if raw is None:
		return None
	if isinstance(raw, str):
		text = raw.strip()
		if text.lower() in ("", "null", "undefined", "none"):
			return None
		try:
			raw = json.loads(text)
		except Exception:
			frappe.throw(_("{0} must be a map").format(label))
	if raw is None:
		return None
	if isinstance(raw, (list, tuple, bool, int, float)):
		frappe.throw(_("{0} must be a map").format(label))
	if not isinstance(raw, dict):
		frappe.throw(_("{0} must be a map").format(label))
	return raw


def _flag_from_value(value) -> bool:
	if isinstance(value, dict):
		if "missing" in value:
			return _flag_from_value(value.get("missing"))
		if "packed" in value:
			return _flag_from_value(value.get("packed"))
		return True
	if value in (None, "", "null", "undefined", "none", "false", "False", "0", 0, 0.0, False):
		return False
	if value in (True, 1, "1", "true", "True", "yes", "on"):
		return True
	return bool(value)


def _missing_reason_from_value(value) -> str:
	if isinstance(value, dict):
		reason = str(value.get("reason") or value.get("missing_reason") or "").strip()
		return (reason or "sin stock")[:140]
	return "sin stock"


def _parse_box_count(raw, *, required: bool = False):
	if isinstance(raw, dict):
		raw = raw.get("count")
	if raw is None:
		if required:
			frappe.throw(_("Box count required"))
		return None
	if isinstance(raw, str):
		text = raw.strip()
		if text.lower() in ("", "null", "undefined", "none"):
			if required:
				frappe.throw(_("Box count required"))
			return None
		raw = text
	if isinstance(raw, (list, tuple, dict, bool)):
		frappe.throw(_("Invalid box count"))
	try:
		count = cint(raw)
	except Exception:
		frappe.throw(_("Invalid box count"))
	if count < 1 or count > 99:
		frappe.throw(_("Box count must be between 1 and 99"))
	return count


def _so_armado_rows(so) -> list[dict]:
	rows = []
	seen = {}
	for i, row in enumerate(so.items or []):
		code = str(getattr(row, "item_code", None) or "").strip()
		row_name = str(getattr(row, "name", None) or "").strip()
		idx = cint(getattr(row, "idx", None) or (i + 1))
		if row_name:
			key = row_name
		else:
			n = seen.get(code, 0) + 1
			seen[code] = n
			key = f"{code or 'line'}#{idx or n}"
		rows.append(
			{
				"key": key,
				"item_code": code,
				"item_name": str(getattr(row, "item_name", None) or code),
				"idx": idx,
				"qty": flt(getattr(row, "qty", None)),
			}
		)
	return rows


def _resolve_progress_key(token: str, rows: list[dict]) -> str | None:
	token = str(token or "").strip()
	if not token or token.lower() in ("null", "undefined", "none"):
		return None
	by_key = {r["key"]: r for r in rows}
	if token in by_key:
		return token
	matches = [r["key"] for r in rows if r["item_code"] == token]
	if len(matches) == 1:
		return matches[0]
	return None


def _progress_event(
	identity: dict,
	*,
	via: str,
	action: str,
	item_codes: list,
	detail: str = "",
	line_keys: list | None = None,
	before: dict | None = None,
	after: dict | None = None,
) -> dict:
	ev = {
		"at": cstr(frappe.utils.now()),
		"via": via,
		"employee": identity.get("employee") or "",
		"employee_name": _operator_label(identity),
		"action": action,
		"item_codes": item_codes,
		"detail": detail or "",
	}
	if line_keys:
		ev["line_keys"] = [str(k) for k in line_keys if k]
	if isinstance(before, dict) and before:
		ev["before"] = before
	if isinstance(after, dict) and after:
		ev["after"] = after
	return ev


def _armado_trip_in_route(so_name: str) -> bool:
	"""True when the SO is on a MAT that already left / finished (pack edits locked).

	``departure_time`` alone is planning metadata (every MAT has a scheduled
	08:00-style slot). Locking on it blocked weight revision as soon as ops
	assigned a MAT — even before the truck left. Only ``In Transit`` /
	``Completed`` mean the route has started / finished.
	"""
	so_name = str(so_name or "").strip()
	if not so_name:
		return False
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _tms_logistics_map_for_orders

		lg = (_tms_logistics_map_for_orders([so_name]) or {}).get(so_name) or {}
	except Exception:
		return False
	status = cstr(lg.get("trip_status") or "").strip().lower()
	# Draft / Scheduled (+ empty) stay editable for última revisión de pesajes.
	return status in ("in transit", "completed")


def _armado_has_delivery_note(so_name: str) -> bool:
	so_name = str(so_name or "").strip()
	if not so_name:
		return False
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _delivery_note_for_sales_order

		return bool(_delivery_note_for_sales_order(so_name))
	except Exception:
		return bool(
			frappe.db.exists(
				"Delivery Note Item",
				{"against_sales_order": so_name, "docstatus": ["!=", 2]},
			)
		)


def _require_armado_not_in_route(so_name: str, identity: dict) -> None:
	"""Block packer edits once the trip is in route; admin/senior PIN may proceed."""
	if not _armado_trip_in_route(so_name):
		return
	if isinstance(identity, dict) and identity.get("kind") == "admin":
		return
	frappe.throw(
		_("Armado locked: trip already in route. Use an admin PIN to amend."),
		frappe.PermissionError,
	)


def _freeze_requested_qty(entry: dict, seed_qty) -> None:
	"""Lock the Pedidos/armado denominator on first write. Never overwrite once set."""
	if entry.get("requested_qty") is not None:
		return
	if seed_qty is None:
		return
	entry["requested_qty"] = flt(seed_qty)


def _armado_snapshot(rows: list, lines: dict) -> list:
	out = []
	for row in rows:
		entry = lines.get(row["key"]) if isinstance(lines.get(row["key"]), dict) else {}
		req = entry.get("requested_qty")
		out.append(
			{
				"key": row["key"],
				"item_code": row["item_code"],
				"qty": flt(row["qty"]),
				"requested_qty": flt(req) if req is not None else flt(row["qty"]),
				"idx": row["idx"],
			}
		)
	return out


def _armado_is_finished(disp) -> bool:
	"""Armado is behind this order: Preparado, Delivery or Completado."""
	return cstr(disp or "").startswith(("Preparado", "Delivery", "En Delivery", "Completado"))


def _line_resolved(state) -> bool:
	return isinstance(state, dict) and bool(
		state.get("packed") or state.get("missing") or cint(state.get("manual_settled"))
	)


def _sync_armado_after_manual_edit(so, before_qty: dict, max_by_code: dict | None = None) -> bool:
	"""Fold a Pedidos item edit into armado progress. Never moves the pipeline.

	``before_qty`` maps item_code → SO qty before the save; ``max_by_code`` holds the
	explicit maxima the editor sent (SO qty is then the packed amount).

	Only touched lines are re-evaluated. While armado is in progress a line counts as
	packed once it reaches its max. After armado the edited value is final: the line
	stays resolved, so the status label and the handoff gate do not change.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status
	from erpnext.erpnext_integrations.ecommerce_api.weight_policy import row_is_weight_sell

	progress = _load_armado_progress(so.name)
	if not _armado_has_activity(progress):
		return False
	max_by_code = max_by_code if isinstance(max_by_code, dict) else {}
	rows = _so_armado_rows(so)
	so_rows = {cstr(r.name): r for r in (so.items or [])}
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	finished = _armado_is_finished(_display_status(so))
	had_resolved = any(_line_resolved(v) for v in lines.values()) or bool(cint(progress.get("keep_partial")))
	snap = progress.get("snapshot") if isinstance(progress.get("snapshot"), list) else []
	snap_qty = {
		cstr(x.get("key") or x.get("name") or ""): flt(x.get("qty"))
		for x in snap
		if isinstance(x, dict)
	}
	try:
		identity = _ops_identity_from_acting_user() or {"kind": "admin"}
	except Exception:
		identity = {"kind": "admin"}
	now = cstr(frappe.utils.now())
	touched, touched_keys, restore_price = [], [], False
	needs_review = False

	for row in rows:
		code, key, qty = row["item_code"], row["key"], flt(row["qty"])
		so_row = so_rows.get(key)
		entry = lines.get(key) if isinstance(lines.get(key), dict) else None
		is_new = code not in before_qty
		prev_qty = flt(before_qty.get(code))
		# Drift left by edits saved before this sync existed.
		drifted = bool(snap_qty) and (key not in snap_qty or abs(snap_qty[key] - prev_qty) > 0.0001)
		prev_max = (entry or {}).get("requested_qty")
		prev_max = flt(prev_max) if prev_max is not None else (qty if is_new else prev_qty)
		explicit = code in max_by_code
		new_max = flt(max_by_code[code]) if explicit else prev_max
		if not explicit and not is_new and finished and abs(prev_max - prev_qty) < 1e-9:
			# Callers without a max (CSV, MCP, suggestions) edit the ordered amount.
			new_max = qty if qty > 0 else prev_max
		qty_changed = is_new or drifted or abs(qty - prev_qty) > 1e-9
		max_changed = abs(new_max - prev_max) > 1e-9
		kg = flt(getattr(so_row, "total_weight", None) or 0)
		if not (qty_changed or max_changed):
			continue
		if entry is None:
			entry = _blank_progress_line(code)
			lines[key] = entry
		was_resolved = _line_resolved(entry)
		entry["item_code"] = code
		entry["requested_qty"] = new_max
		entry["qty"] = qty
		entry.pop("max_revised", None)
		entry["manual_edit"] = 1
		touched.append(code)
		touched_keys.append(key)
		if kg > 0:
			entry["total_weight"] = kg

		if entry.get("missing"):
			restore_price = True
			if not qty_changed or qty <= 0:
				continue
			entry.update(missing=False, missing_reason="", missing_by="", missing_by_employee="", missing_at="")

		if finished:
			packed = qty > 0
			entry["manual_settled"] = 1
		elif explicit:
			needs_kg = so_row is not None and row_is_weight_sell(so_row) and kg <= 0
			packed = qty > 0 and qty + 1e-9 >= new_max and not needs_kg
			# A manual edit alone must not start the Armado (parcial) facet.
			packed = packed and had_resolved
		else:
			packed = False
			needs_review = needs_review or was_resolved or is_new or qty_changed
		if packed and not entry.get("packed"):
			entry.update(
				packed_by=_operator_label(identity),
				packed_by_employee=identity.get("employee") or "",
				packed_at=now,
			)
		elif not packed:
			entry.update(packed_by="", packed_by_employee="", packed_at="")
		entry["packed"] = bool(packed)

	live_keys = {r["key"] for r in rows}
	removed = [c for c in before_qty if c not in {r["item_code"] for r in rows}]
	stale = [k for k in lines if k not in live_keys]
	if not touched and not removed and not (snap_qty and set(snap_qty) != live_keys):
		return False
	for k in stale:
		lines.pop(k, None)
	if restore_price:
		_sync_missing_line_prices(so, lines)
	if needs_review:
		progress["awaiting_rearm"] = 1
	progress["lines"] = lines
	progress["snapshot"] = _armado_snapshot(rows, lines)
	progress.setdefault("events", []).append(
		_progress_event(
			identity,
			via="pedidos_edit",
			action="amend" if finished else "qty",
			item_codes=(touched + removed)[:40],
			line_keys=touched_keys[:40],
			detail="pedidos",
		)
	)
	# Unpacking the last line by hand keeps the Armado (parcial) step on screen.
	if had_resolved and not finished:
		progress["keep_partial"] = 1
	progress["manual_edit_at"] = now
	progress["last_saved_at"] = now
	_save_armado_progress(so.name, progress)
	return True


def _merge_armado_progress(
	so_name: str,
	identity: dict,
	*,
	packed: dict | None = None,
	missing: dict | None = None,
	box_count: int | None = None,
	items: list | None = None,
	via: str = "armado_items",
	amend: bool = False,
	requested_seed: dict | None = None,
) -> dict:
	"""Merge line flags. Unknown keys are ignored. Packed and missing are exclusive.

	``requested_seed`` maps line key → ordered qty captured *before* SO qty was
	overwritten with packed qty (first partial armado).
	"""
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", so_name)
	rows = _so_armado_rows(so)
	progress = _load_armado_progress(so_name)
	lines = progress.setdefault("lines", {})
	events = progress.setdefault("events", [])
	seed = requested_seed if isinstance(requested_seed, dict) else {}
	by_code = {}
	if isinstance(items, list):
		for row in items:
			if isinstance(row, dict) and row.get("item_code"):
				by_code[str(row.get("item_code"))] = row

	def _snapshot_qty(entry: dict) -> dict:
		out = {}
		if entry.get("qty") is not None:
			out["qty"] = flt(entry.get("qty"))
		if entry.get("total_weight") is not None:
			out["total_weight"] = flt(entry.get("total_weight"))
		ws = _normalize_weight_source(entry.get("weight_source"))
		if ws:
			out["weight_source"] = ws
		return out

	def _touch_qty(entry: dict, row: dict | None = None) -> dict:
		"""Apply qty/weight from items payload; freeze requested_qty; return after-snapshot."""
		key = (row or {}).get("key") if isinstance(row, dict) else None
		seed_qty = seed.get(key) if key else None
		if seed_qty is None and isinstance(row, dict):
			seed_qty = row.get("qty")
		_freeze_requested_qty(entry, seed_qty)
		src = by_code.get(entry.get("item_code") or "")
		if not isinstance(src, dict):
			return _snapshot_qty(entry)
		if src.get("qty") is not None:
			entry["qty"] = flt(src.get("qty"))
		if src.get("total_weight") is not None:
			entry["total_weight"] = flt(src.get("total_weight"))
			# Prefer explicit source from this save; keep prior if omitted.
			ws = _normalize_weight_source(
				src.get("weight_source") or src.get("peso_source") or src.get("source")
			)
			if ws:
				entry["weight_source"] = ws
			elif not _normalize_weight_source(entry.get("weight_source")):
				# Typed/unknown clients that only send kg → treat as manual.
				entry["weight_source"] = "manual"
		return _snapshot_qty(entry)

	packed_codes = []
	packed_keys = []
	unpacked_codes = []
	missing_codes = []
	unmissing_codes = []
	restamp_codes = []
	restamp_keys = []
	qty_diffs = []  # (code, key, before, after)
	keys = set()
	if isinstance(packed, dict):
		keys.update(str(k) for k in packed.keys())
	if isinstance(missing, dict):
		keys.update(str(k) for k in missing.keys())

	for token in keys:
		key = _resolve_progress_key(token, rows)
		if not key:
			continue
		row = next(r for r in rows if r["key"] == key)
		entry = lines.get(key) if isinstance(lines.get(key), dict) else _blank_progress_line(row["item_code"])
		entry["item_code"] = row["item_code"]
		_freeze_requested_qty(entry, seed.get(key, row["qty"]))
		before = _snapshot_qty(entry)
		want_missing = missing.get(token) if isinstance(missing, dict) and token in missing else None
		if want_missing is None and isinstance(missing, dict) and key in missing:
			want_missing = missing.get(key)
		want_packed = packed.get(token) if isinstance(packed, dict) and token in packed else None
		if want_packed is None and isinstance(packed, dict) and key in packed:
			want_packed = packed.get(key)

		if want_missing is not None and _flag_from_value(want_missing):
			entry["missing"] = True
			entry["missing_reason"] = _missing_reason_from_value(want_missing)
			entry["missing_by"] = _operator_label(identity)
			entry["missing_by_employee"] = identity.get("employee") or ""
			entry["missing_at"] = cstr(frappe.utils.now())
			entry["packed"] = False
			entry["packed_by"] = ""
			entry["packed_by_employee"] = ""
			entry["packed_at"] = ""
			missing_codes.append(row["item_code"])
		elif want_packed is not None and _flag_from_value(want_packed):
			entry["packed"] = True
			entry["packed_by"] = _operator_label(identity)
			entry["packed_by_employee"] = identity.get("employee") or ""
			entry["packed_at"] = cstr(frappe.utils.now())
			entry["missing"] = False
			entry["missing_reason"] = ""
			entry["missing_by"] = ""
			entry["missing_by_employee"] = ""
			entry["missing_at"] = ""
			packed_codes.append(row["item_code"])
			packed_keys.append(key)
		else:
			if want_packed is not None and not _flag_from_value(want_packed):
				if entry.get("packed"):
					unpacked_codes.append(row["item_code"])
				entry["packed"] = False
				entry["packed_by"] = ""
				entry["packed_by_employee"] = ""
				entry["packed_at"] = ""
			if want_missing is not None and not _flag_from_value(want_missing):
				if entry.get("missing"):
					unmissing_codes.append(row["item_code"])
				entry["missing"] = False
				entry["missing_reason"] = ""
				entry["missing_by"] = ""
				entry["missing_by_employee"] = ""
				entry["missing_at"] = ""
		after = _touch_qty(entry, row)
		if before != after:
			qty_diffs.append((row["item_code"], key, before, after))
			entry.pop("manual_edit", None)
			entry.pop("manual_settled", None)
		elif entry.get("missing"):
			entry.pop("manual_settled", None)
		lines[key] = entry

	# Qty/weight edits on an already packed line restamp the current operator.
	if by_code:
		for row in rows:
			entry = lines.get(row["key"])
			if not isinstance(entry, dict) or not entry.get("packed"):
				continue
			if row["item_code"] not in by_code:
				continue
			if row["item_code"] in packed_codes:
				_touch_qty(entry, row)
				continue
			before = _snapshot_qty(entry)
			entry["packed_by"] = _operator_label(identity)
			entry["packed_by_employee"] = identity.get("employee") or ""
			entry["packed_at"] = cstr(frappe.utils.now())
			after = _touch_qty(entry, row)
			restamp_codes.append(row["item_code"])
			restamp_keys.append(row["key"])
			if before != after:
				qty_diffs.append((row["item_code"], row["key"], before, after))

	# Faltante lines bill what was packed, so keep their qty and kg current.
	if by_code:
		so_items = {cstr(r.name): r for r in (so.items or [])}
		for row in rows:
			entry = lines.get(row["key"])
			if not isinstance(entry, dict) or not entry.get("missing") or row["item_code"] not in by_code:
				continue
			if row["item_code"] not in missing_codes:
				_touch_qty(entry, row)
			kg = flt(getattr(so_items.get(row["key"]), "total_weight", None) or 0)
			if kg <= 0 and flt(entry.get("total_weight")) > 0:
				entry["total_weight"] = None

	# First boxes count (or any save) also freezes requested on every current line.
	if box_count is not None or by_code or packed is not None or missing is not None:
		for row in rows:
			entry = lines.get(row["key"])
			if not isinstance(entry, dict):
				entry = _blank_progress_line(row["item_code"])
				entry["item_code"] = row["item_code"]
				lines[row["key"]] = entry
			_freeze_requested_qty(entry, seed.get(row["key"], row["qty"]))

	if box_count is not None:
		progress["boxes"] = {
			"count": int(box_count),
			"by": _operator_label(identity),
			"at": cstr(frappe.utils.now()),
		}
		events.append(
			_progress_event(
				identity,
				via="armado_boxes",
				action="boxes",
				item_codes=[],
				detail=str(int(box_count)),
			)
		)

	for action, codes, detail in (
		("pack", packed_codes, ""),
		("unpack", unpacked_codes, ""),
		("missing", missing_codes, "sin stock"),
		("unmissing", unmissing_codes, ""),
		("save", restamp_codes, ""),
	):
		if codes:
			events.append(
				_progress_event(
					identity,
					via=via,
					action=action,
					item_codes=codes,
					detail=detail,
					line_keys=packed_keys if action == "pack" else (restamp_keys if action == "save" else None),
				)
			)

	# Per-line qty/weight diffs (collaborative history).
	for code, key, before, after in qty_diffs:
		is_weight = "total_weight" in after or "total_weight" in before
		action = "amend" if amend else ("weight" if is_weight else "qty")
		ws = ""
		if is_weight:
			entry = lines.get(key) if isinstance(lines.get(key), dict) else {}
			ws = _normalize_weight_source(
				(after or {}).get("weight_source") or (entry or {}).get("weight_source")
			)
		detail_parts = []
		if amend:
			detail_parts.append("post-armado")
		if ws:
			detail_parts.append(ws)
		events.append(
			_progress_event(
				identity,
				via=via,
				action=action,
				item_codes=[code],
				line_keys=[key],
				before=before,
				after=after,
				detail=" · ".join(detail_parts),
			)
		)

	if amend:
		progress["amended_after_pack"] = 1
		if _armado_has_delivery_note(so_name):
			progress["remito_desynced"] = 1

	progress["lines"] = lines
	progress["events"] = events
	if unpacked_codes or unmissing_codes or any(_line_resolved(v) for v in lines.values()):
		progress.pop("keep_partial", None)
	try:
		_sync_missing_line_prices(so, lines)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"armado missing price {so_name}")
	progress["snapshot"] = []
	for row in rows:
		entry = lines.get(row["key"]) if isinstance(lines.get(row["key"]), dict) else {}
		req = entry.get("requested_qty")
		progress["snapshot"].append(
			{
				"key": row["key"],
				"item_code": row["item_code"],
				"qty": flt(row["qty"]),
				"requested_qty": flt(req) if req is not None else flt(row["qty"]),
				"idx": row["idx"],
			}
		)
	progress["last_saved_at"] = cstr(frappe.utils.now())
	progress["last_saved_by"] = _operator_label(identity)
	_save_armado_progress(so_name, progress)
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import stamp_order_trace_part

		stamp_order_trace_part(
			so_name,
			"armado",
			user=identity.get("user_id") or identity.get("employee_name") or None,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"armado trace stamp {so_name}")
	try:
		from erpnext.erpnext_integrations.ecommerce_api.doc_activity import log_doc_activity_info

		bits = []
		if packed_codes:
			bits.append(_("packed {0}").format(", ".join(packed_codes[:12])))
		if missing_codes:
			bits.append(_("missing {0}").format(", ".join(missing_codes[:12])))
		if unpacked_codes:
			bits.append(_("unchecked {0}").format(", ".join(unpacked_codes[:8])))
		# Weight entry method (automático / manual) belongs in order Activity.
		weight_bits = []
		sources = set()
		for code, key, before, after in qty_diffs[:20]:
			if "total_weight" not in after and "total_weight" not in before:
				continue
			entry = lines.get(key) if isinstance(lines.get(key), dict) else {}
			ws = _normalize_weight_source(
				(after or {}).get("weight_source") or (entry or {}).get("weight_source")
			)
			if ws:
				sources.add(ws)
			w = after.get("total_weight") if after.get("total_weight") is not None else before.get("total_weight")
			src_label = _weight_source_label(ws)
			if w is None:
				continue
			if src_label:
				weight_bits.append(
					_("peso {0}: {1} kg ({2})").format(code, flt(w), src_label)
				)
			else:
				weight_bits.append(_("peso {0}: {1} kg").format(code, flt(w)))
		bits.extend(weight_bits)
		# Pack-only / unit lines: still label the session (no scale → manual).
		for key in packed_keys + restamp_keys:
			entry = lines.get(key) if isinstance(lines.get(key), dict) else {}
			ws = _normalize_weight_source((entry or {}).get("weight_source"))
			if ws:
				sources.add(ws)
		if isinstance(items, list):
			for row in items:
				if not isinstance(row, dict):
					continue
				ws = _normalize_weight_source(
					row.get("weight_source") or row.get("peso_source") or row.get("source")
				)
				if ws:
					sources.add(ws)
		if (packed_codes or missing_codes or restamp_codes or weight_bits) and not sources:
			sources.add("manual")
		mode = _armado_mode_label(sources)
		if bits:
			msg = "; ".join(bits)
			# Pack/missing without per-line peso labels → tag session mode (manual if no scale).
			if mode and not weight_bits:
				msg = f"{msg} ({mode})"
			actor = identity.get("user_id") or identity.get("employee_name") or None
			log_doc_activity_info(
				"Sales Order",
				so_name,
				_("armado: {0}").format(msg),
				user=actor,
			)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"armado activity {so_name}")
	return progress


def _armado_row_fingerprint(rows: list) -> list:
	"""Stable line identity + qty. Sorted so order of the child table does not matter."""
	parts = []
	for i, row in enumerate(rows or []):
		if isinstance(row, dict):
			code = str(row.get("item_code") or "")
			key = str(row.get("key") or row.get("name") or "")
			idx = cint(row.get("idx") or (i + 1))
			qty = flt(row.get("qty"))
		else:
			code = str(getattr(row, "item_code", None) or "")
			key = str(getattr(row, "name", None) or "")
			idx = cint(getattr(row, "idx", None) or (i + 1))
			qty = flt(getattr(row, "qty", None))
		if not key:
			key = f"{code or 'line'}#{idx}"
		parts.append(f"{key}|{code}|{qty:.3f}")
	return sorted(parts)


def _armado_has_activity(progress: dict | None) -> bool:
	if not isinstance(progress, dict):
		return False
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	for state in lines.values():
		if isinstance(state, dict) and (state.get("packed") or state.get("missing")):
			return True
	if progress.get("events"):
		return True
	return cint(((progress.get("boxes") or {}) if isinstance(progress.get("boxes"), dict) else {}).get("count")) > 0


ARMADO_PARTIAL_DISPLAY = "Armado (parcial)"


def _set_awaiting_rearm(so_name: str, on: bool) -> None:
	"""Flag an in-progress sheet whose lines changed outside Armado, until confirmed."""
	so_name = str(so_name or "").strip()
	if not so_name:
		return
	progress = _load_armado_progress(so_name)
	flag = 1 if on else 0
	cur_await = cint(progress.get("awaiting_rearm"))
	cur_max = cint(progress.get("admin_max_revised"))
	if flag == 1 and cur_await == 1:
		return
	if flag == 0 and cur_await == 0 and cur_max == 0:
		return
	progress["awaiting_rearm"] = flag
	if flag == 0:
		progress["admin_max_revised"] = 0
		lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
		for entry in lines.values():
			if isinstance(entry, dict):
				entry.pop("max_revised", None)
	_save_armado_progress(so_name, progress)


def apply_armado_changed_display(row) -> dict | None:
	"""Pipeline facets for pack progress (display only).

	- Armado (parcial): Orden with saved pack progress, not yet confirm→Preparado
	  (UI pipeline still shows Armado / yellow — see ``_pipeline_base_status``).
	- Armado (Incompleto): Preparado without pack ready (force Preparado / skip Empaque).
	- Delivery (armado incompleto): Delivery plan/pend without pack ready.

	Item / quantity edits never move the order to another pipeline step.
	Stored ERP status stays Orden / Preparado / Delivery. Completado is left alone.
	"""
	if not isinstance(row, dict):
		return row
	summary = row.get("progress_summary") if isinstance(row.get("progress_summary"), dict) else {}
	progress = row.get("armado_progress") if isinstance(row.get("armado_progress"), dict) else {}
	bucket = cstr(summary.get("bucket") or progress.get("bucket") or "")
	disp = cstr(row.get("display_status") or row.get("status") or "")
	if disp.startswith("Completado"):
		base = "Completado"
	elif disp.startswith("Delivery") or disp == "En Delivery":
		base = "Delivery"
	elif disp.startswith("Preparado"):
		base = "Preparado"
	elif disp == ARMADO_PARTIAL_DISPLAY:
		# Facet applied on Orden pack progress — keep Orden for overlay rules below
		# so we do not rewrite parcial → Armado (Incompleto).
		base = "Orden"
	elif disp.startswith("Armado ("):
		base = "Orden" if "parcial" in disp.lower() else "Preparado"
	else:
		base = disp
	if base in ("Consulta", "Archivado", "Cancelled", "Closed", "Completado"):
		return row
	# Mid-armado Guardar: some/all lines packed or missing, still on Orden.
	if base == "Orden" and (
		bucket in ("partial", "ready")
		or cint(summary.get("keep_partial"))
		or cint(progress.get("keep_partial"))
	):
		row["display_status"] = ARMADO_PARTIAL_DISPLAY
		return row
	# Pipeline past Orden without every line packed/faltante — same truth as Entregas.
	# Do not clobber live TMS/PoD chips (on / partial / done / pickup Wh…); those
	# already mean the truck moved. Entregas still shows armadoIncomplete separately.
	if base == "Preparado" and bucket != "ready":
		row["display_status"] = "Armado (Incompleto)"
	elif base == "Delivery" and bucket != "ready":
		if disp in ("Delivery", "En Delivery", "Delivery (plan)", "Delivery (pend)"):
			row["display_status"] = "Delivery (armado incompleto)"
	return row


def _armado_changed_since_save(item_rows: list, progress: dict | None) -> bool:
	"""True when someone edited the order after a packer had already saved progress."""
	if not _armado_has_activity(progress):
		return False
	current = _armado_row_fingerprint(item_rows)
	snap = (progress or {}).get("snapshot") if isinstance(progress, dict) else None
	if isinstance(snap, list) and snap:
		return current != _armado_row_fingerprint(snap)
	# Saves from before snapshots: compare qty stored on each packed/missing line.
	lines = (progress or {}).get("lines") if isinstance(progress, dict) else {}
	if not isinstance(lines, dict) or not lines:
		return False
	current_keys = set()
	for i, row in enumerate(item_rows or []):
		code = str(row.get("item_code") if isinstance(row, dict) else getattr(row, "item_code", "") or "")
		key = str(row.get("name") if isinstance(row, dict) else getattr(row, "name", "") or "")
		idx = cint(row.get("idx") if isinstance(row, dict) else getattr(row, "idx", i + 1))
		qty = flt(row.get("qty") if isinstance(row, dict) else getattr(row, "qty", 0))
		if not key:
			key = f"{code or 'line'}#{idx or i + 1}"
		current_keys.add(key)
		state = lines.get(key) if isinstance(lines.get(key), dict) else None
		if state is None:
			return True
		if state.get("qty") is not None and abs(flt(state.get("qty")) - qty) > 0.0001:
			return True
	for key, state in lines.items():
		if key not in current_keys and isinstance(state, dict) and (state.get("packed") or state.get("missing")):
			return True
	return False


def _require_armado_writable(so) -> str:
	"""Ensure SO can accept Armado qty/weight writes. Never moves the pipeline.

	Consulta (draft) stays editable so packers can weigh before promoting to Orden.
	Preparado / Delivery accept corrections in place and keep their step.
	Completado / Archivado stay blocked in the kiosk.

	Returns the stored pipeline step. Throws if not writable.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_display_status,
		_pipeline_base_status,
	)

	base = _pipeline_base_status(_display_status(so))
	if base in ("Orden", "Consulta", "Preparado", "Delivery"):
		return base
	frappe.throw(
		_("Only Orden/Consulta-stage orders can be updated in armado (current: {0})").format(
			base
		)
	)


def _summarize_progress(item_rows: list, progress: dict | None) -> dict:
	lines = (progress or {}).get("lines") if isinstance(progress, dict) else {}
	if not isinstance(lines, dict):
		lines = {}
	packed = 0
	missing = 0
	settled = 0
	qty_total = 0.0
	for i, row in enumerate(item_rows or []):
		qty_total += flt(row.get("qty") if isinstance(row, dict) else getattr(row, "qty", 0))
		code = str(row.get("item_code") if isinstance(row, dict) else getattr(row, "item_code", "") or "")
		key = str(row.get("name") if isinstance(row, dict) else getattr(row, "name", "") or "")
		idx = cint(row.get("idx") if isinstance(row, dict) else getattr(row, "idx", i + 1))
		if not key:
			key = f"{code or 'line'}#{idx or i + 1}"
		state = lines.get(key) if isinstance(lines.get(key), dict) else None
		if state is None:
			matches = [
				v
				for k, v in lines.items()
				if isinstance(v, dict) and str(v.get("item_code") or "") == code
			]
			state = matches[0] if len(matches) == 1 else None
		if isinstance(state, dict) and state.get("packed"):
			packed += 1
		elif isinstance(state, dict) and state.get("missing"):
			missing += 1
		elif isinstance(state, dict) and cint(state.get("manual_settled")):
			settled += 1
	item_count = len(item_rows or [])
	resolved = packed + missing + settled
	pending = max(0, item_count - resolved)
	if item_count <= 0 or resolved <= 0:
		bucket = "none"
	elif resolved >= item_count:
		bucket = "ready"
	else:
		bucket = "partial"
	box_count = cint(((progress or {}).get("boxes") or {}).get("count")) if isinstance(progress, dict) else 0
	events = (progress or {}).get("events") if isinstance(progress, dict) and isinstance((progress or {}).get("events"), list) else []
	last_event = events[-1] if events else {}
	if not isinstance(last_event, dict):
		last_event = {}
	last_saved_at = ""
	last_saved_by = ""
	amended = 0
	remito_desynced = 0
	armado_workers: list[str] = []
	seen_workers: set[str] = set()
	if isinstance(progress, dict):
		last_saved_at = str(progress.get("last_saved_at") or last_event.get("at") or "")
		last_saved_by = str(progress.get("last_saved_by") or last_event.get("employee_name") or "")
		amended = 1 if cint(progress.get("amended_after_pack")) else 0
		remito_desynced = 1 if cint(progress.get("remito_desynced")) else 0
		for state in lines.values():
			if not isinstance(state, dict):
				continue
			for key in ("packed_by", "missing_by"):
				label = cstr(state.get(key) or "").strip()
				if not label or label in seen_workers:
					continue
				seen_workers.add(label)
				armado_workers.append(label)
		for ev in events:
			if not isinstance(ev, dict):
				continue
			label = cstr(ev.get("employee_name") or ev.get("employee") or "").strip()
			if not label or label in seen_workers:
				continue
			seen_workers.add(label)
			armado_workers.append(label)
		if last_saved_by and last_saved_by not in seen_workers:
			armado_workers.append(last_saved_by)
	admin_max = 1 if isinstance(progress, dict) and cint(progress.get("admin_max_revised")) else 0
	handoff = _handoff_public(progress)
	fp_changed = 1 if _armado_changed_since_save(item_rows, progress) else 0
	return {
		"packed": packed,
		"missing": missing,
		"pending": pending,
		"item_count": item_count,
		"qty_total": qty_total,
		"box_count": box_count,
		"bucket": bucket,
		"keep_partial": 1 if isinstance(progress, dict) and cint(progress.get("keep_partial")) else 0,
		"changed": 1 if fp_changed or admin_max else 0,
		"admin_max_revised": admin_max,
		"awaiting_rearm": 1 if isinstance(progress, dict) and cint(progress.get("awaiting_rearm")) else 0,
		"amended_after_pack": amended,
		"remito_desynced": remito_desynced,
		"last_saved_at": last_saved_at,
		"last_saved_by": last_saved_by,
		"armado_workers": armado_workers,
		"last_event": {
			"at": last_event.get("at") or "",
			"by": last_event.get("employee_name") or "",
			"action": last_event.get("action") or "",
			"item_codes": last_event.get("item_codes") or [],
		}
		if last_event
		else None,
		"handoff": handoff,
		"pod": _pod_public(progress),
	}


def _clear_rework_flags(summary: dict, disp) -> dict:
	"""Orders past armado are never sent back for rework by an item edit."""
	if _armado_is_finished(disp):
		summary["changed"] = 0
		summary["admin_max_revised"] = 0
		summary["awaiting_rearm"] = 0
	return summary


def _attach_armado_progress_summaries(orders: list) -> None:
	"""Stamp ``progress_summary`` on order rows (Pedidos list / Armado cola). Read-only."""
	names = [o.get("name") for o in orders if o.get("name")]
	if not names:
		return
	item_rows = frappe.get_all(
		"Sales Order Item",
		filters={"parent": ["in", names]},
		fields=["parent", "name", "item_code", "idx", "qty"],
		limit_page_length=8000,
		ignore_permissions=True,
	)
	scopes = [_armado_progress_scope(n) for n in names]
	schema_rows = frappe.get_all(
		"Table Extra Schema",
		filters={"name": ["in", scopes]},
		fields=["name", "columns_json"],
		limit_page_length=len(scopes) + 10,
		ignore_permissions=True,
	)
	prog_by_scope = {}
	for row in schema_rows:
		try:
			parsed = json.loads(row.columns_json or "{}")
		except Exception:
			parsed = {}
		prog_by_scope[row.name] = parsed if isinstance(parsed, dict) else {}
	by_parent = {}
	for row in item_rows:
		by_parent.setdefault(row.parent, []).append(row)
	for order in orders:
		rows = by_parent.get(order.get("name")) or []
		progress = prog_by_scope.get(_armado_progress_scope(order.get("name"))) or {}
		summary = _clear_rework_flags(
			_summarize_progress(rows, progress), order.get("display_status") or order.get("status")
		)
		order["items_count"] = summary["item_count"]
		order["qty_total"] = summary["qty_total"]
		order["progress_summary"] = summary
		h = summary.get("handoff") if isinstance(summary.get("handoff"), dict) else None
		if h:
			order["handoff"] = h
			order["handoff_kind"] = h.get("kind")
			order["handoff_at"] = h.get("at")
			order["handoff_by"] = h.get("by")
			_apply_handoff_list_facet(order)
		pod = summary.get("pod") if isinstance(summary.get("pod"), dict) else None
		if pod and not (isinstance(order.get("pod"), dict) and order["pod"].get("outcome")):
			order["pod"] = pod
			if not order.get("delivery_at"):
				order["delivery_at"] = pod.get("captured_at")


def _attach_armado_list_progress(orders: list) -> None:
	"""Armado cola: pack summaries."""
	_attach_armado_progress_summaries(orders)


def _stamp_armado_sheet(detail: dict, so) -> dict:
	"""Attach stable line keys, progress, and a read-only flag for non-Orden sheets."""
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status

	items = detail.get("items") or []
	rows = list(so.items or [])
	used = set()
	for i, it in enumerate(items):
		code = str(it.get("item_code") or "")
		match = None
		if i < len(rows) and str(getattr(rows[i], "item_code", "") or "") == code and rows[i].name not in used:
			match = rows[i]
		if match is None:
			for row in rows:
				if row.name in used:
					continue
				if str(getattr(row, "item_code", "") or "") == code:
					match = row
					break
		if match is not None:
			used.add(match.name)
			it["line_key"] = str(match.name)
		else:
			it["line_key"] = f"{code or 'line'}#{i + 1}"
	progress = _load_armado_progress(so.name)
	item_rows = list(so.items or [])
	disp = _display_status(so)
	summary = _clear_rework_flags(_summarize_progress(item_rows, progress), disp)
	changed = bool(cint(summary.get("changed")))
	if _armado_is_finished(disp):
		progress["awaiting_rearm"] = 0
	detail["armado_progress"] = progress
	detail["progress_summary"] = summary
	detail["armado_changed"] = 1 if changed else 0
	detail["armado_last_saved_at"] = progress.get("last_saved_at") or ""
	detail["armado_last_saved_by"] = progress.get("last_saved_by") or ""
	detail["armado_amended_after_pack"] = 1 if cint(progress.get("amended_after_pack")) else 0
	detail["armado_remito_desynced"] = 1 if cint(progress.get("remito_desynced")) else 0
	detail["armado_write_locked"] = 1 if _armado_trip_in_route(so.name) else 0
	detail["armado_has_suggestions"] = 1 if cint(progress.get("has_suggestions")) else 0
	pline = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	for it in detail.get("items") or []:
		if not isinstance(it, dict):
			continue
		key = cstr(it.get("line_key") or "").strip()
		entry = pline.get(key) if key else None
		if isinstance(entry, dict) and cint(entry.get("suggested")):
			it["suggested"] = 1
		else:
			it["suggested"] = 0
	detail["display_status"] = disp
	h = _handoff_public(progress)
	if h:
		detail["handoff"] = h
		detail["handoff_kind"] = h.get("kind")
		detail["handoff_at"] = h.get("at")
		detail["handoff_by"] = h.get("by")
		_apply_handoff_list_facet(detail)
	pod = _pod_public(progress)
	if pod:
		detail["pod"] = pod
		if not detail.get("delivery_at"):
			detail["delivery_at"] = pod.get("captured_at")
	apply_armado_changed_display(detail)
	# Writable gate uses stored pipeline step (not Armado facets).
	# Orden + Consulta writable (weigh before promote). Preparado / Delivery accept
	# corrections in place. Completado / Archivado stay read-only. Trip in-route
	# locks packers (admin override).
	from erpnext.erpnext_integrations.ecommerce_api.api import _pipeline_base_status

	writable = _pipeline_base_status(disp) in ("Orden", "Consulta", "Preparado", "Delivery")
	if detail["armado_write_locked"]:
		# Sheet still viewable; writes gated in update path via admin PIN.
		pass
	detail["armado_readonly"] = 0 if writable else 1
	remarks = cstr(getattr(so, "remarks", None) or "")
	detail["armado_practice"] = 1 if "armado_practice:1" in remarks else 0
	return detail


def _armado_gate_ready(so_name: str) -> dict:
	"""Raise a controlled error unless every current line is packed or missing and boxes are 1–99."""
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", so_name)
	rows = _so_armado_rows(so)
	if not rows:
		frappe.throw(_("Order has no items"))
	progress = _load_armado_progress(so_name)
	lines = progress.get("lines") or {}
	pending = []
	for row in rows:
		state = lines.get(row["key"]) if isinstance(lines.get(row["key"]), dict) else {}
		if not _line_resolved(state):
			pending.append(row["item_code"] or row["key"])
	if pending:
		frappe.throw(
			_("Armado incomplete: {0}").format(", ".join(pending[:12]))
		)
	box_count = cint((progress.get("boxes") or {}).get("count"))
	if box_count < 1 or box_count > 99:
		frappe.throw(_("Box count must be between 1 and 99"))
	return progress


def _armado_line_changed(row: dict, progress: dict, state: dict | None = None) -> bool:
	"""True when packed qty differs from the max (needs yellow, not packed-green)."""
	if not _armado_has_activity(progress):
		return False
	entry = state if isinstance(state, dict) else None
	if entry is None:
		lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
		key = str(row.get("key") or "")
		entry = lines.get(key) if key and isinstance(lines.get(key), dict) else None
	if isinstance(entry, dict) and entry.get("requested_qty") is not None:
		req = flt(entry.get("requested_qty"))
		packed = entry.get("qty")
		if packed is not None and abs(req - flt(packed)) > 0.0001:
			return True
		# No measured packed qty yet — compare max to live SO qty.
		if packed is None and abs(req - flt(row.get("qty"))) > 0.0001:
			return True
	snap = progress.get("snapshot") if isinstance(progress.get("snapshot"), list) else []
	if not snap:
		return False
	key = str(row.get("key") or "")
	match = None
	for s in snap:
		if not isinstance(s, dict):
			continue
		if str(s.get("key") or s.get("name") or "") == key:
			match = s
			break
	if match is None:
		return True
	return abs(flt(match.get("qty")) - flt(row.get("qty"))) > 0.0001


def _progress_state_for_item(lines: dict, item) -> dict | None:
	key = str(getattr(item, "name", None) or "")
	state = lines.get(key) if key and isinstance(lines.get(key), dict) else None
	if state is not None:
		return state
	code = str(getattr(item, "item_code", None) or "")
	matches = [
		v
		for v in (lines or {}).values()
		if isinstance(v, dict) and str(v.get("item_code") or "") == code
	]
	return matches[0] if len(matches) == 1 else None


def _faltante_bills_zero(state, item) -> bool:
	from erpnext.erpnext_integrations.ecommerce_api.weight_policy import faltante_has_packed

	return (
		isinstance(state, dict)
		and bool(state.get("missing"))
		and not faltante_has_packed(state, item)
	)


def _zero_line_price(item) -> None:
	from erpnext.erpnext_integrations.ecommerce_api.api import _set_line_rate

	_set_line_rate(item, 0, price_list_rate=0)
	item.discount_percentage = 0
	for field in ("amount", "net_rate", "net_amount", "base_rate", "base_amount", "base_net_rate", "base_net_amount"):
		setattr(item, field, 0)


def _line_has_price(item) -> bool:
	return any(abs(flt(getattr(item, f, 0))) > 0.0001 for f in ("rate", "amount", "net_amount"))


def _sync_missing_line_prices(so, lines: dict) -> bool:
	"""Faltante lines with nothing packed bill at 0; partial ones (2/4) keep their price.

	The previous rate is kept on the progress line and restored once the line is
	cleared or gets packed units / weight. Returns True when the order was saved.
	"""
	if not isinstance(lines, dict) or not lines:
		return False
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_calculate_guest_preorder_totals,
		_is_guest_preorder_sales_order,
		_keep_pipeline_status,
		_save_guest_preorder_so,
		_set_line_rate,
	)

	changed = False
	for item in so.items or []:
		state = _progress_state_for_item(lines, item)
		if not isinstance(state, dict):
			continue
		held = state.get("price_held") if isinstance(state.get("price_held"), dict) else None
		if _faltante_bills_zero(state, item):
			if not held and (abs(flt(item.rate)) > 0.0001 or abs(flt(item.amount)) > 0.0001):
				state["price_held"] = {
					"rate": flt(item.rate),
					"price_list_rate": flt(getattr(item, "price_list_rate", None)),
					"discount_percentage": flt(getattr(item, "discount_percentage", None)),
				}
			if _line_has_price(item):
				_zero_line_price(item)
				changed = True
		elif held is not None:
			state.pop("price_held", None)
			# A price typed in Pedidos while this one was held wins.
			if abs(flt(item.rate)) > 0.0001:
				continue
			_set_line_rate(
				item,
				held.get("rate"),
				price_list_rate=held.get("price_list_rate"),
			)
			item.discount_percentage = flt(held.get("discount_percentage"))
			changed = True
	if not changed:
		return False
	guest = _is_guest_preorder_sales_order(so)
	retotal = _calculate_guest_preorder_totals if guest else (lambda d: d.calculate_taxes_and_totals())
	prev_status = cstr(so.status)
	so.flags.ignore_pricing_rule = True
	so.flags.ignore_permissions = True
	if cint(so.docstatus) == 1:
		so.flags.ignore_validate_update_after_submit = True
	retotal(so)
	# Pricing can put the rate back when it sees 0. Force faltante lines to 0 and retotal.
	rewritten = False
	for item in so.items or []:
		if _faltante_bills_zero(_progress_state_for_item(lines, item), item) and _line_has_price(item):
			_zero_line_price(item)
			rewritten = True
	if rewritten:
		retotal(so)
	if guest:
		_save_guest_preorder_so(so)
		_keep_pipeline_status(so, prev_status)
	else:
		so.save(ignore_permissions=True)
	frappe.db.commit()
	return True


def restore_held_armado_prices(so) -> bool:
	"""Put back prices held at 0 on lines that now bill (partial faltante, weighed later).

	Covers orders saved while every faltante line was zeroed. A line already on a
	Factura A/B/C is left as invoiced; a Borrador picks the price up when converted.
	Never raises.
	"""
	try:
		if isinstance(so, str):
			so_name = so.strip()
		else:
			so_name = cstr(getattr(so, "name", "") or "")
			if not any(abs(flt(getattr(r, "rate", 0))) < 0.0001 for r in (so.get("items") or [])):
				return False
		if not so_name:
			return False
		raw = frappe.db.get_value("Table Extra Schema", _armado_progress_scope(so_name), "columns_json")
		if not raw or "price_held" not in raw:
			return False
		from erpnext.erpnext_integrations.ecommerce_api.api import _billed_qty_by_so_detail

		if isinstance(so, str):
			frappe.flags.ignore_permissions = True
			try:
				so = frappe.get_doc("Sales Order", so_name)
			finally:
				frappe.flags.ignore_permissions = False
		if cint(so.docstatus) == 2:
			return False
		progress = _load_armado_progress(so_name)
		lines = progress.get("lines") or {}
		due = {}
		for item in so.items or []:
			state = _progress_state_for_item(lines, item)
			if (
				isinstance(state, dict)
				and isinstance(state.get("price_held"), dict)
				and not _faltante_bills_zero(state, item)
			):
				due[cstr(item.name)] = state
		if not due:
			return False
		formal = _billed_qty_by_so_detail(so_name, exclude_borrador=True)
		due = {k: v for k, v in due.items() if flt(formal.get(k)) <= 1e-9}
		if not due:
			return False
		saved = _sync_missing_line_prices(so, due)
		_save_armado_progress(so_name, progress)
		if saved:
			so.reload()
		return saved
	except Exception:
		frappe.log_error(frappe.get_traceback(), "restore held armado prices")
		frappe.clear_messages()
		return False


def _armado_progress_public(so_name: str) -> dict | None:
	so_name = str(so_name or "").strip()
	if not so_name or not frappe.db.exists("Sales Order", so_name):
		return None
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", so_name)
	rows = _so_armado_rows(so)
	progress = _load_armado_progress(so_name)
	lines = progress.get("lines") or {}
	out_lines = []
	for row in rows:
		state = lines.get(row["key"]) if isinstance(lines.get(row["key"]), dict) else {}
		qty_measured = state.get("qty")
		tw = state.get("total_weight")
		is_missing = bool(state.get("missing"))
		req = state.get("requested_qty")
		# Denominator: frozen requested when set; else live SO qty (pre-armado).
		ordered = flt(req) if req is not None else flt(row["qty"])
		# Numerator: progress packed qty when set; else SO qty once armado started.
		if qty_measured is not None:
			packed_qty = flt(qty_measured)
		elif _armado_has_activity(progress):
			packed_qty = flt(row["qty"])
		else:
			packed_qty = None
		out_lines.append(
			{
				"line_key": row["key"],
				"item_code": row["item_code"],
				"item_name": row["item_name"],
				"ordered_qty": ordered,
				# Only set when frozen — FE uses presence to show packed/requested.
				"requested_qty": flt(req) if req is not None else None,
				"qty": packed_qty,
				"total_weight": flt(tw) if tw is not None else None,
				"weight_source": _normalize_weight_source(state.get("weight_source")),
				"packed": 1 if state.get("packed") else 0,
				"missing": 1 if is_missing else 0,
				"over": 1
				if (
					not is_missing
					and packed_qty is not None
					and ordered > 0
					and flt(packed_qty) > ordered + 1e-9
				)
				else 0,
				"changed": 0
				if is_missing
				else (1 if _armado_line_changed(row, progress, state) else 0),
				"missing_reason": state.get("missing_reason") or "",
				"packed_by": state.get("packed_by") or "",
				"packed_at": state.get("packed_at") or "",
				"missing_by": state.get("missing_by") or "",
				"missing_at": state.get("missing_at") or "",
			}
		)
	summary = _summarize_progress(
		[{"name": r["key"], "item_code": r["item_code"], "idx": r["idx"], "qty": r["qty"]} for r in rows],
		progress,
	)
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status

	disp = _display_status(so)
	_clear_rework_flags(summary, disp)
	return {
		"sales_order": so_name,
		"display_status": disp,
		"box_count": summary["box_count"],
		"packed": summary["packed"],
		"missing": summary["missing"],
		"pending": summary.get("pending") or 0,
		"item_count": summary["item_count"],
		"bucket": summary["bucket"],
		"complete": 1 if summary["bucket"] == "ready" else 0,
		"keep_partial": summary.get("keep_partial") or 0,
		"changed": summary.get("changed") or 0,
		"admin_max_revised": summary.get("admin_max_revised") or 0,
		"awaiting_rearm": summary.get("awaiting_rearm") or 0,
		"amended_after_pack": summary.get("amended_after_pack") or 0,
		"remito_desynced": summary.get("remito_desynced") or 0,
		"write_locked": 1 if _armado_trip_in_route(so_name) else 0,
		"last_saved_at": summary.get("last_saved_at") or "",
		"last_saved_by": summary.get("last_saved_by") or "",
		"last_event": summary.get("last_event"),
		"handoff": summary.get("handoff"),
		"pod": summary.get("pod"),
		"lines": out_lines,
		"events": (progress.get("events") or [])[-ARMADO_PROGRESS_EVENT_CAP:],
	}


def _truthy_flag(raw) -> bool:
	if raw in (None, "", 0, False, "0", "false", "False", "null", "undefined", "none", "no"):
		return False
	if isinstance(raw, str) and raw.strip().lower() in ("", "0", "false", "null", "undefined", "none", "no"):
		return False
	return True


@frappe.whitelist(allow_guest=True)
def resolve_armado_ean13(code=None):
	"""Map a scanned armado/caja EAN-13 → Sales Order (+ customer / remito for review).

	Caja labels are printed at Empaque (Preparado+). Lookup must not be Orden-only.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_delivery_note_for_sales_order,
		_display_status_from_row,
	)

	code = str(code or "").strip()
	if not is_armado_ean13(code):
		return {"ok": False, "match": None}

	frappe.flags.ignore_permissions = True
	rows = frappe.get_all(
		"Sales Order",
		filters={
			"docstatus": ["in", [0, 1]],
			"modified": [">=", frappe.utils.add_days(today(), -180)],
		},
		fields=[
			"name",
			"docstatus",
			"status",
			"grand_total",
			"advance_paid",
			"customer",
			"customer_name",
			"delivery_date",
		],
		order_by="modified desc",
		limit_page_length=2500,
		ignore_permissions=True,
	)
	for row in rows:
		if armado_ean13_for_order(row.name) != code:
			continue
		disp = _display_status_from_row(
			row.docstatus, row.status, row.grand_total, row.advance_paid
		)
		dn = _delivery_note_for_sales_order(row.name)
		return {
			"ok": True,
			"match": row.name,
			"ean13": code,
			"display_status": disp,
			"customer": row.customer,
			"customer_name": row.customer_name or row.customer,
			"delivery_date": str(row.delivery_date or "")[:10] or None,
			"delivery_note": dn,
		}
	return {"ok": False, "match": None, "ean13": code}


def _append_changed_since_armado(out: list, *, due, tag_field) -> None:
	"""Add orders edited after the last armado save.

	The Orden query and the "completed today" query both miss these: a Preparado
	or Delivery sheet whose pack save was another day, after someone changed the
	lines in Pedidos.
	"""
	seen = {o.get("name") for o in out if o.get("name")}
	prefix = "ops.armado.progress::"
	try:
		schemas = frappe.get_all(
			"Table Extra Schema",
			filters={"name": ["like", f"{prefix}%"]},
			fields=["name"],
			limit_page_length=400,
			ignore_permissions=True,
		)
	except Exception:
		return
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status_from_row

	fields = [
		"name",
		"customer",
		"customer_name",
		"delivery_date",
		"transaction_date",
		"grand_total",
		"currency",
		"docstatus",
		"status",
		"advance_paid",
		"modified",
	]
	if tag_field:
		fields.append(tag_field)
	if frappe.db.has_column("Sales Order", "custom_fulfillment_mode"):
		fields.append("custom_fulfillment_mode")
	if frappe.db.has_column("Sales Order", "custom_pickup_location"):
		fields.append("custom_pickup_location")
	if frappe.db.has_column("Sales Order", "custom_pickup_location_kind"):
		fields.append("custom_pickup_location_kind")
	if frappe.db.has_column("Sales Order", "custom_pickup_eta"):
		fields.append("custom_pickup_eta")
	added = 0
	for row in schemas or []:
		if added >= 80:
			break
		raw = str(getattr(row, "name", None) or "")
		so_name = raw[len(prefix) :] if raw.startswith(prefix) else ""
		if not so_name or so_name in seen or not frappe.db.exists("Sales Order", so_name):
			continue
		so = frappe.db.get_value("Sales Order", so_name, fields, as_dict=True)
		if not so or cint(so.docstatus) != 1:
			continue
		if due is not None and str(so.delivery_date or "") != str(due):
			continue
		disp = _display_status_from_row(
			so.docstatus, so.status, so.grand_total, so.advance_paid
		)
		base = "Completado" if str(disp).startswith("Completado") else disp
		if base in ("Consulta", "Archivado") or _armado_is_finished(base):
			continue
		progress = _load_armado_progress(so_name)
		items = frappe.get_all(
			"Sales Order Item",
			filters={"parent": so_name},
			fields=["parent", "name", "item_code", "idx", "qty"],
			limit_page_length=200,
			ignore_permissions=True,
		)
		if not _armado_changed_since_save(items, progress):
			continue
		tag = str(so.get(tag_field) or "") if tag_field else ""
		changed_row = {
			"name": so.name,
			"customer": so.customer,
			"customer_name": so.customer_name or so.customer,
			"delivery_date": str(so.delivery_date or ""),
			"transaction_date": str(so.transaction_date or ""),
			"grand_total": flt(so.grand_total),
			"currency": so.currency,
			"docstatus": cint(so.docstatus),
			"status": so.status,
			"display_status": disp,
			"is_guest": "guest_preorder=1" in tag,
			"ean13": armado_ean13_for_order(so.name),
			"items_count": 0,
			"qty_total": 0,
			"completed": 0 if base == "Orden" else 1,
			"modified": str(so.modified or ""),
			"practice": 1 if "armado_practice:1" in tag else 0,
		}
		changed_row.update(_armado_list_pickup_fields(so))
		out.append(changed_row)
		seen.add(so.name)
		added += 1


def _armado_list_pickup_fields(so_or_dict) -> dict:
	"""Fulfillment snapshot for Armado list rows (retiro chip vs patente)."""
	from erpnext.erpnext_integrations.ecommerce_api.api import _pickup_location_fields

	try:
		return _pickup_location_fields(so_or_dict)
	except Exception:
		return {
			"fulfillment_mode": "route",
			"pickup_location": None,
			"pickup_location_kind": None,
			"pickup_eta": None,
			"pickup_location_label": None,
			"pickup_window": None,
		}


@frappe.whitelist(allow_guest=True)
def list_armado_orders(delivery_date=None, limit=80, include_completed=None):
	"""Orders for the armado kiosk.

	Only **Orden**-stage open orders (not Consulta drafts, not already Preparado /
	Delivery / Completado). ``delivery_date`` empty / null / ``"all"`` → no date
	filter (default). Otherwise only orders due that day.
	Also returns ``delivery_dates`` (distinct due dates among Orden-stage armado
	orders) so the UI can offer a day picker.

	``include_completed`` also returns Preparado / Delivery sheets touched
	**today** with ``completed: 1`` (still amendable until the MAT is In Transit /
	pipeline Completado — última revisión de pesajes). Each row includes
	``progress_summary``.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status_from_row

	raw = delivery_date
	if isinstance(raw, str):
		raw = raw.strip()
	# Default: no filter. Explicit "all"/""/None → all Orden-stage open orders.
	filter_all = raw in (None, "", "all", "null", "undefined")
	due = None if filter_all else getdate(raw)
	limit = max(1, min(cint(limit) or (200 if filter_all else 80), 300))
	tag_field = _guest_tag_field()

	frappe.flags.ignore_permissions = True
	filters = {
		"docstatus": 1,
		"status": [
			"not in",
			["Closed", "Completed", "Preparado", "Delivery", "En Delivery", "Cancelled", "Consulta"],
		],
	}
	if due is not None:
		filters["delivery_date"] = due

	fields = [
		"name",
		"customer",
		"customer_name",
		"delivery_date",
		"transaction_date",
		"grand_total",
		"currency",
		"docstatus",
		"status",
		"advance_paid",
		"modified",
	]
	if tag_field:
		fields.append(tag_field)
	# Customer-pickup snapshot for Armado list chips (retiro day/window vs patente).
	if frappe.db.has_column("Sales Order", "custom_fulfillment_mode"):
		fields.append("custom_fulfillment_mode")
	if frappe.db.has_column("Sales Order", "custom_pickup_location"):
		fields.append("custom_pickup_location")
	if frappe.db.has_column("Sales Order", "custom_pickup_location_kind"):
		fields.append("custom_pickup_location_kind")
	if frappe.db.has_column("Sales Order", "custom_pickup_eta"):
		fields.append("custom_pickup_eta")

	rows = frappe.get_all(
		"Sales Order",
		filters=filters,
		fields=fields,
		order_by="delivery_date asc, customer_name asc, name asc",
		limit_page_length=max(limit * 3, 120),
		ignore_permissions=True,
	)

	# Distinct due dates for the filter UI (Orden-stage pool only).
	date_rows = frappe.get_all(
		"Sales Order",
		filters={
			"docstatus": 1,
			"status": [
				"not in",
				["Closed", "Completed", "Preparado", "Delivery", "En Delivery", "Cancelled", "Consulta"],
			],
			"delivery_date": ["is", "set"],
		},
		fields=["delivery_date", "docstatus", "status", "grand_total", "advance_paid"],
		order_by="delivery_date asc",
		limit_page_length=800,
		ignore_permissions=True,
	)
	delivery_dates = sorted(
		{
			str(r.delivery_date)
			for r in date_rows
			if r.delivery_date
			and _display_status_from_row(
				r.docstatus, r.status, r.grand_total, r.advance_paid
			)
			== "Orden"
		}
	)

	out = []
	for r in rows:
		disp = _display_status_from_row(
			r.docstatus, r.status, r.grand_total, getattr(r, "advance_paid", 0)
		)
		if disp != "Orden":
			continue
		tag = str(r.get(tag_field) or "") if tag_field else ""
		is_guest = "guest_preorder=1" in tag
		ean13 = armado_ean13_for_order(r.name)
		row = {
			"name": r.name,
			"customer": r.customer,
			"customer_name": r.customer_name or r.customer,
			"delivery_date": str(r.delivery_date or ""),
			"transaction_date": str(r.transaction_date or ""),
			"grand_total": flt(r.grand_total),
			"currency": r.currency,
			"docstatus": cint(r.docstatus),
			"status": r.status,
			"display_status": disp,
			"is_guest": is_guest,
			"ean13": ean13,
			"items_count": 0,
			"qty_total": 0,
			"completed": 0,
			"practice": 1 if "armado_practice:1" in tag else 0,
		}
		row.update(_armado_list_pickup_fields(r))
		out.append(row)
		if len(out) >= limit:
			break

	if _truthy_flag(include_completed):
		# Completados chip = armado done today (Preparado + Delivery) so ops can
		# reopen for última revisión de pesajes before the MAT leaves.
		day = str(today())
		done_filters = {
			"docstatus": 1,
			"status": ["in", ["Preparado", "Delivery", "En Delivery"]],
			"modified": [">=", f"{day} 00:00:00"],
		}
		if due is not None:
			done_filters["delivery_date"] = due
		done_rows = frappe.get_all(
			"Sales Order",
			filters=done_filters,
			fields=fields,
			order_by="modified desc",
			limit_page_length=limit,
			ignore_permissions=True,
		)
		seen = {o["name"] for o in out}
		for r in done_rows:
			if r.name in seen:
				continue
			disp = _display_status_from_row(
				r.docstatus, r.status, r.grand_total, getattr(r, "advance_paid", 0)
			)
			base_disp = "Delivery" if str(disp).startswith("Delivery") else disp
			if base_disp not in ("Preparado", "Delivery"):
				continue
			tag = str(r.get(tag_field) or "") if tag_field else ""
			row = {
				"name": r.name,
				"customer": r.customer,
				"customer_name": r.customer_name or r.customer,
				"delivery_date": str(r.delivery_date or ""),
				"transaction_date": str(r.transaction_date or ""),
				"grand_total": flt(r.grand_total),
				"currency": r.currency,
				"docstatus": cint(r.docstatus),
				"status": r.status,
				"display_status": disp,
				"is_guest": "guest_preorder=1" in tag,
				"ean13": armado_ean13_for_order(r.name),
				"items_count": 0,
				"qty_total": 0,
				"completed": 1,
				"modified": str(getattr(r, "modified", "") or ""),
				"practice": 1 if "armado_practice:1" in tag else 0,
			}
			row.update(_armado_list_pickup_fields(r))
			out.append(row)
			if len(out) >= limit * 2:
				break

	_append_changed_since_armado(out, due=due, tag_field=tag_field)
	_attach_armado_list_progress(out)
	# Prefer armado confirm/save stamp when present; drop Completados not from today.
	# A post-armado edit stays in the queue even when the pack save was another day.
	day = getdate(today())
	filtered = []
	for order in out:
		summary = order.get("progress_summary") if isinstance(order.get("progress_summary"), dict) else {}
		if cint(summary.get("changed")):
			filtered.append(order)
			continue
		if not cint(order.get("completed")):
			filtered.append(order)
			continue
		stamp = (
			((order.get("progress_summary") or {}) if isinstance(order.get("progress_summary"), dict) else {}).get(
				"last_saved_at"
			)
			or order.get("modified")
			or ""
		)
		try:
			if stamp and getdate(stamp) == day:
				filtered.append(order)
		except Exception:
			pass
	out = filtered
	return {
		"ok": True,
		"delivery_date": "" if due is None else str(due),
		"delivery_dates": delivery_dates,
		"orders": out,
	}


def _armado_access_secret() -> str:
	"""Site-local theater secret — not high security (sheet has no sensitive PII beyond order lines)."""
	try:
		from frappe.utils.password import get_encryption_key

		key = str(get_encryption_key() or "")
	except Exception:
		key = str((frappe.conf or {}).get("encryption_key") or "")
	site = getattr(frappe.local, "site", None) or "site"
	return f"armado-access|{site}|{key}"


def _armado_access_sig(preorder_name: str, exp: int) -> str:
	msg = f"{preorder_name}|{int(exp)}|armado_access".encode("utf-8")
	digest = hmac.new(
		_armado_access_secret().encode("utf-8"),
		msg,
		hashlib.sha256,
	).hexdigest()
	return digest[:16]


def _build_armado_access_token(preorder_name: str, *, ttl: int | None = None) -> dict:
	ttl_i = int(ttl if ttl is not None else ARMADO_ACCESS_TTL_SECONDS)
	if ttl_i < 60:
		ttl_i = 60
	if ttl_i > 86400:
		ttl_i = 86400
	exp = int(time.time()) + ttl_i
	sig = _armado_access_sig(preorder_name, exp)
	return {
		"token": f"{exp}.{sig}",
		"expires_at": exp,
		"ttl_seconds": ttl_i,
		"preorder_name": preorder_name,
	}


def verify_armado_access_payload(preorder_name=None, token=None) -> dict:
	"""Validate Pedidos→Armado deep-link token. Always returns a controlled dict (no throw)."""
	name = str(preorder_name or "").strip()
	raw = str(token or "").strip()
	if not name or not raw or raw in ("null", "undefined"):
		return {"ok": True, "valid": 0, "reason": "missing"}
	parts = raw.split(".", 1)
	if len(parts) != 2:
		return {"ok": True, "valid": 0, "reason": "malformed"}
	try:
		exp = int(parts[0])
	except Exception:
		return {"ok": True, "valid": 0, "reason": "malformed"}
	sig = str(parts[1] or "").strip().lower()
	if not sig or exp <= 0:
		return {"ok": True, "valid": 0, "reason": "malformed"}
	now = int(time.time())
	if exp < now:
		return {
			"ok": True,
			"valid": 0,
			"reason": "expired",
			"expires_at": exp,
			"preorder_name": name,
		}
	expected = _armado_access_sig(name, exp)
	if not hmac.compare_digest(expected, sig):
		return {
			"ok": True,
			"valid": 0,
			"reason": "bad_sig",
			"expires_at": exp,
			"preorder_name": name,
		}
	if not frappe.db.exists("Sales Order", name):
		return {
			"ok": True,
			"valid": 0,
			"reason": "not_found",
			"expires_at": exp,
			"preorder_name": name,
		}
	return {
		"ok": True,
		"valid": 1,
		"expires_at": exp,
		"preorder_name": name,
		"ttl_remaining": max(0, exp - now),
	}


@frappe.whitelist(allow_guest=True)
def mint_armado_access_link(preorder_name=None, ttl_seconds=None):
	"""Mint a ~1h deep-link so /armado can open this SO outside date/status list filters.

	Theater HMAC only — Pedidos already gates staff; the link just looks signed.
	"""
	preorder_name = str(preorder_name or "").strip()
	if not preorder_name or preorder_name in ("null", "undefined"):
		frappe.throw(_("Order name required"))
	if not frappe.db.exists("Sales Order", preorder_name):
		frappe.throw(_("Order not found"))
	ttl = None
	if ttl_seconds not in (None, "", "null", "undefined"):
		ttl = cint(ttl_seconds)
	built = _build_armado_access_token(preorder_name, ttl=ttl)
	path = f"/armado?order={quote(preorder_name, safe='')}&t={built['token']}"
	return {"ok": True, **built, "path": path}


@frappe.whitelist(allow_guest=True)
def verify_armado_access_token(preorder_name=None, token=None):
	"""Validate Pedidos→Armado deep-link token (controlled ok/valid dict — never TypeError)."""
	return verify_armado_access_payload(preorder_name, token)


# Phone hand-off QR: the link carries the PIN encrypted, and only for a few minutes.
OPS_PIN_LINK_TTL_SECONDS = 600


def _ops_pin_link_cipher():
	from cryptography.fernet import Fernet

	key = hashlib.sha256(f"ops-pin-link|{_armado_access_secret()}".encode("utf-8")).digest()
	return Fernet(base64.urlsafe_b64encode(key))


def _acting_employee_ops_pin() -> str:
	"""Saved ops PIN of the logged-in staff user; "" without one (admin PIN is only hashed)."""
	from erpnext.erpnext_integrations.ecommerce_api.company_context import trusted_acting_header
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _load_ops_pin_store

	user = trusted_acting_header()
	if not user:
		return ""
	employee = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name")
	entry = _load_ops_pin_store()["by_employee"].get(employee) if employee else None
	return cstr(entry.get("pin")).strip() if isinstance(entry, dict) else ""


@frappe.whitelist(allow_guest=True)
def mint_ops_pin_link(pin=None):
	"""Short-lived login token for ``pin``, or for the logged-in user's own saved PIN."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import resolve_ops_pin

	raw = cstr(pin).strip()
	if not raw:
		raw = _acting_employee_ops_pin()
		if not raw:
			return {"ok": False, "reason": "no_saved_pin"}
	identity = resolve_ops_pin(raw) if raw else {}
	if not identity.get("authorized"):
		return {"ok": False, "reason": "bad_pin"}
	token = _ops_pin_link_cipher().encrypt(raw.encode("utf-8")).decode("ascii")
	return {"ok": True, "token": token, "ttl_seconds": OPS_PIN_LINK_TTL_SECONDS}


@frappe.whitelist(allow_guest=True)
def redeem_ops_pin_link(token=None):
	"""Exchange a QR token for the PIN + identity. Revoked PINs stop working."""
	from cryptography.fernet import InvalidToken

	from erpnext.erpnext_integrations.ecommerce_api.employee_api import resolve_ops_pin

	try:
		pin = (
			_ops_pin_link_cipher()
			.decrypt(cstr(token).strip().encode("ascii"), ttl=OPS_PIN_LINK_TTL_SECONDS)
			.decode("utf-8")
		)
	except (InvalidToken, UnicodeError, ValueError):
		return {"ok": False, "reason": "invalid_or_expired"}
	identity = resolve_ops_pin(pin)
	if not identity.get("authorized"):
		return {"ok": False, "reason": "bad_pin"}
	return {"ok": True, "pin": pin, "identity": identity}


@frappe.whitelist(allow_guest=True)
def get_armado_order(preorder_name=None):
	"""Full armado sheet for one Sales Order (items + weights + notes + ean13)."""
	preorder_name = str(preorder_name or "").strip()
	if not preorder_name or not frappe.db.exists("Sales Order", preorder_name):
		frappe.throw(_("Order not found"))

	from erpnext.erpnext_integrations.ecommerce_api.api import get_guest_preorder
	from erpnext.erpnext_integrations.ecommerce_api.print_templates_api import _floor_sku_locations

	# Legacy orders may have two Sales Order Item rows for the same SKU (create
	# used to append duplicates). Collapse before the sheet is rendered.
	frappe.flags.ignore_permissions = True
	so = _heal_duplicate_so_item_rows(preorder_name) or frappe.get_doc(
		"Sales Order", preorder_name
	)
	detail = None
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _is_guest_preorder_sales_order

		if _is_guest_preorder_sales_order(so):
			detail = get_guest_preorder(preorder_name)
	except Exception:
		detail = None

	if not detail:
		# Non-guest SO — serialize similarly
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_item_line_weight_fields,
			_pickup_location_fields,
		)

		detail = {
			"name": so.name,
			"customer": so.customer,
			"customer_name": so.customer_name or so.customer,
			"delivery_date": str(so.delivery_date or ""),
			"transaction_date": str(so.transaction_date or ""),
			"docstatus": cint(so.docstatus),
			"status": so.status,
			"estimated_total": flt(so.grand_total),
			"currency": so.currency,
			"guest_notes": getattr(so, "remarks", None) or getattr(so, "terms", None) or "",
			"items": [
				{
					"item_code": d.item_code,
					"item_name": d.item_name,
					"qty": flt(d.qty),
					"rate": flt(d.rate),
					"amount": flt(d.amount),
					**_item_line_weight_fields(
						d.item_code,
						line_uom=getattr(d, "uom", None),
						line_weight_per_unit=getattr(d, "weight_per_unit", None),
						line_total_weight=getattr(d, "total_weight", None),
						line_qty=flt(d.qty),
					),
				}
				for d in (so.items or [])
			],
		}
		detail.update(_pickup_location_fields(so))
	else:
		# Guest path already serializes fulfillment; refresh from SO so Armado
		# never falls through to Patente when pickup_window / mode is set.
		from erpnext.erpnext_integrations.ecommerce_api.api import _pickup_location_fields

		detail.update(_pickup_location_fields(so))

	sku_to_loc, _unused = _floor_sku_locations(company=so.company)
	codes = [
		str(it.get("item_code") or "").strip()
		for it in (detail.get("items") or [])
		if it.get("item_code")
	]
	images = {}
	if codes:
		for r in frappe.get_all(
			"Item",
			filters={"name": ["in", codes]},
			fields=["name", "image"],
			ignore_permissions=True,
		):
			if r.image:
				images[r.name] = r.image
	for it in detail.get("items") or []:
		loc = (sku_to_loc.get(it.get("item_code")) or {}).get("location") or ""
		it["location"] = loc
		code = str(it.get("item_code") or "").strip()
		if code and not it.get("image"):
			it["image"] = images.get(code) or ""

	try:
		from erpnext.erpnext_integrations.ecommerce_api.uom_kind_policy import (
			enrich_rows_with_pack_graph,
		)

		enrich_rows_with_pack_graph(detail.get("items") or [])
	except Exception:
		pass

	# Product barcodes so the armado sheet can +1 qty on scan.
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _attach_barcodes

		_attach_barcodes(detail.get("items") or [])
	except Exception:
		for it in detail.get("items") or []:
			it.setdefault("barcodes", [])

	detail["ean13"] = armado_ean13_for_order(so.name)
	detail["armado_notes"] = _load_armado_notes(so.name)
	_stamp_armado_sheet(detail, so)
	try:
		detail["vehicle_plate_suggestions"] = _armado_vehicle_plate_suggestions(detail, so)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "armado_vehicle_plate_suggestions")
		detail["vehicle_plate_suggestions"] = []
	_fill_armado_vehicle_suggestion(detail, so)
	return {"ok": True, "order": detail}


_PLATE_SUGGESTION_LIMIT = 5


def _armado_vehicle_plate_suggestions(detail: dict, so) -> list:
	"""Ranked patente tags for Armado / Empaque (offline, DB-only — never Maps).

	1. ``client_history`` — plates of drivers who **Delivered** this customer /
	   address most (recency-weighted habit window). Highest score.
	2. ``order_tag`` — plate already tagged on the SO (``guest_vehicle``).
	3. ``zone_driver`` — current zone-owner's default Vehicle.
	Deduped by normalized plate, top 5. Empty for customer_pickup.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_guest_preorder_tag_text,
		_is_customer_pickup,
		_parse_remarks_tags,
		_resolve_vehicle_ref,
	)
	from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
		_client_history_plates,
		_driver_own_vehicle,
		_normalize_plate_key,
		_vehicle_plate_text,
		_zone_driver_map,
	)

	if _is_customer_pickup(so) or _is_customer_pickup(detail):
		return []

	ranked = {}
	order = []

	def _add(plate, vehicle, score, reason):
		plate = cstr(plate or "").strip()
		key = _normalize_plate_key(plate)
		if not key:
			return
		cur = ranked.get(key)
		if cur is None:
			ranked[key] = {
				"plate": plate,
				"vehicle": cstr(vehicle or "").strip() or None,
				"score": round(flt(score), 4),
				"reason": reason,
			}
			order.append(key)
		elif flt(score) > flt(cur["score"]):
			cur.update({"score": round(flt(score), 4), "reason": reason})
			if vehicle and not cur.get("vehicle"):
				cur["vehicle"] = cstr(vehicle).strip()

	address = cstr(
		getattr(so, "shipping_address_name", None) or getattr(so, "customer_address", None) or ""
	).strip()
	for e in _client_history_plates(customer=so.customer, address=address):
		# 2..3 — always above the other reasons.
		_add(e["plate"], e.get("vehicle"), 2.0 + flt(e.get("share")), "client_history")

	tags = _parse_remarks_tags(_guest_preorder_tag_text(so))
	gv = cstr(tags.get("guest_vehicle") or "").strip()
	if gv:
		veh_name, plate = _resolve_vehicle_ref(gv)
		_add(plate or gv, veh_name, 1.5, "order_tag")

	zone = cstr(detail.get("zone") or "").strip()
	if zone:
		zmap = _zone_driver_map()
		drv = zmap.get(zone.upper()) or zmap.get(zone)
		veh = _driver_own_vehicle(drv) if drv else None
		if veh:
			_add(_vehicle_plate_text(veh), veh, 1.0, "zone_driver")

	out = sorted((ranked[k] for k in order), key=lambda e: -flt(e["score"]))
	return out[:_PLATE_SUGGESTION_LIMIT]


def _fill_armado_vehicle_suggestion(detail: dict, so) -> None:
	"""Pre-fill patente so Rutas Órdenes / zone-driver plates show on Armado.

	Order: existing guest_vehicle / trip plate → SO tag → top Delivered-history
	plate (``vehicle_plate_suggestions``) → zone owning driver's Vehicle. Display-only (no write); Guardar still persists via save_armado_vehicle.
	Skipped for customer_pickup — Armado/Empaque show retiro day/window instead.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_guest_preorder_tag_text,
		_is_customer_pickup,
		_parse_remarks_tags,
		_resolve_vehicle_ref,
	)

	if _is_customer_pickup(so) or _is_customer_pickup(detail):
		return

	if cstr(
		detail.get("vehicle_plate") or detail.get("guest_vehicle") or detail.get("vehicle") or ""
	).strip():
		return


	tags = _parse_remarks_tags(_guest_preorder_tag_text(so))
	gv = cstr(tags.get("guest_vehicle") or "").strip()
	if gv:
		veh_name, plate = _resolve_vehicle_ref(gv)
		detail["guest_vehicle"] = gv
		if veh_name and not detail.get("vehicle"):
			detail["vehicle"] = veh_name
		detail["vehicle_plate"] = cstr(plate or gv).strip() or None
		return

	# Habit (Delivered-only) ranking: top client_history plate beats the zone owner.
	for sug in detail.get("vehicle_plate_suggestions") or []:
		if sug.get("reason") == "client_history" and sug.get("plate"):
			detail["vehicle_plate"] = sug["plate"]
			detail["vehicle"] = sug.get("vehicle") or None
			detail["guest_vehicle"] = sug.get("vehicle") or sug["plate"]
			return

	zone = cstr(detail.get("zone") or "").strip()
	if not zone:
		return
	try:
		from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
			_resolve_default_vehicle,
			_zone_driver_map,
		)

		drv = _zone_driver_map().get(zone.upper()) or _zone_driver_map().get(zone)
		if not drv:
			return
		veh = _resolve_default_vehicle(drv, None)
		if not veh:
			return
		plate = cstr(frappe.db.get_value("Vehicle", veh, "license_plate") or veh).strip()
		detail["vehicle"] = veh
		detail["vehicle_plate"] = plate or veh
		detail["guest_vehicle"] = veh or plate
	except Exception:
		frappe.log_error(frappe.get_traceback(), "fill_armado_vehicle_suggestion")


def _armado_notes_scope(so_name: str) -> str:
	return f"ops.armado.notes::{so_name}"


def _load_armado_notes(so_name: str) -> str:
	scope = _armado_notes_scope(so_name)
	if not frappe.db.exists("Table Extra Schema", scope):
		return ""
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Table Extra Schema", scope)
	data = {}
	try:
		data = json.loads(doc.columns_json or "{}")
	except Exception:
		data = {}
	return str((data or {}).get("notes") or "")


def _save_armado_notes(so_name: str, notes: str) -> None:
	scope = _armado_notes_scope(so_name)
	payload = json.dumps({"notes": notes or ""}, ensure_ascii=False)
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		doc = frappe.get_doc(
			{"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload}
		)
		doc.insert(ignore_permissions=True)
	frappe.db.commit()


@frappe.whitelist(allow_guest=True)
def save_armado_notes(preorder_name=None, notes=None, pin=None):
	identity = _require_ops_operator(pin)
	preorder_name = str(preorder_name or "").strip()
	if not preorder_name or not frappe.db.exists("Sales Order", preorder_name):
		frappe.throw(_("Order not found"))
	_save_armado_notes(preorder_name, str(notes or ""))
	_log_armado_operator(preorder_name, identity, via="armado_notes")
	return {
		"ok": True,
		"notes": str(notes or ""),
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


@frappe.whitelist(allow_guest=True)
def save_armado_vehicle(preorder_name=None, vehicle=None, pin=None):
	"""Optional patente on the armado sheet (suggestion; applied to MAT when linked)."""
	identity = _require_ops_operator(pin)
	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_apply_guest_vehicle_tag,
		_guest_preorder_tag_fieldname,
		_is_guest_preorder_sales_order,
		_resolve_vehicle_ref,
		_save_guest_preorder_so,
		get_guest_preorder,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Not a Guest Preorder"))
	_require_armado_writable(so)
	_apply_guest_vehicle_tag(so, vehicle)
	tag_fn = _guest_preorder_tag_fieldname()
	if tag_fn:
		# Tag-only write — avoid full SO validate for a suggestion field.
		frappe.db.set_value("Sales Order", preorder_name, tag_fn, getattr(so, tag_fn, None))
	else:
		_save_guest_preorder_so(so)
	frappe.db.commit()
	_log_armado_operator(preorder_name, identity, via="armado_vehicle")
	veh_name, plate = _resolve_vehicle_ref(vehicle)
	detail = None
	try:
		detail = get_guest_preorder(preorder_name)
	except Exception:
		detail = None
	return {
		"ok": True,
		"vehicle": (detail or {}).get("vehicle") or veh_name,
		"vehicle_plate": (detail or {}).get("vehicle_plate") or plate or cstr(vehicle or "").strip() or None,
		"guest_vehicle": (detail or {}).get("guest_vehicle") or (veh_name or plate or cstr(vehicle or "").strip() or None),
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


@frappe.whitelist(allow_guest=True)
def save_armado_boxes(preorder_name=None, box_count=None, pin=None):
	"""Store how many boxes were used to pack this order. Does not promote pipeline."""
	identity = _require_ops_operator(pin)
	count = _parse_box_count(box_count, required=True)
	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	_require_armado_writable(so)
	_merge_armado_progress(preorder_name, identity, box_count=count, via="armado_boxes")
	_log_armado_operator(preorder_name, identity, via="armado_boxes")
	return {
		"ok": True,
		"box_count": count,
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


@frappe.whitelist(allow_guest=True)
def get_armado_progress(preorder_name=None):
	"""Read-only pack history for Delivery and the armado sheet."""
	preorder_name = str(preorder_name or "").strip()
	if not preorder_name or preorder_name.lower() in ("null", "undefined", "none"):
		frappe.throw(_("Order name required"))
	progress = _armado_progress_public(preorder_name)
	if not progress:
		frappe.throw(_("Order not found"))
	return {"ok": True, "progress": progress}


@frappe.whitelist(allow_guest=True)
def sync_armado_remito(preorder_name=None, pin=None):
	"""Re-run planner remito after a post-armado qty/peso amend; clear desync flag."""
	identity = _require_ops_operator(pin)
	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))
	_require_armado_not_in_route(preorder_name, identity)

	gate = {"ok": 0, "delivery_note": None}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _ensure_planner_delivery_note

		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", preorder_name)
		gate = _ensure_planner_delivery_note(so) or {}
		frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"sync_armado_remito {preorder_name}")
		frappe.throw(_("Could not sync remito after armado amend"))

	progress = _load_armado_progress(preorder_name)
	progress["remito_desynced"] = 0
	events = progress.setdefault("events", [])
	events.append(
		_progress_event(
			identity,
			via="armado_remito_sync",
			action="remito_sync",
			item_codes=[],
			detail=cstr((gate or {}).get("delivery_note") or ""),
		)
	)
	progress["last_saved_at"] = cstr(frappe.utils.now())
	progress["last_saved_by"] = _operator_label(identity)
	_save_armado_progress(preorder_name, progress)
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import stamp_order_trace_part

		stamp_order_trace_part(
			preorder_name,
			"armado",
			user=identity.get("user_id") or identity.get("employee_name") or None,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"armado remito trace stamp {preorder_name}")
	return {
		"ok": True,
		"delivery_note": (gate or {}).get("delivery_note"),
		"progress": _armado_progress_public(preorder_name),
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


@frappe.whitelist(allow_guest=True)
def update_armado_items(
	preorder_name=None, items=None, pin=None, packed=None, missing=None, box_count=None
):
	"""Update qty/weight and per-line pack/faltante progress. Does not promote pipeline.

	``packed`` / ``missing`` maps merge by line key (or unique item code). Unknown keys
	are ignored. A non-map payload is a controlled error. Preparado / Delivery sheets
	are corrected in place and keep their pipeline step.
	"""
	identity = _require_ops_operator(pin)
	packed_map = _coerce_progress_map(packed, "packed")
	missing_map = _coerce_progress_map(missing, "missing")
	boxes_n = _parse_box_count(box_count)

	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))

	if isinstance(items, str):
		text = items.strip()
		if text.lower() in ("", "null", "undefined", "none"):
			items = None
		else:
			try:
				items = json.loads(text)
			except Exception:
				frappe.throw(_("Items required"))
	has_items = isinstance(items, list) and bool(items)
	if not has_items and packed_map is None and missing_map is None and boxes_n is None:
		frappe.throw(_("Items required"))
	if not has_items:
		items = None

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_is_guest_preorder_sales_order,
		update_guest_preorder_items,
	)

	frappe.flags.ignore_permissions = True
	so = _heal_duplicate_so_item_rows(preorder_name) or frappe.get_doc(
		"Sales Order", preorder_name
	)
	_require_armado_not_in_route(preorder_name, identity)
	amend = _require_armado_writable(so) in ("Preparado", "Delivery")

	# Capture ordered qtys before SO lines are overwritten with packed qty.
	requested_seed = {r["key"]: flt(r["qty"]) for r in _so_armado_rows(so)}

	if has_items:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_collapse_preorder_lines_by_item_code,
		)

		items = _collapse_preorder_lines_by_item_code(items)
		if _is_guest_preorder_sales_order(so):
			# A sheet opened while a faltante price was held still sends 0.
			priced = {cstr(r.item_code) for r in (so.items or []) if flt(r.rate) > 0}
			for row in items:
				if row["item_code"] in priced and flt(row.get("rate")) <= 0:
					row.pop("rate", None)
			update_guest_preorder_items(preorder_name, items, source="armado")
		else:
			if cint(so.docstatus) != 0:
				frappe.throw(_("Only draft orders can be edited here"))
			so.set("items", [])
			for row in items:
				so.append(
					"items",
					{
						"item_code": row.get("item_code"),
						"qty": flt(row.get("qty")),
						"rate": flt(row.get("rate")),
					},
				)
			so.flags.ignore_permissions = True
			so.save(ignore_permissions=True)
			frappe.db.commit()

	if packed_map is not None or missing_map is not None or boxes_n is not None or has_items:
		_merge_armado_progress(
			preorder_name,
			identity,
			packed=packed_map,
			missing=missing_map,
			box_count=boxes_n,
			items=items if has_items else None,
			via="armado_items",
			amend=amend,
			requested_seed=requested_seed,
		)
	_log_armado_operator(preorder_name, identity, via="armado_items")
	out = get_armado_order(preorder_name)
	if isinstance(out, dict):
		out["operator"] = {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		}
	return out


def _confirm_payload_differs(so, items, packed, missing, box_count) -> bool:
	"""False for a replayed confirm (offline retry), so it stays a no-op."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_collapse_preorder_lines_by_item_code,
	)

	progress = _load_armado_progress(so.name)
	lines = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	rows = _so_armado_rows(so)
	boxes = _parse_box_count(box_count)
	if boxes is not None and boxes != cint((progress.get("boxes") or {}).get("count")):
		return True
	for raw, field in ((packed, "packed"), (missing, "missing")):
		for token, value in (_coerce_progress_map(raw, field) or {}).items():
			key = _resolve_progress_key(cstr(token), rows)
			if not key:
				continue
			state = lines.get(key) if isinstance(lines.get(key), dict) else {}
			if bool(_flag_from_value(value)) != bool(state.get(field)):
				return True
	if isinstance(items, str):
		try:
			items = json.loads(items)
		except Exception:
			return not _blankish(items)
	if not isinstance(items, list) or not items:
		return False
	current = {cstr(r.item_code): r for r in (so.items or [])}
	incoming = _collapse_preorder_lines_by_item_code(items)
	if len(incoming) != len(current):
		return True
	for it in incoming:
		row = current.get(it["item_code"])
		if row is None or abs(flt(it.get("qty")) - flt(row.qty)) > 0.0001:
			return True
		kg = flt(it.get("total_weight"))
		if kg > 0 and abs(kg - flt(getattr(row, "total_weight", None))) > 0.0005:
			return True
	return False


@frappe.whitelist(allow_guest=True)
def confirm_armado(preorder_name=None, items=None, pin=None, packed=None, missing=None, box_count=None):
	"""Save armado quantities (optional) and move pipeline Orden → Preparado (armado).

	Every current line must be packed or marked missing, and ``box_count`` must be
	1–99 (already saved, or sent on this call). On Preparado / Delivery the sheet is
	saved and the order keeps its step. Other stages are rejected.

	Planner remito/geocode is enqueued (not inline) so the kiosk confirm button
	returns quickly — same pattern as create_guest_preorder → Orden.
	"""
	identity = _require_ops_operator(pin)
	# Validate map/box types before the order lookup so dirty payloads stay controlled.
	_coerce_progress_map(packed, "packed")
	_coerce_progress_map(missing, "missing")
	_parse_box_count(box_count)

	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_display_status,
		_is_guest_preorder_sales_order,
		set_guest_preorder_status,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False

	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Only guest preorders can be confirmed in armado"))

	_require_armado_not_in_route(preorder_name, identity)

	from erpnext.erpnext_integrations.ecommerce_api.api import _pipeline_base_status

	base = _pipeline_base_status(_display_status(so))
	has_sheet = items not in (None, "", "null")
	has_payload = has_sheet or packed not in (None, "") or missing not in (None, "") or box_count not in (None, "")
	if base in ("Preparado", "Delivery"):
		# Corrections after armado: save in place, keep the pipeline step.
		kept = 0
		if has_payload and _confirm_payload_differs(so, items, packed, missing, box_count):
			update_armado_items(
				preorder_name=preorder_name,
				items=items,
				pin=pin,
				packed=packed,
				missing=missing,
				box_count=box_count,
			)
			progress = _armado_gate_ready(preorder_name)
			progress.setdefault("events", []).append(
				_progress_event(
					identity,
					via="armado_confirm",
					action="confirm",
					item_codes=[],
					detail=str(cint((progress.get("boxes") or {}).get("count"))),
				)
			)
			_save_armado_progress(preorder_name, progress)
			kept = 1
		_set_awaiting_rearm(preorder_name, False)
		out = get_armado_order(preorder_name)
		order = out.get("order") if isinstance(out, dict) else None
		return {
			"ok": True,
			"already_confirmed": 1,
			"kept_status": base if kept else None,
			"order": order,
			"operator": {
				"kind": identity.get("kind"),
				"employee": identity.get("employee"),
				"employee_name": identity.get("employee_name"),
			},
		}
	if base != "Orden":
		frappe.throw(
			_("Only Orden-stage orders can be confirmed in armado (current: {0})").format(base)
		)

	# Persist qty / pack / faltante / boxes before the gate.
	if has_payload:
		update_armado_items(
			preorder_name=preorder_name,
			items=items,
			pin=pin,
			packed=packed,
			missing=missing,
			box_count=box_count,
		)

	progress = _armado_gate_ready(preorder_name)
	if restore_held_armado_prices(preorder_name):
		progress = _load_armado_progress(preorder_name)
	progress.setdefault("events", []).append(
		_progress_event(
			identity,
			via="armado_confirm",
			action="confirm",
			item_codes=[],
			detail=str(cint((progress.get("boxes") or {}).get("count"))),
		)
	)
	progress["awaiting_rearm"] = 0
	progress["admin_max_revised"] = 0
	pline_clear = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
	for entry in pline_clear.values():
		if isinstance(entry, dict):
			entry.pop("max_revised", None)
	_save_armado_progress(preorder_name, progress)

	detail = set_guest_preorder_status(
		preorder_name, "Preparado", source="armado", ensure_planner_remito=0
	)
	_log_armado_operator(
		(detail or {}).get("name") or preorder_name, identity, via="armado_confirm"
	)
	try:
		from erpnext.erpnext_integrations.ecommerce_api.doc_activity import log_doc_activity_info

		boxes = cint((progress.get("boxes") or {}).get("count"))
		actor = identity.get("user_id") or identity.get("employee_name") or None
		sources = set()
		pline = progress.get("lines") if isinstance(progress.get("lines"), dict) else {}
		for entry in pline.values():
			if not isinstance(entry, dict) or not entry.get("packed"):
				continue
			ws = _normalize_weight_source(entry.get("weight_source"))
			if ws:
				sources.add(ws)
		if not sources:
			sources.add("manual")
		mode = _armado_mode_label(sources)
		confirm_msg = (
			_("confirmed armado ({0} boxes · {1})").format(boxes or "—", mode)
			if mode
			else _("confirmed armado ({0} boxes)").format(boxes or "—")
		)
		log_doc_activity_info(
			"Sales Order",
			(detail or {}).get("name") or preorder_name,
			confirm_msg,
			user=actor,
		)
		try:
			from erpnext.erpnext_integrations.ecommerce_api.api import stamp_order_trace_part

			stamp_order_trace_part(
				(detail or {}).get("name") or preorder_name,
				"armado",
				user=actor,
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "armado confirm trace stamp")
	except Exception:
		frappe.log_error(frappe.get_traceback(), "armado confirm activity")
	# Prefer ops PIN employee user_id / name for L_* over API-key session user.
	try:
		from erpnext.erpnext_integrations.ecommerce_api.tags_api import (
			safe_touch_sales_order_last_editor,
		)

		actor = None
		if identity.get("kind") == "admin":
			actor = "Admin"
		else:
			actor = identity.get("user_id") or identity.get("employee_name") or identity.get("employee")
		safe_touch_sales_order_last_editor(
			(detail or {}).get("name") or preorder_name, user=actor, commit=True
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "armado last-editor tag")
	name = (detail or {}).get("name") or preorder_name

	# i060 Part B: feed weight catalog from measured kg (never fails confirm).
	weight_obs = {"ok": True, "recorded": [], "skipped": [], "errors": []}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.weight_api import (
			soft_record_armado_weights,
		)

		obs_items = items if isinstance(items, list) else None
		if not obs_items:
			# Fall back to SO lines when confirm payload omitted weights.
			obs_items = []
			frappe.flags.ignore_permissions = True
			so_obs = frappe.get_doc("Sales Order", name)
			frappe.flags.ignore_permissions = False
			for row in so_obs.get("items") or []:
				obs_items.append(
					{
						"item_code": row.item_code,
						"qty": row.qty,
						"total_weight": getattr(row, "total_weight", None),
					}
				)
		weight_obs = soft_record_armado_weights(reference_name=name, items=obs_items, source="armado")
	except Exception:
		frappe.log_error(frappe.get_traceback(), "confirm_armado weight obs")

	# Remito + geocode — skip practice / scratch sessions (i060 Part D).
	# Tag lives on remarks or terms depending on site schema (no SO.remarks here).
	is_practice = False
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import _guest_preorder_tag_fieldname

		tag_fn = _guest_preorder_tag_fieldname()
		raw = cstr(frappe.db.get_value("Sales Order", name, tag_fn) or "") if tag_fn else ""
		is_practice = "armado_practice:1" in raw
	except Exception:
		is_practice = False

	remito_job = {"queued": 0}
	if not is_practice:
		try:
			from erpnext.erpnext_integrations.ecommerce_api.api import _enqueue_planner_remito

			remito_job = _enqueue_planner_remito(name)
		except Exception:
			# Promotion already committed. A missing enqueue helper must not roll the kiosk back.
			frappe.log_error(frappe.get_traceback(), "confirm_armado remito enqueue")
	# Light payload — skip get_armado_order floor-map rebuild; UI drops the sheet.
	order = dict(detail) if isinstance(detail, dict) else {"name": name}
	order["ean13"] = armado_ean13_for_order(name)
	order["display_status"] = order.get("display_status") or "Preparado"
	order["status"] = order.get("status") or "Preparado"
	return {
		"ok": True,
		"already_confirmed": 0,
		"remito_queued": 1 if remito_job.get("queued") else 0,
		"practice": 1 if is_practice else 0,
		"weight_observations": weight_obs,
		"order": order,
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


def _normalize_armado_handoff_kind(raw) -> str | None:
	from erpnext.erpnext_integrations.ecommerce_api.api import _normalize_handoff_kind

	return _normalize_handoff_kind(raw)


@frappe.whitelist(allow_guest=True)
def mark_armado_handoff(preorder_name=None, kind=None, pin=None):
	"""Stamp loaded/picked (who/when) and promote Preparado → Delivery.

	``kind`` is coerced from fulfillment: customer_pickup → picked, else loaded.
	Idempotent when the same handoff is already set.
	"""
	identity = _require_ops_operator(pin)
	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))

	raw_kind = _normalize_armado_handoff_kind(kind)
	if cstr(kind or "").strip().lower() in ("", "null", "undefined", "none") or raw_kind is None:
		if cstr(kind or "").strip().lower() in ("", "null", "undefined", "none"):
			frappe.throw(_("Handoff kind required"))
		frappe.throw(_("Handoff kind must be loaded or picked"))

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		DELIVERY_LOADED_LABEL,
		DELIVERY_PICKED_LABEL,
		_display_status,
		_guest_preorder_tag_fieldname,
		_is_customer_pickup,
		_is_guest_preorder_sales_order,
		_pipeline_base_status,
		_update_guest_preorder_tag,
		set_guest_preorder_status,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Only guest preorders can be marked in armado"))

	disp = _display_status(so)
	base = _pipeline_base_status(disp)
	if base == "Completado":
		frappe.throw(_("Cannot mark handoff when Completado"))

	want = "picked" if _is_customer_pickup(so) else "loaded"
	raw_kind = want

	_armado_gate_ready(preorder_name)
	progress = _load_armado_progress(preorder_name)
	existing = _handoff_public(progress)
	already = bool(existing and existing.get("kind") == raw_kind and base == "Delivery")
	if not already:
		progress["handoff"] = {
			"kind": raw_kind,
			"at": cstr(frappe.utils.now()),
			"by": _operator_label(identity),
		}
		progress.setdefault("events", []).append(
			_progress_event(
				identity,
				via="armado_handoff",
				action="handoff",
				item_codes=[],
				detail=raw_kind,
			)
		)
		_save_armado_progress(preorder_name, progress)
		_update_guest_preorder_tag(so, "handoff", raw_kind)
		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn:
			frappe.db.set_value("Sales Order", so.name, tag_fn, getattr(so, tag_fn, None))
		if base != "Delivery":
			set_guest_preorder_status(
				preorder_name,
				"Delivery",
				source="armado",
				ensure_planner_remito=0,
				allow_no_mat=1,
			)
		frappe.db.commit()

	out = get_armado_order(preorder_name)
	order = out.get("order") if isinstance(out, dict) else None
	facet = DELIVERY_PICKED_LABEL if raw_kind == "picked" else DELIVERY_LOADED_LABEL
	return {
		"ok": True,
		"already": 1 if already else 0,
		"handoff": (order or {}).get("handoff") or progress.get("handoff"),
		"display_status": (order or {}).get("display_status") or facet,
		"order": order,
	}


def _coerce_json_list(raw, *, cap=80):
	if isinstance(raw, str):
		s = raw.strip()
		if _blankish(s):
			return []
		try:
			raw = frappe.parse_json(s)
		except Exception:
			return []
	if isinstance(raw, dict):
		raw = [raw]
	if not isinstance(raw, (list, tuple)):
		return []
	out = []
	for row in list(raw)[:cap]:
		if isinstance(row, dict):
			out.append(row)
	return out


def _coerce_data_url_list(raw, *, cap=8):
	if isinstance(raw, str):
		s = raw.strip()
		if _blankish(s):
			return []
		try:
			raw = frappe.parse_json(s)
		except Exception:
			return [s] if s.lower().startswith("data:") else []
	if not isinstance(raw, (list, tuple)):
		return []
	out = []
	for row in list(raw)[:cap]:
		if isinstance(row, dict):
			blob = row.get("data") or row.get("image") or row.get("base64")
			if blob:
				out.append(cstr(blob))
		else:
			s = cstr(row or "").strip()
			if s and not _blankish(s):
				out.append(s)
	return out


def _save_so_data_url(so_name: str, filename: str, data_url) -> str | None:
	raw = cstr(data_url or "").strip()
	if _blankish(raw):
		return None
	from frappe.utils.file_manager import save_file

	payload = raw.split(",", 1)[1] if raw.lower().startswith("data:") and "," in raw else raw
	file_doc = save_file(
		filename,
		payload,
		"Sales Order",
		so_name,
		decode=True,
		is_private=1,
	)
	return cstr(getattr(file_doc, "file_url", None) or "") or None


@frappe.whitelist(allow_guest=True)
def record_pickup_pod(
	preorder_name=None,
	outcome=None,
	recipient_name=None,
	recipient_id_number=None,
	signature_base64=None,
	notes=None,
	pin=None,
	credit_items=None,
	payments=None,
	amount_collected=None,
	payment_method=None,
	photos_base64=None,
):
	"""Warehouse retiro PoD — same recipient/signature rules as delivery, then picked handoff."""
	identity = _require_ops_operator(pin)
	preorder_name = "" if _blankish(preorder_name) else str(preorder_name or "").strip()
	if not preorder_name or not frappe.db.exists("Sales Order", preorder_name):
		frappe.throw(_("Order not found"))

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_is_customer_pickup,
		_is_guest_preorder_sales_order,
	)
	from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
		_create_credit_note_for_items,
		_load_tms_settings,
		_mark_so_after_pod,
		_normalize_delivery_payments,
		_record_so_receive_payment,
		_stamp_delivery_outcome_tags,
	)
	from frappe.utils import now_datetime

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Only guest preorders can be marked in armado"))
	if not _is_customer_pickup(so):
		frappe.throw(_("Pickup proof is only for customer pickup orders"))

	outcome_raw = cstr(outcome or "").strip()
	if _blankish(outcome_raw):
		frappe.throw(_("Outcome required"))
	if outcome_raw not in ("Delivered", "Partial"):
		frappe.throw(_("Invalid outcome: {0}").format(outcome_raw))

	who = cstr(recipient_name or "").strip()
	dni = cstr(recipient_id_number or "").strip()
	if _blankish(who):
		who = ""
	if _blankish(dni):
		dni = ""
	if not who or not dni:
		frappe.throw(_("Recipient name and ID/DNI are required to complete a delivery."))

	settings = _load_tms_settings()
	signature_required = cstr(settings.get("require_signature") or "always") != "never"
	sig_raw = "" if _blankish(signature_base64) else cstr(signature_base64 or "").strip()
	if signature_required and not sig_raw:
		frappe.throw(_("A signature is required to complete a delivery."))

	note_text = "" if _blankish(notes) else cstr(notes or "").strip()
	sig_url = None
	if sig_raw:
		try:
			sig_url = _save_so_data_url(
				preorder_name, f"pickup-pod-signature-{preorder_name}.png", sig_raw
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "pickup pod signature")
			if signature_required:
				frappe.throw(_("A signature is required to complete a delivery."))

	photo_urls = []
	for i, raw_blob in enumerate(_coerce_data_url_list(photos_base64, cap=8)):
		url = None
		try:
			url = _save_so_data_url(
				preorder_name, f"pickup-pod-photo-{preorder_name}-{i + 1}.jpg", raw_blob
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "pickup pod photo")
		if url:
			photo_urls.append(url)

	credit_note = None
	has_returns = False
	shortfalls = _coerce_json_list(credit_items, cap=80)
	clean_short = []
	for raw in shortfalls:
		code = cstr(raw.get("item_code") or "").strip()
		qty = abs(flt(raw.get("qty")))
		if not code or qty <= 0:
			continue
		clean_short.append(
			{
				"item_code": code,
				"item_name": cstr(raw.get("item_name") or code),
				"qty": qty,
				"rate": flt(raw.get("rate") or 0),
			}
		)
	if outcome_raw == "Partial" and clean_short:
		has_returns = True
		if settings.get("auto_credit_note_on_partial", True):
			try:
				cn = _create_credit_note_for_items(
					customer=so.customer,
					items=clean_short,
					return_against=None,
					reason=note_text[:200] or "Partial pickup shortfall",
					reason_code="partial",
				)
				credit_note = (cn or {}).get("invoice_id")
			except Exception:
				frappe.log_error(frappe.get_traceback(), "pickup pod credit note")

	pay_rows = _normalize_delivery_payments(
		payments, amount_collected=amount_collected, payment_method=payment_method
	)
	collected = 0.0
	pay_methods = []
	for p in pay_rows:
		amt = flt(p.get("amount") or 0)
		if amt <= 0:
			continue
		collected += amt
		pay_methods.append(cstr(p.get("method") or "Cash"))

	captured_at = str(now_datetime())
	progress = _load_armado_progress(preorder_name)
	progress["pod"] = {
		"outcome": outcome_raw,
		"recipient_name": who,
		"recipient_id_number": dni,
		"signature": sig_url,
		"notes": note_text or None,
		"captured_at": captured_at,
		"photo_urls": photo_urls,
		"amount_collected": collected or None,
		"payment_method": " + ".join(pay_methods) if pay_methods else None,
		"payments": pay_rows,
		"credit_note": credit_note,
		"via": "pickup",
		"by": _operator_label(identity),
	}
	progress.setdefault("events", []).append(
		_progress_event(
			identity,
			via="armado_handoff",
			action="pickup_pod",
			item_codes=[r["item_code"] for r in clean_short[:12]],
			detail=outcome_raw,
		)
	)
	_save_armado_progress(preorder_name, progress)
	frappe.db.commit()

	# Handoff while still Preparado/Delivery — payments may later opt-in Completado.
	handoff = mark_armado_handoff(preorder_name=preorder_name, kind="picked", pin=pin)

	for p in pay_rows:
		amt = flt(p.get("amount") or 0)
		if amt <= 0:
			continue
		try:
			_record_so_receive_payment(preorder_name, amt, p.get("method"))
		except Exception:
			frappe.log_error(frappe.get_traceback(), "pickup pod payment")

	_stamp_delivery_outcome_tags(preorder_name, outcome_raw, has_returns=has_returns)
	_mark_so_after_pod(preorder_name, outcome=outcome_raw, has_returns=has_returns)
	frappe.db.commit()

	out = get_armado_order(preorder_name)
	order = out.get("order") if isinstance(out, dict) else None
	return {
		"ok": True,
		"outcome": outcome_raw,
		"credit_note": credit_note,
		"pod": _pod_public(_load_armado_progress(preorder_name)),
		"handoff": (handoff or {}).get("handoff") if isinstance(handoff, dict) else None,
		"display_status": (order or {}).get("display_status")
		or ((handoff or {}).get("display_status") if isinstance(handoff, dict) else None),
		"order": order,
	}


@frappe.whitelist(allow_guest=True)
def clear_armado_handoff(preorder_name=None, pin=None):
	"""Clear loaded/picked stamp. Demotes Delivery → Preparado when the MAT has not left."""
	identity = _require_ops_operator(pin)
	preorder_name = str(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_display_status,
		_guest_preorder_tag_fieldname,
		_is_guest_preorder_sales_order,
		_pipeline_base_status,
		_update_guest_preorder_tag,
		set_guest_preorder_status,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Only guest preorders can be marked in armado"))

	disp = _display_status(so)
	base = _pipeline_base_status(disp)
	if base == "Completado":
		frappe.throw(_("Cannot clear handoff when Completado"))

	_require_armado_not_in_route(preorder_name, identity)

	progress = _load_armado_progress(preorder_name)
	had = bool(_handoff_public(progress))
	if had:
		progress.pop("handoff", None)
		progress.pop("pod", None)
		progress.setdefault("events", []).append(
			_progress_event(
				identity,
				via="armado_handoff",
				action="handoff_clear",
				item_codes=[],
				detail="",
			)
		)
		_save_armado_progress(preorder_name, progress)
		_update_guest_preorder_tag(so, "handoff", None)
		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn:
			frappe.db.set_value("Sales Order", so.name, tag_fn, getattr(so, tag_fn, None))

	if base == "Delivery":
		set_guest_preorder_status(
			preorder_name,
			"Preparado",
			source="armado",
			ensure_planner_remito=0,
		)
	frappe.db.commit()
	out = get_armado_order(preorder_name)
	order = out.get("order") if isinstance(out, dict) else None
	return {
		"ok": True,
		"cleared": 1 if had else 0,
		"order": order,
	}


@frappe.whitelist(allow_guest=True)
def archive_armado(preorder_name=None, pin=None):
	"""Cancel/archive the current armado Sales Order. Requires company admin PIN.

	Unlike other armado writes (operator PIN), archive is destructive and must
	be unlocked with the admin PIN dialog — employee ops PINs are rejected.
	"""
	_require_admin_pin(pin)
	preorder_name = str(preorder_name or "").strip()
	if not preorder_name or not frappe.db.exists("Sales Order", preorder_name):
		frappe.throw(_("Order not found"), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False

	if cint(so.docstatus) == 2:
		return {"ok": True, "already_archived": 1, "name": so.name, "status": "Cancelled"}

	so.flags.ignore_permissions = True
	if cint(so.docstatus) == 1:
		so.cancel()
	else:
		# Armado list is submitted Orden only; draft cancel is still supported.
		frappe.delete_doc("Sales Order", so.name, ignore_permissions=True, force=True)
		frappe.db.commit()
		_log_armado_operator(
			preorder_name,
			{"kind": "admin", "employee": None, "employee_name": "Admin"},
			via="armado_archive",
		)
		return {"ok": True, "already_archived": 0, "name": preorder_name, "status": "Deleted"}

	so.reload()
	_log_armado_operator(
		so.name,
		{"kind": "admin", "employee": None, "employee_name": "Admin"},
		via="armado_archive",
	)
	frappe.db.commit()
	return {
		"ok": True,
		"already_archived": 0,
		"name": so.name,
		"status": "Cancelled",
		"docstatus": cint(so.docstatus),
	}


def _maybe_promote_armado_to_preparado(so_name: str, detail: dict | None = None):
	"""Deprecated path — kept for callers; prefer ``confirm_armado``.

	After armado qty commit used to auto-promote Orden → Preparado. Promotion is
	now explicit via ``confirm_armado`` so "Guardar cantidades" does not advance.
	"""
	return detail


@frappe.whitelist(allow_guest=True)
def get_sku_locations(item_codes=None):
	"""Map item_code → warehouse floor location code (for /check product modal)."""
	if isinstance(item_codes, str):
		try:
			item_codes = json.loads(item_codes)
		except Exception:
			item_codes = [item_codes]
	codes = [str(c).strip() for c in (item_codes or []) if str(c).strip()]
	from erpnext.erpnext_integrations.ecommerce_api.print_templates_api import _floor_sku_locations

	frappe.flags.ignore_permissions = True
	sku_to_loc, _ = _floor_sku_locations()
	if codes:
		return {
			"ok": True,
			"locations": {c: (sku_to_loc.get(c) or {}).get("location") or "" for c in codes},
		}
	return {
		"ok": True,
		"locations": {k: (v or {}).get("location") or "" for k, v in sku_to_loc.items()},
	}


def _check_line_payload(d, *, sales_order=None) -> dict | None:
	from erpnext.erpnext_integrations.ecommerce_api.api import _item_line_weight_fields
	from erpnext.erpnext_integrations.ecommerce_api.weight_policy import line_weight_policy

	code = cstr(getattr(d, "item_code", None) or "").strip()
	if not code:
		return None
	qty = flt(d.qty)
	rate = flt(getattr(d, "rate", None) or 0)
	# Agreed line total: WEIGHT is rate×measured kg, never rate×units.
	agreed = flt(line_weight_policy(d)["amount"])
	weight = _item_line_weight_fields(
		d.item_code,
		line_uom=getattr(d, "uom", None),
		line_weight_per_unit=getattr(d, "weight_per_unit", None),
		line_total_weight=getattr(d, "total_weight", None),
		line_qty=qty,
	)
	return {
		"idx": cint(getattr(d, "idx", None) or 0),
		"item_code": code,
		"item_name": d.item_name,
		"qty": qty,
		"uom": d.uom,
		"rate": rate,
		"amount": agreed,
		"total_weight": weight.get("total_weight"),
		"weight_per_unit": weight.get("weight_per_unit"),
		"is_weight_based": bool(weight.get("is_weight_based")),
		"against_sales_order": getattr(d, "against_sales_order", None) or sales_order,
	}


def _delivery_check_payload(doc, *, caja_id: str, sales_order: str | None, delivery_note: str | None):
	items = []
	for d in doc.items or []:
		row = _check_line_payload(d, sales_order=sales_order)
		if row:
			items.append(row)
	so_name = cstr(sales_order or "").strip()
	if not so_name:
		for row in items:
			so_name = str(row.get("against_sales_order") or "").strip()
			if so_name:
				break
	armado_progress = _armado_progress_public(so_name) if so_name else None
	customer = getattr(doc, "customer", None)
	customer_name = getattr(doc, "customer_name", None) or customer
	return {
		"ok": True,
		"delivery_note": cstr(delivery_note or "").strip() or None,
		"customer": customer,
		"customer_name": customer_name,
		"sales_order": so_name or None,
		"armado_progress": armado_progress,
		"cajas": [
			{
				"id": caja_id,
				"label": caja_id,
				"customer": customer,
				"customer_name": customer_name,
				"items": items,
			}
		],
	}


@frappe.whitelist(allow_guest=True)
def get_delivery_check_items(delivery_note=None, sales_order=None):
	"""Items for Entregas / retiro verification — DN when present, else Sales Order lines."""
	delivery_note = "" if _blankish(delivery_note) else str(delivery_note or "").strip()
	sales_order = "" if _blankish(sales_order) else str(sales_order or "").strip()
	if not delivery_note and sales_order:
		from erpnext.erpnext_integrations.ecommerce_api.api import _delivery_note_for_sales_order

		dn = cstr(_delivery_note_for_sales_order(sales_order) or "").strip()
		if dn:
			delivery_note = dn
	if delivery_note and frappe.db.exists("Delivery Note", delivery_note):
		frappe.flags.ignore_permissions = True
		dn = frappe.get_doc("Delivery Note", delivery_note)
		frappe.flags.ignore_permissions = False
		return _delivery_check_payload(
			dn, caja_id=dn.name, sales_order=sales_order or None, delivery_note=dn.name
		)
	if sales_order and frappe.db.exists("Sales Order", sales_order):
		frappe.flags.ignore_permissions = True
		so = frappe.get_doc("Sales Order", sales_order)
		frappe.flags.ignore_permissions = False
		return _delivery_check_payload(
			so, caja_id=so.name, sales_order=so.name, delivery_note=None
		)
	frappe.throw(_("Delivery Note not found"))


CARGO_CHECK_SCOPE = "cargo_check"


def _clean_dn_name(delivery_note) -> str:
	raw = str(delivery_note or "").strip() if not isinstance(delivery_note, (list, dict, tuple)) else ""
	if raw.lower() in ("null", "undefined", "none"):
		return ""
	return raw[:140]


def _clean_cargo_qtys(qtys) -> dict:
	if isinstance(qtys, str):
		try:
			qtys = json.loads(qtys) if qtys.strip() else {}
		except Exception:
			qtys = {}
	if not isinstance(qtys, dict):
		return {}
	out = {}
	for k, v in list(qtys.items())[:2000]:
		key = str(k or "").strip()[:280]
		if not key:
			continue
		try:
			n = flt(v)
		except Exception:
			continue
		out[key] = max(0.0, n)
	return out


@frappe.whitelist(allow_guest=True)
def get_cargo_check(delivery_note=None):
	"""Server copy of the truck-load checklist for a DN (``{qtys, updated_at}``)."""
	dn = _clean_dn_name(delivery_note)
	if not dn:
		frappe.throw(_("delivery_note is required"))
	_row, data = kv_get(CARGO_CHECK_SCOPE, dn)
	return {
		"ok": True,
		"delivery_note": dn,
		"qtys": _clean_cargo_qtys(data.get("qtys")),
		"updated_at": cint(data.get("updated_at") or 0),
	}


@frappe.whitelist(allow_guest=True)
def save_cargo_check(delivery_note=None, qtys=None, updated_at=None):
	"""Upsert the truck-load checklist for a DN (offline ops outbox ``cargo_check``).

	Last-write-wins by client ``updated_at`` (ms epoch): an older replay is ignored.
	"""
	dn = _clean_dn_name(delivery_note)
	if not dn:
		frappe.throw(_("delivery_note is required"))
	if not frappe.db.exists("Delivery Note", dn):
		frappe.throw(_("Delivery Note not found"))
	clean = _clean_cargo_qtys(qtys)
	stamp = cint(updated_at or 0) or cint(frappe.utils.now_datetime().timestamp() * 1000)
	_row, current = kv_get(CARGO_CHECK_SCOPE, dn)
	current_stamp = cint(current.get("updated_at") or 0)
	if current_stamp and stamp < current_stamp:
		return {"ok": True, "delivery_note": dn, "stale": 1, "updated_at": current_stamp}
	kv_set(CARGO_CHECK_SCOPE, dn, {"qtys": clean, "updated_at": stamp})
	try:
		from erpnext.erpnext_integrations.ecommerce_api.doc_activity import (
			log_activity_for_delivery_note,
		)

		parts = [f"{k}×{clean[k]:g}" for k in list(clean)[:12]]
		summary = ", ".join(parts) if parts else _("no lines")
		log_activity_for_delivery_note(
			dn,
			_("driver pre-delivery check: {0}").format(summary),
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"cargo check activity {dn}")
	frappe.db.commit()
	return {"ok": True, "delivery_note": dn, "stale": 0, "updated_at": stamp}


def _sanitize_armado_ref(raw) -> str:
	text = cstr(raw or "").strip()
	if not text or text.lower() in ("null", "undefined", "none"):
		return ""
	# Keep short printable refs for remarks tags.
	return "".join(ch for ch in text[:80] if ch.isalnum() or ch in "-_/#. ")


@frappe.whitelist(allow_guest=True)
def create_armado_scratch_order(
	mode=None,
	customer=None,
	reference=None,
	items=None,
	pin=None,
	guest_name=None,
):
	"""Create Orden-stage sheet for Armado outside an existing pedido (i060 Part D).

	``mode=practice`` → tagged ``armado_practice:1`` (no remito on confirm).
	``mode=temporal`` → real guest preorder Orden for a customer (or Consumidor Final).
	Optional ``reference`` stored as ``armado_ref:…`` in remarks/guest_notes.
	"""
	identity = _require_ops_operator(pin)
	mode_s = cstr(mode or "practice").strip().lower()
	if mode_s not in ("practice", "temporal"):
		mode_s = "practice"

	if isinstance(items, str):
		try:
			items = json.loads(items) if items.strip() else []
		except Exception:
			items = []
	if not isinstance(items, list):
		items = []

	clean_items = []
	for row in items[:200]:
		if not isinstance(row, dict):
			continue
		code = cstr(row.get("item_code") or "").strip()
		if not code or code.lower() in ("null", "undefined", "none"):
			continue
		qty = flt(row.get("qty") or 1)
		if qty <= 0:
			qty = 1
		clean_items.append(
			{
				"item_code": code,
				"qty": qty,
				"rate": flt(row.get("rate") or 0),
				"total_weight": row.get("total_weight"),
				"weight_per_unit": row.get("weight_per_unit"),
			}
		)
	if not clean_items:
		frappe.throw(_("Add at least one product"))

	ref = _sanitize_armado_ref(reference)
	note_parts = []
	if mode_s == "practice":
		note_parts.append("armado_practice:1")
	if ref:
		note_parts.append(f"armado_ref:{ref}")
	guest_notes = " ".join(note_parts)

	cust = cstr(customer or "").strip()
	if cust.lower() in ("null", "undefined", "none"):
		cust = ""
	if cust and not frappe.db.exists("Customer", cust):
		frappe.throw(_("Customer {0} not found").format(cust))

	name_hint = cstr(guest_name or "").strip()
	if name_hint.lower() in ("null", "undefined", "none"):
		name_hint = ""
	if mode_s == "practice" and not name_hint:
		name_hint = "Práctica Armado"
		if ref:
			name_hint = f"{name_hint} ({ref})"

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		create_guest_preorder,
		set_guest_preorder_status,
	)

	# Create as Consulta first so create-side-effects do not enqueue a remito;
	# then promote to Orden with ensure_planner_remito=0 (practice never remitos).
	created = create_guest_preorder(
		items=clean_items,
		customer=cust or None,
		guest_name=name_hint or None,
		guest_notes=guest_notes or None,
		initial_status=None,
		is_delivery=0,
		send_client_pin=0,
	)
	preorder_name = (
		(created or {}).get("preorder_name")
		or (created or {}).get("name")
		or ""
	)
	if not preorder_name:
		frappe.throw(_("Could not create armado scratch order"))

	# Practice / ref tags on the site's guest-tag column (remarks or terms).
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_guest_preorder_tag_fieldname,
			_update_guest_preorder_tag,
		)

		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn:
			frappe.flags.ignore_permissions = True
			so_tag = frappe.get_doc("Sales Order", preorder_name)
			frappe.flags.ignore_permissions = False
			if mode_s == "practice":
				_update_guest_preorder_tag(so_tag, "armado_practice", "1")
			if ref:
				_update_guest_preorder_tag(so_tag, "armado_ref", ref)
			frappe.db.set_value(
				"Sales Order",
				preorder_name,
				tag_fn,
				getattr(so_tag, tag_fn, None),
				update_modified=False,
			)
			frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "create_armado_scratch_order tags")

	try:
		set_guest_preorder_status(
			preorder_name,
			"Orden",
			source="armado",
			ensure_planner_remito=0,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "create_armado_scratch_order promote")
		frappe.throw(_("Created draft but could not promote to Orden"))

	_log_armado_operator(preorder_name, identity, via="armado_scratch")
	out = get_armado_order(preorder_name)
	order = out.get("order") if isinstance(out, dict) else None
	return {
		"ok": True,
		"mode": mode_s,
		"practice": 1 if mode_s == "practice" else 0,
		"reference": ref or None,
		"preorder_name": preorder_name,
		"order": order,
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}


@frappe.whitelist(allow_guest=True)
def add_armado_suggestion_items(preorder_name=None, items=None, pin=None, reference=None):
	"""Append products onto the open Armado pedido as operator suggestions (i060).

	Lines are written to the Sales Order immediately so packing/weigh can start,
	stamped ``suggested`` in armado progress, and the SO is parked in Revisar for
	admin review (``update_guest_preorder_items`` requeues creation review).
	"""
	identity = _require_ops_operator(pin)
	preorder_name = cstr(preorder_name or "").strip()
	if (
		not preorder_name
		or preorder_name.lower() in ("null", "undefined", "none")
		or not frappe.db.exists("Sales Order", preorder_name)
	):
		frappe.throw(_("Order not found"))

	if isinstance(items, str):
		try:
			items = json.loads(items) if items.strip() else []
		except Exception:
			items = []
	if not isinstance(items, list):
		items = []

	adds = []
	for row in items[:200]:
		if not isinstance(row, dict):
			continue
		code = cstr(row.get("item_code") or "").strip()
		if not code or code.lower() in ("null", "undefined", "none"):
			continue
		qty = flt(row.get("qty") or 1)
		if qty <= 0:
			qty = 1
		adds.append(
			{
				"item_code": code,
				"qty": qty,
				"rate": flt(row.get("rate") or 0),
			}
		)
	if not adds:
		frappe.throw(_("Add at least one product"))

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_collapse_preorder_lines_by_item_code,
		_is_guest_preorder_sales_order,
		update_guest_preorder_items,
	)

	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Only guest preorders can receive armado suggestions"))
	_require_armado_not_in_route(preorder_name, identity)
	_require_armado_writable(so)

	# Merge: bump qty when the SKU already exists, else append.
	by_code: dict[str, dict] = {}
	merged = []
	for row in so.items or []:
		code = cstr(getattr(row, "item_code", None) or "").strip()
		if not code:
			continue
		entry = {
			"item_code": code,
			"qty": flt(getattr(row, "qty", None) or 0),
			"rate": flt(getattr(row, "rate", None) or 0),
			"total_weight": getattr(row, "total_weight", None),
			"weight_per_unit": getattr(row, "weight_per_unit", None),
		}
		by_code[code] = entry
		merged.append(entry)

	added_codes = []
	bumped_codes = []
	for add in adds:
		code = add["item_code"]
		if code in by_code:
			by_code[code]["qty"] = flt(by_code[code]["qty"]) + flt(add["qty"])
			if flt(add.get("rate") or 0) > 0 and not flt(by_code[code].get("rate") or 0):
				by_code[code]["rate"] = flt(add["rate"])
			bumped_codes.append(code)
		else:
			entry = {
				"item_code": code,
				"qty": flt(add["qty"]),
				"rate": flt(add.get("rate") or 0),
			}
			by_code[code] = entry
			merged.append(entry)
			added_codes.append(code)

	merged = _collapse_preorder_lines_by_item_code(merged)
	update_guest_preorder_items(preorder_name, merged, source="armado")

	# Stamp suggested on progress for new/bumped SKUs; park review is via items update.
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", preorder_name)
	frappe.flags.ignore_permissions = False
	rows = _so_armado_rows(so)
	progress = _load_armado_progress(preorder_name)
	lines = progress.setdefault("lines", {})
	if not isinstance(lines, dict):
		lines = {}
		progress["lines"] = lines
	touched_keys = []
	touch_set = set(added_codes) | set(bumped_codes)
	for row in rows:
		if row["item_code"] not in touch_set:
			continue
		key = row["key"]
		entry = lines.get(key) if isinstance(lines.get(key), dict) else _blank_progress_line(row["item_code"])
		entry["item_code"] = row["item_code"]
		entry["suggested"] = 1
		entry["suggested_by"] = _operator_label(identity)
		entry["suggested_at"] = cstr(frappe.utils.now())
		lines[key] = entry
		touched_keys.append(key)

	ref = _sanitize_armado_ref(reference)
	progress["has_suggestions"] = 1
	events = progress.setdefault("events", [])
	if not isinstance(events, list):
		events = []
		progress["events"] = events
	detail_bits = []
	if added_codes:
		detail_bits.append("+" + ",".join(added_codes[:12]))
	if bumped_codes:
		detail_bits.append("~" + ",".join(bumped_codes[:12]))
	if ref:
		detail_bits.append(f"ref:{ref}")
	events.append(
		_progress_event(
			identity,
			via="armado_suggest",
			action="suggest_add",
			item_codes=list(touch_set)[:40],
			detail=" ".join(detail_bits),
			line_keys=touched_keys,
		)
	)
	progress["last_saved_at"] = cstr(frappe.utils.now())
	progress["last_saved_by"] = _operator_label(identity)
	_save_armado_progress(preorder_name, progress)
	try:
		from erpnext.erpnext_integrations.ecommerce_api.api import stamp_order_trace_part

		stamp_order_trace_part(
			preorder_name,
			"armado",
			user=identity.get("user_id") or identity.get("employee_name") or None,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"armado suggest trace stamp {preorder_name}")

	# Clearer Revisar reason than generic seller_amend_items.
	try:
		from erpnext.erpnext_integrations.ecommerce_api.creation_review_api import (
			mark_seller_amend_for_review,
		)

		mark_seller_amend_for_review(
			preorder_name,
			actor=identity.get("employee") or identity.get("employee_name") or "armado",
			reason="armado_suggestion",
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "add_armado_suggestion_items review")

	_log_armado_operator(preorder_name, identity, via="armado_suggest")
	out = get_armado_order(preorder_name)
	order = out.get("order") if isinstance(out, dict) else None
	return {
		"ok": True,
		"preorder_name": preorder_name,
		"added": added_codes,
		"bumped": bumped_codes,
		"reference": ref or None,
		"order": order,
		"operator": {
			"kind": identity.get("kind"),
			"employee": identity.get("employee"),
			"employee_name": identity.get("employee_name"),
		},
	}
