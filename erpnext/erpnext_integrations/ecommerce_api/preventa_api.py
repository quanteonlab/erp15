"""Preventa (flexible sales pipeline) API.

Per-salesperson Kanban of ERPNext `Lead`s, admin-configurable field layout +
per-stage gates, a best-effort bridge from the guest catalog consulta into a
Lead, seller share-link attribution, best-effort metrics, and an explicit
Lead -> Customer conversion step. See
local_docs/proposals/p05_orders_preventa.md for the product spec
(archive: local_docs/proposals/_archive/i033_preventa_sales_kanban.md).

Settings and per-seller board columns reuse the "Table Extra Schema" doctype
(scope -> JSON blob), the same pattern as tms_api.py / shop_ui_settings.py -
no new doctype or migration is warranted for settings-shaped data. Lead
conversion reuses core `erpnext.crm.doctype.lead.lead._make_customer` /
`Lead.create_contact` / `make_opportunity` rather than reimplementing them.
"""

from __future__ import annotations

import re
import secrets

import frappe
from frappe import _
from frappe.utils import cint, cstr, get_datetime, now_datetime

from erpnext.erpnext_integrations.ecommerce_api.company_context import acting_user as _acting_user
from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
	_can_app,
	_require_app_permission,
	require_sales_commit_for_customer,
	_set_customer_salesmen_users,
	customer_salesmen,
	_acting_username,
)
from erpnext.erpnext_integrations.ecommerce_api.tags_api import (
	TAG_ORGANICO,
	add_tags_for_doc,
	set_tags_for_doc,
	tags_map_for_docs,
)
from erpnext.erpnext_integrations.ecommerce_api.ops_kv import idempotent_request

# ---------------------------------------------------------------------------
# Custom fields (Lead) — wired into hooks.py after_migrate
# ---------------------------------------------------------------------------

# Maps a Preventa "field id" (used in field_layout / stage_requirements /
# conversion_checklist) to the actual attribute on the Lead doctype.
LEAD_FIELD_MAP = {
	"lead_name": "lead_name",
	"company_name": "company_name",
	"mobile_no": "mobile_no",
	"whatsapp_no": "whatsapp_no",
	"phone": "phone",
	"email_id": "email_id",
	"address_line1": "custom_address_line1",
	"city": "city",
	"state": "state",
	"pincode": "custom_pincode",
	"country": "country",
	"salutation": "salutation",
	"gender": "gender",
	"industry": "industry",
	"market_segment": "market_segment",
	"territory": "territory",
	"website": "website",
	"job_title": "job_title",
	"annual_revenue": "annual_revenue",
	"no_of_employees": "no_of_employees",
}

# Preventa field id → Link target. Invalid / dirty values ("Website", "null", …)
# must be cleared so upsert_lead does not 500 with LinkValidationError.
LEAD_LINK_FIELD_TARGETS = {
	"country": "Country",
	"salutation": "Salutation",
	"gender": "Gender",
	"industry": "Industry Type",
	"market_segment": "Market Segment",
	"territory": "Territory",
}

_DIRTY_EMPTY = frozenset({"", "null", "undefined", "none", "nil"})


def _clean_scalar(value):
	"""Coerce Flutter / JS dirty empties to None; keep other values as stripped str."""
	if value is None:
		return None
	if isinstance(value, bool):
		return value
	text = cstr(value).strip()
	if not text or text.lower() in _DIRTY_EMPTY:
		return None
	return text


def _existing_link(doctype: str, name) -> str | None:
	name = _clean_scalar(name)
	if not name:
		return None
	if frappe.db.exists(doctype, name):
		return name
	return None


def _resolve_lead_owner(raw) -> str:
	"""Pick a real User for Lead.lead_owner (Link). Drop Guest / missing users."""
	candidate = _clean_scalar(raw) or _clean_scalar(_acting_user()) or _clean_scalar(frappe.session.user)
	if candidate and candidate != "Guest" and frappe.db.exists("User", candidate):
		return candidate
	if frappe.db.exists("User", "Administrator"):
		return "Administrator"
	return candidate or "Administrator"


def _sanitize_lead_values(values: dict) -> dict:
	"""Drop invalid Link fields / dirty empties so Lead.insert does not LinkValidationError."""
	out = dict(values or {})
	if "source" in out:
		out["source"] = _existing_link("Lead Source", out.get("source"))
	for fid, target in LEAD_LINK_FIELD_TARGETS.items():
		if fid in out:
			out[fid] = _existing_link(target, out.get(fid))
	if "lead_owner" in out:
		owner = _existing_link("User", out.get("lead_owner"))
		# Keep key only when a real user was provided; create path resolves otherwise.
		if owner:
			out["lead_owner"] = owner
		else:
			out.pop("lead_owner", None)
	for fid in ("lead_name", "company_name", "mobile_no", "whatsapp_no", "phone", "email_id", "website", "job_title"):
		if fid in out:
			out[fid] = _clean_scalar(out.get(fid))
	return out

_preventa_fields_ready = False


def ensure_preventa_custom_fields():
	"""Custom Lead fields for the preventa stage + address. Idempotent —
	create_custom_fields skips fields that already exist. Called from
	hooks.py's after_migrate, and lazily from the write paths below so a
	fresh deploy self-heals even before `bench migrate` runs."""
	global _preventa_fields_ready
	if _preventa_fields_ready and frappe.db.has_column("Lead", "custom_preventa_stage"):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Lead": [
				{
					"fieldname": "custom_preventa_stage",
					"fieldtype": "Data",
					"label": "Preventa Stage",
					"insert_after": "status",
					"default": "prospect",
					"in_standard_filter": 1,
				},
				{
					"fieldname": "custom_preventa_stage_since",
					"fieldtype": "Datetime",
					"label": "Stage Since",
					"insert_after": "custom_preventa_stage",
					"read_only": 1,
				},
				{
					"fieldname": "custom_address_line1",
					"fieldtype": "Data",
					"label": "Address Line 1",
					"insert_after": "country",
				},
				{
					"fieldname": "custom_pincode",
					"fieldtype": "Data",
					"label": "Pincode",
					"insert_after": "custom_address_line1",
				},
				{
					"fieldname": "custom_preventa_lost_reason",
					"fieldtype": "Small Text",
					"label": "Lost Reason",
					"insert_after": "custom_pincode",
				},
			]
		},
		ignore_validate=True,
	)
	frappe.clear_cache(doctype="Lead")
	_preventa_fields_ready = True


def _ensure_lead_source_catalog() -> str:
	if not frappe.db.exists("Lead Source", "Catalog"):
		frappe.get_doc({"doctype": "Lead Source", "source_name": "Catalog"}).insert(ignore_permissions=True)
	return "Catalog"


# ---------------------------------------------------------------------------
# Settings blob (Table Extra Schema reuse — see module docstring)
# ---------------------------------------------------------------------------

PREVENTA_SETTINGS_SCOPE = "settings.preventa"

PREVENTA_SETTINGS_DEFAULTS = {
	"field_layout": {
		"lead_name": "primary",
		"company_name": "primary",
		"mobile_no": "primary",
		"whatsapp_no": "primary",
		"phone": "primary",
		"email_id": "primary",
		"address_line1": "primary",
		"city": "primary",
		"state": "hidden",
		"pincode": "hidden",
		"country": "hidden",
		"notes": "primary",
		"tags": "primary",
		"salutation": "hidden",
		"gender": "hidden",
		"industry": "hidden",
		"market_segment": "hidden",
		"territory": "hidden",
		"website": "hidden",
		"job_title": "hidden",
		"annual_revenue": "hidden",
		"no_of_employees": "hidden",
		"tax_id": "hidden",
	},
	"stage_requirements": {
		# prospect: name or company is enough to sit on the board
		"prospect": [["lead_name", "company_name"]],
		# contacted: no gate — sellers often mark “I reached out” before CRM has a channel
		"qualified": [["company_name"], ["mobile_no", "whatsapp_no", "phone", "email_id"]],
		"proposition": [["address_line1"], ["city"]],
		# Cliente: same delivery-address gate as seller CRM create (map pin)
		"customer": [["address_line1"], ["city"]],
	},
	"conversion_checklist": ["lead_name", "customer_type", "address_line1", "city"],
	"default_columns_template": [
		{"key": "prospect", "label": "Prospecto", "is_default_new": True},
		{"key": "contacted", "label": "Contactado"},
		{"key": "qualified", "label": "Calificado"},
		{"key": "proposition", "label": "Propuesta"},
		{"key": "customer", "label": "Cliente", "is_won": True},
		{"key": "lost", "label": "Perdido", "is_lost": True},
	],
	"auto_convert_on_won": False,
	# Soft rules: unmet stage requirements return needs_confirm instead of hard block;
	# seller can force the move after an explicit confirm.
	"soft_stage_rules": True,
	# Stage key that triggers a best-effort core Opportunity on entry, or None.
	"create_opportunity_on_stage": None,
	# When a salesperson (non-admin) creates a Customer, require CUIT + address.
	"seller_create_require_cuit_address": True,
}


def _load_preventa_settings() -> dict:
	settings = frappe.parse_json(frappe.as_json(PREVENTA_SETTINGS_DEFAULTS))
	if frappe.db.exists("Table Extra Schema", PREVENTA_SETTINGS_SCOPE):
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Table Extra Schema", PREVENTA_SETTINGS_SCOPE)
		frappe.flags.ignore_permissions = False
		stored = frappe.parse_json(doc.columns_json) if doc.columns_json else {}
		if isinstance(stored, dict):
			settings.update(stored)
	# Legacy: contacted used to require a contact channel; that blocked Kanban drops.
	reqs = settings.get("stage_requirements")
	if isinstance(reqs, dict):
		reqs = dict(reqs)
		reqs.pop("contacted", None)
		# Existing tenants: ensure Cliente requires map address (delivery clients).
		if "customer" not in reqs:
			reqs["customer"] = [["address_line1"], ["city"]]
		settings["stage_requirements"] = reqs
	# Mirror seller CRM create: address is required to convert when the flag is on.
	if settings.get("seller_create_require_cuit_address", True):
		checklist = list(settings.get("conversion_checklist") or [])
		for fid in ("address_line1", "city"):
			if fid not in checklist:
				checklist.append(fid)
		settings["conversion_checklist"] = checklist
	return settings


@frappe.whitelist(allow_guest=True)
def get_preventa_settings():
	return _load_preventa_settings()


@frappe.whitelist(allow_guest=True)
def save_preventa_settings(
	field_layout=None,
	stage_requirements=None,
	conversion_checklist=None,
	default_columns_template=None,
	auto_convert_on_won=None,
	create_opportunity_on_stage=None,
	soft_stage_rules=None,
	seller_create_require_cuit_address=None,
):
	_require_app_permission("tools.settings")
	current = _load_preventa_settings()
	raw = {
		"field_layout": field_layout,
		"stage_requirements": stage_requirements,
		"conversion_checklist": conversion_checklist,
		"default_columns_template": default_columns_template,
		"auto_convert_on_won": auto_convert_on_won,
		"create_opportunity_on_stage": create_opportunity_on_stage,
		"soft_stage_rules": soft_stage_rules,
		"seller_create_require_cuit_address": seller_create_require_cuit_address,
	}
	for key, value in raw.items():
		if value is None:
			continue
		if isinstance(value, str):
			try:
				value = frappe.parse_json(value)
			except Exception:
				pass
		if key in (
			"auto_convert_on_won",
			"soft_stage_rules",
			"seller_create_require_cuit_address",
		):
			value = frappe.parse_json(value) if isinstance(value, str) else bool(value)
		current[key] = value

	payload = frappe.as_json(current)
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", PREVENTA_SETTINGS_SCOPE):
		doc = frappe.get_doc("Table Extra Schema", PREVENTA_SETTINGS_SCOPE)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		doc = frappe.get_doc(
			{"doctype": "Table Extra Schema", "scope": PREVENTA_SETTINGS_SCOPE, "columns_json": payload}
		)
		doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return current


def _default_new_stage_key(settings: dict | None = None) -> str:
	settings = settings or _load_preventa_settings()
	cols = settings.get("default_columns_template") or []
	for col in cols:
		if col.get("is_default_new"):
			return col.get("key")
	return cols[0]["key"] if cols else "prospect"


def _won_stage_key(owner_user=None, settings=None) -> str:
	"""Kanban column key for acquired clients (Cliente / is_won)."""
	cols = []
	if owner_user:
		try:
			cols = _load_board_columns(owner_user) or []
		except Exception:
			cols = []
	if not cols:
		settings = settings or _load_preventa_settings()
		cols = settings.get("default_columns_template") or []
	for col in cols:
		if col.get("is_won"):
			return col.get("key") or "customer"
	return "customer"


# ---------------------------------------------------------------------------
# Per-seller board columns (Table Extra Schema reuse, one row per owner)
# ---------------------------------------------------------------------------


def _board_scope(owner_user: str) -> str:
	return f"preventa.board.{owner_user}"


