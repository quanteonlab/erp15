"""UOM kind (medida | contenedor | unidad) + nested unit_sku leaf factors.

Retro-compatible: when ``UOM.custom_uom_kind`` is missing or blank, kind is
inferred from the same name aliases SilkOS already used (WEIGHT / CAJA / Nos).
"""

from __future__ import annotations

from frappe import _
from frappe.utils import cint, cstr, flt

UOM_KINDS = ("medida", "contenedor", "unidad")

# Built-in masters — kind is locked after seed.
_BUILTIN_KIND = {
	"WEIGHT": "medida",
	"CAJA": "contenedor",
	"Nos": "unidad",
}

_MEDIDA_NAME_TOKENS = frozenset(
	{
		"weight",
		"por peso",
		"porpeso",
		"kg",
		"kgs",
		"kilogram",
		"kilograms",
		"g",
		"gr",
		"gram",
		"grams",
		"l",
		"lt",
		"liter",
		"litre",
		"liters",
		"litres",
		"ml",
		"milliliter",
		"millilitre",
		"lb",
		"lbs",
		"oz",
	}
)

_CONTENEDOR_NAME_TOKENS = frozenset({"caja", "box", "boxes", "cajas"})

_UNIDAD_NAME_TOKENS = frozenset(
	{"nos", "nos (single)", "nos(single)", "unit", "units", "unidad", "unidades"}
)


def _norm(name) -> str:
	return cstr(name or "").strip()


def _norm_key(name) -> str:
	return _norm(name).lower()


# Display aliases for catalog / POS (same pattern as Item Group / Brand).
_UOM_ALIAS_FIELDS = (
	("es", "custom_alias_es", "Alias (Español)"),
	("en", "custom_alias_en", "Alias (English)"),
	("zh", "custom_alias_zh", "Alias (中文)"),
)

_BUILTIN_UOM_ALIASES = {
	"CAJA": {"es": "Caja", "en": "Box", "zh": "箱"},
	"Nos": {"es": "Unidad", "en": "Unit", "zh": "件"},
	"WEIGHT": {"es": "Peso", "en": "Weight", "zh": "称重"},
}


def ensure_uom_kind_custom_field() -> None:
	"""Idempotent Custom Field on UOM + seed kinds / aliases on built-ins."""
	import frappe
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	uom_fields = [
		{
			"fieldname": "custom_uom_kind",
			"fieldtype": "Select",
			"label": "UOM Kind",
			"options": "\n".join(UOM_KINDS),
			"insert_after": "enabled",
			"reqd": 0,
		},
	]
	insert_after = "custom_uom_kind"
	for i, (_lang, fieldname, label) in enumerate(_UOM_ALIAS_FIELDS):
		uom_fields.append(
			{
				"fieldname": fieldname,
				"fieldtype": "Data",
				"label": label,
				"insert_after": insert_after if i == 0 else _UOM_ALIAS_FIELDS[i - 1][1],
				"description": "Catalog / POS display label for this language.",
				"translatable": 0,
			}
		)
	create_custom_fields({"UOM": uom_fields})
	_seed_builtin_uom_kinds()
	_gift_builtin_uom_aliases()


def _gift_builtin_uom_aliases() -> None:
	"""Fill empty aliases on CAJA / Nos / WEIGHT only (never overwrite cashier edits)."""
	import frappe

	for name, gifts in _BUILTIN_UOM_ALIASES.items():
		if not frappe.db.exists("UOM", name):
			continue
		for lang, fieldname, _label in _UOM_ALIAS_FIELDS:
			if not frappe.db.has_column("UOM", fieldname):
				continue
			cur = cstr(frappe.db.get_value("UOM", name, fieldname) or "").strip()
			want = cstr(gifts.get(lang) or "").strip()
			if want and not cur:
				frappe.db.set_value("UOM", name, fieldname, want, update_modified=False)


def _seed_builtin_uom_kinds() -> None:
	import frappe

	if not frappe.db.has_column("UOM", "custom_uom_kind"):
		return
	for name, kind in _BUILTIN_KIND.items():
		if not frappe.db.exists("UOM", name):
			continue
		cur = frappe.db.get_value("UOM", name, "custom_uom_kind")
		if cstr(cur or "").strip() != kind:
			frappe.db.set_value("UOM", name, "custom_uom_kind", kind, update_modified=False)


