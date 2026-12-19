"""Menu PDFs whose prices come from Item Price.

A hosted menu PDF (``menu_api``) with a ``layout`` is the designed artwork without prices plus a
JSON of price slots, both private files made by ``scripts/build_live_menu_layout.py``. The finished
PDF is cached under a name that hashes the printed prices, so it is rebuilt only after a price
changes and phones never reopen an older copy.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

import frappe
from frappe.utils import cint, flt

PREFIX = "menulive"
KEEP_OLD_SECONDS = 24 * 3600
NO_PRICE = "–"


def _private_path(url: str) -> str:
	return frappe.get_site_path("private", "files", os.path.basename(url or ""))


def _public_path(fname: str) -> str:
	return frappe.get_site_path("public", "files", fname)


def _money(rate: float) -> str:
	return f"${rate:,.0f}" if abs(rate - round(rate)) < 0.005 else f"${rate:,.2f}"


def slot_label(rates: list[float]) -> str:
	"""One printed price for the products of a menu line; "$18,000+" when they differ."""
	rates = [flt(r) for r in rates if flt(r) > 0]
	if not rates:
		return NO_PRICE
	return _money(min(rates)) + ("+" if max(rates) - min(rates) >= 0.005 else "")


def slot_texts(layout: dict) -> list[list[str]]:
	"""[cash, other] per slot. Disabled products don't count; drinks print one price while both match."""
	from erpnext.erpnext_integrations.ecommerce_api.item_pricing import effective_item_rates

	codes = {c for slot in layout["slots"] for c in slot["items"]}
	active = frappe.get_all(
		"Item",
		filters={"name": ["in", list(codes)], "disabled": 0},
		pluck="name",
		ignore_permissions=True,
	)
	cash, other = (effective_item_rates(active, pl) for pl in layout["price_lists"])
	out = []
	for slot in layout["slots"]:
		items = [c for c in slot["items"] if c in cash]
		first = slot_label([cash[c] for c in items])
		# No price on the second list: the till charges the main one.
		second = slot_label([other.get(c, cash[c]) for c in items])
		show_pair = first != NO_PRICE and (slot.get("pair") or first != second)
		out.append([first, second] if show_pair else [first])
	return out


def _slot_ops(slot: dict, texts: list[str], layout: dict) -> str:
	glyphs, colors, size = layout["glyphs"], layout["colors"], flt(slot["size"])
	runs = [(texts[0], "cash")]
	if len(texts) == 2:
		runs += [("/", "slash"), (texts[1], "other")]
	gap = 0.263 * size
	width = sum(glyphs[c]["w"] * size for text, _c in runs for c in text) + gap * (len(runs) - 1)
	x, ops = flt(slot["x"]) - width, []
	for text, color in runs:
		ops.append("{} {} {} rg".format(*colors[color]))
		for ch in text:
			ops.append(f"q {size} 0 0 {size} {x:.2f} {flt(slot['y']):.2f} cm {glyphs[ch]['d']} f Q")
			x += glyphs[ch]["w"] * size
		x += gap
	return "\n".join(ops)


def render(template_path: str, layout: dict, texts: list[list[str]], title: str, out_path: str) -> None:
	from pypdf import PdfReader, PdfWriter
	from pypdf.generic import ArrayObject, NameObject, StreamObject

	writer = PdfWriter(clone_from=PdfReader(template_path))
	for pno, page in enumerate(writer.pages):
		ops = [_slot_ops(s, t, layout) for s, t in zip(layout["slots"], texts, strict=True) if s["page"] == pno]
		if not ops:
			continue

		def stream(data: str):
			obj = StreamObject()
			obj.set_data(data.encode())
			return writer._add_object(obj)

		# Isolate the artwork's graphics state so the prices always use page coordinates.
		raw = page.get("/Contents")
		current = raw.get_object() if raw is not None else []
		parts = list(current) if isinstance(current, ArrayObject) else [raw]
		page[NameObject("/Contents")] = ArrayObject(
			[stream("q\n"), *parts, stream("\nQ\nq\n" + "\n".join(ops) + "\nQ\n")]
		)
	writer.add_metadata({"/Title": title})
	tmp = f"{out_path}.{os.getpid()}.{frappe.generate_hash(length=6)}.tmp"
	try:
		with open(tmp, "wb") as f:
			writer.write(f)
		os.replace(tmp, out_path)
	finally:
		if os.path.exists(tmp):
			os.remove(tmp)


def _generated(pdf_id: str) -> list[str]:
	"""Generated files of one menu, newest first."""
	folder = _public_path("")
	names = [n for n in os.listdir(folder) if n.startswith(f"{PREFIX}-{pdf_id}-") and n.endswith(".pdf")]
	return sorted(names, key=lambda n: os.path.getmtime(os.path.join(folder, n)), reverse=True)


def current_url(row: dict) -> str:
	"""Public URL of the PDF with today's prices; the last good copy if it can't be built."""
	try:
		with open(_private_path(row["layout"]), "rb") as f:
			raw = f.read()
		layout = json.loads(raw)
		if cint(layout.get("version")) != 1:
			frappe.throw("Unsupported menu layout version")
		texts = slot_texts(layout)
		key = raw + json.dumps([texts, row["title"]]).encode()
		fname = f"{PREFIX}-{row['id']}-{hashlib.sha256(key).hexdigest()[:12]}.pdf"
		path = _public_path(fname)
		if os.path.exists(path):
			os.utime(path)  # newest = last served, which is what the fallback below returns
		else:
			render(_private_path(layout["template"]), layout, texts, row["title"], path)
			for old in _generated(row["id"]):
				old_path = _public_path(old)
				if old != fname and time.time() - os.path.getmtime(old_path) > KEEP_OLD_SECONDS:
					os.remove(old_path)
		return f"/files/{fname}"
	except Exception:
		frappe.log_error(title=f"Live menu PDF {row.get('id')}")
		last = _generated(row["id"])
		return f"/files/{last[0]}" if last else row["url"]


def remove_files(row: dict) -> None:
	for name in _generated(row["id"]):
		os.remove(_public_path(name))
