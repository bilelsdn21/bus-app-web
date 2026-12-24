"""Results over ANY period the user picks (not only a calendar month).

Same building blocks as the monthly figures, applied to a window [start .. end]. For every contract
that overlaps the window, only the slice of the contract inside the window counts:

  revenue  the paid trips dated inside the slice, each counted in the region the vehicle was in
           on the trip's own date (exact, nothing is prorated)
  loyer    contract rent x (days of the slice) / (days of the whole contract)
  fuel     each calendar month's fuel (the real amount if entered, else the estimate) x
           (days of the slice inside that month) / (days of that month)
  net      revenue - loyer - fuel

A vehicle that changes region inside the window is cut at the move date and appears once per region
(its slice is split exactly the way the Calendrier splits a month). Two choices keep the figures
additive: cut a period in two and the two halves add up to the whole.

Reinforcement vehicles rented from others are reported on the side, prorated by day, and (as in the
Calendrier) are not subtracted from the net.
"""
import calendar as _cal
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy.orm import Session

from .. import models
from . import calc
from .contracts import distinct_contracts
from .lookups import norm_region, region_periods_by_bus, region_segments

MAX_DAYS = 1830                      # five years: far more than any realistic question
MIN_DATE, MAX_DATE = date(2000, 1, 1), date(2100, 12, 31)


class PeriodError(ValueError):
    """The requested period cannot be computed (message is shown to the user)."""


def validate(start: date, end: date) -> int:
    if end < start:
        raise PeriodError("La date de fin est antérieure à la date de début.")
    if start < MIN_DATE or end > MAX_DATE:
        raise PeriodError("Les dates doivent être comprises entre 2000 et 2100.")
    days = (end - start).days + 1
    if days > MAX_DAYS:
        raise PeriodError("Période trop longue (5 ans maximum).")
    return days


def _fuel(w_from: date, w_to: date, by_month: dict):
    """Fuel of the slice [w_from..w_to], prorated by day inside each month. Unrounded, so slices add up
    exactly. Returns (amount, is_estimated)."""
    total, estimated = 0.0, False
    for y, m in calc.iter_months(w_from, w_to):
        dim = _cal.monthrange(y, m)[1]
        lo, hi = max(w_from, date(y, m, 1)), min(w_to, date(y, m, dim))
        if lo > hi:
            continue
        rec = by_month.get((y, m), {})
        actual = rec.get("actual")
        value = actual if actual is not None else (rec.get("estimated") or 0.0)
        if actual is None:
            estimated = True
        total += float(value or 0.0) * ((hi - lo).days + 1) / dim
    return total, estimated


def _rentals(db: Session, start: date, end: date) -> dict:
    rows = (db.query(models.RentedVehicle)
            .filter(models.RentedVehicle.start_date <= end, models.RentedVehicle.end_date >= start).all())
    by_region: dict = defaultdict(float)
    items = []
    for r in rows:
        total_days = (r.end_date - r.start_date).days + 1
        lo, hi = max(r.start_date, start), min(r.end_date, end)
        if total_days <= 0 or lo > hi:
            continue
        cost = float(r.cost or 0) * ((hi - lo).days + 1) / total_days
        if cost <= 0:
            continue
        reg = norm_region(r.region) or "—"
        by_region[reg] += cost
        items.append({"id": r.id, "name": r.name, "region": norm_region(r.region) or None, "cost": round(cost, 2)})
    return {"by_region": [{"region": k, "cost": round(v, 2)} for k, v in by_region.items()],
            "items": items, "total": round(sum(by_region.values()), 2)}


