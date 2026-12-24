"""Push notifications, end to end, without any real phone.

A small local HTTP server plays the part of the browsers' push services (Google / Apple / Mozilla).
Subscriptions use real P-256 keys like a browser would create. The app's REAL signing + encryption code
runs, and what each "phone" receives is decrypted and read back.
"""
import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from pydantic import ValidationError
from py_vapid import Vapid

from app import models
from app.controllers import push as push_ctl
from app.controllers.push import AnnounceIn, SubIn, SubKeys, notify_announce, notify_weekly, subscribe, unsubscribe
from app.core import security
from app.core.database import Base, SessionLocal, engine
from app.services import push as push_svc


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class FakePushService(BaseHTTPRequestHandler):
    received: list = []
    ANSWERS = {"/ok": 201, "/gone": 410, "/missing": 404, "/boom": 500}

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakePushService.received.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                         "body": body})
        first = "/" + self.path.split("/")[1].split("?")[0]            # /ok/xxxx -> /ok
        self.send_response(self.ANSWERS.get(first, 201))
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture()
def service():
    FakePushService.received = []
    srv = HTTPServer(("127.0.0.1", 0), FakePushService)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def vapid(monkeypatch):
    v = Vapid()
    v.generate_keys()
    raw = v.private_key.private_numbers().private_value.to_bytes(32, "big")
    pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    monkeypatch.setattr(push_svc, "VAPID_PRIVATE_KEY", b64u(raw))
    monkeypatch.setattr(push_svc, "VAPID_PUBLIC_KEY", b64u(pub))
    monkeypatch.setattr(push_svc, "_last_user_push", {})
    return v


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    s = SessionLocal()
    yield s
    s.close()


