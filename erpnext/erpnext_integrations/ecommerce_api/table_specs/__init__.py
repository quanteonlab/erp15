"""Table specs: the editing rules of the SilkOS tables, in one place.

A spec says, per column of a /tables/* screen: what the value means, whether it
can be edited in the grid, why not (the ``*`` header / gray cell reasons), and
which domain save applies the change. Three consumers read the same spec:

- the React grid (``get_table_spec`` → editable / ``*`` / lock reasons),
- ``table_api.table_row_edit`` (the UI's save path for these tables),
- the MCP gateway (``describe_table`` / ``preview_table_edit`` / ``apply_table_edit``).

So a rule written here is enforced the same way for a person in the grid and an
assistant over MCP. Adding a table = a module with a ``TABLE`` object (see
``rentability.py``) registered in ``TABLES`` below.

Spec column keys (all JSON-able):

- ``id``, ``label`` ({en, es}), ``type``: text | number | select | date
- ``editable``: False → read-only everywhere; ``reason`` ({en, es, zh}) says why
- ``help`` ({en, es}): what the value means / its format (assistants read this)
- ``required``, ``min``, ``allow_create`` (select accepts new values)
- ``options``: [{value, label}] or ``options_source`` (resolved per request) or
  ``options_by``: {fact, map: {fact_value: [{value, label}]}} (depends on the row)
- ``type_by``: {fact, map: {fact_value: type}} (e.g. promotions targets)
- ``locks``: [{when: predicate, reason: {...}}] — locked for rows matching ``when``
- ``doctype`` / ``doctype_by``: the DocType the MCP matrix gates this column on

Predicates: ``{"fact": f, "eq": v}``, ``{"fact": f, "in": [...]}``,
``{"fact": f, "truthy": bool}``; a list means all of them.
"""

from __future__ import annotations

import math
import re

import frappe
from frappe import _
from frappe.utils import cstr, flt, getdate

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_ROW_CHANGES = 20


def _tables() -> dict:
	from erpnext.erpnext_integrations.ecommerce_api.table_specs import promotions, rentability

	return {t.id: t for t in (rentability.TABLE, promotions.TABLE)}


def table_ids() -> list[str]:
	return list(_tables())


def get_table(table_id) -> "BaseTable":
	tid = cstr(table_id).strip()
	table = _tables().get(tid)
	if not table:
		frappe.throw(
			_("Unknown table {0}. Known tables: {1}").format(tid or "(empty)", ", ".join(table_ids())),
			frappe.ValidationError,
		)
	return table


def text_for(msg, lang: str | None = None) -> str:
	"""Pick a language from a {en, es, zh} dict (plain strings pass through)."""
	if not isinstance(msg, dict):
		return cstr(msg)
	lang = (lang or getattr(frappe.local, "lang", None) or "en")[:2]
	return cstr(msg.get(lang) or msg.get("en") or next(iter(msg.values()), ""))


def matches(pred, facts: dict) -> bool:
	if not pred:
		return True
	if isinstance(pred, list):
		return all(matches(p, facts) for p in pred)
	val = facts.get(pred.get("fact"))
	if "eq" in pred:
		return val == pred["eq"]
	if "in" in pred:
		return val in (pred["in"] or [])
	if "truthy" in pred:
		return bool(val) == bool(pred["truthy"])
	return False


def _loads(raw, label: str):
	"""JSON text from a client → object; '' / null / undefined → None; junk → ValidationError."""
	if not isinstance(raw, str):
		return raw
	text = raw.strip()
	if text in ("", "null", "undefined", "None"):
		return None
	try:
		return frappe.parse_json(text)
	except ValueError:
		frappe.throw(_("{0} must be a JSON object").format(label), frappe.ValidationError)


def parse_context(context) -> dict:
	context = _loads(context, "context")
	if not isinstance(context, dict):
		return {}
	return {k: cstr(v).strip() for k, v in context.items() if v not in (None, "") and cstr(v).strip() not in ("null", "undefined")}


