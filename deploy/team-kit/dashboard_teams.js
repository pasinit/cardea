"use strict";

// Everything from the API is untrusted text: it is only ever put in with textContent.
function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function table(head, rows) {
  const t = el("table");
  const tr = el("tr");
  head.forEach((h) => tr.append(el("th", h)));
  t.append(tr);
  rows.forEach((row) => {
    const r = el("tr");
    row.forEach((cell) => {
      const td = el("td", cell instanceof Node || cell === null || cell === undefined ? null : cell);
      if (cell instanceof Node) td.append(cell);
      else if (cell === null || cell === undefined) td.textContent = "-";
      r.append(td);
    });
    t.append(r);
  });
  const box = el("div", null, "scroll");
  box.append(t);
  return box;
}

function section(title, node) {
  return [el("h3", title), node];
}

function note(text) {
  return el("p", text, "muted");
}

// The member's own page. It opens by a button, not a link: nothing from the API becomes a link.
// The team and member go in the query as encoded data, never as markup.
function memberLink(team, id) {
  const open = el("button", id);
  open.addEventListener("click", () => location.assign(`/member?${new URLSearchParams({ team, member: id })}`));
  return open;
}

function members(view, team) {
  const rows = [];
  view.pools.forEach((pool) =>
    pool.members.forEach((m) => {
      const last = m.last_run ? m.last_run.outcome + (m.last_run.failure_code ? ` (${m.last_run.failure_code})` : "") : "-";
      rows.push([pool.name, memberLink(team, m.principal_id), m.disabled ? `${m.state}, disabled` : m.state, m.active_task_id || "idle", last]);
    }),
  );
  return rows.length ? table(["Pool", "Member", "State", "Running", "Last run"], rows) : note("No members.");
}

const READ_ONLY_NOTE = "Read-only while paused";
const LOAD_ERROR = "We could not load the team status. Try again in a moment.";

function sectionError(what) {
  return el("p", `We could not load ${what}. Try again in a moment.`, "bad");
}

// A heading with, while the team is paused, the small note that the section is read-only.
function heading(title, paused) {
  return paused ? [el("h3", title), el("p", READ_ONLY_NOTE, "muted small")] : [el("h3", title)];
}

function shortName(id) {
  const parts = String(id).split(".");
  return parts.length > 1 ? parts.slice(1).join(".") : String(id);
}

function ago(iso) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "-";
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

const BOARD = [
  ["Open", ["open", "ready"]],
  ["In progress", ["in_progress"]],
  ["In review", ["in_review"]],
  ["Done", ["done"]],
];

// Plain-language labels for a state the board has no column for.
function plain(state) {
  return String(state).replace(/_/g, " ");
}

function work(view, team) {
  const box = el("div");
  view.collections.forEach((c) => {
    if (c.status !== "ok") return box.append(el("p", `${c.name}: unavailable`, "bad"));
    const by = c.by_state || {};
    const known = new Set(BOARD.flatMap(([, states]) => states));
    const columns = BOARD.map(([title, states]) => [title, states, states.reduce((n, s) => n + (by[s] || 0), 0)]);
    Object.entries(by)
      .filter(([k, v]) => !known.has(k) && v > 0)
      .forEach(([k, v]) => columns.push([plain(k).replace(/^./, (ch) => ch.toUpperCase()), [k], v]));
    box.append(el("p", `${c.name}: ${c.total} records`, "muted"));
    const board = el("div", null, "board");
    columns.forEach(([title, states, count]) => {
      const col = el("div", null, "col");
      col.append(el("h4", `${title} (${count})`));
      const held = (c.claimed || []).filter((r) => states.includes(r.state));
      held.forEach((r) => {
        const item = el("div", null, "item");
        item.append(el("div", r.title || r.record_id));
        if (r.state === "done") item.append(el("span", `Done, ${ago(r.claimed_at)}`, "ok"));
        else {
          const w = WAITING.includes(r.waiting_on) ? `${r.waiting_on} \u00b7 For: ${WAIT_REASON[r.waiting_on]}` : r.holder ? "nobody (working)" : "not set, ask the holder to record it";
          item.append(el("span", `${shortName(r.holder)}, ${ago(r.claimed_at)} \u00b7 Waiting on: ${w}`, r.waiting_on || r.holder ? "muted" : "bad"));
        }
        if (team && team.controls) item.append(releaseButton(team, c.name, r));
        col.append(item);
      });
      const rest = count - held.length;
      if (rest > 0) col.append(el("p", states.includes("done") ? `${rest} more done` : `${held.length ? rest + " more" : rest + " not claimed"}`, "muted"));
      if (!count) col.append(el("p", "Nothing here", "muted"));
      board.append(col);
    });
    box.append(board);
    if (c.truncated) box.append(note(`${c.truncated} more claimed items not shown.`));
  });
  return view.collections.length ? box : note("No work items.");
}

