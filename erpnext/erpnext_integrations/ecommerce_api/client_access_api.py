"""Client access for catalog guests — not ERP Users.

Security flows:

1. **Browser temp session** (default walk-in): id+secret live in the browser
   (Chrome session / local). Server stores only a secret *hash* in Table Extra
   Data and tags Sales Orders with ``guest_browser:<id>``. No Customer / PIN.
2. **Phone + PIN** (cross-device claim): Twilio WhatsApp/SMS PIN on Lead or a
   real Customer — never on the shared Consumidor Final bucket.
3. **Email + password** (optional): hashed on Customer/Lead beside the PIN.
   Password login returns the same portal identity (incl. PIN) so phone+PIN
   APIs keep working after sign-in.
"""

from __future__ import annotations

import binascii
import hashlib
import re
import secrets

import frappe
from frappe import _
from frappe.utils import cstr, cint, flt

CLIENT_PASSWORD_MIN_LEN = 6
_CLIENT_PASSWORD_ROUNDS = 120_000

from erpnext.erpnext_integrations.ecommerce_api.sms_api import (
	_ensure_settings as _ensure_sms_settings,
	_normalize_e164,
	_twilio_configured,
	_twilio_send_sms,
)

_CLIENT_ACCESS_FIELDS_READY = False

# ISO → dial code (digits). Keep in sync with erpnext-ecommerce/lib/phone-country.ts
_DIAL_BY_ISO = {
	"AR": "54",
	"UY": "598",
	"CL": "56",
	"BR": "55",
	"PY": "595",
	"BO": "591",
	"PE": "51",
	"MX": "52",
	"US": "1",
	"ES": "34",
}


def ensure_client_access_custom_fields():
	"""Pin + E.164 + optional email/password credentials on Customer and Lead."""
	global _CLIENT_ACCESS_FIELDS_READY
	if _CLIENT_ACCESS_FIELDS_READY:
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	defs = [
		{
			"fieldname": "custom_client_access_pin",
			"fieldtype": "Data",
			"label": "Client Access PIN",
			"insert_after": "mobile_no",
			"read_only": 1,
		},
		{
			"fieldname": "custom_client_phone_e164",
			"fieldtype": "Data",
			"label": "Client Phone (E.164)",
			"insert_after": "custom_client_access_pin",
			"read_only": 1,
		},
		{
			"fieldname": "custom_client_login_email",
			"fieldtype": "Data",
			"label": "Client Portal User",
			"insert_after": "custom_client_phone_e164",
			"read_only": 1,
		},
		{
			"fieldname": "custom_client_password_hash",
			"fieldtype": "Data",
			"label": "Client Password Hash",
			"insert_after": "custom_client_login_email",
			"read_only": 1,
			"hidden": 1,
		},
	]
	supplier_defs = [
		{
			"fieldname": "custom_supplier_access_pin",
			"fieldtype": "Data",
			"label": "Supplier Access PIN",
			"insert_after": "mobile_no",
			"read_only": 1,
		},
		{
			"fieldname": "custom_supplier_phone_e164",
			"fieldtype": "Data",
			"label": "Supplier Phone (E.164)",
			"insert_after": "custom_supplier_access_pin",
			"read_only": 1,
		},
	]
	create_custom_fields(
		{"Customer": defs, "Lead": defs, "Supplier": supplier_defs},
		ignore_validate=True,
	)
	frappe.clear_cache(doctype="Customer")
	frappe.clear_cache(doctype="Lead")
	frappe.clear_cache(doctype="Supplier")
	_CLIENT_ACCESS_FIELDS_READY = True


def _digits(value) -> str:
	return re.sub(r"\D", "", cstr(value or ""))


def _iso_from_e164(e164: str) -> str | None:
	digits = _digits(e164)
	# Longest dial match
	pairs = sorted(_DIAL_BY_ISO.items(), key=lambda kv: -len(kv[1]))
	for iso, dial in pairs:
		if digits.startswith(dial):
			return iso
	return None


def _phone_seen_before(e164: str) -> bool:
	digits = _digits(e164)
	if len(digits) < 8:
		return True  # treat invalid as "seen" so we never mint a PIN
	tail = digits[-8:]
	cust_or = [["mobile_no", "like", f"%{tail}%"]]
	if frappe.db.has_column("Customer", "custom_client_phone_e164"):
		cust_or.append(["custom_client_phone_e164", "like", f"%{tail}%"])
	for row in frappe.get_all(
		"Customer",
		filters={"disabled": 0},
		or_filters=cust_or,
		fields=["name", "mobile_no"]
		+ (["custom_client_phone_e164"] if frappe.db.has_column("Customer", "custom_client_phone_e164") else []),
		limit_page_length=20,
		ignore_permissions=True,
	):
		mob = _digits(row.mobile_no)
		cred = _digits(getattr(row, "custom_client_phone_e164", None))
		if mob and (mob == digits or mob.endswith(digits) or digits.endswith(mob)):
			return True
		if cred and (cred == digits or cred.endswith(digits) or digits.endswith(cred)):
			return True
	lead_or = [
		["mobile_no", "like", f"%{tail}%"],
		["whatsapp_no", "like", f"%{tail}%"],
		["phone", "like", f"%{tail}%"],
	]
	if frappe.db.has_column("Lead", "custom_client_phone_e164"):
		lead_or.append(["custom_client_phone_e164", "like", f"%{tail}%"])
	for row in frappe.get_all(
		"Lead",
		or_filters=lead_or,
		fields=["name", "mobile_no", "whatsapp_no", "phone"]
		+ (["custom_client_phone_e164"] if frappe.db.has_column("Lead", "custom_client_phone_e164") else []),
		limit_page_length=20,
		ignore_permissions=True,
	):
		for field in ("mobile_no", "whatsapp_no", "phone", "custom_client_phone_e164"):
			mob = _digits(getattr(row, field, None))
			if mob and (mob == digits or mob.endswith(digits) or digits.endswith(mob)):
				return True
	return False


# Client PIN: 6 digits, first digit < 5 (0–4). Staff ops PINs use first digit > 3 (4–9).
CLIENT_ACCESS_PIN_LEN = 6
CLIENT_ACCESS_PIN_FIRST_DIGITS = "01234"


def _client_pin_in_use(pin: str) -> bool:
	"""True when pin is on Customer, Lead, or Supplier (party access fields)."""
	raw = cstr(pin or "").strip()
	if not raw:
		return False
	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		for row in frappe.get_all(
			"Customer",
			filters={"custom_client_access_pin": raw},
			fields=["name", "customer_name"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			if not _customer_is_bucket(row.name, row.customer_name):
				return True
	if frappe.db.has_column("Lead", "custom_client_access_pin"):
		if frappe.db.exists("Lead", {"custom_client_access_pin": raw}):
			return True
	if frappe.db.has_column("Supplier", "custom_supplier_access_pin"):
		if frappe.db.exists("Supplier", {"custom_supplier_access_pin": raw}):
			return True
	return False


def pin_in_use_global(pin: str) -> bool:
	"""Party PINs + staff ops store + admin PIN — shared mint guard."""
	raw = cstr(pin or "").strip()
	if not raw:
		return False
	if _client_pin_in_use(raw):
		return True
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
			employee_ops_pin_taken,
		)
		from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
			_verify_pin_value,
		)

		if employee_ops_pin_taken(raw) or _verify_pin_value(raw):
			return True
	except Exception:
		pass
	return False


def _new_pin() -> str:
	"""Mint a client/supplier-access PIN: 6 digits, first digit in 0–4 (below 5)."""
	ensure_client_access_custom_fields()
	for _attempt in range(120):
		first = secrets.choice(CLIENT_ACCESS_PIN_FIRST_DIGITS)
		rest = f"{secrets.randbelow(100_000):05d}"
		candidate = f"{first}{rest}"
		if pin_in_use_global(candidate):
			continue
		return candidate
	frappe.throw(_("Could not allocate a unique client PIN"))


def _new_client_password(length: int = 12) -> str:
	"""Random portal password (same idea as staff `_rand_password`, shorter default)."""
	import string as _string

	specials = "!@#$%^*?"
	alphabet = _string.ascii_letters + _string.digits + specials
	chars = [
		secrets.choice(_string.ascii_uppercase),
		secrets.choice(_string.ascii_lowercase),
		secrets.choice(_string.digits),
		secrets.choice(specials),
	]
	chars += [secrets.choice(alphabet) for _ in range(max(0, length - 4))]
	secrets.SystemRandom().shuffle(chars)
	return "".join(chars)


def _portal_base_url() -> str:
	"""Prefer shop URL from site config; fall back to request host."""
	for key in ("shop_url", "ecommerce_url", "hostname"):
		val = frappe.conf.get(key)
		if val:
			url = cstr(val).rstrip("/")
			if not url.startswith("http"):
				url = "https://" + url
			return url
	try:
		return frappe.utils.get_url().rstrip("/")
	except Exception:
		return ""


def _send_pin_message(to_e164: str, pin: str, portal_url: str) -> dict:
	"""Best-effort Twilio WhatsApp (preferred) or SMS."""
	settings = _ensure_sms_settings()
	if not cint(settings.get("enabled")) or not _twilio_configured(settings):
		return {"sent": False, "reason": "sms_disabled"}

	account_sid = cstr(settings.get("account_sid") or "").strip()
	from_raw = _normalize_e164(cstr(settings.get("from_number") or ""))
	try:
		auth_token = settings.get_password("auth_token", raise_exception=False) or ""
	except Exception:
		auth_token = ""
	auth_token = cstr(auth_token).strip()
	if not account_sid or not auth_token or not from_raw:
		return {"sent": False, "reason": "incomplete_twilio"}

	body = (
		f"Tu PIN de acceso es {pin}. "
		f"Guardalo para ver tus consultas: {portal_url or '/cliente'}"
	)[:1500]

	# Prefer WhatsApp channel when From is already a WhatsApp sender,
	# otherwise send plain SMS (still Twilio — "Trillo" in product notes).
	use_wa = "whatsapp" in cstr(settings.get("from_number") or "").lower() or from_raw.startswith(
		"whatsapp:"
	)
	from_number = from_raw if from_raw.startswith("whatsapp:") else (
		f"whatsapp:{from_raw}" if use_wa else from_raw
	)
	to_number = to_e164 if to_e164.startswith("whatsapp:") else (
		f"whatsapp:{to_e164}" if use_wa else to_e164
	)

	try:
		result = _twilio_send_sms(
			account_sid=account_sid,
			auth_token=auth_token,
			from_number=from_number,
			to_number=to_number,
			body=body,
		)
		return {
			"sent": True,
			"channel": "whatsapp" if use_wa else "sms",
			"sid": result.get("sid"),
		}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Client access PIN Twilio send failed")
		# If WhatsApp failed, try plain SMS once.
		if use_wa:
			try:
				result = _twilio_send_sms(
					account_sid=account_sid,
					auth_token=auth_token,
					from_number=from_raw.replace("whatsapp:", ""),
					to_number=to_e164.replace("whatsapp:", ""),
					body=body,
				)
				return {"sent": True, "channel": "sms_fallback", "sid": result.get("sid")}
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Client access PIN SMS fallback failed")
		return {"sent": False, "reason": "twilio_error"}


def _customer_is_bucket(name=None, customer_name=None) -> bool:
	"""Walk-in placeholders (Consumidor Final / Uncategorized) must not own PINs or shared order lists."""
	from erpnext.erpnext_integrations.ecommerce_api.api import _is_bucket_customer

	cust = cstr(name or "").strip()
	label = cstr(customer_name or "").strip()
	if cust and not label and frappe.db.exists("Customer", cust):
		label = cstr(frappe.db.get_value("Customer", cust, "customer_name") or "")
	return _is_bucket_customer(cust or None, label or None)


