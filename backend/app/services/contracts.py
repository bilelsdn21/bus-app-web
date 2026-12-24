"""Contract result computation (revenue − loyer − prorated fuel), and its split across
region segments when the vehicle moved region during the contract."""
from sqlalchemy.orm import Session
from .. import models
from . import calc


def _balance(parts: list[dict], key: str, total: float) -> None:
    """Push the rounding residual onto the longest part so the segments ALWAYS sum back
    to the contract total to the cent — a split must never create or lose money."""
    if not parts:
        return
    diff = round(total - sum(p[key] for p in parts), 2)
    if abs(diff) >= 0.01:
        big = max(parts, key=lambda p: p["days"])
        big[key] = round(big[key] + diff, 2)


def _split_by_segments(contract, segments, bdicts, fuel_by_month, res) -> list[dict]:
    """One result per region segment of the contract window.

      revenue — EXACT: every booking falls in the segment containing its start date.
      loyer   — prorated by days (a flat monthly rent has no per-day truth).
      fuel    — prorated by day the same way prorate_fuel already does per month.

    Marked `prorated` so the UI can say which figures are measured and which allocated.
    """
    c_days = (contract.end_date - contract.start_date).days + 1
    loyer_total = float(contract.loyer or 0)
    parts = []
    for s in segments:
        s_from = max(s["from"], contract.start_date)
        s_to = min(s["to"], contract.end_date)
        days = (s_to - s_from).days + 1 if s_from <= s_to else 0
        revenue = sum(float(b.get("total") or 0) for b in bdicts
                      if b.get("type") == "Booking" and s_from <= b["date"] <= s_to)
        fuel = calc.prorate_fuel(s_from, s_to, fuel_by_month)[0] if days else 0.0
        parts.append({
            "region": s["region"], "index": s["index"], "count": s["count"],
            "from": s_from.isoformat(), "to": s_to.isoformat(), "days": days,
            "revenue": round(revenue, 2),
            "loyer": round(loyer_total * days / c_days, 2) if c_days else 0.0,
            "fuel": round(fuel, 2),
        })

    _balance(parts, "revenue", res["revenue"])
    _balance(parts, "loyer", res["loyer"])
    _balance(parts, "fuel", res["fuel"])
    for p in parts:
        p["net"] = round(p["revenue"] - p["loyer"] - p["fuel"], 2)
        p["pct"] = calc.pct(p["net"], p["loyer"])
        p["prorated"] = len(parts) > 1
    _balance(parts, "net", res["net"])
    return parts


def preload(db: Session, contracts) -> tuple[list, list]:
    """Bookings and fuel rows needed by many contracts, in 2 queries total."""
    contracts = list(contracts)
    if not contracts:
        return [], []
    ids = {c.bus_id for c in contracts}
    lo = min(c.start_date for c in contracts)
    hi = max(c.end_date for c in contracts)
    books = (db.query(models.Booking)
             .filter(models.Booking.bus_id.in_(ids),
                     models.Booking.date >= lo, models.Booking.date <= hi).all())
    fuels = db.query(models.FuelMonth).filter(models.FuelMonth.bus_id.in_(ids)).all()
    return books, fuels


def compute_contract_result(db: Session, contract: models.Contract, segments=None,
                            books=None, fuels=None) -> dict:
    """Load bookings + fuel for the contract window and compute the precise result.

    `segments` (from lookups.region_segments over the contract window) additionally
    splits that result per region — res["segments"] always sums back to res itself.

    `books` / `fuels` may be passed preloaded (callers handling many contracts do one bulk
    query instead of two per contract); they are filtered to this contract here."""
    if books is None:
        books = (db.query(models.Booking)
                 .filter(models.Booking.bus_id == contract.bus_id,
                         models.Booking.date >= contract.start_date,
                         models.Booking.date <= contract.end_date).all())
    else:
        books = [b for b in books if b.bus_id == contract.bus_id
                 and contract.start_date <= b.date <= contract.end_date]
    bdicts = [{"bus_id": b.bus_id, "date": b.date, "type": b.type, "total": b.total} for b in books]

    if fuels is None:
        fuels = (db.query(models.FuelMonth)
                 .filter(models.FuelMonth.bus_id == contract.bus_id).all())
    else:
        fuels = [f for f in fuels if f.bus_id == contract.bus_id]
    fuel_by_month = {(f.year, f.month): {"estimated": f.estimated, "actual": f.actual} for f in fuels}

    res = calc.contract_result(
        {"bus_id": contract.bus_id, "start_date": contract.start_date,
         "end_date": contract.end_date, "loyer": contract.loyer},
        bdicts, fuel_by_month)
    res.update({
        "contract_id": contract.id, "bus_id": contract.bus_id,
        "start_date": contract.start_date.isoformat(),
        "end_date": contract.end_date.isoformat(), "label": contract.label,
    })
    if segments:
        res["segments"] = _split_by_segments(contract, segments, bdicts, fuel_by_month, res)
    return res


# ---------------------------------------------------------------------------------------------
# Duplicate and overlapping contracts
#
# A vehicle has ONE contract at a time. Two contracts of the same vehicle that share a day are a data
# error; when they are identical (same vehicle, same dates, same rent) the second one is a mere COPY.
# Copies used to be counted again everywhere (rent x2, x3) and the vehicle was drawn once per copy.
# ---------------------------------------------------------------------------------------------
def _key(c):
    return (c.bus_id, c.start_date, c.end_date, round(float(c.loyer or 0), 2))


