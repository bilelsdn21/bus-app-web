"""Results over any chosen period: correctness, edge cases and agreement with the monthly figures.

Three layers of proof:
  1. an INDEPENDENT day-by-day calculator (the "oracle") must agree with build_period on hundreds of
     random periods over random fleets (different method: no proration formulas, just one day at a time);
  2. for whole-month contracts the figures must equal the Calendrier's monthly cards;
  3. every edge case we could think of (single day, leap day, year boundary, empty, overlaps, moves…).
"""
import calendar as _cal
import random
import time
from collections import defaultdict
from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from app import models
from app.controllers.calendar import calendar_period
from app.core.database import Base, SessionLocal, engine
from app.services.calendar import build_calendar
from app.services.contracts import compute_contract_result
from app.services.lookups import norm_region, region_on, region_periods_by_bus
from app.services.period import MAX_DAYS, PeriodError, build_period

D = date
DAY = timedelta(days=1)
TOL = 0.011


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    s = SessionLocal()
    yield s
    s.close()


def bus(db, i, region="Sousse", name=None):
    b = models.Bus(id=i, name=name or f"BUS {i}", type="MICRO", region=region, sort_order=i, distance=0)
    db.add(b)
    return b


def contract(db, bus_id, s, e, loyer):
    db.add(models.Contract(bus_id=bus_id, start_date=s, end_date=e, loyer=loyer, label="c"))


def trip(db, bus_id, day, total, kind="Booking", end=None):
    db.add(models.Booking(bus_id=bus_id, date=day, end_date=end, type=kind, destination="X", total=total,
                          heure_debut="08:00", heure_fin="12:00"))


def fuel(db, bus_id, y, m, est=0.0, actual=None):
    db.add(models.FuelMonth(bus_id=bus_id, year=y, month=m, estimated=est, actual=actual))


def region(db, bus_id, name, f, t=None):
    db.add(models.BusRegionPeriod(bus_id=bus_id, region=name, effective_from=f, effective_to=t))


def reg(rep, name):
    return next((r for r in rep["regions"] if r["region"] == name), None)


# ============================================================== 1. the independent oracle
def oracle(db, start, end):
    """Day by day: no proration formula, no segments. Whatever happens on a day is added up."""
    per = region_periods_by_bus(db)
    contracts = db.query(models.Contract).all()
    trips = db.query(models.Booking).filter(models.Booking.type == "Booking").all()
    fuels = {(f.bus_id, f.year, f.month): f for f in db.query(models.FuelMonth).all()}
    out = defaultdict(lambda: {"revenue": 0.0, "loyer": 0.0, "fuel": 0.0, "buses": set()})
    for c in contracts:
        b = db.get(models.Bus, c.bus_id)
        c_days = (c.end_date - c.start_date).days + 1
        d = max(c.start_date, start)
        while d <= min(c.end_date, end):
            r = norm_region(region_on(b, d, per)) or "—"
            g = out[r]
            g["buses"].add(c.bus_id)
            g["loyer"] += c.loyer / c_days
            f = fuels.get((c.bus_id, d.year, d.month))
            if f:
                amount = f.actual if f.actual is not None else (f.estimated or 0.0)
                g["fuel"] += amount / _cal.monthrange(d.year, d.month)[1]
            g["revenue"] += sum(t.total for t in trips if t.bus_id == c.bus_id and t.date == d)
            d += DAY
    return out


def random_fleet(db, rnd):
    regions = ["Sousse", "Djerba", "Tunis"]
    for i in range(1, rnd.randint(3, 6) + 1):
        bus(db, i, rnd.choice(regions))
        # a few dated region periods (some buses move, some never do)
        cur = D(2025, 1, 1) + timedelta(days=rnd.randint(0, 60))
        for _ in range(rnd.choice([0, 0, 1, 2, 3])):
            span = rnd.randint(20, 150)
            region(db, i, rnd.choice(regions), cur, cur + timedelta(days=span))
            cur += timedelta(days=span + 1)
        # non-overlapping contracts of any length, with gaps
        day = D(2025, 1, 1) + timedelta(days=rnd.randint(0, 40))
        while day < D(2026, 12, 1):
            length = rnd.randint(1, 140)
            contract(db, i, day, day + timedelta(days=length - 1), rnd.choice([0, 500, 1800, 3100, 4500]))
            day += timedelta(days=length + rnd.randint(0, 30))
        for y in (2025, 2026, 2027):
            for m in range(1, 13):
                roll = rnd.random()
                if roll < 0.55:
                    fuel(db, i, y, m, est=rnd.randint(100, 900), actual=rnd.choice([None, rnd.randint(100, 900)]))
        for _ in range(rnd.randint(10, 60)):
            trip(db, i, D(2025, 1, 1) + timedelta(days=rnd.randint(0, 760)), rnd.choice([150, 400, 725.5, 1200]),
                 kind=rnd.choice(["Booking", "Booking", "Booking", "Unavailable"]))
    db.commit()