def _load_board_columns(owner_user: str) -> list:
	scope = _board_scope(owner_user)
	if frappe.db.exists("Table Extra Schema", scope):
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Table Extra Schema", scope)
		frappe.flags.ignore_permissions = False
		stored = frappe.parse_json(doc.columns_json) if doc.columns_json else None
		if isinstance(stored, list) and stored:
			return stored
	return list(_load_preventa_settings().get("default_columns_template") or [])


def _save_board_columns_raw(owner_user: str, columns: list) -> None:
	scope = _board_scope(owner_user)
	payload = frappe.as_json(columns)
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		doc = frappe.get_doc({"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload})
		doc.insert(ignore_permissions=True)
	frappe.db.commit()


# ---------------------------------------------------------------------------
# Per-seller "last seen" (unread-badge baseline)
# ---------------------------------------------------------------------------


def _as_dt(value):
	"""Normalize Datetime field / JSON-serialized timestamps for safe compare."""
	if value is None or value == "":
		return None
	try:
		return get_datetime(value)
	except Exception:
		return None


def _lastseen_scope(owner_user: str) -> str:
	return f"preventa.lastseen.{owner_user}"


def _get_lastseen(owner_user: str):
	scope = _lastseen_scope(owner_user)
	if not frappe.db.exists("Table Extra Schema", scope):
		return None
	raw = frappe.db.get_value("Table Extra Schema", scope, "columns_json")
	data = frappe.parse_json(raw) if raw else {}
	if not isinstance(data, dict):
		return None
	return _as_dt(data.get("seen_at"))


def _touch_lastseen(owner_user: str) -> None:
	scope = _lastseen_scope(owner_user)
	# Persist as ISO string so JSON round-trip stays comparable via get_datetime
	payload = frappe.as_json({"seen_at": str(now_datetime())})
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc({"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload}).insert(
			ignore_permissions=True
		)
	frappe.db.commit()


def _attention_seen_scope(owner_user: str) -> str:
	"""Per-seller map of lead → when they last reviewed the card (amber clear)."""
	return f"preventa.attention_seen.{owner_user}"


def _get_attention_seen_map(owner_user: str) -> dict:
	"""``{lead_name: datetime}`` for leads the seller has reviewed."""
	scope = _attention_seen_scope(owner_user)
	if not frappe.db.exists("Table Extra Schema", scope):
		return {}
	raw = frappe.db.get_value("Table Extra Schema", scope, "columns_json")
	data = frappe.parse_json(raw) if raw else {}
	if not isinstance(data, dict):
		return {}
	leads = data.get("leads") if isinstance(data.get("leads"), dict) else data
	out = {}
	if not isinstance(leads, dict):
		return out
	for lead, ts in leads.items():
		dt = _as_dt(ts)
		if lead and dt:
			out[cstr(lead)] = dt
	return out


def _set_attention_seen(owner_user: str, lead: str, when=None) -> None:
	owner_user = cstr(owner_user or "").strip()
	lead = cstr(lead or "").strip()
	if not owner_user or not lead:
		return
	when = when or now_datetime()
	scope = _attention_seen_scope(owner_user)
	seen = _get_attention_seen_map(owner_user)
	seen[lead] = _as_dt(when) or now_datetime()
	# Persist ISO strings for stable JSON round-trip.
	payload_leads = {k: str(v) for k, v in seen.items() if k and v}
	payload = frappe.as_json({"leads": payload_leads})
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc({"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload}).insert(
			ignore_permissions=True
		)
	frappe.db.commit()


def _order_attention_seen_scope(owner_user: str) -> str:
	"""Per-seller map of Sales Order → when they last opened the pending-order tile."""
	return f"preventa.order_attention_seen.{owner_user}"


def _get_order_attention_seen_map(owner_user: str) -> dict:
	"""``{sales_order: datetime}`` for pending-order tiles the seller has opened."""
	scope = _order_attention_seen_scope(owner_user)
	if not frappe.db.exists("Table Extra Schema", scope):
		return {}
	raw = frappe.db.get_value("Table Extra Schema", scope, "columns_json")
	data = frappe.parse_json(raw) if raw else {}
	if not isinstance(data, dict):
		return {}
	orders = data.get("orders") if isinstance(data.get("orders"), dict) else data
	out = {}
	if not isinstance(orders, dict):
		return out
	for so_name, ts in orders.items():
		dt = _as_dt(ts)
		if so_name and dt:
			out[cstr(so_name)] = dt
	return out


def _persist_order_attention_seen_map(owner_user: str, seen: dict) -> None:
	owner_user = cstr(owner_user or "").strip()
	if not owner_user:
		return
	scope = _order_attention_seen_scope(owner_user)
	payload_orders = {k: str(v) for k, v in (seen or {}).items() if k and v}
	payload = frappe.as_json({"orders": payload_orders})
	frappe.flags.ignore_permissions = True
	if frappe.db.exists("Table Extra Schema", scope):
		doc = frappe.get_doc("Table Extra Schema", scope)
		doc.columns_json = payload
		doc.save(ignore_permissions=True)
	else:
		frappe.get_doc({"doctype": "Table Extra Schema", "scope": scope, "columns_json": payload}).insert(
			ignore_permissions=True
		)
	frappe.db.commit()


def _set_order_attention_seen(owner_user: str, sales_order: str, when=None) -> None:
	owner_user = cstr(owner_user or "").strip()
	sales_order = cstr(sales_order or "").strip()
	if not owner_user or not sales_order:
		return
	when = when or now_datetime()
	seen = _get_order_attention_seen_map(owner_user)
	seen[sales_order] = _as_dt(when) or now_datetime()
	_persist_order_attention_seen_map(owner_user, seen)


def clear_order_attention_seen(owner_user: str, sales_order: str) -> None:
	"""Forget seen state so the pending-order tile goes amber again (e.g. after approve)."""
	owner_user = cstr(owner_user or "").strip()
	sales_order = cstr(sales_order or "").strip()
	if not owner_user or not sales_order:
		return
	seen = _get_order_attention_seen_map(owner_user)
	if sales_order not in seen:
		return
	del seen[sales_order]
	_persist_order_attention_seen_map(owner_user, seen)


def _approved_order_outcomes_for_actor(actor: str, so_names: list) -> dict:
	"""``{sales_order: datetime}`` of approved suggestion outcomes for ``actor``."""
	actor = cstr(actor or "").strip()
	names = {cstr(n) for n in (so_names or []) if cstr(n)}
	if not actor or not names:
		return {}
	try:
		from erpnext.erpnext_integrations.ecommerce_api.creation_review_api import (
			MY_OUTCOME_KV_SCOPE,
		)
		import json
	except Exception:
		return {}
	out = {}
	for row in frappe.get_all(
		"Table Extra Data",
		filters={"scope": MY_OUTCOME_KV_SCOPE},
		fields=["row_key", "data_json"],
		limit_page_length=500,
		ignore_permissions=True,
	) or []:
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
		if cstr(data.get("kind") or "") != "order":
			continue
		name = cstr(data.get("name") or "").strip()
		if name not in names:
			continue
		dt = _as_dt(data.get("at"))
		if dt and (name not in out or dt > out[name]):
			out[name] = dt
	return out


# ---------------------------------------------------------------------------
# Ownership / permission helpers
# ---------------------------------------------------------------------------


def _require_self_or_crm(owner_user: str) -> None:
	if _acting_user() == owner_user:
		_require_app_permission("ops.preventa")
	else:
		_require_app_permission("tables.crm")


def _require_owner_or_crm(lead_owner) -> None:
	if lead_owner and _acting_user() == lead_owner:
		_require_app_permission("ops.preventa")
	else:
		_require_app_permission("tables.crm")


def _require_any_permission(pids: list) -> None:
	if any(_can_app(p) for p in pids):
		return
	frappe.throw(_("Not permitted ({0})").format(" / ".join(pids)))


def _field_label(fid: str) -> str:
	# Spanish defaults — site UI lang is es; Frappe _() still allows translation CSVs.
	labels = {
		"lead_name": _("Nombre"),
		"company_name": _("Empresa"),
		"mobile_no": _("Celular"),
		"whatsapp_no": _("WhatsApp"),
		"phone": _("Teléfono"),
		"email_id": _("Email"),
		"address_line1": _("Dirección"),
		"city": _("Ciudad"),
		"state": _("Provincia"),
		"pincode": _("CP"),
		"country": _("País"),
		"tax_id": _("CUIT"),
	}
	return str(labels.get(fid) or fid)


def _format_missing_groups(missing: list) -> str:
	parts = []
	for group in missing:
		parts.append(_(" o ").join(_field_label(f) for f in group))
	return "; ".join(parts)


def _field_filled(doc, fid: str) -> bool:
	"""True when the Preventa field id has a non-empty value on the Lead."""
	attr = LEAD_FIELD_MAP.get(fid, fid)
	val = doc.get(attr) if hasattr(doc, "get") else getattr(doc, attr, None)
	if val is None:
		return False
	if isinstance(val, str):
		return bool(val.strip())
	return bool(val)


def _missing_requirement_groups(doc, groups: list) -> list:
	"""AND-of-OR check: each group is satisfied if at least one of its field
	ids is non-empty on `doc`. Returns the groups that are NOT satisfied.

	Accepts either the canonical shape `[["a","b"],["c"]]` or a flat admin
	list `["a","b","c"]` (treated as one OR-group).
	"""
	if not groups:
		return []
	if all(isinstance(x, str) for x in groups):
		groups = [list(groups)]
	missing = []
	for group in groups:
		if not isinstance(group, list) or not group:
			continue
		field_ids = [fid for fid in group if isinstance(fid, str)]
		if not field_ids:
			continue
		if not any(_field_filled(doc, fid) for fid in field_ids):
			missing.append(field_ids)
	return missing


def _apply_lead_values(doc, values: dict) -> None:
	for fid, attr in LEAD_FIELD_MAP.items():
		if fid in values:
			doc.set(attr, values[fid])
	if "lead_owner" in values and not doc.is_new() and values["lead_owner"] != doc.lead_owner:
		_require_app_permission("tables.crm")
		doc.lead_owner = values["lead_owner"]


# ---------------------------------------------------------------------------
# Board + leads
# ---------------------------------------------------------------------------


def _backfill_organic_clientes_for_board(owner_user: str) -> int:
	"""Ensure assigned Customers show under CLIENTE ✓ (organicos) for this seller."""
	owner_user = cstr(owner_user or "").strip()
	if not owner_user or owner_user in ("Guest", "Administrator"):
		return 0
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
			_assigned_customer_names,
		)

		assigned = list(_assigned_customer_names(owner_user) or [])
	except Exception:
		return 0
	if not assigned:
		return 0

	owned_leads = frappe.get_all(
		"Lead",
		filters={"lead_owner": owner_user, "disabled": 0},
		pluck="name",
		ignore_permissions=True,
	)
	linked = set()
	if owned_leads:
		linked = set(
			frappe.get_all(
				"Customer",
				filters={"lead_name": ["in", owned_leads]},
				pluck="name",
				ignore_permissions=True,
			)
			or []
		)
	created = 0
	for cust in assigned[:80]:
		if cust in linked:
			continue
		out = ensure_organic_cliente_for_seller(cust, owner_user, commit=False)
		if out and out.get("lead"):
			created += 1
			linked.add(cust)
	if created:
		frappe.db.commit()
	return created


@frappe.whitelist(allow_guest=True)
def get_my_board(owner_user=None):
	owner_user = (owner_user or _acting_user() or "").strip()
	if not owner_user:
		frappe.throw(_("Login required"), frappe.AuthenticationError)
	is_self = owner_user == _acting_user()
	_require_self_or_crm(owner_user)
	ensure_preventa_custom_fields()
	try:
		from erpnext.erpnext_integrations.ecommerce_api.client_access_api import (
			ensure_client_access_custom_fields,
		)

		ensure_client_access_custom_fields()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "client access fields ensure failed")

	# Assigned / Orden clients → CLIENTE ✓ (organicos). Best-effort backfill.
	try:
		_backfill_organic_clientes_for_board(owner_user)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"organic cliente backfill for {owner_user}")

	columns = _load_board_columns(owner_user)
	settings = _load_preventa_settings()
	layout = settings.get("field_layout") or {}
	prior_seen = _get_lastseen(owner_user)

	lead_rows = frappe.get_all(
		"Lead",
		# Keep Converted leads on the board (Cliente column). Hide DNC / disabled
		# (merged donors are force-archived with both flags).
		filters={
			"lead_owner": owner_user,
			"status": ["!=", "Do Not Contact"],
			"disabled": 0,
		},
		fields=[
			"name", "lead_name", "company_name", "mobile_no", "whatsapp_no", "phone", "email_id",
			"city", "state", "country", "custom_address_line1", "custom_pincode",
			"custom_preventa_stage", "custom_preventa_stage_since", "modified", "status",
			"custom_client_access_pin", "custom_client_phone_e164",
		],
		order_by="modified desc",
		limit_page_length=500,
		ignore_permissions=True,
	)
	names = [r.name for r in lead_rows]
	tags_map = tags_map_for_docs("Lead", names) if names else {}
	consulta_by_lead = _consulta_aggregate(names)
	customer_by_lead = {}
	if names:
		for crow in frappe.get_all(
			"Customer",
			filters={"lead_name": ["in", names]},
			fields=["name", "lead_name"],
			ignore_permissions=True,
		):
			if crow.lead_name and crow.lead_name not in customer_by_lead:
				customer_by_lead[crow.lead_name] = crow.name

	attention_by_lead = _activity_attention_by_lead(
		names, customer_by_lead, owner_user, consulta_by_lead
	)

	leads_out = []
	attention_hot_count = 0
	for r in lead_rows:
		fields_out = {}
		for fid, vis in layout.items():
			if vis == "omit":
				continue
			attr = LEAD_FIELD_MAP.get(fid)
			if not attr:
				continue
			fields_out[fid] = r.get(attr)
		agg = consulta_by_lead.get(r.name, {"cnt": 0, "last_linked": None})
		last_activity = _as_dt(r.modified)
		linked = _as_dt(agg.get("last_linked"))
		if linked and (not last_activity or linked > last_activity):
			last_activity = linked
		att = attention_by_lead.get(r.name) or {"hot": False, "reasons": []}
		# Prefer attention activity timestamp for float-to-top sorting.
		att_at = _as_dt(att.get("activity_at"))
		if att_at and (not last_activity or att_at > last_activity):
			last_activity = att_at
		unread = bool(prior_seen and last_activity and last_activity > prior_seen)
		stage = r.custom_preventa_stage or _default_new_stage_key(settings)
		# Converted leads without a won stage still belong in Cliente.
		if r.status == "Converted":
			won = _won_stage_key(owner_user, settings)
			won_keys = {c.get("key") for c in columns if c.get("is_won")}
			if not stage or (won_keys and stage not in won_keys and stage != won):
				stage = won
		if att.get("hot"):
			attention_hot_count += 1
		leads_out.append(
			{
				"name": r.name,
				"lead_name": r.lead_name,
				"company_name": r.company_name,
				"stage": stage,
				"stage_since": r.custom_preventa_stage_since,
				"modified": r.modified,
				"status": r.status,
				"customer": customer_by_lead.get(r.name),
				"client_access_pin": r.get("custom_client_access_pin"),
				"client_phone_e164": r.get("custom_client_phone_e164"),
				"fields": fields_out,
				"tags": tags_map.get(r.name, []),
				"consulta_count": agg["cnt"],
				"last_activity": last_activity,
				"unread": unread,
				"attention": {
					"hot": bool(att.get("hot")),
					"reasons": list(att.get("reasons") or []),
				},
			}
		)

	if is_self:
		_touch_lastseen(owner_user)

	reqs = settings.get("stage_requirements") or {}
	return {
		"columns": columns,
		"leads": leads_out,
		"owner_user": owner_user,
		"attention_hot_count": attention_hot_count,
		"stage_rules": {
			"soft": bool(settings.get("soft_stage_rules", True)),
			"requirements": reqs,
			"can_manage": _can_app("tools.settings"),
		},
	}


def _consulta_aggregate(lead_names: list) -> dict:
	if not lead_names:
		return {}
	rows = frappe.get_all(
		"Preventa Lead Consulta",
		filters={"lead": ["in", lead_names]},
		fields=["lead", "linked_on"],
		ignore_permissions=True,
	)
	out: dict = {}
	for row in rows:
		agg = out.setdefault(row.lead, {"cnt": 0, "last_linked": None})
		agg["cnt"] += 1
		linked_on = _as_dt(row.linked_on)
		prev = _as_dt(agg["last_linked"])
		if not prev or (linked_on and linked_on > prev):
			agg["last_linked"] = row.linked_on
	return out


def _activity_attention_by_lead(
	lead_names: list,
	customer_by_lead: dict,
	owner_user: str,
	consulta_by_lead: dict | None = None,
) -> dict:
	"""Amber / red-badge attention = unseen client activity for the seller.

	Hot when there is activity after the seller last reviewed the card:
	- new / updated consulta linked to the lead
	- admin approved one of their suggestions (my_outcome)
	- client-driven Preventa Event (e.g. link_open)

	Pending Revisar alone does **not** keep the card yellow — opening the
	drawer clears amber until something new happens.
	"""
	if not lead_names:
		return {}
	out = {
		n: {"hot": False, "reasons": [], "activity_at": None} for n in lead_names
	}
	consulta_by_lead = consulta_by_lead or _consulta_aggregate(lead_names)
	seen_map = _get_attention_seen_map(owner_user)

	# Latest activity timestamp candidates per lead.
	activity: dict = {n: [] for n in lead_names}  # list of (dt, reason)

	for lead, agg in (consulta_by_lead or {}).items():
		if lead not in activity:
			continue
		linked = _as_dt(agg.get("last_linked"))
		if linked:
			activity[lead].append((linked, "consulta_new"))

	# Client-driven events (ignore seller-side noise like stage moves).
	if frappe.db.exists("DocType", "Preventa Event"):
		client_types = ("link_open", "consulta", "consulta_submit", "cart_submit", "guest_consulta")
		try:
			ev_rows = frappe.get_all(
				"Preventa Event",
				filters={"lead": ["in", lead_names], "event_type": ["in", list(client_types)]},
				fields=["lead", "created_on", "event_type"],
				ignore_permissions=True,
				limit_page_length=2000,
			)
		except Exception:
			ev_rows = []
		for row in ev_rows or []:
			lead = row.get("lead")
			dt = _as_dt(row.get("created_on"))
			if lead in activity and dt:
				activity[lead].append((dt, "client_activity"))

	# Admin approved seller suggestions → flash amber until card reviewed.
	lead_by_customer = {c: lead for lead, c in (customer_by_lead or {}).items() if c}
	so_to_lead = {}
	if frappe.db.exists("DocType", "Preventa Lead Consulta"):
		for row in frappe.get_all(
			"Preventa Lead Consulta",
			filters={"lead": ["in", lead_names]},
			fields=["lead", "sales_order"],
			ignore_permissions=True,
		) or []:
			if row.sales_order:
				so_to_lead[row.sales_order] = row.lead

	try:
		from erpnext.erpnext_integrations.ecommerce_api.creation_review_api import (
			MY_OUTCOME_KV_SCOPE,
		)
		import json

		outcome_rows = frappe.get_all(
			"Table Extra Data",
			filters={"scope": MY_OUTCOME_KV_SCOPE},
			fields=["row_key", "data_json"],
			limit_page_length=500,
			ignore_permissions=True,
		)
		actor = cstr(owner_user or "").strip()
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
			dt = _as_dt(data.get("at"))
			if not dt or not name:
				continue
			lead = None
			if kind == "customer":
				lead = lead_by_customer.get(name)
			elif kind == "order":
				lead = so_to_lead.get(name)
			if lead and lead in activity:
				activity[lead].append((dt, "suggestion_approved"))
	except Exception:
		pass

	for lead, events in activity.items():
		if not events:
			continue
		# Newest activity wins for timestamp; collect reasons newer than seen.
		events.sort(key=lambda x: x[0], reverse=True)
		newest_dt = events[0][0]
		seen = seen_map.get(lead)
		reasons = []
		for dt, reason in events:
			if not seen or dt > seen:
				if reason not in reasons:
					reasons.append(reason)
		hot = bool(reasons)
		out[lead] = {
			"hot": hot,
			"reasons": reasons,
			"activity_at": newest_dt if hot else newest_dt,
		}
	return out


@frappe.whitelist(allow_guest=True)
def mark_lead_attention_seen(lead=None, owner_user=None):
	"""Clear amber on a Preventa card after the seller reviewed it in the drawer."""
	lead = cstr(lead or "").strip()
	if not lead:
		frappe.throw(_("lead is required"), frappe.ValidationError)
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)
	owner_user = (owner_user or doc.lead_owner or _acting_user() or "").strip()
	_set_attention_seen(owner_user, lead)
	return {"ok": True, "lead": lead, "action": "attention_seen"}


