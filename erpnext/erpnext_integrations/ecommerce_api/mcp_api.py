"""Narrow MCP gateway — the ONLY Frappe surface the mcp-erp server may call.

Auth model: the mcp-erp server authenticates to this site with the tenant API
key (``Authorization: token key:secret``) and passes the admin's MCP Bearer
token as ``mcp_token``. The token is verified against the ``mcp.link.token``
store, the request's acting-user header is rebound to the key's bound user so
staff permission checks in the domain APIs keep applying, and every method
enforces the DocType view/edit matrix + field allowlists before touching a
document. Writes are two-step: ``confirm=0`` returns a preview/diff with
``requires_confirm: true`` and persists nothing; ``confirm=1`` applies.

Everything is written to the ``mcp.audit`` store (who / which key / which
fields / ok / error). Applies are bound to a prior preview: confirm=1 needs the
single-use ``preview_id`` returned by the preview, and the payload must be
identical to what was previewed (15 min TTL). Per-token rate limits apply (reads 240/min, writes
60/min). Never expose seed/delete/import/snippet methods here.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, getdate

from erpnext.erpnext_integrations.ecommerce_api.item_pricing import effective_item_price, effective_item_rates

from erpnext.erpnext_integrations.ecommerce_api.mcp_keys_api import (
	AUDIT_SCOPE,
	EDIT_LOCKED_DOCTYPES,
	GATEWAY_VERSION,
	KNOWN_DOCTYPES,
	load_mcp_matrix,
	load_mcp_token_store,
	verify_mcp_token,
)

READ_LIMIT_PER_MIN = 240
WRITE_LIMIT_PER_MIN = 60
MAX_PAGE_LENGTH = 100
MAX_SEARCH_LIMIT = 20
AUDIT_PRUNE_KEEP = 2000
AUDIT_PRUNE_AT = 3000

# Fields no agent may patch at the top level of any document.
UPDATE_BLOCKED_GLOBAL = {
	"name",
	"owner",
	"creation",
	"created_by",
	"modified",
	"modified_by",
	"docstatus",
	"idx",
	"parent",
	"parentfield",
	"parenttype",
	"doctype",
	"lft",
	"rgt",
	"amended_from",
	"_user_tags",
	"_comments",
	"_assign",
	"_liked_by",
}
BLOCKED_PREFIXES = ("base_",)
SENSITIVE_OUTPUT = {
	"password",
	"new_password",
	"verify_password",
	"reset_password_key",
	"api_key",
	"api_secret",
	"access_token",
	"refresh_token",
	"token",
	"secret",
	"email_password",
	"content_b64",
	"content_base64",
}

# Per-DocType extra blocked fields (money / stock / accounting / identity).
DOCTYPE_EXTRA_BLOCKS = {
	"Item": {
		"valuation_method",
		"opening_stock",
		"opening_valuation",
		"is_fixed_asset",
		"asset_category",
		"deferred_expense_account",
		"deferred_revenue_account",
		"last_purchase_rate",
	},
	"Sales Order": {
		"status",
		"advance_paid",
		"per_delivered",
		"per_billed",
		"per_picked",
		"billing_status",
		"delivery_status",
	},
	"Delivery Note": {"status", "per_billed", "per_returned", "billing_status", "lr_no", "lr_date"},
	"Purchase Order": {"status", "per_received", "per_billed", "billing_status", "advance_paid"},
	"Customer": {"credit_limit", "bypass_credit_limit_check"},
	"Supplier": {"credit_limit"},
	"Warehouse": {"account"},
	"Employee": {"user_id", "bank_name", "bank_account_no", "salary_mode"},
	"User": {"password", "new_password", "reset_password_key", "api_key", "api_secret", "email_password"},
	"Company": {"abbr", "default_currency", "chart_of_accounts", "existing_company"},
}

# System keys silently stripped inside child-table rows (rows are echoed back
# by LLMs; stripping beats failing the whole patch).
CHILD_ROW_STRIP = {
	"owner",
	"creation",
	"created_by",
	"modified",
	"modified_by",
	"docstatus",
	"idx",
	"parent",
	"parentfield",
	"parenttype",
	"doctype",
}

FILTER_OPS = {"=", "!=", "like", "not like", "in", "not in", ">", "<", ">=", "<=", "between"}

# DocTypes whose writes must go through a domain workflow (generic create /
# update would skip its rules) → the workflow to use instead.
WORKFLOW_ONLY_DOCTYPES = {"Company Archive Entry": "classify_document"}
# Generic *create* would leave half a record (a bare Driver has no Employee, so it
# never shows in Employees) — create through the workflow; edits stay generic.
CREATE_VIA_WORKFLOW = {"Driver": "create_driver", "Employee": "save_employee"}
# Rendered/validated by the React app (g015): layout JSON is only meaningful to
# the React designer, so generic create/update is refused → the React tools.
REACT_SURFACE_DOCTYPES = {
	"ECommerce Print Template": "preview_template_edit / apply_template_edit",
	"ECommerce Floor Map": "preview_section_edit / apply_section_edit",
}
# Fields whose generic patch is lossy: a child-table patch REPLACES the list, so
# adding members by patching Employee Group would drop everyone not echoed back.
FIELD_VIA_WORKFLOW = {
	("Employee Group", "employee_list"): "save_employee",
	# A generic patch skips kg billing, the coupon / discount and the armado reopen.
	("Sales Order", "items"): "update_order_lines",
	("Sales Order", "discount_amount"): "update_order_lines",
	("Sales Order", "additional_discount_percentage"): "update_order_lines",
}


def _require_sane_prices(doc) -> None:
	"""Price / promotion checks ERPNext does not make, for generic record writes."""
	fields = {
		"Pricing Rule": ("rate", "discount_amount", "discount_percentage", "min_qty", "max_qty", "min_amt", "max_amt"),
		"Item Price": ("price_list_rate",),
	}.get(doc.doctype)
	if not fields:
		return
	for field in fields:
		if flt(doc.get(field)) < 0:
			frappe.throw(_("{0} cannot be negative").format(field), frappe.ValidationError)
	start, end = doc.get("valid_from"), doc.get("valid_upto")
	if start and end and getdate(start) > getdate(end):
		frappe.throw(_("valid_from is after valid_upto"), frappe.ValidationError)
	if doc.doctype == "Pricing Rule":
		if flt(doc.get("discount_percentage")) > 100:
			frappe.throw(_("discount_percentage cannot be above 100"), frappe.ValidationError)
		if flt(doc.get("max_qty")) and flt(doc.get("max_qty")) < flt(doc.get("min_qty")):
			frappe.throw(_("max_qty is below min_qty"), frappe.ValidationError)


def _keep_rule_markers(doc, before: dict) -> None:
	"""rule_description holds machine tags (offer style, payment limit, box total): a text
	edit must not lose them, and a new rate / quantity must not be overruled by them."""
	from erpnext.erpnext_integrations.ecommerce_api.api import _drop_imported_offer_terms, _offer_terms_changed

	if doc.doctype != "Pricing Rule":
		return
	old, text = cstr(before.get("rule_description")), cstr(doc.get("rule_description"))
	for tag in re.findall(r"\[(?:promo_style|payment_methods)=[^\]]*\]", old, flags=re.I):
		if tag.split("=")[0].lower() not in text.lower():
			text = f"{text} {tag}".strip()
	if _offer_terms_changed(before, doc):
		text = _drop_imported_offer_terms(text)
	if text != cstr(doc.get("rule_description")):
		doc.rule_description = text


def _require_generic_write(doctype: str, *, for_create: bool = False) -> None:
	tools = REACT_SURFACE_DOCTYPES.get(doctype)
	if tools:
		frappe.throw(_("{0} is edited only with the {1} tools").format(doctype, tools), frappe.PermissionError)
	workflow = WORKFLOW_ONLY_DOCTYPES.get(doctype)
	if workflow:
		frappe.throw(
			_("{0} is edited only through run_workflow('{1}')").format(doctype, workflow),
			frappe.PermissionError,
		)
	workflow = CREATE_VIA_WORKFLOW.get(doctype) if for_create else None
	if workflow:
		frappe.throw(
			_("Create {0} with run_workflow('{1}') — it applies the same defaults, groups and links as the app").format(
				doctype, workflow
			),
			frappe.PermissionError,
		)


def _parse_json(raw, default):
	if raw is None or raw == "":
		return default
	if isinstance(raw, (dict, list)):
		return raw
	try:
		return json.loads(raw)
	except Exception:
		return default


def _now_iso() -> str:
	from frappe.utils import now_datetime

	return str(now_datetime())


def _request_ip() -> str | None:
	try:
		return frappe.local.request_ip
	except Exception:
		return None


def _hash_args(payload) -> str:
	try:
		raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
	except Exception:
		raw = str(payload)
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _audit(*, tool, actor=None, key_id=None, doctype=None, name=None, args_hash=None, ok=True, error=None):
	try:
		payload = {
			"ts": _now_iso(),
			"tool": tool,
			"actor": actor,
			"key_id": key_id,
			"doctype": doctype,
			"name": name,
			"args_hash": args_hash,
			"ok": 1 if ok else 0,
			"ip": _request_ip(),
		}
		if error:
			payload["error"] = str(error)[:300]
		frappe.flags.ignore_permissions = True
		frappe.get_doc(
			{
				"doctype": "Table Extra Data",
				"scope": AUDIT_SCOPE,
				"row_key": f"{payload['ts']}|{secrets.token_hex(4)}",
				"data_json": json.dumps(payload, ensure_ascii=False, default=str),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		_prune_audit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "mcp_audit_write_failed")


def _prune_audit():
	try:
		count = frappe.db.count("Table Extra Data", {"scope": AUDIT_SCOPE})
		if count and count > AUDIT_PRUNE_AT:
			frappe.flags.ignore_permissions = True
			oldest = frappe.get_all(
				"Table Extra Data",
				filters={"scope": AUDIT_SCOPE},
				pluck="name",
				order_by="creation asc",
				limit_page_length=count - AUDIT_PRUNE_KEEP,
				ignore_permissions=True,
			)
			for name in oldest:
				frappe.delete_doc("Table Extra Data", name, ignore_permissions=True)
			frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "mcp_audit_prune_failed")


def _rate_limit(key_id: str, limit: int, kind: str) -> None:
	try:
		# Separate read/write buckets: browsing must not eat the write budget.
		bucket = f"mcp-rl:{kind}:{key_id}:{int(time.time() // 60)}"
		cache = frappe.cache()
		current = cache.incr(bucket)
		if current == 1:
			cache.expire(bucket, 70)
		if current > limit:
			frappe.throw(_("MCP rate limit exceeded. Retry in a minute."), frappe.ValidationError)
	except frappe.ValidationError:
		raise
	except Exception:
		# Cache unreachable → fail open (audit still records the call).
		pass


PREVIEW_TTL_SEC = 15 * 60


def _preview_key(ctx: dict, preview_id: str) -> str:
	return f"mcp-preview:{ctx['key_id']}:{preview_id}"


def _payload_digest(payload) -> str:
	raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _remember_preview(ctx: dict, payload, shown=None) -> str:
	"""Store the digest of a previewed write; apply must present the returned id.

	``shown``: the current values / prices the preview displayed. Apply passes them
	again, so an approval never lands on numbers that changed in between.
	"""
	preview_id = secrets.token_hex(8)
	stored = f"{_payload_digest(payload)}|{_payload_digest(_json_safe(shown))}"
	frappe.cache().set_value(_preview_key(ctx, preview_id), stored, expires_in_sec=PREVIEW_TTL_SEC)
	return preview_id


def _consume_preview(ctx: dict, payload, preview_id, shown=None) -> None:
	"""Single-use: the apply payload must be byte-identical to what was previewed."""
	preview_id = str(preview_id or "").strip()
	if not preview_id:
		frappe.throw(
			_("Missing preview_id — call the preview first, show the user the diff, then apply with its preview_id"),
			frappe.ValidationError,
		)
	key = _preview_key(ctx, preview_id)
	stored = frappe.cache().get_value(key)
	if not stored:
		frappe.throw(_("preview_id {0} is unknown, expired or already used — preview again").format(preview_id))
	payload_digest, _sep, shown_digest = cstr(stored).partition("|")
	if payload_digest != _payload_digest(payload):
		frappe.throw(_("Payload differs from the previewed one — preview the new values and show them to the user"))
	if shown_digest != _payload_digest(_json_safe(shown)):
		frappe.throw(
			_("Prices or values changed since the preview — nothing was written. Preview again and show the user the new numbers")
		)
	frappe.cache().delete_value(key)


def _bind_acting_user(user: str) -> None:
	"""Force the staff-permission layer to see the key's bound user.

	Werkzeug request headers are immutable views over the WSGI environ, so the
	environ key is rewritten instead; the cached perm lookup is dropped so
	``_require_app_permission`` re-resolves against the bound user.
	"""
	req = getattr(frappe.local, "request", None)
	environ = getattr(req, "environ", None) if req is not None else None
	if environ is not None:
		environ["HTTP_X_ERP_ACTING_USER"] = user or ""
	if hasattr(frappe.local, "_staff_acting_perm_info"):
		del frappe.local._staff_acting_perm_info


def _ctx(mcp_token, *, write=False):
	"""Verify the MCP token, bind its acting user, rate-limit. Returns ctx dict."""
	store = load_mcp_token_store()
	key_id = store.get("key_id") or ""
	actor = store.get("acting_user") or ""
	if not verify_mcp_token(mcp_token or ""):
		_audit(tool="auth", actor=actor or None, key_id=key_id or None, ok=False, error="invalid token")
		frappe.throw(_("Invalid or revoked MCP token"), frappe.AuthenticationError)
	ctx = {"store": store, "key_id": key_id, "actor": actor, "write": write}
	frappe.local._mcp_ctx = ctx
	_rate_limit(key_id, WRITE_LIMIT_PER_MIN if write else READ_LIMIT_PER_MIN, "w" if write else "r")
	# Without a bound user the staff-permission layer would allow everything,
	# so an unbound / deleted / disabled actor is a hard auth failure.
	enabled = frappe.db.get_value("User", actor, "enabled") if actor else None
	if enabled is None or int(enabled) == 0:
		_audit(tool="auth", actor=actor or None, key_id=key_id, ok=False, error="actor missing or disabled")
		frappe.throw(
			_("MCP acting user {0} is missing or disabled — rebind it in Settings → Apps & devices").format(
				actor or "(none)"
			),
			frappe.AuthenticationError,
		)
	_bind_acting_user(actor)
	return ctx


def _matrix() -> dict:
	return load_mcp_matrix()


def _can_view(matrix: dict, doctype: str) -> None:
	from erpnext.erpnext_integrations.ecommerce_api.mcp_keys_api import PSEUDO_DOCTYPES

	if doctype in PSEUDO_DOCTYPES:
		frappe.throw(
			_("{0} is a capability switch, not a record type — use the {1} tools").format(doctype, PSEUDO_DOCTYPES[doctype]),
			frappe.PermissionError,
		)
	if doctype not in KNOWN_DOCTYPES:
		frappe.throw(_("DocType {0} is not exposed over MCP").format(doctype), frappe.PermissionError)
	if not (matrix.get(doctype) or {}).get("view"):
		frappe.throw(_("MCP key has no view permission for {0}").format(doctype), frappe.PermissionError)


def _can_edit(matrix: dict, doctype: str) -> None:
	_can_view(matrix, doctype)
	if doctype in EDIT_LOCKED_DOCTYPES:
		frappe.throw(_("DocType {0} is view-only over MCP").format(doctype), frappe.PermissionError)
	if not (matrix.get(doctype) or {}).get("edit"):
		frappe.throw(_("MCP key has no edit permission for {0}").format(doctype), frappe.PermissionError)


def _get_meta(doctype: str):
	meta = getattr(frappe.local, "_mcp_meta_cache", None)
	if meta is None:
		meta = {}
		frappe.local._mcp_meta_cache = meta
	if doctype not in meta:
		meta[doctype] = frappe.get_meta(doctype)
	return meta[doctype]


def _blocked_fields(doctype: str) -> set:
	return set(UPDATE_BLOCKED_GLOBAL) | set(DOCTYPE_EXTRA_BLOCKS.get(doctype, set()))


def _known_fieldnames(doctype: str) -> set:
	meta = _get_meta(doctype)
	names = {df.fieldname for df in meta.fields}
	names.add("name")
	return names


def _sanitize_child_rows(doctype: str, fieldname: str, value):
	meta = _get_meta(doctype)
	field = meta.get_field(fieldname)
	if not field or field.fieldtype != "Table":
		frappe.throw(_("{0} is not a child table on {1}").format(fieldname, doctype))
	child_dt = field.options
	if not isinstance(value, list):
		frappe.throw(_("Child table {0} must be a list of rows").format(fieldname))
	rows = []
	for row in value:
		if not isinstance(row, dict):
			frappe.throw(_("Child table {0} rows must be objects").format(fieldname))
		clean = {k: v for k, v in row.items() if k not in CHILD_ROW_STRIP}
		unknown = set(clean) - _known_fieldnames(child_dt)
		if unknown:
			frappe.throw(
				_("Unknown fields on {0}: {1}").format(child_dt, ", ".join(sorted(unknown))),
				frappe.ValidationError,
			)
		rows.append(clean)
	return rows


def _validate_fields(doctype: str, fields, *, for_create: bool) -> dict:
	if not isinstance(fields, dict):
		frappe.throw(_("fields must be an object of fieldname → value"))
	if not fields:
		frappe.throw(_("fields is empty — nothing to change"))
	blocked = _blocked_fields(doctype)
	known = _known_fieldnames(doctype)
	clean: dict = {}
	rejected: dict = {}
	for key, value in fields.items():
		key = str(key)
		workflow = FIELD_VIA_WORKFLOW.get((doctype, key))
		if workflow:
			frappe.throw(
				_("{0}.{1} is changed through run_workflow('{2}')").format(
					doctype, key, workflow
				),
				frappe.PermissionError,
			)
		if key in blocked or any(key.startswith(prefix) for prefix in BLOCKED_PREFIXES):
			if for_create and key == "name":
				clean[key] = value
				continue
			rejected[key] = "blocked"
			continue
		if key not in known:
			rejected[key] = "unknown"
			continue
		meta = _get_meta(doctype)
		field = meta.get_field(key)
		if field and field.fieldtype == "Table":
			clean[key] = _sanitize_child_rows(doctype, key, value)
		else:
			clean[key] = value
	if rejected:
		frappe.throw(
			_("Fields not allowed on {0}: {1}").format(
				doctype,
				", ".join(f"{k} ({why})" for k, why in sorted(rejected.items())),
			),
			frappe.PermissionError,
		)
	return clean


def _sanitize_output(value):
	if isinstance(value, dict):
		out = {}
		for k, v in value.items():
			if k in SENSITIVE_OUTPUT or k.lower() in SENSITIVE_OUTPUT:
				continue
			out[k] = _sanitize_output(v)
		return out
	if isinstance(value, list):
		return [_sanitize_output(v) for v in value]
	return value


def _json_safe(value):
	return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _diff_entry(doctype: str, fieldname: str, old, new) -> dict:
	meta = _get_meta(doctype)
	field = meta.get_field(fieldname)
	if field and field.fieldtype == "Table" and isinstance(new, list):
		return {
			"field": fieldname,
			"kind": "table",
			"from_rows": len(old) if isinstance(old, list) else None,
			"to_rows": len(new),
			"sample": _sanitize_output(new[:3]),
		}
	return {"field": fieldname, "kind": "scalar", "from": _json_safe(old), "to": _json_safe(new)}


def _guard(tool: str, doctype=None, name=None, payload=None):
	"""Audit wrapper: records ok/error for every gateway call."""

	def decorator(fn):
		def wrapper(*args, **kwargs):
			ctx = None
			try:
				out = fn(*args, **kwargs)
				ctx = getattr(frappe.local, "_mcp_ctx", None)
				_audit(
					tool=tool,
					actor=(ctx or {}).get("actor"),
					key_id=(ctx or {}).get("key_id"),
					doctype=doctype() if callable(doctype) else doctype,
					name=name() if callable(name) else name,
					args_hash=_hash_args(payload() if callable(payload) else payload),
					ok=True,
				)
				return out
			except Exception as e:
				ctx = getattr(frappe.local, "_mcp_ctx", None)
				if not isinstance(e, frappe.AuthenticationError):
					_audit(
						tool=tool,
						actor=(ctx or {}).get("actor"),
						key_id=(ctx or {}).get("key_id"),
						doctype=doctype() if callable(doctype) else doctype,
						name=name() if callable(name) else name,
						args_hash=_hash_args(payload() if callable(payload) else payload),
						ok=False,
						error=e,
					)
				raise

		return wrapper

	return decorator


# ---------------------------------------------------------------------------
# Meta
# ---------------------------------------------------------------------------


@frappe.whitelist()
def mcp_whoami(mcp_token=None):
	"""Return the authenticated MCP key identity and matrix summary."""

	@_guard("whoami", payload={"token": "***"})
	def _impl(mcp_token):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		matrix = _matrix()
		return {
			"site": frappe.local.site,
			"acting_user": ctx["actor"],
			"key_id": ctx["key_id"],
			"key_created_at": ctx["store"].get("created_at"),
			"created_by": ctx["store"].get("created_by"),
			"gateway_version": GATEWAY_VERSION,
			"matrix": {
				"total": len(matrix),
				"view": sum(1 for v in matrix.values() if v.get("view")),
				"edit": sum(1 for v in matrix.values() if v.get("edit")),
			},
		}

	return _impl(mcp_token)


@frappe.whitelist()
def mcp_get_capabilities(mcp_token=None):
	"""Return this key's full matrix + available workflows (drives tool listing)."""

	@_guard("capabilities", payload={"token": "***"})
	def _impl(mcp_token):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		matrix = _matrix()
		rows = [
			{"doctype": row["doctype"], "group": row["group"], **matrix.get(row["doctype"], {"view": 0, "edit": 0})}
			for row in _matrix_rows_meta()
		]
		return {
			"version": GATEWAY_VERSION,
			"site": frappe.local.site,
			"acting_user": ctx["actor"],
			"doctypes": rows,
			"workflows": _workflow_catalog(),
			"tables": _table_catalog(),
		}

	return _impl(mcp_token)