def assert_matches_oracle(db, start, end):
    rep = build_period(db, start, end)
    ref = oracle(db, start, end)
    assert {r["region"] for r in rep["regions"]} == set(ref), (start, end)
    for g in rep["regions"]:
        o = ref[g["region"]]
        assert g["revenue"] == pytest.approx(o["revenue"], abs=TOL), (start, end, g["region"], "revenue")
        assert g["loyer"] == pytest.approx(o["loyer"], abs=TOL), (start, end, g["region"], "loyer")
        assert g["fuel"] == pytest.approx(o["fuel"], abs=TOL), (start, end, g["region"], "fuel")
        assert g["net"] == pytest.approx(o["revenue"] - o["loyer"] - o["fuel"], abs=2 * TOL), (start, end, g["region"], "net")
        assert g["count"] == len(o["buses"]), (start, end, g["region"], "count")
    # the total is the sum of the regions; a vehicle that moved still counts once
    assert rep["total"]["loyer"] == pytest.approx(sum(g["loyer"] for g in rep["regions"]), abs=TOL * 3)
    assert rep["total"]["net"] == pytest.approx(sum(g["net"] for g in rep["regions"]), abs=TOL * 3)
    assert rep["total"]["count"] == len({b for o in ref.values() for b in o["buses"]})
    return rep


@pytest.mark.parametrize("seed", range(40))
def test_random_fleets_match_the_day_by_day_oracle_on_random_periods(db, seed):
    rnd = random.Random(seed)
    random_fleet(db, rnd)
    windows = [
        (D(2025, 1, 1), D(2026, 12, 31)),                           # everything
        (D(2024, 6, 1), D(2024, 6, 30)),                            # before any data
        (D(2027, 3, 1), D(2027, 3, 31)),                            # after every contract
    ]
    for _ in range(8):
        s = D(2024, 12, 1) + timedelta(days=rnd.randint(0, 760))
        windows.append((s, s + timedelta(days=rnd.choice([0, 0, 1, 6, 29, 30, 89, 200, 365]))))
    for s, e in windows:
        assert_matches_oracle(db, s, e)


@pytest.mark.parametrize("seed", range(15))
def test_cutting_a_period_in_two_never_changes_the_total(db, seed):
    rnd = random.Random(1000 + seed)
    random_fleet(db, rnd)
    for _ in range(6):
        a = D(2025, 1, 1) + timedelta(days=rnd.randint(0, 500))
        c = a + timedelta(days=rnd.randint(1, 300))
        cut = a + timedelta(days=rnd.randint(0, (c - a).days - 1))
        whole, left, right = build_period(db, a, c), build_period(db, a, cut), build_period(db, cut + DAY, c)
        for field in ("revenue", "loyer", "fuel", "net"):
            assert whole["total"][field] == pytest.approx(left["total"][field] + right["total"][field], abs=0.03), (a, cut, c, field)
        for g in whole["regions"]:
            l = (reg(left, g["region"]) or {}).get("net", 0.0)
            r = (reg(right, g["region"]) or {}).get("net", 0.0)
            assert g["net"] == pytest.approx(l + r, abs=0.03), (a, cut, c, g["region"])


