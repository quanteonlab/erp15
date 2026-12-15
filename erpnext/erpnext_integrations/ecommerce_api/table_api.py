"""Table specs over HTTP: the React grid's rules + save path (see ``table_specs``).

- ``get_table_spec``  — columns, editability, ``*`` / lock reasons, value help
- ``get_table_rows``  — rows as cells (value + lock reason per column)
- ``table_row_edit``  — validate against the spec, then the same domain save
  the detail panel uses; ``dry_run=1`` returns the diff without writing
- ``table_cell_edit`` — one-column shorthand used by the grid

The MCP gateway (``mcp_api.mcp_table_*``) calls the same engine, so a person in
the grid and an assistant get the same rules and the same error messages.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, cstr

from erpnext.erpnext_integrations.ecommerce_api.table_specs import get_table, parse_context, table_ids

MAX_ROWS = 200


def gate(table, *, write: bool) -> None:
	"""Same rule as the domain saves: the table's app permission; writes need a staff user."""
	if getattr(frappe.local, "request", None) is None:
		return  # scripts / jobs / tests
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _acting_username, _require_app_permission

	if write and not _acting_username():
		frappe.throw(_("Sign in as staff to do this"), frappe.PermissionError)
	_require_app_permission(table.permission)


@frappe.whitelist(allow_guest=True)
def list_tables():
	"""Tables that have an editing spec."""
	return {"tables": [{"id": t, "title": get_table(t).title, "permission": get_table(t).permission} for t in table_ids()]}


@frappe.whitelist(allow_guest=True)
def get_table_spec(table=None, context=None):
	t = get_table(table)
	gate(t, write=False)
	return t.describe(parse_context(context))


@frappe.whitelist(allow_guest=True)
def get_table_rows(table=None, search=None, limit=50, context=None):
	t = get_table(table)
	gate(t, write=False)
	ctx = parse_context(context)
	t.check_context(ctx)
	limit = max(1, min(cint(limit) or 50, MAX_ROWS))
	rows = t.list_rows(ctx, (search or "").strip(), limit)
	return {"table": t.id, "rows": [t.cells(r, ctx) for r in rows]}


@frappe.whitelist(allow_guest=True)
def get_table_row(table=None, row_key=None, context=None):
	t = get_table(table)
	gate(t, write=False)
	ctx = parse_context(context)
	key = cstr(row_key).strip()
	if not key:
		frappe.throw(_("row_key is required"), frappe.ValidationError)
	t.check_context(ctx)
	return t.cells(t.load_row(key, ctx), ctx)


@frappe.whitelist(allow_guest=True)
def table_row_edit(table=None, row_key=None, changes=None, context=None, dry_run=0):
	"""Edit several columns of one row in one save. ``changes`` = {column: value}."""
	t = get_table(table)
	gate(t, write=not cint(dry_run))
	return t.edit_row(row_key, changes, parse_context(context), dry_run=bool(cint(dry_run)))


@frappe.whitelist(allow_guest=True)
def table_cell_edit(table=None, row_key=None, column=None, value=None, context=None, dry_run=0):
	"""One grid cell: the grid's save path for spec tables."""
	col = cstr(column).strip()
	if not col:
		frappe.throw(_("column is required"), frappe.ValidationError)
	return table_row_edit(table, row_key, {col: value}, context, dry_run)
