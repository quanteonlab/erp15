"""Empresa → Módulos: which pages / kiosks a tenant uses (Bazar, Restaurant, Services, Minimal).

Server-side allowlist mirrored by ``erpnext-ecommerce/lib/business-modules.ts`` (keep the
page ids, groups, permission map and presets in sync).

Storage lives in the shop UI settings blob (``modules`` section):

    {"enabled": [...page ids], "known": [...catalog ids at save time],
     "qrMenuAllowOrder": bool, "menuKioskVideoUrl": str}

* ``enabled`` missing → Bazar default (today's full set) so existing tenants never shrink.
* Pages added to the catalog after the tenant saved (not in ``known``) fall back to
  their Bazar default, so a new Store page shows up for bazars without a re-save and a
  new Restaurant page stays off.
* Turning a module off never deletes group permission ticks: permissions are filtered
  when read (``filter_permission_ids``) so switching back restores them.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

# id, primary group, secondary groups, app permissions it owns.
# ``perms`` = permissions that only make sense with this page. A permission listed by
# several pages stays available while any of them is on. Permissions not listed by any
# page (tools.*, employees.*, settings.*, sales.*) are core and always available.
PAGES: list[dict] = [
	# Core — shared by every kind of business.
	{"id": "pos", "group": "core", "tags": ["restaurant"], "perms": ["ops.pos"]},
	{"id": "catalogo", "group": "core", "tags": ["services"], "perms": ["ops.catalog"]},
	{"id": "orden", "group": "core", "tags": ["services", "restaurant"], "perms": ["ops.orden"]},
	{
		"id": "pedidos",
		"group": "core",
		"tags": ["restaurant", "services"],
		"perms": ["tables.orders.own", "tables.orders.all", "tables.orders.tag:*"],
	},
	{"id": "products", "group": "core", "tags": [], "perms": ["tables.products"]},
	{"id": "variaciones", "group": "core", "tags": [], "perms": ["tables.variants"]},
	{"id": "promotions", "group": "core", "tags": [], "perms": ["tables.promotions"]},
	{"id": "rentability", "group": "core", "tags": [], "perms": ["tables.rentability"]},
	{"id": "aprobaciones", "group": "core", "tags": [], "perms": ["tables.review"]},
	{"id": "crm", "group": "core", "tags": ["services"], "perms": ["tables.crm"]},
	{"id": "compras", "group": "core", "tags": ["store"], "perms": ["tables.compras"]},
	{"id": "cajas", "group": "core", "tags": ["restaurant"], "perms": ["tables.cajas"]},
	{"id": "accounting", "group": "core", "tags": [], "perms": ["log.accounting"]},
	{"id": "archivo", "group": "core", "tags": [], "perms": ["tables.archivo"]},
	{"id": "empleados", "group": "core", "tags": [], "perms": ["tables.employees"]},
	{"id": "prints", "group": "core", "tags": [], "perms": ["log.prints"]},
	# Store / depósito — warehouse flow.
	{"id": "receiving", "group": "store", "tags": [], "perms": ["ops.receiving"]},
	{"id": "buying", "group": "store", "tags": [], "perms": ["ops.buying"]},
	{"id": "check", "group": "store", "tags": [], "perms": ["ops.check"]},
	{"id": "armado", "group": "store", "tags": [], "perms": ["ops.armado"]},
	{"id": "scan", "group": "store", "tags": [], "perms": []},
	{"id": "delivery", "group": "store", "tags": [], "perms": ["ops.delivery"]},
	{"id": "rutas", "group": "store", "tags": [], "perms": ["log.rutas"]},
	{"id": "lotes", "group": "store", "tags": [], "perms": ["tables.lotes", "tables.mats"]},
	{"id": "sections-log", "group": "store", "tags": [], "perms": ["log.sections"]},
	{"id": "reportes", "group": "store", "tags": [], "perms": ["log.reports"]},
	# Restaurant — public carta, menu board, delivery apps.
	{"id": "qr_menu", "group": "restaurant", "tags": [], "perms": []},
	{"id": "restaurant_floors", "group": "restaurant", "tags": [], "perms": ["log.sections"]},
	{"id": "menu_designer", "group": "restaurant", "tags": [], "perms": []},
	{"id": "menu_kiosk", "group": "restaurant", "tags": [], "perms": []},
	{"id": "delivery_platforms", "group": "restaurant", "tags": [], "perms": []},
	# Services — salons, agencies: leads/bookings pipeline.
	{"id": "preventa", "group": "services", "tags": ["store"], "perms": ["ops.preventa"]},
]

GROUPS = ("core", "store", "restaurant", "services")
PAGE_IDS = [p["id"] for p in PAGES]
_PAGE_SET = set(PAGE_IDS)
_RESTAURANT_ONLY = {p["id"] for p in PAGES if p["group"] == "restaurant"}

_CORE_IDS = [p["id"] for p in PAGES if p["group"] == "core"]
_STORE_IDS = [p["id"] for p in PAGES if p["group"] == "store"]

PRESETS: dict[str, list[str]] = {
	# Today's full feature set (default for every tenant without a saved choice).
	"bazar": [pid for pid in PAGE_IDS if pid not in _RESTAURANT_ONLY],
	"restaurant": _CORE_IDS + sorted(_RESTAURANT_ONLY, key=PAGE_IDS.index),
	"services": _CORE_IDS + ["preventa"],
	"minimal": ["pos", "pedidos", "products", "crm", "empleados"],
}
DEFAULT_PRESET = "bazar"
DEFAULT_ENABLED = list(PRESETS[DEFAULT_PRESET])

_ORDER_TAG_PREFIX = "tables.orders.tag:"


def _as_list(raw):
	"""Coerce dirty payloads: JSON strings, "null", None, tuples → list or None."""
	if raw is None:
		return None
	if isinstance(raw, str):
		s = raw.strip()
		if not s or s.lower() in ("null", "none", "undefined"):
			return None
		try:
			raw = json.loads(s)
		except Exception:
			# Comma list fallback ("pos,crm").
			raw = [x for x in (part.strip() for part in s.split(",")) if x]
	if isinstance(raw, (list, tuple, set)):
		return list(raw)
	return None


def normalize_enabled(raw) -> list[str] | None:
	"""Allowlisted, de-duplicated page ids in catalog order. None = no explicit choice."""
	items = _as_list(raw)
	if items is None:
		return None
	wanted = {str(x or "").strip() for x in items}
	return [pid for pid in PAGE_IDS if pid in wanted]


def resolve_enabled(section: dict | None) -> list[str]:
	"""Effective enabled page ids for a stored ``modules`` section."""
	section = section if isinstance(section, dict) else {}
	stored = normalize_enabled(section.get("enabled"))
	if stored is None:
		return list(DEFAULT_ENABLED)
	known = normalize_enabled(section.get("known"))
	if known is None:
		# Saved before ``known`` existed: treat the whole catalog as known.
		return stored
	known_set = set(known)
	default_set = set(DEFAULT_ENABLED)
	out = set(stored)
	for pid in PAGE_IDS:
		if pid not in known_set and pid in default_set:
			out.add(pid)
	return [pid for pid in PAGE_IDS if pid in out]


def match_preset(enabled: list[str]) -> str:
	"""Best-effort preset name for a list (``custom`` when it matches none)."""
	s = set(enabled or [])
	for name, ids in PRESETS.items():
		if s == set(ids):
			return name
	return "custom"


def _perm_owner_map() -> dict[str, list[str]]:
	owners: dict[str, list[str]] = {}
	for page in PAGES:
		for perm in page["perms"]:
			owners.setdefault(perm, []).append(page["id"])
	return owners


_PERM_OWNERS = _perm_owner_map()


def permission_enabled(pid: str, enabled: list[str] | set[str]) -> bool:
	"""False only when every page owning this permission is turned off."""
	pid = str(pid or "")
	key = "tables.orders.tag:*" if pid.startswith(_ORDER_TAG_PREFIX) else pid
	owners = _PERM_OWNERS.get(key)
	if not owners:
		return True
	en = enabled if isinstance(enabled, set) else set(enabled or [])
	return any(o in en for o in owners)


def filter_permission_ids(perms: list[str], enabled: list[str] | None = None) -> list[str]:
	en = set(enabled if enabled is not None else get_enabled_modules())
	return [p for p in (perms or []) if permission_enabled(p, en)]


def clean_menu_link(raw) -> str:
	"""Web address a menu QR may open: http(s) or a path of this shop; "" when unusable."""
	url = raw.strip() if isinstance(raw, str) else ""
	if not url or len(url) > 1000 or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
		return ""
	if url.startswith("/") and not url.startswith("//"):
		return url
	try:
		parts = urlsplit(url)
		parts.port  # noqa: B018 - raises on a malformed port
		return url if parts.scheme in ("http", "https") and "." in (parts.hostname or "").strip(".") else ""
	except ValueError:
		return ""


def normalize_menu_pdfs(raw) -> list[dict]:
	"""Hosted menu PDFs ``[{id, title, url, updated, target, layout?, link?}]``; malformed rows are dropped.

	``target`` is what the QR opens: ``live`` (needs layout), ``link`` (needs link) or ``pdf``.
	"""
	out: list[dict] = []
	seen = set()
	for row in raw if isinstance(raw, list) else []:
		if not isinstance(row, dict):
			continue
		pid = str(row.get("id") or "")
		url = str(row.get("url") or "")
		if not pid.isalnum() or pid in seen or not url.startswith("/files/"):
			continue
		seen.add(pid)
		clean = {
			"id": pid,
			"title": str(row.get("title") or "")[:80],
			"url": url,
			"updated": str(row.get("updated") or ""),
		}
		# Live menu: prices are drawn from Item Price (menu_live_pdf).
		layout = str(row.get("layout") or "")
		if layout.startswith("/private/files/") and ".." not in layout:
			clean["layout"] = layout
		link = clean_menu_link(row.get("link"))
		if link:
			clean["link"] = link
		# Rows saved before the selector have no target: live when they have a layout.
		target = row.get("target")
		if target == "link" and link:
			clean["target"] = "link"
		elif target != "pdf" and "layout" in clean:
			clean["target"] = "live"
		else:
			clean["target"] = "pdf"
		out.append(clean)
	return out


def normalize_section(raw) -> dict:
	"""Clean a stored/incoming ``modules`` section (never raises)."""
	src = raw if isinstance(raw, dict) else {}
	if "preset" in src and "known" not in src:
		# Healed: a bundle persisted with the public shape (resolved list, no "known").
		# A list equal to the Bazar default was never a real choice → back to default.
		src = {k: v for k, v in src.items() if k != "preset"}
		if normalize_enabled(src.get("enabled")) == list(DEFAULT_ENABLED):
			src.pop("enabled", None)
	out: dict = {}
	enabled = normalize_enabled(src.get("enabled"))
	if enabled is not None:
		out["enabled"] = enabled
		known = normalize_enabled(src.get("known"))
		out["known"] = known if known is not None else list(PAGE_IDS)
	allow = src.get("qrMenuAllowOrder")
	if isinstance(allow, str):
		allow = allow.strip().lower() in ("1", "true", "yes", "on")
	out["qrMenuAllowOrder"] = True if allow is None else bool(allow)
	url = str(src.get("menuKioskVideoUrl") or "").strip()
	if url.lower() in ("null", "none", "undefined"):
		url = ""
	if url and not (url.startswith("/files/") or url.startswith("http://") or url.startswith("https://")):
		url = ""
	out["menuKioskVideoUrl"] = url[:500]
	pdfs = normalize_menu_pdfs(src.get("menuPdfs"))
	if pdfs:
		out["menuPdfs"] = pdfs
	return out


def _load_section() -> dict:
	try:
		from erpnext.erpnext_integrations.ecommerce_api.shop_ui_settings import _load_raw

		raw = _load_raw() or {}
	except Exception:
		raw = {}
	return normalize_section(raw.get("modules"))


def get_enabled_modules() -> list[str]:
	"""Cached per request — used by permission checks on every API call."""
	import frappe

	cached = getattr(frappe.local, "_business_modules_enabled", None)
	if cached is not None:
		return cached
	enabled = resolve_enabled(_load_section())
	frappe.local._business_modules_enabled = enabled
	return enabled


def is_enabled(page_id: str) -> bool:
	return page_id in set(get_enabled_modules())


def clear_cache() -> None:
	import frappe

	if hasattr(frappe.local, "_business_modules_enabled"):
		del frappe.local._business_modules_enabled
	if hasattr(frappe.local, "_staff_acting_perm_info"):
		del frappe.local._staff_acting_perm_info


def public_state() -> dict:
	"""Shape returned by get_company_settings / shop UI bundle."""
	section = _load_section()
	enabled = resolve_enabled(section)
	return {
		"enabled_modules": enabled,
		"module_preset": match_preset(enabled),
		"qr_menu_allow_order": bool(section.get("qrMenuAllowOrder", True)),
		"menu_kiosk_video_url": section.get("menuKioskVideoUrl") or "",
	}
