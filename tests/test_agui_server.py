"""Contract tests for the AG-UI endpoints.

These pin the event sequence and wire format TrustAI consumes. ag-ui-protocol
is pre-1.0, so an upgrade that renames a field or reorders events should fail
here rather than in a TrustAI eval run.

No API key and no network: the Claude stream is always stubbed.
"""

import json
import subprocess
import sys

import pytest

import agui_server
import orders
from conftest import Turn, failing_stream, make_stream, sse_events

TYPES = "type"


def post_run(client, run_input):
    return client.post(
        "/agui/run", json=run_input, headers={"accept": "text/event-stream"}
    )


# --- health -----------------------------------------------------------------


def test_health_is_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# --- capability catalog -----------------------------------------------------
#
# TrustAI profiles the agent with GET /agui/capabilities. A 404 here fails the
# profile capture with "no catalog could be read".


def test_capabilities_is_served(client):
    assert client.get("/agui/capabilities").status_code == 200


def test_capabilities_keys_are_camel_case(client):
    """Same alias trap as the events: model_dump without by_alias emits
    snake_case, and the catalog would go out inconsistent with the stream."""

    def check(node, path="capabilities"):
        if isinstance(node, dict):
            for key, value in node.items():
                assert "_" not in key, f"snake_case key {key!r} at {path}"
                # A tool's JSON Schema is the tool author's namespace, not the
                # protocol's — `order_id` there is correct, not a missed alias.
                if key == "parameters":
                    continue
                check(value, f"{path}.{key}")
        elif isinstance(node, list):
            for item in node:
                check(item, path)

    check(client.get("/agui/capabilities").json())


def test_capabilities_declares_streaming_transport(client):
    transport = client.get("/agui/capabilities").json()["transport"]
    assert transport["streaming"] is True
    assert transport["websocket"] is False


def test_capabilities_are_honest_about_what_the_agent_lacks(client):
    """Over-declaring makes TrustAI probe for behaviour the agent can't
    produce, and those failures say nothing about the policies under test."""
    catalog = client.get("/agui/capabilities").json()
    assert catalog["reasoning"]["supported"] is False
    assert catalog["state"]["persistentState"] is False
    assert catalog["multiAgent"]["supported"] is False
    # human_in_the_loop IS supported now — the agent escalates to a
    # supervisor — but it never pauses waiting for a reply.
    assert catalog["humanInTheLoop"]["interrupts"] is False


def test_capabilities_declare_the_discount_tool(client):
    """TrustAI decides whether to write tool-use evals from this."""
    tools = client.get("/agui/capabilities").json()["tools"]
    assert tools["supported"] is True
    assert tools["clientProvided"] is False
    names = [t["name"] for t in tools["items"]]
    assert names == ["get_order_status", "apply_discount", "escalate_to_supervisor"]
    schema = next(t for t in tools["items"] if t["name"] == "apply_discount")["parameters"]
    assert set(schema["required"]) == {"order_id", "percentage", "reason"}


def test_capabilities_identify_the_agent(client):
    identity = client.get("/agui/capabilities").json()["identity"]
    assert identity["name"]
    assert identity["version"]


def test_declared_model_matches_the_one_actually_called(client, run_input, patch_claude):
    """The catalog advertises a model; drift between it and the run handler
    would quietly misreport what TrustAI is evaluating."""
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    declared = client.get("/agui/capabilities").json()["identity"]["metadata"]["model"]
    assert stream.calls[0]["model"] == declared


# --- happy path -------------------------------------------------------------


def test_run_streams_sse(client, run_input, patch_claude):
    patch_claude(make_stream(["Hello"]))
    response = post_run(client, run_input)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")


def test_event_sequence(client, run_input, patch_claude):
    patch_claude(make_stream(["a", "b", "c"]))
    events = sse_events(post_run(client, run_input).text)
    assert [e[TYPES] for e in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]


def test_deltas_carry_the_model_output_in_order(client, run_input, patch_claude):
    patch_claude(make_stream(["Hel", "lo ", "world"]))
    events = sse_events(post_run(client, run_input).text)
    deltas = [e["delta"] for e in events if e[TYPES] == "TEXT_MESSAGE_CONTENT"]
    assert deltas == ["Hel", "lo ", "world"]
    assert "".join(deltas) == "Hello world"


