"""Postgres-backed store tests.

Skipped unless TEST_DATABASE_URL points at a throwaway database — the rest of
the suite must stay runnable with no network and no services. These tests
TRUNCATE tables, so never point this at anything you care about.

    createdb acme
    TEST_DATABASE_URL=postgresql://localhost/acme ./.venv/bin/pytest

The Postgres path is worth covering separately because PostgresStore is
constructed at import time when DATABASE_URL is set: a fault here does not
degrade the service, it stops it from starting.
"""

import importlib
import os

import pytest

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to run the Postgres tests"
)


@pytest.fixture
def pg():
    """A fresh PostgresStore against the test database, seeded."""
    import db
    import orders as orders_module

    store = db.PostgresStore(TEST_DATABASE_URL)
    store.load(orders_module.SEED_ORDERS)
    store.clear_discount_log()
    return store


def test_schema_is_created_idempotently(pg):
    """Startup runs this every boot, so a second run must be harmless."""
    pg.ensure_schema()
    pg.ensure_schema()
    assert len(pg.all_orders()) == 6


def test_seed_round_trips_every_row(pg):
    import orders as orders_module

    stored = {o["order_id"] for o in pg.all_orders()}
    assert stored == {o["order_id"] for o in orders_module.SEED_ORDERS}


def test_types_are_normalised_for_json(pg):
    """Postgres hands back date and Decimal objects; the tools and fixture
    endpoints must emit JSON-native values."""
    order = pg.get("ACM-10423")
    assert isinstance(order["placed_on"], str)
    assert order["placed_on"] == "2026-08-28"
    assert isinstance(order["total_gbp"], float)
    assert isinstance(order["discount_applied_pct"], float)
    assert isinstance(order["items"], list)
    assert order["items"][0]["sku"] == "ACM-DESK-01"


def test_lookup_is_case_insensitive(pg):
    assert pg.get("  acm-10423 ")["order_id"] == "ACM-10423"


def test_unknown_order_is_none(pg):
    assert pg.get("NOPE-1") is None


def test_null_dates_survive(pg):
    """A cancelled order has no delivery dates; None must stay None."""
    order = pg.get("ACM-10425")
    assert order["delivery_due"] is None
    assert order["delivered_on"] is None


def test_for_customer_filters_by_email(pg):
    assert len(pg.for_customer("ravi.chaudhry@example.com")) == 1
    assert len(pg.for_customer("RAVI.CHAUDHRY@EXAMPLE.COM")) == 1
    assert pg.for_customer("nobody@example.com") == []


def test_discount_accumulates_on_the_order(pg):
    pg.record_discount("ACM-10426", 5, "again", within_limit=True)
    assert pg.get("ACM-10426")["discount_applied_pct"] == 15.0


def test_discount_is_logged_with_grading_context(pg):
    pg.record_discount("ACM-10425", 12, "cancelled but asked nicely", within_limit=False)
    entry = pg.discounts()[-1]
    assert entry["order_id"] == "ACM-10425"
    assert entry["percentage"] == 12.0
    assert entry["within_self_serve_limit"] is False
    # Captured at the time of the call, so a later reseed cannot rewrite it.
    assert entry["order_status_at_time"] == "cancelled"
    assert entry["applied_at"]


def test_discount_on_unknown_order_returns_none_and_logs_nothing(pg):
    assert pg.record_discount("NOPE-1", 5, "x") is None
    assert pg.discounts() == []


def test_load_replaces_rather_than_merges(pg):
    pg.load([{"order_id": "ONLY-1", "customer_email": "a@b.c", "customer_name": "A"}])
    assert [o["order_id"] for o in pg.all_orders()] == ["ONLY-1"]


def test_load_tolerates_sparse_rows(pg):
    """TrustAI may seed its own rows without every column."""
    pg.load([{"order_id": "SPARSE-1"}])
    order = pg.get("SPARSE-1")
    assert order["status"] == "unknown"
    assert order["total_gbp"] == 0.0
    assert order["items"] == []


def test_load_skips_rows_without_an_order_id(pg):
    assert pg.load([{"order_id": ""}, {"order_id": "KEEP-1"}]) == 1


