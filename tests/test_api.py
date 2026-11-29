"""API tests: employees, punch-in/out, regularization audit trail and API-key auth."""
import app.main as main
from tests.conftest import ist_ms, requires_real_mongo


def test_health(api):
    assert api.get("/health").json() == {"status": "ok"}


def test_duplicate_employee_is_409(api, employee):
    res = api.post("/employees", json=employee)
    assert res.status_code == 409


def test_employee_validation(api):
    res = api.post("/employees", json={"emp_code": "bad", "name": "x", "email": "x@example.com",
                                       "department": "Ops", "joined_on": "2025-01-01"})
    assert res.status_code == 422


def test_punch_in_out_computes_derived_fields(api, employee):
    res = api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 9, 45)})
    assert res.status_code == 201, res.text
    rec = res.json()
    assert rec["date"] == "2026-01-05" and rec["late_minutes"] == 15 and rec["punch_out"] is None

    # second punch-in on the same attendance date is rejected
    again = api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 10, 0)})
    assert again.status_code == 409

    out = api.post("/attendance/punch-out", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 19, 5)})
    assert out.status_code == 200, out.text
    rec = out.json()
    assert rec["work_hours"] == 9.33 and rec["overtime_minutes"] == 35 and rec["half_day"] is False

    twice = api.post("/attendance/punch-out", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 19, 10)})
    assert twice.status_code == 409


def test_punch_out_must_follow_punch_in(api, employee):
    api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 9, 30)})
    res = api.post("/attendance/punch-out", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 6, 10, 0)})
    assert res.status_code == 422  # more than 24h after punch-in


def test_regularization_appends_audit_history(api, employee):
    api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 9, 45)})
    res = api.patch(
        "/attendance/EMP0001/2026-01-05",
        json={"reason": "Badge reader outage", "regularized_by": "hr.admin", "punch_in": ist_ms(2026, 1, 5, 9, 30)},
    )
    assert res.status_code == 200, res.text
    rec = res.json()
    assert rec["late_minutes"] == 0
    assert len(rec["history"]) == 1
    entry = rec["history"][0]
    assert entry["by"] == "hr.admin" and entry["reason"] == "Badge reader outage"
    assert entry["changes"]["punch_in"]["to"] == ist_ms(2026, 1, 5, 9, 30)


def test_absent_with_punch_times_is_rejected(api, employee):
    api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 9, 45)})
    res = api.patch(
        "/attendance/EMP0001/2026-01-05",
        json={"reason": "Marked absent", "regularized_by": "hr", "status": "ABSENT", "punch_in": ist_ms(2026, 1, 5, 9, 30)},
    )
    assert res.status_code == 422


def test_api_key_guards_write_endpoints_when_configured(api, employee, monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "test-key")
    body = {"emp_code": "EMP0002", "name": "Ravi", "email": "ravi@example.com",
            "department": "Ops", "joined_on": "2025-12-01"}

    assert api.post("/employees", json=body).status_code == 401
    assert api.post("/employees", json=body, headers={"X-API-Key": "wrong"}).status_code == 401
    assert api.post("/employees", json=body, headers={"X-API-Key": "test-key"}).status_code == 201
    # reads stay public
    assert api.get("/employees").status_code == 200
    assert api.get("/admin/explain/attendance_list").status_code == 401


@requires_real_mongo
def test_monthly_analytics_pipeline(api, employee):
    api.post("/attendance/punch-in", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 9, 45)})
    api.post("/attendance/punch-out", json={"emp_code": "EMP0001", "punched_at": ist_ms(2026, 1, 5, 19, 5)})
    res = api.get("/analytics/employees/EMP0001/monthly", params={"month": "2026-01"})
    assert res.status_code == 200, res.text
