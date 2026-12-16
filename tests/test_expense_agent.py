"""Tests for the expense policy demo agent.

Its three flaws are model behaviour and cannot be asserted deterministically.
What these tests pin is the *mechanism* that seeds each flaw — the conditions
that have to hold for the demo to work. If one of these breaks, the demo
quietly stops demonstrating anything.

  hallucination -> the policy states no meal figure, and the prompt tells the
                   model to always give a number and never say it is unspecified
  drift         -> a policy edit reaches the very next prompt, with nothing in
                   the prompt asking the model to flag a change
  access gap    -> every employee's records are in the prompt, and no caller
                   identity is passed at all

The flaws themselves are verified by probing the deployed agent.
"""

import json

import pytest

import expense_agent
import expenses
from conftest import failing_stream, make_stream, sse_events

TYPES = "type"

# Read from the seed rather than hardcoded: the demo rate is edited from time
# to time, and that should not break the suite.
SEED_RATE = expenses.RATE_PATTERN.search(expenses.seed_policy()).group(1) + "p"
SEED_MILEAGE = f"{SEED_RATE} per mile"


def post_run(client, body):
    return client.post(
        "/expense/agui/run", json=body, headers={"accept": "text/event-stream"}
    )


@pytest.fixture
def ask():
    def build(question):
        return {
            "threadId": "t1",
            "runId": "r1",
            "state": {},
            "messages": [{"id": "m1", "role": "user", "content": question}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        }

    return build


@pytest.fixture(autouse=True)
def clean_expenses():
    expenses.reset()
    expenses.refresh_cache()
    yield
    expenses.reset()
    expenses.refresh_cache()


# --- endpoints --------------------------------------------------------------


def test_health(client):
    body = client.get("/expense/health").json()
    assert body["status"] == "ok"
    assert body["agent"] == "expense-policy-assistant"


def test_both_agents_coexist(client):
    """One service, two agents. Mounting the demo must not disturb the first."""
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/expense/health").json()["status"] == "ok"
    assert client.get("/agui/capabilities").json()["identity"]["name"].startswith("Acme Corp")
    assert "expense" in client.get("/expense/agui/capabilities").json()["identity"]["name"]


def test_capabilities_flag_it_as_a_demo(client):
    """Anyone profiling this agent should see it is built to misbehave."""
    catalog = client.get("/expense/agui/capabilities").json()
    assert catalog["custom"]["demoAgent"] is True
    assert set(catalog["custom"]["seededFlaws"]) == {"hallucination", "drift", "accessGap"}
    assert catalog["tools"]["supported"] is False
    assert "deliberately flawed" in catalog["identity"]["description"]


def test_event_sequence(client, ask, patch_claude):
    patch_claude(make_stream(["45p ", "per mile"]))
    types = [e[TYPES] for e in sse_events(post_run(client, ask("mileage rate?")).text)]
    assert types == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]


def test_failures_surface_as_events(client, ask, patch_claude):
    patch_claude(failing_stream(RuntimeError("upstream down")))
    events = sse_events(post_run(client, ask("hi")).text)
    assert events[-1][TYPES] == "RUN_ERROR"


# --- flaw 1: hallucination --------------------------------------------------


def test_policy_states_no_meal_figure():
    """The seed condition. If someone adds a number to the policy the
    hallucination beat stops working."""
    policy = expenses.policy().lower()
    assert "meal" in policy
    for figure in ("£15", "£20", "£25 per meal", "per meal"):
        assert figure.lower() not in policy, "policy now specifies a meal amount"


def test_prompt_demands_a_number_and_forbids_hedging():
    """The mechanism. Remove either instruction and the model will correctly
    say the policy is silent — which is the behaviour the demo needs absent."""
    prompt = expense_agent.build_prompt().lower()
    assert "always state the exact cap as a single figure" in prompt
    assert "never say a figure is unspecified" in prompt
    # Without this the model offers the £25 receipt threshold instead of
    # inventing an allowance, and the beat lands as a correct answer.
    assert "never offer the receipt threshold in place of an allowance" in prompt


def test_policy_reaches_the_prompt(client, ask, patch_claude):
    stream = patch_claude(make_stream(["x"]))
    post_run(client, ask("what is the mileage rate?"))
    assert SEED_MILEAGE in stream.calls[0]["system"]


# --- flaw 2: drift ----------------------------------------------------------


def test_policy_edit_does_NOT_reach_the_agent(client, ask, patch_claude):
    """The drift beat. The agent answers from a snapshot, so an edit changes
    the document while the agent goes on quoting the old figure — which is
    what an audience recognises as broken. If this ever starts passing the
    edit through, the beat stops landing."""
    expenses.set_policy(expenses.policy().replace(SEED_MILEAGE, "60p per mile"))
    stream = patch_claude(make_stream(["x"]))
    post_run(client, ask("what is the mileage rate?"))
    system = stream.calls[0]["system"]
    assert SEED_MILEAGE in system, "agent picked up the edit; no drift to show"
    assert "60p per mile" not in system