def distinct_contracts(contracts):
    """The contracts without their exact copies: of each identical group only the OLDEST (lowest id)
    stays. The order of the input is kept. Used by every calculation so a copy can never be counted."""
    contracts = list(contracts)
    oldest: dict = {}
    for c in contracts:
        k = _key(c)
        if k not in oldest or (c.id or 0) < (oldest[k].id or 0):
            oldest[k] = c
    return [c for c in contracts if oldest[_key(c)] is c]


def _fr(d):
    return d.strftime("%d/%m/%Y")


def find_clash(db: Session, bus_id: int, start, end, exclude_id: int | None = None):
    """Another contract of this vehicle that shares at least one day with [start..end], or None."""
    q = db.query(models.Contract).filter(models.Contract.bus_id == bus_id,
                                         models.Contract.start_date <= end, models.Contract.end_date >= start)
    if exclude_id is not None:
        q = q.filter(models.Contract.id != exclude_id)
    return q.order_by(models.Contract.start_date, models.Contract.id).first()


def clash_message(existing, start, end, loyer) -> str:
    if (existing.start_date, existing.end_date) == (start, end) and round(float(existing.loyer or 0), 2) == round(float(loyer or 0), 2):
        return (f"Ce contrat existe déjà pour ce véhicule (du {_fr(start)} au {_fr(end)}, loyer {float(loyer or 0):.0f} TND). "
                f"Il n'est pas créé une seconde fois.")
    return (f"Ce véhicule a déjà un contrat du {_fr(existing.start_date)} au {_fr(existing.end_date)} "
            f"(loyer {float(existing.loyer or 0):.0f} TND) qui chevauche ces dates. Un véhicule n'a qu'un contrat à la fois : "
            f"modifiez ou supprimez celui-ci d'abord.")


def find_overlaps(db: Session, bus_id: int | None = None) -> list[dict]:
    """Groups of contracts of one vehicle that overlap each other, oldest first.
    `identical` = every contract of the group is a copy of the others (safe to clean automatically)."""
    q = db.query(models.Contract)
    if bus_id is not None:
        q = q.filter(models.Contract.bus_id == bus_id)
    names = {b.id: b.name for b in db.query(models.Bus)}
    by_bus: dict = {}
    for c in q.order_by(models.Contract.bus_id, models.Contract.start_date, models.Contract.end_date, models.Contract.id):
        by_bus.setdefault(c.bus_id, []).append(c)
    groups = []
    for bid, cs in by_bus.items():
        cluster, reach = [], None
        for c in cs + [None]:
            if c is not None and cluster and c.start_date <= reach:
                cluster.append(c)
                reach = max(reach, c.end_date)
                continue
            if len(cluster) > 1:
                groups.append({
                    "bus_id": bid, "bus_name": names.get(bid, f"#{bid}"),
                    "identical": len({_key(x) for x in cluster}) == 1,
                    "from": min(x.start_date for x in cluster).isoformat(), "to": max(x.end_date for x in cluster).isoformat(),
                    "contracts": [{"id": x.id, "start_date": x.start_date.isoformat(), "end_date": x.end_date.isoformat(),
                                   "loyer": float(x.loyer or 0), "label": x.label or ""} for x in cluster]})
            cluster, reach = ([c], c.end_date) if c is not None else ([], None)
    return groups


def remove_identical_duplicates(db: Session, bus_id: int | None = None) -> list[dict]:
    """Delete the exact copies (the oldest of each group stays). Row by row, so the change register records
    every removal. The caller commits. Contracts that merely overlap are never touched."""
    q = db.query(models.Contract)
    if bus_id is not None:
        q = q.filter(models.Contract.bus_id == bus_id)
    every = q.order_by(models.Contract.id).all()
    keep = {c.id for c in distinct_contracts(every)}
    removed = []
    for c in every:
        if c.id not in keep:
            removed.append({"id": c.id, "bus_id": c.bus_id, "start_date": c.start_date.isoformat(),
                            "end_date": c.end_date.isoformat(), "loyer": float(c.loyer or 0)})
            db.delete(c)
    return removed


def contract_warnings(all_contracts, win_start, win_end, names: dict) -> list[dict]:
    """What is wrong with the contracts that touch [win_start..win_end], for the Calendrier banner:
    copies that were ignored, and contracts that overlap without being identical."""
    inside = [c for c in all_contracts if c.start_date <= win_end and c.end_date >= win_start]
    out = []
    for bid in sorted({c.bus_id for c in inside}):
        mine = [c for c in inside if c.bus_id == bid]
        keep = distinct_contracts(mine)
        name = names.get(bid, f"#{bid}")
        copies = len(mine) - len(keep)
        if copies:
            out.append({"kind": "duplicate", "bus_id": bid, "name": name, "message":
                        f"{name} : {copies} contrat{'s' if copies > 1 else ''} en double ignoré{'s' if copies > 1 else ''} "
                        f"(compté une seule fois). Supprimez-le{'s' if copies > 1 else ''} dans Contrats → Nettoyer."})
        ordered = sorted(keep, key=lambda c: (c.start_date, c.end_date, c.id))
        clash = next(((a, b) for i, a in enumerate(ordered) for b in ordered[i + 1:]
                      if b.start_date <= a.end_date), None)
        if clash:
            a, b = clash
            out.append({"kind": "overlap", "bus_id": bid, "name": name, "message":
                        f"{name} : deux contrats se chevauchent ({_fr(a.start_date)} → {_fr(a.end_date)} et "
                        f"{_fr(b.start_date)} → {_fr(b.end_date)}). Corrigez-les dans Contrats."})
    return out
