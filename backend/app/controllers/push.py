"""Push notification endpoints: opt-in/out, weekly trigger, admin test."""
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..core.security import require_user, require_admin
from .. import models
from ..services import push as push_svc
from ..services.audit import log_action

router = APIRouter()


class SubKeys(BaseModel):
    p256dh: str
    auth: str


class SubIn(BaseModel):
    endpoint: str
    keys: SubKeys


@router.get("/api/push/key")
def push_key(_user: str = Depends(require_user)):
    """VAPID public key the browser needs to subscribe. Not a secret, but only
    signed-in accounts ever need it — no reason to hand it to anonymous callers."""
    return {"key": push_svc.VAPID_PUBLIC_KEY}


@router.post("/api/push/subscribe")
def subscribe(body: SubIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    existing = db.query(models.PushSubscription).filter(models.PushSubscription.endpoint == body.endpoint).first()
    if existing:
        existing.p256dh = body.keys.p256dh; existing.auth = body.keys.auth; existing.username = user
    else:
        db.add(models.PushSubscription(endpoint=body.endpoint, p256dh=body.keys.p256dh,
                                       auth=body.keys.auth, username=user))
    db.commit()
    return {"ok": True}


@router.post("/api/push/unsubscribe")
def unsubscribe(body: SubIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    db.query(models.PushSubscription).filter(models.PushSubscription.endpoint == body.endpoint).delete()
    db.commit()
    return {"ok": True}


@router.post("/api/notify/weekly")
def notify_weekly(x_notify_secret: str = Header(None), db: Session = Depends(get_db)):
    """Called by the scheduled job. Sends the current-month summary to everyone."""
    if not push_svc.NOTIFY_SECRET or x_notify_secret != push_svc.NOTIFY_SECRET:
        raise HTTPException(403, "Secret invalide.")
    title, body = push_svc.build_month_summary(db)
    return push_svc.send_to_all(db, title, body, url="/")


@router.post("/api/notify/test")
def notify_test(db: Session = Depends(get_db), _admin: str = Depends(require_admin)):
    """Admin-only: send the month summary right now to verify it works."""
    title, body = push_svc.build_month_summary(db)
    return push_svc.send_to_all(db, title, body, url="/")


class AnnounceIn(BaseModel):
    title: str = Field(max_length=100)
    body: str = Field(max_length=300)
    url: str = "/"                      # where a tap opens the app: a path INSIDE the app only

    @field_validator("title", "body", mode="before")
    @classmethod
    def _trim_and_not_blank(cls, v):
        # trimmed BEFORE the length limits apply, so a stray space never makes a valid text "too long"
        v = v.strip() if isinstance(v, str) else v
        if not v:
            raise ValueError("Le titre et le message ne peuvent pas être vides.")
        return v

    @field_validator("url")
    @classmethod
    def _inside_the_app(cls, v: str) -> str:
        # a notification that opens an outside address would be a phishing tool in a stolen admin session
        v = (v or "/").strip()
        if not v.startswith("/") or v.startswith("//") or "\\" in v or any(c in v for c in "\r\n\t "):
            raise ValueError("Le lien doit être un chemin de l'application (ex. /?tab=calendar).")
        return v


@router.post("/api/notify/announce")
def notify_announce(body: AnnounceIn, db: Session = Depends(get_db), _admin: str = Depends(require_admin)):
    """Admin-only: send a custom announcement to everyone. `url` deep-links the app (e.g. /?tab=analytics)."""
    res = push_svc.send_to_all(db, body.title, body.body, url=body.url)
    if "error" not in res:
        log_action(db, _admin, "Notification",
                   f"Annonce « {body.title} » envoyée à {res['sent']} appareil(s) sur {res['total']}")
        db.commit()
    return res