class Phone:
    """What a browser holds after the user taps the bell."""
    def __init__(self, base, path="/ok"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = f"{base}{path}/{b64u(os.urandom(6))}"
        pub = self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.sub = SubIn(endpoint=self.endpoint, keys=SubKeys(p256dh=b64u(pub), auth=b64u(self.auth)))

    def register(self, db, user="sami"):
        subscribe(self.sub, db, user=user)
        return self

    def read(self, request) -> dict:
        """Decrypt what the push service delivered to this phone."""
        return json.loads(http_ece.decrypt(request["body"], private_key=self.key, auth_secret=self.auth))


def hits(phone):
    path = "/" + phone.endpoint.split("/", 3)[3]
    return [r for r in FakePushService.received if r["path"] == path]


def announce(db, **kw):
    body = AnnounceIn(title=kw.get("title", "T"), body=kw.get("body", "B"), url=kw.get("url", "/"))
    return notify_announce(body, db, _admin="sami")


# ----------------------------------------------------------------- delivery, signing, encryption
def test_an_announcement_reaches_every_subscribed_phone_encrypted_and_readable(db, service):
    phones = [Phone(service).register(db, u) for u in ("sami", "karim", "boss")]
    res = announce(db, title="📆 Nouveau : résultats sur une période", body="Touchez « 📆 Période » — évènement été",
                   url="/?tab=calendar")
    assert (res["sent"], res["failed"], res["pruned"], res["total"]) == (3, 0, 0, 3)
    for p in phones:
        (req,) = hits(p)
        msg = p.read(req)
        assert msg == {"title": "📆 Nouveau : résultats sur une période",
                       "body": "Touchez « 📆 Période » — évènement été", "url": "/?tab=calendar"}
        assert req["headers"]["authorization"].lower().startswith("vapid ")     # signed with the server's key
        assert req["headers"]["content-encoding"] == "aes128gcm"
        assert "ttl" in req["headers"]


def test_an_encrypted_message_can_only_be_read_by_the_phone_it_was_made_for(db, service):
    a, b = Phone(service).register(db), Phone(service).register(db)
    announce(db, title="secret")
    req_a = hits(a)[0]
    assert a.read(req_a)["title"] == "secret"
    with pytest.raises(Exception):
        b.read(req_a)                                                  # another phone cannot decrypt it


def test_dead_subscriptions_are_removed_and_failures_are_counted(db, service):
    ok, gone, missing, boom = (Phone(service, p).register(db) for p in ("/ok", "/gone", "/missing", "/boom"))
    res = announce(db)
    assert (res["sent"], res["pruned"], res["failed"], res["total"]) == (1, 2, 1, 4)
    left = {s.endpoint for s in db.query(models.PushSubscription).all()}
    assert left == {ok.endpoint, boom.endpoint}                        # 410 / 404 forgotten, a 500 is kept for next time


def test_an_unreachable_push_service_is_counted_as_a_failure_not_a_crash(db):
    dead = Phone("http://127.0.0.1:9")                                 # nothing listens there
    dead.register(db)
    res = announce(db)
    assert (res["sent"], res["failed"], res["total"]) == (0, 1, 1)
    assert db.query(models.PushSubscription).count() == 1


def test_nobody_subscribed_means_zero_sent(db):
    assert announce(db) == {"sent": 0, "pruned": 0, "failed": 0, "total": 0}


def test_missing_server_keys_are_reported_not_raised(db, service, monkeypatch):
    Phone(service).register(db)
    monkeypatch.setattr(push_svc, "VAPID_PRIVATE_KEY", "")
    res = announce(db)
    assert res["sent"] == 0 and "VAPID" in res["error"] and FakePushService.received == []
    assert db.query(models.AuditLog).filter_by(method="Notification").count() == 0     # nothing was sent: nothing logged


def test_a_phone_with_a_broken_subscription_does_not_stop_the_others(db, service):
    broken = SubIn(endpoint=f"{service}/ok/broken", keys=SubKeys(p256dh="not-a-key", auth="xx"))
    subscribe(broken, db, user="x")
    good = Phone(service).register(db)
    res = announce(db)
    assert res["sent"] == 1 and res["failed"] == 1 and good.read(hits(good)[0])["title"] == "T"


# ----------------------------------------------------------------- subscribe / unsubscribe
def test_subscribing_twice_updates_the_device_instead_of_duplicating_it(db, service):
    p = Phone(service)
    p.register(db, "sami")
    p.register(db, "karim")                                            # same phone, another account logs in
    rows = db.query(models.PushSubscription).all()
    assert len(rows) == 1 and rows[0].username == "karim"


def test_unsubscribing_removes_the_device(db, service):
    p = Phone(service).register(db)
    unsubscribe(p.sub, db, user="sami")
    assert db.query(models.PushSubscription).count() == 0
    assert announce(db)["total"] == 0


# ----------------------------------------------------------------- alerts to the owner only
def test_alerts_go_only_to_the_owners_phones_and_are_throttled(db, service):
    boss = [Phone(service).register(db, "boss") for _ in range(2)]
    other = Phone(service).register(db, "sami")
    first = push_svc.send_to_users(db, ["boss"], "⚠️ Modification sensible", "sami : contrat", url="/?tab=console")
    assert first["sent"] == 2
    assert [len(hits(p)) for p in boss] == [1, 1] and hits(other) == []
    assert boss[0].read(hits(boss[0])[0])["url"] == "/?tab=console"
    assert push_svc.send_to_users(db, ["boss"], "⚠️ Modification sensible", "again")["skipped"] == "throttled"
    assert [len(hits(p)) for p in boss] == [1, 1]                       # no flood
    push_svc._last_user_push.clear()
    assert push_svc.send_to_users(db, ["boss"], "⚠️ Modification sensible", "later")["sent"] == 2


# ----------------------------------------------------------------- what an admin may send
@pytest.mark.parametrize("fields", [
    {"title": "", "body": "b"}, {"title": "t", "body": ""}, {"title": "   ", "body": "b"}, {"title": "t", "body": "\n\t"},
    {"title": "x" * 101, "body": "b"}, {"title": "t", "body": "x" * 301},
    {"title": "t", "body": "b", "url": "https://evil.example/login"}, {"title": "t", "body": "b", "url": "//evil.example"},
    {"title": "t", "body": "b", "url": "javascript:alert(1)"}, {"title": "t", "body": "b", "url": "/a b"},
    {"title": "t", "body": "b", "url": "\\\\evil"}, {"title": "t", "body": "b", "url": "/ok\nhttps://evil"},
])
def test_invalid_announcements_are_refused(fields):
    with pytest.raises(ValidationError):
        AnnounceIn(**fields)


@pytest.mark.parametrize("url", ["/", "/?tab=calendar", "/?tab=console", "/#/contrats"])
def test_links_inside_the_app_are_accepted(url):
    assert AnnounceIn(title="t", body="b", url=url).url == url


def test_texts_are_trimmed_and_the_longest_allowed_ones_work(db, service):
    p = Phone(service).register(db)
    res = announce(db, title="  " + "t" * 100 + "  ", body="b" * 300)
    assert res["sent"] == 1 and p.read(hits(p)[0])["title"] == "t" * 100


def test_only_admins_can_announce_viewers_cannot(monkeypatch):
    monkeypatch.setitem(security.USERS, "adm", {"password": "p1", "role": "admin"})
    monkeypatch.setitem(security.USERS, "vw", {"password": "p2", "role": "viewer"})
    assert security.require_admin(authorization="Bearer " + security.make_token("adm", "p1")) == "adm"
    with pytest.raises(HTTPException) as e:
        security.require_admin(authorization="Bearer " + security.make_token("vw", "p2"))
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        security.require_admin(authorization=None)
    assert e.value.status_code == 401


def test_every_announcement_is_written_in_the_journal(db, service):
    Phone(service).register(db), Phone(service).register(db)
    announce(db, title="Nouveau")
    row = db.query(models.AuditLog).filter_by(method="Notification").one()
    assert row.username == "sami" and "Nouveau" in row.detail and "2 appareil(s) sur 2" in row.detail


# ----------------------------------------------------------------- the scheduled summary
def test_the_weekly_trigger_needs_the_secret(db, service, monkeypatch):
    monkeypatch.setattr(push_svc, "NOTIFY_SECRET", "s3cret")
    p = Phone(service).register(db)
    for wrong in (None, "", "nope"):
        with pytest.raises(HTTPException) as e:
            notify_weekly(x_notify_secret=wrong, db=db)
        assert e.value.status_code == 403
    assert FakePushService.received == []
    res = notify_weekly(x_notify_secret="s3cret", db=db)
    assert res["sent"] == 1 and "Résumé" in p.read(hits(p)[0])["title"]


def test_the_weekly_trigger_is_closed_when_no_secret_is_configured(db, monkeypatch):
    monkeypatch.setattr(push_svc, "NOTIFY_SECRET", "")
    with pytest.raises(HTTPException) as e:
        notify_weekly(x_notify_secret="", db=db)
    assert e.value.status_code == 403