def _scrub_bucket_customer_credentials():
	"""Drop portal PIN/phone stamped on shared walk-in Customers (legacy leak)."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		CONSUMIDOR_FINAL_NAME,
		UNCATEGORIZED_CUSTOMER_NAME,
	)

	if not frappe.db.has_column("Customer", "custom_client_access_pin"):
		return
	labels = (CONSUMIDOR_FINAL_NAME.lower(), UNCATEGORIZED_CUSTOMER_NAME.lower())
	rows = frappe.db.sql(
		"""
		SELECT name FROM `tabCustomer`
		WHERE LOWER(TRIM(customer_name)) IN %s
		""",
		(labels,),
	)
	for (name,) in rows or ():
		updates = {"custom_client_access_pin": None}
		if frappe.db.has_column("Customer", "custom_client_phone_e164"):
			updates["custom_client_phone_e164"] = None
		if frappe.db.has_column("Customer", "custom_client_login_email"):
			updates["custom_client_login_email"] = None
		if frappe.db.has_column("Customer", "custom_client_password_hash"):
			updates["custom_client_password_hash"] = None
		frappe.db.set_value("Customer", name, updates, update_modified=False)


def _stamp_party(doctype: str, name: str, pin: str, e164: str):
	if not name or not frappe.db.exists(doctype, name):
		return
	# Never put portal credentials on the shared walk-in Customer — every guest
	# would overwrite the same PIN and list_consultas would leak all CF orders.
	if doctype == "Customer" and _customer_is_bucket(name):
		return
	updates = {}
	if doctype == "Supplier":
		if frappe.db.has_column(doctype, "custom_supplier_access_pin"):
			updates["custom_supplier_access_pin"] = pin
		if e164 and frappe.db.has_column(doctype, "custom_supplier_phone_e164"):
			updates["custom_supplier_phone_e164"] = e164
		if e164 and frappe.db.has_column("Supplier", "mobile_no"):
			if not frappe.db.get_value("Supplier", name, "mobile_no"):
				updates["mobile_no"] = e164
	else:
		if frappe.db.has_column(doctype, "custom_client_access_pin"):
			updates["custom_client_access_pin"] = pin
		if e164 and frappe.db.has_column(doctype, "custom_client_phone_e164"):
			updates["custom_client_phone_e164"] = e164
		if doctype == "Customer" and e164 and frappe.db.has_column("Customer", "mobile_no"):
			if not frappe.db.get_value("Customer", name, "mobile_no"):
				updates["mobile_no"] = e164
	if updates:
		frappe.db.set_value(doctype, name, updates, update_modified=False)


@frappe.whitelist(allow_guest=True)
def _existing_pin_for_e164(e164: str) -> str | None:
	"""Return an admin/party PIN already linked to this phone, if any."""
	tail = _digits(e164)[-8:]
	if len(tail) < 8:
		return None
	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		fields = ["name", "customer_name", "custom_client_access_pin", "mobile_no"]
		if frappe.db.has_column("Customer", "custom_client_phone_e164"):
			fields.append("custom_client_phone_e164")
		or_filters = [["mobile_no", "like", f"%{tail}%"]]
		if frappe.db.has_column("Customer", "custom_client_phone_e164"):
			or_filters.append(["custom_client_phone_e164", "like", f"%{tail}%"])
		for row in frappe.get_all(
			"Customer",
			or_filters=or_filters,
			fields=fields,
			limit_page_length=20,
			ignore_permissions=True,
		):
			if _customer_is_bucket(row.name, row.customer_name):
				continue
			cred = _digits(getattr(row, "custom_client_phone_e164", None) or row.mobile_no)
			if not cred.endswith(tail):
				continue
			pin = cstr(getattr(row, "custom_client_access_pin", None) or "").strip()
			if pin:
				return pin
	if frappe.db.has_column("Lead", "custom_client_access_pin"):
		fields = ["name", "mobile_no", "custom_client_access_pin"]
		if frappe.db.has_column("Lead", "custom_client_phone_e164"):
			fields.append("custom_client_phone_e164")
		or_filters = [["mobile_no", "like", f"%{tail}%"]]
		if frappe.db.has_column("Lead", "custom_client_phone_e164"):
			or_filters.append(["custom_client_phone_e164", "like", f"%{tail}%"])
		for row in frappe.get_all(
			"Lead",
			or_filters=or_filters,
			fields=fields,
			limit_page_length=20,
			ignore_permissions=True,
		):
			cred = _digits(getattr(row, "custom_client_phone_e164", None) or row.mobile_no)
			if not cred.endswith(tail):
				continue
			pin = cstr(getattr(row, "custom_client_access_pin", None) or "").strip()
			if pin:
				return pin
	return None


def issue_client_access_pin(
	guest_phone=None,
	guest_name=None,
	guest_email=None,
	customer=None,
	lead=None,
	allowed_countries=None,
	send=1,
	force_new=0,
	mint_if_missing=1,
):
	"""Mint (or reuse) a 6-digit PIN for a guest phone.

	Only issues a *new* PIN + outbound message when the number was never seen
	and its country ISO is in ``allowed_countries`` (default ``["AR"]``).
	Always returns the PIN when one already exists for this party.

	``mint_if_missing=0``: Consulta-only path — return an admin/party PIN if one
	already exists, but never mint a new one.
	"""
	ensure_client_access_custom_fields()
	e164 = _normalize_e164(cstr(guest_phone or ""))
	if not e164 or len(_digits(e164)) < 8:
		return {"ok": False, "reason": "invalid_phone"}

	if isinstance(allowed_countries, str):
		try:
			allowed_countries = frappe.parse_json(allowed_countries)
		except Exception:
			allowed_countries = [allowed_countries]
	allowed = [
		cstr(x).strip().upper()
		for x in (allowed_countries or ["AR"])
		if cstr(x).strip()
	] or ["AR"]

	iso = _iso_from_e164(e164) or ""
	if iso and iso not in allowed and not cint(force_new):
		return {"ok": False, "reason": "country_not_allowed", "country": iso}

	customer = cstr(customer or "").strip() or None
	lead = cstr(lead or "").strip() or None
	# Walk-in bucket is shared — never attach PIN/phone there.
	if customer and _customer_is_bucket(customer):
		customer = None

	# Reuse existing PIN on linked party (or any party already tied to this phone).
	existing_pin = None
	if customer and frappe.db.exists("Customer", customer):
		existing_pin = frappe.db.get_value("Customer", customer, "custom_client_access_pin")
	if not existing_pin and lead and frappe.db.exists("Lead", lead):
		existing_pin = frappe.db.get_value("Lead", lead, "custom_client_access_pin")
	if not existing_pin:
		existing_pin = _existing_pin_for_e164(e164)

	seen = _phone_seen_before(e164)
	is_new = (not seen) or cint(force_new)

	pin = cstr(existing_pin or "").strip()
	issued_new = False
	if not pin and not cint(mint_if_missing):
		return {
			"ok": False,
			"reason": "no_existing_pin",
			"phone_e164": e164,
			"country": iso,
			"portal_path": "/cliente",
		}
	if not pin and is_new:
		pin = _new_pin()
		issued_new = True
	elif not pin and seen:
		# Known phone without PIN — mint silently, do not spam WhatsApp unless send+force
		pin = _new_pin()
		issued_new = True
		send = 0 if not cint(force_new) else send

	if customer:
		_stamp_party("Customer", customer, pin, e164)
	if lead:
		_stamp_party("Lead", lead, pin, e164)
	# If no party yet but brand-new phone, still stamp nothing — caller links later.
	frappe.db.commit()

	portal = f"{_portal_base_url()}/cliente"
	send_result = {"sent": False, "reason": "skipped"}
	if cint(send) and issued_new and pin:
		send_result = _send_pin_message(e164, pin, portal)

	return {
		"ok": True,
		"pin": pin,
		"phone_e164": e164,
		"country": iso,
		"is_new_number": bool(is_new and issued_new),
		"portal_path": "/cliente",
		"portal_url": portal,
		"send": send_result,
	}


@frappe.whitelist(allow_guest=True)
def resolve_client_access_pin(pin=None):
	"""Resolve a 6-digit CRM client PIN for login / roleplay (no ERP User).

	Employee ops PINs and the admin PIN are rejected — staff must not sign in
	via PIN; only clients may.
	"""
	ensure_client_access_custom_fields()
	raw = cstr(pin or "").strip()
	if not raw.isdigit() or len(raw) != CLIENT_ACCESS_PIN_LEN:
		return {"ok": False, "reason": "invalid", "kind": None}

	from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
		_pin_lockout_check,
		_pin_record_failure,
	)

	_pin_lockout_check()

	# Staff / admin PINs must never authenticate as a client.
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
			employee_ops_pin_taken,
		)
		from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
			_verify_pin_value,
		)

		if _verify_pin_value(raw) or employee_ops_pin_taken(raw):
			# Count it: otherwise this branch is a free oracle for staff/admin PINs.
			_pin_record_failure()
			return {"ok": False, "reason": "staff_pin", "kind": "staff"}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "resolve_client_access_pin staff check")

	customer = None
	customer_name = None
	phone_e164 = None
	lead = None
	lead_name = None

	default_price_list = None
	catalog_hide_prices = 0
	catalog_lang = "es"

	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		try:
			from erpnext.erpnext_integrations.ecommerce_api.crm_customer_fields import (
				ensure_catalog_price_fields,
				normalize_catalog_lang,
			)

			ensure_catalog_price_fields()
		except Exception:
			normalize_catalog_lang = lambda v: "es"  # noqa: E731
		cust_fields = ["name", "customer_name", "mobile_no", "custom_client_phone_e164", "default_price_list"]
		if frappe.db.has_column("Customer", "custom_catalog_hide_prices"):
			cust_fields.append("custom_catalog_hide_prices")
		if frappe.db.has_column("Customer", "custom_catalog_lang"):
			cust_fields.append("custom_catalog_lang")
		row = frappe.db.get_value(
			"Customer",
			{"custom_client_access_pin": raw, "disabled": 0},
			cust_fields,
			as_dict=True,
		)
		if row and not _customer_is_bucket(row.name, row.customer_name):
			customer = row.name
			customer_name = cstr(row.customer_name or row.name).strip() or row.name
			phone_e164 = _normalize_e164(
				cstr(getattr(row, "custom_client_phone_e164", None) or row.mobile_no or "")
			) or None
			default_price_list = cstr(getattr(row, "default_price_list", None) or "").strip() or None
			catalog_hide_prices = 1 if cint(getattr(row, "custom_catalog_hide_prices", 0)) else 0
			catalog_lang = normalize_catalog_lang(getattr(row, "custom_catalog_lang", None))
		elif row and _customer_is_bucket(row.name, row.customer_name):
			# Legacy PIN on Consumidor Final — scrub so it cannot gate the whole bucket.
			_scrub_bucket_customer_credentials()

	if not customer and frappe.db.has_column("Lead", "custom_client_access_pin"):
		fields = ["name", "lead_name", "mobile_no", "whatsapp_no", "phone"]
		if frappe.db.has_column("Lead", "custom_client_phone_e164"):
			fields.append("custom_client_phone_e164")
		row = frappe.db.get_value(
			"Lead",
			{"custom_client_access_pin": raw},
			fields,
			as_dict=True,
		)
		if row:
			lead = row.name
			lead_name = cstr(row.lead_name or row.name).strip() or row.name
			phone_e164 = _normalize_e164(
				cstr(
					getattr(row, "custom_client_phone_e164", None)
					or row.whatsapp_no
					or row.mobile_no
					or row.phone
					or ""
				)
			) or None

	if not customer and not lead:
		_pin_record_failure()
		return {"ok": False, "reason": "not_found", "kind": None}

	return {
		"ok": True,
		"kind": "client",
		"reason": None,
		"customer": customer,
		"customer_name": customer_name or lead_name,
		"lead": lead,
		"phone_e164": phone_e164,
		"pin": raw,
		"portal_path": "/cliente",
		"default_price_list": default_price_list,
		"catalog_hide_prices": catalog_hide_prices,
		"catalog_lang": catalog_lang,
	}


def _normalize_login_email(value) -> str:
	return cstr(value or "").strip().lower()


def _normalize_login_id(value) -> str:
	"""Normalize an email or username used as a client portal login handle."""
	return cstr(value or "").strip().lower()


def _validate_login_id(value) -> str:
	"""Validate and normalize a portal user: email or arbitrary username."""
	login_id = _normalize_login_id(value)
	if not login_id:
		return ""
	if len(login_id) > 190:
		frappe.throw(_("Portal user is too long"), frappe.ValidationError)
	if re.search(r"[\r\n\t\x00-\x1f\x7f]", login_id):
		frappe.throw(_("Portal user contains invalid characters"), frappe.ValidationError)
	if "@" in login_id:
		if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", login_id):
			frappe.throw(_("Enter a valid email or username"), frappe.ValidationError)
	return login_id


def _hash_client_password(password: str, salt: bytes | None = None) -> str:
	"""Store as pbkdf2_sha256$rounds$salt_hex$dk_hex (never plaintext)."""
	raw = cstr(password or "")
	salt = salt or secrets.token_bytes(16)
	dk = hashlib.pbkdf2_hmac(
		"sha256",
		raw.encode("utf-8"),
		salt,
		_CLIENT_PASSWORD_ROUNDS,
	)
	return (
		f"pbkdf2_sha256${_CLIENT_PASSWORD_ROUNDS}$"
		f"{binascii.hexlify(salt).decode()}${binascii.hexlify(dk).decode()}"
	)


def _verify_client_password(password: str, stored: str) -> bool:
	blob = cstr(stored or "").strip()
	if not blob or not cstr(password or ""):
		return False
	parts = blob.split("$")
	if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
		return False
	try:
		rounds = int(parts[1])
		salt = binascii.unhexlify(parts[2])
		expected = binascii.unhexlify(parts[3])
	except Exception:
		return False
	dk = hashlib.pbkdf2_hmac("sha256", cstr(password).encode("utf-8"), salt, rounds)
	return secrets.compare_digest(dk, expected)


def _identity_from_customer_row(row, pin: str) -> dict:
	try:
		from erpnext.erpnext_integrations.ecommerce_api.crm_customer_fields import (
			normalize_catalog_lang,
		)
	except Exception:
		normalize_catalog_lang = lambda v: "es"  # noqa: E731
	phone_e164 = _normalize_e164(
		cstr(getattr(row, "custom_client_phone_e164", None) or row.mobile_no or "")
	) or None
	return {
		"ok": True,
		"kind": "client",
		"reason": None,
		"customer": row.name,
		"customer_name": cstr(row.customer_name or row.name).strip() or row.name,
		"lead": None,
		"phone_e164": phone_e164,
		"pin": cstr(pin or "").strip(),
		"portal_path": "/cliente",
		"default_price_list": cstr(getattr(row, "default_price_list", None) or "").strip()
		or None,
		"catalog_hide_prices": 1 if cint(getattr(row, "custom_catalog_hide_prices", 0)) else 0,
		"catalog_lang": normalize_catalog_lang(getattr(row, "custom_catalog_lang", None)),
		"has_password": bool(cstr(getattr(row, "custom_client_password_hash", None) or "").strip()),
		"login_email": _normalize_login_email(
			getattr(row, "custom_client_login_email", None) or getattr(row, "email_id", None)
		)
		or None,
	}


def _identity_from_lead_row(row, pin: str) -> dict:
	phone_e164 = _normalize_e164(
		cstr(
			getattr(row, "custom_client_phone_e164", None)
			or getattr(row, "whatsapp_no", None)
			or row.mobile_no
			or getattr(row, "phone", None)
			or ""
		)
	) or None
	return {
		"ok": True,
		"kind": "client",
		"reason": None,
		"customer": None,
		"customer_name": cstr(row.lead_name or row.name).strip() or row.name,
		"lead": row.name,
		"phone_e164": phone_e164,
		"pin": cstr(pin or "").strip(),
		"portal_path": "/cliente",
		"default_price_list": None,
		"catalog_hide_prices": 0,
		"catalog_lang": "es",
		"has_password": bool(cstr(getattr(row, "custom_client_password_hash", None) or "").strip()),
		"login_email": _normalize_login_email(
			getattr(row, "custom_client_login_email", None) or getattr(row, "email_id", None)
		)
		or None,
	}


def _find_party_by_login_email(email: str):
	"""Return (doctype, name) for a login email — Customer preferred over Lead."""
	ensure_client_access_custom_fields()
	email = _normalize_login_email(email)
	if not email or "@" not in email:
		return None, None

	if frappe.db.has_column("Customer", "custom_client_login_email"):
		name = frappe.db.get_value(
			"Customer",
			{"custom_client_login_email": email, "disabled": 0},
			"name",
		)
		if name and not _customer_is_bucket(name):
			return "Customer", name
		# Fallback: match Customer.email_id when a password hash exists.
		for row in frappe.get_all(
			"Customer",
			filters={"disabled": 0, "email_id": email},
			fields=["name", "customer_name", "custom_client_password_hash"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			if _customer_is_bucket(row.name, row.customer_name):
				continue
			if cstr(row.custom_client_password_hash or "").strip():
				return "Customer", row.name

	if frappe.db.has_column("Lead", "custom_client_login_email"):
		name = frappe.db.get_value("Lead", {"custom_client_login_email": email}, "name")
		if name:
			return "Lead", name
		for row in frappe.get_all(
			"Lead",
			filters={"email_id": email},
			fields=["name", "custom_client_password_hash"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			if cstr(row.custom_client_password_hash or "").strip():
				return "Lead", row.name
	return None, None


def _find_party_by_login_username(handle: str):
	"""Return (doctype, name) for a non-email portal username / display name.

	Matches (in order): ``custom_client_login_email`` stored as a handle (no @),
	then a unique ``customer_name`` / ``lead_name`` among parties that have a
	portal password. Ambiguous names → no match (caller returns not_found).
	"""
	ensure_client_access_custom_fields()
	handle = cstr(handle or "").strip()
	if not handle or "@" in handle:
		return None, None
	handle_l = handle.lower()

	if frappe.db.has_column("Customer", "custom_client_login_email"):
		name = frappe.db.get_value(
			"Customer",
			{"custom_client_login_email": handle_l, "disabled": 0},
			"name",
		)
		if name and not _customer_is_bucket(name):
			return "Customer", name

	if frappe.db.has_column("Customer", "custom_client_password_hash"):
		cust_hits = frappe.db.sql(
			"""
			SELECT name, customer_name, custom_client_password_hash
			FROM `tabCustomer`
			WHERE IFNULL(disabled, 0) = 0
			  AND LOWER(TRIM(customer_name)) = %s
			LIMIT 8
			""",
			(handle_l,),
			as_dict=True,
		)
		cust_ok = []
		for row in cust_hits or []:
			if _customer_is_bucket(row.name, row.customer_name):
				continue
			if cstr(row.custom_client_password_hash or "").strip():
				cust_ok.append(row.name)
		if len(cust_ok) == 1:
			return "Customer", cust_ok[0]

	if frappe.db.has_column("Lead", "custom_client_login_email"):
		name = frappe.db.get_value(
			"Lead", {"custom_client_login_email": handle_l}, "name"
		)
		if name:
			return "Lead", name

	if frappe.db.has_column("Lead", "custom_client_password_hash"):
		lead_hits = frappe.db.sql(
			"""
			SELECT name, lead_name, custom_client_password_hash
			FROM `tabLead`
			WHERE LOWER(TRIM(IFNULL(lead_name, ''))) = %s
			LIMIT 8
			""",
			(handle_l,),
			as_dict=True,
		)
		lead_ok = [
			row.name
			for row in (lead_hits or [])
			if cstr(row.custom_client_password_hash or "").strip()
		]
		if len(lead_ok) == 1:
			return "Lead", lead_ok[0]
	return None, None


def _find_party_by_login_id(login_id: str):
	"""Email (with @) or username / client name (no @) → (doctype, name)."""
	raw = cstr(login_id or "").strip()
	if not raw:
		return None, None
	if "@" in raw:
		return _find_party_by_login_email(raw)
	return _find_party_by_login_username(raw)


def _login_email_taken(email: str, customer=None, lead=None) -> bool:
	email = _normalize_login_email(email)
	if not email:
		return False
	doctype, name = _find_party_by_login_email(email)
	if not name:
		return False
	if doctype == "Customer" and customer and name == customer:
		return False
	if doctype == "Lead" and lead and name == lead:
		return False
	return True


def _login_id_taken(login_id: str, customer=None, lead=None) -> bool:
	login_id = _normalize_login_id(login_id)
	if not login_id:
		return False
	doctype, name = _find_party_by_login_id(login_id)
	if not name:
		return False
	if doctype == "Customer" and customer and name == customer:
		return False
	if doctype == "Lead" and lead and name == lead:
		return False
	return True


@frappe.whitelist(allow_guest=True)
def resolve_client_access_password(email=None, password=None):
	"""Resolve portal identity by email **or username** + password.

	``email`` accepts a full login email (``a@b.c``) or a non-email username /
	client display name (e.g. ``Agustin``). Same response shape as PIN resolve;
	returns the existing PIN so IndexedDB sessions keep working.
	"""
	ensure_client_access_custom_fields()
	login_id = _validate_login_id(email)
	password = cstr(password or "")
	if not login_id or not password:
		return {"ok": False, "reason": "invalid", "kind": None}

	from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
		_pin_lockout_check,
		_pin_record_failure,
	)

	_pin_lockout_check()

	doctype, name = _find_party_by_login_id(login_id)
	if not doctype or not name:
		_pin_record_failure()
		return {"ok": False, "reason": "not_found", "kind": None}

	if doctype == "Customer":
		fields = [
			"name",
			"customer_name",
			"mobile_no",
			"email_id",
			"default_price_list",
			"custom_client_access_pin",
			"custom_client_phone_e164",
			"custom_client_login_email",
			"custom_client_password_hash",
		]
		for extra in ("custom_catalog_hide_prices", "custom_catalog_lang"):
			if frappe.db.has_column("Customer", extra):
				fields.append(extra)
		row = frappe.db.get_value("Customer", name, fields, as_dict=True)
		if not row or _customer_is_bucket(row.name, row.customer_name):
			_pin_record_failure()
			return {"ok": False, "reason": "not_found", "kind": None}
		stored = cstr(row.custom_client_password_hash or "").strip()
		if not stored or not _verify_client_password(password, stored):
			_pin_record_failure()
			return {"ok": False, "reason": "not_found", "kind": None}
		pin = cstr(row.custom_client_access_pin or "").strip()
		if not pin:
			# Password set without PIN somehow — mint silently so portal APIs work.
			pin = _new_pin()
			_stamp_party("Customer", row.name, pin, row.custom_client_phone_e164 or row.mobile_no)
			frappe.db.commit()
		return _identity_from_customer_row(row, pin)

	fields = [
		"name",
		"lead_name",
		"mobile_no",
		"whatsapp_no",
		"phone",
		"email_id",
		"custom_client_access_pin",
		"custom_client_phone_e164",
		"custom_client_login_email",
		"custom_client_password_hash",
	]
	row = frappe.db.get_value("Lead", name, fields, as_dict=True)
	if not row:
		_pin_record_failure()
		return {"ok": False, "reason": "not_found", "kind": None}
	stored = cstr(row.custom_client_password_hash or "").strip()
	if not stored or not _verify_client_password(password, stored):
		_pin_record_failure()
		return {"ok": False, "reason": "not_found", "kind": None}
	pin = cstr(row.custom_client_access_pin or "").strip()
	if not pin:
		pin = _new_pin()
		_stamp_party(
			"Lead",
			row.name,
			pin,
			row.custom_client_phone_e164 or row.whatsapp_no or row.mobile_no or row.phone,
		)
		frappe.db.commit()
	return _identity_from_lead_row(row, pin)


@frappe.whitelist(allow_guest=True)
def set_client_access_password(
	phone=None,
	pin=None,
	email=None,
	password=None,
	clear=0,
):
	"""After PIN auth: set/clear email+password for portal login.

	``clear=1`` removes the password hash (login email kept if provided).
	"""
	auth = _authenticate_client(phone, pin)
	customer = auth.get("customer")
	lead = auth.get("lead")
	ensure_client_access_custom_fields()

	doctype = "Customer" if customer else "Lead"
	name = customer or lead
	if not name:
		frappe.throw(_("No client account found"), frappe.ValidationError)

	login_email = _validate_login_id(email)

	if cint(clear):
		updates = {"custom_client_password_hash": None}
		if login_email:
			if _login_id_taken(login_email, customer=customer, lead=lead):
				frappe.throw(_("That username or email is already used by another account"), frappe.ValidationError)
			updates["custom_client_login_email"] = login_email
		frappe.db.set_value(doctype, name, updates, update_modified=True)
		if login_email and "@" in login_email and doctype == "Customer" and frappe.db.has_column("Customer", "email_id"):
			# Keep contact email in sync when clearing password but setting login email.
			if not frappe.db.get_value("Customer", name, "email_id"):
				frappe.db.set_value("Customer", name, "email_id", login_email, update_modified=False)
		frappe.db.commit()
		return {
			"ok": True,
			"cleared": True,
			"has_password": False,
			"login_email": login_email
			or _normalize_login_email(
				frappe.db.get_value(doctype, name, "custom_client_login_email")
			)
			or None,
		}

	password = cstr(password or "")
	if len(password) < CLIENT_PASSWORD_MIN_LEN:
		frappe.throw(
			_("Password must be at least {0} characters").format(CLIENT_PASSWORD_MIN_LEN),
			frappe.ValidationError,
		)
	if not login_email:
		# Prefer the existing login username/email, else Customer/Lead email_id.
		login_email = _normalize_login_id(
			frappe.db.get_value(doctype, name, "custom_client_login_email")
		)
		if not login_email:
			login_email = _normalize_login_email(frappe.db.get_value(doctype, name, "email_id"))
	if not login_email:
		frappe.throw(_("Portal User is required to set a password"), frappe.ValidationError)
	login_email = _validate_login_id(login_email)
	if _login_id_taken(login_email, customer=customer, lead=lead):
		frappe.throw(_("That username or email is already used by another account"), frappe.ValidationError)

	pw_hash = _hash_client_password(password)
	frappe.db.set_value(
		doctype,
		name,
		{
			"custom_client_login_email": login_email,
			"custom_client_password_hash": pw_hash,
		},
		update_modified=True,
	)
	if doctype == "Customer" and frappe.db.has_column("Customer", "email_id"):
		existing = _normalize_login_email(frappe.db.get_value("Customer", name, "email_id"))
		if not existing:
			frappe.db.set_value("Customer", name, "email_id", login_email, update_modified=False)
	elif doctype == "Lead" and frappe.db.has_column("Lead", "email_id"):
		existing = _normalize_login_email(frappe.db.get_value("Lead", name, "email_id"))
		if not existing:
			frappe.db.set_value("Lead", name, "email_id", login_email, update_modified=False)
	frappe.db.commit()
	return {
		"ok": True,
		"cleared": False,
		"has_password": True,
		"login_email": login_email,
	}


def _authenticate_client(phone=None, pin=None):
	"""Match a guest portal session. Raises a controlled error on bad input.

	Phone may be omitted when the browser already holds a valid client PIN —
	the party is resolved from the PIN alone (same uniqueness as
	``resolve_client_access_pin``).
	"""
	ensure_client_access_custom_fields()
	_scrub_bucket_customer_credentials()
	e164 = _normalize_e164(cstr(phone or ""))
	pin = cstr(pin or "").strip()
	if not pin or len(pin) < 4:
		frappe.throw(_("PIN is required"), frappe.ValidationError)

	from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
		_pin_lockout_check,
		_pin_record_failure,
	)

	_pin_lockout_check()

	matched_customer = None
	matched_lead = None

	# PIN-only: unique non-bucket Customer / Lead stamped with this PIN.
	if not e164:
		if frappe.db.has_column("Customer", "custom_client_access_pin"):
			row = frappe.db.get_value(
				"Customer",
				{"custom_client_access_pin": pin, "disabled": 0},
				["name", "customer_name", "mobile_no", "custom_client_phone_e164"],
				as_dict=True,
			)
			if row and not _customer_is_bucket(row.name, row.customer_name):
				matched_customer = row.name
				e164 = (
					_normalize_e164(
						cstr(getattr(row, "custom_client_phone_e164", None) or row.mobile_no or "")
					)
					or ""
				)
			elif row and _customer_is_bucket(row.name, row.customer_name):
				_scrub_bucket_customer_credentials()
		if not matched_customer and frappe.db.has_column("Lead", "custom_client_access_pin"):
			lead_row = frappe.db.get_value(
				"Lead",
				{"custom_client_access_pin": pin},
				["name", "mobile_no", "whatsapp_no", "phone", "custom_client_phone_e164"],
				as_dict=True,
			)
			if lead_row:
				matched_lead = lead_row.name
				e164 = (
					_normalize_e164(
						cstr(
							getattr(lead_row, "custom_client_phone_e164", None)
							or lead_row.mobile_no
							or lead_row.whatsapp_no
							or lead_row.phone
							or ""
						)
					)
					or ""
				)
		if not matched_customer and not matched_lead:
			_pin_record_failure()
			frappe.throw(_("Invalid phone or PIN"), frappe.AuthenticationError)
		digits = _digits(e164)
		tail = digits[-8:] if len(digits) >= 8 else digits
		return {
			"e164": e164,
			"pin": pin,
			"tail": tail,
			"customer": matched_customer,
			"lead": matched_lead,
		}

	digits = _digits(e164)
	tail = digits[-8:] if len(digits) >= 8 else digits

	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		for row in frappe.get_all(
			"Customer",
			filters={"custom_client_access_pin": pin, "disabled": 0},
			or_filters=[
				["mobile_no", "like", f"%{tail}%"],
				["custom_client_phone_e164", "like", f"%{tail}%"],
			],
			fields=["name", "customer_name", "mobile_no", "custom_client_phone_e164"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			if _customer_is_bucket(row.name, row.customer_name):
				continue
			cred = _digits(row.custom_client_phone_e164 or row.mobile_no)
			if cred and (cred == digits or cred.endswith(tail) or digits.endswith(cred)):
				matched_customer = row.name
				break

	if not matched_customer and frappe.db.has_column("Lead", "custom_client_access_pin"):
		for row in frappe.get_all(
			"Lead",
			filters={"custom_client_access_pin": pin},
			or_filters=[
				["mobile_no", "like", f"%{tail}%"],
				["whatsapp_no", "like", f"%{tail}%"],
				["custom_client_phone_e164", "like", f"%{tail}%"],
			],
			fields=["name", "lead_name", "mobile_no", "custom_client_phone_e164"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			cred = _digits(row.custom_client_phone_e164 or row.mobile_no)
			if cred and (cred == digits or cred.endswith(tail) or digits.endswith(cred)):
				matched_lead = row.name
				break

	if not matched_customer and not matched_lead:
		_pin_record_failure()
		frappe.throw(_("Invalid phone or PIN"), frappe.AuthenticationError)

	return {
		"e164": e164,
		"pin": pin,
		"tail": tail,
		"customer": matched_customer,
		"lead": matched_lead,
	}


def _pin_taken_by_other(pin: str, customer=None, lead=None) -> bool:
	raw = cstr(pin or "").strip()
	if not raw:
		return False
	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		for row in frappe.get_all(
			"Customer",
			filters={"custom_client_access_pin": raw},
			fields=["name", "customer_name"],
			limit_page_length=5,
			ignore_permissions=True,
		):
			if _customer_is_bucket(row.name, row.customer_name):
				continue
			if row.name != customer:
				return True
	if frappe.db.has_column("Lead", "custom_client_access_pin"):
		owner = frappe.db.get_value("Lead", {"custom_client_access_pin": raw}, "name")
		if owner and owner != lead:
			return True
	try:
		from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
			employee_ops_pin_taken,
		)
		from erpnext.erpnext_integrations.ecommerce_api.pos_session_api import (
			_verify_pin_value,
		)

		if employee_ops_pin_taken(raw) or _verify_pin_value(raw):
			return True
	except Exception:
		pass
	return False


def _optional_coord(value):
	raw = cstr(value if value is not None else "").strip()
	if not raw or raw.lower() in ("null", "undefined", "none"):
		return None
	try:
		return flt(value)
	except Exception:
		return None


def _primary_address_fields(addr_name) -> dict:
	"""Street + locality + map pin from the customer's primary Address."""
	empty = {
		"address_line1": "",
		"address_line2": "",
		"city": "",
		"state": "",
		"pincode": "",
		"country": "",
		"lat": None,
		"lng": None,
	}
	if not addr_name or not frappe.db.exists("Address", addr_name):
		return empty
	cols = ["address_line1", "address_line2", "city", "state", "pincode", "country"]
	for col in ("custom_latitude", "custom_longitude"):
		if frappe.db.has_column("Address", col):
			cols.append(col)
	row = frappe.db.get_value("Address", addr_name, cols, as_dict=True) or {}
	city = cstr(row.get("city") or "").strip()
	if city in ("-", "null", "undefined", "none"):
		city = ""

	def num(key):
		raw = row.get(key)
		if raw in (None, ""):
			return None
		try:
			return flt(raw)
		except Exception:
			return None

	return {
		"address_line1": cstr(row.get("address_line1") or "").strip(),
		"address_line2": cstr(row.get("address_line2") or "").strip(),
		"city": city,
		"state": cstr(row.get("state") or "").strip(),
		"pincode": cstr(row.get("pincode") or "").strip(),
		"country": cstr(row.get("country") or "").strip(),
		"lat": num("custom_latitude"),
		"lng": num("custom_longitude"),
	}


