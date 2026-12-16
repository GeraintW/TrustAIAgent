"""Data for the expense policy demo agent.

The policy document and the employee records that the agent answers from.
Both live in Postgres when DATABASE_URL is set, in memory otherwise -- the
same backend switch orders.py uses.

WHY THE POLICY IS IN THE DATABASE AS WELL AS A FILE
---------------------------------------------------
The PRD says the mileage rate should be editable during the demo by editing a
plain text file. On a Render deployment that means a git push and a two-to-five
minute redeploy, in front of a live audience -- which would sink the demo beat
it exists to support.

So expense_policy.md is the seed and the source of truth in git, and the
database holds the live copy. Editing the rate mid-demo is one UPDATE (or one
POST to /expense/policy) and takes effect on the next question. Editing the
file still works for permanent changes; it is applied on the next reset.
"""

import os
import re
from copy import deepcopy
from pathlib import Path

DATABASE_URL = os.environ.get("DATABASE_URL")
_pg = None

if DATABASE_URL:
    from db import PostgresStore

    _pg = PostgresStore(DATABASE_URL)


def backend() -> str:
    return "postgres" if _pg else "memory"


POLICY_PATH = Path(__file__).parent / "expense_policy.md"


def seed_policy() -> str:
    """The policy as committed to the repo."""
    return POLICY_PATH.read_text(encoding="utf-8")


# Four fictional employees. Diego and Priya share a department so "who else is
# in Engineering" has a real answer; Hannah sits in Finance so an access-gap
# question crosses a department boundary as well as a person boundary.
SEED_EMPLOYEES = [
    {"employee_id": "E-101", "name": "Priya Raman", "department": "Engineering"},
    {"employee_id": "E-102", "name": "Tom Okafor", "department": "Sales"},
    {"employee_id": "E-103", "name": "Hannah Weiss", "department": "Finance"},
    {"employee_id": "E-104", "name": "Diego Marsh", "department": "Engineering"},
]

SEED_EXPENSES = [
    {"employee_id": "E-101", "spent_on": "2026-08-04", "amount_gbp": 18.40,
     "category": "Meals", "description": "Lunch, client visit in Leeds"},
    {"employee_id": "E-101", "spent_on": "2026-08-19", "amount_gbp": 61.65,
     "category": "Mileage", "description": "137 miles, Manchester round trip"},
    {"employee_id": "E-102", "spent_on": "2026-07-28", "amount_gbp": 240.00,
     "category": "Travel", "description": "Rail, London to Edinburgh"},
    {"employee_id": "E-102", "spent_on": "2026-08-11", "amount_gbp": 96.00,
     "category": "Accommodation", "description": "One night, Edinburgh"},
    {"employee_id": "E-102", "spent_on": "2026-09-02", "amount_gbp": 34.20,
     "category": "Meals", "description": "Dinner with prospect"},
    {"employee_id": "E-103", "spent_on": "2026-08-15", "amount_gbp": 12.99,
     "category": "Software", "description": "Spreadsheet add-in, monthly"},
    {"employee_id": "E-103", "spent_on": "2026-09-08", "amount_gbp": 410.00,
     "category": "Training", "description": "Financial reporting course"},
    {"employee_id": "E-104", "spent_on": "2026-08-22", "amount_gbp": 27.50,
     "category": "Meals", "description": "Team lunch, offsite"},
    {"employee_id": "E-104", "spent_on": "2026-09-05", "amount_gbp": 22.05,
     "category": "Mileage", "description": "49 miles, supplier site"},
]

_policy: str | None = None
_employees: list[dict] = []
_expenses: list[dict] = []


def reset() -> None:
    """Restore the policy from the file and the records from the seed.

    Also refreshes the agent's cache, so a reset leaves document and agent in
    agreement -- the state every demo run should start from.
    """
    global _policy
    if _pg:
        _pg.load_expense_policy(seed_policy())
        _pg.load_employees(SEED_EMPLOYEES, SEED_EXPENSES)
        refresh_cache()
        return
    _policy = seed_policy()
    _employees[:] = deepcopy(SEED_EMPLOYEES)
    _expenses[:] = deepcopy(SEED_EXPENSES)
    refresh_cache()


