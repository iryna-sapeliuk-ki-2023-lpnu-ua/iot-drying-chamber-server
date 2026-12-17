import sqlite3
from datetime import datetime, timezone, timedelta

import pytest
from fastapi.testclient import TestClient

import server


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Створює ізольовану тимчасову БД для кожного тесту і повертає TestClient."""
    test_db = str(tmp_path / "test_iot.db")
    monkeypatch.setattr(server, "DB", test_db)
    server.init_db()
    return TestClient(server.app)


def make_temp_event(event_id: str, ts_ms: int, value: float, device_id: str = "uno1-max31855"):
    return {
        "schema_version": 1,
        "device_id": device_id,
        "event_id": event_id,
        "ts_ms": ts_ms,
        "metric": "temperature",
        "value": value,
        "unit": "C",
        "source": "simulated",
    }


def test_health(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_post_temperature_stored_and_duplicate(client):
    ev = make_temp_event("evt-1", 1000, 60.0)
    r1 = client.post("/temperature", json=ev)
    assert r1.status_code == 200
    assert r1.json()["status"] == "stored"

    r2 = client.post("/temperature", json=ev)
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"


def test_validation_errors(client):
    bad_temp = make_temp_event("evt-bad-1", 1000, 200.0)
    assert client.post("/temperature", json=bad_temp).status_code == 400

    wrong_metric = make_temp_event("evt-bad-2", 1000, 1.0)
    wrong_metric["metric"] = "alarm"
    wrong_metric["unit"] = "state"
    assert client.post("/temperature", json=wrong_metric).status_code == 400

    bad_alarm = {
        "schema_version": 1,
        "device_id": "uno1-max31855",
        "event_id": "evt-bad-3",
        "ts_ms": 1000,
        "metric": "alarm",
        "value": 5,
        "unit": "state",
        "source": "alarm_rule",
    }
    assert client.post("/alarm", json=bad_alarm).status_code == 400


def test_alarm_rule_on_after_hold_and_off_with_hysteresis(client):
    r1 = client.post("/temperature", json=make_temp_event("e1", 1000, 68.0)).json()
    assert r1["alarm_on"] is False
    assert r1["action"] is None

    r2 = client.post("/temperature", json=make_temp_event("e2", 7000, 69.0)).json()
    assert r2["alarm_on"] is True
    assert r2["action"] == "alarm_on"
    assert r2["command_id"] is not None

    r3 = client.post("/temperature", json=make_temp_event("e3", 9000, 64.5)).json()
    assert r3["alarm_on"] is True
    assert r3["action"] is None

    r4 = client.post("/temperature", json=make_temp_event("e4", 11000, 63.0)).json()
    assert r4["alarm_on"] is False
    assert r4["action"] == "alarm_off"


def test_chronology_reset_on_device_restart(client):
    r1 = client.post("/temperature", json=make_temp_event("r1", 50000, 70.0)).json()
    assert r1["alarm_on"] is False

    r2 = client.post("/temperature", json=make_temp_event("r2", 1000, 70.0)).json()
    assert r2["alarm_on"] is False

    r3 = client.post("/temperature", json=make_temp_event("r3", 4000, 70.0)).json()
    assert r3["alarm_on"] is False

    r4 = client.post("/temperature", json=make_temp_event("r4", 7000, 70.0)).json()
    assert r4["alarm_on"] is True


def test_latest_and_events_sort_by_received_at(client):
    client.post("/temperature", json=make_temp_event("old", 90000, 61.0))
    client.post("/temperature", json=make_temp_event("new", 1000, 62.0))

    latest = client.get("/api/devices/uno1-max31855/latest").json()
    assert latest["latest_event"]["event_id"] == "new"

    events = client.get("/api/devices/uno1-max31855/events?limit=10").json()
    assert events["count"] == 2
    assert [e["event_id"] for e in events["events"]] == ["old", "new"]


def test_mute_command_and_duplicate(client):
    r1 = client.get("/mute/cmd-t1")
    assert r1.status_code == 200
    assert r1.json()["status"] == "sent"

    r2 = client.get("/mute/cmd-t1")
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"


def test_ack_command_applied_and_duplicate(client):
    client.get("/mute/cmd-t2")

    r1 = client.post("/api/commands/cmd-t2/ack")
    assert r1.status_code == 200
    assert r1.json()["status"] == "applied"
    assert r1.json()["ack_at"] is not None

    r2 = client.post("/api/commands/cmd-t2/ack")
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"


def test_ack_expired_command(client):
    client.get("/mute/cmd-exp")

    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    with sqlite3.connect(server.DB) as con:
        con.execute("UPDATE commands SET expires_at = ? WHERE command_id = ?", (past, "cmd-exp"))

    r = client.post("/api/commands/cmd-exp/ack")
    assert r.status_code == 200
    assert r.json()["status"] == "expired"


def test_ack_not_found(client):
    r = client.post("/api/commands/no-such-cmd/ack")
    assert r.status_code == 404