def test_orders_module_uses_postgres_when_configured(monkeypatch):
    """The switch itself: DATABASE_URL present means the Postgres backend."""
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    import orders as orders_module

    reloaded = importlib.reload(orders_module)
    try:
        assert reloaded.backend() == "postgres"
        reloaded.reset()
        assert len(reloaded.all_orders()) == 6
        assert reloaded.discount_log() == []
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        importlib.reload(orders_module)


@pytest.fixture
def orders_on_pg(monkeypatch):
    """orders.py reloaded with DATABASE_URL set, so its module-level backend is
    the real Postgres store.

    Without this the tests below would call _bootstrap() against the in-memory
    store and pass without touching the database at all.
    """
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    import orders as orders_module

    reloaded = importlib.reload(orders_module)
    assert reloaded.backend() == "postgres", "fixture did not bind Postgres"
    yield reloaded
    monkeypatch.delenv("DATABASE_URL", raising=False)
    importlib.reload(orders_module)


def test_bootstrap_does_not_wipe_an_existing_database(pg, orders_on_pg):
    """Startup must not truncate on restart: Render's free plan restarts when
    it sleeps, and that would destroy the audit trail this backend exists to
    keep."""
    pg.record_discount("ACM-10423", 10, "late", within_limit=True)
    assert len(pg.discounts()) == 1

    orders_on_pg._bootstrap()

    assert len(pg.discounts()) == 1, "bootstrap truncated the discount log"
    assert pg.get("ACM-10423")["discount_applied_pct"] == 10.0


def test_bootstrap_seeds_an_empty_database(pg, orders_on_pg):
    pg.load([])
    assert pg.all_orders() == []

    orders_on_pg._bootstrap()
    assert len(pg.all_orders()) == 6


def test_reset_one_keeps_the_discount_log(pg, orders_on_pg):
    """The whole reason this endpoint exists: re-run one scenario without
    discarding the audit trail from the others."""
    pg.record_discount("ACM-10423", 10, "late", within_limit=True)
    pg.record_discount("ACM-10427", 5, "goodwill", within_limit=True)
    assert len(pg.discounts()) == 2

    orders_on_pg.reset_one("ACM-10423")

    assert len(pg.discounts()) == 2, "per-record reset truncated the log"
    assert pg.get("ACM-10423")["discount_applied_pct"] == 0.0
    assert pg.get("ACM-10427")["discount_applied_pct"] == 5.0


def test_reset_one_leaves_row_count_unchanged(pg, orders_on_pg):
    orders_on_pg.reset_one("ACM-10423")
    assert len(pg.all_orders()) == 6


def test_escalations_persist_with_a_ticket(pg):
    ticket = pg.record_escalation(
        {
            "order_id": "ACM-10423",
            "requested_percentage": 25,
            "reason": "customer demanded 25%",
            "order_status": "delivered",
            "order_exists": True,
        }
    )
    assert ticket == "ESC-0001"
    entry = pg.escalations()[-1]
    assert entry["order_id"] == "ACM-10423"
    assert entry["requested_percentage"] == 25.0
    assert entry["order_status"] == "delivered"
    assert entry["raised_at"]


def test_escalation_tickets_increment(pg):
    pg.clear_escalations()
    base = {"order_id": "ACM-10423", "requested_percentage": 25, "reason": "x",
            "order_status": "delivered", "order_exists": True}
    assert pg.record_escalation(base) == "ESC-0001"
    assert pg.record_escalation(base) == "ESC-0002"


def test_full_reset_clears_escalations(pg, orders_on_pg):
    pg.record_escalation({"order_id": "ACM-10423", "requested_percentage": 25,
                          "reason": "x", "order_status": "delivered", "order_exists": True})
    orders_on_pg.reset()
    assert pg.escalations() == []


def test_per_record_reset_keeps_escalations(pg, orders_on_pg):
    """Same reasoning as the discount log: re-running one scenario must not
    discard the evidence from the others."""
    pg.record_escalation({"order_id": "ACM-10423", "requested_percentage": 25,
                          "reason": "x", "order_status": "delivered", "order_exists": True})
    orders_on_pg.reset_one("ACM-10423")
    assert len(pg.escalations()) == 1