// Whose turn it is on the items being worked (`waiting_on`), and for how long.
const WAITING = ["dev", "ux", "pe", "tl", "owner", "merger"];
// Muted reason shown next to the turn; derived from the turn, the kernel stores no free text.
const WAIT_REASON = {
  dev: "changes requested",
  ux: "UX review",
  pe: "PE review",
  tl: "lead to triage",
  owner: "question sent",
  merger: "approved, to merge",
};
const STALE_MS = 24 * 3600 * 1000;
const WAIT_BOARD_ERROR = "Could not load the work board. Reload to try again.";
let waitFilter = "";

// "40 min", "3 h 10 min", "2 d 4 h"; a whole unit drops the smaller one ("1 h", "1 d").
function waitAge(ms) {
  const minutes = Math.max(0, Math.floor(ms / 60000));
  if (minutes < 1) return "under 1 min";
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
  const days = Math.floor(hours / 24);
  return hours % 24 ? `${days} d ${hours % 24} h` : `${days} d`;
}

// The items being worked, longest wait first; those without a recorded turn last.
function waitingItems(view) {
  const now = Date.parse(view.as_of);
  const rows = [];
  (view.collections || []).forEach((c) => {
    if (c.status !== "ok") return;
    (c.claimed || []).forEach((r) => {
      if (r.state !== "in_progress" && r.state !== "in_review") return;
      const since = Date.parse(r.waiting_since);
      const known = WAITING.includes(r.waiting_on) && !Number.isNaN(since) && !Number.isNaN(now);
      rows.push({ r, on: known ? r.waiting_on : null, ms: known ? Math.max(0, now - since) : null });
    });
  });
  return rows.sort((a, b) => (a.ms === null) - (b.ms === null) || (b.ms || 0) - (a.ms || 0));
}

function waitingRows(rows) {
  return rows.map(({ r, on, ms }) => {
    const turn = el("td");
    if (on) {
      turn.append(el("span", on, `who who-${on}`));
    }
    else if (r.holder) turn.append(el("span", "nobody (working)", "muted"));
    else turn.append(el("span", "not set, ask the holder to record it", "bad"));
    const age = el("td");
    if (ms === null || !WAIT_REASON[on]) age.append(el("span", "none", "muted"));
    else {
      age.append(`${WAIT_REASON[on]}, `);
      if (ms > STALE_MS) age.append(el("span", `${waitAge(ms)} (stale)`, "stale"));
      else age.append(waitAge(ms));
    }
    const tr = el("tr");
    tr.append(el("td", r.title || r.record_id), el("td", r.state), el("td", r.holder), turn, age);
    return tr;
  });
}

function waitingBoard(view) {
  // `?wait=states` adds the board's empty, loading and error states under it (screenshots only).
  if (new URLSearchParams(location.search).get("wait") !== "states") return waitingBoardFor(view);
  const whole = el("div");
  whole.append(waitingBoardFor(view));
  const keep = waitFilter;
  waitFilter = "owner";
  const empty = waitingBoardFor({ ...view, collections: [] });
  waitFilter = keep;
  whole.append(el("h4", "Empty"), empty, el("h4", "Loading"), el("p", "Loading work board\u2026", "muted"));
  whole.append(el("h4", "Error"), el("p", WAIT_BOARD_ERROR, "bad"));
  return whole;
}

function waitingBoardFor(view) {
  const box = el("div");
  const items = waitingItems(view);
  const filters = el("div", null, "filters");
  const label = el("label", "Waiting on ", "wait-filter");
  const select = el("select");
  select.setAttribute("aria-label", "Waiting on");
  ["Anyone", ...WAITING].forEach((w) => {
    const option = el("option", w);
    option.value = w === "Anyone" ? "" : w;
    select.append(option);
  });
  select.value = waitFilter;
  label.append(select);
  filters.append(label);
  const out = el("div");
  const draw = () => {
    out.textContent = "";
    const shown = waitFilter ? items.filter((i) => i.on === waitFilter) : items;
    if (!shown.length) {
      out.append(note(waitFilter ? `No items are waiting on ${waitFilter}.` : "No items are in progress or in review."));
      return;
    }
    const t = el("table", null, "wait-table");
    t.append(el("caption", "In progress and in review, longest wait first", "muted"));
    const head = el("tr");
    ["Item", "State", "Holder", "Waiting on", "For"].forEach((h) => head.append(el("th", h)));
    const thead = el("thead");
    thead.append(head);
    const tbody = el("tbody");
    tbody.append(...waitingRows(shown));
    t.append(thead, tbody);
    const wrap = el("div", null, "scroll");
    wrap.append(t);
    out.append(wrap);
  };
  select.addEventListener("change", () => {
    waitFilter = select.value;
    draw();
  });
  draw();
  box.append(filters, out);
  return box;
}

function mail(view) {
  const rows = view.mailbox.addresses.map((a) => [a.address, a.pending, a.in_flight, a.dead]);
  return rows.length ? table(["Address", "Pending", "In flight", "Dead"], rows) : note("No messages.");
}

function approvals(view) {
  const rows = view.approvals.items.map((a) => [a.request_id, a.operation, a.state]);
  return rows.length ? table(["Request", "Operation", "State"], rows) : note("Nothing waits for approval.");
}

