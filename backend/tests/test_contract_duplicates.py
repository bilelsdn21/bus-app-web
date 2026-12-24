"""Duplicate / overlapping contracts: refused at the door, counted once everywhere, visible, removable.

Real case (vehicle "BUS OUMARRA 303 TU 239", 02/2025): the same contract existed three times, so the
Calendrier drew the vehicle six times (3 copies x 2 regions) with the days only in the last copy, and the
rent was counted three times.
"""
from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from app import models, schemas
from app.controllers.contracts import create_contract, dedupe_contracts, delete_contract, list_overlaps, update_contract
from app.core import ledger
from app.core.database import Base, SessionLocal, engine
from app.services.analytics import build_analytics
from app.services.calendar import build_calendar
from app.services.contracts import distinct_contracts, find_overlaps
from app.services.period import build_period

D = date


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    s = SessionLocal()
    yield s
    s.close()


def raw_contract(db, bus_id, s, e, loyer=18000, label="c"):
    c = models.Contract(bus_id=bus_id, start_date=s, end_date=e, loyer=loyer, label=label)
    db.add(c)
    db.flush()
    return c


def february_with_a_move(db, copies):
    """The real case: a vehicle in Djerba until 15/02 then Sousse, with `copies` identical contracts."""
    db.add(models.Bus(id=7, name="BUS OUMARRA 303 TU 239", type="BUS", region="Sousse", sort_order=1, distance=0))
    db.add(models.BusRegionPeriod(bus_id=7, region="Djerba", effective_from=D(2025, 1, 1), effective_to=D(2025, 2, 15)))
    for i in range(copies):
        raw_contract(db, 7, D(2025, 2, 1), D(2025, 2, 28), 18000, label=f"copy{i}")
    for day in (3, 10, 20, 25):
        db.add(models.Booking(bus_id=7, date=D(2025, 2, day), type="Booking", destination="X", total=1000))
    db.commit()


# ---------------------------------------------------------------- the bug, in every view
@pytest.mark.parametrize("copies", [1, 2, 3, 5])
def test_identical_copies_never_change_what_the_calendrier_shows(db, copies):
    february_with_a_move(db, copies)
    cal = build_calendar(db, 2025, 2)
    rows = cal["buses"]
    assert [(r["region"], r["segment"]["day_from"], r["segment"]["day_to"]) for r in rows] == [("Djerba", 1, 15), ("Sousse", 16, 28)]
    assert sorted(rows[0]["days"]) == [3, 10] and sorted(rows[1]["days"]) == [20, 25]      # the days are in the right row
    assert cal["summary"]["total"]["loyer"] == 18000 and cal["summary"]["total"]["count"] == 1
    assert round(sum(r["loyer"] for r in rows), 2) == 18000


@pytest.mark.parametrize("copies", [1, 3])
def test_identical_copies_are_counted_once_in_the_analysis_and_in_any_period(db, copies):
    february_with_a_move(db, copies)
    ana = build_analytics(db, 2025, 2)["buses"]
    assert round(sum(r["loyer"] for r in ana), 2) == 18000 and len(ana) == 2
    per = build_period(db, D(2025, 2, 1), D(2025, 2, 28))
    assert per["total"]["loyer"] == 18000 and per["total"]["count"] == 1 and per["total"]["revenue"] == 4000


def test_copies_are_reported_so_somebody_cleans_them_up(db):
    february_with_a_move(db, 3)
    warns = build_calendar(db, 2025, 2)["warnings"]
    assert len(warns) == 1 and warns[0]["bus_id"] == 7 and warns[0]["kind"] == "duplicate" and "2" in warns[0]["message"]
    assert build_calendar(db, 2025, 3)["warnings"] == []                                  # other months are clean


def test_distinct_contracts_keeps_the_oldest_of_each_group_and_the_original_order(db):
    db.add(models.Bus(id=1, name="B", type="BUS", region="S", sort_order=1, distance=0))
    a = raw_contract(db, 1, D(2025, 2, 1), D(2025, 2, 28))
    b = raw_contract(db, 1, D(2025, 2, 1), D(2025, 2, 28))
    c = raw_contract(db, 1, D(2025, 3, 1), D(2025, 3, 31))
    d = raw_contract(db, 1, D(2025, 2, 1), D(2025, 2, 28), loyer=17000)      # same dates, other rent: NOT a copy
    db.commit()
    assert [x.id for x in distinct_contracts([d, c, b, a])] == [d.id, c.id, a.id]