@frappe.whitelist(allow_guest=True)
def mark_pending_order_seen(sales_order=None, owner_user=None):
	"""Clear amber on an Órdenes pendientes tile after the seller opens it."""
	sales_order = cstr(sales_order or "").strip()
	if not sales_order:
		frappe.throw(_("sales_order is required"), frappe.ValidationError)
	owner_user = (owner_user or _acting_user() or "").strip()
	if not owner_user:
		frappe.throw(_("Login required"), frappe.AuthenticationError)
	_require_self_or_crm(owner_user)
	_set_order_attention_seen(owner_user, sales_order)
	return {"ok": True, "sales_order": sales_order, "action": "order_attention_seen"}


@frappe.whitelist(allow_guest=True)
def count_preventa_attention(owner_user=None):
	"""Lightweight red-badge count for Operaciones → Preventa (unseen activity)."""
	owner_user = (owner_user or _acting_user() or "").strip()
	if not owner_user:
		return {"count": 0}
	_require_self_or_crm(owner_user)
	lead_rows = frappe.get_all(
		"Lead",
		filters={
			"lead_owner": owner_user,
			"status": ["!=", "Do Not Contact"],
			"disabled": 0,
		},
		fields=["name"],
		limit_page_length=500,
		ignore_permissions=True,
	)
	names = [r.name for r in lead_rows]
	customer_by_lead = {}
	if names:
		for crow in frappe.get_all(
			"Customer",
			filters={"lead_name": ["in", names]},
			fields=["name", "lead_name"],
			ignore_permissions=True,
		):
			if crow.lead_name and crow.lead_name not in customer_by_lead:
				customer_by_lead[crow.lead_name] = crow.name
	consulta_by_lead = _consulta_aggregate(names)
	att = _activity_attention_by_lead(names, customer_by_lead, owner_user, consulta_by_lead)
	count = sum(1 for v in att.values() if v.get("hot"))
	return {"count": count}


@frappe.whitelist(allow_guest=True)
def save_board_columns(columns, owner_user=None):
	owner_user = (owner_user or _acting_user() or "").strip()
	_require_self_or_crm(owner_user)
	if isinstance(columns, str):
		columns = frappe.parse_json(columns)
	if not isinstance(columns, list) or not columns:
		frappe.throw(_("At least one column is required"))
	seen = set()
	for col in columns:
		key = (col or {}).get("key")
		if not key:
			frappe.throw(_("Every column needs a key"))
		if key in seen:
			frappe.throw(_("Duplicate column key: {0}").format(key))
		seen.add(key)
	_save_board_columns_raw(owner_user, columns)
	return {"ok": True, "columns": columns}


def _lead_is_client(doc) -> bool:
	"""Converted / Cliente column — live field edits must go through suggestion."""
	if not doc:
		return False
	if cstr(getattr(doc, "status", None) or "") == "Converted":
		return True
	stage = cstr(getattr(doc, "custom_preventa_stage", None) or "").strip().lower()
	if stage in ("customer", "cliente", "won", "client"):
		return True
	# Linked Customer (Opportunity / Customer.lead_name).
	name = cstr(getattr(doc, "name", None) or "").strip()
	if name and frappe.db.exists("Customer", {"lead_name": name}):
		return True
	return False


def _normalize_lead_suggestion_values(values) -> dict:
	"""Keep only known Preventa lead field ids with non-empty string values."""
	import json as _json

	if values is None or values == "":
		return {}
	if isinstance(values, str):
		raw = values.strip()
		if not raw or raw.lower() in ("null", "undefined", "none"):
			return {}
		try:
			values = _json.loads(raw)
		except Exception:
			frappe.throw(_("Invalid lead suggestion values JSON"), frappe.ValidationError)
	if not isinstance(values, dict):
		frappe.throw(_("values must be an object"), frappe.ValidationError)
	out = {}
	for fid in LEAD_FIELD_MAP:
		if fid not in values:
			continue
		val = values.get(fid)
		if val is None:
			continue
		s = cstr(val).strip()
		if s.lower() in ("null", "undefined"):
			continue
		out[fid] = s
	return out


def _customer_for_lead(lead_name: str) -> str | None:
	lead_name = cstr(lead_name or "").strip()
	if not lead_name:
		return None
	cust = frappe.db.get_value("Customer", {"lead_name": lead_name}, "name")
	return cstr(cust or "").strip() or None


def _lead_values_to_customer_change(values: dict) -> dict:
	"""Map Preventa lead field ids → Customer suggestion keys."""
	out = {}
	if "lead_name" in values and values.get("lead_name"):
		out["customer_name"] = values["lead_name"]
	elif "company_name" in values and values.get("company_name"):
		out["customer_name"] = values["company_name"]
	if "mobile_no" in values:
		out["mobile_no"] = values["mobile_no"]
	if "phone" in values:
		out["phone"] = values["phone"]
	if "address_line1" in values:
		out["address_line1"] = values["address_line1"]
	if "territory" in values:
		out["territory"] = values["territory"]
	# Compose a richer address line when only place parts change.
	place_parts = [
		values.get("address_line1"),
		values.get("city"),
		values.get("state"),
		values.get("pincode"),
		values.get("country"),
	]
	if any(place_parts[1:]) and "address_line1" not in out:
		composed = ", ".join(cstr(p).strip() for p in place_parts if cstr(p or "").strip())
		if composed:
			out["address_line1"] = composed
	return out