def build_period(db: Session, start: date, end: date) -> dict:
    days = validate(start, end)

    contracts = distinct_contracts(db.query(models.Contract)
                                   .filter(models.Contract.start_date <= end, models.Contract.end_date >= start).all())
    bus_ids = sorted({c.bus_id for c in contracts})
    buses = {}
    trips: dict = defaultdict(list)          # bus_id -> [(date, total)]
    fuel: dict = defaultdict(dict)           # bus_id -> {(y, m): {estimated, actual}}
    if bus_ids:
        buses = {b.id: b for b in db.query(models.Bus).filter(models.Bus.id.in_(bus_ids)).all()}
        for b in (db.query(models.Booking)
                  .filter(models.Booking.bus_id.in_(bus_ids), models.Booking.type == "Booking",
                          models.Booking.date >= start, models.Booking.date <= end).all()):
            trips[b.bus_id].append((b.date, float(b.total or 0)))
        for f in db.query(models.FuelMonth).filter(models.FuelMonth.bus_id.in_(bus_ids)).all():
            fuel[f.bus_id][(f.year, f.month)] = {"estimated": f.estimated, "actual": f.actual}
    periods_by_bus = region_periods_by_bus(db)

    # one line per (vehicle, region): a vehicle with several contracts or a move shows once per region
    lines: dict = {}
    order = sorted(buses.values(), key=lambda b: (b.sort_order or 0, b.id))
    for bus in order:
        mine = sorted((c for c in contracts if c.bus_id == bus.id), key=lambda c: (c.start_date, c.end_date, c.id))
        for c in mine:
            w_from, w_to = max(c.start_date, start), min(c.end_date, end)
            c_days = (c.end_date - c.start_date).days + 1
            partial = (w_from != c.start_date) or (w_to != c.end_date)
            for seg in region_segments(bus, w_from, w_to, periods_by_bus):
                s_from, s_to = seg["from"], seg["to"]
                revenue = sum(t for d, t in trips[bus.id] if s_from <= d <= s_to)
                loyer = float(c.loyer or 0) * seg["days"] / c_days
                fuel_amt, est = _fuel(s_from, s_to, fuel[bus.id])
                key = (bus.id, seg["region"] or "—")
                ln = lines.setdefault(key, {
                    "bus_id": bus.id, "name": bus.name, "type": bus.type, "region": seg["region"] or "—",
                    "sort": (bus.sort_order or 0, bus.id), "days": 0, "revenue": 0.0, "loyer": 0.0, "fuel": 0.0,
                    "is_estimated": False, "partial": False, "contracts": 0})
                ln["days"] += seg["days"]
                ln["revenue"] += revenue
                ln["loyer"] += loyer
                ln["fuel"] += fuel_amt
                ln["is_estimated"] = ln["is_estimated"] or est
                ln["partial"] = ln["partial"] or partial
                ln["contracts"] += 1

    # keep each region block together, in the order the regions first appear (as on the Calendrier)
    block: dict = {}
    for ln in sorted(lines.values(), key=lambda l: l["sort"]):
        block.setdefault(ln["region"], len(block))
    rows = sorted(lines.values(), key=lambda l: (block[l["region"]], l["sort"]))

    regions: dict = {}
    for ln in rows:
        g = regions.setdefault(ln["region"], {"region": ln["region"], "revenue": 0.0, "loyer": 0.0, "fuel": 0.0, "buses": set()})
        g["revenue"] += ln["revenue"]; g["loyer"] += ln["loyer"]; g["fuel"] += ln["fuel"]; g["buses"].add(ln["bus_id"])

    def pack(g, count):
        net = g["revenue"] - g["loyer"] - g["fuel"]
        return {"region": g["region"], "revenue": round(g["revenue"], 2), "loyer": round(g["loyer"], 2),
                "fuel": round(g["fuel"], 2), "net": round(net, 2), "pct": calc.pct(net, g["loyer"]), "count": count}

    region_list = [pack(g, len(g["buses"])) for g in regions.values()]
    tot = {"region": "TOTAL", "revenue": sum(g["revenue"] for g in regions.values()),
           "loyer": sum(g["loyer"] for g in regions.values()), "fuel": sum(g["fuel"] for g in regions.values())}
    total = pack(tot, len({ln["bus_id"] for ln in rows}))

    out_rows = []
    for ln in rows:
        net = ln["revenue"] - ln["loyer"] - ln["fuel"]
        out_rows.append({
            "bus_id": ln["bus_id"], "name": ln["name"], "type": ln["type"], "region": ln["region"], "days": ln["days"],
            "revenue": round(ln["revenue"], 2), "loyer": round(ln["loyer"], 2), "fuel": round(ln["fuel"], 2),
            "net": round(net, 2), "pct": calc.pct(net, ln["loyer"]), "is_estimated": ln["is_estimated"],
            "partial": ln["partial"], "contracts": ln["contracts"]})

    return {
        "start": start.isoformat(), "end": end.isoformat(), "days": days,
        "regions": region_list, "total": total, "buses": out_rows,
        "estimated": any(r["is_estimated"] for r in out_rows),
        "empty": not out_rows,
        "rentals": _rentals(db, start, end),
    }