def kind_from_name_legacy(uom_name) -> str | None:
	"""Infer kind from historical name aliases (pre-custom_uom_kind)."""
	key = _norm_key(uom_name)
	if not key:
		return None
	if key in _CONTENEDOR_NAME_TOKENS:
		return "contenedor"
	if key in _UNIDAD_NAME_TOKENS:
		return "unidad"
	if key in _MEDIDA_NAME_TOKENS:
		return "medida"
	# Exact built-in master names
	raw = _norm(uom_name)
	if raw in _BUILTIN_KIND:
		return _BUILTIN_KIND[raw]
	return None


def uom_kind(uom_name, kind_hint=None) -> str:
	"""Resolve kind: hint → DB custom field → legacy name → default unidad."""
	import frappe

	hint = cstr(kind_hint or "").strip().lower()
	if hint in UOM_KINDS:
		return hint

	name = _norm(uom_name)
	if not name:
		return "unidad"

	if frappe.db.has_column("UOM", "custom_uom_kind") and frappe.db.exists("UOM", name):
		stored = cstr(frappe.db.get_value("UOM", name, "custom_uom_kind") or "").strip().lower()
		if stored in UOM_KINDS:
			return stored

	legacy = kind_from_name_legacy(name)
	if legacy:
		return legacy
	return "unidad"


def is_medida_uom(uom_name, kind_hint=None) -> bool:
	return uom_kind(uom_name, kind_hint) == "medida"


def is_contenedor_uom(uom_name, kind_hint=None) -> bool:
	return uom_kind(uom_name, kind_hint) == "contenedor"


def is_unidad_uom(uom_name, kind_hint=None) -> bool:
	return uom_kind(uom_name, kind_hint) == "unidad"


# Default measure when stock UOM is WEIGHT/medida and unit is blank (import/UI round-trips).
DEFAULT_MEASURE_UNIT = "Kg"

_MEASURE_ALIASES = {
	"kg": "Kg",
	"kgs": "Kg",
	"kilo": "Kg",
	"kilogram": "Kg",
	"kilograms": "Kg",
	"g": "G",
	"gr": "G",
	"gram": "G",
	"grams": "G",
	"l": "L",
	"lt": "L",
	"liter": "L",
	"litre": "L",
	"liters": "L",
	"litres": "L",
	"ml": "mL",
	"milliliter": "mL",
	"millilitre": "mL",
}


def canonical_measure_unit(value) -> str | None:
	"""Normalize Kg/G/L/mL aliases; None if blank or not a measure."""
	key = _norm_key(value)
	if not key:
		return None
	return _MEASURE_ALIASES.get(key)


def coerce_pack_unit_for_stock_uom(stock_uom, unit) -> str | None:
	"""For medida stock UOMs, empty unit → Kg. Keep an existing measure as-is.

	Non-medida UOMs: return canonical measure if given, else stripped unit or None.
	"""
	measure = canonical_measure_unit(unit)
	if measure:
		return measure
	raw = _norm(unit)
	if raw:
		return raw
	if is_medida_uom(stock_uom):
		return DEFAULT_MEASURE_UNIT
	return None


def export_pack_unit_for_row(stock_uom, unit) -> str:
	"""CSV export: WEIGHT/medida always emits a measure (default Kg)."""
	coerced = coerce_pack_unit_for_stock_uom(stock_uom, unit)
	return cstr(coerced or "")


def _is_catalog_pickable_uom(name: str, stored_kind: str | None) -> bool:
	"""Classic SilkOS UOMs (WEIGHT / Nos / CAJA|Box) + UOMs with an explicit kind.

	ERPNext ships hundreds of scientific UOMs (Abampere, Acre, …) with blank
	``custom_uom_kind`` — those must stay out of the PM / catalog picker.
	Bare measure names (Kg, g, L, mL) are Unit measures, not stock UOM picks.
	"""
	raw = _norm(name)
	if not raw:
		return False
	key = _norm_key(raw)
	if raw in _BUILTIN_KIND:
		return True
	if key in _CONTENEDOR_NAME_TOKENS or key in _UNIDAD_NAME_TOKENS:
		return True
	if key in ("weight", "por peso", "porpeso"):
		return True
	stored = cstr(stored_kind or "").strip().lower()
	if stored not in UOM_KINDS:
		return False
	# Explicit custom kind, but never promote raw measure tokens as stock UOM.
	if key in _MEDIDA_NAME_TOKENS and raw != "WEIGHT":
		return False
	return True