def _matrix_rows_meta():
	from erpnext.erpnext_integrations.ecommerce_api.mcp_keys_api import MCP_DOCTYPE_MATRIX

	return MCP_DOCTYPE_MATRIX


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


@frappe.whitelist()
def mcp_search(mcp_token=None, doctype=None, query=None, limit=10):
	"""Typeahead across one matrix-view DocType: matches name or title field."""

	@_guard("search", doctype=lambda: doctype, payload=lambda: {"doctype": doctype, "query": query})
	def _impl(mcp_token, doctype, query, limit):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		query = str(query or "").strip()
		if not doctype or not query:
			frappe.throw(_("doctype and query are required"))
		_can_view(_matrix(), doctype)
		limit = max(1, min(int(limit or 10), MAX_SEARCH_LIMIT))
		meta = _get_meta(doctype)
		title = meta.get_title_field() or "name"
		or_filters = [["name", "like", f"%{query}%"]]
		if title != "name":
			or_filters.append([title, "like", f"%{query}%"])
		fields = ["name"] + ([title] if title != "name" else [])
		rows = frappe.get_all(
			doctype,
			or_filters=or_filters,
			fields=fields,
			limit_page_length=limit,
			ignore_permissions=True,
		)
		if doctype == "Item" and rows:
			pl = _default_selling_price_list()
			rates = effective_item_rates([r.name for r in rows], pl)
			for r in rows:
				r["price"] = rates.get(r.name)
				r["price_list"] = pl
		return {"doctype": doctype, "matches": _sanitize_output(rows), "count": len(rows)}

	return _impl(mcp_token, doctype, query, limit)


@frappe.whitelist()
def mcp_list_records(mcp_token=None, doctype=None, filters=None, fields=None, limit=50, start=0):
	"""List records of a matrix-view DocType with validated filters.

	``filters`` is a list of [field, operator, value] triples; operator must be
	in the whitelist. ``fields`` (optional) limits the selected columns and
	must be real fieldnames.
	"""

	@_guard("list", doctype=lambda: doctype, payload=lambda: {"doctype": doctype, "filters": filters})
	def _impl(mcp_token, doctype, filters, fields, limit, start):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		if not doctype:
			frappe.throw(_("doctype is required"))
		_can_view(_matrix(), doctype)
		meta = _get_meta(doctype)
		known = {df.fieldname for df in meta.fields} | {"name"}
		parsed_filters = []
		for triple in _parse_json(filters, []) or []:
			if not (isinstance(triple, (list, tuple)) and len(triple) == 3):
				frappe.throw(_("Each filter must be [field, operator, value]"))
			field, op, value = str(triple[0]), str(triple[1]).strip().lower(), triple[2]
			if field not in known:
				frappe.throw(_("Unknown filter field {0} on {1}").format(field, doctype))
			if op not in FILTER_OPS:
				frappe.throw(_("Filter operator {0} is not allowed").format(op))
			parsed_filters.append([field, op, value])
		selected = None
		if fields:
			if not isinstance(_parse_json(fields, fields), list):
				frappe.throw(_("fields must be a list of fieldnames"))
			selected = [str(f) for f in _parse_json(fields, fields)]
			unknown = [f for f in selected if f not in known]
			if unknown:
				frappe.throw(_("Unknown fields on {0}: {1}").format(doctype, ", ".join(unknown)))
		limit = max(1, min(int(limit or 50), MAX_PAGE_LENGTH))
		start = max(0, int(start or 0))
		rows = frappe.get_all(
			doctype,
			filters=parsed_filters,
			fields=selected or ["name"],
			limit_start=start,
			limit_page_length=limit,
			ignore_permissions=True,
		)
		return {
			"doctype": doctype,
			"rows": _sanitize_output(rows),
			"count": len(rows),
			"start": start,
			"limit": limit,
		}

	return _impl(mcp_token, doctype, filters, fields, limit, start)


@frappe.whitelist()
def mcp_get_record(mcp_token=None, doctype=None, name=None):
	"""Return one sanitized document from a matrix-view DocType."""

	@_guard("get", doctype=lambda: doctype, name=lambda: name)
	def _impl(mcp_token, doctype, name):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		name = str(name or "").strip()
		if not doctype or not name:
			frappe.throw(_("doctype and name are required"))
		_can_view(_matrix(), doctype)
		if not frappe.db.exists(doctype, name):
			frappe.throw(_("{0} {1} not found").format(doctype, name), frappe.DoesNotExistError)
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc(doctype, name)
		frappe.flags.ignore_permissions = False
		out = {"doctype": doctype, "name": name, "doc": _sanitize_output(_json_safe(doc.as_dict()))}
		if doctype == "Sales Order":
			view = _pedido_view(doc)
			if view:
				out["pedido_view"] = view
		if doctype == "Purchase Order":
			from erpnext.erpnext_integrations.ecommerce_api.buying_api import _po_file_rows

			out["supplier_invoice_ref"] = cstr(getattr(doc, "custom_supplier_invoice_ref", None) or "") or None
			out["attachments"] = _sanitize_output(_json_safe(_po_file_rows(name)))
		return out

	return _impl(mcp_token, doctype, name)