class BaseTable:
	"""One editable table. Subclasses fill the spec and the row/save hooks."""

	id = ""
	title: dict = {}
	permission = ""
	row_key_help: dict = {}
	context_help: list = []
	guide: dict = {}
	columns: list[dict] = []

	# ---- hooks -----------------------------------------------------------
	def dynamic_columns(self, ctx: dict) -> list[dict]:
		return []

	def options(self, source: str, ctx: dict) -> list[dict]:
		return []

	def load_row(self, row_key: str, ctx: dict) -> dict:
		raise NotImplementedError

	def row_key(self, row: dict) -> str:
		raise NotImplementedError

	def list_rows(self, ctx: dict, search: str, limit: int) -> list[dict]:
		raise NotImplementedError

	def facts(self, row: dict, ctx: dict) -> dict:
		return {}

	def cell_value(self, row: dict, col_id: str, ctx: dict):
		return None

	def validate(self, row: dict, changes: dict, facts: dict, ctx: dict) -> None:
		"""Cross-column / domain checks on the normalized ``changes`` (raise ValidationError).

		Runs in ``plan``, so a preview (MCP, dry_run) reports what the save would refuse."""

	def check_context(self, ctx: dict) -> None:
		"""Reject context values that name records that don't exist."""

	def save(self, row: dict, changes: dict, ctx: dict) -> dict:
		"""Write normalized ``changes`` ({col: value}) in one domain save; return the reloaded row."""
		raise NotImplementedError

	def client_row(self, row: dict) -> dict:
		"""The row in the shape the React page lists it (returned after a save)."""
		return row

	def row_doctype(self, facts: dict) -> str | None:
		"""DocType a row is (when columns don't name one): the MCP matrix gate."""
		return None

	def doctype_for(self, col: dict, facts: dict) -> str | None:
		return col.get("doctype") or self.row_doctype(facts)

	#: DocTypes an MCP key must be able to view to read this table at all.
	view_doctypes: tuple = ()

	# ---- engine ----------------------------------------------------------
	def all_columns(self, ctx: dict) -> list[dict]:
		return [*self.columns, *self.dynamic_columns(ctx)]

	def column(self, col_id, ctx: dict) -> dict:
		cid = cstr(col_id).strip()
		for col in self.all_columns(ctx):
			if col["id"] == cid:
				return col
		frappe.throw(_("Table {0} has no column {1}").format(self.id, cid or "(empty)"), frappe.ValidationError)

	def describe(self, ctx: dict) -> dict:
		cols = []
		for col in self.all_columns(ctx):
			out = dict(col)
			if col.get("options_source"):
				out["options"] = self.options(col["options_source"], ctx)
			cols.append(out)
		return {
			"id": self.id,
			"title": self.title,
			"permission": self.permission,
			"row_key": self.row_key_help,
			"context": self.context_help,
			"guide": self.guide,
			"columns": cols,
		}

	def col_type(self, col: dict, facts: dict) -> str:
		by = col.get("type_by")
		if by:
			return by.get("map", {}).get(facts.get(by.get("fact")), col.get("type", "text"))
		return col.get("type", "text")

	def col_options(self, col: dict, facts: dict, ctx: dict) -> list[dict] | None:
		by = col.get("options_by")
		if by:
			return by.get("map", {}).get(facts.get(by.get("fact")))
		if col.get("options_source"):
			return self.options(col["options_source"], ctx)
		return col.get("options")

	def lock_reason(self, col: dict, facts: dict, lang: str | None = None) -> str | None:
		"""Why this cell can't be edited on this row (None = editable)."""
		if not col.get("editable"):
			return text_for(col.get("reason") or {"en": "Read-only column"}, lang)
		for lock in col.get("locks") or []:
			if matches(lock.get("when"), facts):
				return text_for(lock.get("reason"), lang)
		return None

	def normalize(self, col: dict, raw, facts: dict, ctx: dict):
		"""Coerce a typed value to the canonical one, or throw a clear ValidationError."""
		label = text_for(col.get("label"), "en") or col["id"]
		ctype = self.col_type(col, facts)
		text = "" if raw is None else cstr(raw).strip()
		if text.lower() in ("null", "undefined"):
			text = ""
		if ctype == "number":
			if text == "":
				if col.get("required"):
					frappe.throw(_("{0} is required").format(label), frappe.ValidationError)
				return None
			try:
				n = float(text.replace(",", "."))
			except ValueError:
				frappe.throw(_("{0}: {1} is not a number").format(label, text), frappe.ValidationError)
			if not math.isfinite(n):
				frappe.throw(_("{0}: {1} is not a number").format(label, text), frappe.ValidationError)
			if col.get("min") is not None and n < flt(col["min"]):
				frappe.throw(_("{0} cannot be below {1}").format(label, col["min"]), frappe.ValidationError)
			return n
		if ctype == "date":
			if not text:
				return ""
			if not DATE_RE.match(text[:10]):
				frappe.throw(_("{0}: use YYYY-MM-DD").format(label), frappe.ValidationError)
			try:
				getdate(text[:10])
			except Exception:
				frappe.throw(_("{0}: {1} is not a real date (YYYY-MM-DD)").format(label, text[:10]), frappe.ValidationError)
			return text[:10]
		if ctype == "select":
			opts = self.col_options(col, facts, ctx) or []
			if text == "" and not col.get("required"):
				return ""
			for opt in opts:
				# Accept the canonical value or any of its translated labels.
				names = {cstr(opt.get("value")).lower()}
				lab = opt.get("label")
				if isinstance(lab, dict):
					names |= {cstr(v).lower() for v in lab.values()}
				elif lab:
					names.add(cstr(lab).lower())
				if text.lower() in names:
					return opt.get("value")
			if col.get("allow_create") and text:
				return text
			allowed = ", ".join(cstr(o.get("value")) for o in opts[:30])
			frappe.throw(_("{0}: {1} is not an option ({2})").format(label, text, allowed), frappe.ValidationError)
		if col.get("required") and not text:
			frappe.throw(_("{0} is required").format(label), frappe.ValidationError)
		return text

	def plan(self, row_key, changes, ctx: dict) -> dict:
		"""Validate a row edit without writing: locks, types, options. Returns the diff."""
		changes = _loads(changes, "changes")
		if not isinstance(changes, dict) or not changes:
			frappe.throw(_("changes must be an object like {{\"column\": value}}"), frappe.ValidationError)
		if len(changes) > MAX_ROW_CHANGES:
			frappe.throw(_("At most {0} columns per row edit").format(MAX_ROW_CHANGES), frappe.ValidationError)
		key = cstr(row_key).strip()
		if not key:
			frappe.throw(_("row_key is required"), frappe.ValidationError)
		self.check_context(ctx)
		row = self.load_row(key, ctx)
		facts = self.facts(row, ctx)
		normalized: dict = {}
		diff: list[dict] = []
		for col_id, raw in changes.items():
			col = self.column(col_id, ctx)
			if col["id"] in normalized:
				frappe.throw(_("Column {0} is given twice").format(col["id"]), frappe.ValidationError)
			reason = self.lock_reason(col, facts)
			if reason:
				frappe.throw(
					_("{0} · {1} is not editable here: {2}").format(key, text_for(col.get("label"), "en") or col["id"], reason),
					frappe.ValidationError,
				)
			value = self.normalize(col, raw, facts, ctx)
			before = self.cell_value(row, col["id"], ctx)
			normalized[col["id"]] = value
			diff.append(
				{
					"column": col["id"],
					"label": text_for(col.get("label"), "en"),
					"from": before,
					"to": value,
					"changed": _differs(before, value),
				}
			)
		self.validate(row, normalized, facts, ctx)
		return {"row_key": key, "row": row, "facts": facts, "changes": normalized, "diff": diff}

	def edit_row(self, row_key, changes, ctx: dict, *, dry_run: bool = False) -> dict:
		plan = self.plan(row_key, changes, ctx)
		out = {"table": self.id, "row_key": plan["row_key"], "diff": plan["diff"], "applied": False}
		real = {c: v for c, v in plan["changes"].items() if _differs(self.cell_value(plan["row"], c, ctx), v)}
		if dry_run or not real:
			out["noop"] = not real
			return out
		new_row = self.save(plan["row"], real, ctx)
		out["applied"] = True
		out["row"] = self.client_row(new_row)
		return out

	def cells(self, row: dict, ctx: dict, lang: str | None = None) -> dict:
		"""Every column's value + lock reason for one row (what the grid shows)."""
		facts = self.facts(row, ctx)
		values, locked = {}, {}
		for col in self.all_columns(ctx):
			values[col["id"]] = self.cell_value(row, col["id"], ctx)
			reason = self.lock_reason(col, facts, lang)
			if reason:
				locked[col["id"]] = reason
		return {"row_key": self.row_key(row), "values": values, "locked": locked}


def _differs(a, b) -> bool:
	if isinstance(a, (int, float)) or isinstance(b, (int, float)):
		if a in (None, "") and b in (None, ""):
			return False
		try:
			return abs(flt(a) - flt(b)) > 1e-9 or (a in (None, "")) != (b in (None, ""))
		except Exception:
			return True
	return cstr(a if a is not None else "") != cstr(b if b is not None else "")