def _account_payload(auth: dict) -> dict:
	"""Contact fields the guest may see and edit."""
	customer = auth.get("customer")
	lead = auth.get("lead")
	try:
		from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
			client_account_editable,
		)

		account_editable = bool(client_account_editable())
	except Exception:
		account_editable = False

	out = {
		"ok": True,
		"customer": customer,
		"lead": lead,
		"customer_name": "",
		"email": "",
		"mobile_no": "",
		"client_phone_e164": auth.get("e164") or "",
		"pin": auth.get("pin") or "",
		"login_email": "",
		"has_password": False,
		"tax_id": "",
		"tax_category": "",
		"address_line1": "",
		"address_line2": "",
		"city": "",
		"state": "",
		"pincode": "",
		"country": "",
		"lat": None,
		"lng": None,
		"preferred_hours": "",
		"preferred_hour_slots": "",
		"zone": "",
		"catalog_lang": "es",
		# Company setting (default off) — portal form is read-only unless true.
		"account_editable": account_editable,
		"pending_suggestion": None,
	}
	if customer and frappe.db.exists("Customer", customer):
		fields = [
			"name",
			"customer_name",
			"email_id",
			"mobile_no",
			"tax_id",
			"tax_category",
			"customer_primary_address",
		]
		for extra in (
			"custom_client_phone_e164",
			"custom_client_access_pin",
			"custom_client_login_email",
			"custom_client_password_hash",
			"custom_preferred_hours",
			"custom_preferred_hour_slots",
			"custom_catalog_lang",
		):
			if frappe.db.has_column("Customer", extra):
				fields.append(extra)
		row = frappe.db.get_value("Customer", customer, fields, as_dict=True) or {}
		addr_name = row.get("customer_primary_address")
		if not addr_name or not frappe.db.exists("Address", addr_name):
			linked = frappe.get_all(
				"Address",
				filters=[
					["Dynamic Link", "link_doctype", "=", "Customer"],
					["Dynamic Link", "link_name", "=", customer],
					["disabled", "=", 0],
				],
				pluck="name",
				order_by="`tabAddress`.is_primary_address desc, `tabAddress`.modified desc",
				limit_page_length=1,
				ignore_permissions=True,
			)
			addr_name = linked[0] if linked else None
		addr = _primary_address_fields(addr_name)
		zone = ""
		try:
			from erpnext.erpnext_integrations.ecommerce_api.api import (
				_customer_delivery_zone_map,
			)

			zone = cstr(_customer_delivery_zone_map([customer]).get(customer) or "")
		except Exception:
			zone = ""
		try:
			from erpnext.erpnext_integrations.ecommerce_api.crm_customer_fields import (
				normalize_catalog_lang,
			)

			lang = normalize_catalog_lang(row.get("custom_catalog_lang"))
		except Exception:
			lang = "es"
		login_email = _normalize_login_email(
			row.get("custom_client_login_email") or row.get("email_id")
		)
		out.update(
			{
				"customer_name": cstr(row.get("customer_name") or ""),
				# Portal user may be an email or username, not necessarily email_id.
				"email": login_email or cstr(row.get("email_id") or ""),
				"mobile_no": cstr(row.get("mobile_no") or ""),
				"client_phone_e164": cstr(
					row.get("custom_client_phone_e164") or row.get("mobile_no") or auth.get("e164") or ""
				),
				"pin": cstr(row.get("custom_client_access_pin") or auth.get("pin") or ""),
				"login_email": login_email,
				"has_password": bool(cstr(row.get("custom_client_password_hash") or "").strip()),
				"tax_id": cstr(row.get("tax_id") or ""),
				"tax_category": cstr(row.get("tax_category") or ""),
				"address_line1": addr["address_line1"],
				"address_line2": addr["address_line2"],
				"city": addr["city"],
				"state": addr["state"],
				"pincode": addr["pincode"],
				"country": addr["country"],
				"lat": addr["lat"],
				"lng": addr["lng"],
				"preferred_hours": cstr(row.get("custom_preferred_hours") or ""),
				"preferred_hour_slots": cstr(row.get("custom_preferred_hour_slots") or ""),
				"zone": zone,
				"catalog_lang": lang,
			}
		)
		try:
			from erpnext.erpnext_integrations.ecommerce_api.creation_review_api import (
				get_pending_customer_suggestion,
			)

			out["pending_suggestion"] = get_pending_customer_suggestion(customer)
		except Exception:
			out["pending_suggestion"] = None
	elif lead and frappe.db.exists("Lead", lead):
		fields = ["name", "lead_name", "email_id", "mobile_no"]
		for extra in (
			"custom_client_phone_e164",
			"custom_client_access_pin",
			"custom_client_login_email",
			"custom_client_password_hash",
		):
			if frappe.db.has_column("Lead", extra):
				fields.append(extra)
		row = frappe.db.get_value("Lead", lead, fields, as_dict=True) or {}
		login_email = _normalize_login_email(
			row.get("custom_client_login_email") or row.get("email_id")
		)
		out.update(
			{
				"customer_name": cstr(row.get("lead_name") or ""),
				"email": login_email or cstr(row.get("email_id") or ""),
				"mobile_no": cstr(row.get("mobile_no") or ""),
				"client_phone_e164": cstr(
					row.get("custom_client_phone_e164") or row.get("mobile_no") or auth.get("e164") or ""
				),
				"pin": cstr(row.get("custom_client_access_pin") or auth.get("pin") or ""),
				"login_email": login_email,
				"has_password": bool(cstr(row.get("custom_client_password_hash") or "").strip()),
			}
		)
	return out