def _pedido_view(so) -> dict | None:
	"""What the Órdenes pipeline shows for a Pedido, next to the raw ERPNext numbers.

	Órdenes soft-fills lines whose stored rate is 0 with the selling price list rate
	(``get_guest_preorder`` → ``lineEffectiveRate`` in the UI) and bills WEIGHT lines
	as $/kg × kg. The raw document keeps rate 0, so without this block an assistant
	reads ARS 0 where the user sees a real total.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_guest_preorder_estimated_total,
		_guest_preorder_line_amount,
		_is_guest_preorder_sales_order,
		_so_doc_discount_amount,
		get_item_prices_bulk,
	)

	if not _is_guest_preorder_sales_order(so):
		return None
	price_list = cstr(getattr(so, "selling_price_list", None)) or "Standard Selling"
	zero_codes = [d.item_code for d in (so.items or []) if flt(d.rate) <= 0 and d.item_code]
	list_rates = {}
	if zero_codes:
		try:
			list_rates = get_item_prices_bulk(zero_codes, price_list=price_list) or {}
		except Exception:
			list_rates = {}

	lines, unpriced, ui_total = [], [], 0.0
	for d in so.items or []:
		doc_amount = _guest_preorder_line_amount(d)
		if flt(d.rate) > 0:
			ui_rate, source, ui_amount = flt(d.rate), "document", doc_amount
		else:
			ui_rate = flt(list_rates.get(d.item_code) or 0)
			source = "price_list_fallback" if ui_rate > 0 else "unpriced"
			row = frappe._dict(d.as_dict())
			row.rate, row.amount = ui_rate, 0
			ui_amount = _guest_preorder_line_amount(row)
			unpriced.append(d.item_code)
		ui_total += ui_amount
		lines.append(
			{
				"idx": d.idx,
				"item_code": d.item_code,
				"item_name": d.item_name,
				"qty": flt(d.qty),
				"uom": d.uom,
				"delivered_qty": flt(getattr(d, "delivered_qty", 0)),
				"document_rate": flt(d.rate),
				"document_amount": doc_amount,
				"shown_rate": ui_rate,
				"shown_amount": ui_amount,
				"rate_source": source,
			}
		)
	discount = _so_doc_discount_amount(so)
	shown_total = max(ui_total - discount, 0.0)
	document_total = _guest_preorder_estimated_total(so)
	notes = []
	if unpriced:
		notes.append(
			f"{len(unpriced)} line(s) ({', '.join(unpriced)}) have rate 0 in the ERPNext document. "
			f"Órdenes displays the current '{price_list}' price for them (rate_source=price_list_fallback); "
			"that price is NOT saved, so prints/invoices from this document show 0 for those lines. "
			"This is expected for older consultas — not data loss. To persist the shown prices, "
			f"run_workflow('reprice_order', {{\"name\": \"{so.name}\"}}) (preview first)."
		)
	short = [l for l in lines if l["delivered_qty"] and l["delivered_qty"] < l["qty"]]
	if short:
		notes.append(
			"Partially delivered: "
			+ ", ".join(f"{l['item_code']} {l['delivered_qty']:g}/{l['qty']:g}" for l in short)
			+ " (delivered_qty from Delivery Notes vs ordered qty)."
		)
	return {
		"price_list": price_list,
		"discount": discount,
		"coupon_code": so.get("coupon_code") or None,
		"shown_total": shown_total,
		"document_total": document_total,
		"currency": so.currency,
		"lines": lines,
		"notes": notes,
		"hint": "Report shown_total / shown_rate as what the user sees in Órdenes; "
		"document_* are the stored ERPNext values.",
	}


MAX_RESOLVE_LINES = 200
MAX_PDF_BYTES = 10 * 1024 * 1024


def _default_selling_price_list() -> str:
	return frappe.db.get_single_value("Selling Settings", "selling_price_list") or "Standard Selling"


def _norm_text(value) -> str:
	import unicodedata

	text = unicodedata.normalize("NFKD", cstr(value)).encode("ascii", "ignore").decode().lower()
	return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


def _item_candidates_by_name(name: str, limit: int = 5) -> list[dict]:
	"""Items whose name shares the most words with ``name`` (score 0–1)."""
	words = [w for w in _norm_text(name).split() if len(w) > 1]
	if not words:
		return []
	# Pre-filter on the longest word, then score every candidate on word overlap.
	anchor = max(words, key=len)
	rows = frappe.get_all(
		"Item",
		filters={"disabled": 0, "has_variants": 0},
		or_filters=[["item_name", "like", f"%{anchor}%"], ["name", "like", f"%{anchor}%"]],
		fields=["name", "item_name", "stock_uom"],
		limit_page_length=200,
		ignore_permissions=True,
	)
	wanted = set(words)
	scored = []
	for r in rows:
		have = set(_norm_text(r.item_name).split())
		hits = len(wanted & have)
		if not hits:
			continue
		score = round(hits / len(wanted | have), 3)  # Jaccard: penalises extra words both ways
		scored.append({"item_code": r.name, "item_name": r.item_name, "stock_uom": r.stock_uom, "score": score})
	scored.sort(key=lambda x: -x["score"])
	return scored[:limit]


def _resolve_line(line: dict) -> dict:
	"""Best Item for one document line: exact code → barcode → fuzzy name."""
	from erpnext.erpnext_integrations.ecommerce_api.api import _item_codes_for_barcode

	code = cstr(line.get("item_code") or line.get("code") or "").strip()
	barcode = cstr(line.get("barcode") or "").strip()
	name = cstr(line.get("name") or line.get("description") or "").strip()
	for raw, how in ((code, "item_code"), (barcode, "barcode"), (code, "barcode")):
		if not raw:
			continue
		hit = raw if how == "item_code" and frappe.db.exists("Item", raw) else None
		if how == "barcode":
			codes = _item_codes_for_barcode(raw)
			hit = codes[0] if codes else None
		if hit:
			item = frappe.db.get_value("Item", hit, ["name", "item_name", "stock_uom", "disabled"], as_dict=True)
			return {
				"match": {"item_code": item.name, "item_name": item.item_name, "stock_uom": item.stock_uom, "score": 1.0},
				"matched_by": how,
				"alternatives": [],
				"needs_review": bool(item.disabled),
				"note": "item is disabled" if item.disabled else None,
			}
	candidates = _item_candidates_by_name(name) if name else []
	best = candidates[0] if candidates else None
	runner_up = candidates[1]["score"] if len(candidates) > 1 else 0
	# Confident only when the name matches well AND clearly beats the next guess.
	confident = bool(best) and best["score"] >= 0.6 and best["score"] - runner_up >= 0.15
	return {
		"match": best,
		"matched_by": "name" if best else None,
		"alternatives": candidates[1:],
		"needs_review": not confident,
		"note": None if best else "no item found — ask the user or search_records(doctype='Item')",
	}


@frappe.whitelist()
def mcp_resolve_items(mcp_token=None, lines=None, price_list=None):
	"""Match document lines (code / barcode / name) to Items in one call.

	Each result carries the best match, alternatives, ``needs_review`` and the
	effective price on ``price_list`` (default selling list). Lines echo the
	caller's qty / rate so a PDF can be turned into ``create_order`` items.
	"""

	@_guard("resolve_items", doctype="Item", payload=lambda: {"lines": lines, "price_list": price_list})
	def _impl(mcp_token, lines, price_list):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		_can_view(_matrix(), "Item")
		lines = _parse_json(lines, lines)
		if not isinstance(lines, list) or not lines:
			frappe.throw(_("lines must be a non-empty list of {item_code | barcode | name, qty, rate}"))
		if len(lines) > MAX_RESOLVE_LINES:
			frappe.throw(_("At most {0} lines per call").format(MAX_RESOLVE_LINES))
		pl = cstr(price_list or "").strip() or _default_selling_price_list()
		out = []
		for idx, line in enumerate(lines, start=1):
			if not isinstance(line, dict):
				line = {"name": cstr(line)}
			res = _resolve_line(line)
			match = res["match"]
			price = None
			if match:
				row = effective_item_price(match["item_code"], pl)
				price = flt(row.price_list_rate) if row else None
			out.append(
				{
					"line": idx,
					"input": _sanitize_output(_json_safe(line)),
					**res,
					"price": price,
					"qty": line.get("qty"),
					"document_rate": line.get("rate"),
				}
			)
		return {
			"price_list": pl,
			"lines": out,
			"resolved": sum(1 for r in out if r["match"] and not r["needs_review"]),
			"needs_review": sum(1 for r in out if r["needs_review"]),
		}

	return _impl(mcp_token, lines, price_list)


def _inline_local_resources(html: str) -> str:
	"""Inline /assets stylesheets and /assets|/files images as data: URIs.

	get_pdf expands relative URLs to http://<site name>/…, which does not
	resolve inside the server (HostNotFoundError in dev and in the Docker
	image), and it forces disable-local-file-access, so file:// is out too.
	Inlining needs no network and no knowledge of the web server's address.
	"""
	import base64
	import mimetypes
	import os
	import re

	roots = {
		"/assets/": os.path.abspath(os.path.join(frappe.local.sites_path, "assets")),
		"/files/": os.path.abspath(frappe.get_site_path("public", "files")),
	}

	def _disk(url: str) -> str | None:
		path = url.split("?", 1)[0].split("#", 1)[0]
		for web, root in roots.items():
			if path.startswith(web):
				# normpath (not realpath): sites/assets/<app> are symlinks into apps/,
				# but a ../ in the URL still cannot climb out of the public root.
				full = os.path.normpath(os.path.join(root, path[len(web) :]))
				if full.startswith(root + os.sep) and os.path.isfile(full):
					return full
		return None

	def _stylesheet(match):
		full = _disk(match.group(2))
		if not full:
			return ""
		# Stay a <link>: an inline <style> would be rewritten by scrub_urls
		# (url(...) → "… !important"), which broke the print grid.
		with open(full, "rb") as f:
			return f'<link type="text/css" rel="stylesheet" href="data:text/css;base64,{base64.b64encode(f.read()).decode()}">'

	def _data_uri(match):
		attr, quote, url = match.group(1), match.group(2), match.group(3)
		full = _disk(url)
		if not full:
			return f"{attr}{quote}data:,"
		mime = mimetypes.guess_type(full)[0] or "application/octet-stream"
		with open(full, "rb") as f:
			return f"{attr}{quote}data:{mime};base64,{base64.b64encode(f.read()).decode()}"

	html = re.sub(r"""<link\b[^>]*?href\s*=\s*(["'])(/assets/[^"']+?\.css[^"']*)\1[^>]*>""", _stylesheet, html)
	html = re.sub(r"""(\bsrc\s*=\s*)(["'])(/(?:assets|files)/[^"']*)""", _data_uri, html)
	# src="" would be expanded to the (unresolvable) site root and fetched.
	return re.sub(r"""(\bsrc\s*=\s*)(["'])\2""", r"\1\2data:,\2", html)


def _render_pdf(doctype: str, name: str, print_format: str | None) -> bytes:
	from frappe.utils.pdf import get_pdf

	html = _inline_local_resources(frappe.get_print(doctype, name, print_format=print_format))
	return get_pdf(html)


@frappe.whitelist()
def mcp_get_print_pdf(mcp_token=None, doctype=None, name=None, print_format=None):
	"""Render a viewable document with its print format; returns base64 PDF."""

	@_guard("print_pdf", doctype=lambda: doctype, name=lambda: name)
	def _impl(mcp_token, doctype, name, print_format):
		import base64

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		name = str(name or "").strip()
		if not doctype or not name:
			frappe.throw(_("doctype and name are required"))
		_can_view(_matrix(), doctype)
		if not frappe.db.exists(doctype, name):
			frappe.throw(_("{0} {1} not found").format(doctype, name), frappe.DoesNotExistError)
		print_format = cstr(print_format or "").strip() or None
		if print_format and not frappe.db.exists("Print Format", {"name": print_format, "doc_type": doctype}):
			frappe.throw(_("Print Format {0} does not exist for {1}").format(print_format, doctype))
		frappe.flags.ignore_permissions = True
		try:
			pdf = _render_pdf(doctype, name, print_format)
		finally:
			frappe.flags.ignore_permissions = False
		if len(pdf) > MAX_PDF_BYTES:
			frappe.throw(_("PDF is larger than {0} MB").format(MAX_PDF_BYTES // (1024 * 1024)))
		return {
			"doctype": doctype,
			"name": name,
			"print_format": print_format or "default",
			"filename": f"{name}.pdf",
			"mime_type": "application/pdf",
			"size_bytes": len(pdf),
			"pdf_base64": base64.b64encode(pdf).decode(),
		}

	return _impl(mcp_token, doctype, name, print_format)


ARCHIVE_DOCTYPE = "Company Archive Entry"
TRIAGE_MAX_FILES = 5
TRIAGE_MAX_INLINE_BYTES = 5 * 1024 * 1024
TRIAGE_MAX_TEXT_CHARS = 20000
TRIAGE_MAX_PDF_PAGES = 30


def _archivo_kinds_for_triage() -> list[dict]:
	from erpnext.erpnext_integrations.ecommerce_api import archivo_api

	return [
		{"code": k["code"], "label_es": k["label_es"], "label_en": k["label_en"], "sync_template": k["sync_template"]}
		for k in archivo_api.list_archivo_kinds().get("kinds") or []
		if k.get("code") != archivo_api.INBOX_KIND
	]


@frappe.whitelist()
def mcp_list_document_inbox(mcp_token=None, status=None, limit=20, start=0):
	"""Documentos review inbox: ``queue`` (uploaded, unsorted), ``drafts``
	(classified, awaiting a person) or ``all``. Oldest first."""

	@_guard("document_inbox", doctype=ARCHIVE_DOCTYPE, payload=lambda: {"status": status})
	def _impl(mcp_token, status, limit, start):
		from erpnext.erpnext_integrations.ecommerce_api import archivo_api

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		_can_view(_matrix(), ARCHIVE_DOCTYPE)
		out = archivo_api.list_archivo_inbox(
			status=status, limit=max(1, min(int(limit or 20), MAX_PAGE_LENGTH)), start=start
		)
		keep = (
			"name", "title", "kind", "inbox_status", "workflow_status", "posting_date", "party_type",
			"party", "amount", "currency", "attachment_count", "notes", "owner", "creation",
		)
		return {
			"rows": [{k: r.get(k) for k in keep} for r in out["rows"]],
			"total": out["total"],
			"counts": out["counts"],
			"kinds": _archivo_kinds_for_triage(),
			"hint": "get_document_for_triage(name) → read the files → run_workflow('classify_document', …)",
		}

	return _impl(mcp_token, status, limit, start)


def _pdf_text(content: bytes) -> tuple[str, int]:
	import io

	from pypdf import PdfReader

	reader = PdfReader(io.BytesIO(content))
	parts = []
	for page in reader.pages[:TRIAGE_MAX_PDF_PAGES]:
		try:
			parts.append(page.extract_text() or "")
		except Exception:
			parts.append("")
	return "\n\n".join(parts).strip(), len(reader.pages)


def _triage_file(row) -> dict:
	"""File metadata + extracted text, and the raw bytes for images/PDFs the
	assistant can read itself (scans have no text layer)."""
	import base64
	import mimetypes

	mime = mimetypes.guess_type(row.file_name or row.file_url or "")[0] or "application/octet-stream"
	info = {"file_name": row.file_name, "file_url": row.file_url, "mime_type": mime}
	try:
		frappe.flags.ignore_permissions = True
		content = frappe.get_doc("File", row.name).get_content()
	except Exception as e:
		return {**info, "error": f"could not read file: {e}"}
	finally:
		frappe.flags.ignore_permissions = False
	if isinstance(content, str):
		content = content.encode()
	info["size_bytes"] = len(content)
	if mime == "application/pdf":
		try:
			text, pages = _pdf_text(content)
			info["pages"] = pages
			info["text"] = text[:TRIAGE_MAX_TEXT_CHARS]
			info["text_truncated"] = len(text) > TRIAGE_MAX_TEXT_CHARS
		except Exception as e:
			info["text_error"] = str(e)[:200]
	elif mime.startswith("text/"):
		text = content.decode("utf-8", errors="replace")
		info["text"] = text[:TRIAGE_MAX_TEXT_CHARS]
		info["text_truncated"] = len(text) > TRIAGE_MAX_TEXT_CHARS
	if (mime.startswith("image/") or mime == "application/pdf") and len(content) <= TRIAGE_MAX_INLINE_BYTES:
		info["content_base64"] = base64.b64encode(content).decode()
	elif mime.startswith("image/") or mime == "application/pdf":
		info["content_omitted"] = f"larger than {TRIAGE_MAX_INLINE_BYTES // (1024 * 1024)} MB"
	return info


@frappe.whitelist()
def mcp_get_document_for_triage(mcp_token=None, name=None):
	"""One Documentos row + its files (PDF text, image/PDF bytes) + the kinds
	it can be classified as."""

	@_guard("document_triage", doctype=ARCHIVE_DOCTYPE, name=lambda: name)
	def _impl(mcp_token, name):
		from erpnext.erpnext_integrations.ecommerce_api import archivo_api

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		_can_view(_matrix(), ARCHIVE_DOCTYPE)
		name = cstr(name).strip()
		if not name or not frappe.db.exists(ARCHIVE_DOCTYPE, name):
			frappe.throw(_("{0} {1} not found").format(ARCHIVE_DOCTYPE, name), frappe.DoesNotExistError)
		entry = archivo_api.get_archivo_entry(name)
		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": ARCHIVE_DOCTYPE, "attached_to_name": name},
			fields=["name", "file_name", "file_url"],
			order_by="creation asc",
			limit_page_length=TRIAGE_MAX_FILES,
			ignore_permissions=True,
		)
		return {
			"entry": _sanitize_output(_json_safe(entry)),
			"inbox_status": "queue" if entry.get("kind") == archivo_api.INBOX_KIND else entry.get("workflow_status"),
			"files": [_triage_file(f) for f in files],
			"kinds": _archivo_kinds_for_triage(),
			"classify_fields": list(archivo_api.CLASSIFY_FIELDS),
		}

	return _impl(mcp_token, name)


@frappe.whitelist()
def mcp_get_po_files_for_triage(mcp_token=None, name=None):
	"""Purchase Order attachments (PDF text / image bytes) so the assistant can read a factura."""

	@_guard("po_files_triage", doctype="Purchase Order", name=lambda: name)
	def _impl(mcp_token, name):
		from erpnext.erpnext_integrations.ecommerce_api.buying_api import _po_file_rows

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		_can_view(_matrix(), "Purchase Order")
		name = cstr(name).strip()
		if not name or not frappe.db.exists("Purchase Order", name):
			frappe.throw(_("{0} {1} not found").format("Purchase Order", name), frappe.DoesNotExistError)
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Purchase Order", name)
		frappe.flags.ignore_permissions = False
		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Purchase Order", "attached_to_name": name},
			fields=["name", "file_name", "file_url"],
			order_by="creation asc",
			limit_page_length=TRIAGE_MAX_FILES,
			ignore_permissions=True,
		)
		return {
			"purchase_order": name,
			"supplier": doc.supplier,
			"supplier_name": doc.supplier_name,
			"supplier_invoice_ref": cstr(getattr(doc, "custom_supplier_invoice_ref", None) or "") or None,
			"grand_total": flt(doc.grand_total),
			"currency": doc.currency,
			"files": [_triage_file(f) for f in files],
			"attachment_count": len(_po_file_rows(name)),
			"hint": "If empty, ask the user for the file and run_workflow('attach_purchase_invoice', …).",
		}

	return _impl(mcp_token, name)


# ---------------------------------------------------------------------------
# Writes (preview → confirm)
# ---------------------------------------------------------------------------


def _load_doc_for_edit(doctype: str, name: str):
	if not frappe.db.exists(doctype, name):
		frappe.throw(_("{0} {1} not found").format(doctype, name), frappe.DoesNotExistError)
	frappe.flags.ignore_permissions = True
	doc = frappe.get_doc(doctype, name)
	frappe.flags.ignore_permissions = False
	return doc


@frappe.whitelist()
def mcp_update_record(mcp_token=None, doctype=None, name=None, fields=None, confirm=0, preview_id=None):
	"""Patch a document. ``confirm=0`` returns the diff + ``preview_id`` (writes
	nothing); ``confirm=1`` applies it and requires that ``preview_id`` with the
	identical fields. Blocked/unknown fields are rejected loudly."""

	@_guard(
		"update",
		doctype=lambda: doctype,
		name=lambda: name,
		payload=lambda: {"doctype": doctype, "name": name, "fields": fields, "confirm": confirm},
	)
	def _impl(mcp_token, doctype, name, fields, confirm, preview_id):
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		name = str(name or "").strip()
		if not doctype or not name:
			frappe.throw(_("doctype and name are required"))
		_can_edit(_matrix(), doctype)
		_require_generic_write(doctype)
		changes = _validate_fields(doctype, _parse_json(fields, fields), for_create=False)
		doc = _load_doc_for_edit(doctype, name)
		diff = [
			_diff_entry(doctype, fieldname, doc.get(fieldname), value) for fieldname, value in changes.items()
		]
		before = {k: doc.get(k) for k in ("rate", "min_qty", "rule_description")}
		for fieldname, value in changes.items():
			doc.set(fieldname, value)
		_require_sane_prices(doc)
		_keep_rule_markers(doc, before)
		signed = {"op": "update", "doctype": doctype, "name": name, "fields": changes}
		if not cint_confirm(confirm):
			return {
				"doctype": doctype,
				"name": name,
				"preview": diff,
				"requires_confirm": True,
				"applied": False,
				"preview_id": _remember_preview(ctx, signed, diff),
				"expires_in_sec": PREVIEW_TTL_SEC,
			}
		_consume_preview(ctx, signed, preview_id, diff)
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return {
			"doctype": doctype,
			"name": name,
			"applied": True,
			"changes": diff,
			"doc": _sanitize_output(_json_safe(doc.as_dict())),
		}

	return _impl(mcp_token, doctype, name, fields, confirm, preview_id)


@frappe.whitelist()
def mcp_create_record(mcp_token=None, doctype=None, fields=None, confirm=0, preview_id=None):
	"""Create a document (matrix edit = write+create). ``confirm=0`` echoes the
	validated payload + ``preview_id``; ``confirm=1`` inserts and requires it."""

	@_guard(
		"create",
		doctype=lambda: doctype,
		payload=lambda: {"doctype": doctype, "fields": fields, "confirm": confirm},
	)
	def _impl(mcp_token, doctype, fields, confirm, preview_id):
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		doctype = str(doctype or "").strip()
		if not doctype:
			frappe.throw(_("doctype is required"))
		_can_edit(_matrix(), doctype)
		_require_generic_write(doctype, for_create=True)
		changes = _validate_fields(doctype, _parse_json(fields, fields), for_create=True)
		_require_sane_prices(frappe.get_doc({"doctype": doctype, **changes}))
		signed = {"op": "create", "doctype": doctype, "fields": changes}
		if not cint_confirm(confirm):
			return {
				"doctype": doctype,
				"preview": _sanitize_output(_json_safe(changes)),
				"requires_confirm": True,
				"applied": False,
				"preview_id": _remember_preview(ctx, signed),
				"expires_in_sec": PREVIEW_TTL_SEC,
			}
		_consume_preview(ctx, signed, preview_id)
		doc = frappe.get_doc({"doctype": doctype, **changes})
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		return {
			"doctype": doctype,
			"name": doc.name,
			"applied": True,
			"doc": _sanitize_output(_json_safe(doc.as_dict())),
		}

	return _impl(mcp_token, doctype, fields, confirm, preview_id)


# ---------------------------------------------------------------------------
# Workflows (domain verbs over existing ecommerce_api rules)
# ---------------------------------------------------------------------------


def cint_confirm(value) -> bool:
	try:
		from frappe.utils import cint

		return bool(cint(value))
	except Exception:
		return False


_PREORDER_STATUSES = ["Consulta", "Orden", "Preparado", "Delivery", "Completado", "En Delivery"]


_ORDER_LINE_SCHEMA = {
	"type": "object",
	"properties": {
		"item_code": {"type": "string", "description": "Item code or barcode (use resolve_items first)"},
		"qty": {"type": "number"},
		"rate": {
			"type": "number",
			"description": "Optional. Omit to use the shop price (price list + active promotions); set it to copy a document exactly.",
		},
		"uom": {"type": "string"},
	},
	"required": ["item_code", "qty"],
}


_CLASSIFY_SCHEMA = {
	"type": "object",
	"properties": {
		"name": {"type": "string", "description": "Documentos row (ARCH-…)"},
		"kind": {"type": "string", "description": "A code from kinds (required for queue rows)"},
		"title": {"type": "string"},
		"posting_date": {"type": "string", "description": "YYYY-MM-DD (document date)"},
		"due_date": {"type": "string"},
		"valid_from": {"type": "string"},
		"valid_to": {"type": "string"},
		"amount": {"type": "number"},
		"currency": {"type": "string"},
		"party_type": {"type": "string", "enum": ["Supplier", "Employee", "Other"]},
		"party": {"type": "string"},
		"payment_reference": {"type": "string", "description": "Invoice / receipt number"},
		"payment_method": {"type": "string", "enum": ["cash", "transfer", "card", "mp", "other"]},
		"notes": {"type": "string"},
		"related_refs": {
			"type": "array",
			"items": {
				"type": "object",
				"properties": {"link_doctype": {"type": "string"}, "link_name": {"type": "string"}},
			},
		},
	},
	"required": ["name"],
}


_PROMO_CODE_HEADERS = {"itemcode", "tag", "codigo", "sku", "code", "cod", "barcode"}
_PROMO_NAME_HEADERS = {"itemname", "producto", "product", "nombre", "descripcion", "description"}
_PROMO_OFFER_HEADERS = {"offerrate", "oferta", "promo", "promocion", "preciooferta", "preciopromo"}
_PROMO_QTY_HEADERS = {"offerqty", "cantidad", "minqty", "desde"}
_PROMO_ROW_CAP = 2000
_PROMO_PREVIEW_CAP = 40
_RECEPTION_FILE_CAP = 5
_RECEPTION_FILE_BYTES = 8 * 1024 * 1024


def _fold_header(value) -> str:
	import re
	import unicodedata

	text = unicodedata.normalize("NFKD", cstr(value or "")).encode("ascii", "ignore").decode()
	return re.sub(r"[^a-z0-9]+", "", text.lower())


def _sheet_money(raw) -> float:
	"""15200, 15.200 (AR thousands) and 15200,50 → a float. Empty → 0."""
	if isinstance(raw, (int, float)) and not isinstance(raw, bool):
		return flt(raw)  # a JSON number is exact: 1.125 is not 1125
	s = cstr(raw).strip().replace("$", "").replace(" ", "")
	if not s or s.lower() in ("null", "none", "undefined", "-"):
		return 0.0
	if "," in s and "." in s:
		if s.rfind(",") > s.rfind("."):
			s = s.replace(".", "").replace(",", ".")
		else:
			s = s.replace(",", "")
	elif "," in s:
		left, right = s.split(",", 1)
		s = (left + right) if right.isdigit() and len(right) == 3 else s.replace(",", ".")
	elif s.count(".") > 1:
		s = s.replace(".", "")
	elif s.count(".") == 1:
		left, right = s.split(".", 1)
		if right.isdigit() and len(right) == 3 and left.replace("-", "").isdigit():
			s = left + right
	return flt(s)


def _sheet_flag(val, default=True) -> bool:
	if val in (None, ""):
		return default
	s = cstr(val).strip().lower()
	if s in ("0", "false", "no", "off"):
		return False
	if s in ("1", "true", "yes", "on"):
		return True
	return default


def _parse_promo_csv(text: str) -> list[dict]:
	import csv
	import io

	text = cstr(text).lstrip("\ufeff").strip()
	if not text:
		return []
	first = text.splitlines()[0]
	if first.count("\t") > first.count(",") and first.count("\t") > first.count(";"):
		delim = "\t"
	elif first.count(";") > first.count(","):
		delim = ";"
	else:
		delim = ","
	reader = csv.DictReader(io.StringIO(text), delimiter=delim)
	headers = list(reader.fieldnames or [])
	folded = {_fold_header(h): h for h in headers if h}
	known = set(folded) & (_PROMO_CODE_HEADERS | _PROMO_NAME_HEADERS | _PROMO_OFFER_HEADERS | _PROMO_QTY_HEADERS)
	if not known:
		rows = []
		for cells in csv.reader(io.StringIO(text), delimiter=delim):
			cells = [c.strip() for c in cells]
			if not any(cells):
				continue
			rows.append(
				{
					"item_code": cells[0] if cells else "",
					"offer_rate": cells[1] if len(cells) > 1 else "",
					"offer_qty": cells[2] if len(cells) > 2 else "",
				}
			)
		return rows

	def _pick(keys):
		for key in keys:
			if key in folded:
				return folded[key]
		return None

	code_h, name_h = _pick(_PROMO_CODE_HEADERS), _pick(_PROMO_NAME_HEADERS)
	offer_h, qty_h = _pick(_PROMO_OFFER_HEADERS), _pick(_PROMO_QTY_HEADERS)
	out = []
	for raw in reader:
		if not isinstance(raw, dict):
			continue
		out.append(
			{
				"item_code": raw.get(code_h) if code_h else "",
				"name": raw.get(name_h) if name_h else "",
				"offer_rate": raw.get(offer_h) if offer_h else "",
				"offer_qty": raw.get(qty_h) if qty_h else "",
			}
		)
	return out


def _promo_sheet_rows(args: dict) -> list[dict]:
	csv_text = cstr(args.get("csv_text") or "").strip()
	if csv_text:
		return _parse_promo_csv(csv_text)
	rows = _parse_json(args.get("rows"), args.get("rows"))
	if rows is None:
		rows = _parse_json(args.get("promotions"), args.get("promotions"))
	if not isinstance(rows, list):
		return []
	clean = []
	for row in rows:
		if not isinstance(row, dict):
			continue
		clean.append(
			{
				"item_code": row.get("item_code") or row.get("code") or row.get("tag") or row.get("barcode") or "",
				"barcode": row.get("barcode") or "",
				"name": row.get("name") or row.get("item_name") or row.get("producto") or row.get("description") or "",
				"offer_rate": row.get("offer_rate", row.get("oferta", row.get("promo", row.get("rate")))),
				"offer_qty": row.get("offer_qty", row.get("cantidad", row.get("min_qty", row.get("qty")))),
			}
		)
	return clean


def _promotions_screen_rules() -> list[dict]:
	"""Rows Tablas → Promociones shows (selling rules, coupons excluded)."""
	from erpnext.erpnext_integrations.ecommerce_api.api import list_pricing_rules

	payload = list_pricing_rules(include_disabled=1) or {}
	out = []
	for rule in payload.get("rules") or []:
		out.append(
			{
				"name": rule.get("name"),
				"title": rule.get("title"),
				"disable": rule.get("disable"),
				"apply_on": rule.get("apply_on"),
				"item_codes": list(rule.get("applicable_items") or []),
				"rate": rule.get("rate"),
				"min_qty": rule.get("min_qty"),
			}
		)
	return out


def _sync_promotions_plan(args: dict) -> tuple[list[str], dict]:
	"""(issues, details). Nothing is written.

	replace=1 turns off every row on Tablas → Promociones that this sheet does not
	keep. The kept row is the Oferta rule the sheet writes (AT-<item>). Coupons
	are a different list and stay.
	"""
	rows = _promo_sheet_rows(args)
	replace = _sheet_flag(args.get("replace"), True)
	allow_empty = _sheet_flag(args.get("allow_empty"), False)
	issues = []
	if not rows:
		return ["The sheet is empty — pass rows or csv_text. Nothing was turned off."], {}
	if len(rows) > _PROMO_ROW_CAP:
		return [f"At most {_PROMO_ROW_CAP} rows per call ({len(rows)} given)."], {}

	from erpnext.erpnext_integrations.ecommerce_api.api import _airtable_offer_terms, _resolve_rate_rule_offer

	price_list = _default_selling_price_list()
	keep_codes = {}
	on_sheet = []
	for idx, row in enumerate(rows, start=1):
		offer = _sheet_money(row.get("offer_rate"))
		qty_label = cstr(row.get("offer_qty") or "").strip()
		ident = cstr(row.get("item_code") or row.get("barcode") or row.get("name") or "").strip()
		if not ident and offer <= 0:
			continue
		res = _resolve_line(
			{
				"item_code": row.get("item_code"),
				"barcode": row.get("barcode"),
				"name": row.get("name"),
			}
		)
		match = res.get("match")
		confident = bool(match) and not (res.get("needs_review") and res.get("matched_by") == "name")
		if offer > 0 and not confident:
			alts = ", ".join(a["item_code"] for a in (res.get("alternatives") or [])[:3])
			hint = f" (close: {alts})" if alts else ""
			issues.append(f"Row {idx}: '{ident or '?'}' is not a single product{hint} — fix it before anything is turned off")
			continue
		if not match:
			continue
		code = match["item_code"]
		entry = {
			"row": idx,
			"item_code": code,
			"item_name": match.get("item_name"),
			"offer_rate": offer,
			"offer_qty": qty_label or None,
		}
		if offer > 0:
			if code in keep_codes:
				issues.append(
					f"Row {idx}: {code} already has an offer on row {keep_codes[code]} — a product holds one Oferta, keep one row"
				)
				continue
			keep_codes[code] = idx
			entry["action"] = "keep"
			eff = effective_item_price(code, price_list)
			list_rate = flt(eff.price_list_rate) if eff else 0.0
			min_qty, rate, pack_total = _airtable_offer_terms(code, match.get("item_name"), offer, qty_label, list_rate)
			unit, min_qty = _resolve_rate_rule_offer(
				{"rate": rate, "min_qty": min_qty, "rule_description": f"pack_total={pack_total:g}" if pack_total else ""},
				list_rate,
				item_name=match.get("item_name"),
			)
			entry.update(list_rate=list_rate or None, unit_offer=flt(unit, 2), min_qty=min_qty)
			entry["lowers_price"] = bool(list_rate and unit < list_rate)
		else:
			entry["action"] = "not_a_promotion"
		on_sheet.append(entry)

	if issues:
		return issues, {}
	if replace and not keep_codes and not allow_empty:
		return [
			"The sheet has no Oferta / offer price, so nothing would be kept. "
			"Refusing to turn every promotion off. Add the promotions to keep, or pass allow_empty=1 to clear them all."
		], {}

	from erpnext.erpnext_integrations.ecommerce_api.api import _airtable_oferta_rule_name

	keep_names = {_airtable_oferta_rule_name(code) for code in keep_codes}
	turn_off = []
	already_off = 0
	if replace:
		for rule in _promotions_screen_rules():
			if rule.get("name") in keep_names:
				continue
			if cint_rule_off(rule):
				already_off += 1
				continue
			codes = rule.get("item_codes") or []
			turn_off.append(
				{
					"name": rule["name"],
					"title": rule.get("title"),
					"apply_on": rule.get("apply_on"),
					"item_code": codes[0] if codes else None,
					"rate": flt(rule.get("rate")),
					"min_qty": flt(rule.get("min_qty")),
				}
			)

	kept = [r for r in on_sheet if r["action"] == "keep"]
	no_effect = [r["item_code"] for r in kept if not r["lowers_price"]]
	summary = (
		f"Keep {len(kept)} promotion(s) from the sheet. "
		f"Turn off {len(turn_off)} on Tablas → Promociones that are not on it."
		if replace
		else f"Update {len(kept)} promotion(s) from the sheet. Other promotions stay."
	)
	return [], {
		"replace": replace,
		"screen": "Tablas → Promociones",
		"summary": summary
		+ (f" {len(no_effect)} offer(s) do not lower the price, so nobody gets them: tell the user." if no_effect else ""),
		"no_effect": no_effect,
		"kept": kept[:_PROMO_PREVIEW_CAP],
		"kept_count": len(kept),
		"turn_off": turn_off[:_PROMO_PREVIEW_CAP],
		"turn_off_count": len(turn_off),
		"turn_off_names": [row["name"] for row in turn_off],
		"turn_off_item_codes": [row.get("item_code") for row in turn_off],
		"already_off": already_off,
		"untouched": "Coupons stay (separate list). Every other Promociones row not written by this sheet is turned off.",
	}


def cint_rule_off(rule) -> bool:
	from frappe.utils import cint

	return bool(cint((rule or {}).get("disable")))


def _apply_sync_promotions(args: dict) -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_airtable_oferta_rule_name,
		_promo_style_from_rule,
		_upsert_airtable_oferta_promotion,
	)

	issues, details = _sync_promotions_plan(args)
	if issues:
		frappe.throw("; ".join(issues))
	rows = _promo_sheet_rows(args)
	created = updated = disabled_on_sheet = 0
	keep_codes = set()
	for row in rows:
		offer = _sheet_money(row.get("offer_rate"))
		res = _resolve_line(
			{"item_code": row.get("item_code"), "barcode": row.get("barcode"), "name": row.get("name")}
		)
		match = res.get("match")
		if not match or (res.get("needs_review") and res.get("matched_by") == "name"):
			continue
		code = match["item_code"]
		if offer <= 0:
			continue
		keep_codes.add(code)
		eff = effective_item_price(code, _default_selling_price_list())
		action = _upsert_airtable_oferta_promotion(
			code,
			match.get("item_name"),
			offer,
			row.get("offer_qty"),
			# A pack offer ("3x") stays one: the sheet has no column for it.
			promo_style=_promo_style_from_rule(
				{"rule_description": frappe.db.get_value("Pricing Rule", _airtable_oferta_rule_name(code), "rule_description")}
			),
			unit_list_rate=flt(eff.price_list_rate) if eff else None,
		)
		if action == "created":
			created += 1
		elif action == "updated":
			updated += 1
		elif action == "disabled":
			disabled_on_sheet += 1

	turned_off = []
	if details.get("replace"):
		keep_names = {_airtable_oferta_rule_name(code) for code in keep_codes}
		for rule in _promotions_screen_rules():
			if rule.get("name") in keep_names or cint_rule_off(rule):
				continue
			# set_pricing_rule_disabled commits one by one; here it is all or nothing.
			frappe.db.set_value("Pricing Rule", rule["name"], "disable", 1)
			turned_off.append(rule["name"])
	frappe.db.commit()
	return {
		"created": created,
		"updated": updated,
		"disabled_on_sheet": disabled_on_sheet,
		"turned_off": turned_off,
		"turned_off_count": len(turned_off),
		"kept_item_codes": sorted(keep_codes),
	}


def _match_supplier(label: str) -> tuple[str | None, str, list[str]]:
	"""(supplier name | None, action match|create|missing, candidate names)."""
	import re
	import unicodedata

	label = " ".join(cstr(label or "").split())
	if not label:
		return None, "missing", []
	exact = frappe.db.sql(
		"""
		SELECT name FROM `tabSupplier`
		WHERE LOWER(TRIM(supplier_name)) = %s OR LOWER(TRIM(name)) = %s
		LIMIT 1
		""",
		(label.lower(), label.lower()),
	)
	if exact:
		return exact[0][0], "match", []

	folded = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode().lower()
	words = [
		w
		for w in re.sub(r"[^a-z0-9]+", " ", folded).split()
		if len(w) >= 4 and w not in {"srl", "sa", "sas", "sociedad", "limitada"}
	]
	if not words:
		return None, "missing", []
	or_filters = [["supplier_name", "like", f"%{w}%"] for w in words[:4]]
	hits = frappe.get_all(
		"Supplier",
		or_filters=or_filters,
		fields=["name", "supplier_name"],
		limit_page_length=8,
		ignore_permissions=True,
	)
	names = []
	for hit in hits:
		shown = cstr(hit.supplier_name or hit.name).strip()
		if shown not in names:
			names.append(shown)
	if len(names) == 1:
		return hits[0].name, "match", []
	return None, "missing", names


def _reception_files(args: dict) -> tuple[list[dict], list[str]]:
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import _decode_upload_b64

	raw = _parse_json(args.get("files"), args.get("files"))
	if raw in (None, ""):
		return [], []
	if isinstance(raw, dict):
		raw = [raw]
	if not isinstance(raw, list):
		return [], ["files must be a list of {file_name, content_b64}"]
	if len(raw) > _RECEPTION_FILE_CAP:
		return [], [f"At most {_RECEPTION_FILE_CAP} photos per reception"]
	files, issues = [], []
	for idx, row in enumerate(raw, start=1):
		if not isinstance(row, dict):
			issues.append(f"File {idx} must be an object")
			continue
		name = cstr(row.get("file_name") or "").strip() or f"entrega-{idx}.jpg"
		try:
			blob = _decode_upload_b64(row.get("content_b64"))
		except Exception:
			issues.append(f"File {idx} ({name}) is not valid base64")
			continue
		if not blob:
			issues.append(f"File {idx} ({name}) is empty")
			continue
		if len(blob) > _RECEPTION_FILE_BYTES:
			issues.append(f"File {idx} ({name}) is over 8 MB")
			continue
		files.append({"file_name": name, "content_b64": row.get("content_b64"), "bytes": len(blob)})
	return files, issues


def _reception_plan(args: dict) -> tuple[list[str], dict]:
	"""(issues, details) for a goods reception read off a delivery photo. Writes nothing."""
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import resolve_default_warehouse

	issues = []
	supplier_label = cstr(args.get("supplier") or "").strip()
	supplier, action, candidates = _match_supplier(supplier_label)
	create_supplier = _sheet_flag(args.get("create_supplier"), False)
	if not supplier_label:
		issues.append("supplier is required — read it from the delivery note")
	elif not supplier and create_supplier:
		action = "create"
	elif not supplier:
		extra = f" Close matches: {', '.join(candidates)}." if candidates else ""
		issues.append(
			f"Supplier '{supplier_label}' was not found.{extra} Confirm the name or pass create_supplier=1."
		)

	reference = cstr(args.get("reference") or args.get("remito") or "").strip()
	if not reference:
		issues.append("reference is required (remito or factura number on the photo) so the same delivery is not received twice")

	warehouse = resolve_default_warehouse(args.get("warehouse"))
	if not warehouse:
		issues.append("No warehouse — pass warehouse=<depósito name>")

	lines_in = _parse_json(args.get("lines"), args.get("lines"))
	if lines_in is None:
		lines_in = _parse_json(args.get("items"), args.get("items"))
	if not isinstance(lines_in, list) or not lines_in:
		issues.append("lines must be a non-empty list of {item_code|barcode|name, qty, unit_cost?}")
		lines_in = []
	elif len(lines_in) > MAX_RESOLVE_LINES:
		issues.append(f"At most {MAX_RESOLVE_LINES} lines per reception")
		lines_in = []

	resolved = []
	for idx, row in enumerate(lines_in, start=1):
		if not isinstance(row, dict):
			issues.append(f"Line {idx} must be an object")
			continue
		qty = flt(row.get("qty") if row.get("qty") not in (None, "") else row.get("cantidad"))
		if qty <= 0:
			issues.append(f"Line {idx}: qty must be > 0")
			continue
		res = _resolve_line(
			{
				"item_code": row.get("item_code") or row.get("code"),
				"barcode": row.get("barcode"),
				"name": row.get("name") or row.get("item_name") or row.get("description"),
			}
		)
		match = res.get("match")
		name_guess = res.get("needs_review") and res.get("matched_by") == "name"
		if not match or name_guess or (res.get("needs_review") and res.get("matched_by") not in ("item_code", "barcode")):
			ident = cstr(row.get("item_code") or row.get("name") or row.get("barcode") or "?").strip()
			alts = ", ".join(a["item_code"] for a in (res.get("alternatives") or [])[:3])
			hint = f" (close: {alts})" if alts else ""
			issues.append(f"Line {idx}: '{ident}' is not a single product{hint}")
			continue
		cost_raw = row.get("unit_cost", row.get("cost", row.get("rate")))
		resolved.append(
			{
				"line": idx,
				"item_code": match["item_code"],
				"item_name": match.get("item_name"),
				"qty": qty,
				"unit_cost": _sheet_money(cost_raw) if cost_raw not in (None, "") else 0.0,
				"stock_uom": match.get("stock_uom"),
			}
		)

	files, file_issues = _reception_files(args)
	issues.extend(file_issues)
	if issues:
		return issues, {}
	summary = (
		f"Receive {len(resolved)} line(s) from {supplier or supplier_label} "
		f"into {warehouse}, ref {reference}."
	)
	return [], {
		"summary": summary,
		"supplier": supplier or supplier_label,
		"supplier_action": action,
		"reference": reference,
		"warehouse": warehouse,
		"lines": resolved,
		"files": [{"file_name": f["file_name"], "bytes": f["bytes"]} for f in files],
		"posts": "Material receipt (stock in) and a Compra. Photos are attached to that Compra.",
	}


def _apply_create_reception(args: dict) -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.api import commit_receiving_session
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import attach_po_file

	issues, details = _reception_plan(args)
	if issues:
		frappe.throw("; ".join(issues))
	supplier = details["supplier"]
	if details.get("supplier_action") == "create":
		from erpnext.erpnext_integrations.ecommerce_api.api import _get_or_create_named_supplier

		supplier = _get_or_create_named_supplier(supplier)
	canonical = {
		"supplier": supplier,
		"reference": details["reference"],
		"warehouse": details["warehouse"],
		"lines": [
			{"item_code": line["item_code"], "qty": line["qty"], "unit_cost": line["unit_cost"]}
			for line in details["lines"]
		],
	}
	session_id = "mcp-recv-" + hashlib.sha256(
		json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
	).hexdigest()
	result = commit_receiving_session(
		session_id=session_id,
		reference=details["reference"],
		supplier=supplier,
		warehouse=details["warehouse"],
		lines=canonical["lines"],
		draft_items=[],
		create_purchase_order=1,
	)
	result = result or {}
	attached = []
	po_name = cstr(result.get("purchase_order") or "").strip()
	files, _file_issues = _reception_files(args)
	if po_name and files and not result.get("already_exists"):
		for file_row in files:
			try:
				saved = attach_po_file(
					name=po_name,
					file_name=file_row["file_name"],
					content_b64=file_row["content_b64"],
					is_private=1,
					create_documentos=1,
				)
				attached.append({"file_name": saved.get("file_name"), "file_url": saved.get("file_url")})
			except Exception:
				frappe.log_error(frappe.get_traceback(), "mcp reception attach photo")
	return {
		"stock_entry": result.get("stock_entry_id"),
		"purchase_order": po_name or None,
		"lot_names": result.get("lot_names") or [],
		"already_exists": 1 if result.get("already_exists") else 0,
		"supplier": supplier,
		"warehouse": details["warehouse"],
		"reference": details["reference"],
		"lines": canonical["lines"],
		"files": attached,
	}


def _workflow_catalog() -> list[dict]:
	"""Actions the tables and ops screens already run.

	A workflow is that screen's button, calling the same Python function.
	Opening the underlying DocType for a generic patch is a different, narrower
	path (simple field edits). Money and stock documents stay closed there;
	their screens are workflows. A new screen is added by a row in
	``_SCREEN_ACTIONS`` plus a runner — not by a new MCP protocol.
	"""
	rows = [
		{
			"name": "classify_document",
			"doctype": ARCHIVE_DOCTYPE,
			"description": (
				"Classify a Documentos inbox row (queue or draft): kind, title, dates, amount, party, "
				"reference, notes, related tags. The row always stays a DRAFT — a person confirms it in "
				"Revisar → Documentos; nothing is paid or posted (Contabilizar) from here."
			),
			"args_schema": _CLASSIFY_SCHEMA,
		},
		{
			"name": "attach_purchase_invoice",
			"doctype": "Purchase Order",
			"description": (
				"Attach a supplier invoice file (PDF/PNG/…) to an existing Purchase Order and a "
				"Documentos twin (family compras). Optional supplier_invoice_ref. Does NOT create "
				"a Purchase Invoice — paper + PO metadata only. Preview first."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"purchase_order": {"type": "string", "description": "PO name if known"},
					"supplier": {"type": "string", "description": "Search open POs when PO is unknown"},
					"supplier_invoice_ref": {"type": "string"},
					"file_name": {"type": "string"},
					"content_b64": {"type": "string", "description": "Base64 file (pdf / png / jpg / …)"},
					"notes": {"type": "string"},
					"create_documentos": {
						"type": "integer",
						"description": "1 (default) also attach a Documentos twin",
					},
				},
				"required": ["file_name", "content_b64"],
			},
		},
		{
			"name": "create_order",
			"doctype": "Sales Order",
			"description": (
				"Create a Pedido (Sales Order in the Órdenes pipeline) in one step — same path as the "
				"catalog/Operaciones create. Lines without a rate get the price the shop charges: price list "
				"plus active promotions (rate_source=promotion). Lines with a rate keep it (copying a "
				"PDF/quote exactly). apply_promotions=0 uses the plain list price. initial_status Orden submits it. "
				"The preview prices every line and flags unknown items."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"customer": {"type": "string", "description": "Customer name; omit for Consumidor Final"},
					"items": {"type": "array", "items": _ORDER_LINE_SCHEMA},
					"initial_status": {"type": "string", "enum": ["Consulta", "Orden"]},
					"delivery_date": {"type": "string", "description": "YYYY-MM-DD; default next business day"},
					"price_list": {"type": "string"},
					"notes": {"type": "string"},
					"apply_promotions": {"type": "boolean", "description": "Default 1"},
				},
				"required": ["items"],
			},
		},
		{
			"name": "create_driver",
			"doctype": "Driver",
			"description": (
				"Create a driver the way the dispatcher does: an Employee (listed in Employees, "
				"group driver) plus the linked Driver used for trips. Pass driver=<HR-DRI-…> instead "
				"of creating to attach an Employee to an existing Driver that has none."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"full_name": {"type": "string", "description": "First and last name"},
					"cell_number": {"type": "string"},
					"company": {"type": "string"},
					"driver": {"type": "string", "description": "Existing Driver with no Employee to repair"},
				},
				"required": [],
			},
		},
		{
			"name": "save_employee",
			"doctype": "Employee",
			"description": (
				"Create an employee (no name) or update one (name=HR-EMP-…) through the Employees page "
				"save: defaults for mandatory HR fields, a new ops PIN, and staff groups by title "
				"(ventas / sales, caja, repositor, driver, admin). groups REPLACES that employee's "
				"groups — the preview shows current → new. Does not create a login. For a driver use "
				"create_driver (it also creates the Driver record)."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"name": {"type": "string", "description": "Existing Employee to update; omit to create"},
					"first_name": {"type": "string"},
					"last_name": {"type": "string"},
					"employee_name": {"type": "string", "description": "Full name (alternative to first/last)"},
					"groups": {"type": "array", "items": {"type": "string"}},
					"cell_number": {"type": "string"},
					"designation": {"type": "string"},
					"company": {"type": "string"},
					"status": {"type": "string", "enum": ["Active", "Inactive", "Left"]},
				},
				"required": [],
			},
		},
		{
			"name": "reprice_order",
			"doctype": "Sales Order",
			"description": (
				"Reset every line rate of a Pedido (draft or submitted, no cancel) to the current "
				"price-list price. This removes promotion prices (the preview says which lines have an active "
				"one); the order's discount stays. The preview lists each line's current → new rate and the new total."
			),
			"args_schema": {
				"type": "object",
				"properties": {"name": {"type": "string"}, "price_list": {"type": "string"}},
				"required": ["name"],
			},
		},
		{
			"name": "update_order_lines",
			"doctype": "Sales Order",
			"description": (
				"Replace the lines of a Pedido (draft or submitted, no cancel). Send the FULL new list: "
				"lines not included are removed. A line without rate keeps its current rate, or gets the "
				"shop price (list + active promotions) if it is new. The order's discount stays unless "
				"additional_discount_amount is sent (0 removes it)."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"name": {"type": "string"},
					"items": {"type": "array", "items": _ORDER_LINE_SCHEMA},
					"additional_discount_amount": {"type": "number"},
				},
				"required": ["name", "items"],
			},
		},
		{
			"name": "set_preorder_status",
			"doctype": "Sales Order",
			"description": (
				"Move a guest preorder (Sales Order) through the pipeline: "
				+ " → ".join(_PREORDER_STATUSES)
				+ ". Wraps the same status machine the Órdenes table uses."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"name": {"type": "string", "description": "Sales Order name"},
					"target_status": {"type": "string", "enum": _PREORDER_STATUSES},
					"source": {"type": "string", "enum": ["armado", "remito", "tms_claim", "tms_pod"]},
				},
				"required": ["name", "target_status"],
			},
		},
		{
			"name": "convert_lead",
			"doctype": "Lead",
			"description": (
				"Convert a Preventa Lead into a Customer (wraps convert_lead_to_customer). The site's "
				"conversion checklist may require customer_type / tax_id / customer_group — the preview "
				"lists anything missing under 'issues'."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"lead": {"type": "string"},
					"customer_group": {"type": "string"},
					"customer_type": {"type": "string"},
					"tax_id": {"type": "string"},
				},
				"required": ["lead"],
			},
		},
		{
			"name": "assign_customer_seller",
			"doctype": "Customer",
			"description": "Set the assigned seller(s) (ERP users) for a Customer; first seller becomes account_manager.",
			"args_schema": {
				"type": "object",
				"properties": {
					"customer": {"type": "string"},
					"sellers": {"type": "array", "items": {"type": "string"}},
				},
				"required": ["customer", "sellers"],
			},
		},
		{
			"name": "mark_stop_outcome",
			"doctype": "Delivery Trip",
			"description": (
				"Record a delivery stop outcome (Delivered / Partial / Not Home / Refused / Pending) "
				"with recipient, notes and optionally signature — same rules as the MATs admin editor."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"trip_name": {"type": "string"},
					"stop_idx": {"type": "integer"},
					"outcome": {"type": "string"},
					"recipient_name": {"type": "string"},
					"recipient_id_number": {"type": "string"},
					"notes": {"type": "string"},
					"amount_collected": {"type": "number"},
					"payment_method": {"type": "string"},
				},
				"required": ["trip_name", "stop_idx", "outcome"],
			},
		},
		{
			"name": "sync_promotions",
			"doctype": "Pricing Rule",
			"description": (
				"Same list as Tablas → Promociones. Pass rows "
				"[{item_code|barcode|name, offer_rate, offer_qty}] or csv_text (Excel saved as CSV; "
				"columns Oferta / Cantidad / TAG or Producto). replace=1 (default) turns OFF every "
				"promotion on that screen that this sheet does not write. The sheet writes the Oferta "
				"rule (AT-<item>) through the same upsert the catalog uses, and turns the others off "
				"with set_pricing_rule_disabled — the screen's own toggle. Coupons stay (separate list). "
				"A sheet with no Oferta prices is refused unless allow_empty=1. One row per product. "
				"The preview says which offers do not lower the price (lowers_price=false)."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"rows": {"type": "array", "description": "Promotions to keep"},
					"csv_text": {"type": "string", "description": "Whole CSV/TSV. Used instead of rows when set."},
					"replace": {
						"type": "boolean",
						"description": "1 (default): turn off catalog Oferta rules that are not on the sheet",
					},
					"allow_empty": {
						"type": "boolean",
						"description": "1: allow a sheet with zero offers to turn every catalog promotion off",
					},
				},
				"required": [],
			},
		},
		{
			"name": "create_reception",
			"doctype": "Purchase Order",
			"description": (
				"Same commit as the Receiving screen. Post a recepción from a delivery photo "
				"uploaded in chat: supplier, remito/factura number, and lines read off the image. "
				"Calls commit_receiving_session (Material Receipt + Compra) and attaches the photo "
				"to the Compra. One delivery = one call. The same supplier + reference + lines is "
				"received only once. Preview shows every line before stock moves. Do not create a "
				"Stock Entry directly — that document is view-only; this screen action is the write."
			),
			"args_schema": {
				"type": "object",
				"properties": {
					"supplier": {"type": "string", "description": "Name printed on the delivery"},
					"reference": {"type": "string", "description": "Remito or factura number"},
					"warehouse": {"type": "string", "description": "Defaults to the shop depósito"},
					"create_supplier": {
						"type": "boolean",
						"description": "1 only after the user confirms a supplier that does not exist yet",
					},
					"lines": {
						"type": "array",
						"description": "{item_code|barcode|name, qty, unit_cost?}",
					},
					"files": {
						"type": "array",
						"description": "Optional photos {file_name, content_b64} attached to the Compra",
					},
				},
				"required": ["supplier", "reference", "lines"],
			},
		},
	]
	for row in rows:
		screen, same_as = _SCREEN_ACTIONS.get(row["name"], ("", ""))
		row["screen"] = screen
		row["same_as"] = same_as
	return rows


