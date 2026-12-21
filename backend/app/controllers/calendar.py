"""The monthly calendar (viewer) and the results over any chosen period."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..core.security import require_user
from ..core.cache import cached
from ..services.calendar import build_calendar
from ..services.period import PeriodError, build_period

# Reads require a signed-in account; writes add require_admin on top.
router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/api/calendar/{year}/{month}")
def calendar(year: int, month: int, db: Session = Depends(get_db)):
    if not (1 <= month <= 12):
        raise HTTPException(400, "Mois invalide.")
    return cached(("calendar", year, month), lambda: build_calendar(db, year, month))


@router.get("/api/calendar/period")
def calendar_period(start: date, end: date, db: Session = Depends(get_db)):
    """The Calendrier's figures (loyers, net, % per region and in total) over ANY period: contracts are
    taken for the part that falls inside the period, rent and fuel by day, trips at their own date."""
    try:
        return cached(("period", start, end), lambda: build_period(db, start, end))
    except PeriodError as e:
        raise HTTPException(422, str(e))