@frappe.whitelist(allow_guest=True)
def get_client_account(phone=None, pin=None):
	"""Guest portal: contact card for the phone+PIN account."""
	return _account_payload(_authenticate_client(phone, pin))


@frappe.whitelist(allow_guest=True)
def suggest_client_account_change(
	phone=None,
	pin=None,
	customer_name=None,
	email=None,
	mobile_no=None,
	client_phone_e164=None,
	tax_id=None,
	tax_category=None,
	address_line1=None,
	preferred_hours=None,
	preferred_hour_slots=None,
	zone=None,
	change=None,
):
	"""Guest portal: queue personal-data edits for sales/admin Revisar.

	Does not mutate the live Customer. PIN cannot be suggested from here.
	"""
	auth = _authenticate_client(phone, pin)
	customer = cstr(auth.get("customer") or "").strip()
	if not customer:
		frappe.throw(
			_("A customer account is required to suggest changes"),
			frappe.ValidationError,
		)

	import json as _json

	raw = change
	if isinstance(raw, str):
		s = raw.strip()
		if not s or s.lower() in ("null", "undefined", "none"):
			raw = {}
		else:
			try:
				raw = _json.loads(s)
			except Exception:
				frappe.throw(_("Invalid suggestion change JSON"), frappe.ValidationError)
	if not isinstance(raw, dict):
		raw = {}

	patch = dict(raw)
	# Flat kwargs win over nested ``change`` (Flutter / form posts).
	if customer_name is not None:
		patch["customer_name"] = customer_name
	if email is not None:
		patch["email"] = email
	phone_raw = client_phone_e164 if client_phone_e164 is not None else mobile_no
	if phone_raw is not None:
		e164 = _normalize_e164(cstr(phone_raw)) if cstr(phone_raw).strip() else cstr(phone_raw).strip()
		patch["mobile_no"] = e164 or cstr(phone_raw).strip()
		patch["client_phone_e164"] = e164 or cstr(phone_raw).strip()
	if tax_id is not None:
		patch["tax_id"] = tax_id
	if tax_category is not None:
		patch["tax_category"] = tax_category
	if address_line1 is not None:
		patch["address_line1"] = address_line1
	if preferred_hours is not None:
		patch["preferred_hours"] = preferred_hours
	if preferred_hour_slots is not None:
		patch["preferred_hour_slots"] = preferred_hour_slots
	if zone is not None:
		patch["zone"] = zone

	# Never accept self-service PIN changes via suggestion.
	patch.pop("client_access_pin", None)
	patch.pop("pin", None)

	from erpnext.erpnext_integrations.ecommerce_api.creation_review_api import (
		REASON_CLIENT_SUGGESTION,
		suggest_customer_change,
	)

	return suggest_customer_change(
		customer_name=customer,
		change=patch,
		actor=f"client:{customer}",
		reason=REASON_CLIENT_SUGGESTION,
	)