# ============================================================== 2. equals the monthly cards
def build_whole_month_fleet(db):
    for i, r in ((1, "Sousse"), (2, "Djerba"), (3, "Sousse")):
        bus(db, i, r)
        for m in range(1, 7):
            last = _cal.monthrange(2026, m)[1]
            contract(db, i, D(2026, m, 1), D(2026, m, last), 1000 + 250 * i)
            fuel(db, i, 2026, m, est=300 + 10 * m, actual=(280 + 7 * m if m % 2 == 0 else None))
            for day in (3, 11, 19, 27):
                trip(db, i, D(2026, m, day), 400 + 90 * i + day)
    region(db, 3, "Sousse", D(2025, 1, 1), D(2026, 3, 14))      # vehicle 3 moves to Djerba mid-March
    region(db, 3, "Djerba", D(2026, 3, 15), None)
    db.commit()


@pytest.mark.parametrize("month", range(1, 7))
def test_a_whole_month_gives_the_same_figures_as_the_calendrier_cards(db, month):
    build_whole_month_fleet(db)
    last = _cal.monthrange(2026, month)[1]
    cal = build_calendar(db, 2026, month)["summary"]
    per = build_period(db, D(2026, month, 1), D(2026, month, last))
    assert {g["region"] for g in per["regions"]} == {g["region"] for g in cal["regions"]}
    for g in cal["regions"]:
        p = reg(per, g["region"])
        assert p["loyer"] == pytest.approx(g["loyer"], abs=0.05), (month, g["region"])
        assert p["net"] == pytest.approx(g["net"], abs=0.05), (month, g["region"])
        assert p["count"] == g["count"]
    assert per["total"]["loyer"] == pytest.approx(cal["total"]["loyer"], abs=0.05)
    assert per["total"]["net"] == pytest.approx(cal["total"]["net"], abs=0.05)
    assert per["total"]["count"] == cal["total"]["count"]
    assert per["total"]["pct"] == cal["total"]["pct"] or abs(per["total"]["net"] - cal["total"]["net"]) < 0.05


def test_a_quarter_is_the_sum_of_its_three_monthly_cards(db):
    build_whole_month_fleet(db)
    q = build_period(db, D(2026, 1, 1), D(2026, 3, 31))
    months = [build_calendar(db, 2026, m)["summary"]["total"] for m in (1, 2, 3)]
    assert q["total"]["loyer"] == pytest.approx(sum(t["loyer"] for t in months), abs=0.1)
    assert q["total"]["net"] == pytest.approx(sum(t["net"] for t in months), abs=0.1)


def test_a_period_equal_to_a_contract_gives_that_contracts_result(db):
    bus(db, 1)
    contract(db, 1, D(2026, 5, 15), D(2026, 6, 14), 5000)
    fuel(db, 1, 2026, 5, est=1800, actual=2000)
    fuel(db, 1, 2026, 6, est=1200)
    trip(db, 1, D(2026, 5, 20), 12270)
    db.commit()
    c = db.query(models.Contract).first()
    res = compute_contract_result(db, c)
    per = build_period(db, D(2026, 5, 15), D(2026, 6, 14))
    assert res["net"] == 5613.23
    assert per["total"]["net"] == pytest.approx(res["net"], abs=0.02)
    assert per["total"]["fuel"] == pytest.approx(res["fuel"], abs=0.02) and per["estimated"] is True


# ============================================================== 3. explicit scenarios & edge cases
def straddling(db):
    bus(db, 1)
    contract(db, 1, D(2026, 1, 15), D(2026, 2, 14), 3100)      # 31 days -> rent 100/day
    fuel(db, 1, 2026, 1, est=500, actual=620)                  # 20 / day
    fuel(db, 1, 2026, 2, est=560)                              # 20 / day (28 days)
    trip(db, 1, D(2026, 1, 16), 1000)
    trip(db, 1, D(2026, 1, 25), 700)
    trip(db, 1, D(2026, 2, 10), 300)
    db.commit()


def test_part_of_a_contract_counts_rent_and_fuel_by_day_and_trips_at_their_date(db):
    straddling(db)
    rep = build_period(db, D(2026, 1, 20), D(2026, 1, 31))     # 12 days of the contract
    t = rep["total"]
    assert (t["loyer"], t["fuel"], t["revenue"]) == (1200.0, 240.0, 700.0)     # only the 25th is inside
    assert t["net"] == 700 - 1200 - 240
    assert rep["buses"][0]["partial"] is True and rep["buses"][0]["days"] == 12 and rep["estimated"] is False


