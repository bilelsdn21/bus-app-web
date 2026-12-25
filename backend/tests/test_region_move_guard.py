"""'Déplacer' must refuse a move that changes nothing (the vehicle is already there), and only that.

Real case (BUS OUMARRA 303 TU 239): "moving" a vehicle already in Sousse to Sousse on 16/02 created two
redundant Sousse periods and pinned its whole earlier history to Sousse, which confused the user.
"""
from datetime import date

import pytest
from fastapi import HTTPException

from app import models, schemas
from app.controllers.buses import assign_region, move_region, update_bus
from app.core.database import Base, SessionLocal, engine
from app.services.lookups import norm_region, region_on, region_periods_by_bus
from app.services.regions import NoRegionChange, assign_region_range, record_move

D = date


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    s = SessionLocal()
    yield s
    s.close()


def vehicle(db, region="Sousse"):
    b = models.Bus(id=1, name="BUS OUMARRA 303 TU 239", type="BUS", region=region, sort_order=1, distance=0)
    db.add(b)
    db.add(models.Contract(bus_id=1, start_date=D(2025, 1, 1), end_date=D(2025, 2, 28), loyer=100))
    db.commit()
    return b


def periods(db):
    return [(p.region, p.effective_from, p.effective_to)
            for p in db.query(models.BusRegionPeriod).order_by(models.BusRegionPeriod.effective_from)]


def where(db, bus, day):
    return norm_region(region_on(bus, day, region_periods_by_bus(db)))


# ----------------------------------------------------------------- refused: nothing would change
def test_moving_a_vehicle_to_the_region_it_is_already_in_is_refused_and_creates_nothing(db):
    bus = vehicle(db, "Sousse")
    with pytest.raises(NoRegionChange, match="déjà à Sousse"):
        record_move(db, bus, "Sousse", D(2025, 2, 16), "t")
    db.rollback()
    assert periods(db) == []


@pytest.mark.parametrize("spelling", ["Sousse", "sousse ", " SOUSSE", "Sousse  "])
def test_spelling_differences_do_not_dodge_the_guard(db, spelling):
    bus = vehicle(db, "Sousse")
    with pytest.raises(NoRegionChange):
        record_move(db, bus, spelling, D(2025, 2, 16), "t")


def test_the_exact_real_state_djerba_until_15_02_then_sousse_cannot_be_re_moved_to_sousse(db):
    bus = vehicle(db, "Sousse")
    db.add(models.BusRegionPeriod(bus_id=1, region="Djerba", effective_from=D(2025, 1, 1), effective_to=D(2025, 2, 15)))
    db.commit()
    assert (where(db, bus, D(2025, 2, 15)), where(db, bus, D(2025, 2, 16))) == ("Djerba", "Sousse")
    with pytest.raises(NoRegionChange):
        record_move(db, bus, "Sousse", D(2025, 2, 16), "t")


def test_already_moved_by_an_open_period_is_also_a_no_op(db):
    bus = vehicle(db, "Djerba")
    db.add(models.BusRegionPeriod(bus_id=1, region="Sousse", effective_from=D(2025, 1, 1), effective_to=D(2025, 2, 10)))
    db.add(models.BusRegionPeriod(bus_id=1, region="Djerba", effective_from=D(2025, 2, 11), effective_to=None))
    db.commit()
    for day in (D(2025, 2, 11), D(2025, 2, 16), D(2025, 6, 1)):
        with pytest.raises(NoRegionChange):
            record_move(db, bus, "Djerba", day, "t")


# ----------------------------------------------------------------- still allowed: something changes
def test_a_real_move_still_works(db):
    bus = vehicle(db, "Sousse")
    record_move(db, bus, "Djerba", D(2025, 2, 16), "t")
    db.commit()
    assert where(db, bus, D(2025, 2, 15)) == "Sousse" and where(db, bus, D(2025, 2, 16)) == "Djerba"
    assert bus.region == "Djerba"


def test_moving_back_to_the_previous_region_later_is_a_real_move(db):
    bus = vehicle(db, "Sousse")
    record_move(db, bus, "Djerba", D(2025, 2, 10), "t"); db.commit()
    record_move(db, bus, "Sousse", D(2025, 2, 20), "t"); db.commit()
    assert [where(db, bus, D(2025, 2, d)) for d in (9, 10, 19, 20)] == ["Sousse", "Djerba", "Djerba", "Sousse"]


