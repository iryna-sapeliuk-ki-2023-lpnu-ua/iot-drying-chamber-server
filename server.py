from datetime import datetime, timezone, timedelta
from typing import Literal
import re
import sqlite3
import uuid

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

app = FastAPI(title="IoT Drying Chamber Server (Variant 22)")
DB = "iot.db"

SETPOINT = 60.0
ON_DEV = 5.0
OFF_DEV = 4.0
HOLD_SECONDS = 60.0
SEND_EVERY = 10000  
COMMAND_TTL_SECONDS = 600  


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def init_db():
    with sqlite3.connect(DB) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                ts_ms INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                received_at TEXT NOT NULL,
                metric TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL,
                source TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS device_state (
                device_id TEXT PRIMARY KEY,
                alarm_on INTEGER NOT NULL,
                deviating INTEGER NOT NULL,
                dev_start_ts_ms INTEGER,
                updated_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS commands (
                command_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                ack_at TEXT
            )
        """)


init_db()


class TelemetryEvent(BaseModel):
    schema_version: Literal[1]
    device_id: str = Field(..., min_length=1, max_length=64)
    event_id: str = Field(..., min_length=1, max_length=64)
    ts_ms: int = Field(..., ge=0)
    metric: Literal["temperature", "alarm"]
    value: float
    unit: Literal["C", "state"]
    source: Literal["simulated", "MAX31855K", "alarm_rule"]
    observed_at: str | None = None


def expire_old_commands(con: sqlite3.Connection):
    now = utc_now()
    con.execute(
        """
        UPDATE commands
        SET status = 'unknown'
        WHERE status IN ('created', 'sent') AND expires_at < ?
        """,
        (now,),
    )


def create_command(con: sqlite3.Connection, device_id: str, action: str) -> str:
    cmd_id = f"cmd-{uuid.uuid4().hex[:8]}"
    issued = datetime.now(timezone.utc)
    expires = issued + timedelta(seconds=COMMAND_TTL_SECONDS)
    con.execute(
        "INSERT INTO commands VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            cmd_id,
            device_id,
            action,
            "sent",
            issued.isoformat().replace("+00:00", "Z"),
            expires.isoformat().replace("+00:00", "Z"),
            None,
        ),
    )
    return cmd_id


def apply_rule(con: sqlite3.Connection, event: TelemetryEvent) -> dict:
    row = con.execute(
        "SELECT alarm_on, deviating, dev_start_ts_ms FROM device_state WHERE device_id = ?",
        (event.device_id,),
    ).fetchone()

    alarm_on, deviating, dev_start_ts_ms = (bool(row[0]), bool(row[1]), row[2]) if row else (False, False, None)
    action = None

    if event.metric == "temperature":
        if dev_start_ts_ms is not None and event.ts_ms < dev_start_ts_ms:
            deviating = False
            dev_start_ts_ms = None

        dev = abs(event.value - SETPOINT)
        if dev > ON_DEV:
            if not deviating:
                deviating = True
                dev_start_ts_ms = event.ts_ms
            elif dev_start_ts_ms is not None and (event.ts_ms - dev_start_ts_ms) >= HOLD_SECONDS * 1000:
                if not alarm_on:
                    alarm_on = True
                    action = "alarm_on"
        else:
            deviating = False
            dev_start_ts_ms = None
            if dev <= OFF_DEV and alarm_on:
                alarm_on = False
                action = "alarm_off"

        con.execute(
            """
            INSERT INTO device_state (device_id, alarm_on, deviating, dev_start_ts_ms, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                alarm_on = excluded.alarm_on,
                deviating = excluded.deviating,
                dev_start_ts_ms = excluded.dev_start_ts_ms,
                updated_at = excluded.updated_at
            """,
            (event.device_id, int(alarm_on), int(deviating), dev_start_ts_ms, utc_now()),
        )

    cmd_id = create_command(con, event.device_id, action) if action else None
    return {"alarm_on": alarm_on, "action": action, "command_id": cmd_id}

def ingest(event: TelemetryEvent, expected_metric: str):
    if event.metric != expected_metric:
        raise HTTPException(status_code=400, detail="Metric does not match endpoint")

    if event.metric == "temperature":
        if event.unit != "C" or not (-50.0 <= event.value <= 150.0):
            raise HTTPException(status_code=400, detail="Temperature must be in [-50, 150] C")
    elif event.metric == "alarm":
        if event.unit != "state" or event.value not in (0, 1):
            raise HTTPException(status_code=400, detail="Alarm value must be 0 or 1 with unit 'state'")

    observed = event.observed_at or utc_now()
    received = utc_now()

    with sqlite3.connect(DB) as con:
        expire_old_commands(con)
        try:
            con.execute(
                """
                INSERT INTO events (
                    event_id, schema_version, device_id, ts_ms,
                    observed_at, received_at, metric, value, unit, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.schema_version,
                    event.device_id,
                    event.ts_ms,
                    observed,
                    received,
                    event.metric,
                    event.value,
                    event.unit,
                    event.source,
                ),
            )
        except sqlite3.IntegrityError:
            return {"status": "duplicate", "event_id": event.event_id}

        rule_result = apply_rule(con, event)
        return {
            "status": "stored",
            "event_id": event.event_id,
            "received_at": received,
            **rule_result,
        }


@app.post("/temperature")
def post_temperature(event: TelemetryEvent):
    return ingest(event, "temperature")


@app.post("/alarm")
def post_alarm(event: TelemetryEvent):
    return ingest(event, "alarm")


@app.get("/api/devices/{device_id}/latest")
def get_latest(device_id: str):
    with sqlite3.connect(DB) as con:
        con.row_factory = sqlite3.Row
        expire_old_commands(con)
        ev = con.execute(
            "SELECT * FROM events WHERE device_id = ? ORDER BY received_at DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        st = con.execute(
            "SELECT * FROM device_state WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        return {
            "device_id": device_id,
            "latest_event": dict(ev) if ev else None,
            "state": dict(st) if st else None,
        }


@app.get("/api/devices/{device_id}/events")
def get_events(device_id: str, limit: int = Query(30, ge=1, le=100)):
    with sqlite3.connect(DB) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT * FROM (
                SELECT * FROM events
                WHERE device_id = ?
                ORDER BY received_at DESC
                LIMIT ?
            ) ORDER BY received_at ASC
            """,
            (device_id, limit),
        ).fetchall()
        return {"device_id": device_id, "count": len(rows), "events": [dict(r) for r in rows]}


@app.get("/mute/{command_id}")
def issue_mute(command_id: str, device_id: str = "uno1-max31855"):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,15}", command_id):
        raise HTTPException(status_code=400, detail="Invalid command_id")
    with sqlite3.connect(DB) as con:
        expire_old_commands(con)
        existing = con.execute(
            "SELECT status FROM commands WHERE command_id = ?", (command_id,)
        ).fetchone()
        if existing:
            return {"command_id": command_id, "status": "duplicate", "current_status": existing[0]}
        issued = datetime.now(timezone.utc)
        expires = issued + timedelta(seconds=COMMAND_TTL_SECONDS)
        con.execute(
            "INSERT INTO commands VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                command_id,
                device_id,
                "mute",
                "sent",
                issued.isoformat().replace("+00:00", "Z"),
                expires.isoformat().replace("+00:00", "Z"),
                None,
            ),
        )
    return {"command_id": command_id, "status": "sent"}


@app.post("/api/commands/{command_id}/ack")
def ack_command(command_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,15}", command_id):
        raise HTTPException(status_code=400, detail="Invalid command_id")
    with sqlite3.connect(DB) as con:
        expire_old_commands(con)
        row = con.execute(
            "SELECT status FROM commands WHERE command_id = ?", (command_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Command not found")
        if row[0] == "applied":
            return {"command_id": command_id, "status": "duplicate"}
        if row[0] == "unknown":
            return {"command_id": command_id, "status": "unknown"}
        now = utc_now()
        con.execute(
            "UPDATE commands SET status = 'applied', ack_at = ? WHERE command_id = ?",
            (now, command_id),
        )
    return {"command_id": command_id, "status": "applied", "ack_at": now}


@app.get("/api/commands")
def list_commands():
    with sqlite3.connect(DB) as con:
        con.row_factory = sqlite3.Row
        expire_old_commands(con)
        rows = con.execute("SELECT * FROM commands ORDER BY issued_at DESC").fetchall()
        return {"commands": [dict(r) for r in rows]}


@app.get("/")
def health():
    return {"status": "ok", "service": "IoT Drying Chamber Server (Variant 22)", "docs": "/docs"}