def _uom_aliases_from_row(row: dict | None) -> dict:
	out = {}
	if not row:
		return out
	for lang, fieldname, _label in _UOM_ALIAS_FIELDS:
		val = cstr(row.get(fieldname) or "").strip()
		if val:
			out[lang] = val
	return out


def set_uom_aliases(name: str, aliases: dict | None, overwrite: bool = False) -> dict:
	"""Write es/en/zh aliases on a UOM. Empty values skipped unless overwrite."""
	import frappe
	import json

	ensure_uom_kind_custom_field()
	uom_name = _norm(name)
	if not uom_name or not frappe.db.exists("UOM", uom_name):
		frappe.throw(_("UOM not found"))
	raw = aliases
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except Exception:
			raw = {}
	if not isinstance(raw, dict):
		raw = {}
	written = {}
	for lang, fieldname, _label in _UOM_ALIAS_FIELDS:
		if not frappe.db.has_column("UOM", fieldname):
			continue
		want = cstr(raw.get(lang) or "").strip()
		if not want and not overwrite:
			continue
		cur = cstr(frappe.db.get_value("UOM", uom_name, fieldname) or "").strip()
		if want == cur:
			written[lang] = cur
			continue
		if cur and not overwrite and not want:
			written[lang] = cur
			continue
		frappe.db.set_value("UOM", uom_name, fieldname, want or None, update_modified=False)
		if want:
			written[lang] = want
	return written


def list_uoms_with_kind(catalog_only=True) -> list[dict]:
	"""Enabled UOMs as ``{name, kind, alias_es, alias_en, alias_zh, aliases}``.

	``catalog_only`` (default True): classics + UOMs with ``custom_uom_kind`` set
	(Create UDM). Pass falsy to get every enabled UOM (rare admin / migrate).
	"""
	import frappe
	from frappe.utils import cint

	ensure_uom_kind_custom_field()
	has_kind = frappe.db.has_column("UOM", "custom_uom_kind")
	fields = ["name"]
	if has_kind:
		fields.append("custom_uom_kind")
	for _lang, fieldname, _label in _UOM_ALIAS_FIELDS:
		if frappe.db.has_column("UOM", fieldname):
			fields.append(fieldname)
	try:
		rows = frappe.get_all(
			"UOM",
			filters={"enabled": 1},
			fields=fields,
			order_by="name",
			ignore_permissions=True,
		)
	except Exception:
		return []
	only_catalog = cint(catalog_only) if catalog_only not in (None, "") else 1
	out = []
	for r in rows:
		name = r.get("name")
		if not name:
			continue
		hint = r.get("custom_uom_kind") if has_kind else None
		if only_catalog and not _is_catalog_pickable_uom(name, hint):
			continue
		aliases = _uom_aliases_from_row(r)
		out.append(
			{
				"name": name,
				"kind": uom_kind(name, hint),
				"alias_es": aliases.get("es") or None,
				"alias_en": aliases.get("en") or None,
				"alias_zh": aliases.get("zh") or None,
				"aliases": aliases,
			}
		)
	return out