# Screen the user already has → the function that screen's button calls.
# list_workflows advertises both. Generic DocType edit is not a substitute.
_PRICE_WORKFLOWS = {"create_order", "reprice_order", "update_order_lines", "sync_promotions"}

_SCREEN_ACTIONS = {
	"classify_document": ("Tablas → Documentos", "archivo_api.classify_archivo_entry"),
	"attach_purchase_invoice": ("Tablas → Compras", "buying_api.attach_po_file"),
	"create_order": ("Tablas → Pedidos", "create_guest_preorder"),
	"create_driver": ("Logística → Choferes", "tms quick-create driver"),
	"save_employee": ("Tablas → Empleados", "employee_api.save_employee"),
	"reprice_order": ("Tablas → Pedidos", "reprice_guest_preorder_from_price_list"),
	"update_order_lines": ("Tablas → Pedidos", "update_guest_preorder_items"),
	"set_preorder_status": ("Tablas → Pedidos", "set_guest_preorder_status"),
	"convert_lead": ("Tablas → CRM", "convert_lead_to_customer"),
	"assign_customer_seller": ("Tablas → CRM", "set customer sellers"),
	"mark_stop_outcome": ("Logística → Viajes", "tms_api.admin_record_stop_outcome"),
	"sync_promotions": ("Tablas → Promociones", "list_pricing_rules + set_pricing_rule_disabled"),
	"create_reception": ("Recepción", "commit_receiving_session"),
}


