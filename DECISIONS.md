# DECISIONS.md

1. **Indexes.**
   - `employees: {emp_code: 1}` (unique) guarantees immutable business key uniqueness and O(1) lookups.
   - `employees: {department: 1, joined_on: 1, emp_code: 1}` accelerates department-scoped headcount filtering and pipeline `$lookup` joins.
   - `attendance_logs: {emp_code: 1, date: 1}` (unique) enforces the single-record-per-day rule and guarantees atomic race safety.
   - `attendance_logs: {date: -1, emp_code: 1}` satisfies the exact sort and pagination order for `GET /attendance` via an index scan (`IXSCAN`), avoiding in-memory sort buffer limits.
   - `attendance_logs: {emp_code: 1, punch_in: -1}` optimizes punch-out retrieval of open records.
   - *Rejected:* Standalone index on `status`, because low cardinality (5 values) yields poor selectivity compared to compound `(date, status)`.

2. **Punch-in race.**
   Two concurrent requests check employee validity and attempt `insert_one` for the same date. The compound unique index on `(emp_code, date)` guarantees atomic serialization at the storage engine (WiredTiger): the first write succeeds (returning 201), while the second fails with `DuplicateKeyError`. Our code catches this exception and returns HTTP 409 Conflict. Check-then-insert race conditions are completely eliminated.

3. **Ties.**
   The leaderboard uses MongoDB's `$setWindowFields` with `$rank` to produce standard competition ranking (e.g. 1, 2, 2, 4). Filtering is applied after ranking (`rank <= limit`). If two employees tie at the cutoff, both are returned (e.g., limit 2 yields 3 rows), sorted secondarily by `emp_code` ascending per the OpenAPI specification.

4. **Headcount.**
   The aggregation pipeline roots in `employees` rather than `attendance_logs`. It matches employees who joined on or before the month's end (`joined_on <= end_date`), performs a left outer `$lookup` on attendance logs, and applies `$unwind` with `preserveNullAndEmptyArrays: true`. Grouping by department aggregates distinct employee codes into a set, ensuring employees with zero logs are counted.

5. **One thing to change at 100x data.**
   Shard `attendance_logs` on `{emp_code: "hashed", date: 1}`. For heavy analytics, replace ad-hoc raw document scans with an event-driven incremental rollup collection (materialized daily/monthly department aggregates updated on punch events).
