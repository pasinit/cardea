"use strict";

// The page renders what the dashboard server derived from the kernel's owner-needs view
// (GET /api/needs): blocked teams, what waits on the owner (with its action inline), the
// undeliverable mail, and a short digest of updates with repeats folded. The owner's decisions
// go through POST /api/decide, /api/team-message and /api/dead-mail. Needs dashboard_common.js.
// Everything from the API is untrusted text: it is only ever put in with textContent, and a
// link only when it is an https or same-site address.

const REFRESH_MS = 30000;
const DEAD_SHOWN = 3;
const DIGEST_SHOWN = 3;

let data = null;
let lastOk = 0;
const waiting = new Map(); // key -> {node, settled}: cards stay put once drawn
const dead = new Map();
const signatures = { blocked: "", paused: "", digest: "" };
const expanded = new Set(); // digest teams the owner expanded, kept through a refresh

const byId = (id) => document.getElementById(id);

function link(url, label, fragment) {
  if (typeof url !== "string" || !/^(https:\/\/|\/)[^\s<>"']+$/.test(url)) return null;
  const a = el("a", label);
  a.href = url + fragment;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function banner(text, className, role, action) {
  const box = el("p", text + " ", className);
  box.setAttribute("role", role || "status");
  if (action) box.append(action);
  return box;
}

function button(label, className, onClick) {
  const b = el("button", label, className);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}

function cap(text) {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

// ---- a card whose answer the owner types: Answer, then Send ------------------------------

// `send(text)` records it or throws. The form opens on the button and keeps what is typed.
function composer(card, { open, placeholder, submit, required, send, success }) {
  const form = el("form");
  form.hidden = true;
  const field = el("label", null, "field");
  field.append(el("span", placeholder));
  const text = el("textarea");
  text.maxLength = 4000;
  field.append(text);
  const row = el("div", null, "actions");
  const sendBtn = el("button", submit, "primary");
  sendBtn.type = "submit";
  const cancel = button("Cancel", "", () => {
    form.hidden = true;
    opener.hidden = false;
    note.replaceChildren();
  });
  row.append(sendBtn, cancel);
  const note = el("div");
  form.append(field, row, note);
  const opener = button(open, "primary", () => {
    form.hidden = false;
    opener.hidden = true;
    text.focus();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    note.replaceChildren();
    if (required && !text.value.trim()) {
      note.append(banner(required, "fail", "alert"));
      text.focus();
      return;
    }
    sendBtn.disabled = cancel.disabled = text.disabled = true;
    try {
      const done = await send(text.value);
      card.settle(success(done));
    } catch (error) {
      sendBtn.disabled = cancel.disabled = text.disabled = false;
      note.append(banner("Could not record this. Nothing was saved. Try again.", "fail", "alert"));
    }
  });
  return { opener, form };
}

// A paused team's questions stay: the kernel serves the list, and refuses the owner's actions
// until the team resumes. They are shown, disabled, with the reason, never hidden.
function lock(node, team, verb) {
  node.querySelectorAll("button, textarea").forEach((control) => { control.disabled = true; });
  node.querySelectorAll("form").forEach((form) => { form.hidden = true; });
  node.querySelectorAll("button[hidden]").forEach((control) => { control.hidden = false; });
  node.append(el("p", `Resume ${team} to ${verb}.`, "row-note"));
}

function needCard(key, title, meta, kind) {
  const node = el("article", null, `need ${kind ? `kind-${kind}` : ""}`.trim());
  node.dataset.key = key;
  node.append(el("p", meta, "meta"), el("h3", title));
  const state = { node, settled: false };
  state.settle = (message) => {
    state.settled = true;
    const done = el("p", message, "done");
    done.setAttribute("role", "status");
    node.replaceChildren(done);
  };
  return state;
}

function metaLine(who, team, stamp, multi) {
  return [who, multi ? team : "", stamp ? ago(stamp) : ""].filter(Boolean).join(" · ");
}

function questionCard(team, q, multi, paused) {
  const card = needCard(`q:${q.message_id}`, q.text || q.title, metaLine(q.who ? q.who.name : q.sender, team, q.created_at, multi), "question");
  const key = "needs-" + q.message_id.replace(/[^A-Za-z0-9._:-]/g, "").slice(0, 100);
  const { opener, form } = composer(card, {
    open: "Answer",
    placeholder: "Your answer",
    submit: "Send answer",
    required: "Write your answer first.",
    send: (text) => post("/api/team-message", { team, to: { instance: q.sender }, text, client_key: key }),
    success: () => "Answer sent.",
  });
  card.node.append(opener, form);
  if (paused) lock(card.node, team, "answer");
  return card;
}

function itemCard(team, item, multi, paused) {
  const mock = item.mock_version !== null;
  const since = item.waiting_since ? `waiting ${ago(item.waiting_since).replace(" ago", "")}` : "waiting";
  const card = needCard(`i:${item.record_id}`, item.needed, [multi ? team : "", since].filter(Boolean).join(" · "), "item");
  card.node.title = item.title || "";
  if (mock) {
    const links = el("p", null, "links");
    const parts = [link(item.mock_url, "Phone (390px)", "#width=390"), link(item.mock_url, "Desktop (1280px)", "#width=1280"), link(item.mock_url, "Open the mock", "")];
    if (parts.every(Boolean)) parts.forEach((a) => links.append(a));
    else links.append("The item names no mock address yet.");
    card.node.append(links);
  }
  const decide = (decision) => (text) => post("/api/decide", { team, record_id: item.record_id, decision, comment: text });
  const said = (done) => `${done.decision === "approve" ? "Approved" : done.decision === "answer" ? "Answer sent" : "Changes requested"}. Recorded as “${done.recorded_as}”.`;
  if (mock) {
    const changes = composer(card, {
      open: "Request changes",
      placeholder: "What should change?",
      submit: "Send changes",
      required: "Add a comment to request changes.",
      send: decide("request_changes"),
      success: said,
    });
    const actions = el("div", null, "actions");
    const approve = button("Approve", "primary", async () => {
      approve.disabled = true;
      try {
        card.settle(said(await decide("approve")("")));
      } catch (error) {
        approve.disabled = false;
        card.node.append(banner("Could not record your decision. Nothing was saved.", "fail", "alert"));
      }
    });
    changes.opener.className = "";
    actions.append(approve, changes.opener);
    card.node.append(actions, changes.form);
  } else {
    const { opener, form } = composer(card, {
      open: "Answer",
      placeholder: "Your answer",
      submit: "Send answer",
      required: "Write your answer first.",
      send: decide("answer"),
      success: said,
    });
    card.node.append(opener, form);
  }
  if (paused) lock(card.node, team, mock ? "decide" : "answer");
  return card;
}

function deadRow(team, d, multi, paused) {
  const row = el("li", null, "item");
  row.dataset.key = `d:${d.delivery_id}`;
  row.append(el("span", `To ${d.who ? d.who.name : d.recipient}`, "who"));
  const what = el("div", null, "what");
  what.append(expandable(el("p", d.text || d.title, "text clamp")));
  const tries = d.attempts === 1 ? "1 attempt" : `${d.attempts} attempts`;
  what.append(el("p", [multi ? team : "", `failed ${ago(d.failed_at)}`, tries].filter(Boolean).join(" · "), "row-note"));
  row.append(what);
  const state = { node: row, settled: false };
  const note = el("div");
  const act = el("div", null, "act");
  const buttons = [];
  async function choose(action) {
    note.replaceChildren();
    buttons.forEach((b) => { b.disabled = true; });
    try {
      await post("/api/dead-mail", { team, delivery_id: d.delivery_id, action });
      state.settled = true;
      const done = el("p", action === "retry" ? "Queued to be sent again." : "Discarded.", "done");
      done.setAttribute("role", "status");
      act.replaceChildren(done);
    } catch (error) {
      buttons.forEach((b) => { b.disabled = false; });
      note.append(banner("Could not record your choice. Nothing was saved.", "fail", "alert"));
    }
  }
  [["Retry", "retry"], ["Discard", "discard"]].forEach(([label, action]) => {
    const b = button(label, "", () => choose(action));
    buttons.push(b);
    act.append(b);
  });
  act.append(note);
  if (paused) {
    buttons.forEach((b) => { b.disabled = true; });
    act.append(el("p", "Resume to retry or discard.", "row-note"));
  }
  row.append(act);
  return state;
}

// ---- blocked teams ------------------------------------------------------------------------

function renderBlocked() {
  const blocked = data.blocked || [];
  const signature = JSON.stringify(blocked.map((b) => [b.team, b.blockers.map((x) => [x.code, x.count, x.last_at])]));
  byId("blocked-box").hidden = blocked.length === 0;
  if (signature === signatures.blocked) return;
  signatures.blocked = signature;
  byId("blocked").replaceChildren(
    ...blocked.map((entry) => {
      const box = el("section", null, "alert bad");
      box.append(el("h3", `${entry.team} is blocked`));
      entry.blockers.forEach((b) => {
        const line = el("p");
        line.append(el("b", `${cap(b.summary)} ×${b.count} in ${b.span}`));
        line.append(` · ${b.who.map((w) => w.name).join(", ")} · last `, when(b.last_at));
        box.append(line);
      });
      const open = button(`Open ${entry.team}`, "", () => location.assign(`/?${new URLSearchParams({ team: entry.team })}`));
      box.append(open);
      return box;
    }),
  );
}

// ---- paused teams: nothing waits on the owner there, and the team says why ---------------

function renderPaused() {
  const paused = data.paused || [];
  const signature = JSON.stringify(paused);
  byId("paused-box").hidden = paused.length === 0;
  if (signature === signatures.paused) return;
  signatures.paused = signature;
  byId("paused").replaceChildren(
    ...paused.map((entry) => {
      const box = el("section", null, "alert");
      box.append(el("h3", `${entry.team} is paused`));
      const line = el("p", null, "meta");
      line.append(entry.since ? "Paused " : "Paused", entry.since ? when(entry.since) : "", entry.reason ? `: ${entry.reason.replace(/\.+$/, "")}.` : ".", " Its questions and mail are listed below; resume it to answer them.");
      box.append(line);
      if (entry.was_blocked) box.append(el("p", `It was blocked: ${lowerFirst(entry.was_blocked)}.`, "meta"));
      box.append(button(`Open ${entry.team}`, "", () => location.assign(`/?${new URLSearchParams({ team: entry.team })}`)));
      return box;
    }),
  );
}

// ---- reconciling cards: a new one is added at the end, a settled one stays -----------------

function reconcile(map, container, desired) {
  const keys = new Set(desired.map(([key]) => key));
  for (const [key, state] of map) {
    if (!keys.has(key) && !state.settled) {
      state.node.remove();
      map.delete(key);
    }
  }
  desired.forEach(([key, build]) => {
    if (map.has(key)) return;
    const state = build();
    map.set(key, state);
    container.append(state.node);
  });
}

// Show the first `shown` rows and a button for the rest; the button goes in `host`.
function showMore(host, rows, shown, label, onOpen) {
  host.querySelectorAll(".more-btn").forEach((b) => b.remove());
  rows.forEach((row, i) => { row.hidden = i >= shown && !row.dataset.shown; });
  const hidden = rows.filter((row) => row.hidden);
  if (!hidden.length) return;
  const more = button(`Show ${hidden.length} more ${label}`, "ghost more-btn", () => {
    hidden.forEach((row) => { row.hidden = false; row.dataset.shown = "1"; });
    more.remove();
    if (onOpen) onOpen();
  });
  host.append(more);
}

// ---- digest ------------------------------------------------------------------------------

function renderDigest() {
  const teams = data.teams.filter((t) => t.digest && t.digest.groups.length);
  const signature = JSON.stringify(teams.map((t) => [t.team, t.digest.groups.map((g) => [g.message_id, g.count, g.last_at])]));
  byId("digest-box").hidden = teams.length === 0;
  if (signature === signatures.digest) return;
  signatures.digest = signature;
  const multi = data.teams.length > 1;
  byId("digest").replaceChildren(
    ...teams.map((t) => {
      const box = el("div");
      if (multi) box.append(el("h3", t.team, "digest-team"));
      const list = el("ul", null, "rows");
      t.digest.groups.forEach((g) => {
        const row = el("li", null, "item");
        const who = el("span", null, "who who-line");
        const at = when(g.last_at);
        at.className = "meta";
        who.append(el("span", g.who.name), at);
        const what = el("div", null, "what");
        what.append(expandable(el("p", g.text, "text clamp")));
        if (g.count > 1) {
          const repeat = el("p", null, "row-note");
          repeat.append(span(`×${g.count}`, "tag"), " first sent ", when(g.first_at));
          what.append(repeat);
        }
        row.append(who, what);
        list.append(row);
      });
      box.append(list);
      showMore(box, [...list.children], expanded.has(t.team) ? list.children.length : DIGEST_SHOWN, "updates", () => expanded.add(t.team));
      return box;
    }),
  );
}

function span(text, className) {
  return el("span", text, className);
}

// ---- the page ----------------------------------------------------------------------------

function summary(items, questions, deadCount) {
  const parts = [];
  if (questions) parts.push(plural(questions, "question"));
  if (items) parts.push(plural(items, "item") + " to decide");
  if (deadCount) parts.push(plural(deadCount, "undeliverable message"));
  return parts.join(" · ");
}

function render() {
  const multi = data.teams.length > 1;
  const failed = data.teams.filter((t) => t.error).map((t) => t.team);
  const cards = [];
  const rows = [];
  data.teams.forEach((t) => {
    const mark = t.paused ? ":paused" : ""; // resuming rebuilds the card with its actions on
    (t.items || []).forEach((i) => cards.push([i.waiting_since || "", `i:${i.record_id}${mark}`, () => itemCard(t.team, i, multi, t.paused)]));
    (t.questions || []).forEach((q) => cards.push([q.created_at || "", `q:${q.message_id}${mark}`, () => questionCard(t.team, q, multi, t.paused)]));
    (t.dead_mail || []).forEach((d) => rows.push([d.failed_at || "", `d:${d.delivery_id}${mark}`, () => deadRow(t.team, d, multi, t.paused)]));
  });
  cards.sort((a, b) => (a[0] || "\uffff").localeCompare(b[0] || "\uffff")); // the longest wait first
  rows.sort((a, b) => a[0].localeCompare(b[0]));
  reconcile(waiting, byId("list"), cards.map(([, key, build]) => [key, build]));
  reconcile(dead, byId("dead"), rows.map(([, key, build]) => [key, build]));
  const open = (prefix) => [...waiting].filter(([key, c]) => key.startsWith(prefix) && !c.settled).length;
  const questions = open("q:");
  const items = open("i:");
  const deadOpen = [...dead.values()].filter((c) => !c.settled).length;
  const total = questions + items + deadOpen;
  byId("waiting-box").hidden = waiting.size === 0;
  byId("dead-box").hidden = dead.size === 0;
  showMore(byId("dead-more"), [...byId("dead").children], DEAD_SHOWN, "messages");
  renderBlocked();
  renderPaused();
  renderDigest();
  const nothing = waiting.size === 0 && dead.size === 0 && !failed.length;
  byId("count").textContent = nothing ? "" : failed.length && !total ? "Some teams could not be read." : summary(items, questions, deadOpen);
  byId("empty").hidden = !nothing;
  document.title = total ? `Needs you (${total})` : "Needs you";
  const badge = byId("badge");
  badge.hidden = total === 0;
  badge.textContent = String(total);
  badge.setAttribute("aria-label", `${total} waiting`);
  byId("status").replaceChildren(...(failed.length ? [banner(`Could not read: ${failed.join(", ")}.`, "offline", "alert")] : []));
  tick();
  byId("stamp").textContent = `Updated ${ago(new Date(lastOk).toISOString())}`;
}

function offline(on) {
  const box = byId("offline");
  box.hidden = !on;
  if (on) box.textContent = lastOk ? `Cannot reach the dashboard. Showing the last data, from ${ago(new Date(lastOk).toISOString())}.` : "Cannot reach the dashboard. Retrying.";
}

async function refresh() {
  try {
    data = await get("/api/needs");
    lastOk = Date.now();
    offline(false);
    render();
  } catch (error) {
    offline(true);
    if (!data) {
      byId("count").textContent = "";
      byId("status").replaceChildren(banner("Could not load the list.", "offline", "alert", button("Retry", "", () => refresh())));
    }
  }
}

setInterval(() => { tick(); if (lastOk) byId("stamp").textContent = `Updated ${ago(new Date(lastOk).toISOString())}`; }, 30000);
refresh();
setInterval(refresh, REFRESH_MS);