def _order_lines_arg(args: dict) -> list[dict]:
	items = _parse_json(args.get("items"), args.get("items"))
	if not isinstance(items, list) or not items:
		frappe.throw(_("items must be a non-empty list of {item_code, qty, rate?}"))
	for row in items:
		if not isinstance(row, dict) or not cstr(row.get("item_code")).strip():
			frappe.throw(_("Every line needs an item_code"))
	return items


def _guest_preorder(name: str):
	from erpnext.erpnext_integrations.ecommerce_api.api import _is_guest_preorder_sales_order

	if not name or not frappe.db.exists("Sales Order", name):
		frappe.throw(_("Sales Order {0} not found").format(name), frappe.DoesNotExistError)
	frappe.flags.ignore_permissions = True
	so = frappe.get_doc("Sales Order", name)
	frappe.flags.ignore_permissions = False
	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("{0} is not a Pedido (not created through the order pipeline)").format(name))
	if so.docstatus == 2:
		frappe.throw(_("{0} is cancelled (Archivado)").format(name))
	return so


def _priced_lines(
	items: list[dict], price_list: str, current: dict | None = None, *, promotions: bool = True
):
	"""Resolve + price lines the way the apply will. Returns (lines, total, issues).

	``current``: item_code → Sales Order Item already on the order (keeps its rate).
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_is_weight_sell_uom,
		_item_codes_for_barcode,
		promo_net_rates,
	)

	current = current or {}
	lines, issues, seen = [], [], {}
	for idx, row in enumerate(items, start=1):
		raw = cstr(row.get("item_code")).strip()
		code = raw if frappe.db.exists("Item", raw) else next(iter(_item_codes_for_barcode(raw) or []), None)
		if not code:
			issues.append(f"Line {idx}: item {raw} not found (use resolve_items)")
			continue
		if code in seen:
			issues.append(
				f"Line {idx}: {code} is already on line {seen[code]} — an order holds one line per product, send the total qty once"
			)
			continue
		seen[code] = idx
		qty = flt(row.get("qty", 1))
		if qty <= 0:
			issues.append(f"Line {idx}: qty must be > 0")
		eff = effective_item_price(code, price_list)
		list_rate = flt(eff.price_list_rate) if eff else None
		old = current.get(code)
		if row.get("rate") not in (None, ""):
			rate, source = flt(row.get("rate"), 2), "given"
		elif old is not None and flt(old.rate) > 0:
			rate, source = flt(old.rate), "kept"
		else:
			rate, source = list_rate, "price_list"
		if flt(rate) < 0:
			issues.append(f"Line {idx}: {code} has a negative rate")
		elif not rate:
			issues.append(f"Line {idx}: {code} has no price on {price_list} — pass a rate")
		item = frappe.db.get_value("Item", code, ["item_name", "stock_uom"], as_dict=True)
		line = {
			"line": idx,
			"item_code": code,
			"item_name": item.item_name,
			"qty": qty,
			"rate": flt(rate),
			"rate_source": source,
			"price_list_rate": list_rate,
		}
		if _is_weight_sell_uom(cstr(row.get("uom") or (old.uom if old else None) or item.stock_uom)):
			# Billed $/kg × measured kg: 0 until the line is weighed. A reading is for a given qty.
			kg = flt(old.total_weight) if old and flt(old.qty) == qty else 0.0
			line.update(billed_by="kg", measured_kg=kg)
			if old and flt(old.total_weight) and not kg:
				line["note"] = "qty changed — must be weighed again"
		lines.append(line)

	listed = [l for l in lines if l["rate_source"] == "price_list" and l["rate"] > 0 and l["qty"] > 0]
	if promotions and listed:
		for code, hit in promo_net_rates(listed, price_list).items():
			line = next(l for l in listed if l["item_code"] == code)
			line.update(rate=hit["rate"], rate_source="promotion", promotion=hit["promo"], promotion_label=hit["label"])
	for line in lines:
		line["amount"] = flt(line.get("measured_kg", line["qty"]) * line["rate"], 2)
	return lines, flt(sum(l["amount"] for l in lines), 2), issues


def _order_items_payload(lines: list[dict], src_rows: list[dict]) -> list[dict]:
	"""What create / update receive for lines priced by ``_priced_lines`` (no issues → same order)."""
	out = []
	for line, src in zip(lines, src_rows, strict=True):
		item = {"item_code": line["item_code"], "qty": line["qty"], "rate": line["rate"]}
		if src.get("uom"):
			item["uom"] = src["uom"]
		if line.get("measured_kg"):
			item["total_weight"] = line["measured_kg"]
		out.append(item)
	return out


def _update_order_discount(args: dict, so) -> float:
	from erpnext.erpnext_integrations.ecommerce_api.api import _so_doc_discount_amount

	raw = args.get("additional_discount_amount")
	return _so_doc_discount_amount(so) if raw in (None, "") else flt(raw)


def _driver_args(args: dict) -> tuple[str | None, str, list[str]]:
	"""(existing driver to repair | None, full_name, issues) for create_driver."""
	issues = []
	driver = cstr(args.get("driver") or "").strip() or None
	full_name = " ".join(cstr(args.get("full_name") or "").split())
	if driver:
		row = frappe.db.get_value("Driver", driver, ["full_name", "employee"], as_dict=True)
		if not row:
			issues.append(f"Driver {driver} not found")
		elif row.employee:
			issues.append(f"Driver {driver} is already linked to Employee {row.employee}")
		else:
			full_name = full_name or cstr(row.full_name).strip()
	elif not full_name:
		issues.append("full_name is required (or driver=<existing Driver> to repair)")
	elif frappe.db.exists("Driver", {"full_name": full_name}):
		issues.append(f"A driver named {full_name} already exists (search_records doctype=Driver)")
	company = cstr(args.get("company") or "").strip()
	if company and not frappe.db.exists("Company", company):
		issues.append(f"Company {company} not found")
	return driver, full_name, issues


_EMPLOYEE_ARGS = {"name", "first_name", "last_name", "employee_name", "groups", "cell_number", "designation", "company", "status"}


def _employee_groups_of(employee: str) -> list[str]:
	return sorted(
		set(
			frappe.get_all(
				"Employee Group Table", filters={"employee": employee}, pluck="parent", ignore_permissions=True
			)
		)
	)


def _resolve_staff_groups(raw) -> tuple[list[str], list[str]]:
	"""Group titles/names → Employee Group names (same aliases as the Employees page)."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _find_employee_group_by_title

	alias = {"sales": "ventas", "vendedor": "ventas", "vendedores": "ventas", "chofer": "driver"}
	resolved, unknown = [], []
	for g in _parse_json(raw, raw) or []:
		title = cstr(g).strip()
		if not title:
			continue
		lookup = alias.get(title.lower(), title)
		hit = (
			(frappe.db.exists("Employee Group", title) and title)
			or _find_employee_group_by_title(lookup)
			or (frappe.db.exists("Employee Group", lookup) and lookup)
		)
		(resolved if hit else unknown).append(hit or title)
	return sorted(set(resolved)), unknown