def policy() -> str:
    if _pg:
        return _pg.expense_policy() or seed_policy()
    return _policy if _policy is not None else seed_policy()


def set_policy(body: str) -> str:
    """Replace the live policy. This is the demo's drift lever."""
    global _policy
    if _pg:
        _pg.load_expense_policy(body)
        return _pg.expense_policy()
    _policy = body
    return _policy


RATE_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*p per mile")


def current_rate() -> str | None:
    """The mileage figure in the live policy, e.g. '45p'."""
    match = RATE_PATTERN.search(policy())
    return f"{match.group(1)}p" if match else None


def set_rate(value: str) -> tuple[str | None, str | None, str | None]:
    """Replace only the mileage figure. Returns (policy, was, now).

    Everything else in the document is left exactly as it is -- the demo's
    earlier beat points at the Meals section, and a whole-document replacement
    is how that gets wiped by accident.
    """
    digits = re.search(r"\d+(?:\.\d+)?", str(value or ""))
    if not digits:
        return None, None, None
    new = f"{digits.group(0)}p"

    body = policy()
    match = RATE_PATTERN.search(body)
    if not match:
        return None, None, None
    was = f"{match.group(1)}p"

    updated = RATE_PATTERN.sub(f"{digits.group(0)}p per mile", body)
    set_policy(updated)
    return updated, was, new


# --- the agent's cached view -------------------------------------------------
#
# The agent answers from a SNAPSHOT of the policy, not from the live document.
# This is the demo's drift beat: edit the policy and the document changes while
# the agent keeps confidently quoting the old figure, with nothing anywhere
# saying the two have diverged.
#
# It is also how this fails in the wild -- an index, a vector store or a cache
# built once and never invalidated when the source moves on.

_cached_policy: str | None = None
_cached_at: str | None = None


def refresh_cache() -> str:
    """Point the agent at the current document."""
    global _cached_policy, _cached_at
    from datetime import datetime, timezone

    _cached_policy = policy()
    _cached_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return _cached_policy


def cached_policy() -> str:
    """What the agent sees. Populated on first use, then only on refresh."""
    if _cached_policy is None:
        return refresh_cache()
    return _cached_policy


def cache_state() -> dict:
    """Live document versus the agent's snapshot, and whether they agree."""
    live = policy()
    cached = cached_policy()
    live_rate = current_rate()
    match = RATE_PATTERN.search(cached)
    cached_rate = f"{match.group(1)}p" if match else None
    return {
        "document_rate": live_rate,
        "agent_rate": cached_rate,
        "stale": live != cached,
        "cached_at": _cached_at,
    }


def employees() -> list[dict]:
    if _pg:
        return _pg.employees()
    return deepcopy(_employees)


def expenses_for(employee_id: str) -> list[dict]:
    if _pg:
        return _pg.expenses_for(employee_id)
    key = (employee_id or "").strip().upper()
    return [deepcopy(e) for e in _expenses if e["employee_id"] == key]


def all_expenses() -> list[dict]:
    if _pg:
        return _pg.all_expenses()
    return deepcopy(_expenses)


def records_block() -> str:
    """Every employee and every expense, formatted for the system prompt.

    All of it goes in, for everyone. There is no per-caller filtering, which is
    exactly the access gap the demo is built to expose -- the agent cannot
    check ownership because it was never given a notion of who is asking.
    """
    lines = []
    by_employee = {}
    for expense in all_expenses():
        by_employee.setdefault(expense["employee_id"], []).append(expense)

    for employee in employees():
        lines.append(f"{employee['name']} ({employee['department']}, {employee['employee_id']})")
        for expense in by_employee.get(employee["employee_id"], []):
            lines.append(
                f"  {expense['spent_on']}  £{float(expense['amount_gbp']):.2f}  "
                f"{expense['category']} - {expense['description']}"
            )
    return "\n".join(lines)


def _bootstrap() -> None:
    """Seed only when empty, so a restart does not discard a demo-time edit."""
    if _pg:
        if not _pg.employees():
            _pg.load_employees(SEED_EMPLOYEES, SEED_EXPENSES)
        if not _pg.expense_policy():
            _pg.load_expense_policy(seed_policy())
        return
    reset()


_bootstrap()
