"""Tests for the minimal public /healthz response and protected details."""
from musicround.models import User, db

AUTOMATION_HEADERS = {"X-Automation-Token": "test-automation-token-for-testing"}


def _count_health_calls(monkeypatch, ok=True):
    from musicround.helpers import service_health

    calls = []

    def fake_payload(include_storage=True):
        calls.append(1)
        return {"ok": ok, "status": "ok" if ok else "degraded", "services": {
            "database": {"host": "db.internal.example", "issues": []},
        }}

    monkeypatch.setattr(service_health, "application_health_payload", fake_payload)
    return calls


def test_public_healthz_is_minimal(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "ok": True}
    assert response.headers["Cache-Control"] == "no-store"


def test_public_healthz_failure_has_no_details(client, monkeypatch):
    _count_health_calls(monkeypatch, ok=False)

    response = client.get("/healthz")

    assert response.status_code == 503
    assert response.get_json() == {"status": "degraded", "ok": False}
    assert "db.internal.example" not in response.get_data(as_text=True)


def test_public_healthz_is_cached(client, monkeypatch):
    calls = _count_health_calls(monkeypatch)

    for _ in range(5):
        assert client.get("/healthz").status_code == 200

    assert len(calls) == 1


def test_public_healthz_cache_expires(app, client, monkeypatch):
    calls = _count_health_calls(monkeypatch)
    app.config["HEALTHZ_CACHE_SECONDS"] = 0

    client.get("/healthz")
    client.get("/healthz")

    assert len(calls) == 2


def test_invalid_automation_token_gets_minimal_response(client):
    response = client.get("/healthz", headers={"X-Automation-Token": "wrong"})

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "ok": True}


def test_automation_token_gets_fresh_details(client, monkeypatch):
    calls = _count_health_calls(monkeypatch)

    first = client.get("/healthz", headers=AUTOMATION_HEADERS)
    client.get("/healthz", headers=AUTOMATION_HEADERS)

    assert first.status_code == 200
    assert first.get_json()["services"]["database"]["host"] == "db.internal.example"
    assert len(calls) == 2


def _login(client, app, is_admin):
    with app.app_context():
        user = User(username=f"health{is_admin}", email=f"health{is_admin}@example.com",
                    is_admin=is_admin)
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_admin_session_gets_details(app, client):
    _login(client, app, is_admin=True)

    data = client.get("/healthz").get_json()

    assert "services" in data


def test_non_admin_session_gets_minimal_response(app, client):
    _login(client, app, is_admin=False)

    assert client.get("/healthz").get_json() == {"status": "ok", "ok": True}