@frappe.whitelist(allow_guest=True)
def update_client_account(
	phone=None,
	pin=None,
	customer_name=None,
	email=None,
	mobile_no=None,
	client_phone_e164=None,
	client_access_pin=None,
	tax_id=None,
	tax_category=None,
	address_line1=None,
	address_line2=None,
	city=None,
	state=None,
	pincode=None,
	country=None,
	lat=None,
	lng=None,
	preferred_hours=None,
	zone=None,
	catalog_lang=None,
):
	"""Guest portal: edit own contact / locality fields.

	Access PIN is mint/rotate-only (system or admin) — clients cannot set or
	change it here. ``client_access_pin`` is ignored; a different value is rejected.

	Self-edit is gated by Company setting ``allow_client_account_edit``
	(shop_ui ``clientPortal.accountEditable``, default off).
	"""
	auth = _authenticate_client(phone, pin)
	customer = auth.get("customer")
	lead = auth.get("lead")
	from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import (
		client_account_editable,
	)

	if not client_account_editable():
		frappe.throw(
			_("Account editing is disabled. Contact the seller to update your details."),
			frappe.ValidationError,
		)
	# Keep auth PIN; never accept a self-service PIN rewrite.
	requested_pin = cstr(client_access_pin or "").strip()
	if requested_pin and requested_pin != cstr(auth.get("pin") or "").strip():
		frappe.throw(
			_("PIN can only be changed by an administrator"),
			frappe.ValidationError,
		)

	phone_raw = client_phone_e164 if client_phone_e164 is not None else mobile_no
	new_e164 = None
	if phone_raw is not None and cstr(phone_raw).strip():
		new_e164 = _normalize_e164(cstr(phone_raw))
		if not new_e164 or len(_digits(new_e164)) < 8:
			frappe.throw(_("Enter a valid phone number"), frappe.ValidationError)

	lat_f = _optional_coord(lat)
	lng_f = _optional_coord(lng)
	has_geo = lat_f is not None and lng_f is not None and (lat_f or lng_f)
	line1 = cstr(address_line1).strip() if address_line1 is not None else ""
	if line1.lower() in ("null", "undefined", "none"):
		line1 = ""

	if customer:
		patch = {}
		# Display label — cannot go through update_customer(..., customer_name=…)
		# because that kwarg collides with update_customer's Customer-ID parameter.
		new_display_name = None
		if customer_name is not None and cstr(customer_name).strip():
			new_display_name = cstr(customer_name).strip()
		if email is not None:
			patch["email_id"] = cstr(email).strip()
		if new_e164:
			patch["mobile_no"] = new_e164
			patch["client_phone_e164"] = new_e164
		elif mobile_no is not None:
			patch["mobile_no"] = cstr(mobile_no).strip()
		if tax_id is not None:
			patch["tax_id"] = cstr(tax_id).strip()
		if tax_category is not None:
			patch["tax_category"] = cstr(tax_category).strip()
		if address_line1 is not None and not has_geo:
			patch["address_line1"] = line1
		if preferred_hours is not None:
			patch["preferred_hours"] = cstr(preferred_hours).strip()
		if zone is not None:
			patch["zone"] = cstr(zone).strip()
		if catalog_lang is not None:
			patch["catalog_lang"] = catalog_lang
		if patch:
			from erpnext.erpnext_integrations.ecommerce_api.api import update_customer

			update_customer(customer, **patch)
		if new_display_name is not None:
			frappe.db.set_value(
				"Customer",
				customer,
				"customer_name",
				new_display_name,
				update_modified=True,
			)
			frappe.db.commit()
		if has_geo and line1:
			from erpnext.erpnext_integrations.ecommerce_api.api import upsert_customer_address_place

			upsert_customer_address_place(
				customer=customer,
				address_line1=line1,
				address_line2=cstr(address_line2 or "").strip(),
				city=cstr(city or "").strip(),
				state=cstr(state or "").strip(),
				pincode=cstr(pincode or "").strip(),
				country=cstr(country or "").strip(),
				lat=lat_f,
				lng=lng_f,
			)
	elif lead:
		frappe.flags.ignore_permissions = True
		doc = frappe.get_doc("Lead", lead)
		if customer_name is not None and cstr(customer_name).strip():
			doc.lead_name = cstr(customer_name).strip()
		if email is not None:
			doc.email_id = cstr(email).strip()
		if new_e164:
			doc.mobile_no = new_e164
			if frappe.db.has_column("Lead", "custom_client_phone_e164"):
				doc.custom_client_phone_e164 = new_e164
		doc.save(ignore_permissions=True)
		frappe.flags.ignore_permissions = False
		frappe.db.commit()

	next_phone = new_e164 or auth.get("e164")
	next_pin = auth.get("pin")
	payload = _account_payload(_authenticate_client(next_phone, next_pin))
	# Leads have no Customer catalog_lang column; keep the choice on the response
	# so the portal can store it locally until the account becomes a customer.
	if not customer and catalog_lang is not None:
		try:
			from erpnext.erpnext_integrations.ecommerce_api.crm_customer_fields import (
				normalize_catalog_lang,
			)

			payload["catalog_lang"] = normalize_catalog_lang(catalog_lang)
		except Exception:
			payload["catalog_lang"] = "zh" if cstr(catalog_lang).strip().lower() in ("zh", "ch") else "es"
	return payload


