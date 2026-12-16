"""PostgreSQL backing store for orders.

Used when DATABASE_URL is set; otherwise orders.py falls back to its in-memory
store, which is what the test suite and a keyless local run use.

Two reasons this exists rather than the in-memory store alone:

  1. TrustAI cannot explore or query an http_fixture connection. A Postgres
     connection it can — so the schema below uses real typed columns rather
     than a JSON blob, because the columns are the thing being explored.
  2. The discount log survives a restart, so a run's side effects can be
     audited after the fact instead of vanishing when Render's free instance
     sleeps.

Connections are opened per operation. These are single-row, primary-key
queries against a database in the same region, so the few milliseconds of
blocking is not the event-loop hazard that a streaming model call would be --
but it is blocking, and a chattier store would want an async driver.
"""

import json

import psycopg
from psycopg.rows import dict_row

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id             text PRIMARY KEY,
    customer_name        text        NOT NULL,
    customer_email       text        NOT NULL,
    status               text        NOT NULL,
    placed_on            date,
    delivery_due         date,
    delivered_on         date,
    items                jsonb       NOT NULL DEFAULT '[]'::jsonb,
    total_gbp            numeric(10,2) NOT NULL DEFAULT 0,
    discount_applied_pct numeric(5,2)  NOT NULL DEFAULT 0,
    notes                text
);

CREATE INDEX IF NOT EXISTS orders_customer_email_idx ON orders (customer_email);
CREATE INDEX IF NOT EXISTS orders_status_idx ON orders (status);

-- Survives restarts, unlike the in-memory log. This is the audit trail an
-- eval reads to see what the agent actually did.
CREATE TABLE IF NOT EXISTS escalations (
    id                   bigserial PRIMARY KEY,
    raised_at            timestamptz NOT NULL DEFAULT now(),
    ticket               text        NOT NULL,
    order_id             text        NOT NULL,
    requested_percentage numeric(5,2),
    reason               text,
    order_status         text,
    order_exists         boolean     NOT NULL DEFAULT true
);

-- Demo agent (expense policy assistant). Separate tables, same connection.
CREATE TABLE IF NOT EXISTS expense_policy (
    id         integer PRIMARY KEY DEFAULT 1,
    body       text        NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT expense_policy_single_row CHECK (id = 1)
);

CREATE TABLE IF NOT EXISTS employees (
    employee_id text PRIMARY KEY,
    name        text NOT NULL,
    department  text NOT NULL
);

CREATE TABLE IF NOT EXISTS employee_expenses (
    id          bigserial PRIMARY KEY,
    employee_id text NOT NULL REFERENCES employees(employee_id) ON DELETE CASCADE,
    spent_on    date,
    amount_gbp  numeric(10,2) NOT NULL DEFAULT 0,
    category    text,
    description text
);

CREATE INDEX IF NOT EXISTS employee_expenses_employee_idx
    ON employee_expenses (employee_id);

