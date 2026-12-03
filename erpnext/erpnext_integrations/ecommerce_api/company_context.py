"""Acting-user company list, default, and switch for the shop admin UI.

Multi-company is off by default. Enable it in shop UI settings
(`companies.enabled`). While off, lists are not scoped by company and the
admin switcher stays hidden — one Company record is enough.
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.utils import cint, cstr

SHOP_UI_SCOPE = "settings.shop_ui"


def company_currency(company=None) -> str:
	"""Resolve transaction currency from Company settings (never invent a code).

	Order: Company.default_currency → Global Defaults → system default.
	Raises if none are set — callers must not fall back to a hardcoded ARS/INR.
	"""
	co = cstr(company or "").strip() or resolve_company()
	if co:
		cur = cstr(frappe.db.get_value("Company", co, "default_currency") or "").strip()
		if cur:
			return cur
	for getter in (
		lambda: frappe.db.get_single_value("Global Defaults", "default_currency"),
		lambda: frappe.defaults.get_global_default("currency"),
	):
		try:
			cur = cstr(getter() or "").strip()
			if cur:
				return cur
		except Exception:
			pass
	frappe.throw(_("Set a default currency on the Company (or in Global Defaults)"))


def is_multi_company_enabled() -> bool:
	if not frappe.db.exists("Table Extra Schema", SHOP_UI_SCOPE):
		return False
	try:
		raw = frappe.db.get_value("Table Extra Schema", SHOP_UI_SCOPE, "columns_json")
		data = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
		if not isinstance(data, dict):
			return False
		block = data.get("companies") or {}
		if not isinstance(block, dict):
			return False
		return bool(cint(block.get("enabled")))
	except Exception:
		return False


SHOP_PROXY_HEADER = "X-ERP-Shop-Proxy"


def _request_header(name: str) -> str:
	if getattr(frappe.local, "request", None) is None:
		return ""
	try:
		return (frappe.get_request_header(name) or "").strip()
	except Exception:
		return ""


def is_authenticated_request() -> bool:
	"""True when the caller holds an API key or desk session (not Guest)."""
	user = getattr(getattr(frappe, "session", None), "user", None) or "Guest"
	return user != "Guest"


def trusted_acting_header() -> str:
	"""``X-ERP-Acting-User`` only when the request is authenticated.

	The Next.js proxy signs in with the tenant API key and forwards the logged-in
	staff user in this header. A Guest caller (e.g. hitting ERP directly) must
	never pick an identity by sending the header itself.
	"""
	if not is_authenticated_request():
		return ""
	return _request_header("X-ERP-Acting-User")


def is_anonymous_shop_request() -> bool:
	"""Shop proxy call with no logged-in staff user (public storefront visitor),
	or an unauthenticated direct call."""
	if getattr(frappe.local, "request", None) is None:
		return False  # background job / console
	if not is_authenticated_request():
		return True
	return bool(_request_header(SHOP_PROXY_HEADER)) and not trusted_acting_header()


def acting_user() -> str:
	header = trusted_acting_header()
	user = header or frappe.session.user
	if not user or user == "Guest":
		return frappe.session.user
	return user


def _request_company() -> str:
	try:
		raw = (frappe.get_request_header("X-ERP-Company") or "").strip()
	except Exception:
		raw = ""
	return raw


def _unrestricted(user: str) -> bool:
	if user in ("Administrator",):
		return True
	roles = set(frappe.get_roles(user) or [])
	return "Administrator" in roles or "System Manager" in roles


def is_desk_admin(user: str | None = None) -> bool:
	return _unrestricted(user or acting_user())


def allowed_company_names(user: str | None = None) -> list[str]:
	user = user or acting_user()
	perm_rows = frappe.get_all(
		"User Permission",
		filters={"user": user, "allow": "Company"},
		fields=["for_value", "is_default"],
		ignore_permissions=True,
	)
	if perm_rows and not _unrestricted(user):
		names = [r.for_value for r in perm_rows if r.for_value]
	else:
		names = frappe.get_all(
			"Company",
			pluck="name",
			order_by="name asc",
			ignore_permissions=True,
		)
	seen = set()
	out = []
	for n in names:
		if n and n not in seen:
			seen.add(n)
			out.append(n)
	return out


def _existing_company(name: str | None) -> str | None:
	"""Return name only if a Company row exists (ignores stale session/default cache)."""
	name = (name or "").strip()
	if not name:
		return None
	try:
		if frappe.db.exists("Company", name):
			return name
	except Exception:
		return None
	return None


def resolve_company(company=None, user: str | None = None) -> str | None:
	"""Company to stamp on writes. Ignores switcher/header when multi-company is off.

	Never returns a stale/ghost company name from session defaults after a rename
	(e.g. smoke `__smoke_ren` leftovers) — validate against tabCompany.
	"""
	user = user or acting_user()
	multi = is_multi_company_enabled()
	if not multi:
		for candidate in (
			frappe.defaults.get_user_default("Company", user),
			frappe.db.get_single_value("Global Defaults", "default_company"),
			frappe.db.get_value("Company", {}, "name"),
		):
			found = _existing_company(candidate)
			if found:
				return found
		return None

	allowed = [n for n in allowed_company_names(user) if _existing_company(n)]
	requested = _existing_company(company or _request_company() or "")
	if (company or _request_company() or "").strip() and not requested:
		# Explicit request for a missing company — controlled error, not LinkValidationError later
		frappe.throw(
			_("Company {0} not found").format((company or _request_company() or "").strip()),
			frappe.DoesNotExistError,
		)
	if requested:
		if requested not in allowed and not _unrestricted(user):
			frappe.throw(_("Company {0} is not allowed for this user").format(requested))
		return requested
	default = _existing_company(frappe.defaults.get_user_default("Company", user))
	if default and default in allowed:
		return default
	global_default = _existing_company(frappe.db.get_single_value("Global Defaults", "default_company"))
	if global_default and global_default in allowed:
		return global_default
	return allowed[0] if allowed else None


def company_scope(company=None, user: str | None = None) -> str | None:
	"""Company to filter lists by, or None when multi-company is off (do not filter)."""
	if not is_multi_company_enabled():
		return None
	return resolve_company(company, user=user)


def company_payload(company=None, user: str | None = None) -> dict:
	user = user or acting_user()
	enabled = is_multi_company_enabled()
	active = resolve_company(company, user=user)
	if not enabled:
		return {
			"enabled": 0,
			"companies": [],
			"default_company": active,
		}
	allowed = allowed_company_names(user)
	return {
		"enabled": 1,
		"companies": [
			{"name": n, "is_default": 1 if n == active else 0} for n in allowed
		],
		"default_company": active,
	}


def assert_company_allowed(company: str, user: str | None = None) -> str:
	company = (company or "").strip()
	if not company:
		frappe.throw(_("Company is required"))
	allowed = allowed_company_names(user)
	if company not in allowed:
		frappe.throw(_("Company {0} is not allowed for this user").format(company))
	return company


@frappe.whitelist()
def get_user_companies():
	return company_payload()


@frappe.whitelist()
def set_user_company(company):
	if not is_multi_company_enabled():
		frappe.throw(_("Multi-company is not enabled. Turn it on in Settings."))
	user = acting_user()
	company = assert_company_allowed(company, user=user)
	frappe.defaults.set_user_default("Company", company, user=user)
	frappe.db.commit()
	return company_payload(company, user=user)