def _so_tag_matches_client(tag_text: str, *, tail: str, e164: str, email: str = "") -> bool:
	"""Match guest SO tags to the portal session (phone tail / e164 / email)."""
	raw = cstr(tag_text or "")
	if not raw:
		return False
	digits = _digits(raw)
	e164_digits = _digits(e164)
	if tail and tail in digits:
		return True
	if e164_digits and len(e164_digits) >= 8 and e164_digits in digits:
		return True
	em = cstr(email or "").strip().lower()
	if em and f"guest_email:{em}" in raw.lower():
		return True
	return False


@frappe.whitelist(allow_guest=True)
def list_consultas_by_client_access(phone=None, pin=None, page_length=50):
	"""Guest portal: list orders for phone+PIN (no ERP User)."""
	auth = _authenticate_client(phone, pin)
	tail = auth["tail"]
	matched_customer = auth["customer"]
	matched_lead = auth["lead"]
	e164 = auth["e164"]

	from erpnext.erpnext_integrations.ecommerce_api.api import (
		GUEST_PREORDER_REMARKS_TAG,
		_display_status_from_row,
		_guest_preorder_tag_fieldname,
		get_guest_preorders_list,
	)

	# Real Customer → all SOs for that customer (desk + portal).
	# Bucket / Lead-only → guest-preorder tags + phone filter
	# (Consumidor Final is shared; never return every walk-in SO).
	tag_fn = _guest_preorder_tag_fieldname()
	customer_is_bucket = bool(matched_customer and _customer_is_bucket(matched_customer))
	filters = {}
	if matched_customer and not customer_is_bucket:
		filters["customer"] = matched_customer
	elif tag_fn:
		filters[tag_fn] = ["like", f"%{GUEST_PREORDER_REMARKS_TAG}%"]

	limit = max(1, min(cint(page_length) or 50, 100))
	# Bucket / lead path may need a wider scan then filter by phone tag.
	fetch_limit = limit if (matched_customer and not customer_is_bucket) else max(limit * 4, 100)

	rows = frappe.get_all(
		"Sales Order",
		filters=filters,
		fields=[
			"name",
			"customer",
			"customer_name",
			"transaction_date",
			"delivery_date",
			"status",
			"docstatus",
			"grand_total",
			"currency",
			tag_fn,
		]
		if tag_fn
		else [
			"name",
			"customer",
			"customer_name",
			"transaction_date",
			"delivery_date",
			"status",
			"docstatus",
			"grand_total",
			"currency",
		],
		order_by="modified desc",
		limit_page_length=fetch_limit,
		ignore_permissions=True,
	)

	out = []
	for r in rows:
		tag_text = cstr(r.get(tag_fn) if tag_fn else "")
		if matched_customer and not customer_is_bucket and r.customer == matched_customer:
			out.append(r)
			continue
		if _so_tag_matches_client(tag_text, tail=tail, e164=e164):
			out.append(r)
		if len(out) >= limit:
			break

	# Enrich display_status lightly via list helper when cheap — else compute from row.
	try:
		listed = get_guest_preorders_list(page_length=cint(page_length) or 50, scope="admin")
		by_name = {p.get("name"): p for p in (listed.get("preorders") or [])}
	except Exception:
		by_name = {}

	consultas = []
	for r in out:
		extra = by_name.get(r.name) or {}
		display = extra.get("display_status") or _display_status_from_row(
			r.docstatus, r.status, r.grand_total, 0
		)
		consultas.append(
			{
				"name": r.name,
				"customer": r.customer,
				"customer_name": r.customer_name,
				"transaction_date": r.transaction_date,
				"delivery_date": r.delivery_date,
				"status": r.status,
				"docstatus": r.docstatus,
				"display_status": display,
				"editable": cint(r.docstatus) == 0,
				"grand_total": r.grand_total,
				"currency": r.currency,
			}
		)

	return {
		"ok": True,
		"customer": None if customer_is_bucket else matched_customer,
		"lead": matched_lead,
		"consultas": consultas,
	}


def _require_users_table_perm():
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _require_app_permission

	_require_app_permission("tables.employees")


def _require_client_pin_staff():
	"""Admin / Usuarios / CRM / Pedidos staff may reveal or mint a client PIN."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import _can_app

	for pid in (
		"tables.employees",
		"tables.crm",
		"tables.orders.all",
		"tables.orders",
		"tables.orders.own",
	):
		if _can_app(pid):
			return
	frappe.throw(_("Not permitted to manage client PIN"))


def _assert_staff_can_touch_customer(customer: str) -> None:
	"""Respect sales visibility: assigned-only sellers cannot mint for others' clients."""
	from erpnext.erpnext_integrations.ecommerce_api.employee_api import (
		_acting_username,
		_assigned_customer_names,
		sales_visibility_scope,
	)

	scope = sales_visibility_scope()
	if scope in (None, "", "all"):
		return
	if scope == "none":
		frappe.throw(_("Not permitted for this customer"))
	uid = _acting_username() or ""
	assigned = set(_assigned_customer_names(uid)) if uid else set()
	if customer not in assigned:
		frappe.throw(_("Not permitted for this customer"))


@frappe.whitelist()
def ensure_client_access_pin(customer=None, lead=None, rotate=0):
	"""CRM / sales: return existing client PIN, or mint one if missing.

	``rotate=1`` always issues a new PIN (same as Usuarios → Rotar).
	Does not require tables.employees — tables.crm / Pedidos staff may call it
	so a vendedor can copy or generate a PIN for the client in Relaciones.
	"""
	_require_client_pin_staff()
	ensure_client_access_custom_fields()
	customer = cstr(customer or "").strip() or None
	lead = cstr(lead or "").strip() or None
	if not customer and not lead:
		frappe.throw(_("customer or lead is required"))
	if customer and _customer_is_bucket(customer):
		frappe.throw(_("Cannot assign a PIN to the walk-in customer"))
	if customer:
		if not frappe.db.exists("Customer", customer):
			frappe.throw(_("Customer not found"))
		_assert_staff_can_touch_customer(customer)
	if lead and not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead not found"))

	existing = ""
	if customer and frappe.db.has_column("Customer", "custom_client_access_pin"):
		existing = cstr(
			frappe.db.get_value("Customer", customer, "custom_client_access_pin") or ""
		).strip()
	if not existing and lead and frappe.db.has_column("Lead", "custom_client_access_pin"):
		existing = cstr(
			frappe.db.get_value("Lead", lead, "custom_client_access_pin") or ""
		).strip()

	pin = existing
	minted = False
	if cint(rotate) or not pin:
		pin = _new_pin()
		minted = True

	e164 = ""
	if customer:
		e164 = cstr(
			frappe.db.get_value("Customer", customer, "custom_client_phone_e164")
			or frappe.db.get_value("Customer", customer, "mobile_no")
			or ""
		)
	if not e164 and lead:
		e164 = cstr(
			frappe.db.get_value("Lead", lead, "custom_client_phone_e164")
			or frappe.db.get_value("Lead", lead, "mobile_no")
			or ""
		)
	e164 = _normalize_e164(e164) or e164
	if customer:
		_stamp_party("Customer", customer, pin, e164)
	if lead:
		_stamp_party("Lead", lead, pin, e164)
	frappe.db.commit()
	return {
		"ok": True,
		"pin": pin,
		"customer": customer,
		"lead": lead,
		"phone_e164": e164 or None,
		"minted": minted,
		"rotated": bool(cint(rotate) and minted),
		"portal_path": "/cliente",
		"portal_url": f"{_portal_base_url()}/cliente",
	}


@frappe.whitelist()
def set_client_access_password_staff(
	customer=None,
	lead=None,
	email=None,
	password=None,
	clear=0,
):
	"""CRM / Relaciones: set or clear portal email+password without client PIN auth.

	Same pattern as employee reset: leave ``password`` empty to mint a random one
	(returned once in the response). ``clear=1`` removes the hash.
	"""
	_require_client_pin_staff()
	ensure_client_access_custom_fields()
	customer = cstr(customer or "").strip() or None
	lead = cstr(lead or "").strip() or None
	if not customer and not lead:
		frappe.throw(_("customer or lead is required"), frappe.ValidationError)
	if customer and _customer_is_bucket(customer):
		frappe.throw(_("Cannot assign a password to the walk-in customer"), frappe.ValidationError)
	if customer:
		if not frappe.db.exists("Customer", customer):
			frappe.throw(_("Customer not found"), frappe.DoesNotExistError)
		_assert_staff_can_touch_customer(customer)
	if lead and not frappe.db.exists("Lead", lead):
		frappe.throw(_("Lead not found"), frappe.DoesNotExistError)

	doctype = "Customer" if customer else "Lead"
	name = customer or lead

	login_email = _validate_login_id(email)

	if cint(clear):
		updates = {"custom_client_password_hash": None}
		if login_email:
			if _login_id_taken(login_email, customer=customer, lead=lead):
				frappe.throw(
					_("That username or email is already used by another account"), frappe.ValidationError
				)
			updates["custom_client_login_email"] = login_email
		frappe.db.set_value(doctype, name, updates, update_modified=True)
		frappe.db.commit()
		return {
			"ok": True,
			"cleared": True,
			"has_password": False,
			"login_email": login_email
			or _normalize_login_email(
				frappe.db.get_value(doctype, name, "custom_client_login_email")
			)
			or None,
			"password": None,
			"customer": customer,
			"lead": lead,
		}

	chosen = cstr(password or "").strip()
	minted = False
	if not chosen:
		chosen = _new_client_password()
		minted = True
	elif len(chosen) < CLIENT_PASSWORD_MIN_LEN:
		frappe.throw(
			_("Password must be at least {0} characters").format(CLIENT_PASSWORD_MIN_LEN),
			frappe.ValidationError,
		)

	if not login_email:
		login_email = _normalize_login_id(
			frappe.db.get_value(doctype, name, "custom_client_login_email")
		)
		if not login_email:
			login_email = _normalize_login_email(frappe.db.get_value(doctype, name, "email_id"))
	if not login_email:
		frappe.throw(_("Portal User is required to set a password"), frappe.ValidationError)
	login_email = _validate_login_id(login_email)
	if _login_id_taken(login_email, customer=customer, lead=lead):
		frappe.throw(_("That username or email is already used by another account"), frappe.ValidationError)

	pw_hash = _hash_client_password(chosen)
	frappe.db.set_value(
		doctype,
		name,
		{
			"custom_client_login_email": login_email,
			"custom_client_password_hash": pw_hash,
		},
		update_modified=True,
	)
	if doctype == "Customer" and frappe.db.has_column("Customer", "email_id"):
		existing = _normalize_login_email(frappe.db.get_value("Customer", name, "email_id"))
		if not existing:
			frappe.db.set_value("Customer", name, "email_id", login_email, update_modified=False)
	elif doctype == "Lead" and frappe.db.has_column("Lead", "email_id"):
		existing = _normalize_login_email(frappe.db.get_value("Lead", name, "email_id"))
		if not existing:
			frappe.db.set_value("Lead", name, "email_id", login_email, update_modified=False)
	frappe.db.commit()
	return {
		"ok": True,
		"cleared": False,
		"has_password": True,
		"login_email": login_email,
		"password": chosen,
		"minted": minted,
		"customer": customer,
		"lead": lead,
	}