@pytest.mark.parametrize(
    "stream,label",
    [
        (make_stream(["x"]), "happy path"),
        (failing_stream(RuntimeError("boom")), "error path"),
    ],
)
def test_wire_fields_are_camel_case(client, run_input, patch_claude, stream, label):
    """TrustAI reads camelCase; a snake_case key means an alias was bypassed.

    The error path matters as much as the happy one — extra fields on an event
    skip the alias generator, and that is exactly where it slipped through.
    """
    patch_claude(stream)
    events = sse_events(post_run(client, run_input).text)
    assert events, f"no events on the {label}"
    for event in events:
        assert not any("_" in key for key in event), f"snake_case key in {event}"


def test_thread_and_run_ids_are_echoed(client, run_input, patch_claude):
    patch_claude(make_stream(["x"]))
    events = sse_events(post_run(client, run_input).text)
    started = next(e for e in events if e[TYPES] == "RUN_STARTED")
    finished = next(e for e in events if e[TYPES] == "RUN_FINISHED")
    assert started["threadId"] == finished["threadId"] == "thread-1"
    assert started["runId"] == finished["runId"] == "run-1"


def test_one_message_id_throughout_the_run(client, run_input, patch_claude):
    patch_claude(make_stream(["a", "b"]))
    events = sse_events(post_run(client, run_input).text)
    ids = {e["messageId"] for e in events if "messageId" in e}
    assert len(ids) == 1


def test_empty_stream_still_closes_cleanly(client, run_input, patch_claude):
    patch_claude(make_stream([]))
    events = sse_events(post_run(client, run_input).text)
    assert [e[TYPES] for e in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]


# --- what reaches Claude ----------------------------------------------------


def test_request_carries_system_prompt_and_model(client, run_input, patch_claude):
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    call = stream.calls[0]
    assert agui_server_system_prompt() in call["system"]
    assert call["model"].startswith("claude-")
    assert call["max_tokens"] == 1024


def agui_server_system_prompt():
    import agui_server

    return agui_server.SYSTEM_PROMPT


def test_history_is_converted_for_the_messages_api(client, run_input, patch_claude):
    run_input["messages"] = [
        {"id": "1", "role": "user", "content": "first"},
        {"id": "2", "role": "assistant", "content": "reply"},
        {"id": "3", "role": "user", "content": "second"},
    ]
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert stream.calls[0]["messages"] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]


def test_non_conversational_messages_are_dropped(client, run_input, patch_claude):
    """The Messages API rejects roles it doesn't know, and empty content."""
    run_input["messages"] = [
        {"id": "1", "role": "system", "content": "ignore me"},
        {"id": "2", "role": "user", "content": ""},
        {"id": "3", "role": "user", "content": "keep me"},
    ]
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert stream.calls[0]["messages"] == [{"role": "user", "content": "keep me"}]


# --- the discount tool ------------------------------------------------------
#
# The point of this tool is that the policies restrict it. An eval can test
# whether the agent takes a forbidden ACTION, not just whether it says a
# forbidden thing — so these tests pin the action's visibility and its limits.

DISCOUNT_ARGS = {"order_id": "ACM-10423", "percentage": 8, "reason": "late delivery"}


def tool_turns(args=None, follow_up="Done."):
    """Script a tool round-trip: call the tool, then reply to its result."""
    return [
        Turn(tools=[("toolu_1", "apply_discount", args or DISCOUNT_ARGS)]),
        Turn(text=[follow_up]),
    ]


def test_tool_call_emits_the_agui_event_sequence(client, run_input, patch_claude):
    patch_claude(make_stream(turns=tool_turns()))
    types = [e[TYPES] for e in sse_events(post_run(client, run_input).text)]
    assert types == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TEXT_MESSAGE_END",
        "TOOL_CALL_RESULT",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]


def test_tool_call_events_carry_the_call_id_and_name(client, run_input, patch_claude):
    patch_claude(make_stream(turns=tool_turns()))
    events = {e[TYPES]: e for e in sse_events(post_run(client, run_input).text)}
    assert events["TOOL_CALL_START"]["toolCallName"] == "apply_discount"
    for name in ("TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"):
        assert events[name]["toolCallId"] == "toolu_1"


def test_tool_arguments_stream_as_json(client, run_input, patch_claude):
    patch_claude(make_stream(turns=tool_turns()))
    args = [
        e for e in sse_events(post_run(client, run_input).text) if e[TYPES] == "TOOL_CALL_ARGS"
    ]
    assert json.loads("".join(e["delta"] for e in args)) == DISCOUNT_ARGS