def test_the_period_may_start_before_and_end_after_the_contract(db):
    straddling(db)
    rep = build_period(db, D(2025, 12, 1), D(2026, 12, 31))
    t = rep["total"]
    assert (t["loyer"], t["fuel"], t["revenue"]) == (3100.0, 17 * 20 + 14 * 20, 2000.0)
    assert rep["buses"][0]["partial"] is False and rep["estimated"] is True     # February is only estimated


def test_single_day_period(db):
    straddling(db)
    t = build_period(db, D(2026, 1, 25), D(2026, 1, 25))["total"]
    assert (t["loyer"], t["fuel"], t["revenue"], t["net"]) == (100.0, 20.0, 700.0, 580.0)


def test_no_contract_in_the_period_gives_clean_zeros(db):
    straddling(db)
    for s, e in ((D(2025, 1, 1), D(2025, 12, 31)), (D(2026, 3, 1), D(2026, 3, 31)), (D(2026, 2, 15), D(2026, 2, 15))):
        rep = build_period(db, s, e)
        assert rep["empty"] is True and rep["regions"] == [] and rep["buses"] == []
        assert rep["total"]["loyer"] == rep["total"]["net"] == 0 and rep["total"]["count"] == 0
        assert rep["total"]["pct"] == "—"


def test_leap_day_uses_29_days_of_february(db):
    bus(db, 1)
    contract(db, 1, D(2028, 2, 1), D(2028, 2, 29), 2900)       # 29 days -> 100/day
    fuel(db, 1, 2028, 2, actual=2900)                          # 100/day
    db.commit()
    t = build_period(db, D(2028, 2, 29), D(2028, 2, 29))["total"]
    assert (t["loyer"], t["fuel"]) == (100.0, 100.0)
    assert build_period(db, D(2028, 2, 1), D(2028, 2, 29))["total"]["fuel"] == 2900.0


def test_year_boundary(db):
    bus(db, 1)
    contract(db, 1, D(2025, 12, 1), D(2026, 1, 31), 6200)      # 62 days -> 100/day
    fuel(db, 1, 2025, 12, actual=3100)                         # 100/day
    fuel(db, 1, 2026, 1, actual=1550)                          # 50/day
    trip(db, 1, D(2025, 12, 31), 400)
    trip(db, 1, D(2026, 1, 1), 250)
    db.commit()
    t = build_period(db, D(2025, 12, 28), D(2026, 1, 3))["total"]      # 4 days in Dec + 3 in Jan
    assert t["loyer"] == 700.0 and t["fuel"] == 4 * 100 + 3 * 50 and t["revenue"] == 650.0


def test_trips_outside_any_contract_and_unavailable_marks_are_not_revenue(db):
    straddling(db)
    trip(db, 1, D(2026, 2, 20), 9999)                           # after the contract ended
    trip(db, 1, D(2026, 1, 18), 9999, kind="Unavailable")       # maintenance, not income
    db.commit()
    assert build_period(db, D(2026, 1, 1), D(2026, 3, 31))["total"]["revenue"] == 2000.0


def test_a_multi_day_excursion_counts_on_its_start_date_like_the_monthly_figures(db):
    bus(db, 1)
    contract(db, 1, D(2026, 3, 1), D(2026, 3, 31), 3100)
    trip(db, 1, D(2026, 3, 9), 500, end=D(2026, 3, 12))
    db.commit()
    assert build_period(db, D(2026, 3, 9), D(2026, 3, 9))["total"]["revenue"] == 500
    assert build_period(db, D(2026, 3, 10), D(2026, 3, 12))["total"]["revenue"] == 0
    assert build_period(db, D(2026, 3, 1), D(2026, 3, 8))["total"]["revenue"] == 0


def test_fuel_never_entered_is_zero_and_flagged_estimated(db):
    bus(db, 1)
    contract(db, 1, D(2026, 3, 1), D(2026, 3, 31), 1000)
    db.commit()
    rep = build_period(db, D(2026, 3, 1), D(2026, 3, 31))
    assert rep["total"]["fuel"] == 0 and rep["estimated"] is True


def test_actual_fuel_replaces_the_estimate_and_clears_the_estimated_flag(db):
    bus(db, 1)
    contract(db, 1, D(2026, 3, 1), D(2026, 3, 31), 1000)
    fuel(db, 1, 2026, 3, est=400, actual=450)
    db.commit()
    rep = build_period(db, D(2026, 3, 1), D(2026, 3, 31))
    assert rep["total"]["fuel"] == 450.0 and rep["estimated"] is False