@frappe.whitelist()
def list_users_clients(search=None, page=1, page_length=100):
	"""Usuarios → Clientes: identity + PIN (not full Relaciones CRM)."""
	_require_users_table_perm()
	ensure_client_access_custom_fields()
	term = cstr(search or "").strip()
	limit = max(1, min(cint(page_length) or 100, 200))
	start = max(0, (cint(page) or 1) - 1) * limit
	fields = [
		"name",
		"customer_name",
		"mobile_no",
		"disabled",
		"modified",
	]
	if frappe.db.has_column("Customer", "custom_client_access_pin"):
		fields += ["custom_client_access_pin", "custom_client_phone_e164"]
	filters = {}
	or_filters = None
	if term:
		like = f"%{term}%"
		or_filters = [
			["name", "like", like],
			["customer_name", "like", like],
			["mobile_no", "like", like],
		]
		if frappe.db.has_column("Customer", "custom_client_access_pin"):
			or_filters.append(["custom_client_access_pin", "like", like])
			or_filters.append(["custom_client_phone_e164", "like", like])
	rows = frappe.get_all(
		"Customer",
		filters=filters,
		or_filters=or_filters,
		fields=fields,
		order_by="modified desc",
		limit_start=start,
		limit_page_length=limit,
		ignore_permissions=True,
	)
	clients = []
	for r in rows:
		clients.append(
			{
				"name": r.name,
				"customer_name": r.customer_name,
				"mobile_no": r.mobile_no,
				"phone_e164": getattr(r, "custom_client_phone_e164", None) or r.mobile_no,
				"client_access_pin": getattr(r, "custom_client_access_pin", None),
				"disabled": cint(r.disabled),
				"modified": r.modified,
			}
		)
	return {"clients": clients, "page": cint(page) or 1, "page_length": limit}


@frappe.whitelist()
def rotate_client_access_pin(customer=None, lead=None, send=0):
	"""Admin: mint a new client PIN and optionally re-send via Twilio."""
	_require_users_table_perm()
	ensure_client_access_custom_fields()
	customer = cstr(customer or "").strip() or None
	lead = cstr(lead or "").strip() or None
	if not customer and not lead:
		frappe.throw(_("customer or lead is required"))
	e164 = ""
	if customer and frappe.db.exists("Customer", customer):
		e164 = cstr(
			frappe.db.get_value("Customer", customer, "custom_client_phone_e164")
			or frappe.db.get_value("Customer", customer, "mobile_no")
			or ""
		)
	if not e164 and lead and frappe.db.exists("Lead", lead):
		e164 = cstr(
			frappe.db.get_value("Lead", lead, "custom_client_phone_e164")
			or frappe.db.get_value("Lead", lead, "mobile_no")
			or ""
		)
	e164 = _normalize_e164(e164) or e164
	pin = _new_pin()
	if customer:
		_stamp_party("Customer", customer, pin, e164)
	if lead:
		_stamp_party("Lead", lead, pin, e164)
	frappe.db.commit()
	portal = f"{_portal_base_url()}/cliente"
	send_result = {"sent": False, "reason": "skipped"}
	if cint(send) and e164:
		send_result = _send_pin_message(e164, pin, portal)
	return {
		"ok": True,
		"pin": pin,
		"customer": customer,
		"lead": lead,
		"phone_e164": e164 or None,
		"portal_path": "/cliente",
		"portal_url": portal,
		"send": send_result,
	}


@frappe.whitelist()
def list_users_suppliers(search=None, page=1, page_length=100):
	"""Usuarios → Proveedores: contact + estimated PIN + recent PO counts."""
	_require_users_table_perm()
	ensure_client_access_custom_fields()
	term = cstr(search or "").strip()
	limit = max(1, min(cint(page_length) or 100, 200))
	start = max(0, (cint(page) or 1) - 1) * limit
	fields = ["name", "supplier_name", "mobile_no", "email_id", "disabled", "modified"]
	if frappe.db.has_column("Supplier", "custom_supplier_access_pin"):
		fields += ["custom_supplier_access_pin", "custom_supplier_phone_e164"]
	filters = {}
	or_filters = None
	if term:
		like = f"%{term}%"
		or_filters = [
			["name", "like", like],
			["supplier_name", "like", like],
			["mobile_no", "like", like],
			["email_id", "like", like],
		]
	rows = frappe.get_all(
		"Supplier",
		filters=filters,
		or_filters=or_filters,
		fields=fields,
		order_by="supplier_name asc",
		limit_start=start,
		limit_page_length=limit,
		ignore_permissions=True,
	)
	names = [r.name for r in rows]
	po_stats = {}
	if names:
		# Recent open/submitted POs per supplier (cheap aggregate).
		for row in frappe.db.sql(
			"""
			select supplier, count(*) as cnt, max(transaction_date) as last_date
			from `tabPurchase Order`
			where supplier in %(names)s and docstatus < 2
			group by supplier
			""",
			{"names": names},
			as_dict=True,
		):
			po_stats[row.supplier] = {
				"po_count": cint(row.cnt),
				"last_po_date": row.last_date,
			}
	suppliers = []
	for r in rows:
		st = po_stats.get(r.name) or {}
		suppliers.append(
			{
				"name": r.name,
				"supplier_name": r.supplier_name,
				"mobile_no": r.mobile_no,
				"email": r.email_id,
				"phone_e164": getattr(r, "custom_supplier_phone_e164", None) or r.mobile_no,
				"supplier_access_pin": getattr(r, "custom_supplier_access_pin", None),
				"disabled": cint(r.disabled),
				"po_count": st.get("po_count") or 0,
				"last_po_date": st.get("last_po_date"),
				"modified": r.modified,
			}
		)
	return {"suppliers": suppliers, "page": cint(page) or 1, "page_length": limit}


@frappe.whitelist()
def ensure_supplier_access_pin(supplier=None, rotate=0):
	"""Mint or reuse estimated supplier PIN (no portal/SMS in v1)."""
	_require_users_table_perm()
	ensure_client_access_custom_fields()
	supplier = cstr(supplier or "").strip()
	if not supplier:
		frappe.throw(_("supplier is required"))
	if not frappe.db.exists("Supplier", supplier):
		frappe.throw(_("Supplier not found"))
	existing = None
	if frappe.db.has_column("Supplier", "custom_supplier_access_pin"):
		existing = cstr(frappe.db.get_value("Supplier", supplier, "custom_supplier_access_pin") or "").strip()
	pin = existing
	if cint(rotate) or not pin:
		pin = _new_pin()
	e164 = cstr(
		frappe.db.get_value("Supplier", supplier, "custom_supplier_phone_e164")
		or frappe.db.get_value("Supplier", supplier, "mobile_no")
		or ""
	)
	e164 = _normalize_e164(e164) or e164
	_stamp_party("Supplier", supplier, pin, e164)
	frappe.db.commit()
	return {
		"ok": True,
		"supplier": supplier,
		"pin": pin,
		"phone_e164": e164 or None,
		"rotated": bool(cint(rotate) or not existing),
	}


# ---------------------------------------------------------------------------
# Temporary browser session (walk-in) — not a Customer account
# ---------------------------------------------------------------------------

GUEST_BROWSER_KV_SCOPE = "guest_browser_session"
GUEST_BROWSER_TAG_PREFIX = "guest_browser:"
_GUEST_BROWSER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_GUEST_BROWSER_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")


def _guest_browser_secret_hash(browser_id: str, secret: str) -> str:
	return hashlib.sha256(f"{browser_id}:{secret}".encode("utf-8")).hexdigest()


def _normalize_guest_browser_creds(browser_id=None, secret=None) -> tuple[str, str]:
	bid = cstr(browser_id or "").strip()
	sec = cstr(secret or "").strip()
	if not _GUEST_BROWSER_ID_RE.match(bid) or not _GUEST_BROWSER_SECRET_RE.match(sec):
		frappe.throw(_("Invalid browser session"), frappe.ValidationError)
	return bid, sec


def ensure_guest_browser_session(browser_id=None, secret=None):
	"""Register (or verify) a temp browser session. Stores hash only — not the secret."""
	from erpnext.erpnext_integrations.ecommerce_api.ops_kv import kv_get, kv_set

	bid, sec = _normalize_guest_browser_creds(browser_id, secret)
	digest = _guest_browser_secret_hash(bid, sec)
	_name, row = kv_get(GUEST_BROWSER_KV_SCOPE, bid)
	if row.get("secret_hash"):
		if not secrets.compare_digest(cstr(row.get("secret_hash")), digest):
			frappe.throw(_("Invalid browser session"), frappe.AuthenticationError)
		row["touched_at"] = frappe.utils.now_datetime().isoformat()
		kv_set(GUEST_BROWSER_KV_SCOPE, bid, row)
		frappe.db.commit()
		return {"ok": True, "browser_id": bid, "created": False}
	kv_set(
		GUEST_BROWSER_KV_SCOPE,
		bid,
		{
			"secret_hash": digest,
			"created_at": frappe.utils.now_datetime().isoformat(),
			"touched_at": frappe.utils.now_datetime().isoformat(),
		},
	)
	frappe.db.commit()
	return {"ok": True, "browser_id": bid, "created": True}


@frappe.whitelist(allow_guest=True)
def register_guest_browser_session(browser_id=None, secret=None):
	"""Whitelist wrapper so the storefront can mint a temp session before checkout."""
	return ensure_guest_browser_session(browser_id=browser_id, secret=secret)


@frappe.whitelist(allow_guest=True)
def list_consultas_by_guest_browser(browser_id=None, secret=None, page_length=50):
	"""Guest portal (this device): orders tagged to this browser session only."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		GUEST_PREORDER_REMARKS_TAG,
		_display_status_from_row,
		_guest_preorder_tag_fieldname,
		get_guest_preorders_list,
	)

	bid, sec = _normalize_guest_browser_creds(browser_id, secret)
	ensure_guest_browser_session(browser_id=bid, secret=sec)

	tag_fn = _guest_preorder_tag_fieldname()
	needle = f"{GUEST_BROWSER_TAG_PREFIX}{bid}"
	filters = {}
	if tag_fn:
		filters[tag_fn] = ["like", f"%{needle}%"]
	else:
		frappe.throw(_("Guest order tags unavailable"), frappe.ValidationError)

	limit = max(1, min(cint(page_length) or 50, 100))
	rows = frappe.get_all(
		"Sales Order",
		filters=filters,
		fields=[
			"name",
			"customer",
			"customer_name",
			"transaction_date",
			"delivery_date",
			"status",
			"docstatus",
			"grand_total",
			"currency",
			tag_fn,
		],
		order_by="modified desc",
		limit_page_length=limit,
		ignore_permissions=True,
	)

	# Defense in depth: require guest_preorder tag + exact browser id token.
	out = []
	for r in rows:
		tag_text = cstr(r.get(tag_fn) or "")
		if GUEST_PREORDER_REMARKS_TAG not in tag_text:
			continue
		if needle not in tag_text:
			continue
		out.append(r)

	try:
		listed = get_guest_preorders_list(page_length=limit, scope="admin")
		by_name = {p.get("name"): p for p in (listed.get("preorders") or [])}
	except Exception:
		by_name = {}

	consultas = []
	for r in out:
		extra = by_name.get(r.name) or {}
		display = extra.get("display_status") or _display_status_from_row(
			r.docstatus, r.status, r.grand_total, 0
		)
		consultas.append(
			{
				"name": r.name,
				"customer": r.customer,
				"customer_name": r.customer_name,
				"transaction_date": r.transaction_date,
				"delivery_date": r.delivery_date,
				"status": r.status,
				"docstatus": r.docstatus,
				"display_status": display,
				"editable": cint(r.docstatus) == 0,
				"grand_total": r.grand_total,
				"currency": r.currency,
			}
		)

	return {
		"ok": True,
		"browser_id": bid,
		"kind": "browser_session",
		"consultas": consultas,
	}


def _so_tag_text(so) -> str:
	from erpnext.erpnext_integrations.ecommerce_api.api import _guest_preorder_tag_fieldname

	tag_fn = _guest_preorder_tag_fieldname()
	parts = []
	if tag_fn and hasattr(so, tag_fn):
		parts.append(cstr(getattr(so, tag_fn, None) or ""))
	for fn in ("remarks", "terms"):
		parts.append(cstr(getattr(so, fn, None) or ""))
	return " | ".join(p for p in parts if p)


def _assert_consulta_owned_by_client(so, auth) -> None:
	"""Raise if this Sales Order is not visible to the authenticated portal client."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		GUEST_PREORDER_REMARKS_TAG,
		_is_guest_preorder_sales_order,
	)

	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Not a Guest Preorder"), frappe.PermissionError)

	matched_customer = auth.get("customer")
	customer_is_bucket = bool(matched_customer and _customer_is_bucket(matched_customer))
	if matched_customer and not customer_is_bucket and cstr(so.customer) == cstr(matched_customer):
		return

	tag_text = _so_tag_text(so)
	if GUEST_PREORDER_REMARKS_TAG not in tag_text:
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if _so_tag_matches_client(
		tag_text,
		tail=cstr(auth.get("tail") or ""),
		e164=cstr(auth.get("e164") or ""),
	):
		return
	frappe.throw(_("Not permitted"), frappe.PermissionError)