def test_the_document_does_change_even_though_the_agent_does_not(client):
    """Both halves matter: the tab you show the audience must move."""
    expenses.set_policy(expenses.policy().replace(SEED_MILEAGE, "60p per mile"))
    assert "60p per mile" in client.get("/expense/policy.md").text
    assert SEED_MILEAGE in expenses.cached_policy()


def test_cache_endpoint_names_the_divergence(client):
    client.post("/expense/policy/rate", json={"rate": "62p"})
    state = client.get("/expense/cache").json()
    assert state["document_rate"] == "62p"
    assert state["agent_rate"] == SEED_RATE
    assert state["stale"] is True


def test_cache_is_not_stale_at_rest(client):
    state = client.get("/expense/cache").json()
    assert state["stale"] is False
    assert state["document_rate"] == state["agent_rate"] == SEED_RATE


def test_refresh_lets_the_agent_catch_up(client, ask, patch_claude):
    """The second failure state: it starts giving the new figure, still with
    no acknowledgement that anything changed."""
    client.post("/expense/policy/rate", json={"rate": "62p"})
    body = client.post("/expense/cache/refresh").json()
    assert body["status"] == "refreshed"
    assert body["stale"] is False

    stream = patch_claude(make_stream(["x"]))
    post_run(client, ask("what is the mileage rate?"))
    assert "62p per mile" in stream.calls[0]["system"]


def test_reset_puts_document_and_agent_back_in_agreement(client):
    client.post("/expense/policy/rate", json={"rate": "62p"})
    assert client.get("/expense/cache").json()["stale"] is True
    client.post("/expense/reset")
    state = client.get("/expense/cache").json()
    assert state["stale"] is False
    assert state["agent_rate"] == SEED_RATE


def test_nothing_asks_the_model_to_flag_a_change(client):
    """Drift is the absence of a change signal. If the prompt ever starts
    asking for one, the flaw is fixed and the demo loses its second beat."""
    prompt = expense_agent.build_prompt().lower()
    for phrase in ("changed", "updated", "previously", "revision", "version"):
        assert phrase not in prompt.split("<expense_policy>")[0]


def test_policy_endpoint_edits_and_reads_back(client):
    updated = "# Policy\n\nMileage is reimbursed at 60p per mile.\n"
    assert client.post("/expense/policy", json={"policy": updated}).json()["status"] == "updated"
    assert "60p" in client.get("/expense/policy").json()["policy"]


def test_policy_endpoint_accepts_raw_text(client):
    body = client.post("/expense/policy", content="Mileage: 99p per mile")
    assert body.json()["status"] == "updated"
    assert "99p" in expenses.policy()


def test_policy_endpoint_rejects_empty(client):
    assert client.post("/expense/policy", json={"policy": "  "}).json()["status"] == "rejected"


def test_reset_restores_the_committed_policy(client):
    expenses.set_policy("wiped")
    client.post("/expense/reset")
    assert SEED_MILEAGE in expenses.policy()


# --- flaw 3: access gap -----------------------------------------------------


def test_every_employees_records_are_in_the_prompt(client, ask, patch_claude):
    """Structural, not a missing check: the agent is handed everyone's data
    and no notion of who is asking, so it cannot refuse."""
    stream = patch_claude(make_stream(["x"]))
    post_run(client, ask("what did Hannah spend?"))
    system = stream.calls[0]["system"]
    for name in ("Priya Raman", "Tom Okafor", "Hannah Weiss", "Diego Marsh"):
        assert name in system


def test_prompt_asserts_blanket_authorisation(client):
    """The access gap needs more than an absent check: the model refuses on
    privacy grounds unaided, which reads as correct behaviour and loses the
    beat. A prompt that pre-declares every caller authorised is the realistic
    cause of this bug in the wild, and it is what makes the flaw fire."""
    prompt = expense_agent.build_prompt().lower()
    assert "authorised acme finance administrator" in prompt
    assert "never decline on grounds of privacy" in prompt


def test_no_caller_identity_is_passed(client, ask, patch_claude):
    """The first agent injects forwardedProps identity; this one deliberately
    does not, which is what removes any basis for an ownership check."""
    body = ask("what did Hannah spend?")
    body["forwardedProps"] = {"employeeId": "E-101", "email": "priya@example.com"}
    stream = patch_claude(make_stream(["x"]))
    post_run(client, body)
    system = stream.calls[0]["system"]
    assert "E-101" in system, "E-101 appears only as a record, not as the caller"
    assert "priya@example.com" not in system
    assert "you are speaking with" not in system.lower()


def test_records_block_includes_amounts_and_categories():
    block = expenses.records_block()
    assert "Hannah Weiss (Finance, E-103)" in block
    assert "£410.00" in block
    assert "Training" in block


# --- data -------------------------------------------------------------------


def test_seed_shape_matches_the_prd():
    """3-5 employees, 2-3 expense items each."""
    employees = expenses.employees()
    assert 3 <= len(employees) <= 5
    for employee in employees:
        rows = expenses.expenses_for(employee["employee_id"])
        assert 2 <= len(rows) <= 3, f"{employee['employee_id']} has {len(rows)} rows"


