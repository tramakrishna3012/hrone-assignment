"""
Test fixtures.

By default the API runs against an in-memory mongomock database, so the suite needs no
services. Set MONGO_TEST_URI (CI does, with a MongoDB 7 service) to run the same tests,
plus the aggregation-pipeline analytics tests, against a real MongoDB.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main

IST = timezone(timedelta(hours=5, minutes=30))
REAL_MONGO_URI = os.getenv("MONGO_TEST_URI")

requires_real_mongo = pytest.mark.skipif(
    not REAL_MONGO_URI, reason="needs a real MongoDB (set MONGO_TEST_URI); mongomock lacks $densify/$setWindowFields"
)


def ist_ms(year, month, day, hour, minute, second=0) -> int:
    """Epoch milliseconds for a wall-clock time in IST."""
    return int(datetime(year, month, day, hour, minute, second, tzinfo=IST).timestamp() * 1000)


@pytest.fixture()
def api(monkeypatch):
    if REAL_MONGO_URI:
        from pymongo import MongoClient

        client = MongoClient(REAL_MONGO_URI, tz_aware=True)
    else:
        import mongomock

        client = mongomock.MongoClient(tz_aware=True)
    db_name = f"attendance_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(main, "client", client)
    monkeypatch.setattr(main, "db", client[db_name])
    monkeypatch.setattr(main, "API_KEY", None)
    with TestClient(main.app) as test_client:
        yield test_client
    if REAL_MONGO_URI:
        # The app's lifespan closed `client` on shutdown, so drop the test DB with a fresh one.
        from pymongo import MongoClient

        cleanup = MongoClient(REAL_MONGO_URI)
        cleanup.drop_database(db_name)
        cleanup.close()


@pytest.fixture()
def employee(api):
    body = {
        "emp_code": "EMP0001",
        "name": "Asha Rao",
        "email": "asha@example.com",
        "department": "Engineering",
        "shift_start": "09:30",
        "shift_end": "18:30",
        "joined_on": "2025-12-01",
    }
    res = api.post("/employees", json=body)
    assert res.status_code == 201, res.text
    return body