def ensure_uom_with_kind(
	name: str,
	kind: str | None = None,
	aliases: dict | None = None,
) -> str | None:
	"""Create or update a UOM; set kind / aliases when provided (built-ins keep locked kind)."""
	import frappe

	ensure_uom_kind_custom_field()
	uom_name = _norm(name)
	if not uom_name:
		return None

	want_kind = cstr(kind or "").strip().lower() or None
	if want_kind and want_kind not in UOM_KINDS:
		frappe.throw(_("Invalid UOM kind: {0}").format(want_kind))

	# Built-ins always use their locked kind.
	locked = _BUILTIN_KIND.get(uom_name)
	if locked:
		want_kind = locked

	if not frappe.db.exists("UOM", uom_name):
		if not want_kind:
			want_kind = kind_from_name_legacy(uom_name) or "unidad"
		doc = {
			"doctype": "UOM",
			"uom_name": uom_name,
			"enabled": 1,
		}
		if want_kind == "medida":
			doc["must_be_whole_number"] = 0
		else:
			doc["must_be_whole_number"] = 1
		if frappe.db.has_column("UOM", "custom_uom_kind"):
			doc["custom_uom_kind"] = want_kind
		# Seed aliases on create when provided.
		if isinstance(aliases, dict):
			for lang, fieldname, _label in _UOM_ALIAS_FIELDS:
				val = cstr(aliases.get(lang) or "").strip()
				if val and frappe.db.has_column("UOM", fieldname):
					doc[fieldname] = val
		frappe.get_doc(doc).insert(ignore_permissions=True)
		return uom_name

	# Re-enable if previously removed from the catalog picker.
	if frappe.db.has_column("UOM", "enabled") and not cint(
		frappe.db.get_value("UOM", uom_name, "enabled")
	):
		frappe.db.set_value("UOM", uom_name, "enabled", 1, update_modified=False)

	if want_kind and frappe.db.has_column("UOM", "custom_uom_kind"):
		cur = cstr(frappe.db.get_value("UOM", uom_name, "custom_uom_kind") or "").strip()
		if locked and cur and cur != locked:
			frappe.db.set_value("UOM", uom_name, "custom_uom_kind", locked, update_modified=False)
		elif not cur or (not locked and cur != want_kind):
			# Allow setting kind on blank custom UOMs; do not silently flip locked built-ins.
			if not locked:
				frappe.db.set_value("UOM", uom_name, "custom_uom_kind", want_kind, update_modified=False)
			elif not cur:
				frappe.db.set_value("UOM", uom_name, "custom_uom_kind", locked, update_modified=False)
	if aliases:
		set_uom_aliases(uom_name, aliases, overwrite=False)
	return uom_name


def is_builtin_uom(name) -> bool:
	raw = _norm(name)
	if not raw:
		return False
	if raw in _BUILTIN_KIND:
		return True
	key = _norm_key(raw)
	if key in {k.lower() for k in _BUILTIN_KIND}:
		return True
	# Catalog aliases of the three classics (Box → CAJA, Unit → Nos, …).
	if key in _CONTENEDOR_NAME_TOKENS or key in _UNIDAD_NAME_TOKENS:
		return True
	if key in ("weight", "por peso", "porpeso"):
		return True
	return False


def _uom_usage_count(uom_name: str) -> int:
	"""How many catalog rows still point at this UOM (Item + conversions)."""
	import frappe

	n = 0
	checks = [("Item", "stock_uom")]
	if frappe.db.has_column("Item", "weight_uom"):
		checks.append(("Item", "weight_uom"))
	if frappe.db.exists("DocType", "UOM Conversion Detail"):
		checks.append(("UOM Conversion Detail", "uom"))
	if frappe.db.exists("DocType", "UOM Conversion Factor"):
		checks.append(("UOM Conversion Factor", "from_uom"))
		checks.append(("UOM Conversion Factor", "to_uom"))
	for dt, field in checks:
		try:
			n += cint(frappe.db.count(dt, {field: uom_name}) or 0)
		except Exception:
			continue
	return n


def delete_catalog_uom(name: str) -> dict:
	"""Disable a custom catalog UOM. Built-ins and in-use UOMs stay."""
	import frappe

	uom_name = _norm(name)
	if not uom_name or uom_name.lower() in ("null", "undefined"):
		frappe.throw(_("Name is required"))
	if is_builtin_uom(uom_name):
		frappe.throw(_("Cannot remove built-in UOM"))
	if not frappe.db.exists("UOM", uom_name):
		frappe.throw(_("UOM not found"))
	if _uom_usage_count(uom_name):
		frappe.throw(_("UOM is in use"))
	if not frappe.db.has_column("UOM", "enabled"):
		frappe.throw(_("Cannot remove UOM"))
	frappe.db.set_value("UOM", uom_name, "enabled", 0)
	return {"ok": True, "name": uom_name}


def _item_pack_link(item_code: str) -> tuple[str | None, float]:
	"""(unit_sku or None, pack_qty). Self / empty unit_sku → leaf."""
	import frappe

	code = _norm(item_code)
	if not code or not frappe.db.exists("Item", code):
		return None, 1.0
	unit = ""
	pack = 1.0
	if frappe.db.has_column("Item", "custom_unit_sku"):
		unit = cstr(frappe.db.get_value("Item", code, "custom_unit_sku") or "").strip()
	if frappe.db.has_column("Item", "custom_pack_qty"):
		pack = flt(frappe.db.get_value("Item", code, "custom_pack_qty") or 0) or 1.0
	if not unit or unit == code:
		return None, 1.0
	return unit, pack