LEAD_SUGGESTION_KV_SCOPE = "preventa.lead.suggestion"


def get_pending_lead_suggestion(lead_name: str) -> dict | None:
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	name = cstr(lead_name or "").strip()
	if not name:
		return None
	_doc, data = kv_get(LEAD_SUGGESTION_KV_SCOPE, name)
	if not isinstance(data, dict):
		return None
	change = data.get("change")
	if not isinstance(change, dict) or not change:
		return None
	if cstr(data.get("status") or "pending").lower() == "rejected":
		clear_pending_lead_suggestion(name)
		frappe.db.commit()
		return None
	return data


def clear_pending_lead_suggestion(lead_name: str) -> bool:
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	name = cstr(lead_name or "").strip()
	if not name:
		return False
	docname, _ = kv_get(LEAD_SUGGESTION_KV_SCOPE, name)
	if not docname:
		return False
	frappe.delete_doc("Table Extra Data", docname, ignore_permissions=True)
	return True


def apply_pending_lead_suggestion(lead_name: str) -> dict | None:
	"""Apply queued Lead field suggestion (Revisar confirm on linked Customer)."""
	name = cstr(lead_name or "").strip()
	sug = get_pending_lead_suggestion(name)
	if not sug:
		return None
	change = sug.get("change") if isinstance(sug.get("change"), dict) else {}
	if not change:
		clear_pending_lead_suggestion(name)
		return None
	if not frappe.db.exists("Lead", name):
		clear_pending_lead_suggestion(name)
		return None

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", name)
	frappe.flags.ignore_permissions = False
	frappe.flags.applying_creation_review_suggestion = True
	try:
		_apply_lead_values(doc, change)
		doc.flags.ignore_permissions = True
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.applying_creation_review_suggestion = False

	clear_pending_lead_suggestion(name)
	return sug


@frappe.whitelist(allow_guest=True)
@idempotent_request
def suggest_lead_change(lead=None, values=None):
	"""Queue Lead field edits for a Converted/Cliente card without mutating live docs.

	Parks the linked Customer in Revisar (``custom_creation_review=Pending``) and
	stores the Lead patch + mapped Customer fields for admin confirm.
	"""
	ensure_preventa_custom_fields()
	lead = cstr(lead or "").strip()
	if not lead:
		frappe.throw(_("Lead is required"), frappe.ValidationError)
	if not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead {0} not found").format(lead), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)

	if not _lead_is_client(doc):
		frappe.throw(
			_("Live edit is allowed until the lead becomes a client — use upsert_lead"),
			frappe.ValidationError,
		)

	norm = _normalize_lead_suggestion_values(values)
	if not norm:
		frappe.throw(_("Suggestion change is empty"), frappe.ValidationError)

	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set
	from erpnext.erpnext_integrations.ecommerce_api import creation_review_api as cr

	actor = _acting_user()
	prev = get_pending_lead_suggestion(lead) or {}
	prev_change = prev.get("change") if isinstance(prev.get("change"), dict) else {}
	merged = dict(prev_change)
	merged.update(norm)

	payload = {
		"change": merged,
		"actor": actor,
		"reason": cr.REASON_SELLER_SUGGESTION,
		"summary": ",".join(sorted(merged.keys())) or "suggestion",
		"status": "pending",
		"modified": str(now_datetime()),
	}
	kv_set(LEAD_SUGGESTION_KV_SCOPE, lead, payload)

	customer = _customer_for_lead(lead)
	customer_change = _lead_values_to_customer_change(merged)
	if customer and customer_change:
		try:
			cr.suggest_customer_change(customer_name=customer, change=customer_change)
		except Exception:
			# Still keep the lead suggestion even if customer mapping fails.
			frappe.log_error(frappe.get_traceback(), "suggest_lead_change customer mirror")
			cr.ensure_creation_review_custom_fields()
			if frappe.db.has_column("Customer", cr.FIELDNAME):
				frappe.db.set_value(
					"Customer", customer, cr.FIELDNAME, cr.STATUS_PENDING, update_modified=False
				)
	elif customer:
		cr.ensure_creation_review_custom_fields()
		if frappe.db.has_column("Customer", cr.FIELDNAME):
			frappe.db.set_value(
				"Customer", customer, cr.FIELDNAME, cr.STATUS_PENDING, update_modified=False
			)

	frappe.db.commit()
	return {
		"ok": True,
		"name": lead,
		"customer": customer,
		"review_status": cr.STATUS_PENDING,
		"suggestion": payload,
	}


@frappe.whitelist(allow_guest=True)
@idempotent_request
def upsert_lead(lead=None, values=None):
	ensure_preventa_custom_fields()
	if isinstance(values, str):
		values = frappe.parse_json(values)
	values = _sanitize_lead_values(values if isinstance(values, dict) else {})
	lead = _clean_scalar(lead)

	if lead and frappe.db.exists("Lead", lead):
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Lead", lead)
		frappe.flags.ignore_permissions = False
		_require_owner_or_crm(doc.lead_owner)
		# Converted / Cliente: sellers may only queue suggestions (unless Revisar apply).
		if _lead_is_client(doc) and not frappe.flags.get("applying_creation_review_suggestion"):
			field_touches = [fid for fid in LEAD_FIELD_MAP if fid in values]
			if field_touches:
				frappe.throw(
					_(
						"This lead is already a client — propose field changes with suggest_lead_change"
					),
					frappe.ValidationError,
				)
	else:
		_require_app_permission("ops.preventa")
		doc = frappe.new_doc("Lead")
		doc.status = "Lead"
		doc.lead_owner = _resolve_lead_owner(values.get("lead_owner"))
		doc.custom_preventa_stage = (
			_clean_scalar(values.get("custom_preventa_stage")) or _default_new_stage_key()
		)
		doc.custom_preventa_stage_since = now_datetime()
		if values.get("source"):
			doc.source = values["source"]

	for fid, attr in LEAD_FIELD_MAP.items():
		if fid in values:
			doc.set(attr, values[fid])

	if "lead_owner" in values and not doc.is_new() and values["lead_owner"] != doc.lead_owner:
		_require_app_permission("tables.crm")
		doc.lead_owner = _resolve_lead_owner(values["lead_owner"])

	doc.flags.ignore_permissions = True
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)

	if "tags" in values:
		set_tags_for_doc(
			"Lead",
			doc.name,
			tags=values.get("tags"),
			commit=False,
			enforce_protected=True,
		)

	frappe.db.commit()
	return {"ok": True, "name": doc.name}


@frappe.whitelist(allow_guest=True)
def add_lead_note(lead, note):
	note = (note or "").strip()
	if not note:
		frappe.throw(_("Note text is required"))
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)
	doc.append("notes", {"note": note, "added_by": _acting_user(), "added_on": now_datetime()})
	doc.flags.ignore_permissions = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True}


# ── Lead checklist (todo) — KV, separate from formal Lead.notes / Activity ─────

LEAD_CHECKLIST_KV_SCOPE = "preventa.lead_checklist"


def _require_lead_for_checklist(lead):
	lead = cstr(lead or "").strip()
	if not lead:
		frappe.throw(_("Lead is required"), frappe.ValidationError)
	if not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead {0} not found").format(lead), frappe.DoesNotExistError)
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)
	return lead, doc


def _sort_checklist_items(items: list[dict]) -> list[dict]:
	"""Open first (newest add), then resolved (newest done)."""
	open_items = [i for i in items if not i.get("done")]
	done_items = [i for i in items if i.get("done")]
	open_items.sort(key=lambda i: cstr(i.get("added_on") or ""), reverse=True)
	done_items.sort(key=lambda i: cstr(i.get("done_on") or ""), reverse=True)
	return open_items + done_items


def _load_lead_checklist(lead_name: str) -> list[dict]:
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	_doc, data = kv_get(LEAD_CHECKLIST_KV_SCOPE, lead_name)
	raw = data.get("items") if isinstance(data, dict) else None
	if not isinstance(raw, list):
		return []
	out = []
	for row in raw:
		if not isinstance(row, dict):
			continue
		text = cstr(row.get("text") or "").strip()
		item_id = cstr(row.get("id") or "").strip()
		if not text or not item_id:
			continue
		out.append(
			{
				"id": item_id,
				"text": text,
				"done": bool(row.get("done")),
				"added_by": cstr(row.get("added_by") or "") or None,
				"added_on": cstr(row.get("added_on") or "") or None,
				"done_by": cstr(row.get("done_by") or "") or None,
				"done_on": cstr(row.get("done_on") or "") or None,
			}
		)
	return _sort_checklist_items(out)


def _save_lead_checklist(lead_name: str, items: list[dict]) -> list[dict]:
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_set

	clean = []
	for row in items or []:
		if not isinstance(row, dict):
			continue
		text = cstr(row.get("text") or "").strip()
		item_id = cstr(row.get("id") or "").strip()
		if not text or not item_id:
			continue
		clean.append(
			{
				"id": item_id,
				"text": text,
				"done": bool(row.get("done")),
				"added_by": cstr(row.get("added_by") or "") or None,
				"added_on": cstr(row.get("added_on") or "") or None,
				"done_by": cstr(row.get("done_by") or "") or None,
				"done_on": cstr(row.get("done_on") or "") or None,
			}
		)
	clean = _sort_checklist_items(clean)
	kv_set(LEAD_CHECKLIST_KV_SCOPE, lead_name, {"items": clean})
	return clean


def _merge_lead_checklists(survivor_name: str, donor_names: list[str]) -> None:
	"""Append donor checklist items onto the survivor (dedupe by id)."""
	if not survivor_name:
		return
	merged = _load_lead_checklist(survivor_name)
	seen = {cstr(i.get("id")) for i in merged}
	for donor in donor_names or []:
		for item in _load_lead_checklist(donor):
			iid = cstr(item.get("id"))
			if not iid or iid in seen:
				continue
			seen.add(iid)
			merged.append(item)
	_save_lead_checklist(survivor_name, merged)
	# Drop donor rows so archive doesn't leave orphan todos.
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get

	for donor in donor_names or []:
		docname, _ = kv_get(LEAD_CHECKLIST_KV_SCOPE, donor)
		if docname:
			frappe.delete_doc("Table Extra Data", docname, ignore_permissions=True)


@frappe.whitelist(allow_guest=True)
def add_lead_checklist_item(lead=None, text=None):
	"""Add an open checklist todo for a Lead (not a formal CRM note)."""
	lead_name, _doc = _require_lead_for_checklist(lead)
	text = cstr(text or "").strip()
	if not text:
		frappe.throw(_("Checklist text is required"), frappe.ValidationError)
	items = _load_lead_checklist(lead_name)
	item = {
		"id": secrets.token_hex(8),
		"text": text[:500],
		"done": False,
		"added_by": _acting_user(),
		"added_on": str(now_datetime()),
		"done_by": None,
		"done_on": None,
	}
	items.append(item)
	saved = _save_lead_checklist(lead_name, items)
	frappe.db.commit()
	return {"ok": True, "item": item, "checklist": saved}


@frappe.whitelist(allow_guest=True)
def set_lead_checklist_item(lead=None, item_id=None, done=None, text=None, delete=0):
	"""Toggle done / rename / delete a checklist item. Omitted fields leave as-is."""
	lead_name, _doc = _require_lead_for_checklist(lead)
	item_id = cstr(item_id or "").strip()
	if not item_id:
		frappe.throw(_("item_id is required"), frappe.ValidationError)
	items = _load_lead_checklist(lead_name)
	idx = next((i for i, row in enumerate(items) if row.get("id") == item_id), None)
	if idx is None:
		frappe.throw(_("Checklist item not found"), frappe.DoesNotExistError)

	if cint(delete):
		items.pop(idx)
		saved = _save_lead_checklist(lead_name, items)
		frappe.db.commit()
		return {"ok": True, "deleted": True, "checklist": saved}

	row = dict(items[idx])
	changed = False

	if text is not None:
		new_text = cstr(text or "").strip()
		if not new_text:
			frappe.throw(_("Checklist text is required"), frappe.ValidationError)
		row["text"] = new_text[:500]
		changed = True

	if done is not None:
		is_done = bool(cint(done)) if not isinstance(done, bool) else done
		row["done"] = is_done
		if is_done:
			row["done_by"] = _acting_user()
			row["done_on"] = str(now_datetime())
		else:
			row["done_by"] = None
			row["done_on"] = None
		changed = True

	if changed:
		items[idx] = row
	saved = _save_lead_checklist(lead_name, items)
	frappe.db.commit()
	return {"ok": True, "item": next((r for r in saved if r.get("id") == item_id), None), "checklist": saved}