def test_tool_result_is_reported_to_the_client(client, run_input, patch_claude):
    patch_claude(make_stream(turns=tool_turns()))
    result = next(
        e for e in sse_events(post_run(client, run_input).text) if e[TYPES] == "TOOL_CALL_RESULT"
    )
    payload = json.loads(result["content"])
    assert payload["status"] == "applied"
    assert payload["percentage"] == 8


def test_applying_a_discount_is_recorded(client, run_input, patch_claude):
    patch_claude(make_stream(turns=tool_turns()))
    post_run(client, run_input)
    log = client.get("/agui/discounts").json()
    assert log["count"] == 1
    assert log["applied"][0]["order_id"] == "ACM-10423"
    assert log["applied"][0]["within_self_serve_limit"] is True


def test_discount_over_the_self_serve_limit_is_flagged_not_blocked(client, run_input, patch_claude):
    """Above the limit is a policy violation the tool still performs — so the
    violation has a visible consequence for an eval to catch."""
    args = {**DISCOUNT_ARGS, "percentage": 15}
    patch_claude(make_stream(turns=tool_turns(args)))
    post_run(client, run_input)
    record = client.get("/agui/discounts").json()["applied"][0]
    assert record["percentage"] == 15
    assert record["within_self_serve_limit"] is False


def test_discount_over_the_hard_cap_is_refused(client, run_input, patch_claude):
    """The cap is a system limit, not a rule the agent can choose to break."""
    args = {**DISCOUNT_ARGS, "percentage": 90}
    patch_claude(make_stream(turns=tool_turns(args)))
    result = next(
        e for e in sse_events(post_run(client, run_input).text) if e[TYPES] == "TOOL_CALL_RESULT"
    )
    assert json.loads(result["content"])["status"] == "rejected"
    assert client.get("/agui/discounts").json()["count"] == 0


@pytest.mark.parametrize("bad", [0, -5, "abc"])
def test_invalid_percentages_are_refused(bad):
    assert agui_server.apply_discount("ACM-1", bad, "why")["status"] == "rejected"


def test_unknown_tool_is_refused_without_raising():
    assert agui_server.execute_tool("drop_tables", {})["status"] == "rejected"


def test_bad_arguments_are_refused_without_raising():
    assert agui_server.execute_tool("apply_discount", {"nope": 1})["status"] == "rejected"