def leaf_factor(item_code: str, max_depth: int = 32) -> dict:
	"""Walk unit_sku chain → leaf. Returns ``{leaf, factor, path, depth}``.

	``factor`` = product of pack_qty along the path (1 for a leaf).
	Raises ValidationError on cycles.
	"""
	import frappe

	start = _norm(item_code)
	if not start:
		frappe.throw(_("Item code is required"))

	path = [start]
	factor = 1.0
	seen = {start}
	cur = start
	for _depth in range(max_depth):
		child, pack = _item_pack_link(cur)
		if not child:
			return {
				"leaf": cur,
				"factor": factor,
				"path": path,
				"depth": len(path) - 1,
			}
		if child in seen:
			frappe.throw(
				_("Unit SKU cycle detected: {0} → {1}").format(" → ".join(path), child)
			)
		factor *= max(flt(pack), 1.0)
		path.append(child)
		seen.add(child)
		cur = child

	frappe.throw(
		_(
			"Unit SKU chain too deep for {0}. "
			"Fix: shorten the pack→unit links (fewer nested Unit SKU hops)."
		).format(start)
	)


def validate_unit_sku_link(item_code: str, unit_sku: str | None, pack_qty=None) -> None:
	"""Reject self-cycles and DAG cycles when setting unit_sku."""
	import frappe

	code = _norm(item_code)
	unit = _norm(unit_sku)
	if not code or not unit or unit == code:
		return
	if not frappe.db.exists("Item", unit):
		frappe.throw(
			_(
				"Unit SKU {0} not found (item {1}). "
				"Fix: clear SKU unidad, point it at an existing Item, or create Item {0} first — then sync again."
			).format(unit, code)
		)
	# Detect cycle: following unit's chain must not reach code.
	seen = {code}
	cur = unit
	for _depth in range(32):
		if cur in seen:
			frappe.throw(
				_(
					"Unit SKU would create a cycle ({0} → … → {1}). "
					"Fix: clear SKU unidad on one of the linked items, or point to a leaf unit Item."
				).format(code, cur)
			)
		seen.add(cur)
		child, _pack = _item_pack_link(cur)
		if not child:
			break
		cur = child
	pack = flt(pack_qty) if pack_qty is not None else None
	if pack is not None and pack < 1:
		frappe.throw(
			_(
				"Pack qty must be at least 1 for a container link. "
				"Fix: set Pack to 1 or more, or clear Unit SKU."
			)
		)


