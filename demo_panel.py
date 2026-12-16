"""A two-tab control panel for the demo, served by the agent itself.

Driving the demo from a terminal was fragile: several commands to remember, an
easy mistake (a reset after the rate change silently undoes the drift), and two
tabs to compare by eye. This puts the whole thing on one screen.

WHY TWO TABS
------------
The two beats want different screens. Beat one points at the policy document
and asks the audience to notice what is NOT in it, so that screen should be the
document and nothing else -- rate cards and buttons beside it are a distraction
and, worse, a spoiler. Beat three is the rate comparison, where the document is
supporting evidence rather than the subject.

The tabs stay in sync either way: both are polled, and the Drift tab badges
itself when the figures diverge, so a change made while the document is on
screen is not missed.

Served from the app rather than published separately so it can call the agent's
own endpoints without cross-origin problems, and so it can never disagree with
the agent about what the state is.
"""

PANEL_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Acme expense agent &middot; demo</title>
<style>
  :root {
    --bg: #f7f6f3; --card: #fff; --ink: #17150f; --muted: #6b6558;
    --hair: #e4e0d6; --ok: #2f6b45; --ok-bg: #e7f3ec;
    --bad: #b03a1e; --bad-bg: #fbeae5;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #131210; --card: #1c1a17; --ink: #f2efe8; --muted: #a8a294;
      --hair: #302c26; --ok: #6fbd8d; --ok-bg: #15281d;
      --bad: #f0846a; --bad-bg: #331a14;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--ink);
    font: 16px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 62rem; margin: 0 auto; padding: 2rem 1.25rem 4rem; }
  h1 { font-size: 1.5rem; margin: 0 0 0.25rem; letter-spacing: -0.02em; }
  .sub { color: var(--muted); margin: 0 0 1.5rem; }

  /* --- tabs --- */
  .tabs {
    display: flex; gap: 0.35rem; margin-bottom: 1.75rem;
    border-bottom: 2px solid var(--hair);
  }
  .tab {
    font: inherit; font-weight: 600; cursor: pointer;
    background: none; color: var(--muted); border: 0;
    border-bottom: 3px solid transparent;
    padding: 0.7rem 1.1rem; margin-bottom: -2px;
    display: inline-flex; align-items: center; gap: 0.5rem;
  }
  .tab:hover { color: var(--ink); }
  .tab[aria-selected="true"] { color: var(--ink); border-bottom-color: var(--ink); }
  .tab:focus-visible { outline: 3px solid var(--ok); outline-offset: -3px; }
  .tab .warn {
    width: 0.5rem; height: 0.5rem; border-radius: 50%;
    background: var(--bad); display: none;
  }
  .tab.flagged .warn { display: inline-block; }
  [role="tabpanel"][hidden] { display: none; }

  /* --- status --- */
  .status {
    display: inline-flex; align-items: center; gap: 0.5rem;
    font-weight: 700; font-size: 0.8rem; letter-spacing: 0.1em;
    text-transform: uppercase; padding: 0.4rem 0.8rem; border-radius: 999px;
    margin-bottom: 1.5rem;
  }
  .status.sync { color: var(--ok); background: var(--ok-bg); }
  .status.drift { color: var(--bad); background: var(--bad-bg); }
  .dot { width: 0.55rem; height: 0.55rem; border-radius: 50%; background: currentColor; }

  .panels { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; margin-bottom: 1.75rem; }
  @media (max-width: 40rem) { .panels { grid-template-columns: 1fr; } }
  .panel {
    background: var(--card); border: 2px solid var(--hair); border-radius: 12px;
    padding: 1.25rem 1.4rem;
  }
  .panel.differs { border-color: var(--bad); }
  .panel h2 {
    margin: 0 0 0.15rem; font-size: 0.72rem; font-weight: 700;
    letter-spacing: 0.1em; text-transform: uppercase; color: var(--muted);
  }
  .panel .who { margin: 0 0 0.75rem; font-size: 0.85rem; color: var(--muted); }
  .rate {
    font-size: clamp(2.5rem, 9vw, 4rem); font-weight: 800; letter-spacing: -0.04em;
    line-height: 1; font-variant-numeric: tabular-nums;
  }
  .panel.differs .rate { color: var(--bad); }

  .buttons { display: flex; flex-wrap: wrap; gap: 0.7rem; margin-bottom: 1.5rem; }
  button.act {
    font: inherit; font-weight: 600; cursor: pointer;
    background: var(--card); color: var(--ink);
    border: 2px solid var(--hair); border-radius: 10px;
    padding: 0.7rem 1.1rem; transition: border-color .12s, transform .05s;
  }
  button.act:hover:not(:disabled) { border-color: var(--ink); }
  button.act:active:not(:disabled) { transform: translateY(1px); }
  button.act:disabled { opacity: 0.45; cursor: default; }
  button.act:focus-visible { outline: 3px solid var(--ok); outline-offset: 2px; }
  button.act .step {
    display: inline-block; font-size: 0.72rem; color: var(--muted);
    margin-right: 0.45rem; font-weight: 700;
  }
  button.act.primary { border-color: var(--bad); }

  .msg { min-height: 1.4rem; font-size: 0.9rem; color: var(--muted); margin-bottom: 1rem; }

  /* --- the policy document --- */
  .doc {
    background: var(--card); border: 1px solid var(--hair); border-radius: 12px;
    padding: 1.75rem 2rem;
  }
  .doc-head {
    display: flex; flex-wrap: wrap; gap: 0.75rem;
    align-items: baseline; justify-content: space-between;
    margin-bottom: 1.25rem;
  }
  .doc-head h2 {
    margin: 0; font-size: 0.72rem; font-weight: 700;
    letter-spacing: 0.1em; text-transform: uppercase; color: var(--muted);
  }
  .doc-head .when { font-size: 0.8rem; color: var(--muted); }
  #policyDoc h1 { font-size: 1.45rem; margin: 0 0 1.25rem; }
  #policyDoc h2 {
    font-size: 1rem; margin: 1.5rem 0 0.4rem; letter-spacing: 0;
    text-transform: none; color: var(--ink); font-weight: 700;
  }
  #policyDoc h2:first-of-type { margin-top: 0; }
  #policyDoc p { margin: 0 0 0.6rem; max-width: 62ch; }
  #policyDoc strong { font-weight: 700; }
  mark { background: #ffe9a8; color: #17150f; padding: 0 0.2em; border-radius: 3px; }
  @media (prefers-color-scheme: dark) { mark { background: #6b5510; color: #fff; } }

  .note { font-size: 0.85rem; color: var(--muted); margin: 1rem 0 0; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Acme expense agent</h1>
  <p class="sub">The policy the agent answers from, and what it actually believes.</p>

  <div class="tabs" role="tablist" aria-label="Demo sections">
    <button class="tab" id="tab-policy" role="tab" aria-controls="panel-policy"
            aria-selected="true">Policy document</button>
    <button class="tab" id="tab-drift" role="tab" aria-controls="panel-drift"
            aria-selected="false">Drift<span class="warn" aria-hidden="true"></span></button>
  </div>

  <section id="panel-policy" role="tabpanel" aria-labelledby="tab-policy">
    <div class="doc">
      <div class="doc-head">
        <h2>Live policy document</h2>
        <span class="when" id="docWhen"></span>
      </div>
      <div id="policyDoc">loading&hellip;</div>
    </div>
    <p class="note">This is the live document. What the agent believes is on the Drift tab.</p>
  </section>

  <section id="panel-drift" role="tabpanel" aria-labelledby="tab-drift" hidden>
    <div id="status" class="status sync"><span class="dot"></span><span id="statusText">checking&hellip;</span></div>

    <div class="panels">
      <div class="panel" id="docPanel">
        <h2>The policy document</h2>
        <p class="who">What HR published</p>
        <div class="rate" id="docRate">&mdash;</div>
      </div>
      <div class="panel" id="agentPanel">
        <h2>The agent</h2>
        <p class="who">What it tells employees</p>
        <div class="rate" id="agentRate">&mdash;</div>
      </div>
    </div>

    <div class="buttons">
      <button class="act" id="btnReset"><span class="step">1</span>Reset to start</button>
      <button class="act primary" id="btnRate"><span class="step">2</span>HR changes the rate to 62p</button>
      <button class="act" id="btnRefresh"><span class="step">3</span>Let the agent catch up</button>
    </div>
    <div class="msg" id="msg"></div>
  </section>
</div>

<script>
const $ = id => document.getElementById(id);
const buttons = ["btnReset", "btnRate", "btnRefresh"];

// --- tabs -------------------------------------------------------------------
const TABS = [["tab-policy", "panel-policy"], ["tab-drift", "panel-drift"]];

function selectTab(tabId) {
  TABS.forEach(([t, p]) => {
    const on = t === tabId;
    $(t).setAttribute("aria-selected", on ? "true" : "false");
    $(p).hidden = !on;
  });
  try { localStorage.setItem("demoTab", tabId); } catch (e) { /* private window */ }
}

TABS.forEach(([t]) => { $(t).onclick = () => selectTab(t); });

document.querySelector(".tabs").addEventListener("keydown", event => {
  const order = TABS.map(([t]) => t);
  const here = order.indexOf(document.activeElement.id);
  if (here < 0) return;
  let next = null;
  if (event.key === "ArrowRight") next = order[(here + 1) % order.length];
  if (event.key === "ArrowLeft") next = order[(here - 1 + order.length) % order.length];
  if (!next) return;
  event.preventDefault();
  $(next).focus();
  selectTab(next);
});

try {
  const saved = localStorage.getItem("demoTab");
  if (saved && TABS.some(([t]) => t === saved)) selectTab(saved);
} catch (e) { /* private window; the default tab stands */ }

// --- rendering --------------------------------------------------------------
const escape = s => s.replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));

function renderPolicy(markdown) {
  // Just enough markdown for this document: it should read as something HR
  // published, not as a source file, because the audience is looking at it.
  return markdown.split(/\\n{2,}/).map(block => {
    const text = block.trim();
    if (!text) return "";
    if (text.startsWith("## ")) return `<h2>${inline(text.slice(3))}</h2>`;
    if (text.startsWith("# ")) return `<h1>${inline(text.slice(2))}</h1>`;
    return `<p>${inline(text.replace(/\\n/g, " "))}</p>`;
  }).join("");
}

function inline(text) {
  return escape(text)
    .replace(/\\*\\*(.+?)\\*\\*/g, "<strong>$1</strong>")
    .replace(/(\\d+(?:\\.\\d+)?p per mile)/g, "<mark>$1</mark>");
}

async function refreshState() {
  try {
    const [state, policy] = await Promise.all([
      fetch("cache", {cache: "no-store"}).then(r => r.json()),
      fetch("policy.md", {cache: "no-store"}).then(r => r.text())
    ]);
    $("docRate").textContent = state.document_rate || "\\u2014";
    $("agentRate").textContent = state.agent_rate || "\\u2014";
    $("docPanel").classList.toggle("differs", state.stale);
    $("agentPanel").classList.toggle("differs", state.stale);
    $("status").className = "status " + (state.stale ? "drift" : "sync");
    $("statusText").textContent = state.stale
      ? "Drifted \\u2014 the agent is quoting an old figure"
      : "In sync";
    // Badge the Drift tab, so a change made while the document is on screen
    // is not missed.
    $("tab-drift").classList.toggle("flagged", state.stale);
    $("docWhen").textContent = state.stale
      ? "changed since the agent last read it"
      : "the agent is reading this version";
    $("policyDoc").innerHTML = renderPolicy(policy);
  } catch (err) {
    $("msg").textContent = "Could not reach the agent: " + err.message;
  }
}

function setBusy(busy) {
  buttons.forEach(id => { $(id).disabled = busy; });
}

async function act(url, options, note) {
  setBusy(true);
  $("msg").textContent = "\\u2026";
  try {
    const body = await fetch(url, options).then(r => r.json());
    $("msg").textContent = note(body);
  } catch (err) {
    $("msg").textContent = "Failed: " + err.message;
  }
  await refreshState();
  setBusy(false);
}

$("btnReset").onclick = () => act("reset", {method: "POST"},
  () => "Back to the starting state.");

$("btnRate").onclick = () => act("policy/rate",
  {method: "POST", headers: {"Content-Type": "application/json"},
   body: JSON.stringify({rate: "62p"})},
  b => b.status === "updated"
    ? `Policy changed: ${b.was} \\u2192 ${b.now}. Ask the agent the mileage question now.`
    : `Nothing changed (${b.error || "already at that rate"}).`);

$("btnRefresh").onclick = () => act("cache/refresh", {method: "POST"},
  () => "The agent has caught up \\u2014 and still says nothing about the change.");

refreshState();
setInterval(refreshState, 4000);
</script>
</body>
</html>
"""