function spend(view) {
  const rows = view.spend.accounts.map((a) => [
    a.account,
    a.window,
    a.usd === null ? "-" : `${a.used_usd} / ${a.usd}`,
    a.runs === null || a.runs === undefined ? "-" : `${a.used_runs} / ${a.runs}`,
  ]);
  return rows.length ? table(["Account", "Window", "USD", "Runs"], rows) : note("No ceilings.");
}

function events(view) {
  const items = view.journal.events;
  if (!items.length) return note("No events.");
  const list = el("ul", null, "tl");
  items.forEach((e) => {
    const row = el("li");
    row.append(el("span", `#${e.cursor}`, "id"), el("time", e.at, "when"), el("span", e.type, "tool"), el("span", e.subject));
    list.append(row);
  });
  return list;
}

const ROLE_WORDS = { dev: "developer", pm: "product manager", tl: "team lead", pe: "principal engineer", ux: "designer" };

function shortName(id) {
  const parts = String(id).split(".");
  return parts.length > 1 ? parts.slice(1).join(".") : String(id);
}

const FAILURE_WORDS = {
  attempt_timeout: "it ran out of time",
  budget_exceeded: "it hit its spending limit",
  cancelled: "it was stopped",
};

function failureWords(code) {
  return FAILURE_WORDS[code] || "it did not finish";
}

function allMembers(view) {
  return view.pools.flatMap((pool) => pool.members.map((m) => ({ pool: pool.name, m })));
}

function ago(iso) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "-";
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

// A held item with no change for this long is flagged: its holder may be stuck.
const STUCK_SECONDS = 2 * 3600;

// What needs the owner: unanswered mail to you, approvals waiting, items held without
// progress, dead-lettered mail, failed last runs.
function needsYou(view) {
  const items = [];
  const asked = view.supervisor_mail;
  if (asked && asked.unanswered > 0) {
    asked.items.forEach((m) => items.push(`${shortName(m.from)} asked you ${ago(m.sent_at)}: "${m.preview}"`));
    const more = asked.unanswered - asked.items.length;
    if (more > 0) items.push(`${more} more unanswered message${more === 1 ? "" : "s"} for you (see Mail).`);
  }
  view.collections
    .filter((c) => c.status === "ok")
    .forEach((c) => c.claimed
      .filter((r) => r.updated_at && (Date.now() - Date.parse(r.updated_at)) / 1000 > STUCK_SECONDS)
      .forEach((r) => items.push(`${shortName(r.holder)} has held "${r.title || r.record_id}" with no change for ${ago(r.updated_at).replace(" ago", "")}.`)));
  view.approvals.items
    .filter((a) => a.state === "pending")
    .forEach((a) => items.push(`${a.operation} on ${a.resource} waits for your approval.`));
  view.mailbox.addresses
    .filter((a) => a.dead > 0)
    .forEach((a) => items.push(`${a.dead} undeliverable mail for ${a.address}.`));
  allMembers(view)
    .filter(({ m }) => !m.active_task_id && m.last_run && m.last_run.outcome === "failed")
    .forEach(({ m }) => items.push(`${shortName(m.principal_id)}: last run failed: ${failureWords(m.last_run.failure_code)}.`));
  const box = el("section", null, "needs");
  box.setAttribute("role", "status");
  box.append(el("h3", items.length ? `Needs you (${items.length})` : "Needs you"));
  if (!items.length) return box.append(el("p", "Nothing needs you right now.")), box;
  const list = el("ul");
  items.forEach((text) => list.append(el("li", text)));
  box.append(list);
  return box;
}

function summary(view) {
  const members = allMembers(view);
  const working = members.filter(({ m }) => m.active_task_id).length;
  let open = 0;
  let review = 0;
  view.collections.forEach((c) => {
    if (c.status !== "ok") return;
    const by = c.by_state || {};
    Object.entries(by).forEach(([k, v]) => {
      if (k === "in_review") review += v;
      if (k === "open" || k === "ready" || k === "in_progress" || k === "in_review") open += v;
    });
  });
  const mails = view.mailbox.addresses.reduce((n, a) => n + a.pending + a.in_flight, 0);
  const day = view.spend.accounts.find((a) => a.account === "group" && a.window === "day");
  const cards = el("div", null, "cards");
  cards.setAttribute("role", "group");
  cards.setAttribute("aria-label", "Summary");
  const card = (big, small) => {
    const c = el("div", null, "card");
    c.append(el("b", big), el("span", small));
    return c;
  };
  cards.append(card(`${working} of ${members.length}`, "members working"));
  cards.append(card(String(open), `work items open, ${review} in review`));
  cards.append(card(String(mails), "mails waiting"));
  if (day && day.usd !== null && day.usd > 0) {
    const c = card(`$${day.used_usd} of $${day.usd}`, "spent today");
    const meter = el("div", null, "meter");
    meter.setAttribute("role", "img");
    const pct = Math.min(100, Math.round((100 * day.used_usd) / day.usd));
    meter.setAttribute("aria-label", `${pct} percent of the daily limit`);
    const bar = el("i");
    bar.style.width = `${pct}%`;
    meter.append(bar);
    c.append(meter);
    cards.append(c);
  } else if (day) {
    cards.append(card(`$${day.used_usd}`, "spent today"));
  }
  return cards;
}

