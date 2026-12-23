"""Minimal Google Sheets v4 client for the ERP → Sheet publisher (``google_sheets_api``).

Credential: ``google_sheets_service_account`` (the service-account JSON object) in the
site's **own** ``site_config.json``. Common config and env vars are ignored on purpose:
an account shared by several sites could write to every client's sheet, so a client
could paste another client's URL and overwrite it. Use one service account per site.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, cstr

CONFIG_KEY = "google_sheets_service_account"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
API = "https://sheets.googleapis.com/v4/spreadsheets"
METADATA_KEY = "silkos_sync_table"
PROTECTION_NOTE = "SilkOS sync: this tab is overwritten by the ERP"
CHUNK_ROWS = 2000
MAX_CELL_CHARS = 50000
MAX_ATTEMPTS = 5
TIMEOUT = 60

_URL_RE = re.compile(r"^https://docs\.google\.com/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]{20,100})(?:[/?#]|$)")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,100}$")


class GoogleSheetsError(frappe.ValidationError):
	"""Readable Sheets failure (shown to staff in Settings)."""


def parse_spreadsheet_id(url) -> str:
	"""Spreadsheet ID from a pasted link. The link itself is never fetched."""
	raw = url.strip() if isinstance(url, str) else ""
	match = _URL_RE.match(raw)
	if match:
		return match.group(1)
	if _ID_RE.match(raw):
		return raw
	frappe.throw(
		_("Paste the Google Sheets link (https://docs.google.com/spreadsheets/d/…)"), GoogleSheetsError
	)


def load_service_account() -> dict | None:
	try:
		with open(frappe.get_site_path("site_config.json"), encoding="utf-8") as f:
			info = json.load(f).get(CONFIG_KEY)
		if isinstance(info, str):
			info = json.loads(info)
	except (OSError, ValueError):
		return None
	if isinstance(info, dict) and info.get("client_email") and info.get("private_key"):
		return info
	return None


def service_email() -> str:
	return cstr((load_service_account() or {}).get("client_email"))


def column_letter(n: int) -> str:
	"""1 → A, 27 → AA."""
	out = ""
	while n > 0:
		n, rem = divmod(n - 1, 26)
		out = chr(65 + rem) + out
	return out


def cell_value(value):
	"""JSON cell. Blank is "" because the API treats null as "leave the old value"."""
	if value is None:
		return ""
	if isinstance(value, bool | int | float):
		return value
	return cstr(value)[:MAX_CELL_CHARS]


class SheetsClient:
	def __init__(self, spreadsheet_id: str):
		info = load_service_account()
		if not info:
			frappe.throw(_("Google Sheets is not configured on this site yet"), GoogleSheetsError)
		from google.auth.transport.requests import AuthorizedSession
		from google.oauth2 import service_account

		self.spreadsheet_id = spreadsheet_id
		self.email = info["client_email"]
		try:
			creds = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
		except ValueError:
			frappe.throw(_("The Google service account key is not valid"), GoogleSheetsError)
		self.session = AuthorizedSession(creds)

	# ---- transport -------------------------------------------------------
	def request(self, method: str, path: str = "", params=None, body=None) -> dict:
		from google.auth.exceptions import GoogleAuthError, TransportError
		from requests import RequestException

		url = f"{API}/{self.spreadsheet_id}{path}"
		for attempt in range(MAX_ATTEMPTS):
			last = attempt == MAX_ATTEMPTS - 1
			try:
				res = self.session.request(method, url, params=params, json=body, timeout=TIMEOUT)
			except (RequestException, TransportError):
				if last:
					frappe.throw(_("Could not reach Google Sheets. Try again."), GoogleSheetsError)
			except GoogleAuthError:
				frappe.throw(_("Google rejected the service account key"), GoogleSheetsError)
			else:
				if res.status_code < 400:
					return res.json() if res.content else {}
				if last or not (res.status_code == 429 or res.status_code >= 500):
					self._fail(res)
			time.sleep(min(2 ** (attempt + 1), 30))
		return {}

	def _fail(self, res):
		try:
			error = res.json().get("error") or {}
		except (ValueError, AttributeError):
			error = {}
		detail = cstr(error.get("message"))[:300] or f"HTTP {res.status_code}"
		if "SERVICE_DISABLED" in json.dumps(error) or "has not been used in project" in detail:
			msg = _("Enable the Google Sheets API in the Google Cloud project of the service account")
		elif res.status_code in (403, 404):
			msg = _("No access to the sheet. Share it as Editor with {0}").format(self.email)
		elif res.status_code == 429:
			msg = _("Google Sheets is limiting requests. Try again in a minute.")
		elif res.status_code == 400 and "not supported for this document" in detail:
			msg = _("That file is not a native Google Sheet. Open it and use File → Save as Google Sheets.")
		else:
			msg = _("Google Sheets error: {0}").format(detail)
		frappe.throw(msg, GoogleSheetsError)

	def batch_update(self, requests: list[dict]) -> dict:
		return self.request("POST", ":batchUpdate", body={"requests": requests})

	# ---- spreadsheet -----------------------------------------------------
	def check_access(self) -> str:
		"""Title of the sheet; fails unless we can also write to it."""
		title = self.request("GET", params={"fields": "properties.title"})["properties"]["title"]
		# No-op write: a Viewer share must fail at connect time, not at the first sync.
		self.batch_update([{"updateSpreadsheetProperties": {"properties": {"title": title}, "fields": "title"}}])
		return title

	def _sheets(self) -> list[dict]:
		fields = (
			"sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)),"
			"developerMetadata(metadataKey,metadataValue),protectedRanges(description))"
		)
		return self.request("GET", params={"fields": fields}).get("sheets") or []

	def ensure_tab(self, table_key: str, title: str, tab_id=None) -> dict:
		"""Our tab for this table, created when missing.

		Ours = the saved tab id, or a tab carrying our metadata (survives a disconnect).
		A tab that only shares the name is somebody else's and is never used.
		"""
		marker = f"{frappe.local.site}:{table_key}"
		sheets = self._sheets()
		found = next((s for s in sheets if tab_id and cstr(s["properties"]["sheetId"]) == cstr(tab_id)), None)
		found = found or next(
			(
				s
				for s in sheets
				for m in s.get("developerMetadata") or []
				if m.get("metadataKey") == METADATA_KEY and m.get("metadataValue") == marker
			),
			None,
		)
		if found:
			props = found["properties"]
			if not any(p.get("description") == PROTECTION_NOTE for p in found.get("protectedRanges") or []):
				self.batch_update([self._protect(props["sheetId"])])
			return props

		taken = {s["properties"]["title"].casefold() for s in sheets}
		name, n = title, 2
		while name.casefold() in taken:
			name, n = f"{title} ({n})", n + 1
		sheet_id = secrets.randbelow(2**31 - 2) + 1
		grid = {"rowCount": 2, "columnCount": 1}
		self.batch_update(
			[
				{"addSheet": {"properties": {"sheetId": sheet_id, "title": name, "gridProperties": grid}}},
				{
					"createDeveloperMetadata": {
						"developerMetadata": {
							"metadataKey": METADATA_KEY,
							"metadataValue": marker,
							"location": {"sheetId": sheet_id},
							"visibility": "DOCUMENT",
						}
					}
				},
				self._protect(sheet_id),
			]
		)
		return {"sheetId": sheet_id, "title": name, "gridProperties": grid}

	def _protect(self, sheet_id: int) -> dict:
		return {
			"addProtectedRange": {
				"protectedRange": {
					"range": {"sheetId": sheet_id},
					"description": PROTECTION_NOTE,
					"warningOnly": False,
					"editors": {"users": [self.email]},
				}
			}
		}

	def write_tab(self, tab: dict, headers: list[str], rows: list[list]) -> None:
		"""Overwrite the tab, then blank what is left of the previous, larger version.

		Never clears first: a failure half-way must not leave an empty tab.
		"""
		grid = tab.get("gridProperties") or {}
		n_rows, n_cols = len(rows) + 1, len(headers)
		total_rows = max(cint(grid.get("rowCount")), n_rows, 2)
		total_cols = max(cint(grid.get("columnCount")), n_cols)
		sheet_id = tab["sheetId"]
		self.batch_update(
			[
				{
					"updateSheetProperties": {
						"properties": {
							"sheetId": sheet_id,
							"gridProperties": {
								"rowCount": total_rows,
								"columnCount": total_cols,
								"frozenRowCount": 1,
							},
						},
						"fields": "gridProperties(rowCount,columnCount,frozenRowCount)",
					}
				},
				{
					"repeatCell": {
						"range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
						"cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
						"fields": "userEnteredFormat.textFormat.bold",
					}
				},
			]
		)
		prefix = "'" + tab["title"].replace("'", "''") + "'!"
		last_col = column_letter(n_cols)
		values = [headers, *rows]
		for start in range(0, len(values), CHUNK_ROWS):
			chunk = [[cell_value(v) for v in row] for row in values[start : start + CHUNK_ROWS]]
			rng = f"{prefix}A{start + 1}:{last_col}{start + len(chunk)}"
			# RAW: text such as "=IMPORTXML(…)" stays text, and barcodes keep leading zeros.
			self.request(
				"PUT",
				f"/values/{quote(rng, safe='')}",
				params={"valueInputOption": "RAW", "fields": "updatedRange"},
				body={"range": rng, "majorDimension": "ROWS", "values": chunk},
			)
		leftovers = []
		if total_rows > n_rows:
			leftovers.append(f"{prefix}A{n_rows + 1}:{column_letter(total_cols)}{total_rows}")
		if total_cols > n_cols:
			leftovers.append(f"{prefix}{column_letter(n_cols + 1)}1:{column_letter(total_cols)}{total_rows}")
		if leftovers:
			self.request("POST", "/values:batchClear", body={"ranges": leftovers})