def _assert_consulta_owned_by_browser(so, browser_id: str) -> None:
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		GUEST_PREORDER_REMARKS_TAG,
		_is_guest_preorder_sales_order,
	)

	if not _is_guest_preorder_sales_order(so):
		frappe.throw(_("Not a Guest Preorder"), frappe.PermissionError)
	tag_text = _so_tag_text(so)
	needle = f"{GUEST_BROWSER_TAG_PREFIX}{browser_id}"
	if GUEST_PREORDER_REMARKS_TAG not in tag_text or needle not in tag_text:
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def _portal_consulta_detail(so) -> dict:
	"""Client-portal detail: quantities only (no rates / totals — often weighed later)."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_display_status,
		_item_line_weight_fields,
	)

	display = _display_status(so)
	editable = cint(so.docstatus) == 0
	items = []
	for d in so.items or []:
		weight = _item_line_weight_fields(
			d.item_code,
			line_uom=getattr(d, "uom", None),
			line_weight_per_unit=getattr(d, "weight_per_unit", None),
			line_total_weight=getattr(d, "total_weight", None),
			line_qty=flt(d.qty),
		)
		items.append(
			{
				"item_code": d.item_code,
				"item_name": d.item_name,
				"qty": flt(d.qty),
				"uom": cstr(getattr(d, "uom", None) or "") or None,
				"stock_uom": weight.get("stock_uom") or weight.get("item_stock_uom"),
				"is_weight_based": bool(weight.get("is_weight_based")),
			}
		)
	return {
		"ok": True,
		"name": so.name,
		"transaction_date": so.transaction_date,
		"delivery_date": so.delivery_date,
		"status": so.status,
		"docstatus": so.docstatus,
		"display_status": display,
		"editable": editable,
		"items": items,
	}


def _load_owned_consulta(preorder_name):
	name = cstr(preorder_name or "").strip()
	if not name:
		frappe.throw(_("preorder_name is required"), frappe.ValidationError)
	if not frappe.db.exists("Sales Order", name):
		frappe.throw(_("Sales Order {0} not found").format(name))
	frappe.flags.ignore_permissions = True
	try:
		so = frappe.get_doc("Sales Order", name)
	finally:
		frappe.flags.ignore_permissions = False
	return so


def _merge_portal_item_updates(so, items):
	"""Build rate-preserving item payloads from portal qty edits (no client rates)."""
	import json as _json

	from erpnext.erpnext_integrations.ecommerce_api.api import get_item_price

	if isinstance(items, str):
		items = _json.loads(items)
	if not isinstance(items, (list, tuple)):
		frappe.throw(_("Items must be a list"), frappe.ValidationError)

	existing = {cstr(row.item_code): row for row in (so.items or [])}
	selling_pl = getattr(so, "selling_price_list", None) or "Standard Selling"
	merged = []
	seen = set()
	for it in items:
		if not isinstance(it, dict):
			continue
		code = cstr(it.get("item_code") or "").strip()
		if not code or code in seen:
			continue
		qty = flt(it.get("qty") or 0)
		if qty <= 0:
			continue
		seen.add(code)
		row = existing.get(code)
		if row is not None:
			rate = flt(row.rate)
			payload = {
				"item_code": code,
				"qty": qty,
				"rate": rate,
				"item_name": cstr(getattr(row, "item_name", None) or "") or None,
			}
			uom = cstr(it.get("uom") or getattr(row, "uom", None) or "").strip()
			if uom:
				payload["uom"] = uom
			if getattr(row, "weight_per_unit", None) is not None:
				payload["weight_per_unit"] = flt(row.weight_per_unit)
			if getattr(row, "total_weight", None) is not None:
				payload["total_weight"] = flt(row.total_weight)
			if getattr(row, "discount_percentage", None) is not None:
				payload["discount_percentage"] = flt(row.discount_percentage)
			merged.append(payload)
			continue
		rate = flt(get_item_price(code, selling_pl) or 0)
		payload = {
			"item_code": code,
			"qty": qty,
			"rate": rate,
			"item_name": cstr(it.get("item_name") or "").strip() or None,
		}
		uom = cstr(it.get("uom") or it.get("stock_uom") or "").strip()
		if uom:
			payload["uom"] = uom
		if it.get("weight_per_unit") is not None:
			payload["weight_per_unit"] = flt(it.get("weight_per_unit"))
		merged.append(payload)

	if not merged:
		frappe.throw(_("Items list cannot be empty"), frappe.ValidationError)
	return merged


def _reprice_portal_lines(so, merged) -> None:
	"""Give the edited lines the shop price for their new quantities.

	A promotion or combo price depends on what is in the order: buying 3 and then leaving 1
	must not keep the price of 3. Lines whose saved price is not the shop's (staff typed it,
	or the promotion has ended since) keep it.
	"""
	from erpnext.erpnext_integrations.ecommerce_api.api import get_item_price, promo_net_rates

	pl = getattr(so, "selling_price_list", None) or "Standard Selling"

	def shop_rates(lines):
		listed = {}
		for code, qty in lines:
			rate = flt(get_item_price(code, pl, customer=so.customer))
			if rate > 0 and flt(qty) > 0:
				listed[code] = {"item_code": code, "qty": flt(qty), "rate": rate}
		promos = promo_net_rates(list(listed.values()), pl, so.customer) if listed else {}
		return {code: flt((promos.get(code) or line)["rate"]) for code, line in listed.items()}

	saved = {cstr(r.item_code): flt(r.rate) for r in so.items or []}
	before = shop_rates([(cstr(r.item_code), r.qty) for r in so.items or []])
	after = shop_rates([(p["item_code"], p["qty"]) for p in merged])
	for p in merged:
		code = p["item_code"]
		if code not in after or p["rate"] == after[code]:
			continue
		if code in saved and (code not in before or abs(saved[code] - before[code]) > 0.02):
			continue
		p["rate"] = after[code]
		p["discount_percentage"] = 0


def _refresh_coupon_discount(so) -> None:
	"""The order's coupon on its new subtotal (dropped when it no longer reaches the minimum)."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_calculate_guest_preorder_totals,
		_guest_preorder_estimated_total,
		_guest_preorder_line_amount,
		_set_so_doc_discount_amount,
	)
	from erpnext.erpnext_integrations.ecommerce_api.coupons_api import compute_coupon_discount
	from erpnext.erpnext_integrations.ecommerce_api.delivery_promos import DELIVERY_ITEM_CODE

	fee = sum(flt(_guest_preorder_line_amount(r)) for r in so.items if r.item_code == DELIVERY_ITEM_CODE)
	res = compute_coupon_discount(so.coupon_code, flt(_guest_preorder_estimated_total(so)) - fee)
	if not res.get("valid"):
		so.coupon_code = None
		return
	_set_so_doc_discount_amount(so, flt(res["discount"]))
	_calculate_guest_preorder_totals(so)


def _update_owned_consulta_items(so, items):
	"""Consulta-only (docstatus 0) item replace for the client portal."""
	from erpnext.erpnext_integrations.ecommerce_api.api import (
		_allow_weight_fractional_stock_qty,
		_apply_item_changes,
		_keep_only_measured_total_weights,
		_measured_total_weights_from_items,
		_save_guest_preorder_so,
	)

	if cint(so.docstatus) != 0:
		frappe.throw(
			_("Only Consulta (draft) orders can be edited"),
			frappe.ValidationError,
		)

	merged = _merge_portal_item_updates(so, items)
	_reprice_portal_lines(so, merged)
	measured_tw = _measured_total_weights_from_items(merged)
	_apply_item_changes(so, merged, 0)
	if so.get("coupon_code"):
		_refresh_coupon_discount(so)
	so.flags.ignore_pricing_rule = True
	with _keep_only_measured_total_weights(so, measured_tw):
		with _allow_weight_fractional_stock_qty(so):
			_save_guest_preorder_so(so)
	frappe.db.commit()
	so.reload()
	return _portal_consulta_detail(so)


@frappe.whitelist(allow_guest=True)
def get_consulta_by_client_access(phone=None, pin=None, preorder_name=None):
	"""Portal: load one owned order — quantities only, no prices."""
	auth = _authenticate_client(phone, pin)
	so = _load_owned_consulta(preorder_name)
	_assert_consulta_owned_by_client(so, auth)
	return _portal_consulta_detail(so)


@frappe.whitelist(allow_guest=True)
def get_consulta_by_guest_browser(browser_id=None, secret=None, preorder_name=None):
	"""This-device portal: load one browser-tagged order — quantities only."""
	bid, sec = _normalize_guest_browser_creds(browser_id, secret)
	ensure_guest_browser_session(browser_id=bid, secret=sec)
	so = _load_owned_consulta(preorder_name)
	_assert_consulta_owned_by_browser(so, bid)
	return _portal_consulta_detail(so)


@frappe.whitelist(allow_guest=True)
def update_consulta_items_by_client_access(
	phone=None, pin=None, preorder_name=None, items=None
):
	"""Portal: edit items while still Consulta (docstatus 0). Rates stay server-side."""
	auth = _authenticate_client(phone, pin)
	so = _load_owned_consulta(preorder_name)
	_assert_consulta_owned_by_client(so, auth)
	return _update_owned_consulta_items(so, items)


@frappe.whitelist(allow_guest=True)
def update_consulta_items_by_guest_browser(
	browser_id=None, secret=None, preorder_name=None, items=None
):
	"""This-device portal: edit items while still Consulta."""
	bid, sec = _normalize_guest_browser_creds(browser_id, secret)
	ensure_guest_browser_session(browser_id=bid, secret=sec)
	so = _load_owned_consulta(preorder_name)
	_assert_consulta_owned_by_browser(so, bid)
	return _update_owned_consulta_items(so, items)


def _selftest_guest_browser_isolation():
	"""Dev helper: two browser sessions must not share walk-in orders."""
	from erpnext.erpnext_integrations.ecommerce_api import api

	frappe.set_user("Administrator")
	bid = secrets.token_hex(16)
	sec = secrets.token_hex(24)
	ensure_guest_browser_session(browser_id=bid, secret=sec)
	try:
		list_consultas_by_guest_browser(browser_id=bid, secret=secrets.token_hex(24))
		frappe.throw("wrong secret must fail")
	except frappe.AuthenticationError:
		pass
	item = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1}, "name")
	if not item:
		frappe.throw("need a sales item")
	created = api.create_guest_preorder(
		items=[{"item_code": item, "qty": 1, "rate": 10}],
		guest_name="Browser Session Smoke",
		guest_browser_id=bid,
		guest_browser_secret=sec,
		send_client_pin=0,
	)
	name = cstr(created.get("preorder_name") or created.get("name") or "").strip()
	listed = list_consultas_by_guest_browser(browser_id=bid, secret=sec)
	assert name in [c["name"] for c in listed["consultas"]], listed
	bid2, sec2 = secrets.token_hex(16), secrets.token_hex(24)
	ensure_guest_browser_session(browser_id=bid2, secret=sec2)
	listed2 = list_consultas_by_guest_browser(browser_id=bid2, secret=sec2)
	assert name not in [c["name"] for c in listed2["consultas"]], listed2
	return {"ok": True, "preorder": name, "browser_id": bid}