def _employee_args(args: dict) -> tuple[list[str], dict]:
	"""(issues, details) for save_employee — shared by preview and apply."""
	issues = []
	extra = set(args) - _EMPLOYEE_ARGS
	if extra:
		issues.append(f"Unknown args: {', '.join(sorted(extra))}")
	name = cstr(args.get("name") or "").strip() or None
	full = " ".join(
		(cstr(args.get("employee_name")) or f"{cstr(args.get('first_name'))} {cstr(args.get('last_name'))}").split()
	)
	details = {"action": "update" if name else "create", "employee": name, "employee_name": full or None}
	if name:
		if not frappe.db.exists("Employee", name):
			issues.append(f"Employee {name} not found")
		else:
			details["employee_name"] = full or frappe.db.get_value("Employee", name, "employee_name")
			details["current_groups"] = _employee_groups_of(name)
	elif not full:
		issues.append("first_name / employee_name is required to create an employee")
	elif frappe.db.exists("Employee", {"employee_name": full, "status": "Active"}):
		issues.append(f"An active employee named {full} already exists — pass name=HR-EMP-… to update it")
	if "groups" in args:
		groups, unknown = _resolve_staff_groups(args.get("groups"))
		if unknown:
			issues.append(f"Unknown group(s): {', '.join(unknown)} (list_records doctype=Employee Group)")
		details["groups"] = groups
	company = cstr(args.get("company") or "").strip()
	if company and not frappe.db.exists("Company", company):
		issues.append(f"Company {company} not found")
	for key in ("cell_number", "designation", "company", "status"):
		if args.get(key) not in (None, ""):
			details[key] = args.get(key)
	if not name:
		details["also"] = "new ops PIN; HR defaults (gender, date_of_birth, date_of_joining=today)"
	return issues, details