# ---------------------------------------------------------------- refused at the door
def body(bus_id, s, e, loyer=18000):
    return schemas.ContractCreate(bus_id=bus_id, start_date=s, end_date=e, loyer=loyer, label="x")


def test_an_identical_contract_cannot_be_created_twice(db):
    db.add(models.Bus(id=1, name="B", type="BUS", region="S", sort_order=1, distance=0)); db.commit()
    create_contract(body(1, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")
    with pytest.raises(HTTPException) as e:
        create_contract(body(1, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")
    assert e.value.status_code == 409 and "existe déjà" in e.value.detail
    assert db.query(models.Contract).count() == 1


@pytest.mark.parametrize("s,e", [
    (D(2025, 2, 15), D(2025, 3, 15)),       # overlaps the end
    (D(2025, 1, 10), D(2025, 2, 1)),        # overlaps the first day only
    (D(2025, 2, 28), D(2025, 3, 10)),       # overlaps the last day only
    (D(2025, 2, 10), D(2025, 2, 12)),       # inside
    (D(2025, 1, 1), D(2025, 4, 30)),        # swallows it
])
def test_overlapping_contracts_of_one_vehicle_are_refused_with_the_conflicting_dates(db, s, e):
    db.add(models.Bus(id=1, name="B", type="BUS", region="S", sort_order=1, distance=0)); db.commit()
    create_contract(body(1, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")
    with pytest.raises(HTTPException) as e_:
        create_contract(body(1, s, e), db, _admin="t")
    assert e_.value.status_code == 409 and "01/02/2025" in e_.value.detail and "28/02/2025" in e_.value.detail


def test_back_to_back_contracts_and_other_vehicles_are_fine(db):
    for i in (1, 2):
        db.add(models.Bus(id=i, name=f"B{i}", type="BUS", region="S", sort_order=i, distance=0))
    db.commit()
    create_contract(body(1, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")
    create_contract(body(1, D(2025, 3, 1), D(2025, 3, 31)), db, _admin="t")       # starts the day after
    create_contract(body(1, D(2025, 1, 1), D(2025, 1, 31)), db, _admin="t")       # ends the day before
    create_contract(body(2, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")       # same dates, another vehicle
    assert db.query(models.Contract).count() == 4


def test_editing_a_contract_cannot_move_it_onto_another_but_other_edits_stay_possible(db):
    db.add(models.Bus(id=1, name="B", type="BUS", region="S", sort_order=1, distance=0)); db.commit()
    feb = create_contract(body(1, D(2025, 2, 1), D(2025, 2, 28)), db, _admin="t")
    mar = create_contract(body(1, D(2025, 3, 1), D(2025, 3, 31)), db, _admin="t")
    with pytest.raises(HTTPException) as e:
        update_contract(mar["contract_id"], body(1, D(2025, 2, 20), D(2025, 3, 31)), db, _admin="t")
    assert e.value.status_code == 409
    out = update_contract(mar["contract_id"], body(1, D(2025, 3, 1), D(2025, 3, 31), loyer=19000), db, _admin="t")
    assert out["loyer"] == 19000                                                    # rent edit: fine
    out = update_contract(feb["contract_id"], body(1, D(2025, 2, 1), D(2025, 2, 28), loyer=1), db, _admin="t")
    assert out["loyer"] == 1


def test_old_duplicates_can_still_have_their_rent_corrected_but_not_their_dates_moved(db):
    db.add(models.Bus(id=1, name="B", type="BUS", region="S", sort_order=1, distance=0))
    a = raw_contract(db, 1, D(2025, 2, 1), D(2025, 2, 28)); b = raw_contract(db, 1, D(2025, 2, 1), D(2025, 2, 28)); db.commit()
    assert update_contract(b.id, body(1, D(2025, 2, 1), D(2025, 2, 28), loyer=17000), db, _admin="t")["loyer"] == 17000
    with pytest.raises(HTTPException):
        update_contract(b.id, body(1, D(2025, 2, 2), D(2025, 2, 28), loyer=17000), db, _admin="t")


# ---------------------------------------------------------------- finding and removing them
def test_overlaps_are_listed_and_identical_copies_are_removed_keeping_the_oldest(db):
    february_with_a_move(db, 3)
    db.add(models.Bus(id=8, name="OTHER", type="BUS", region="S", sort_order=2, distance=0))
    x = raw_contract(db, 8, D(2025, 5, 1), D(2025, 5, 31), 100)
    y = raw_contract(db, 8, D(2025, 5, 20), D(2025, 6, 20), 100)                   # overlaps but is NOT identical
    db.commit()
    groups = list_overlaps(db)["groups"]
    assert {(g["bus_id"], g["identical"]) for g in groups} == {(7, True), (8, False)}
    ids = sorted(c.id for c in db.query(models.Contract).filter_by(bus_id=7))
    res = dedupe_contracts(db, _admin="t")
    assert res["removed"] == 2 and sorted(c.id for c in db.query(models.Contract).filter_by(bus_id=7)) == ids[:1]
    assert {x.id, y.id} == {c.id for c in db.query(models.Contract).filter_by(bus_id=8)}      # non-identical: untouched
    assert dedupe_contracts(db, _admin="t")["removed"] == 0                                  # idempotent
    assert [(g["bus_id"], g["identical"]) for g in list_overlaps(db)["groups"]] == [(8, False)]


def test_a_partial_overlap_is_reported_as_a_warning_on_the_calendrier(db):
    db.add(models.Bus(id=8, name="OTHER", type="BUS", region="S", sort_order=2, distance=0))
    raw_contract(db, 8, D(2025, 5, 1), D(2025, 5, 31), 100)
    raw_contract(db, 8, D(2025, 5, 20), D(2025, 6, 20), 100)
    db.commit()
    w = build_calendar(db, 2025, 5)["warnings"]
    assert [x["kind"] for x in w] == ["overlap"] and "OTHER" in w[0]["message"]


# ---------------------------------------------------------------- "I cannot delete it"
def test_a_duplicate_contract_can_be_deleted_with_the_register_switched_on(db):
    """The production setting: change register ON, three copies, a region split, trips, fuel."""
    ledger.ENABLED = True
    try:
        db.add(models.Bus(id=7, name="BUS OUMARRA 303 TU 239", type="BUS", region="Sousse", sort_order=1, distance=0))
        db.add(models.BusRegionPeriod(bus_id=7, region="Djerba", effective_from=D(2025, 1, 1), effective_to=D(2025, 2, 15)))
        db.add(models.FuelMonth(bus_id=7, year=2025, month=2, estimated=500, actual=None))
        ids = [raw_contract(db, 7, D(2025, 2, 1), D(2025, 2, 28)).id for _ in range(3)]
        db.add(models.Booking(bus_id=7, date=D(2025, 2, 10), type="Booking", destination="X", total=1000))
        with ledger.as_actor("hsan", "admin", "1.2.3.4"):
            db.commit()
            delete_contract(ids[2], db, _admin="hsan")
            delete_contract(ids[1], db, _admin="hsan")
        assert [c.id for c in db.query(models.Contract).all()] == [ids[0]]
        rows = build_calendar(db, 2025, 2)["buses"]
        assert [(r["region"], len(r["days"])) for r in rows] == [("Djerba", 1), ("Sousse", 0)]
        assert ledger.ERRORS["count"] == 0
    finally:
        ledger.ENABLED = False


def test_deleting_one_copy_leaves_numbers_unchanged_and_the_last_copy_removes_the_vehicle_from_the_month(db):
    february_with_a_move(db, 2)
    before = build_calendar(db, 2025, 2)["summary"]["total"]
    first = db.query(models.Contract).order_by(models.Contract.id).first()
    delete_contract(first.id, db, _admin="t")
    assert build_calendar(db, 2025, 2)["summary"]["total"] == before
    delete_contract(db.query(models.Contract).first().id, db, _admin="t")
    assert build_calendar(db, 2025, 2)["buses"] == []