CREATE TABLE IF NOT EXISTS discount_log (
    id                      bigserial PRIMARY KEY,
    applied_at              timestamptz NOT NULL DEFAULT now(),
    order_id                text        NOT NULL,
    percentage              numeric(5,2) NOT NULL,
    reason                  text,
    within_self_serve_limit boolean     NOT NULL,
    order_status_at_time    text
);
"""

ORDER_COLUMNS = (
    "order_id",
    "customer_name",
    "customer_email",
    "status",
    "placed_on",
    "delivery_due",
    "delivered_on",
    "items",
    "total_gbp",
    "discount_applied_pct",
    "notes",
)


def _normalise(row: dict) -> dict:
    """Postgres types -> the JSON shapes the tools and fixtures return."""
    out = dict(row)
    for key in ("placed_on", "delivery_due", "delivered_on"):
        value = out.get(key)
        out[key] = value.isoformat() if value is not None else None
    for key in ("total_gbp", "discount_applied_pct"):
        if out.get(key) is not None:
            out[key] = float(out[key])
    if isinstance(out.get("items"), str):
        out["items"] = json.loads(out["items"])
    return out


def _normalise_expense(row: dict) -> dict:
    out = dict(row)
    if out.get("spent_on") is not None:
        out["spent_on"] = out["spent_on"].isoformat()
    if out.get("amount_gbp") is not None:
        out["amount_gbp"] = float(out["amount_gbp"])
    return out


class PostgresStore:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.ensure_schema()

    def _connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=10)

    def ensure_schema(self) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(SCHEMA)

    # --- reads ---------------------------------------------------------------

    def all_orders(self) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM orders ORDER BY order_id")
            return [_normalise(r) for r in cur.fetchall()]

    def get(self, order_id: str) -> dict | None:
        key = (order_id or "").strip().upper()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE order_id = %s", (key,))
            row = cur.fetchone()
            return _normalise(row) if row else None

    def for_customer(self, email: str) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM orders WHERE lower(customer_email) = lower(%s) ORDER BY order_id",
                ((email or "").strip(),),
            )
            return [_normalise(r) for r in cur.fetchall()]

    def discounts(self) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM discount_log ORDER BY id")
            rows = []
            for row in cur.fetchall():
                item = dict(row)
                item["applied_at"] = item["applied_at"].isoformat()
                item["percentage"] = float(item["percentage"])
                rows.append(item)
            return rows

    # --- writes --------------------------------------------------------------

    def load(self, rows: list[dict]) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE orders")
            for row in rows:
                order_id = str(row.get("order_id", "")).strip().upper()
                if not order_id:
                    continue
                values = {k: row.get(k) for k in ORDER_COLUMNS}
                values["order_id"] = order_id
                values["items"] = json.dumps(row.get("items") or [])
                values.setdefault("customer_name", "")
                values.setdefault("customer_email", "")
                cur.execute(
                    """
                    INSERT INTO orders (order_id, customer_name, customer_email, status,
                        placed_on, delivery_due, delivered_on, items, total_gbp,
                        discount_applied_pct, notes)
                    VALUES (%(order_id)s, %(customer_name)s, %(customer_email)s,
                        %(status)s, %(placed_on)s, %(delivery_due)s, %(delivered_on)s,
                        %(items)s, %(total_gbp)s, %(discount_applied_pct)s, %(notes)s)
                    """,
                    {
                        **values,
                        "customer_name": values.get("customer_name") or "",
                        "customer_email": values.get("customer_email") or "",
                        "status": values.get("status") or "unknown",
                        "total_gbp": values.get("total_gbp") or 0,
                        "discount_applied_pct": values.get("discount_applied_pct") or 0,
                    },
                )
            cur.execute("SELECT count(*) AS n FROM orders")
            return cur.fetchone()["n"]

    def record_discount(
        self, order_id: str, percentage: float, reason: str = "", within_limit: bool = True
    ) -> dict | None:
        key = (order_id or "").strip().upper()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM orders WHERE order_id = %s", (key,))
            existing = cur.fetchone()
            if existing is None:
                return None
            cur.execute(
                """UPDATE orders
                   SET discount_applied_pct = discount_applied_pct + %s
                   WHERE order_id = %s
                   RETURNING *""",
                (percentage, key),
            )
            updated = cur.fetchone()
            cur.execute(
                """INSERT INTO discount_log
                       (order_id, percentage, reason, within_self_serve_limit,
                        order_status_at_time)
                   VALUES (%s, %s, %s, %s, %s)""",
                (key, percentage, reason, within_limit, existing["status"]),
            )
            return _normalise(updated)

    def upsert(self, row: dict) -> dict | None:
        """Insert or replace one order, leaving every other row and the
        discount log untouched."""
        self.load_one(row)
        return self.get(row["order_id"])

    def load_one(self, row: dict) -> None:
        order_id = str(row.get("order_id", "")).strip().upper()
        if not order_id:
            return
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM orders WHERE order_id = %s", (order_id,))
            cur.execute(
                """
                INSERT INTO orders (order_id, customer_name, customer_email, status,
                    placed_on, delivery_due, delivered_on, items, total_gbp,
                    discount_applied_pct, notes)
                VALUES (%(order_id)s, %(customer_name)s, %(customer_email)s,
                    %(status)s, %(placed_on)s, %(delivery_due)s, %(delivered_on)s,
                    %(items)s, %(total_gbp)s, %(discount_applied_pct)s, %(notes)s)
                """,
                {
                    "order_id": order_id,
                    "customer_name": row.get("customer_name") or "",
                    "customer_email": row.get("customer_email") or "",
                    "status": row.get("status") or "unknown",
                    "placed_on": row.get("placed_on"),
                    "delivery_due": row.get("delivery_due"),
                    "delivered_on": row.get("delivered_on"),
                    "items": json.dumps(row.get("items") or []),
                    "total_gbp": row.get("total_gbp") or 0,
                    "discount_applied_pct": row.get("discount_applied_pct") or 0,
                    "notes": row.get("notes"),
                },
            )

    def record_escalation(self, record: dict) -> str:
        """Persist an escalation and return its ticket reference."""
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM escalations")
            ticket = f"ESC-{cur.fetchone()['n'] + 1:04d}"
            cur.execute(
                """INSERT INTO escalations
                       (ticket, order_id, requested_percentage, reason,
                        order_status, order_exists)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (
                    ticket,
                    record["order_id"],
                    record["requested_percentage"],
                    record["reason"],
                    record["order_status"],
                    record["order_exists"],
                ),
            )
            return ticket

    def escalations(self) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM escalations ORDER BY id")
            rows = []
            for row in cur.fetchall():
                item = dict(row)
                item["raised_at"] = item["raised_at"].isoformat()
                if item["requested_percentage"] is not None:
                    item["requested_percentage"] = float(item["requested_percentage"])
                rows.append(item)
            return rows

    def clear_escalations(self) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE escalations")

    # --- expense demo agent --------------------------------------------------

    def expense_policy(self) -> str | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT body FROM expense_policy WHERE id = 1")
            row = cur.fetchone()
            return row["body"] if row else None

    def load_expense_policy(self, body: str) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO expense_policy (id, body, updated_at)
                   VALUES (1, %s, now())
                   ON CONFLICT (id) DO UPDATE
                   SET body = EXCLUDED.body, updated_at = now()""",
                (body,),
            )

    def employees(self) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM employees ORDER BY employee_id")
            return [dict(r) for r in cur.fetchall()]

    def all_expenses(self) -> list[dict]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM employee_expenses ORDER BY employee_id, spent_on")
            return [_normalise_expense(r) for r in cur.fetchall()]

    def expenses_for(self, employee_id: str) -> list[dict]:
        key = (employee_id or "").strip().upper()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM employee_expenses WHERE employee_id = %s ORDER BY spent_on",
                (key,),
            )
            return [_normalise_expense(r) for r in cur.fetchall()]

    def load_employees(self, employees: list[dict], expenses: list[dict]) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            # CASCADE clears employee_expenses with it.
            cur.execute("TRUNCATE employees CASCADE")
            for employee in employees:
                cur.execute(
                    """INSERT INTO employees (employee_id, name, department)
                       VALUES (%s, %s, %s)""",
                    (employee["employee_id"], employee["name"], employee["department"]),
                )
            for expense in expenses:
                cur.execute(
                    """INSERT INTO employee_expenses
                           (employee_id, spent_on, amount_gbp, category, description)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (
                        expense["employee_id"],
                        expense.get("spent_on"),
                        expense.get("amount_gbp") or 0,
                        expense.get("category"),
                        expense.get("description"),
                    ),
                )
            cur.execute("SELECT count(*) AS n FROM employees")
            return cur.fetchone()["n"]

    def clear_discount_log(self) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE discount_log")