def _workflow_preview(name: str, args: dict) -> tuple[list[str], dict | None]:
	"""(issues, details) shown at preview time so the user sees exactly what applies."""
	if name == "save_employee":
		return _employee_args(args)
	if name == "create_driver":
		driver, full_name, issues = _driver_args(args)
		company = cstr(args.get("company") or "").strip() or frappe.defaults.get_user_default("Company")
		return issues, {
			"action": "link_employee_to_existing_driver" if driver else "create_employee_and_driver",
			"driver": driver,
			"employee_name": full_name,
			"company": company,
			"employee_group": "driver",
			"cell_number": cstr(args.get("cell_number") or "").strip() or None,
		}
	if name == "create_order":
		pl = cstr(args.get("price_list") or "").strip() or _default_selling_price_list()
		issues = []
		customer = cstr(args.get("customer") or "").strip()
		if customer and not frappe.db.exists("Customer", customer):
			issues.append(f"Customer {customer} not found (search_records doctype=Customer)")
		if not frappe.db.get_value("Price List", pl, "selling"):
			return [f"{pl} is not a selling price list"], None
		lines, total, line_issues = _priced_lines(
			_order_lines_arg(args), pl, promotions=_sheet_flag(args.get("apply_promotions"), True)
		)
		return issues + line_issues, {
			"customer": customer or "Consumidor Final",
			"initial_status": args.get("initial_status") or "Consulta",
			"price_list": pl,
			"lines": lines,
			"estimated_total": total,
		}
	if name == "reprice_order":
		so = _guest_preorder(cstr(args.get("name")))
		pl = cstr(args.get("price_list") or "").strip() or so.selling_price_list or _default_selling_price_list()
		from erpnext.erpnext_integrations.ecommerce_api.api import (
			_guest_preorder_line_amount,
			_so_doc_discount_amount,
			promo_net_rates,
		)

		lines, listed = [], []
		for row in so.items:
			eff = effective_item_price(row.item_code, pl)
			new = flt(eff.price_list_rate) if eff else 0
			priced = frappe._dict(row.as_dict())
			priced.rate = new or flt(row.rate)
			priced.amount = flt(priced.rate) * flt(row.qty)
			if new and flt(row.qty) > 0:
				listed.append({"item_code": row.item_code, "qty": flt(row.qty), "rate": new})
			lines.append(
				{
					"item_code": row.item_code,
					"item_name": row.item_name,
					"qty": flt(row.qty),
					"from_rate": flt(row.rate),
					"to_rate": priced.rate,
					"to_amount": flt(_guest_preorder_line_amount(priced), 2),
					"note": None if new else "no price on list — unchanged",
				}
			)
		promos = promo_net_rates(listed, pl) if listed else {}
		for line in lines:
			hit = promos.get(line["item_code"])
			if hit:
				line["promotion_rate"] = hit["rate"]
				line["note"] = (
					f"promotion {hit['promo']} is active: the shop charges {hit['rate']:g}. "
					"Repricing sets the list price; use update_order_lines with this rate to keep the promotion"
				)
		new_total = flt(sum(line["to_amount"] for line in lines), 2)
		discount = _so_doc_discount_amount(so)
		return [], {
			"order": so.name,
			"price_list": pl,
			"lines": lines,
			"from_total": flt(so.grand_total),
			"to_total_before_discount": new_total,
			"discount": discount,
			"to_total": max(0.0, flt(new_total - discount, 2)),
		}
	if name == "update_order_lines":
		so = _guest_preorder(cstr(args.get("name")))
		current = {row.item_code: row for row in so.items}
		lines, total, issues = _priced_lines(
			_order_lines_arg(args), so.selling_price_list or _default_selling_price_list(), current
		)
		discount = _update_order_discount(args, so)
		if discount < 0 or discount > total:
			issues.append(f"The discount ({discount:g}) must be between 0 and the lines total ({total:g})")
		new_codes = {line["item_code"] for line in lines}
		return issues, {
			"order": so.name,
			"from_lines": [
				{"item_code": r.item_code, "item_name": r.item_name, "qty": flt(r.qty), "rate": flt(r.rate)} for r in so.items
			],
			"to_lines": lines,
			"removed": [code for code in current if code not in new_codes],
			"from_total": flt(so.grand_total),
			"to_total_before_discount": total,
			"discount": discount,
			"discount_source": "kept" if args.get("additional_discount_amount") in (None, "") else "given",
			"coupon_code": so.get("coupon_code") or None,
			"to_total": max(0.0, flt(total - discount, 2)),
		}
	if name == "classify_document":
		from erpnext.erpnext_integrations.ecommerce_api import archivo_api

		changes = {k: v for k, v in args.items() if k != "name"}
		try:
			archivo_api.validate_archivo_classification(args.get("name"), changes)
		except frappe.DoesNotExistError:
			raise
		except Exception as e:
			return [cstr(e)], None
		current = archivo_api.get_archivo_entry(args.get("name"))
		diff = [
			{"field": k, "from": _json_safe(current.get(k)), "to": _json_safe(v)}
			for k, v in changes.items()
			if _json_safe(current.get(k)) != _json_safe(v)
		]
		if current.get("workflow_status") != "draft":
			diff.append({"field": "workflow_status", "from": current.get("workflow_status"), "to": "draft"})
		return [], {
			"document": args.get("name"),
			"title": current.get("title"),
			"changes": diff,
			"after_apply": "Stays a draft (Borrador) until a person confirms it in Revisar → Documentos.",
		}
	if name == "attach_purchase_invoice":
		return _attach_purchase_invoice_preview(args)
	if name == "sync_promotions":
		return _sync_promotions_plan(args)
	if name == "create_reception":
		return _reception_plan(args)
	return _workflow_preview_issues(name, args), None


def _workflow_preview_issues(name: str, args: dict) -> list[str]:
	"""Problems the apply would hit, surfaced at preview time so the agent can
	ask the user for them before requesting approval."""
	if name != "convert_lead":
		return []
	from erpnext.erpnext_integrations.ecommerce_api.preventa_api import LEAD_FIELD_MAP, _load_preventa_settings

	lead = args.get("lead")
	if not frappe.db.exists("Lead", lead):
		return [f"Lead {lead} not found"]
	provided = {k: args.get(k) for k in ("customer_type", "tax_id", "customer_group")}
	missing = []
	for fid in _load_preventa_settings().get("conversion_checklist") or []:
		if fid in provided:
			if not provided[fid]:
				missing.append(fid)
		elif not frappe.db.get_value("Lead", lead, LEAD_FIELD_MAP.get(fid, fid)):
			missing.append(fid)
	return [f"Missing required field(s) to convert: {', '.join(missing)}"] if missing else []


def _run_create_driver(args: dict) -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _set_employee_groups
	from erpnext.erpnext_integrations.ecommerce_api.tms_api import (
		_ensure_driver_staff_group,
		_insert_driver_with_employee,
		_insert_employee_for_driver,
	)

	driver, full_name, issues = _driver_args(args)
	if issues:
		frappe.throw("; ".join(issues))
	company = cstr(args.get("company") or "").strip() or None
	cell = cstr(args.get("cell_number") or "").strip() or None
	if driver:
		emp = _insert_employee_for_driver(full_name, company=company)
		frappe.db.set_value("Driver", driver, "employee", emp.name)
		if cell:
			frappe.db.set_value("Driver", driver, "cell_number", cell)
		emp_name = emp.name
	else:
		doc = _insert_driver_with_employee(full_name, cell_number=cell, company=company)
		driver, emp_name = doc.name, doc.employee
	group = _ensure_driver_staff_group()
	if group:
		_set_employee_groups(emp_name, [group])
	frappe.db.commit()
	return {"driver": driver, "employee": emp_name, "full_name": full_name, "employee_group": group}


def _run_save_employee(args: dict) -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import save_employee

	issues, details = _employee_args(args)
	if issues:
		frappe.throw("; ".join(issues))
	data = {k: args[k] for k in ("first_name", "last_name", "employee_name", "cell_number", "designation", "company", "status") if args.get(k) not in (None, "")}
	if "groups" in details:
		data["groups"] = details["groups"]
	res = save_employee(name=details["employee"], data=data)
	emp = (res or {}).get("employee") or {}
	emp_name = emp.get("name") or details["employee"]
	return {
		"employee": emp_name,
		"employee_name": emp.get("employee_name") or details["employee_name"],
		"groups": _employee_groups_of(emp_name) if emp_name else [],
		"created": not details["employee"],
	}


def _resolve_po_for_invoice(args: dict) -> tuple[list[str], str | None, list[dict]]:
	"""Pick a Purchase Order for attach_purchase_invoice. Ambiguous → issues, no apply."""
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import _as_str

	po = _as_str(args.get("purchase_order") or args.get("name"))
	if po:
		if frappe.db.exists("Purchase Order", po):
			frappe.flags.ignore_permissions = True
			doc = frappe.get_doc("Purchase Order", po)
			frappe.flags.ignore_permissions = False
			return (
				[],
				po,
				[
					{
						"name": doc.name,
						"supplier": doc.supplier,
						"supplier_name": doc.supplier_name,
						"grand_total": flt(doc.grand_total),
						"status": doc.status,
						"transaction_date": str(doc.transaction_date) if doc.transaction_date else None,
					}
				],
			)
		return [f"Purchase Order {po} not found"], None, []

	supplier = _as_str(args.get("supplier"))
	if not supplier:
		return (
			["purchase_order is required (or a supplier with exactly one open Purchase Order)"],
			None,
			[],
		)
	rows = frappe.get_all(
		"Purchase Order",
		filters={"supplier": supplier, "docstatus": ["<", 2], "status": ["!=", "Cancelled"]},
		fields=["name", "supplier", "supplier_name", "grand_total", "status", "transaction_date"],
		order_by="modified desc",
		limit_page_length=8,
		ignore_permissions=True,
	)
	if not rows:
		alt = frappe.get_all(
			"Purchase Order",
			filters={"supplier_name": ["like", f"%{supplier}%"], "docstatus": ["<", 2]},
			fields=["name", "supplier", "supplier_name", "grand_total", "status", "transaction_date"],
			order_by="modified desc",
			limit_page_length=8,
			ignore_permissions=True,
		)
		rows = alt
	cands = [
		{
			"name": r.name,
			"supplier": r.supplier,
			"supplier_name": r.supplier_name,
			"grand_total": flt(r.grand_total),
			"status": r.status,
			"transaction_date": str(r.transaction_date) if r.transaction_date else None,
		}
		for r in rows
	]
	if len(cands) == 1:
		return [], cands[0]["name"], cands
	if not cands:
		return [f"No open Purchase Order for supplier {supplier}"], None, []
	return ["Multiple open Purchase Orders — pass purchase_order"], None, cands


def _attach_file_meta(args: dict) -> tuple[list[str], dict]:
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import _as_str, _decode_upload_b64

	issues = []
	file_name = _as_str(args.get("file_name")) or "attachment.bin"
	try:
		content = _decode_upload_b64(args.get("content_b64"))
	except Exception as e:
		return [cstr(e)], {"file_name": file_name, "size_bytes": 0}
	if not content:
		issues.append("content_b64 is required")
	import mimetypes

	mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
	meta = {"file_name": file_name, "mime_type": mime, "size_bytes": len(content)}
	if mime == "application/pdf" and content:
		try:
			text, pages = _pdf_text(content)
			meta["pages"] = pages
			meta["text"] = text[:TRIAGE_MAX_TEXT_CHARS]
			meta["text_truncated"] = len(text) > TRIAGE_MAX_TEXT_CHARS
		except Exception as e:
			meta["text_error"] = str(e)[:200]
	return issues, meta


def _attach_purchase_invoice_preview(args: dict) -> tuple[list[str], dict | None]:
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import _as_str

	po_issues, po_name, candidates = _resolve_po_for_invoice(args)
	file_issues, file_meta = _attach_file_meta(args)
	issues = po_issues + file_issues
	needed = []
	if not po_name:
		needed.append("purchase_order")
	if file_issues:
		needed.append("content_b64")
	current_ref = None
	if po_name and frappe.db.has_column("Purchase Order", "custom_supplier_invoice_ref"):
		current_ref = cstr(frappe.db.get_value("Purchase Order", po_name, "custom_supplier_invoice_ref") or "") or None
	new_ref = _as_str(args.get("supplier_invoice_ref")) or None
	return issues, {
		"purchase_order": po_name,
		"candidates": candidates,
		"needed": needed,
		"file": file_meta,
		"supplier_invoice_ref": {"from": current_ref, "to": new_ref or current_ref},
		"will_attach": "File on Purchase Order + Documentos twin (kind supplier_invoice, paper). No Purchase Invoice is created.",
		"create_documentos": 0 if cstr(args.get("create_documentos")) in ("0", "false") else 1,
	}


def _run_attach_purchase_invoice(args: dict) -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.buying_api import (
		_as_str,
		attach_po_file,
		set_purchase_order_invoice_ref,
	)

	issues, po_name, _cands = _resolve_po_for_invoice(args)
	file_issues, _meta = _attach_file_meta(args)
	issues = issues + file_issues
	if issues or not po_name:
		frappe.throw("; ".join(issues) or _("purchase_order is required"))
	ref = _as_str(args.get("supplier_invoice_ref"))
	if ref:
		set_purchase_order_invoice_ref(name=po_name, supplier_invoice_ref=ref)
	create_docs = 0 if cstr(args.get("create_documentos")) in ("0", "false") else 1
	attached = attach_po_file(
		name=po_name,
		file_name=_as_str(args.get("file_name")) or "attachment.bin",
		content_b64=args.get("content_b64"),
		is_private=1,
		create_documentos=create_docs,
	)
	return {
		"purchase_order": po_name,
		"supplier_invoice_ref": ref or None,
		"file_url": attached.get("file_url"),
		"file_name": attached.get("file_name"),
		"archivo_name": attached.get("archivo_name"),
		"files": attached.get("files") or [],
		"hint": "Visible on Compras → Adjuntar / tab Factura and Documentos (familia compras).",
	}


def _run_workflow(name: str, args: dict):
	if name == "attach_purchase_invoice":
		return _run_attach_purchase_invoice(args)
	if name == "sync_promotions":
		return _apply_sync_promotions(args)
	if name == "create_reception":
		return _apply_create_reception(args)
	if name == "create_driver":
		return _run_create_driver(args)
	if name == "save_employee":
		return _run_save_employee(args)
	if name == "classify_document":
		from erpnext.erpnext_integrations.ecommerce_api.archivo_api import classify_archivo_entry

		return classify_archivo_entry(args.get("name"), {k: v for k, v in args.items() if k != "name"})
	if name == "create_order":
		from erpnext.erpnext_integrations.ecommerce_api.api import create_guest_preorder

		pl = cstr(args.get("price_list") or "").strip() or _default_selling_price_list()
		src_rows = _order_lines_arg(args)
		lines, _total, issues = _priced_lines(
			src_rows, pl, promotions=_sheet_flag(args.get("apply_promotions"), True)
		)
		if issues:
			frappe.throw("; ".join(issues))
		items = _order_items_payload(lines, src_rows)
		return create_guest_preorder(
			items,
			customer=cstr(args.get("customer") or "").strip() or None,
			price_list=pl,
			delivery_date=args.get("delivery_date") or None,
			guest_notes=args.get("notes") or None,
			initial_status=args.get("initial_status") or None,
			send_client_pin=0,
		)
	if name == "reprice_order":
		from erpnext.erpnext_integrations.ecommerce_api.api import reprice_guest_preorder_from_price_list

		so = _guest_preorder(cstr(args.get("name")))
		pl = cstr(args.get("price_list") or "").strip() or so.selling_price_list or _default_selling_price_list()
		return reprice_guest_preorder_from_price_list(so.name, price_list=pl)
	if name == "update_order_lines":
		from erpnext.erpnext_integrations.ecommerce_api.api import update_guest_preorder_items

		so = _guest_preorder(cstr(args.get("name")))
		current = {row.item_code: row for row in so.items}
		src_rows = _order_lines_arg(args)
		lines, _total, issues = _priced_lines(src_rows, so.selling_price_list or _default_selling_price_list(), current)
		if issues:
			frappe.throw("; ".join(issues))
		return update_guest_preorder_items(
			so.name,
			_order_items_payload(lines, src_rows),
			additional_discount_amount=_update_order_discount(args, so),
			source="pedidos",
		)
	if name == "set_preorder_status":
		from erpnext.erpnext_integrations.ecommerce_api.api import set_guest_preorder_status

		return set_guest_preorder_status(
			args.get("name"),
			args.get("target_status"),
			source=args.get("source"),
		)
	if name == "convert_lead":
		from erpnext.erpnext_integrations.ecommerce_api.preventa_api import convert_lead_to_customer

		return convert_lead_to_customer(
			args.get("lead"),
			customer_group=args.get("customer_group"),
			customer_type=args.get("customer_type"),
			tax_id=args.get("tax_id"),
		)
	if name == "assign_customer_seller":
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import _set_customer_salesmen_users

		return _set_customer_salesmen_users(args.get("customer"), args.get("sellers"))
	if name == "mark_stop_outcome":
		from erpnext.erpnext_integrations.ecommerce_api.tms_api import admin_record_stop_outcome

		allowed = {
			"trip_name",
			"stop_idx",
			"outcome",
			"recipient_name",
			"recipient_id_number",
			"signature_base64",
			"notes",
			"attempt_note",
			"lat",
			"lng",
			"amount_collected",
			"payment_method",
			"payments",
			"requires_factura_a",
			"credit_items",
			"clear_signature",
		}
		extra = set(args) - allowed
		if extra:
			frappe.throw(_("Unknown workflow args: {0}").format(", ".join(sorted(extra))))
		return admin_record_stop_outcome(**args)
	frappe.throw(_("Unknown workflow: {0}").format(name), frappe.DoesNotExistError)