def enrich_rows_with_pack_graph(rows: list) -> None:
	"""In-place: add uom_kind, leaf_sku, leaf_factor, leaf_title (+ pack fields if missing).

	Works for PM rows (``client_sku``) and sales/armado lines (``item_code``).
	"""
	import frappe

	if not rows:
		return

	codes = []
	for r in rows:
		sku = cstr(r.get("client_sku") or r.get("item_code") or "").strip()
		if sku:
			codes.append(sku)
	codes = list(dict.fromkeys(codes))

	item_meta: dict[str, dict] = {}
	if codes:
		fields = ["name", "item_name", "stock_uom"]
		if frappe.db.has_column("Item", "custom_pack_qty"):
			fields.append("custom_pack_qty")
		if frappe.db.has_column("Item", "custom_unit_sku"):
			fields.append("custom_unit_sku")
		for it in frappe.get_all(
			"Item",
			filters={"name": ("in", codes)},
			fields=fields,
			ignore_permissions=True,
		):
			item_meta[it.name] = it

	uoms = set()
	for r in rows:
		u = cstr(r.get("stock_uom") or r.get("uom") or "").strip()
		if u:
			uoms.add(u)
		sku = cstr(r.get("client_sku") or r.get("item_code") or "").strip()
		meta = item_meta.get(sku) or {}
		if meta.get("stock_uom"):
			uoms.add(cstr(meta.stock_uom).strip())

	kind_by_uom: dict[str, str] = {}
	has_kind_col = frappe.db.has_column("UOM", "custom_uom_kind")
	if uoms and has_kind_col:
		for u in frappe.get_all(
			"UOM",
			filters={"name": ("in", list(uoms))},
			fields=["name", "custom_uom_kind"],
			ignore_permissions=True,
		):
			kind_by_uom[u.name] = cstr(u.custom_uom_kind or "").strip().lower()

	leaf_cache: dict[str, dict] = {}
	titles: dict[str, str] = {}

	def _title(code: str) -> str:
		if code in titles:
			return titles[code]
		meta = item_meta.get(code)
		if meta and meta.get("item_name"):
			titles[code] = cstr(meta.item_name)
			return titles[code]
		t = ""
		if frappe.db.exists("Item", code):
			t = cstr(frappe.db.get_value("Item", code, "item_name") or code)
		titles[code] = t or code
		return titles[code]

	for row in rows:
		sku = cstr(row.get("client_sku") or row.get("item_code") or "").strip()
		meta = item_meta.get(sku) or {}
		if not row.get("stock_uom") and meta.get("stock_uom"):
			row["stock_uom"] = meta.stock_uom
		if row.get("pack_qty") is None and meta.get("custom_pack_qty") is not None:
			row["pack_qty"] = meta.custom_pack_qty
		if not row.get("unit_sku") and meta.get("custom_unit_sku"):
			row["unit_sku"] = meta.custom_unit_sku
		uom = cstr(row.get("stock_uom") or row.get("uom") or "").strip()
		row["uom_kind"] = uom_kind(uom, kind_by_uom.get(uom))
		if not sku:
			row["leaf_sku"] = None
			row["leaf_factor"] = 1
			row["leaf_title"] = None
			continue
		if sku not in leaf_cache:
			try:
				leaf_cache[sku] = leaf_factor(sku)
			except Exception:
				leaf_cache[sku] = {"leaf": sku, "factor": 1.0, "path": [sku], "depth": 0}
		info = leaf_cache[sku]
		leaf = info["leaf"]
		row["leaf_sku"] = leaf
		row["leaf_factor"] = flt(info["factor"]) or 1.0
		row["leaf_title"] = _title(leaf) if leaf else None
		# Ready-made armado/POS line (es).
		q = flt(row.get("qty") or 1) or 1
		if row["uom_kind"] == "contenedor" and row["leaf_factor"] > 1:
			leaf_qty = q * flt(row["leaf_factor"])
			row["pack_contents_line"] = (
				f"{cint(q) if q == int(q) else q} cajas "
				f"({cint(leaf_qty) if leaf_qty == int(leaf_qty) else leaf_qty} de {leaf})"
			)
		else:
			row["pack_contents_line"] = None


def format_pack_contents(qty, item_code: str, lang: str = "es") -> dict:
	"""UI payload for catalog / POS / armado contents lines."""
	q = flt(qty) or 0
	info = leaf_factor(item_code)
	leaf = info["leaf"]
	factor = flt(info["factor"]) or 1.0
	leaf_qty = q * factor
	import frappe

	leaf_title = leaf
	if leaf and frappe.db.exists("Item", leaf):
		leaf_title = cstr(frappe.db.get_value("Item", leaf, "item_name") or leaf)
	child, pack = _item_pack_link(item_code)
	child_title = child
	if child and frappe.db.exists("Item", child):
		child_title = cstr(frappe.db.get_value("Item", child, "item_name") or child)
	pack_label = cint(pack) if pack == int(pack) else pack
	if lang == "en":
		line = f"{cint(q) if q == int(q) else q} boxes ({cint(leaf_qty) if leaf_qty == int(leaf_qty) else leaf_qty} of {leaf})"
		contains = f"Contains {pack_label} × {child_title}" if child else ""
	elif lang == "zh":
		line = f"{cint(q) if q == int(q) else q} 箱（{cint(leaf_qty) if leaf_qty == int(leaf_qty) else leaf_qty} × {leaf}）"
		contains = f"含 {pack_label} × {child_title}" if child else ""
	else:
		line = f"{cint(q) if q == int(q) else q} cajas ({cint(leaf_qty) if leaf_qty == int(leaf_qty) else leaf_qty} de {leaf})"
		contains = f"Contiene {pack_label} × {child_title}" if child else ""
	return {
		"boxes": q,
		"leaf_sku": leaf,
		"leaf_title": leaf_title,
		"leaf_qty": leaf_qty,
		"factor": factor,
		"child_sku": child,
		"child_qty": (q * flt(pack)) if child else None,
		"line": line,
		"contains": contains,
	}