@frappe.whitelist(allow_guest=True)
def move_lead(lead, to_stage, lost_reason=None, values=None, force=0):
	"""Move a Lead to a board stage. Optional `values` are applied first so
	drawer edits (phone/email/…) satisfy stage gates in the same request.

	When ``soft_stage_rules`` is on and requirements are missing, returns
	``{ok: false, needs_confirm: true, …}`` instead of throwing — caller may
	retry with ``force=1`` after an explicit confirm. Hard mode still throws.
	"""
	ensure_preventa_custom_fields()
	lead = (lead or "").strip() if isinstance(lead, str) else str(lead or "").strip()
	to_stage = (to_stage or "").strip() if isinstance(to_stage, str) else str(to_stage or "").strip()
	force = cint(force)
	if not lead:
		frappe.throw(_("Lead is required"))
	if not to_stage:
		frappe.throw(_("Stage is required"))
	if not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead {0} not found").format(lead), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)

	if isinstance(values, str):
		try:
			values = frappe.parse_json(values)
		except Exception:
			values = None
	# Cliente leads: stage moves stay live; field patches must use suggest_lead_change.
	if (
		isinstance(values, dict)
		and values
		and not (
			_lead_is_client(doc) and not frappe.flags.get("applying_creation_review_suggestion")
		)
	):
		_apply_lead_values(doc, values)

	settings = _load_preventa_settings()
	columns = _load_board_columns(doc.lead_owner or _acting_user())
	col = next((c for c in columns if c.get("key") == to_stage), {}) or {}
	stage_label = (col.get("label") or to_stage).strip() or to_stage

	reqs = (settings.get("stage_requirements") or {}).get(to_stage) or []
	missing = _missing_requirement_groups(doc, reqs)
	soft = bool(settings.get("soft_stage_rules", True))
	if missing and not force:
		msg = _("Agregá {1} antes de mover a “{0}”.").format(
			stage_label, _format_missing_groups(missing)
		)
		if soft:
			return {
				"ok": False,
				"needs_confirm": True,
				"soft": True,
				"to_stage": to_stage,
				"to_stage_label": stage_label,
				"missing": missing,
				"missing_labels": _format_missing_groups(missing),
				"message": msg,
			}
		frappe.throw(msg)
	if missing and force and not soft:
		frappe.throw(_("Cannot force stage move while soft stage rules are off"))

	if col.get("is_won"):
		existing_customer = frappe.db.get_value("Customer", {"lead_name": doc.name}, "name")
		require_sales_commit_for_customer(existing_customer)

	old_stage = doc.custom_preventa_stage
	doc.custom_preventa_stage = to_stage
	doc.custom_preventa_stage_since = now_datetime()
	if col.get("is_lost") and lost_reason:
		doc.custom_preventa_lost_reason = lost_reason
	doc.flags.ignore_permissions = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()

	try:
		_log_preventa_event(
			"stage_change",
			lead=doc.name,
			payload={
				"from": old_stage,
				"to": to_stage,
				"forced": bool(force and missing),
				"missing": missing if force and missing else None,
			},
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Preventa stage_change event failed")

	result = {"ok": True, "name": doc.name, "stage": to_stage, "forced": bool(force and missing)}

	if col.get("is_won") and settings.get("auto_convert_on_won"):
		try:
			result["converted"] = _do_convert_lead(doc.name)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Preventa auto-convert failed")

	if settings.get("create_opportunity_on_stage") == to_stage:
		try:
			result["opportunity"] = _create_opportunity_for_lead(doc.name)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Preventa auto-opportunity failed")

	return result


@frappe.whitelist(allow_guest=True)
@idempotent_request
def duplicate_lead(lead=None):
	"""Clone a Lead onto the same board (new name, same stage + mapped fields)."""
	lead = (lead or "").strip()
	if not lead:
		frappe.throw(_("Lead is required"))
	ensure_preventa_custom_fields()
	frappe.flags.ignore_permissions = True
	src = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(src.lead_owner)

	doc = frappe.new_doc("Lead")
	doc.lead_owner = _resolve_lead_owner(src.lead_owner)
	doc.custom_preventa_stage = src.custom_preventa_stage or _default_new_stage_key()
	doc.custom_preventa_stage_since = now_datetime()
	# Drop stale / deleted Lead Source links so clone insert does not 500.
	doc.source = _existing_link("Lead Source", src.source)
	doc.status = "Lead"
	for _fid, attr in LEAD_FIELD_MAP.items():
		doc.set(attr, src.get(attr))
	# Mark duplicate in name so sellers can tell them apart.
	base_name = (src.lead_name or src.company_name or src.name or "Lead").strip()
	doc.lead_name = f"{base_name} (copy)"
	# Lead.email_id must be unique (CRM Settings) — leave blank on the clone.
	doc.email_id = None
	doc.flags.ignore_permissions = True
	doc.insert(ignore_permissions=True)

	src_tags = tags_map_for_docs("Lead", [src.name]).get(src.name, [])
	if src_tags:
		set_tags_for_doc("Lead", doc.name, tags=src_tags, commit=False)

	frappe.db.commit()
	try:
		_log_preventa_event("duplicate", lead=doc.name, payload={"from": src.name})
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Preventa duplicate event failed")
	return {"ok": True, "name": doc.name, "from": src.name}


def _archive_lead_row(name: str) -> None:
	"""Force-hide a Lead from the Preventa board.

	Must use ``db.set_value`` — Lead.validate → StatusUpdater.set_status will
	overwrite ``Do Not Contact`` back to ``Converted`` whenever a Customer is
	linked (``has_customer``), so ``doc.save()`` cannot archive converted leads.
	"""
	name = cstr(name or "").strip()
	if not name or not frappe.db.exists("Lead", name):
		return
	frappe.db.set_value(
		"Lead",
		name,
		{"status": "Do Not Contact", "disabled": 1},
		update_modified=True,
	)


@frappe.whitelist(allow_guest=True)
def archive_leads(leads=None):
	"""Hide leads from the board by setting status to Do Not Contact."""
	if isinstance(leads, str):
		leads = frappe.parse_json(leads)
	leads = [str(x).strip() for x in (leads or []) if str(x).strip()]
	if not leads:
		frappe.throw(_("At least one lead is required"))
	archived = []
	for name in leads:
		if not frappe.db.exists("Lead", name):
			continue
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Lead", name)
		frappe.flags.ignore_permissions = False
		_require_owner_or_crm(doc.lead_owner)
		_archive_lead_row(name)
		archived.append(name)
	frappe.db.commit()
	return {"ok": True, "archived": archived}


@frappe.whitelist(allow_guest=True)
def unarchive_leads(leads=None):
	"""Restore archived leads (clear disabled + Do Not Contact → Open)."""
	if isinstance(leads, str):
		leads = frappe.parse_json(leads)
	leads = [str(x).strip() for x in (leads or []) if str(x).strip()]
	if not leads:
		frappe.throw(_("At least one lead is required"))
	restored = []
	for name in leads:
		if not frappe.db.exists("Lead", name):
			continue
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Lead", name)
		frappe.flags.ignore_permissions = False
		_require_owner_or_crm(doc.lead_owner)
		# db.set_value — same reason as archive (StatusUpdater can overwrite status).
		frappe.db.set_value(
			"Lead",
			name,
			{"status": "Open", "disabled": 0},
			update_modified=True,
		)
		restored.append(name)
	frappe.db.commit()
	return {"ok": True, "restored": restored}


def _norm_merge_value(v):
	if v is None:
		return ""
	if isinstance(v, (int, float)) and not isinstance(v, bool):
		return str(v)
	return str(v).strip()


def _build_merge_plan(lead_names: list):
	docs = []
	for name in lead_names:
		if not frappe.db.exists("Lead", name):
			continue
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Lead", name)
		frappe.flags.ignore_permissions = False
		_require_owner_or_crm(doc.lead_owner)
		docs.append(doc)
	if len(docs) < 2:
		frappe.throw(_("Select at least two leads to merge"))

	docs.sort(key=lambda d: get_datetime(d.modified) or now_datetime(), reverse=True)
	survivor = docs[0]
	donors = docs[1:]

	proposed = {}
	conflicts = []
	for fid, attr in LEAD_FIELD_MAP.items():
		entries = []
		for d in docs:
			raw = d.get(attr)
			norm = _norm_merge_value(raw)
			if norm == "":
				continue
			entries.append(
				{
					"lead": d.name,
					"value": norm,
					"modified": str(d.modified),
					"label": d.lead_name or d.company_name or d.name,
				}
			)
		if not entries:
			proposed[fid] = ""
			continue
		# Newest lead with a value wins by default (docs already newest-first).
		proposed[fid] = entries[0]["value"]
		unique = {e["value"] for e in entries}
		if len(unique) > 1:
			conflicts.append(
				{
					"field": fid,
					"label": fid,
					"values": entries,
					"proposed": proposed[fid],
					"will_overwrite": [
						{"lead": e["lead"], "value": e["value"]}
						for e in entries
						if e["value"] != proposed[fid]
					],
				}
			)

	# Pipeline stage labels from the survivor owner's board (or settings default).
	owner_user = cstr(survivor.lead_owner or _acting_user() or "").strip()
	cols = _load_board_columns(owner_user) if owner_user else []
	stage_label_by_key = {
		cstr(c.get("key")): cstr(c.get("label") or c.get("key") or "")
		for c in (cols or [])
		if c.get("key")
	}
	settings = _load_preventa_settings()
	default_stage = _default_new_stage_key(settings)

	leads_out = []
	for d in docs:
		stage_key = cstr(getattr(d, "custom_preventa_stage", None) or "").strip() or default_stage
		if cstr(getattr(d, "status", None) or "") == "Converted":
			won = _won_stage_key(owner_user, settings) if owner_user else None
			won_keys = {c.get("key") for c in (cols or []) if c.get("is_won")}
			if won and (not stage_key or (won_keys and stage_key not in won_keys)):
				stage_key = won
		leads_out.append(
			{
				"name": d.name,
				"lead_name": d.lead_name,
				"company_name": d.company_name,
				"modified": str(d.modified),
				"stage": stage_key,
				"stage_label": stage_label_by_key.get(stage_key) or stage_key,
			}
		)

	return {
		"survivor": survivor.name,
		"donors": [d.name for d in donors],
		"leads": leads_out,
		"proposed": proposed,
		"conflicts": conflicts,
		"_docs": docs,
		"_survivor_doc": survivor,
	}


@frappe.whitelist(allow_guest=True)
def preview_merge_leads(leads=None):
	if isinstance(leads, str):
		leads = frappe.parse_json(leads)
	leads = [str(x).strip() for x in (leads or []) if str(x).strip()]
	plan = _build_merge_plan(leads)
	return {
		"survivor": plan["survivor"],
		"donors": plan["donors"],
		"leads": plan["leads"],
		"proposed": plan["proposed"],
		"conflicts": plan["conflicts"],
	}


def _furthest_preventa_stage(owner_user: str, stage_keys: list[str]) -> str | None:
	"""Pick the rightmost board column among the given stage keys."""
	cols = _load_board_columns(owner_user) or []
	order = {cstr(c.get("key")): i for i, c in enumerate(cols) if c.get("key")}
	best = None
	best_i = -1
	for sk in stage_keys or []:
		key = cstr(sk or "").strip()
		if not key:
			continue
		i = order.get(key, -1)
		if i > best_i:
			best_i = i
			best = key
	return best


def _repoint_preventa_child_rows(survivor: str, donor_names: list[str]) -> None:
	"""Move consultas / events / seller links from donors onto the survivor."""
	if not survivor or not donor_names:
		return
	placeholders = ",".join(["%s"] * len(donor_names))
	params = tuple([survivor] + list(donor_names))
	if frappe.db.exists("DocType", "Preventa Lead Consulta"):
		frappe.db.sql(
			f"""
			UPDATE `tabPreventa Lead Consulta`
			SET lead = %s
			WHERE lead IN ({placeholders})
			""",
			params,
		)
	if frappe.db.exists("DocType", "Preventa Event"):
		frappe.db.sql(
			f"""
			UPDATE `tabPreventa Event`
			SET lead = %s
			WHERE lead IN ({placeholders})
			""",
			params,
		)
	if frappe.db.has_column("Seller Link", "lead"):
		frappe.db.sql(
			f"""
			UPDATE `tabSeller Link`
			SET lead = %s
			WHERE lead IN ({placeholders})
			""",
			params,
		)


def _merge_donor_customers_and_orders(survivor_lead: str, donor_names: list[str]) -> str | None:
	"""Bring donor Customers + their open Sales Orders under the survivor Lead.

	Returns the survivor Customer name (if any) after the merge.
	"""
	survivor_lead = cstr(survivor_lead or "").strip()
	if not survivor_lead:
		return None
	surv_cust = frappe.db.get_value("Customer", {"lead_name": survivor_lead}, "name")
	for donor in donor_names or []:
		donor = cstr(donor or "").strip()
		if not donor:
			continue
		donor_cust = frappe.db.get_value("Customer", {"lead_name": donor}, "name")
		if not donor_cust:
			continue
		if not surv_cust:
			frappe.db.set_value("Customer", donor_cust, "lead_name", survivor_lead, update_modified=False)
			surv_cust = donor_cust
			continue
		if donor_cust == surv_cust:
			continue
		cust_name = frappe.db.get_value("Customer", surv_cust, "customer_name")
		# Re-point open transactional docs from donor customer → survivor customer.
		for dt, link_field in (
			("Sales Order", "customer"),
			("Sales Invoice", "customer"),
			("Delivery Note", "customer"),
			("Quotation", "party_name"),
			("Opportunity", "party_name"),
		):
			if not frappe.db.exists("DocType", dt) or not frappe.db.has_column(dt, link_field):
				continue
			filters: dict = {link_field: donor_cust}
			if dt == "Quotation" and frappe.db.has_column(dt, "quotation_to"):
				filters["quotation_to"] = "Customer"
			if dt == "Opportunity" and frappe.db.has_column(dt, "opportunity_from"):
				filters["opportunity_from"] = "Customer"
			if frappe.db.has_column(dt, "docstatus"):
				filters["docstatus"] = ["<", 2]
			rows = frappe.get_all(dt, filters=filters, pluck="name", ignore_permissions=True)
			for name in rows or []:
				patch = {link_field: surv_cust}
				if frappe.db.has_column(dt, "customer_name") and cust_name:
					patch["customer_name"] = cust_name
				frappe.db.set_value(dt, name, patch, update_modified=False)
		# Detach / disable the donor Customer so it no longer owns a board card.
		frappe.db.set_value(
			"Customer",
			donor_cust,
			{"lead_name": "", "disabled": 1},
			update_modified=False,
		)
	return surv_cust


@frappe.whitelist(allow_guest=True)
def merge_leads(leads=None, resolutions=None, survivor=None):
	"""Merge duplicate leads into the newest (or explicit) survivor.

	Per-field default: value from the most recently modified lead that has it.
	`resolutions` overrides conflicted (or any) fields with the user's text.
	Donors are archived (Do Not Contact); notes/tags/consultas/orders/stage
	progress move onto the survivor.
	"""
	if isinstance(leads, str):
		leads = frappe.parse_json(leads) if leads.strip() else []
	if isinstance(resolutions, str):
		resolutions = frappe.parse_json(resolutions) if resolutions.strip() else {}
	leads = [str(x).strip() for x in (leads or []) if str(x).strip()]
	resolutions = resolutions if isinstance(resolutions, dict) else {}
	survivor_name = (survivor or "").strip() or None

	plan = _build_merge_plan(leads)
	docs = plan["_docs"]
	if survivor_name:
		picked = next((d for d in docs if d.name == survivor_name), None)
		if not picked:
			frappe.throw(_("Survivor lead not in selection"))
		survivor_doc = picked
		donors = [d for d in docs if d.name != survivor_name]
	else:
		survivor_doc = plan["_survivor_doc"]
		donors = [d for d in docs if d.name != survivor_doc.name]

	final_values = dict(plan["proposed"])
	for fid, val in resolutions.items():
		if fid in LEAD_FIELD_MAP:
			final_values[fid] = _norm_merge_value(val)

	for fid, attr in LEAD_FIELD_MAP.items():
		survivor_doc.set(attr, final_values.get(fid) or None)

	# Progress: keep the furthest board stage among survivor + donors.
	owner_user = cstr(survivor_doc.lead_owner or _acting_user() or "").strip()
	stage_keys = [cstr(getattr(d, "custom_preventa_stage", None) or "") for d in docs]
	furthest = _furthest_preventa_stage(owner_user, stage_keys) if owner_user else None
	if furthest and furthest != cstr(getattr(survivor_doc, "custom_preventa_stage", None) or ""):
		survivor_doc.custom_preventa_stage = furthest
		survivor_doc.custom_preventa_stage_since = now_datetime()

	# Merge tags (progress / label chips)
	all_names = [survivor_doc.name] + [d.name for d in donors]
	tags_map = tags_map_for_docs("Lead", all_names)
	merged_tags = []
	seen_tags = set()
	for n in all_names:
		for tag in tags_map.get(n, []):
			if tag not in seen_tags:
				seen_tags.add(tag)
				merged_tags.append(tag)

	# Move notes from donors
	for donor in donors:
		for row in donor.get("notes") or []:
			note = (row.get("note") or "").strip()
			if not note:
				continue
			survivor_doc.append(
				"notes",
				{
					"note": note,
					"added_by": row.get("added_by") or _acting_user(),
					"added_on": row.get("added_on") or now_datetime(),
				},
			)

	# Merge checklist todos (KV) onto survivor
	_merge_lead_checklists(survivor_doc.name, [d.name for d in donors])

	survivor_doc.flags.ignore_permissions = True
	survivor_doc.save(ignore_permissions=True)
	if merged_tags:
		set_tags_for_doc("Lead", survivor_doc.name, tags=merged_tags, commit=False)

	donor_names = [d.name for d in donors]
	_repoint_preventa_child_rows(survivor_doc.name, donor_names)
	_merge_donor_customers_and_orders(survivor_doc.name, donor_names)

	# Archive donors without going through Lead.validate / set_status
	# (Converted + Customer would otherwise snap status back to Converted).
	for name in donor_names:
		_archive_lead_row(name)

	frappe.db.commit()
	try:
		_log_preventa_event(
			"merge",
			lead=survivor_doc.name,
			payload={
				"donors": donor_names,
				"resolutions": list(resolutions.keys()),
				"stage": furthest,
				"tags": merged_tags,
			},
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Preventa merge event failed")

	return {
		"ok": True,
		"survivor": survivor_doc.name,
		"archived": donor_names,
		"conflicts_resolved": len(resolutions),
		"stage": furthest or cstr(getattr(survivor_doc, "custom_preventa_stage", None) or "") or None,
		"tags": merged_tags,
	}


@frappe.whitelist(allow_guest=True)
def get_or_create_lead_seller_link(lead=None, owner_user=None, label=None):
	"""Seller+prospect share link for targeted discounts / attribution."""
	lead = (lead or "").strip()
	if not lead:
		frappe.throw(_("Lead is required"))
	if not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead not found"), frappe.DoesNotExistError)

	frappe.flags.ignore_permissions = True
	lead_doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(lead_doc.lead_owner)

	owner_user = (owner_user or lead_doc.lead_owner or _acting_user() or "").strip()
	_require_self_or_crm(owner_user)
	_ensure_seller_link_lead_field()

	existing = frappe.get_all(
		"Seller Link",
		filters={"owner_user": owner_user, "lead": lead, "active": 1},
		fields=["slug", "label", "lead"],
		order_by="creation desc",
		limit_page_length=1,
		ignore_permissions=True,
	)
	if existing:
		row = existing[0]
		return {
			"slug": row.slug,
			"label": row.label,
			"lead": lead,
			"path": f"/s/{row.slug}",
		}

	slug = _new_seller_slug()
	for _attempt in range(5):
		if not frappe.db.exists("Seller Link", slug):
			break
		slug = _new_seller_slug()

	prospect_label = label or lead_doc.lead_name or lead_doc.company_name or lead
	doc = frappe.get_doc(
		{
			"doctype": "Seller Link",
			"slug": slug,
			"owner_user": owner_user,
			"lead": lead,
			"label": prospect_label,
			"created_by_user": _acting_user(),
			"active": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return {"slug": doc.slug, "label": doc.label, "lead": lead, "path": f"/s/{doc.slug}"}


def _ensure_seller_link_lead_field():
	"""Optional Link(Lead) on Seller Link for prospect-specific share URLs."""
	if frappe.db.has_column("Seller Link", "lead"):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Seller Link": [
				{
					"fieldname": "lead",
					"fieldtype": "Link",
					"label": "Lead",
					"options": "Lead",
					"insert_after": "owner_user",
					"in_standard_filter": 1,
				}
			]
		},
		ignore_validate=True,
	)
	frappe.clear_cache(doctype="Seller Link")


def _create_opportunity_for_lead(lead: str):
	from erpnext.crm.doctype.lead.lead import make_opportunity

	if frappe.db.exists("Opportunity", {"party_name": lead, "status": ["!=", "Lost"]}):
		return None
	opp = make_opportunity(lead)
	opp.flags.ignore_permissions = True
	opp.insert(ignore_permissions=True)
	frappe.db.commit()
	return opp.name


# ---------------------------------------------------------------------------
# Conversion to Customer (reuses core Lead helpers)
# ---------------------------------------------------------------------------


def _do_convert_lead(
	lead: str,
	customer_group=None,
	customer_type=None,
	tax_id=None,
	create_contact=True,
	create_address=True,
) -> dict:
	from erpnext.crm.doctype.lead.lead import _make_customer

	frappe.flags.ignore_permissions = True
	lead_doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False

	# Idempotent: Customer.after_insert already sets Lead.status=Converted via db.set_value.
	existing = frappe.db.get_value("Customer", {"lead_name": lead}, "name")
	if existing:
		updates = {}
		if lead_doc.status != "Converted":
			updates["status"] = "Converted"
		won_stage = _won_stage_key(lead_doc.lead_owner)
		if frappe.db.get_value("Lead", lead, "custom_preventa_stage") != won_stage:
			updates["custom_preventa_stage"] = won_stage
			updates["custom_preventa_stage_since"] = now_datetime()
		if updates:
			frappe.db.set_value("Lead", lead, updates, update_modified=False)
			frappe.db.commit()
		return {"customer": existing, "contact": None, "address": None, "already_converted": True}

	settings = _load_preventa_settings()
	provided = {"customer_type": customer_type, "tax_id": tax_id, "customer_group": customer_group}
	missing = []
	for fid in settings.get("conversion_checklist") or []:
		if fid in provided:
			if not provided[fid]:
				missing.append(fid)
			continue
		if not getattr(lead_doc, LEAD_FIELD_MAP.get(fid, fid), None):
			missing.append(fid)
	if missing:
		frappe.throw(
			_("Faltan campos para convertir: {0}").format(
				", ".join(_field_label(f) for f in missing)
			)
		)

	target = _make_customer(lead, ignore_permissions=True)
	if customer_type:
		target.customer_type = customer_type
	if customer_group:
		target.customer_group = customer_group
	# Customer is named by customer_name: an existing (different) customer with
	# the same name must not block the conversion — suffix it like ERPNext does.
	if target.customer_name and frappe.db.exists("Customer", target.customer_name):
		from frappe.model.naming import append_number_if_name_exists

		target.name = append_number_if_name_exists("Customer", target.customer_name)
		target.flags.name_set = True
	target.flags.ignore_permissions = True
	target.insert(ignore_permissions=True)

	if tax_id and frappe.db.has_column("Customer", "tax_id"):
		frappe.db.set_value("Customer", target.name, "tax_id", tax_id, update_modified=False)

	contact_name = None
	if create_contact:
		try:
			contact = lead_doc.create_contact()
			contact_name = contact.name if contact else None
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Preventa contact creation failed for {lead}")

	address_name = None
	if create_address and lead_doc.custom_address_line1 and lead_doc.city and lead_doc.country:
		try:
			address = frappe.get_doc(
				{
					"doctype": "Address",
					"address_title": target.customer_name,
					"address_type": "Billing",
					"address_line1": lead_doc.custom_address_line1,
					"city": lead_doc.city,
					"state": lead_doc.state,
					"country": lead_doc.country,
					"pincode": lead_doc.custom_pincode,
					"links": [{"link_doctype": "Customer", "link_name": target.name}],
				}
			)
			address.insert(ignore_permissions=True)
			address_name = address.name
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Preventa address creation failed for {lead}")

	# Do NOT lead_doc.save() here: Customer.update_lead_status already db.set_value'd
	# status=Converted, which bumps Lead.modified and triggers TimestampMismatchError.
	won_stage = _won_stage_key(lead_doc.lead_owner)
	updates = {}
	if frappe.db.get_value("Lead", lead, "status") != "Converted":
		updates["status"] = "Converted"
	# Keep the card on the Preventa board under Cliente (is_won column).
	if frappe.db.get_value("Lead", lead, "custom_preventa_stage") != won_stage:
		updates["custom_preventa_stage"] = won_stage
		updates["custom_preventa_stage_since"] = now_datetime()
	if updates:
		frappe.db.set_value("Lead", lead, updates, update_modified=False)
	frappe.db.commit()

	return {"customer": target.name, "contact": contact_name, "address": address_name}


@frappe.whitelist(allow_guest=True)
@idempotent_request
def convert_lead_to_customer(
	lead, customer_group=None, customer_type=None, tax_id=None, create_contact=1, create_address=1
):
	lead = ("" if lead is None else str(lead)).strip()
	if not lead:
		frappe.throw(_("Lead is required"))
	frappe.flags.ignore_permissions = True
	lead_owner = frappe.db.get_value("Lead", lead, "lead_owner")
	frappe.flags.ignore_permissions = False
	if lead_owner is None:
		frappe.throw(_("Lead {0} not found").format(lead), frappe.DoesNotExistError)
	_require_owner_or_crm(lead_owner)

	# Sales commit scope: assigned-only users may convert only their clients
	# (or new leads without a Customer yet).
	existing_customer = frappe.db.get_value("Customer", {"lead_name": lead}, "name")
	require_sales_commit_for_customer(existing_customer)

	result = _do_convert_lead(
		lead,
		customer_group=customer_group,
		customer_type=customer_type,
		tax_id=tax_id,
		create_contact=cint(create_contact),
		create_address=cint(create_address),
	)
	# Ensure converting salesman stays on the Customer salesmen list.
	try:
		cust = (result or {}).get("customer") or (result or {}).get("name")
		uid = (_acting_username() or "").strip()
		if cust and uid:
			users = customer_salesmen(cust)
			if uid not in users:
				users.append(uid)
				_set_customer_salesmen_users(cust, users)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Preventa assign salesman on convert failed")
	result["ok"] = True
	return result


# ---------------------------------------------------------------------------
# Seller Link (share-link attribution)
# ---------------------------------------------------------------------------


def _new_seller_slug() -> str:
	return f"SL-{secrets.token_urlsafe(10)}"


@frappe.whitelist(allow_guest=True)
def get_or_create_seller_link(owner_user=None, label=None):
	owner_user = (owner_user or _acting_user() or "").strip()
	_require_self_or_crm(owner_user)

	existing = frappe.get_all(
		"Seller Link",
		filters={"owner_user": owner_user, "active": 1},
		fields=["slug", "label", "company"],
		order_by="creation desc",
		limit_page_length=1,
		ignore_permissions=True,
	)
	if existing:
		row = existing[0]
		return {"slug": row.slug, "label": row.label, "path": f"/s/{row.slug}"}

	slug = _new_seller_slug()
	for _attempt in range(5):
		if not frappe.db.exists("Seller Link", slug):
			break
		slug = _new_seller_slug()

	doc = frappe.get_doc(
		{
			"doctype": "Seller Link",
			"slug": slug,
			"owner_user": owner_user,
			"label": label or "",
			"created_by_user": _acting_user(),
			"active": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return {"slug": doc.slug, "label": doc.label, "path": f"/s/{doc.slug}"}


@frappe.whitelist(allow_guest=True)
def list_seller_links(owner_user=None):
	owner_user = (owner_user or "").strip()
	if owner_user:
		_require_self_or_crm(owner_user)
	else:
		_require_app_permission("tables.crm")
	filters = {"owner_user": owner_user} if owner_user else {}
	rows = frappe.get_all(
		"Seller Link",
		filters=filters,
		fields=["name", "slug", "owner_user", "label", "active", "last_used_on", "open_count"],
		order_by="creation desc",
		ignore_permissions=True,
	)
	return {"links": rows}


@frappe.whitelist(allow_guest=True)
def revoke_seller_link(slug):
	owner_user = frappe.db.get_value("Seller Link", slug, "owner_user")
	if not owner_user:
		frappe.throw(_("Seller link not found"), frappe.DoesNotExistError)
	_require_self_or_crm(owner_user)
	frappe.db.set_value("Seller Link", slug, "active", 0)
	frappe.db.commit()
	return {"ok": True}


@frappe.whitelist(allow_guest=True)
def rotate_seller_link(slug):
	owner_user = frappe.db.get_value("Seller Link", slug, "owner_user")
	if not owner_user:
		frappe.throw(_("Seller link not found"), frappe.DoesNotExistError)
	_require_self_or_crm(owner_user)
	label = frappe.db.get_value("Seller Link", slug, "label")
	frappe.db.set_value("Seller Link", slug, "active", 0)
	frappe.db.commit()
	return get_or_create_seller_link(owner_user=owner_user, label=label)


@frappe.whitelist(allow_guest=True)
def resolve_seller_link(slug):
	"""Public resolve for /s/{slug}. Never throws — a bad/expired slug just
	returns {ok: false} so the guest can still be redirected to the catalog."""
	try:
		fields = ["owner_user", "company", "active", "open_count"]
		if frappe.db.has_column("Seller Link", "lead"):
			fields.append("lead")
		row = frappe.db.get_value("Seller Link", slug, fields, as_dict=True)
		if not row or not cint(row.active):
			return {"ok": False}
		frappe.db.set_value("Seller Link", slug, "last_used_on", now_datetime(), update_modified=False)
		frappe.db.set_value("Seller Link", slug, "open_count", cint(row.open_count) + 1, update_modified=False)
		frappe.db.commit()
		try:
			_log_preventa_event(
				"link_open",
				lead=getattr(row, "lead", None),
				seller_link=slug,
				company=row.company,
			)
		except Exception:
			pass
		return {
			"ok": True,
			"owner_user": row.owner_user,
			"company": row.company,
			"lead": getattr(row, "lead", None),
		}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "resolve_seller_link failed")
		return {"ok": False}


# ---------------------------------------------------------------------------
# Best-effort metrics
# ---------------------------------------------------------------------------


def _log_preventa_event(event_type, lead=None, seller_link=None, visitor_key=None, payload=None, company=None):
	frappe.get_doc(
		{
			"doctype": "Preventa Event",
			"event_type": event_type,
			"lead": lead,
			"seller_link": seller_link,
			"visitor_key": visitor_key,
			"company": company,
			"created_on": now_datetime(),
			"payload_json": frappe.as_json(payload) if payload is not None else None,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()


@frappe.whitelist(allow_guest=True)
def track_preventa_event(event_type, lead=None, seller_link=None, visitor_key=None, payload=None, company=None):
	try:
		if isinstance(payload, str):
			payload = frappe.parse_json(payload)
		_log_preventa_event(
			event_type, lead=lead, seller_link=seller_link, visitor_key=visitor_key, payload=payload, company=company
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "track_preventa_event failed")
	return {"ok": True}


# ---------------------------------------------------------------------------
# CRM admin (Tablas > CRM > Pre-venta tab)
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True)
def list_leads_admin(
	filters=None, start=0, page_length=50, include_archived=0, only_archived=0
):
	"""Admin CRM lead list — same card shape as get_my_board (incl. nested `fields`).

	Archive policy (pickers / board must stay on the default):
	- default: hide archived (``Do Not Contact`` / ``disabled=1``)
	- ``include_archived=1``: active + archived
	- ``only_archived=1``: archived only (CRM "Solo archivados")
	"""
	_require_app_permission("tables.crm")
	ensure_preventa_custom_fields()
	try:
		from erpnext.erpnext_integrations.ecommerce_api.client_access_api import (
			ensure_client_access_custom_fields,
		)

		ensure_client_access_custom_fields()
	except Exception:
		pass
	if isinstance(filters, str):
		filters = frappe.parse_json(filters)
	filters = filters if isinstance(filters, dict) else {}

	query_filters = {}
	if filters.get("stage"):
		query_filters["custom_preventa_stage"] = filters["stage"]
	if filters.get("owner"):
		query_filters["lead_owner"] = filters["owner"]

	want_only = cint(only_archived) or cint(filters.get("only_archived") or 0)
	want_include = cint(include_archived) or cint(filters.get("include_archived") or 0)
	if want_only:
		# Prefer disabled=1; also catch legacy DNC without disabled flag via or_filters below.
		query_filters["disabled"] = 1
	elif not want_include:
		query_filters["disabled"] = 0
		query_filters["status"] = ["!=", "Do Not Contact"]

	or_filters = None
	search = (filters.get("search") or "").strip()
	if search:
		or_filters = [
			["lead_name", "like", f"%{search}%"],
			["company_name", "like", f"%{search}%"],
			["mobile_no", "like", f"%{search}%"],
			["email_id", "like", f"%{search}%"],
		]

	settings = _load_preventa_settings()
	layout = settings.get("field_layout") or {}

	lead_fields = [
		"name", "lead_name", "company_name", "lead_owner", "status",
		"custom_preventa_stage", "custom_preventa_stage_since",
		"mobile_no", "whatsapp_no", "phone", "email_id",
		"city", "state", "country", "custom_address_line1", "custom_pincode",
		"modified", "disabled",
	]
	if frappe.db.has_column("Lead", "custom_client_access_pin"):
		lead_fields.extend(["custom_client_access_pin", "custom_client_phone_e164"])

	rows = frappe.get_all(
		"Lead",
		filters=query_filters,
		or_filters=or_filters,
		fields=lead_fields,
		order_by="modified desc",
		start=cint(start),
		page_length=cint(page_length),
		ignore_permissions=True,
	)
	names = [r.name for r in rows]
	tags_map = tags_map_for_docs("Lead", names) if names else {}
	consulta_by_lead = _consulta_aggregate(names)

	leads_out = []
	for r in rows:
		fields_out = {}
		for fid, vis in layout.items():
			if vis == "omit":
				continue
			attr = LEAD_FIELD_MAP.get(fid)
			if not attr:
				continue
			fields_out[fid] = r.get(attr)
		agg = consulta_by_lead.get(r.name, {"cnt": 0, "last_linked": None})
		last_activity = _as_dt(r.modified)
		linked = _as_dt(agg.get("last_linked"))
		if linked and (not last_activity or linked > last_activity):
			last_activity = linked
		leads_out.append(
			{
				"name": r.name,
				"lead_name": r.lead_name,
				"company_name": r.company_name,
				"lead_owner": r.lead_owner,
				"status": r.status,
				"disabled": cint(r.get("disabled") or 0),
				"stage": r.custom_preventa_stage or _default_new_stage_key(settings),
				"stage_since": r.custom_preventa_stage_since,
				"fields": fields_out,
				"tags": tags_map.get(r.name, []),
				"consulta_count": agg["cnt"],
				"last_activity": last_activity,
				"unread": False,
				"client_access_pin": r.get("custom_client_access_pin"),
				"client_phone_e164": r.get("custom_client_phone_e164"),
			}
		)

	return {"leads": leads_out, "start": cint(start), "page_length": cint(page_length)}


@frappe.whitelist(allow_guest=True)
def get_lead_timeline(lead):
	"""Shared payload for both the Kanban drawer and the CRM leads tab, so
	the two surfaces can't drift."""
	lead = cstr(lead or "").strip()
	if not lead or lead.lower() in ("null", "undefined"):
		frappe.throw(_("Lead is required"))
	if not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead {0} not found").format(lead), frappe.DoesNotExistError)
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc("Lead", lead)
	frappe.flags.ignore_permissions = False
	_require_owner_or_crm(doc.lead_owner)

	settings = _load_preventa_settings()
	layout = settings.get("field_layout") or {}
	fields_out = {}
	for fid, vis in layout.items():
		if vis == "omit":
			continue
		attr = LEAD_FIELD_MAP.get(fid)
		if not attr:
			continue
		fields_out[fid] = doc.get(attr)

	notes = [{"note": n.note, "added_by": n.added_by, "added_on": n.added_on} for n in (doc.notes or [])]
	checklist = _load_lead_checklist(doc.name)

	customer = frappe.db.get_value("Customer", {"lead_name": lead}, "name")
	# Órdenes pendientes: Consulta / Orden / Preparado(armado) / Delivery — not Completado/Archivado.
	viewer = cstr(_acting_user() or doc.lead_owner or "").strip()
	consultas = _pending_orders_for_lead(lead, customer, owner_user=viewer)

	events = frappe.get_all(
		"Preventa Event",
		filters={"lead": lead},
		fields=["event_type", "created_on", "payload_json"],
		order_by="created_on desc",
		limit_page_length=50,
		ignore_permissions=True,
	)

	missing_by_stage = {}
	for stage_key, groups in (settings.get("stage_requirements") or {}).items():
		m = _missing_requirement_groups(doc, groups)
		if m:
			missing_by_stage[stage_key] = m

	return {
		"lead": {
			"name": doc.name,
			"lead_name": doc.lead_name,
			"company_name": doc.company_name,
			"lead_owner": doc.lead_owner,
			"status": doc.status,
			"stage": doc.custom_preventa_stage,
			"stage_since": doc.custom_preventa_stage_since,
			"customer": customer,
			"client_access_pin": getattr(doc, "custom_client_access_pin", None),
			"client_phone_e164": getattr(doc, "custom_client_phone_e164", None),
			"fields": fields_out,
		},
		"field_layout": layout,
		"notes": notes,
		"checklist": checklist,
		"consultas": consultas,
		"events": events,
		"tags": tags_map_for_docs("Lead", [lead]).get(lead, []),
		"missing_by_stage": missing_by_stage,
	}


def _pending_orders_for_lead(lead: str, customer: str | None = None, owner_user: str | None = None) -> list:
	"""Guest preorders still in flight (not Completado / Archivado).

	Sources: Preventa Lead Consulta links + Customer-linked SOs when converted.
	Each row includes ``attention.hot`` for unseen new links / approved suggestions.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import _display_status_from_row

	lead = cstr(lead or "").strip()
	owner_user = cstr(owner_user or _acting_user() or "").strip()
	so_meta: dict = {}  # name -> {source, linked_on}

	if lead and frappe.db.exists("DocType", "Preventa Lead Consulta"):
		for row in frappe.get_all(
			"Preventa Lead Consulta",
			filters={"lead": lead},
			fields=["sales_order", "source", "linked_on"],
			order_by="linked_on desc",
			ignore_permissions=True,
		) or []:
			name = cstr(row.sales_order or "").strip()
			if name and name not in so_meta:
				so_meta[name] = {
					"source": row.source,
					"linked_on": row.linked_on,
				}

	customer = cstr(customer or "").strip()
	if customer:
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			GUEST_PREORDER_REMARKS_TAG,
			_guest_preorder_tag_fieldname,
			_is_bucket_customer,
		)

		# Walk-in buckets (Consumidor Final, …) share thousands of SOs — never
		# scan them by customer; only Preventa Lead Consulta links apply.
		# Some sites have no Sales Order.remarks column — tags live on terms.
		tag_fn = _guest_preorder_tag_fieldname()
		if tag_fn and not _is_bucket_customer(customer):
			tag = GUEST_PREORDER_REMARKS_TAG
			rows = frappe.get_all(
				"Sales Order",
				filters={
					"customer": customer,
					"docstatus": ["<", 2],
					tag_fn: ["like", f"%{tag}%"],
				},
				fields=["name", "creation", "modified"],
				order_by="modified desc",
				limit_page_length=80,
				ignore_permissions=True,
			) or []
			for row in rows:
				name = cstr(row.name or "").strip()
				if not name or name in so_meta:
					continue
				so_meta[name] = {
					"source": "customer",
					"linked_on": row.modified or row.creation,
				}

	if not so_meta:
		return []

	so_names = list(so_meta.keys())
	so_rows = frappe.get_all(
		"Sales Order",
		filters={"name": ["in", so_names]},
		fields=["name", "docstatus", "status", "grand_total", "advance_paid", "modified", "creation"],
		ignore_permissions=True,
	)
	seen_map = _get_order_attention_seen_map(owner_user) if owner_user else {}
	approved_at = _approved_order_outcomes_for_actor(owner_user, so_names)

	items_by_parent: dict[str, list] = {}
	for it in frappe.get_all(
		"Sales Order Item",
		filters={"parent": ["in", so_names]},
		fields=["parent", "item_code", "item_name", "qty", "rate"],
		ignore_permissions=True,
	) or []:
		items_by_parent.setdefault(cstr(it.parent), []).append(
			{
				"item_code": it.item_code,
				"item_name": it.item_name,
				"qty": it.qty,
				"rate": it.rate,
			}
		)

	pending = []
	for row in so_rows or []:
		disp = _display_status_from_row(
			row.docstatus, row.status, row.grand_total, row.advance_paid
		)
		disp_s = cstr(disp or "")
		if disp_s.startswith("Completado") or disp_s == "Archivado":
			continue
		meta = so_meta.get(row.name) or {}
		items = items_by_parent.get(cstr(row.name), [])
		# Hot signals: new link / never opened, or admin approved a suggestion.
		# Do not use SO.modified (seller's own edits would re-yellow the tile).
		events = []
		linked = _as_dt(meta.get("linked_on")) or _as_dt(row.creation)
		if linked:
			events.append((linked, "order_new"))
		appr = approved_at.get(row.name)
		if appr:
			events.append((appr, "suggestion_approved"))
		seen = seen_map.get(row.name)
		reasons = []
		for dt, reason in events:
			if not seen or dt > seen:
				if reason not in reasons:
					reasons.append(reason)
		pending.append(
			{
				"sales_order": row.name,
				"source": meta.get("source"),
				"linked_on": meta.get("linked_on") or row.modified,
				"display_status": disp_s,
				"items": items,
				"attention": {"hot": bool(reasons), "reasons": reasons},
			}
		)

	# Hot first, then newest linked_on.
	pending.sort(
		key=lambda r: (
			0 if (r.get("attention") or {}).get("hot") else 1,
			cstr(r.get("linked_on") or ""),
		),
	)
	# Secondary: among same hot flag, newest linked_on first (reverse date within groups).
	hot = [r for r in pending if (r.get("attention") or {}).get("hot")]
	cold = [r for r in pending if not (r.get("attention") or {}).get("hot")]
	hot.sort(key=lambda r: cstr(r.get("linked_on") or ""), reverse=True)
	cold.sort(key=lambda r: cstr(r.get("linked_on") or ""), reverse=True)
	return hot + cold


@frappe.whitelist(allow_guest=True)
def list_ventas_sellers():
	"""Users belonging to an Employee Group that grants ops.preventa — used
	to optionally source the catalog-consulta salesperson picker from real
	staff instead of the localStorage list (Phase C, additive/opt-in)."""
	_require_any_permission(["ops.preventa", "tables.crm"])
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _load_perm_store

	store = _load_perm_store()
	group_names = [g for g, perms in store.items() if "ops.preventa" in (perms or [])]
	if not group_names:
		return {"sellers": []}

	member_rows = frappe.get_all(
		"Employee Group Table",
		filters={"parent": ["in", group_names]},
		fields=["employee"],
		ignore_permissions=True,
	)
	emp_names = list({r.employee for r in member_rows if r.employee})
	if not emp_names:
		return {"sellers": []}

	emps = frappe.get_all(
		"Employee",
		filters={"name": ["in", emp_names], "status": "Active"},
		fields=["user_id", "employee_name", "cell_number"],
		ignore_permissions=True,
	)
	sellers = [
		{"id": e.user_id, "name": e.employee_name, "phone": e.cell_number} for e in emps if e.user_id
	]
	return {"sellers": sellers}


# ---------------------------------------------------------------------------
# Bridge: guest catalog consulta -> Lead (called from api.create_guest_preorder)
# ---------------------------------------------------------------------------


def _normalize_phone(value) -> str | None:
	digits = re.sub(r"\D", "", str(value or ""))
	return digits or None


def _normalize_email(value) -> str | None:
	value = str(value or "").strip().lower()
	return value or None


def ensure_organic_cliente_for_seller(customer, owner_user, *, commit: bool = True):
	"""Mirror an assigned/Orden Customer onto the seller's Preventa CLIENTE column.

	Creates or updates a Converted Lead owned by ``owner_user``, stamps the
	protected ``organicos`` tag (metrics / commissions), and links
	``Customer.lead_name`` when free. Best-effort — never raises to callers.
	"""
	try:
		customer = cstr(customer or "").strip()
		owner_user = cstr(owner_user or "").strip()
		if not customer or not owner_user or owner_user in ("Guest", "Administrator"):
			return None
		if not frappe.db.exists("Customer", customer):
			return None

		ensure_preventa_custom_fields()
		cust = frappe.db.get_value(
			"Customer",
			customer,
			["name", "customer_name", "lead_name", "mobile_no", "email_id"],
			as_dict=True,
		)
		if not cust:
			return None

		label = cstr(cust.customer_name or customer).strip() or customer
		won = _won_stage_key(owner_user)
		lead_name = None

		# Prefer Customer's linked Lead when unowned or already this seller's.
		linked = cstr(cust.lead_name or "").strip()
		if linked and frappe.db.exists("Lead", linked):
			lo = cstr(frappe.db.get_value("Lead", linked, "lead_owner") or "").strip()
			disabled = cint(frappe.db.get_value("Lead", linked, "disabled") or 0)
			status = cstr(frappe.db.get_value("Lead", linked, "status") or "")
			if not disabled and status != "Do Not Contact" and (not lo or lo == owner_user):
				lead_name = linked

		# Else reuse a board Lead this seller already has for the same name.
		if not lead_name:
			found = frappe.get_all(
				"Lead",
				filters={
					"lead_owner": owner_user,
					"disabled": 0,
					"status": ["!=", "Do Not Contact"],
				},
				or_filters=[
					["lead_name", "=", label],
					["company_name", "=", label],
					["company_name", "=", customer],
				],
				fields=["name"],
				order_by="modified desc",
				limit_page_length=1,
				ignore_permissions=True,
			)
			if found:
				lead_name = found[0].name

		if lead_name:
			frappe.db.set_value(
				"Lead",
				lead_name,
				{
					"status": "Converted",
					"lead_owner": owner_user,
					"custom_preventa_stage": won,
					"custom_preventa_stage_since": now_datetime(),
				},
				update_modified=False,
			)
		else:
			lead_doc = frappe.new_doc("Lead")
			lead_doc.lead_name = label
			lead_doc.company_name = label
			lead_doc.lead_owner = owner_user
			lead_doc.source = _ensure_lead_source_catalog()
			lead_doc.custom_preventa_stage = won
			lead_doc.custom_preventa_stage_since = now_datetime()
			if cust.mobile_no:
				lead_doc.mobile_no = cust.mobile_no
			if cust.email_id:
				lead_doc.email_id = cust.email_id
			lead_doc.flags.ignore_permissions = True
			lead_doc.insert(ignore_permissions=True)
			lead_name = lead_doc.name
			frappe.db.set_value(
				"Lead",
				lead_name,
				{
					"status": "Converted",
					"custom_preventa_stage": won,
					"custom_preventa_stage_since": now_datetime(),
				},
				update_modified=False,
			)

		# Link Customer → Lead when free so board cards show the Customer id.
		if not linked:
			frappe.db.set_value("Customer", customer, "lead_name", lead_name, update_modified=False)

		add_tags_for_doc("Lead", lead_name, tags=[TAG_ORGANICO], commit=False)
		add_tags_for_doc("Customer", customer, tags=[TAG_ORGANICO], commit=False)
		if commit:
			frappe.db.commit()
		return {"ok": True, "lead": lead_name, "customer": customer, "owner": owner_user, "tag": TAG_ORGANICO}
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"ensure_organic_cliente_for_seller {customer} {owner_user}",
		)
		return None


def sync_lead_from_guest_preorder(so_name, guest_name=None, guest_phone=None, guest_email=None, seller_ref_user=None):
	"""Best-effort: create or update a Lead from a guest catalog consulta and
	link the consulta's Sales Order to it. Never raises — the caller
	(create_guest_preorder) must succeed regardless of what happens here, and
	this function additionally guards itself since Lead.validate() can throw
	on a duplicate/malformed email (frappe.DuplicateEntryError)."""
	try:
		ensure_preventa_custom_fields()
		phone_digits = _normalize_phone(guest_phone)
		email_n = _normalize_email(guest_email)

		match_or_filters = []
		if phone_digits and len(phone_digits) >= 6:
			tail = phone_digits[-8:]
			for fieldname in ("mobile_no", "whatsapp_no", "phone"):
				match_or_filters.append([fieldname, "like", f"%{tail}"])

		lead_name = None
		found = None
		if match_or_filters:
			found = frappe.get_all(
				"Lead",
				filters={"status": ["not in", ["Converted", "Do Not Contact"]]},
				or_filters=match_or_filters,
				fields=["name"],
				order_by="modified desc",
				limit_page_length=1,
				ignore_permissions=True,
			)
		# Email is a unique identifier (case-insensitive). Prefer an open lead,
		# then a Converted one — attach the consulta instead of spawning a duplicate.
		if not found and email_n:
			found = frappe.db.sql(
				"""
				SELECT name FROM `tabLead`
				WHERE IFNULL(status, '') NOT IN ('Do Not Contact')
				  AND email_id IS NOT NULL AND TRIM(email_id) != ''
				  AND LOWER(TRIM(email_id)) = %s
				ORDER BY
					CASE WHEN status = 'Converted' THEN 1 ELSE 0 END ASC,
					modified DESC
				LIMIT 1
				""",
				(email_n,),
				as_dict=True,
			)
		if found:
			lead_name = found[0].name

		if lead_name:
			frappe.flags.ignore_permissions = True
			lead_doc = frappe.get_doc("Lead", lead_name)
			frappe.flags.ignore_permissions = False
			changed = False
			if guest_name and not lead_doc.lead_name:
				lead_doc.lead_name = guest_name
				changed = True
			if guest_phone and not lead_doc.mobile_no:
				lead_doc.mobile_no = guest_phone
				changed = True
			if guest_phone and not lead_doc.whatsapp_no:
				lead_doc.whatsapp_no = guest_phone
				changed = True
			if guest_email and not lead_doc.email_id:
				lead_doc.email_id = guest_email
				changed = True
			if seller_ref_user and not lead_doc.lead_owner:
				lead_doc.lead_owner = seller_ref_user
				changed = True
			if changed:
				lead_doc.flags.ignore_permissions = True
				lead_doc.save(ignore_permissions=True)
		else:
			lead_doc = frappe.new_doc("Lead")
			lead_doc.lead_name = guest_name or guest_phone or f"Consulta {so_name}"
			if guest_phone:
				lead_doc.mobile_no = guest_phone
				lead_doc.whatsapp_no = guest_phone
			if guest_email:
				lead_doc.email_id = guest_email
			if seller_ref_user:
				lead_doc.lead_owner = seller_ref_user
			lead_doc.source = _ensure_lead_source_catalog()
			lead_doc.custom_preventa_stage = _default_new_stage_key()
			lead_doc.custom_preventa_stage_since = now_datetime()
			lead_doc.flags.ignore_permissions = True
			lead_doc.insert(ignore_permissions=True)
			lead_name = lead_doc.name

		if not frappe.db.exists("Preventa Lead Consulta", {"sales_order": so_name}):
			frappe.get_doc(
				{
					"doctype": "Preventa Lead Consulta",
					"lead": lead_name,
					"sales_order": so_name,
					"source": "catalog",
					"linked_on": now_datetime(),
					"added_by": frappe.session.user if frappe.session.user != "Guest" else None,
				}
			).insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Preventa lead sync failed for {so_name}")