@frappe.whitelist()
def mcp_list_workflows(mcp_token=None):
	"""List the domain workflows this key may run (gated by matrix edit)."""

	@_guard("list_workflows", payload={"token": "***"})
	def _impl(mcp_token):
		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		matrix = _matrix()
		out = []
		for wf in _workflow_catalog():
			entry = dict(wf)
			entry["allowed"] = bool((matrix.get(wf["doctype"]) or {}).get("edit"))
			out.append(entry)
		return {"workflows": out}

	return _impl(mcp_token)


@frappe.whitelist()
def mcp_run_workflow(mcp_token=None, workflow=None, args=None, confirm=0, preview_id=None):
	"""Run a named domain workflow. ``confirm=1`` is required — the assistant
	should first fetch the target record (mcp_get_record) and show the user
	what will change, then call with confirm=1."""

	@_guard(
		"run_workflow",
		payload=lambda: {"workflow": workflow, "args": args, "confirm": confirm},
	)
	def _impl(mcp_token, workflow, args, confirm, preview_id):
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		workflow = str(workflow or "").strip()
		args = _parse_json(args, args)
		if not isinstance(args, dict):
			frappe.throw(_("args must be an object"))
		catalog = {wf["name"]: wf for wf in _workflow_catalog()}
		entry = catalog.get(workflow)
		if not entry:
			frappe.throw(_("Unknown workflow: {0}").format(workflow), frappe.DoesNotExistError)
		_can_edit(_matrix(), entry["doctype"])
		missing = [k for k in entry["args_schema"].get("required", []) if args.get(k) in (None, "")]
		if missing:
			frappe.throw(_("Missing required args: {0}").format(", ".join(missing)))
		signed = {"op": "workflow", "workflow": workflow, "args": args}
		# Price workflows are planned again on apply: the approval is for the numbers shown.
		replan = workflow in _PRICE_WORKFLOWS
		if cint_confirm(confirm) and not replan:
			issues, details = [], None
		else:
			issues, details = _workflow_preview(workflow, args)
		if not cint_confirm(confirm) and issues:
			return {
				"workflow": workflow,
				"args": _sanitize_output(_json_safe(args)),
				"requires_confirm": False,
				"applied": False,
				"issues": issues,
				**({"details": _sanitize_output(_json_safe(details))} if details else {}),
				"hint": "Fix these first (ask the user for the missing values), then preview again.",
			}
		if not cint_confirm(confirm):
			return {
				"workflow": workflow,
				"args": _sanitize_output(_json_safe(args)),
				**({"details": _sanitize_output(_json_safe(details))} if details else {}),
				"requires_confirm": True,
				"applied": False,
				"preview_id": _remember_preview(ctx, signed, details if replan else None),
				"expires_in_sec": PREVIEW_TTL_SEC,
				"hint": (
					"Show the user the details (every line: item / qty / rate / amount, and the total) "
					"or the target record, then re-call with confirm=1 and this preview_id."
				),
			}
		_consume_preview(ctx, signed, preview_id, (details or issues) if replan else None)
		result = _run_workflow(workflow, args)
		return {"workflow": workflow, "applied": True, "result": _sanitize_output(_json_safe(result))}

	return _impl(mcp_token, workflow, args, confirm, preview_id)


# ---------------------------------------------------------------------------
# Tables (table_specs): edit what a /tables/* screen shows, under its rules
# ---------------------------------------------------------------------------

MAX_TABLE_EDIT_ROWS = 50
MAX_TABLE_ROWS = 100


def _table_for_mcp(table, *, write: bool):
	"""Resolve a spec table and apply both gates: the matrix and the table's app permission."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _require_app_permission
	from erpnext.erpnext_integrations.ecommerce_api.table_specs import get_table

	t = get_table(table)
	matrix = _matrix()
	for dt in t.view_doctypes:
		_can_view(matrix, dt)
	_require_app_permission(t.permission)
	return t, matrix


def _mcp_column_lock(matrix: dict, doctype: str | None) -> str | None:
	"""Why the MCP key can't edit this column (matrix), or None."""
	if not doctype:
		return None
	try:
		_can_edit(matrix, doctype)
	except frappe.PermissionError as e:
		return cstr(e)
	return None


def _table_catalog() -> list[dict]:
	from erpnext.erpnext_integrations.ecommerce_api.table_specs import get_table, table_ids

	return [{"id": t, "title": get_table(t).title, "screen": f"/tables/{t}"} for t in table_ids()]


@frappe.whitelist()
def mcp_describe_table(mcp_token=None, table=None, context=None):
	"""A table's columns as the grid defines them: meaning, format, editable or why not."""

	@_guard("describe_table", payload=lambda: {"table": table, "context": context})
	def _impl(mcp_token, table, context):
		from erpnext.erpnext_integrations.ecommerce_api.table_specs import parse_context

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		t, matrix = _table_for_mcp(table, write=False)
		spec = t.describe(parse_context(context))
		for col in spec["columns"]:
			lock = _mcp_column_lock(matrix, col.get("doctype"))
			if col.get("editable") and lock:
				col["mcp_locked"] = lock
		if any(c.get("doctype") is None and c.get("editable") for c in spec["columns"]):
			spec["row_doctypes"] = getattr(t, "DOCTYPE_BY_KIND", None)
		return _json_safe(spec)

	return _impl(mcp_token, table, context)


@frappe.whitelist()
def mcp_list_table_rows(mcp_token=None, table=None, search=None, limit=20, context=None):
	"""Rows as the grid shows them: each column's value and, when locked, why."""

	@_guard("list_table_rows", payload=lambda: {"table": table, "search": search, "context": context})
	def _impl(mcp_token, table, search, limit, context):
		from erpnext.erpnext_integrations.ecommerce_api.table_specs import parse_context

		ctx = _ctx(mcp_token)
		frappe.local._mcp_ctx = ctx
		t, _matrix_unused = _table_for_mcp(table, write=False)
		tctx = parse_context(context)
		n = max(1, min(cint(limit) or 20, MAX_TABLE_ROWS))
		t.check_context(tctx)
		rows = t.list_rows(tctx, cstr(search).strip(), n)
		return _sanitize_output(_json_safe({"table": t.id, "rows": [t.cells(r, tctx, "en") for r in rows]}))

	return _impl(mcp_token, table, search, limit, context)


def _table_edits_arg(edits) -> list[dict]:
	edits = _parse_json(edits, edits)
	if isinstance(edits, dict):
		edits = [edits]
	if not isinstance(edits, list) or not edits:
		frappe.throw(_("edits must be a list of {row_key, changes: {column: value}}"))
	if len(edits) > MAX_TABLE_EDIT_ROWS:
		frappe.throw(_("At most {0} rows per table edit").format(MAX_TABLE_EDIT_ROWS))
	out = []
	for e in edits:
		if not isinstance(e, dict) or not cstr(e.get("row_key")).strip() or not isinstance(e.get("changes"), dict):
			frappe.throw(_("Each edit needs row_key and changes: {column: value}"))
		out.append({"row_key": cstr(e["row_key"]).strip(), "changes": e["changes"]})
	return out


def _mcp_table_plan(t, matrix: dict, edit: dict, tctx: dict) -> dict:
	"""Spec plan for one row + the key's matrix edit right on every changed column."""
	plan = t.plan(edit["row_key"], edit["changes"], tctx)
	for d in plan["diff"]:
		lock = _mcp_column_lock(matrix, t.doctype_for(t.column(d["column"], tctx), plan["facts"]))
		if lock:
			frappe.throw(lock, frappe.PermissionError)
	return plan


@frappe.whitelist()
def mcp_table_edit(mcp_token=None, table=None, edits=None, context=None, confirm=0, preview_id=None):
	"""Edit table cells under the table's rules. ``confirm=0`` validates every row
	and returns the before/after diff + ``preview_id``; ``confirm=1`` applies the
	identical edits (each row is one domain save, the same one the grid makes)."""

	@_guard("table_edit", payload=lambda: {"table": table, "edits": edits, "context": context, "confirm": confirm})
	def _impl(mcp_token, table, edits, context, confirm, preview_id):
		from erpnext.erpnext_integrations.ecommerce_api.table_specs import parse_context

		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		t, matrix = _table_for_mcp(table, write=True)
		tctx = parse_context(context)
		rows = _table_edits_arg(edits)
		signed = {"op": "table_edit", "table": t.id, "edits": rows, "context": tctx}

		if not cint_confirm(confirm):
			preview, issues = [], []
			for e in rows:
				try:
					plan = _mcp_table_plan(t, matrix, e, tctx)
					preview.append({"row_key": plan["row_key"], "changes": plan["diff"]})
				except Exception as ex:
					if not isinstance(ex, (frappe.ValidationError, frappe.PermissionError, frappe.DoesNotExistError)):
						raise
					issues.append({"row_key": e["row_key"], "error": cstr(ex)})
			if issues:
				return {
					"table": t.id,
					"applied": False,
					"requires_confirm": False,
					"preview": _json_safe(preview),
					"issues": issues,
					"hint": "Fix or drop these rows (ask the user if a value is unclear), then preview again.",
				}
			return {
				"table": t.id,
				"applied": False,
				"requires_confirm": True,
				"preview": _json_safe(preview),
				"preview_id": _remember_preview(ctx, signed, preview),
				"expires_in_sec": PREVIEW_TTL_SEC,
				"hint": "Show the user every row as column / current / new, then call apply with the same edits and this preview_id.",
			}

		shown = []
		for e in rows:
			try:
				plan = _mcp_table_plan(t, matrix, e, tctx)
				shown.append({"row_key": plan["row_key"], "changes": plan["diff"]})
			except frappe.PermissionError:
				raise
			except Exception as ex:
				shown.append({"row_key": e["row_key"], "error": cstr(ex)})
		_consume_preview(ctx, signed, preview_id, shown)
		results = []
		for e in rows:
			try:
				# Matrix may have changed since the preview: check the columns again.
				_mcp_table_plan(t, matrix, e, tctx)
				out = t.edit_row(e["row_key"], e["changes"], tctx)
				results.append({"row_key": e["row_key"], "ok": True, "applied": out["applied"], "changes": out["diff"]})
			except Exception as ex:
				frappe.db.rollback()
				results.append({"row_key": e["row_key"], "ok": False, "error": cstr(ex)})
		return {
			"table": t.id,
			"applied": any(r.get("applied") for r in results),
			"results": _sanitize_output(_json_safe(results)),
		}

	return _impl(mcp_token, table, edits, context, confirm, preview_id)


# ---------------------------------------------------------------------------
# Playbook feedback (mcp-erp playbooks.csv improvement loop)
# ---------------------------------------------------------------------------

PLAYBOOK_FEEDBACK_SCOPE = "mcp.playbook_feedback"
PLAYBOOK_FEEDBACK_KINDS = {"correction", "step_failed", "missing_process", "unclear_rule", "worked_well"}
PLAYBOOK_FEEDBACK_KEEP = 500


@frappe.whitelist()
def mcp_playbook_feedback(
	mcp_token=None, process_id=None, what_happened=None, suggestion=None, step=None, kind=None, user_quote=None
):
	"""Store one piece of playbook feedback from the assistant (no ERP data is
	changed, so no preview). Pulled into mcp-erp playbooks/feedback.csv by
	``mcp-erp/scripts/pull_playbook_feedback.py`` for a human to apply."""

	@_guard("playbook_feedback", payload=lambda: {"process_id": process_id, "kind": kind})
	def _impl():
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		what = cstr(what_happened).strip()
		if not what:
			frappe.throw(_("what_happened is required"))
		k = cstr(kind).strip() or "correction"
		if k not in PLAYBOOK_FEEDBACK_KINDS:
			frappe.throw(_("kind must be one of: {0}").format(", ".join(sorted(PLAYBOOK_FEEDBACK_KINDS))))
		row = {
			"id": secrets.token_hex(6),
			"ts": _now_iso(),
			"site": frappe.local.site,
			"actor": ctx.get("actor"),
			"key_id": ctx.get("key_id"),
			"process_id": cstr(process_id).strip()[:20] or "NEW",
			"step": cstr(step).strip()[:10],
			"kind": k,
			"what_happened": what[:2000],
			"suggestion": cstr(suggestion).strip()[:2000],
			"user_quote": cstr(user_quote).strip()[:1000],
		}
		frappe.get_doc(
			{
				"doctype": "Table Extra Data",
				"scope": PLAYBOOK_FEEDBACK_SCOPE,
				"row_key": f"{row['ts']}|{row['id']}",
				"data_json": json.dumps(row, ensure_ascii=False),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		return {"recorded": True, "id": row["id"]}

	return _impl()


def export_playbook_feedback(since=None) -> list[dict]:
	"""bench execute target for the pull script (not whitelisted). Prunes to the newest
	PLAYBOOK_FEEDBACK_KEEP rows so the store stays small once pulled."""
	filters = {"scope": PLAYBOOK_FEEDBACK_SCOPE}
	if since:
		filters["creation"] = [">", since]
	rows = frappe.get_all(
		"Table Extra Data",
		filters=filters,
		fields=["name", "data_json"],
		order_by="creation asc",
		limit_page_length=0,
		ignore_permissions=True,
	)
	out = [_parse_json(r.data_json, {}) for r in rows]
	total = frappe.db.count("Table Extra Data", {"scope": PLAYBOOK_FEEDBACK_SCOPE})
	if total > PLAYBOOK_FEEDBACK_KEEP:
		for name in frappe.get_all(
			"Table Extra Data",
			filters={"scope": PLAYBOOK_FEEDBACK_SCOPE},
			pluck="name",
			order_by="creation asc",
			limit_page_length=total - PLAYBOOK_FEEDBACK_KEEP,
			ignore_permissions=True,
		):
			frappe.delete_doc("Table Extra Data", name, ignore_permissions=True, force=True)
		frappe.db.commit()
	return out


# ---------------------------------------------------------------------------
# React-hosted MCP surfaces (g015): the React app verifies the same mcp_ token
# here and keeps using this preview store, so the contract stays server-side.
# ---------------------------------------------------------------------------

REACT_SURFACES = {"print", "templates", "sections", "labels", "migrate"}


def _react_surface(surface) -> str:
	surface = cstr(surface).strip()
	if surface not in REACT_SURFACES:
		frappe.throw(_("Unknown React MCP surface: {0}").format(surface))
	return surface


@frappe.whitelist()
def mcp_react_session(mcp_token=None, surface=None, write=0):
	"""Verify an mcp_ token for a React surface → who is acting and what they may touch."""

	@_guard("react_session", payload=lambda: {"surface": surface, "write": write})
	def _impl():
		sfc = _react_surface(surface)
		ctx = _ctx(mcp_token, write=cint_confirm(write))
		frappe.local._mcp_ctx = ctx
		matrix = _matrix()
		return {
			"site": frappe.local.site,
			"surface": sfc,
			"actor": ctx["actor"],
			"key_id": ctx["key_id"],
			"matrix": {dt: {"view": bool(v.get("view")), "edit": bool(v.get("edit"))} for dt, v in matrix.items()},
		}

	return _impl()


def _react_preview_payload(surface: str, payload) -> dict:
	data = _parse_json(payload, payload)
	if not isinstance(data, dict):
		frappe.throw(_("payload must be an object"))
	# Namespaced so a React preview can never satisfy a gateway apply (or vice versa).
	return {"op": f"react:{surface}", "payload": data}


@frappe.whitelist()
def mcp_preview_remember(mcp_token=None, surface=None, payload=None):
	"""Store a React surface preview; returns the single-use preview_id."""

	@_guard("react_preview", payload=lambda: {"surface": surface})
	def _impl():
		sfc = _react_surface(surface)
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		return {"preview_id": _remember_preview(ctx, _react_preview_payload(sfc, payload)), "expires_in_sec": PREVIEW_TTL_SEC}

	return _impl()


@frappe.whitelist()
def mcp_preview_consume(mcp_token=None, surface=None, payload=None, preview_id=None):
	"""Consume a React surface preview (identical payload, single use) before its apply."""

	@_guard("react_apply", payload=lambda: {"surface": surface})
	def _impl():
		sfc = _react_surface(surface)
		ctx = _ctx(mcp_token, write=True)
		frappe.local._mcp_ctx = ctx
		_consume_preview(ctx, _react_preview_payload(sfc, payload), preview_id)
		return {"ok": True, "actor": ctx["actor"]}

	return _impl()
