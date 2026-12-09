"""Activity-based zones + Armado patente tags — memory from Delivered stops only.

- Delivered stop → its plate ranks in client history; Not Home / planned twins don't.
- ``driver_habits`` rebalance puts a client on the driver + weekday that Delivered it,
  includes ungeocoded clients, and never needs Maps.

Run: bench --site dev_site_a execute erpnext.erpnext_integrations.ecommerce_api.test_habit_zones.run
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, cint, getdate, now_datetime

from erpnext.erpnext_integrations.ecommerce_api import tms_api as tms

_CUST = "TEST-HABIT-CUST"
_ADDR = "TEST-HABIT-ADDR"
_COLD_ADDR = "TEST-HABIT-COLD-ADDR"
_DRV_A = "TEST-HABIT-DRV-A"
_DRV_B = "TEST-HABIT-DRV-B"
_DRV_C = "TEST-HABIT-DRV-C"
_PLATE_A = "TESTHAB-AAA"
_PLATE_B = "TESTHAB-BBB"
_PLATE_C = "TESTHAB-CCC"
_DELIVERED_AGO = 2


def _trip(driver, vehicle, outcome, days_ago):
	trip = frappe.get_doc(
		{
			"doctype": "Delivery Trip",
			"company": frappe.db.get_value("Company", {}, "name"),
			"departure_time": add_days(now_datetime(), -days_ago),
			"driver": driver,
			"vehicle": vehicle,
			"delivery_stops": [
				{
					"customer": _CUST,
					"address": _ADDR,
					"custom_outcome": outcome or None,
				}
			],
		}
	)
	trip.flags.ignore_mandatory = True
	trip.flags.ignore_links = True
	trip.flags.ignore_validate = True
	trip.insert(ignore_permissions=True)
	# Some sites' validate hooks clear custom fields — set the outcome explicitly.
	frappe.db.sql(
		"update `tabDelivery Stop` set custom_outcome = %s where parent = %s",
		(outcome or None, trip.name),
	)
	frappe.db.commit()
	return trip.name


def _cleanup():
	rows = frappe.db.sql(
		"select distinct parent from `tabDelivery Stop` where customer = %s or address in %s",
		(_CUST, (_ADDR, _COLD_ADDR)),
	)
	for (name,) in rows or []:
		if frappe.db.exists("Delivery Trip", name):
			frappe.delete_doc("Delivery Trip", name, ignore_permissions=True, force=True)
	frappe.db.commit()


def _fixtures():
	_trip(_DRV_A, _PLATE_A, "Delivered", _DELIVERED_AGO)
	# More recent but failed / unvisited — must never train the memory.
	_trip(_DRV_B, _PLATE_B, "Not Home", 1)
	_trip(_DRV_C, _PLATE_C, "", 0)


def _delivered_weekday():
	return tms._WEEKDAY_ORDER[getdate(add_days(now_datetime(), -_DELIVERED_AGO)).weekday()]


def test_delivered_only_affinity():
	_fixtures()
	rows = tms._delivered_affinity_rows(customers=[_CUST])
	assert [r["driver"] for r in rows] == [_DRV_A], rows
	assert rows[0]["weekday"] == _delivered_weekday(), rows
	assert 0 < rows[0]["weight"] <= 1, rows
	idx = tms._habit_affinity_index(rows)
	assert set(idx[_ADDR]["drivers"]) == {_DRV_A}, idx
	assert set(idx["cust::" + _CUST]["drivers"]) == {_DRV_A}, idx


def test_plates_rank_delivered_not_failed():
	_fixtures()
	plates = tms._client_history_plates(customer=_CUST, address=_ADDR)
	keys = [tms._normalize_plate_key(p["plate"]) for p in plates]
	assert keys == [tms._normalize_plate_key(_PLATE_A)], plates
	assert abs(plates[0]["share"] - 1.0) < 1e-6, plates
	# Outside the habit window → nothing.
	assert tms._client_history_plates(customer="TEST-HABIT-NOBODY") == []


def test_habit_rebalance_places_by_driver_and_day():
	_fixtures()
	day = _delivered_weekday()
	fake_clients = [
		# Ungeocoded habit client — must be included, no pin needed.
		{"customer": _CUST, "customer_name": "Habit Cust", "address_name": _ADDR, "lat": None, "lng": None, "zone": None},
		# Cold client with no history and no pin → least-loaded fallback.
		{"customer": "TEST-HABIT-COLD", "customer_name": "Cold", "address_name": _COLD_ADDR, "lat": None, "lng": None, "zone": None},
	]
	real = tms.list_delivery_clients
	tms.list_delivery_clients = lambda limit=5000, only_geocoded=0: {"clients": fake_clients}
	try:
		with_flags = frappe.flags.tms_no_google
		frappe.flags.tms_no_google = True
		try:
			pv = tms.preview_rebalance_zones(
				strategy="driver_habits",
				driver_names=[_DRV_B, _DRV_A],
				working_days=list(tms._WEEKDAY_ORDER),
			)
		finally:
			frappe.flags.tms_no_google = with_flags
	finally:
		tms.list_delivery_clients = real
	assert pv["strategy"] == "driver_habits" and pv["mode"] == "rebalance", pv
	assert pv["clients_total"] == 2, pv
	assert pv["habit_clients"] == 1 and pv["cold_clients"] == 1, pv
	assert pv["ungeocoded_count"] == 2, pv
	hit = next(g for g in pv["groups"] if any(c["address_name"] == _ADDR for c in g["clients"]))
	assert hit["driver"] == _DRV_A, hit
	assert hit["day"] == day and hit["code"].endswith("-" + day.upper()), hit
	src = {c["address_name"]: c["source"] for g in pv["groups"] for c in g["clients"]}
	assert src == {_ADDR: "habit", _COLD_ADDR: "least_loaded"}, src

	# only_missing on the same book → assign_missing mode, same placement.
	tms.list_delivery_clients = lambda limit=5000, only_geocoded=0: {"clients": fake_clients}
	try:
		pm = tms.preview_rebalance_zones(
			strategy="driver_habits",
			only_missing_zone=1,
			driver_names=[_DRV_A],
			working_days=list(tms._WEEKDAY_ORDER),
		)
	finally:
		tms.list_delivery_clients = real
	assert pm["mode"] == "assign_missing" and pm["clients_total"] == 2, pm


def test_strategy_normalize_and_dirty_args():
	assert tms._normalize_rebalance_strategy("driver_habits") == "driver_habits"
	assert tms._normalize_rebalance_strategy("Hábitos") == "driver_habits"
	for dirty in (None, "", "null", "bogus", 123, []):
		assert tms._normalize_rebalance_strategy(dirty) == "day_sectors", dirty
	assert tms._habit_window_params("null", "-3", settings={}) == (120, 30)
	assert tms._habit_window_params("5", "9999", settings={}) == (7, 365)
	out = tms.preview_rebalance_zones(strategy="driver_habits", k="", max_clients_per_zone="null", working_days=[])
	assert isinstance(out, dict) and out.get("strategy") == "driver_habits", out


def run():
	tests = [
		test_delivered_only_affinity,
		test_plates_rank_delivered_not_failed,
		test_habit_rebalance_places_by_driver_and_day,
		test_strategy_normalize_and_dirty_args,
	]
	if not frappe.db.has_column("Delivery Stop", "custom_outcome"):
		print("SKIP  Delivery Stop.custom_outcome not migrated")
		return {"passed": 0, "failed": 0, "failures": [], "total": 0, "skipped": True}
	failed = []
	for fn in tests:
		_cleanup()
		try:
			fn()
			print(f"PASS  {fn.__name__}")
		except Exception as e:
			frappe.db.rollback()
			failed.append((fn.__name__, repr(e)))
			print(f"FAIL  {fn.__name__}: {e!r}")
		finally:
			_cleanup()
	print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
	return {
		"passed": len(tests) - len(failed),
		"failed": len(failed),
		"failures": failed,
		"total": len(tests),
		"ok": cint(not failed),
	}