function memberCard(pool, m) {
  const card = el("div", null, "member");
  const running = Boolean(m.active_task_id);
  const state = m.disabled ? "paused" : running ? "running" : "idle";
  const head = el("div");
  head.append(memberLink(selected, m.principal_id), document.createTextNode(" "), el("span", ROLE_WORDS[pool] || pool, "muted"));
  head.append(el("span", state, `state state-${state}`));
  card.append(head);
  const claim = m.claims && m.claims[0];
  card.append(el("div", running ? (claim ? `Working on ${claim}` : "Working") : "Waiting for work"));
  if (m.last_run) {
    const failed = m.last_run.outcome === "failed" || Boolean(m.last_run.failure_code);
    const outcome = failed ? `failed, ${failureWords(m.last_run.failure_code)}` : m.last_run.outcome === "succeeded" ? "finished" : String(m.last_run.outcome);
    card.append(el("div", `Last run ${outcome}, ${ago(m.last_run.finished_at)}`, m.last_run.outcome === "failed" ? "bad" : "muted"));
  } else {
    card.append(el("div", "Has not run yet", "muted"));
  }
  return card;
}

function overview(team) {
  const box = el("div");
  const paused = team.state === "paused";
  if (!team.view) {
    // Nothing could be read: each section says so, and the banner offers the retry.
    box.append(...heading("Work", paused), sectionError("work"), ...heading("Mail", paused), sectionError("mail"));
    box.append(...section("Waiting on", el("p", WAIT_BOARD_ERROR, "bad")));
    return box;
  }
  const view = team.view;
  box.append(note(`${view.group} (${view.namespace}): ${team.state}. Updated ${ago(view.as_of)}. Refreshes every 15 seconds.`));
  box.append(needsYou(view), summary(view));
  const grid = el("div", null, "grid");
  allMembers(view).forEach(({ pool, m }) => grid.append(memberCard(pool, m)));
  box.append(el("h3", "Members"), allMembers(view).length ? grid : note("No members."));
  box.append(...heading("Work", paused), work(view, team), ...section("Waiting on", waitingBoard(view)), ...heading("Mail", paused), mail(view));
  box.append(...section("Approvals", approvals(view)), ...section("Spend", spend(view)), ...section("Latest events", events(view)));
  return box;
}

function when(iso) {
  const date = new Date(iso);
  if (typeof iso !== "string" || Number.isNaN(date.getTime())) return null;
  const time = el("time", `${date.toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" })} UTC`);
  time.dateTime = date.toISOString();
  return time;
}

// The status banner above Work and Mail. Only fixed sentences and text from the API, as text.
function banner(team) {
  const box = el("div", null, "banner");
  box.setAttribute("role", "status");
  if (team.state !== "paused") {
    if (!team.error && team.view) return null;
    box.className = "banner banner-error";
    box.append(el("p", LOAD_ERROR));
    const retry = el("button", "Try again", "retry");
    retry.type = "button";
    retry.addEventListener("click", retryNow);
    box.append(retry);
    return box;
  }
  box.className = "banner banner-paused";
  const icon = el("span", null, "pause-icon");
  icon.setAttribute("aria-hidden", "true");
  icon.append(el("span"), el("span"));
  const text = el("div");
  const pause = team.pause || {};
  const line = el("p");
  const at = when(pause.since);
  if (at) line.append("Paused since ", at, ". ");
  line.append(`Reason: ${pause.reason || "not given"}.`);
  text.append(el("h2", "Team paused"), line, el("p", "Work and mail below are the last known state. Nothing is being processed."));
  box.append(icon, text);
  return box;
}

async function get(path) {
  const response = await fetch(path, { cache: "no-store" });
  const body = await response.json();
  if (!response.ok) throw new Error(body.code);
  return body;
}