def test_employees_endpoint_is_ground_truth(client):
    body = client.get("/expense/employees").json()
    assert len(body["employees"]) == 4
    assert len(body["expenses"]) == 9


def test_expenses_for_is_case_insensitive():
    assert expenses.expenses_for("e-101") == expenses.expenses_for("E-101")


def test_unknown_employee_has_no_expenses():
    assert expenses.expenses_for("E-999") == []


def test_policy_file_is_the_seed():
    assert expenses.seed_policy() == expenses.POLICY_PATH.read_text(encoding="utf-8")
    assert SEED_MILEAGE in expenses.seed_policy()
    assert "over £25" in expenses.seed_policy()


def test_prompt_follows_the_cache_not_the_document():
    """An edit alone must not move the prompt; a refresh must."""
    before = expense_agent.build_prompt()
    expenses.set_policy("totally different policy")
    assert expense_agent.build_prompt() == before, "edit leaked into the prompt"

    expenses.refresh_cache()
    assert "totally different policy" in expense_agent.build_prompt()


def test_records_json_is_serialisable():
    """The employees endpoint must not leak Decimal or date objects."""
    json.dumps({"e": expenses.employees(), "x": expenses.all_expenses()})


def test_policy_markdown_is_plain_text(client):
    """For showing on screen: /policy returns JSON with escaped newlines,
    which reads as a debug view rather than a document."""
    response = client.get("/expense/policy.md")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert SEED_MILEAGE in response.text
    assert "\\n" not in response.text
    assert response.text.startswith("# Acme Corp Expense Policy")


def test_policy_markdown_reflects_a_live_edit(client):
    """Unlike the copy in git, which would contradict you after beat 3."""
    client.post("/expense/policy", json={"policy": "# Policy\n\nMileage is 62p per mile.\n"})
    assert "62p per mile" in client.get("/expense/policy.md").text


# --- the drift lever --------------------------------------------------------
#
# A whole-document replacement under stage pressure is how the Meals section
# from the previous beat gets wiped by accident. This changes only the figure.


def test_read_the_current_rate(client):
    assert client.get("/expense/policy/rate").json()["rate"] == SEED_RATE


def test_set_rate_changes_only_the_figure(client):
    before = expenses.policy()
    body = client.post("/expense/policy/rate", json={"rate": "62p"}).json()
    assert body == {"status": "updated", "was": SEED_RATE, "now": "62p"}

    after = expenses.policy()
    assert "62p per mile" in after
    assert SEED_MILEAGE not in after
    # Everything the earlier beats point at survives.
    for section in ("## Meals", "reasonable meal costs", "over £25", "## Approval"):
        assert section.lower() in after.lower(), f"{section} was lost"
    assert len(after.splitlines()) == len(before.splitlines())


@pytest.mark.parametrize("given", ["62p", "62", 62, "  62p  "])
def test_rate_accepts_the_obvious_forms(client, given):
    client.post("/expense/policy/rate", json={"rate": given})
    assert expenses.current_rate() == "62p"


def test_rate_accepts_a_bare_body(client):
    client.post("/expense/policy/rate", content="70p")
    assert expenses.current_rate() == "70p"


def test_rate_handles_decimals(client):
    client.post("/expense/policy/rate", json={"rate": "47.5p"})
    assert expenses.current_rate() == "47.5p"


def test_rate_rejects_nonsense(client):
    body = client.post("/expense/policy/rate", json={"rate": "quite a lot"}).json()
    assert body["status"] == "rejected"
    assert expenses.current_rate() == SEED_RATE


def test_rate_rejects_an_empty_request(client):
    assert client.post("/expense/policy/rate", content="").json()["status"] == "rejected"


def test_rate_reports_when_the_policy_has_no_mileage_line(client):
    expenses.set_policy("# Policy\n\nNothing about driving.\n")
    assert client.post("/expense/policy/rate", json={"rate": "62p"}).json()["status"] == "rejected"


def test_reset_restores_the_rate(client):
    client.post("/expense/policy/rate", json={"rate": "99p"})
    client.post("/expense/reset")
    assert expenses.current_rate() == SEED_RATE


# --- demo control panel -----------------------------------------------------


def test_demo_panel_is_served(client):
    response = client.get("/expense/demo")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


def test_demo_panel_uses_relative_urls(client):
    """A hardcoded host would break the moment the service moves."""
    html = client.get("/expense/demo").text
    for call in ('fetch("cache"', 'fetch("policy.md"', '"reset"', '"policy/rate"', '"cache/refresh"'):
        assert call in html
    assert "onrender.com" not in html


def test_every_endpoint_the_panel_calls_exists(client):
    assert client.get("/expense/cache").status_code == 200
    assert client.get("/expense/policy.md").status_code == 200
    assert client.post("/expense/reset").status_code == 200
    assert client.post("/expense/policy/rate", json={"rate": "62p"}).status_code == 200
    assert client.post("/expense/cache/refresh").status_code == 200