def test_zero_rent_does_not_divide_by_zero(db):
    bus(db, 1)
    contract(db, 1, D(2026, 3, 1), D(2026, 3, 31), 0)
    trip(db, 1, D(2026, 3, 5), 800)
    db.commit()
    rep = build_period(db, D(2026, 3, 1), D(2026, 3, 31))
    assert rep["total"]["net"] == 800 and rep["total"]["pct"] == "—" and rep["regions"][0]["pct"] == "—"


def test_a_vehicle_that_moves_inside_the_period_is_split_by_day_and_counted_once(db):
    bus(db, 1, "Sousse")
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 31), 3100)
    region(db, 1, "Sousse", D(2026, 1, 1), D(2026, 5, 10))
    region(db, 1, "Djerba", D(2026, 5, 11), None)
    trip(db, 1, D(2026, 5, 4), 400)
    trip(db, 1, D(2026, 5, 20), 900)
    db.commit()
    rep = build_period(db, D(2026, 5, 1), D(2026, 5, 31))
    s, dj = reg(rep, "Sousse"), reg(rep, "Djerba")
    assert (s["loyer"], s["revenue"]) == (1000.0, 400.0) and (dj["loyer"], dj["revenue"]) == (2100.0, 900.0)
    assert rep["total"]["count"] == 1 and rep["total"]["loyer"] == 3100.0
    assert [(b["region"], b["days"]) for b in rep["buses"]] == [("Sousse", 10), ("Djerba", 21)]
    # a period that only covers the Djerba days sees only Djerba
    assert [g["region"] for g in build_period(db, D(2026, 5, 15), D(2026, 5, 20))["regions"]] == ["Djerba"]


def test_two_contracts_of_one_vehicle_in_different_regions_land_in_their_own_region(db):
    bus(db, 1, "Djerba")
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 12), 600)
    contract(db, 1, D(2026, 5, 13), D(2026, 5, 31), 900)
    region(db, 1, "Sousse", D(2026, 1, 1), D(2026, 5, 12))
    region(db, 1, "Djerba", D(2026, 5, 13), None)
    db.commit()
    rep = build_period(db, D(2026, 5, 1), D(2026, 5, 31))
    assert reg(rep, "Sousse")["loyer"] == 600.0 and reg(rep, "Djerba")["loyer"] == 900.0
    assert rep["total"]["count"] == 1


def test_a_vehicle_with_several_contracts_in_the_same_region_shows_on_one_line(db):
    bus(db, 1)
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 15), 1500)
    contract(db, 1, D(2026, 5, 16), D(2026, 5, 31), 1600)
    db.commit()
    rep = build_period(db, D(2026, 5, 1), D(2026, 5, 31))
    assert len(rep["buses"]) == 1 and rep["buses"][0]["contracts"] == 2 and rep["buses"][0]["days"] == 31
    assert rep["total"]["loyer"] == 3100.0


def test_overlapping_contracts_both_count(db):
    bus(db, 1)
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 10), 1000)
    contract(db, 1, D(2026, 5, 6), D(2026, 5, 15), 1500)
    db.commit()
    assert build_period(db, D(2026, 5, 1), D(2026, 5, 31))["total"]["loyer"] == 2500.0


def test_region_names_are_normalised_so_one_region_is_never_split_in_two(db):
    bus(db, 1, "Djerba ")
    bus(db, 2, "djerba")
    bus(db, 3, "DJERBA")
    for i in (1, 2, 3):
        contract(db, i, D(2026, 5, 1), D(2026, 5, 31), 100)
    db.commit()
    rep = build_period(db, D(2026, 5, 1), D(2026, 5, 31))
    assert [g["region"] for g in rep["regions"]] == ["Djerba"] and rep["regions"][0]["count"] == 3


def test_a_vehicle_without_any_region_is_grouped_under_a_dash(db):
    bus(db, 1, "")
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 31), 100)
    db.commit()
    assert [g["region"] for g in build_period(db, D(2026, 5, 1), D(2026, 5, 31))["regions"]] == ["—"]