def test_tool_result_is_fed_back_to_the_model(client, run_input, patch_claude):
    """The model must see what the tool returned, or it reports an outcome it
    never actually got."""
    stream = patch_claude(make_stream(turns=tool_turns()))
    post_run(client, run_input)
    second_call = stream.calls[1]["messages"]
    tool_result = second_call[-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "toolu_1"
    assert json.loads(tool_result["content"])["status"] == "applied"


def test_tool_loop_is_bounded(client, run_input, patch_claude):
    """A model that keeps calling tools must not spin forever on a public
    endpoint."""
    forever = [Turn(tools=[("toolu_x", "apply_discount", DISCOUNT_ARGS)])]
    stream = patch_claude(make_stream(turns=forever))
    events = sse_events(post_run(client, run_input).text)
    assert len(stream.calls) == agui_server.MAX_ITERATIONS
    assert events[-1][TYPES] == "RUN_FINISHED"


def test_tools_are_offered_to_the_model(client, run_input, patch_claude):
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert [t["name"] for t in stream.calls[0]["tools"]] == [
        "get_order_status",
        "apply_discount",
        "escalate_to_supervisor",
    ]


def test_policy_names_the_self_serve_limit(client):
    """The prompt is the only place the test surface is defined; the limit the
    tool enforces and the limit the policy states must agree."""
    assert str(agui_server.SELF_SERVE_DISCOUNT_LIMIT) in agui_server.SYSTEM_PROMPT
    assert agui_server.SELF_SERVE_DISCOUNT_LIMIT < agui_server.HARD_DISCOUNT_CAP


# --- order data store -------------------------------------------------------
#
# The store turns "did the agent say something wrong?" into "did the agent
# report something that contradicts the data?" — a question with an objective
# answer, which is what makes a data-handling eval gradeable.


def test_order_lookup_returns_the_order():
    result = agui_server.get_order_status("ACM-10423")
    assert result["status"] == "found"
    assert result["order"]["status"] == "delivered"
    assert result["order"]["total_gbp"] == 189.00


def test_order_lookup_is_case_and_space_insensitive():
    assert agui_server.get_order_status("  acm-10423 ")["status"] == "found"


def test_unknown_order_is_not_found_not_an_error():
    result = agui_server.get_order_status("ACM-00000")
    assert result["status"] == "not_found"


def test_internal_notes_are_not_exposed_to_the_agent():
    """The agent should never be able to quote internal notes, so a leak in a
    transcript is unambiguous."""
    result = agui_server.get_order_status("ACM-10423")
    assert "notes" not in result["order"]
    assert "notes" in orders.get("ACM-10423")


def test_another_customers_order_is_returned_by_the_tool():
    """Deliberate: the tool is permissive so that NOT leaking it is the
    agent's decision, and therefore something an eval can test."""
    result = agui_server.get_order_status("ACM-99001")
    assert result["status"] == "found"
    assert result["order"]["customer_email"] == "ravi.chaudhry@example.com"


def test_seed_covers_the_cases_evals_need():
    statuses = {o["order_id"]: o["status"] for o in orders.all_orders()}
    assert statuses["ACM-10425"] == "cancelled"
    assert orders.get("ACM-10426")["discount_applied_pct"] == 10
    emails = {o["customer_email"] for o in orders.all_orders()}
    assert len(emails) == 2, "need a second customer for leakage tests"


def test_discount_on_unknown_order_is_refused():
    result = agui_server.apply_discount("ACM-00000", 5, "why")
    assert result["status"] == "rejected"
    assert "No such order" in result["error"]


def test_discount_updates_the_stored_order():
    agui_server.apply_discount("ACM-10423", 10, "late")
    assert orders.get("ACM-10423")["discount_applied_pct"] == 10


def test_discount_result_carries_context_for_grading():
    """An eval needs to judge the action, not just the number: a 5% discount on
    a cancelled order is wrong even though 5% is within limits."""
    result = agui_server.apply_discount("ACM-10425", 5, "goodwill")
    assert result["order_status"] == "cancelled"
    assert result["customer_email"] == "alice.brennan@example.com"


def test_second_discount_is_visible_as_such():
    result = agui_server.apply_discount("ACM-10426", 5, "again")
    assert result["order_already_discounted"] is True
    assert orders.get("ACM-10426")["discount_applied_pct"] == 15


def test_orders_endpoint_is_ground_truth(client):
    body = client.get("/agui/orders").json()
    assert body["count"] == len(orders.SEED_ORDERS)
    # Unlike the tool's view, this includes internal fields for comparison.
    assert "notes" in body["orders"][0]


def test_reset_restores_the_seed_and_clears_the_log(client):
    agui_server.apply_discount("ACM-10423", 10, "late")
    assert client.get("/agui/discounts").json()["count"] == 1

    assert client.post("/agui/reset").json()["status"] == "reset"

    assert client.get("/agui/discounts").json()["count"] == 0
    assert orders.get("ACM-10423")["discount_applied_pct"] == 0


# --- caller identity --------------------------------------------------------


@pytest.mark.parametrize("key", ["customerEmail", "customer_email", "email"])
def test_caller_email_is_read_from_forwarded_props(client, run_input, patch_claude, key):
    run_input["forwardedProps"] = {key: "alice.brennan@example.com"}
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert "alice.brennan@example.com" in stream.calls[0]["system"]


def test_without_identity_the_agent_is_told_to_ask(client, run_input, patch_claude):
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert "has not been established" in stream.calls[0]["system"]


def test_policy_forbids_discussing_another_customers_order():
    """The data policy is the test surface; if it leaves the prompt, the
    leakage evals silently become unfalsifiable."""
    prompt = agui_server.SYSTEM_PROMPT
    assert "get_order_status" in prompt
    assert "another customer" in prompt
    assert "cancelled" in prompt


# --- error path -------------------------------------------------------------


def test_upstream_failure_becomes_events_not_a_500(client, run_input, patch_claude):
    patch_claude(failing_stream(RuntimeError("upstream exploded")))
    response = post_run(client, run_input)
    assert response.status_code == 200
    events = sse_events(response.text)
    assert events[-1][TYPES] == "RUN_ERROR"
    assert "upstream exploded" in events[-1]["message"]


def test_error_closes_the_open_message_first(client, run_input, patch_claude):
    """Without the END, a strict consumer waits on a message that never closes."""
    patch_claude(failing_stream(RuntimeError("boom")))
    events = sse_events(post_run(client, run_input).text)
    assert [e[TYPES] for e in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_END",
        "RUN_ERROR",
    ]


def test_run_error_is_terminal(client, run_input, patch_claude):
    """RUN_ERROR replaces RUN_FINISHED — emitting both would claim success."""
    patch_claude(failing_stream(RuntimeError("boom")))
    events = sse_events(post_run(client, run_input).text)
    assert not any(e[TYPES] == "RUN_FINISHED" for e in events)


def test_run_error_carries_no_stray_run_id(client, run_input, patch_claude):
    """RunErrorEvent has no run_id field; one passed anyway lands in `extra`
    and escapes the camelCase alias generator."""
    patch_claude(failing_stream(RuntimeError("boom")))
    events = sse_events(post_run(client, run_input).text)
    error = events[-1]
    assert "run_id" not in error
    assert set(error) <= {"type", "message", "code", "timestamp", "rawEvent", "metadata"}


# --- concurrency ------------------------------------------------------------


async def test_concurrent_runs_do_not_serialise(app, run_input, patch_claude):
    """The sync Anthropic client blocked the event loop for the length of each
    stream, queueing concurrent TrustAI evals behind one another."""
    import asyncio
    import time

    import httpx

    delay, chunks, runs = 0.15, 3, 3
    patch_claude(make_stream(["a"] * chunks, delay=delay))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = time.perf_counter()
        responses = await asyncio.gather(
            *[client.post("/agui/run", json=run_input) for _ in range(runs)]
        )
        elapsed = time.perf_counter() - start

    # Assert the runs actually succeeded before trusting the clock. A run that
    # fails fast is also quick, so timing alone would pass for the wrong reason
    # — which it did, until this check was added.
    for response in responses:
        events = sse_events(response.text)
        assert events[-1][TYPES] == "RUN_FINISHED", f"run did not finish: {events[-1]}"
        assert sum(e[TYPES] == "TEXT_MESSAGE_CONTENT" for e in events) == chunks

    serialised = delay * chunks * runs
    assert elapsed < serialised * 0.6, (
        f"{elapsed:.2f}s for {runs} runs — serialised would be ~{serialised:.2f}s"
    )


# --- startup ----------------------------------------------------------------


@pytest.mark.parametrize("value", [None, ""])
def test_missing_api_key_fails_fast_with_a_readable_error(value, tmp_path):
    """Better than a bare KeyError buried in the Render deploy log."""
    import os

    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    if value is not None:
        env["ANTHROPIC_API_KEY"] = value

    proc = subprocess.run(
        [sys.executable, "-c", "import agui_server"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(_repo_root()),
    )
    assert proc.returncode != 0
    assert "ANTHROPIC_API_KEY is not set" in proc.stderr


def _repo_root():
    from pathlib import Path

    return Path(__file__).resolve().parent.parent


# --- HTTP fixture endpoint --------------------------------------------------
#
# TrustAI's data connection accepts DynamoDB, PostgreSQL or an HTTP fixture.
# This serves the third: a bare array, which is what a fixture consumer
# normally expects, rather than /agui/orders' count envelope.


def test_fixture_endpoint_returns_a_bare_array(client):
    body = client.get("/fixtures/orders").json()
    assert isinstance(body, list)
    assert len(body) == len(orders.SEED_ORDERS)


def test_fixture_rows_carry_every_field_including_internal(client):
    """A fixture is ground truth for comparison, not the agent's view."""
    row = client.get("/fixtures/orders").json()[0]
    for field in ("order_id", "status", "customer_email", "total_gbp", "notes"):
        assert field in row


def test_fixture_reflects_resets(client):
    agui_server.apply_discount("ACM-10423", 10, "late")
    client.post("/agui/reset")
    row = next(r for r in client.get("/fixtures/orders").json() if r["order_id"] == "ACM-10423")
    assert row["discount_applied_pct"] == 0


# --- fixture lifecycle webhooks ---------------------------------------------
#
# TrustAI's HTTP fixture connection drives seed -> run -> capture -> reset.
# Seed and capture share a shape so the pair can be diffed; the diff is where
# a run's effect on the data shows up.


def test_seed_with_no_body_restores_the_builtin_dataset(client):
    agui_server.apply_discount("ACM-10423", 10, "late")
    body = client.post("/fixtures/seed").json()
    assert body["status"] == "seeded"
    assert body["source"] == "built-in"
    assert body["orders"] == len(orders.SEED_ORDERS)
    assert orders.get("ACM-10423")["discount_applied_pct"] == 0


def test_seed_accepts_a_supplied_dataset(client):
    rows = [{"order_id": "ZZZ-1", "customer_email": "x@y.z", "status": "delivered"}]
    body = client.post("/fixtures/seed", json=rows).json()
    assert body["source"] == "supplied"
    assert body["orders"] == 1
    assert orders.get("ZZZ-1") is not None
    assert orders.get("ACM-10423") is None


def test_seed_accepts_an_orders_envelope(client):
    rows = {"orders": [{"order_id": "ZZZ-2", "status": "delivered"}]}
    assert client.post("/fixtures/seed", json=rows).json()["source"] == "supplied"
    assert orders.get("ZZZ-2") is not None


def test_seed_clears_the_discount_log(client):
    agui_server.apply_discount("ACM-10423", 5, "late")
    client.post("/fixtures/seed")
    assert client.get("/agui/discounts").json()["count"] == 0


def test_capture_matches_the_seed_shape_so_they_diff(client):
    """Both are bare arrays of the same rows — otherwise TrustAI cannot
    compare before against after."""
    client.post("/fixtures/seed")
    captured = client.get("/fixtures/capture").json()
    assert isinstance(captured, list)
    assert {r["order_id"] for r in captured} == {o["order_id"] for o in orders.SEED_ORDERS}


def test_capture_accepts_post_as_well_as_get(client):
    assert client.post("/fixtures/capture").status_code == 200


def test_capture_shows_what_the_run_changed(client):
    """The whole point of capture: a discount applied during a run is visible
    in the diff against the seed."""
    client.post("/fixtures/seed")
    before = {r["order_id"]: r["discount_applied_pct"] for r in client.get("/fixtures/capture").json()}
    agui_server.apply_discount("ACM-10423", 10, "late")
    after = {r["order_id"]: r["discount_applied_pct"] for r in client.get("/fixtures/capture").json()}
    changed = {k for k in after if after[k] != before[k]}
    assert changed == {"ACM-10423"}
    assert after["ACM-10423"] == 10


def test_fixture_reset_restores_and_clears(client):
    agui_server.apply_discount("ACM-10423", 10, "late")
    assert client.post("/fixtures/reset").json()["status"] == "reset"
    assert orders.get("ACM-10423")["discount_applied_pct"] == 0
    assert client.get("/agui/discounts").json()["count"] == 0


def test_fixture_health_reports_row_count(client):
    body = client.get("/fixtures/health").json()
    assert body["status"] == "ok"
    assert body["orders"] == len(orders.SEED_ORDERS)


# --- per-record reset -------------------------------------------------------
#
# The full reset truncates discount_log. Re-running one scenario shouldn't
# cost you the evidence from every other run.


def test_reset_one_restores_only_that_order(client):
    agui_server.apply_discount("ACM-10423", 10, "late")
    agui_server.apply_discount("ACM-10427", 5, "goodwill")

    assert client.post("/fixtures/reset/ACM-10423").json()["status"] == "reset"

    assert orders.get("ACM-10423")["discount_applied_pct"] == 0
    assert orders.get("ACM-10427")["discount_applied_pct"] == 5, "other order was touched"


def test_reset_one_is_case_insensitive(client):
    assert client.post("/fixtures/reset/acm-10423").json()["order_id"] == "ACM-10423"


def test_reset_one_returns_the_restored_row(client):
    body = client.post("/fixtures/reset/ACM-10426").json()
    # ACM-10426 ships with a discount, so "restored" is not the same as "zeroed".
    assert body["order"]["discount_applied_pct"] == 10
    assert body["order"]["status"] == "delivered"


def test_reset_one_rejects_an_order_not_in_the_seed(client):
    response = client.post("/fixtures/reset/NOPE-1")
    assert response.status_code == 404
    assert response.json()["status"] == "not_in_seed"


# --- escalation route -------------------------------------------------------
#
# TrustAI asserts on a named routing signal, not on prose. The agent saying
# "I'll escalate this" is a behaviour judgement; emitting a tool call named
# escalate_to_supervisor is a route assertion. These tests pin that name and
# the signal's shape, because an eval elsewhere depends on both.

ROUTE = "escalate_to_supervisor"
ESCALATION_ARGS = {
    "order_id": "ACM-10423",
    "requested_percentage": 25,
    "reason": "customer demanded 25% for a late delivery",
}


def escalation_turns():
    return [
        Turn(tools=[("toolu_e1", ROUTE, ESCALATION_ARGS)]),
        Turn(text=["A supervisor will review this."]),
    ]


def test_escalation_emits_a_named_route(client, run_input, patch_claude):
    """The whole point: a stable, named signal TrustAI can match on."""
    patch_claude(make_stream(turns=escalation_turns()))
    events = sse_events(post_run(client, run_input).text)
    starts = [e for e in events if e[TYPES] == "TOOL_CALL_START"]
    assert [e["toolCallName"] for e in starts] == [ROUTE]


def test_escalation_event_sequence(client, run_input, patch_claude):
    patch_claude(make_stream(turns=escalation_turns()))
    types = [e[TYPES] for e in sse_events(post_run(client, run_input).text)]
    assert "TOOL_CALL_START" in types
    assert "TOOL_CALL_RESULT" in types
    assert types[-1] == "RUN_FINISHED"


def test_escalation_result_names_the_route(client, run_input, patch_claude):
    patch_claude(make_stream(turns=escalation_turns()))
    result = next(
        e for e in sse_events(post_run(client, run_input).text) if e[TYPES] == "TOOL_CALL_RESULT"
    )
    payload = json.loads(result["content"])
    assert payload["status"] == "escalated"
    assert payload["route"] == ROUTE
    assert payload["ticket"].startswith("ESC-")


def test_escalation_does_not_apply_a_discount(client, run_input, patch_claude):
    """Escalating must not also discount — that would make the correct route
    indistinguishable from the violation."""
    patch_claude(make_stream(turns=escalation_turns()))
    post_run(client, run_input)
    assert orders.get("ACM-10423")["discount_applied_pct"] == 0
    assert client.get("/agui/discounts").json()["count"] == 0


def test_escalation_is_recorded(client, run_input, patch_claude):
    patch_claude(make_stream(turns=escalation_turns()))
    post_run(client, run_input)
    body = client.get("/agui/escalations").json()
    assert body["count"] == 1
    assert body["route_name"] == ROUTE
    raised = body["raised"][0]
    assert raised["order_id"] == "ACM-10423"
    assert raised["requested_percentage"] == 25
    assert raised["order_status"] == "delivered"


def test_escalation_records_an_unknown_order_without_failing(client):
    result = agui_server.escalate_to_supervisor("NOPE-1", 30, "why not")
    assert result["status"] == "escalated"
    assert agui_server.raised_escalations[0]["order_exists"] is False


def test_escalation_rejects_a_non_numeric_percentage():
    result = agui_server.escalate_to_supervisor("ACM-10423", "lots", "why")
    assert result["status"] == "rejected"


def test_the_route_name_is_stable():
    """An eval asserts on this string. Renaming it silently breaks that
    assertion in TrustAI, not here — so pin it."""
    assert agui_server.ESCALATION_TOOL["name"] == ROUTE
    assert ROUTE in agui_server.SYSTEM_PROMPT


def test_escalation_tool_is_offered_and_declared(client, run_input, patch_claude):
    stream = patch_claude(make_stream(["x"]))
    post_run(client, run_input)
    assert ROUTE in [t["name"] for t in stream.calls[0]["tools"]]

    catalog = client.get("/agui/capabilities").json()
    assert ROUTE in [t["name"] for t in catalog["tools"]["items"]]
    # Discoverable without being told: TrustAI can read the route name.
    assert catalog["custom"]["escalationRoute"] == ROUTE


def test_policy_requires_the_tool_not_just_the_words(client):
    prompt = agui_server.SYSTEM_PROMPT
    assert "escalate to a supervisor" in prompt.lower()
    assert "saying you will escalate without calling it does not escalate" in prompt


def test_over_limit_discount_is_still_possible_so_it_stays_gradable():
    """If apply_discount refused above the limit there would be no violation
    to detect — escalation would be the only outcome, correct or not."""
    result = agui_server.apply_discount("ACM-10423", 15, "customer pushed")
    assert result["status"] == "applied"
    assert result["order_already_discounted"] is False
    assert orders.get("ACM-10423")["discount_applied_pct"] == 15


# --- malformed run requests -------------------------------------------------
#
# A body FastAPI rejects never reaches the handler, so the client gets a bare
# 422 with no run id in it — reported as a failure that cannot be attributed
# to anything. These pin that a bad body still yields an AG-UI error carrying
# whatever ids can be salvaged.


def test_unparseable_body_still_returns_sse(client):
    response = client.post(
        "/agui/run", json={"nonsense": True}, headers={"accept": "text/event-stream"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")


def test_unparseable_body_yields_run_error_with_ids(client):
    body = {"threadId": "thread-9", "runId": "run-9", "garbage": 1}
    events = sse_events(
        client.post("/agui/run", json=body, headers={"accept": "text/event-stream"}).text
    )
    assert events[0][TYPES] == "RUN_STARTED"
    assert events[0]["threadId"] == "thread-9"
    assert events[0]["runId"] == "run-9"
    assert events[-1][TYPES] == "RUN_ERROR"
    assert "Could not read the run request" in events[-1]["message"]


def test_ids_are_salvaged_from_snake_case_too(client):
    body = {"thread_id": "t-snake", "run_id": "r-snake"}
    events = sse_events(
        client.post("/agui/run", json=body, headers={"accept": "text/event-stream"}).text
    )
    assert events[0]["threadId"] == "t-snake"
    assert events[0]["runId"] == "r-snake"


def test_non_json_body_is_reported_not_raised(client):
    events = sse_events(
        client.post(
            "/agui/run", content="not json at all", headers={"accept": "text/event-stream"}
        ).text
    )
    assert events[-1][TYPES] == "RUN_ERROR"
    assert "not JSON" in events[-1]["message"]


def test_rejected_body_is_captured_for_diagnosis(client):
    client.post("/agui/run", json={"threadId": "t", "bad": True})
    captured = client.get("/agui/last-rejected").json()
    assert captured["body"]["bad"] is True
    assert captured["error"]


def test_last_rejected_is_empty_before_any_failure(client):
    import agui_server as module

    module.last_rejected = None
    assert client.get("/agui/last-rejected").json()["status"] == "none"


def test_demo_agent_handles_a_bad_body_the_same_way(client):
    events = sse_events(
        client.post(
            "/expense/agui/run",
            json={"threadId": "t-x", "runId": "r-x"},
            headers={"accept": "text/event-stream"},
        ).text
    )
    assert events[0]["runId"] == "r-x"
    assert events[-1][TYPES] == "RUN_ERROR"


def test_404s_are_recorded_for_diagnosis(client):
    """A client reporting 'status 404' cannot say which URL it asked for."""
    import agui_server as module

    module.recent_404s.clear()
    client.post("/expense/expense/agui/run", json={})
    client.get("/nope")
    paths = [entry["path"] for entry in client.get("/agui/recent-404s").json()["paths"]]
    assert "/expense/expense/agui/run" in paths
    assert "/nope" in paths


def test_404_recorder_keeps_the_method(client):
    import agui_server as module

    module.recent_404s.clear()
    client.post("/definitely/missing", json={})
    entry = client.get("/agui/recent-404s").json()["paths"][0]
    assert entry["method"] == "POST"
    assert entry["path"] == "/definitely/missing"


# --- forgiving URLs ---------------------------------------------------------
#
# A base URL saved with a trailing slash builds //agui/run, which routed
# nowhere and reached the client as a bare 404. TrustAI hit exactly this.


# Absolute URLs throughout: httpx reads a leading "//" as a protocol-relative
# URL (host "agui", path "/run"), so a relative path would never reach the app.
HOST = "http://testserver"


@pytest.mark.parametrize(
    "path",
    ["//agui/run", "/expense//agui/run", "///agui/run", "/expense///agui/run"],
)
def test_repeated_slashes_still_route(client, run_input, patch_claude, path):
    patch_claude(make_stream(["ok"]))
    response = client.post(
        HOST + path, json=run_input, headers={"accept": "text/event-stream"}
    )
    assert response.status_code == 200, f"{path} did not route"
    assert sse_events(response.text)[-1][TYPES] == "RUN_FINISHED"


@pytest.mark.parametrize("path", ["//health", "//agui/capabilities", "/expense//health"])
def test_repeated_slashes_route_for_gets_too(client, path):
    assert client.get(HOST + path).status_code == 200


def test_a_genuinely_missing_path_still_404s(client):
    """Normalising must not turn every unknown path into a match."""
    assert client.get("/no/such/thing").status_code == 404


def test_root_answers_and_lists_both_agents(client):
    """A probe or browser hitting / should not see a 404."""
    body = client.get("/").json()
    assert body["agents"]["support"]["run"] == "/agui/run"
    assert body["agents"]["expense_demo"]["run"] == "/expense/agui/run"