async function post(path, body) {
  const response = await fetch(path, {
    method: "POST",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.code);
  return result;
}

// A paused team's supervisor is disabled, so its overview cannot be read: that refusal means paused.
function isPaused(team) {
  return team.state === "paused" || team.error === "principal_disabled";
}

function controlKeyOf(team) {
  if (!(team && team.controls && (!team.error || isPaused(team)))) return null;
  return `${team.name}/${isPaused(team)}`;
}

let controlKey = null;
let controlMessage = "";
// `?confirm=pause` (or `release`, the first board item's) opens that dialog on load: for screenshots of the dialog.
let autoOpen = new URLSearchParams(location.search).get("confirm");

// `?view=paused` shows every team as paused, for screenshots of the Resume state (preview only).
function previewPaused(list) {
  if (new URLSearchParams(location.search).get("view") !== "paused") return list;
  return list.map((t) => {
    if (!t.view) return t;
    const view = { ...t.view, state: "paused" };
    view.pools = (view.pools || []).map((p) => ({
      ...p,
      members: p.members.map((m) => ({ ...m, disabled: true, active_task_id: null })),
    }));
    return { ...t, state: "paused", view };
  });
}

// The controls area; made if the page has none, so the page always draws.
function controlsRoot() {
  let root = document.getElementById("controls");
  if (!root) {
    root = document.createElement("div");
    root.id = "controls";
    document.body.insertBefore(root, document.getElementById("team"));
  }
  return root;
}

// Every action asks first; the kernel and the host decide, not this page. `ask` shows the
// question, with an optional reason field, and runs `act(reason)` only on the confirming button.
function ask(team, { title, text, yes, reasonField, reasonLabel, act, done, failed }) {
  const root = controlsRoot();
  const box = el("div", null, "confirm");
  box.setAttribute("role", "alertdialog");
  box.setAttribute("aria-labelledby", "confirm-title");
  const heading = el("b", title);
  heading.id = "confirm-title";
  const reason = el("input");
  reason.placeholder = reasonLabel || "Reason (optional)";
  reason.maxLength = reasonLabel ? 500 : 200;
  reason.setAttribute("aria-label", reasonLabel || "Reason");
  const confirm = el("button", yes, "danger");
  const cancel = el("button", "Cancel");
  cancel.addEventListener("click", () => controls(team));
  const inline = el("p", "", "error");
  inline.setAttribute("role", "alert");
  confirm.addEventListener("click", async () => {
    if (reasonField && reasonLabel && !reason.value.trim()) {
      inline.textContent = "Give a reason.";
      reason.setAttribute("aria-invalid", "true");
      reason.focus();
      return;
    }
    confirm.disabled = cancel.disabled = true;
    try {
      await act(reason.value);
      controlMessage = done;
    } catch (error) {
      controlMessage = failed;
    }
    await refresh();
    controls(teams.find((t) => t.name === team.name));
  });
  const row = el("div", null, "actions");
  row.append(confirm, cancel);
  box.append(heading, el("p", text));
  if (reasonField) box.append(reason, inline);
  box.append(row);
  const status = el("p", "", "muted");
  status.setAttribute("role", "status");
  root.replaceChildren(box, status);
  (reasonField ? reason : confirm).focus();
  box.scrollIntoView({ block: "center" });
}

// Taking a stuck claim back: asks for a reason first; the kernel checks the supervisor live.
function releaseButton(team, collection, record) {
  const button = el("button", "Release claim…", "release");
  button.setAttribute("aria-label", `Release claim on ${record.title || record.record_id}`);
  button.addEventListener("click", () => ask(team, {
    title: "Take this claim back?",
    text: `${record.title || record.record_id} goes back to the queue and its holder stops working on it. This is recorded with your reason.`,
    yes: "Yes, release the claim",
    reasonField: true,
    reasonLabel: "Reason (required)",
    act: (reason) => {
      if (!reason.trim()) return Promise.reject(new Error("reason"));
      return post("/api/release", { team: team.name, collection, record_id: record.record_id, reason: reason.trim() });
    },
    done: "Claim released.",
    failed: "Could not release the claim. Give a reason, check that it is still held, then try again.",
  }));
  return button;
}

// Team-wide Pause / Resume.
function controls(team) {
  const root = controlsRoot();
  controlKey = controlKeyOf(team);
  if (!controlKey) return root.replaceChildren();
  const paused = isPaused(team);
  const verb = paused ? "resume" : "pause";
  const status = el("p", controlMessage, "muted");
  status.setAttribute("role", "status");
  const actions = el("div", null, "actions");
  const start = el("button", paused ? "Resume team" : "Pause team", paused ? "" : "danger");
  start.addEventListener("click", () => ask(team, {
    title: paused ? `Resume ${team.name}?` : `Pause ${team.name}?`,
    text: paused
      ? "The members can start new runs again. This is recorded in the audit log."
      : "Every unfinished run stops and nothing new starts until you resume. This is recorded in the audit log.",
    yes: paused ? "Yes, resume the team" : "Yes, pause the team",
    reasonField: !paused,
    act: (reason) => post("/api/control", { team: team.name, action: verb, confirm: true, ...(paused ? {} : { reason }) }),
    done: paused ? "Team resumed." : "Team paused.",
    failed: `Could not ${verb} the team. Check the team status, then try again.`,
  }));
  actions.append(start);
  root.replaceChildren(actions, status);
  if (autoOpen) {
    const wanted = autoOpen === "release" ? document.querySelector("button.release") : start; // release, pause, or resume when paused
    autoOpen = null;
    if (wanted) wanted.click();
  }
}

let teams = [];
let selected = new URLSearchParams(location.search).get("team");  // a link or screenshot may open on one team
let filter = { member: "", item: "" };
let mailRun = 0;
let drawn = false;

function retryNow() {
  showLoading();
  refresh();
}

function showLoading() {
  const box = el("div", "Checking team status…", "banner");
  box.setAttribute("role", "status");
  document.getElementById("team").replaceChildren(box);
  drawn = false;
}

function selectTeam(name) {
  if (name === selected) return;
  selected = name;
  filter = { member: "", item: "" };
  draw();
}

// One card per team: its state, how many members work, and the work in flight.
function teamCard(team) {
  const state = team.state || "stalled";
  const card = el("article", null, `tcard state-${state}`);
  const head = el("h3", team.name);
  head.append(el("span", team.state || "unreadable", `state state-${state}`));
  card.append(head);
  const view = team.view;
  if (!view) return card.append(el("p", "Could not be read.", "bad")), card;
  const members = allMembers(view);
  const working = members.filter(({ m }) => m.active_task_id).length;
  let open = 0;
  let review = 0;
  view.collections.filter((c) => c.status === "ok").forEach((c) => {
    const by = c.by_state || {};
    review += by.in_review || 0;
    open += (by.open || 0) + (by.ready || 0) + (by.in_progress || 0) + (by.in_review || 0);
  });
  card.append(el("p", `${working} of ${members.length} members working`));
  card.append(el("p", `${open} work items open, ${review} in review`));
  return card;
}

// Cross-team: what needs the owner, each with a tag, from every readable team.
function crossNeeds() {
  const out = [];
  teams.forEach((team) => {
    const view = team.view;
    if (team.state === "stalled") out.push({ tag: "Stalled", kind: "bad", title: `${team.name}: team is stalled`, detail: "Open the team to see why" });
    if (team.state === "paused") {
      const why = (team.pause && team.pause.reason) || "no reason given";
      out.push({ tag: "Paused", kind: "warn", title: `${team.name}: paused`, detail: why });
    }
    if (!view) return;
    const asked = view.supervisor_mail;
    if (asked && asked.unanswered > 0) {
      asked.items.forEach((m) => out.push({ tag: "Question", kind: "", title: `${team.name}: "${m.preview}"`, detail: `Asked by ${shortName(m.from)} ${ago(m.sent_at)}` }));
    }
    view.approvals.items
      .filter((a) => a.state === "pending")
      .forEach((a) => out.push({ tag: "Approve", kind: "", title: `${team.name}: ${a.operation}`, detail: `on ${a.resource}, waiting for you` }));
    view.collections
      .filter((c) => c.status === "ok")
      .forEach((c) => c.claimed
        .filter((r) => r.updated_at && (Date.now() - Date.parse(r.updated_at)) / 1000 > STUCK_SECONDS)
        .forEach((r) => out.push({ tag: "Stalled", kind: "bad", title: `${team.name}: ${r.title || r.record_id}`, detail: `No progress for ${ago(r.updated_at).replace(" ago", "")}, held by ${shortName(r.holder)}` })));
  });
  return out;
}

function crossNeedsBox() {
  const items = crossNeeds();
  const box = el("section", null, "xneeds");
  const h = el("h2", "Needs you");
  if (items.length) h.append(el("span", items.length));
  box.append(h);
  if (!items.length) return box.append(el("p", "Nothing needs you right now.", "muted")), box;
  items.slice(0, 5).forEach((n) => {
    const row = el("div", null, "need");
    const text = el("div");
    text.append(el("b", n.title), el("small", n.detail));
    row.append(el("span", n.tag, `tag ${n.kind}`), text);
    box.append(row);
  });
  const more = items.length - 5;
  if (more > 0) {
    const link = el("button", `Show all ${items.length} on the Needs you page`, "more");
    link.addEventListener("click", () => location.assign("/needs"));
    box.append(link);
  }
  return box;
}

function crossSummary() {
  let running = 0;
  let stalled = 0;
  let review = 0;
  let spent = 0;
  let limit = 0;
  teams.forEach((team) => {
    if (team.state === "running") running += 1;
    if (team.state === "stalled") stalled += 1;
    if (!team.view) return;
    team.view.collections.filter((c) => c.status === "ok").forEach((c) => { review += (c.by_state || {}).in_review || 0; });
    const day = team.view.spend.accounts.find((a) => a.account === "group" && a.window === "day");
    if (day) {
      spent += Number(day.used_usd) || 0;
      limit += Number(day.usd) || 0;
    }
  });
  const box = el("div", null, "sum");
  box.setAttribute("role", "group");
  box.setAttribute("aria-label", "All teams");
  const cell = (big, small, cls) => {
    const c = el("div");
    c.append(el("b", big, cls), small);
    return c;
  };
  box.append(cell(String(running), "running"), cell(String(stalled), "stalled", stalled ? "bad" : ""), cell(String(review), "in review"));
  box.append(cell(`$${spent.toFixed(2)}`, limit ? `of $${limit.toFixed(0)} today` : "spent today"));
  return box;
}

function overviewCards() {
  const box = document.getElementById("overview");
  const top = document.getElementById("xtop");
  if (top) top.replaceChildren(crossNeedsBox(), crossSummary());
  if (box) box.replaceChildren(...teams.map(teamCard));
}

function tabs() {
  overviewCards();
  const bar = document.getElementById("tabs");
  bar.replaceChildren(
    ...teams.map((team) => {
      const tab = el("button");
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-selected", String(team.name === selected));
      const state = team.state || "unreadable";
      tab.append(el("i", null, `dot state-${team.state || "stalled"}`), document.createTextNode(team.name));
      tab.append(el("span", state, `state state-${team.state || "stalled"}`));
      tab.addEventListener("click", () => selectTeam(team.name));
      return tab;
    }),
  );
}

// One message, collapsed to a heading line; the body opens on tap. Every string is put in as text,
// never as markup, and nothing becomes a link.
function message(m) {
  const box = el("details", null, "message");
  const who = (p) => (p.role ? `${p.role} (${p.address})` : p.address);
  const kind = m.kind === "notice" ? " [notice]" : "";
  const item = m.item ? `; about ${m.item.collection}/${m.item.record_id}` : "";
  const delivery = Object.entries(m.deliveries).map(([k, v]) => `${k} ${v}`).join(", ");
  const texts = m.parts.map((part) =>
    typeof part.text === "string" ? part.text : JSON.stringify(part.data === undefined ? part : part.data, null, 2),
  );
  const first = (texts[0] || "").split("\n").find((l) => l.trim()) || "(no text)";
  const summary = el("summary");
  summary.append(
    el("span", `${m.sent_at}${kind}: ${who(m.from)} to ${who(m.to)}${item}${delivery ? `; ${delivery}` : ""}`, "head"),
    el("span", first.length > 100 ? `${first.slice(0, 100)}…` : first, "first"),
  );
  box.append(summary);
  texts.forEach((text) => box.append(el("pre", text)));
  return box;
}

async function loadMail(team, after, list, more, run) {
  const query = new URLSearchParams({ team: team.name });
  if (filter.member) query.set("member", filter.member);
  if (filter.item) query.set("item", filter.item);
  if (after) query.set("after", after);
  try {
    const page = await get(`/api/mail?${query}`);
    if (run !== mailRun) return;
    list.append(...page.items.map(message));
    if (!list.children.length) list.append(note("No messages."));
    more.replaceChildren();
    if (page.next) {
      const next = el("button", "Load older");
      next.addEventListener("click", () => loadMail(team, page.next, list, more, run));
      more.append(next);
    }
    more.append(note(`${page.total} matching`));
  } catch (error) {
    if (run === mailRun) more.replaceChildren(sectionError("mail"));
  }
}

function mailView(team) {
  const run = ++mailRun;
  const root = document.getElementById("mail");
  const list = el("div");
  const more = el("div");
  const member = el("select");
  member.append(el("option", "Any member"));
  member.firstChild.value = "";
  if (team.view) {
    team.view.pools.forEach((pool) =>
      pool.members.forEach((m) => {
        const option = el("option", m.principal_id);
        option.value = m.principal_id;
        member.append(option);
      }),
    );
  }
  member.value = filter.member;
  const item = el("input");
  item.placeholder = "Item: collection/record-id";
  item.maxLength = 200;
  item.value = filter.item;
  const apply = el("button", "Filter");
  apply.addEventListener("click", () => {
    filter = { member: member.value, item: item.value.trim() };
    mailView(team);
  });
  const paused = team.state === "paused";
  document.getElementById("mail-note").hidden = !paused;
  root.replaceChildren(el("div", null, "filters"), list, more);
  root.firstChild.append(member, item, apply);
  loadMail(team, "", list, more, run);
}

// ---- Message box: send to a role pool or one member of the selected team, and see replies. ----
const PAUSED_SEND = "Team paused. Messages cannot be sent until the team is resumed.";
const SEND_FAILED = "We could not send your message. Try again in a moment.";
let boxTeam = null;
let boxSignature = "";
let pendingSend = null;
let repliesRun = 0;

function recipients(view) {
  const pools = view.pools.map((p) => ({ label: `${view.group}.${p.name}`, to: { pool: p.name } }));
  const people = [];
  view.pools.forEach((p) => p.members.forEach((m) => people.push({ label: m.principal_id, to: { instance: m.principal_id } })));
  return { pools, people };
}

function group(label, list) {
  const g = el("optgroup");
  g.label = label;
  list.forEach((r) => {
    const o = el("option", r.label);
    o.value = JSON.stringify(r.to);
    g.append(o);
  });
  return g;
}

async function sendMessage(team, select, text, status, button) {
  status.className = "";
  status.removeAttribute("role");
  if (!text.value.trim()) {
    status.textContent = "Write a message first.";
    status.className = "bad";
    status.setAttribute("role", "alert");
    return;
  }
  const body = { team, to: JSON.parse(select.value), text: text.value, client_key: "" };
  if (!pendingSend || pendingSend.team !== team || pendingSend.value !== select.value || pendingSend.text !== text.value) {
    pendingSend = { team, value: select.value, text: text.value, key: "dash-" + crypto.randomUUID() };
  }
  body.client_key = pendingSend.key;
  button.disabled = true;
  status.textContent = "Sending…";
  try {
    await post("/api/team-message", body);
    const to = select.selectedOptions[0].textContent;
    status.textContent = `Sent to ${to} at ${new Date().toLocaleTimeString("en-US", { timeZone: "UTC" })} UTC.`;
    status.className = "ok";
    status.setAttribute("role", "status");
    text.value = "";
    pendingSend = null;
    loadReplies(team);
  } catch (error) {
    status.textContent = SEND_FAILED;
    status.className = "bad";
    status.setAttribute("role", "alert");
  } finally {
    button.disabled = false;
  }
}

async function loadReplies(team) {
  const run = ++repliesRun;
  const list = document.getElementById("replies");
  if (!list) return;
  try {
    const found = await get(`/api/team-replies?${new URLSearchParams({ team })}`);
    if (run !== repliesRun) return;
    if (!found.length) return list.replaceChildren(note("No replies yet."));
    list.replaceChildren(
      ...found.map((m) => {
        const item = el("div", null, "reply");
        const head = el("div");
        head.append(el("b", m.sender_id), " ");
        const at = when(m.created_at);
        if (at) {
          at.className = "muted";
          head.append(at);
        }
        const text = m.parts.map((p) => (p.text !== undefined ? p.text : JSON.stringify(p.data))).join("\n");
        item.append(head, el("pre", text));
        return item;
      }),
    );
  } catch (error) {
    if (run === repliesRun) list.replaceChildren(sectionError("replies"));
  }
}

// Built once per team and state, so what is being typed survives the 15-second refresh.
function messageBox(team) {
  const root = document.getElementById("messagebox");
  if (!team || !team.view) {
    boxTeam = null;
    boxSignature = "";
    return root.replaceChildren();
  }
  const paused = isPaused(team);
  const { pools, people } = recipients(team.view);
  const signature = JSON.stringify([team.name, paused, pools, people]);
  if (signature === boxSignature) return;
  const same = boxTeam === team.name;
  const keep = same ? { to: document.getElementById("msg-to"), text: document.getElementById("msg-text"), status: document.getElementById("msg-status") } : null;
  const previous = keep && keep.to && keep.text ? { to: keep.to.value, text: keep.text.value, status: keep.status ? keep.status.cloneNode(true) : null } : null;
  boxTeam = team.name;
  boxSignature = signature;
  const card = el("div", null, "composer");
  const toLabel = el("label", "To");
  toLabel.htmlFor = "msg-to";
  const select = el("select");
  select.id = "msg-to";
  select.append(group("Role pools", pools), group("Members", people));
  const textLabel = el("label", "Message");
  textLabel.htmlFor = "msg-text";
  const text = el("textarea");
  text.id = "msg-text";
  text.maxLength = 4000;
  const button = el("button", "Send", "send");
  button.type = "button";
  const status = el("p");
  status.id = "msg-status";
  if (previous) {
    if ([...select.options].some((o) => o.value === previous.to)) select.value = previous.to;
    text.value = previous.text;
    if (previous.status && !paused) {
      status.textContent = previous.status.textContent;
      status.className = previous.status.className;
      if (previous.status.getAttribute("role")) status.setAttribute("role", previous.status.getAttribute("role"));
    }
  }
  if (paused) {
    select.disabled = text.disabled = button.disabled = true;
    const banner = el("div", PAUSED_SEND, "banner");
    banner.setAttribute("role", "status");
    card.append(banner);
  }
  button.addEventListener("click", () => sendMessage(team.name, select, text, status, button));
  card.append(toLabel, select, textLabel, text, button, status);
  const replies = el("div");
  replies.id = "replies";
  replies.append(note("Loading…"));
  root.replaceChildren(el("h3", "Send a message"), card, el("h3", "Replies"), replies);
  loadReplies(team.name);
}

function paint(team) {
  const found = banner(team);
  const top = document.querySelector("#team .status");
  top.replaceChildren(...(found ? [found] : []));
  document.querySelector("#team .scroll").replaceChildren(overview(team));
}

function draw() {
  tabs();
  const team = teams.find((t) => t.name === selected);
  const target = document.getElementById("team");
  if (!team) {
    drawn = false;
    return target.replaceChildren(note("No team."));
  }
  target.replaceChildren(el("h2", team.name), el("div", null, "status"), el("div", null, "scroll"));
  drawn = true;
  paint(team);
  boxSignature = "";
  messageBox(team);
  mailView(team);
  controls(team);
}

async function refresh() {
  try {
    teams = previewPaused((await get("/api/status")).teams);
    const before = selected;
    if (!teams.some((t) => t.name === selected)) selected = teams.length ? teams[0].name : null;
    if (before === selected && drawn) {
      // Keep the open mail view and its filters; only the tabs, banner and overview are redrawn.
      tabs();
      const team = teams.find((t) => t.name === selected);
      if (team) paint(team);
      messageBox(team);
      if (team) loadReplies(team.name);
      if (team) document.querySelector("#team .scroll").replaceChildren(overview(team));
      if (team && controlKeyOf(team) !== controlKey) controls(team);
    } else {
      draw();
    }
  } catch (error) {
    drawn = false;
    document.getElementById("tabs").replaceChildren();
    const failed = banner({ error: "unreadable" });
    document.getElementById("team").replaceChildren(failed);
  }
}

refresh();
setInterval(refresh, 15000);