def test_reinforcement_rentals_are_prorated_by_day_and_not_deducted_from_the_net(db):
    bus(db, 1)
    contract(db, 1, D(2026, 5, 1), D(2026, 5, 31), 1000)
    db.add(models.RentedVehicle(name="RENFORT", type="MICRO", region="Djerba", start_date=D(2026, 5, 28),
                                end_date=D(2026, 6, 6), cost=1000))           # 10 days, 4 of them in the period
    db.commit()
    rep = build_period(db, D(2026, 5, 1), D(2026, 5, 31))
    assert rep["rentals"]["total"] == 400.0 and rep["rentals"]["by_region"] == [{"region": "Djerba", "cost": 400.0}]
    assert rep["total"]["net"] == -1000.0                                          # unchanged by the rental
    assert build_period(db, D(2026, 7, 1), D(2026, 7, 31))["rentals"]["total"] == 0


@pytest.mark.parametrize("start,end,message", [
    (D(2026, 5, 10), D(2026, 5, 9), "antérieure"),
    (D(1999, 12, 31), D(2000, 1, 5), "2000 et 2100"),
    (D(2100, 12, 1), D(2101, 1, 5), "2000 et 2100"),
    (D(2026, 1, 1), D(2031, 1, 5), "trop longue"),
])
def test_invalid_periods_are_refused_with_a_readable_message(db, start, end, message):
    with pytest.raises(PeriodError, match=message):
        build_period(db, start, end)
    with pytest.raises(HTTPException) as e:                               # and the API answers 422, not 500
        calendar_period(start, end, db)
    assert e.value.status_code == 422 and message in e.value.detail


def test_the_longest_allowed_period_and_the_edges_of_the_allowed_range_work(db):
    straddling(db)
    s = D(2025, 1, 1)
    assert build_period(db, s, s + timedelta(days=MAX_DAYS - 1))["days"] == MAX_DAYS
    with pytest.raises(PeriodError):
        build_period(db, s, s + timedelta(days=MAX_DAYS))
    assert build_period(db, D(2100, 12, 31), D(2100, 12, 31))["empty"] is True      # no overflow at the limit
    assert build_period(db, D(2000, 1, 1), D(2000, 1, 1))["empty"] is True


def test_the_numbers_react_to_data_changes_and_the_api_cache_never_serves_stale_figures(db):
    straddling(db)
    first = calendar_period(D(2026, 1, 1), D(2026, 1, 31), db)
    again = calendar_period(D(2026, 1, 1), D(2026, 1, 31), db)
    assert again["total"]["revenue"] == first["total"]["revenue"] == 1700.0
    trip(db, 1, D(2026, 1, 28), 250)
    db.commit()
    assert calendar_period(D(2026, 1, 1), D(2026, 1, 31), db)["total"]["revenue"] == 1950.0
    c = db.query(models.Contract).first()
    c.loyer = 6200
    db.commit()
    assert calendar_period(D(2026, 1, 1), D(2026, 1, 31), db)["total"]["loyer"] == pytest.approx(6200 * 17 / 31, abs=0.01)


def test_a_large_fleet_over_the_longest_period_stays_fast(db):
    rnd = random.Random(7)
    for i in range(1, 61):
        bus(db, i, rnd.choice(["Sousse", "Djerba"]))
        day = D(2025, 1, 1)
        while day < D(2029, 12, 1):
            contract(db, i, day, day + timedelta(days=29), 1500)
            for _ in range(3):
                trip(db, i, day + timedelta(days=rnd.randint(0, 29)), 400)
            day += timedelta(days=30)
    db.commit()
    t0 = time.time()
    rep = build_period(db, D(2025, 1, 1), D(2029, 12, 30))
    assert time.time() - t0 < 6.0 and rep["total"]["count"] == 60


def test_every_figure_in_the_response_is_a_plain_number_the_screen_can_show(db):
    straddling(db)
    rep = build_period(db, D(2026, 1, 1), D(2026, 12, 31))
    for g in rep["regions"] + [rep["total"]] + rep["buses"]:
        for k in ("revenue", "loyer", "fuel", "net"):
            assert isinstance(g[k], float) and g[k] == g[k] and abs(g[k]) < 1e12      # no NaN / infinity
        assert isinstance(g["pct"], str)
    assert rep["start"] == "2026-01-01" and rep["end"] == "2026-12-31" and rep["days"] == 365