def test_cancelling_a_planned_future_move_is_not_a_no_op(db):
    """Vehicle is in Sousse and a move to Djerba is planned for 01/03: 'move to Sousse' erases that plan."""
    bus = vehicle(db, "Sousse")
    db.add(models.BusRegionPeriod(bus_id=1, region="Djerba", effective_from=D(2025, 3, 1), effective_to=None))
    db.commit()
    assert where(db, bus, D(2025, 3, 5)) == "Djerba"
    record_move(db, bus, "Sousse", D(2025, 2, 16), "t"); db.commit()
    assert where(db, bus, D(2025, 3, 5)) == "Sousse"


def test_a_period_that_ends_before_the_vehicle_falls_back_to_another_region_is_not_a_no_op(db):
    """In Sousse on the move date but only until 28/02, then it falls back to the current region (Djerba)."""
    bus = vehicle(db, "Djerba")
    db.add(models.BusRegionPeriod(bus_id=1, region="Sousse", effective_from=D(2025, 1, 1), effective_to=D(2025, 2, 28)))
    db.commit()
    assert where(db, bus, D(2025, 2, 16)) == "Sousse" and where(db, bus, D(2025, 3, 5)) == "Djerba"
    record_move(db, bus, "Sousse", D(2025, 2, 16), "t"); db.commit()
    assert where(db, bus, D(2025, 3, 5)) == "Sousse"                 # it really changed something


def test_a_stale_current_region_field_can_still_be_corrected_by_a_move(db):
    """The vehicle's periods say Djerba now but its 'current region' field still says Sousse: a move fixes it."""
    bus = vehicle(db, "Sousse")
    db.add(models.BusRegionPeriod(bus_id=1, region="Djerba", effective_from=D(2025, 1, 1), effective_to=None))
    db.commit()
    record_move(db, bus, "Djerba", D(2025, 1, 1), "t"); db.commit()
    assert bus.region == "Djerba"


# ----------------------------------------------------------------- what the user sees (HTTP answers)
def test_the_move_endpoint_answers_409_with_a_clear_message(db):
    vehicle(db, "Sousse")
    with pytest.raises(HTTPException) as e:
        move_region(schemas.RegionMoveIn(bus_id=1, region="Sousse", moved_on=D(2025, 2, 16)), db, _admin="t")
    assert e.value.status_code == 409
    assert "déjà à Sousse" in e.value.detail and "16/02/2025" in e.value.detail and "Changer sur une période" in e.value.detail
    assert periods(db) == []


def test_the_vehicle_form_and_the_open_ended_assign_tool_get_the_same_refusal(db):
    vehicle(db, "Sousse")
    with pytest.raises(HTTPException) as e:
        assign_region(schemas.RegionAssignIn(bus_id=1, region="Sousse", date_from=D(2025, 2, 16), date_to=None), db, _admin="t")
    assert e.value.status_code == 409
    assert periods(db) == []


def test_changing_a_vehicles_region_in_its_form_to_the_same_one_is_not_even_a_move(db):
    """Editing other fields with the region unchanged must keep working (no date asked, nothing created)."""
    vehicle(db, "Sousse")
    out = update_bus(1, schemas.BusCreate(name="BUS OUMARRA 303 TU 239", plate="1", type="BUS", region="Sousse", distance=5), db, _admin="t")
    assert out.distance == 5 and periods(db) == []


def test_a_closed_window_assignment_is_unchanged_by_the_guard(db):
    """'Changer sur une période' with an end date keeps working (the preview already says when nothing changes)."""
    bus = vehicle(db, "Sousse")
    assign_region_range(db, bus, "Djerba", D(2025, 1, 1), D(2025, 2, 15), "t"); db.commit()
    assert periods(db) == [("Djerba", D(2025, 1, 1), D(2025, 2, 15))]


# ----------------------------------------------------------------- a second bug found while testing the guard
@pytest.mark.parametrize("target", ["Tunis", "Sousse", "Djerba"])
def test_moving_on_the_exact_date_an_existing_period_starts_no_longer_crashes(db, target):
    """The database refuses two periods starting the same day: the superseded one must be removed first.
    (For "Djerba" the vehicle's current-region field is stale, so the move goes through and repairs it.)"""
    bus = vehicle(db, "Sousse")
    db.add(models.BusRegionPeriod(bus_id=1, region="Djerba", effective_from=D(2025, 3, 1), effective_to=None))
    db.commit()
    record_move(db, bus, target, D(2025, 3, 1), "t")
    db.commit()
    assert where(db, bus, D(2025, 3, 1)) == target and where(db, bus, D(2025, 6, 1)) == target
    starts = [p[1] for p in periods(db)]
    assert len(starts) == len(set(starts))                   # never two periods starting the same day
