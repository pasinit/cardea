"use strict";

// The Teams page renders what the dashboard server derived (`health`, `roster`, `work`,
// `recent` on each team of /api/status): the page decides nothing, it only draws. Needs
// dashboard_common.js. Everything from the API is put in as text, never as markup or a link.

const LABELS = { running: "Running", idle: "Quiet", paused: "Paused", blocked: "Blocked", stalled: "Stalled", unreachable: "Unreachable" };
const RANK = { blocked: 0, unreachable: 1, stalled: 2, running: 3, idle: 4, paused: 5 }; // the cards, worst first
const LOAD_ERROR = "We could not load this team. Try again in a moment.";
const PAUSED_RELEASE = "Paused. Claims can't be released until the team resumes.";
const PAUSED_SEND = "Team paused. Messages cannot be sent until the team is resumed.";
const SEND_FAILED = "We could not send your message. Try again in a moment.";
const STALE_MS = 24 * 3600 * 1000;
const FLIGHT_SHOWN = 5;
const REPLIES_SHOWN = 4;
const REFRESH_MS = 15000;

let teams = [];
let selected = new URLSearchParams(location.search).get("team"); // a link or screenshot may open on one team
let lastOk = 0;
let view = null; // the slots of the selected team's page, and what each last drew
const open = new Set(); // panels the owner opened, kept through a refresh

// ---- small helpers ----------------------------------------------------------------------

function levelOf(team) {
  if (team.error && team.error !== "principal_disabled") return "unreachable";
  if (team.health) return team.health.level;
  return { stalled: "stalled", paused: "paused", running: "running" }[team.state] || "idle";
}

function money(usd) {
  if (usd === null || usd === undefined) return "";
  return `$${usd >= 100 ? Math.round(usd).toLocaleString() : usd.toFixed(2)}`;
}

function sum(list, pick) {
  return list.reduce((n, t) => n + (pick(t) || 0), 0);
}

function needsText(n) {
  const parts = [];
  if (n.questions) parts.push(plural(n.questions, "question"));
  if (n.items) parts.push(plural(n.items, "item") + " to decide");
  if (n.dead_mail) parts.push(plural(n.dead_mail, "undeliverable message"));
  return parts.join(" · ");
}

function span(text, className) {
  return el("span", text, className);
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// Draw a slot only when what it shows changed, so a refresh moves nothing under the reader.
function mount(key, signature, build) {
  const slot = view.slots[key];
  const wanted = typeof signature === "string" ? signature : JSON.stringify(signature);
  if (view.sig[key] === wanted) return;
  view.sig[key] = wanted;
  const built = build();
  slot.replaceChildren(...(Array.isArray(built) ? built : built ? [built] : []));
}

function panel(key, title, hint, body, onOpen) {
  const box = el("details", null, "panel");
  box.dataset.key = key;
  const head = el("summary");
  head.append(span(title));
  if (hint) head.append(span(hint, "muted"));
  box.append(head, body);
  box.open = open.has(key);
  box.addEventListener("toggle", () => {
    if (box.open) {
      open.add(key);
      if (onOpen) onOpen();
    } else open.delete(key);
  });
  if (box.open && onOpen) onOpen();
  return box;
}

// ---- the three answers --------------------------------------------------------------------

function tile(id, className, big, sub) {
  const node = document.getElementById(id);
  node.className = `answer ${className}`.trim();
  setText(node.querySelector(".big"), big);
  setText(node.querySelector(".sub"), sub);
}

function renderAnswers() {
  const levels = teams.map(levelOf);
  const blocked = teams.filter((t, i) => levels[i] === "blocked");
  const stuck = teams.filter((t, i) => levels[i] === "stalled" || levels[i] === "unreachable");
  const paused = teams.filter((t, i) => levels[i] === "paused");
  const allPaused = teams.length > 0 && paused.length === teams.length;
  const count = (what) => levels.filter((l) => l === what).length;
  const status = ["running", "idle", "paused", "stalled"]
    .map((l) => [count(l), LABELS[l].toLowerCase()])
    .filter(([n]) => n)
    .map(([n, l]) => `${n} ${l}`)
    .join(" · ");
  if (blocked.length) {
    const one = blocked.length === 1;
    tile("tile-blocked", "bad", one ? `${blocked[0].name} is blocked` : `${blocked.length} teams are blocked`,
      blocked.map((t) => (one ? t.health.headline : `${t.name}: ${t.health.headline}`)).join(" · ") + (stuck.length ? ` · ${stuck.length} more need a look` : ""));
  } else if (stuck.length) {
    const one = stuck.length === 1;
    const word = (t) => (levelOf(t) === "unreachable" ? "cannot be reached" : "is stalled");
    tile("tile-blocked", "warn", one ? `${stuck[0].name} ${word(stuck[0])}` : `${stuck.length} teams need a look`,
      stuck.map((t) => (levelOf(t) === "unreachable" ? `${t.name}: no answer` : `${t.name}: ${t.health.headline}`)).join(" · "));
  } else if (allPaused) {
    const was = paused.filter((t) => t.health && t.health.was_blocked_headline);
    tile("tile-blocked", "", paused.length === 1 ? `${paused[0].name} is paused` : `${paused.length} teams are paused`,
      was.length ? was.map((t) => `${t.name} was blocked: ${lowerFirst(t.health.was_blocked_headline)}`).join(" · ") : "Nothing runs until you resume");
  } else {
    tile("tile-blocked", "ok", "Nothing is blocked", status);
  }
  const needs = { questions: 0, items: 0, approvals: 0, dead_mail: 0, total: 0 };
  teams.forEach((t) => Object.keys(needs).forEach((k) => { needs[k] += ((t.health || {}).needs || {})[k] || 0; }));
  const onPaused = sum(paused, (t) => (t.health ? t.health.needs.total : 0));
  const pausedNote = !onPaused ? "" : onPaused === needs.total ? (paused.length === 1 ? " · team paused" : " · teams paused") : ` · ${onPaused} on paused teams`;
  if (needs.total) tile("tile-needs", "info", `${needs.total} ${needs.total === 1 ? "needs" : "need"} you`, needsText(needs) + pausedNote);
  else tile("tile-needs", "ok", "Nothing needs you", "You are all caught up");
  const live = teams.filter((t) => t.health);
  const working = sum(live, (t) => t.health.members.working);
  const members = sum(live, (t) => t.health.members.total);
  const review = sum(live, (t) => t.health.work.in_review);
  const spent = sum(live, (t) => t.health.spend.usd);
  const latest = live.map((t) => t.health.last_run_at).filter(Boolean).sort().pop();
  const extra = [review ? `${review} in review` : "", spent ? `${money(spent)} today` : ""].filter(Boolean).join(" · ");
  if (allPaused) tile("tile-moving", "", "Nothing is running", `${plural(paused.length, "team")} paused`);
  else if (working) tile("tile-moving", "", `${working} of ${members} working`, extra || " ");
  else tile("tile-moving", "", "Nobody is working", latest ? `Last run ${ago(latest)}` : extra || " ");
  const total = needs.total;
  const badge = document.getElementById("nav-needs");
  const found = badge.querySelector(".badge");
  if (total && !found) badge.append(" ", el("span", total, "badge"));
  else if (total) setText(found, String(total));
  else if (found) found.remove();
  document.title = blocked.length ? `Blocked: Teams` : total ? `(${total}) Teams` : "Teams";
}

document.getElementById("tile-blocked").addEventListener("click", () => {
  const first = [...teams].sort((a, b) => RANK[levelOf(a)] - RANK[levelOf(b)])[0];
  if (first) selectTeam(first.name, true);
});

// ---- the team list ------------------------------------------------------------------------

function cardLine(team) {
  const level = levelOf(team);
  if (level === "unreachable") return "We cannot read this team right now.";
  if (level === "paused") {
    const pause = team.pause || {};
    return ["Paused", pause.reason].filter(Boolean).join(": ");
  }
  return team.health ? team.health.headline : LABELS[level];
}

function cardFoot(team) {
  const n = team.health ? team.health.needs.total : 0;
  return n ? `${n} ${n === 1 ? "needs" : "need"} you` : "";
}

function renderTeamList() {
  const root = document.getElementById("teamlist");
  root.hidden = teams.length < 2;
  document.getElementById("back-to-teams").hidden = teams.length < 2;
  document.getElementById("teams-label").hidden = teams.length < 2;
  if (teams.length < 2) return root.replaceChildren();
  const signature = JSON.stringify([selected, teams.map((t) => [t.name, levelOf(t), cardLine(t), cardFoot(t), t.health && t.health.was_blocked_headline])]);
  if (root.dataset.sig === signature) return;
  root.dataset.sig = signature;
  root.replaceChildren(
    ...teams.map((team) => {
      const card = el("button", null, "team-card");
      card.type = "button";
      card.setAttribute("aria-current", String(team.name === selected));
      const top = el("span", null, "top");
      top.append(span(team.name, "name"), pill(levelOf(team), LABELS[levelOf(team)]));
      card.append(top, span(cardLine(team), "line clamp"));
      const was = team.health && team.health.was_blocked_headline;
      if (levelOf(team) === "paused" && was) card.append(span(`Was blocked: ${lowerFirst(was)}`, "foot"));
      const foot = cardFoot(team);
      if (foot) card.append(span(foot, "foot"));
      card.addEventListener("click", () => { selectTeam(team.name, false); openDetail(card); });
      return card;
    }),
  );
}

function selectTeam(name, scroll) {
  if (name !== selected) {
    selected = name;
    const url = new URL(String(window.location));
    url.searchParams.set("team", name);
    history.replaceState(null, "", url);
  }
  render();
  if (scroll) {
    if (teams.length > 1 && window.matchMedia("(max-width: 899px)").matches) openDetail(null);
    else document.getElementById("team").scrollIntoView({ block: "start" });
  }
}

// ---- phone: the list and a team's detail are two views --------------------------------------

let listScroll = 0;
let lastCard = null;

function openDetail(card) {
  if (document.body.classList.contains("detail")) return;
  listScroll = window.scrollY;
  lastCard = card ? card.querySelector(".name").textContent : selected;
  history.pushState({ detail: true }, "");
  document.body.classList.add("detail");
  window.scrollTo(0, 0);
  const h = document.querySelector("#team h2");
  if (h) { h.tabIndex = -1; h.focus({ preventScroll: true }); }
}

function closeDetail(fromHistory) {
  if (!document.body.classList.contains("detail")) return;
  document.body.classList.remove("detail");
  if (!fromHistory && history.state && history.state.detail) history.back();
  window.scrollTo(0, listScroll);
  const card = [...document.querySelectorAll(".team-card")].find((c) => c.querySelector(".name").textContent === lastCard);
  if (card) card.focus({ preventScroll: true });
}

window.addEventListener("popstate", () => closeDetail(true));
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !document.querySelector("dialog[open]")) closeDetail(false); });
document.getElementById("back-to-teams").addEventListener("click", (e) => { e.preventDefault(); closeDetail(false); });

// ---- the selected team --------------------------------------------------------------------

const SLOTS = ["head", "confirm", "alerts", "roster", "work", "message", "details"];

function buildView(team) {
  const root = document.getElementById("team");
  const slots = {};
  const nodes = SLOTS.map((key) => {
    slots[key] = el("div");
    slots[key].dataset.slot = key;
    return slots[key];
  });
  root.replaceChildren(...nodes);
  view = { name: team.name, slots, sig: {}, mail: null, replies: 0 };
}

function head(team) {
  const lvl = levelOf(team);
  const box = el("div", null, "team-head");
  const title = el("h2", team.name);
  title.append(pill(lvl, LABELS[lvl]));
  box.append(title);
  const actions = el("div", null, "actions");
  box.append(actions);
  const pausedNow = lvl === "paused";
  const next = lvl === "stalled" ? stallNext(team) : null;
  if (next) {
    const go = el("button", next.label, "primary");
    go.type = "button";
    go.addEventListener("click", next.run || next.action(go));
    actions.append(go);
  }
  if (team.controls && (!team.error || pausedNow)) {
    const verb = pausedNow ? "resume" : "pause";
    const button = el("button", pausedNow ? "Resume team" : "Pause team", pausedNow ? "primary" : "");
    button.type = "button";
    button.id = "team-control";
    button.addEventListener("click", () => controlDialog(team, verb));
    actions.append(button);
  }
  const sub = el("p", null, "team-sub");
  if (lvl === "paused") {
    const pause = team.pause || {};
    sub.append(pause.since ? "Paused " : "Paused", pause.since ? when(pause.since) : "", pause.reason ? `: ${pause.reason.replace(/\.+$/, "")}.` : ".");
    sub.append(team.view ? " Nothing is being processed; what you see is the last known state." : " Resume it to see its members and work.");
  } else if (team.health) {
    const parts = [];
    if (lvl !== "blocked") parts.push(team.health.headline);
    if (team.health.spend.usd) parts.push(`${money(team.health.spend.usd)} spent today`);
    sub.append(parts.join(" · "));
    if (lvl === "idle" && team.health.last_run_at) sub.append(" · last run ", when(team.health.last_run_at));
  }
  if (lvl === "stalled") {
    const why = el("p", null, "team-why meta");
    why.setAttribute("role", "note");
    why.append(el("strong", "Why: "), stallText(team));
    const since = team.health && team.health.oldest_wait_at;
    if (since) {
      why.append(" Oldest message waiting ", elapsed(since), ".");
    }
    if (!STALL_TEXT[stallCause(team)] && !(team.health && team.health.stall_why)) {
      const details = el("button", "Details", "link");
      details.type = "button";
      details.addEventListener("click", openDetails);
      why.append(" ", details);
    }
    const todo = el("p", null, "team-todo");
    todo.append(el("strong", "What to do: "), stallAdvice(team));
    return [box, sub, why, todo];
  }
  return [box, sub];
}

const STALL_TEXT = {
  waiting_trigger: "Waiting for its next trigger",
  budget_exhausted: "Budget used up",
  recipient_paused: "The member it wrote to is paused",
  message_undeliverable: "A message could not be delivered",
};

function stallCause(team) {
  const c = team.health && team.health.stall_cause;
  return c && c.cause;
}

function stallText(team) {
  const why = team.health && team.health.stall_why;
  return why || STALL_TEXT[stallCause(team)] || "Cause unknown. Check again in a few minutes.";
}

function stallAdvice(team) {
  const cause = stallCause(team);
  const wake = team.health && team.health.wake;
  if (cause === "budget_exhausted") return "raise the budget with the button below.";
  if (cause === "run_cap") return "wait for a run to finish, or raise the cap.";
  if (cause === "no_trigger") return "set a trigger in Settings.";
  if (cause === "stopped_claim") return "free the work so others can take it.";
  if (cause === "message_undeliverable" || cause === "recipient_paused") return "open Needs you and answer or resume the member.";
  if (cause === "waiting_trigger") return wake ? `wait for the next trigger, or wake ${wake.name} now.` : "wait for the next trigger.";
  if (wake) return `wake ${wake.name} so it reads the message.`;
  return "open Details to see who has mail waiting. Pause the team if you need it to stop.";
}

function openPanel(key) {
  const box = document.querySelector(`details.panel[data-key="${key}"]`);
  if (!box) return;
  box.open = true;
  box.scrollIntoView({ block: "start" });
}

function openDetails() {
  openPanel("details");
}

// A one-tap action on the stalled card: the button is busy while it runs, then the outcome is
// said in the status line (an alert on failure, with a receipt on success).
function quickAction(team, button, { busy, act, done, failed }) {
  const label = button.textContent;
  return async () => {
    button.disabled = true;
    button.textContent = busy;
    confirmRole = "status";
    confirmMessage = busy;
    view.slots.confirm.replaceChildren(statusNote(busy));
    let ok = false;
    try {
      const reply = await act();
      confirmMessage = done(reply || {});
      ok = true;
    } catch (error) {
      confirmMessage = failed;
      confirmRole = "alert";
    }
    button.textContent = label;
    await refresh();
    if (!ok) confirmRole = "alert";
    closeDialog();
    button.disabled = false;
  };
}

function stallNext(team) {
  const cause = stallCause(team);
  const health = team.health || {};
  const detail = (health.stall_cause && health.stall_cause.detail) || {};
  if (cause === "stopped_claim" && detail.record_id && detail.collection) {
    return {
      label: "Release claim",
      action: (button) => quickAction(team, button, {
        busy: "Releasing the claim…",
        act: () => post("/api/release", { team: team.name, collection: detail.collection, record_id: detail.record_id, reason: "Released from the stalled team card: the holder stopped." }),
        done: () => "✓ Claim released.",
        failed: "Could not release the claim. Check that it is still held, then try again.",
      }),
    };
  }
  if (cause === "no_trigger" || cause === "run_cap" || cause === "budget_exhausted") return { label: "Open Settings", run: () => location.assign("/settings") };
  if (health.wake && (cause === "waiting_trigger" || cause === "unknown" || !cause)) {
    const member = health.wake.member;
    return {
      label: `Wake ${health.wake.name}`,
      action: (button) => quickAction(team, button, {
        busy: "Sending wake-up…",
        // One key per wake until it succeeds, so a retry after a lost answer starts nothing twice.
        act: async () => {
          wakeKeys[member] = wakeKeys[member] || `wk-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
          const reply = await post("/api/wake", { team: team.name, member, client_key: wakeKeys[member] });
          delete wakeKeys[member];
          return reply;
        },
        done: (r) => `✓ Wake-up sent. Receipt: ${r.receipt || "recorded"}`,
        failed: `Could not wake ${health.wake.name}. Try again.`,
      }),
    };
  }
  if (cause === "budget_exhausted") return { label: "Open Settings", run: () => location.assign("/settings") };
  if (cause === "message_undeliverable" || cause === "recipient_paused") return { label: "Open Needs you", run: () => location.assign("/needs") };
  return { label: "Open Details", run: openDetails };
}

function alerts(team) {
  const out = [];
  if (levelOf(team) === "unreachable") {
    const box = el("section", null, "alert warn");
    box.append(el("h3", "We cannot read this team"), el("p", LOAD_ERROR));
    const retry = el("button", "Try again", "primary");
    retry.type = "button";
    retry.addEventListener("click", () => refresh());
    box.append(retry);
    return [box];
  }
  const h = team.health;
  if (!h) return out;
  const failures = [...h.blockers.map((b) => [b, false]), ...(h.was_blocked || []).map((b) => [b, true])];
  failures.forEach(([b, was]) => {
    const box = el("section", null, was ? "alert" : "alert bad");
    box.setAttribute("aria-label", was ? "Was blocked" : "Blocked");
    const title = b.summary.charAt(0).toUpperCase() + b.summary.slice(1);
    box.append(el("h3", was ? `Was blocked: ${title.toLowerCase()}` : title));
    const who = b.who.map((w) => w.name).join(", ");
    const line = el("p", null, "meta");
    line.append(b.kind === "runs" ? `${plural(b.count, "member")}' last runs failed` : `Reported ${b.count} times in ${b.span}`, ` · ${who} · last `, when(b.last_at));
    box.append(line);
    if (b.sample) box.append(expandable(el("p", b.sample, "quote clamp three")));
    out.push(box);
  });
  const pending = (team.view && team.view.approvals ? team.view.approvals.items : []).filter((a) => a.state === "pending");
  if (pending.length) {
    const box = el("section", null, "alert info");
    box.setAttribute("aria-label", "Approvals");
    box.append(el("h3", `${plural(pending.length, "approval")} waiting for you`));
    pending.forEach((a) => {
      const line = el("p", `${a.operation} on ${a.resource}, requested `, "meta");
      line.append(when(a.created_at));
      box.append(line);
    });
    out.push(box);
  }
  if (h.needs.total) {
    const box = el("section", null, "alert info split");
    box.setAttribute("aria-label", "Needs you");
    const text = el("div");
    text.append(el("h3", `${h.needs.total} ${h.needs.total === 1 ? "thing needs" : "things need"} you`), el("p", needsText(h.needs) + (levelOf(team) === "paused" ? " · resume the team to answer" : ""), "meta"));
    const go = el("button", "Open Needs you", "primary");
    go.type = "button";
    go.addEventListener("click", () => location.assign("/needs"));
    box.append(text, go);
    out.push(box);
  }
  return out;
}

// A failed member: no retry is known to the dashboard, so it offers a wake and the run's story.
function failedActions(team, person) {
  const box = el("div", null, "failed-actions");
  const note = el("p", "No retry is scheduled.", "quiet");
  const result = el("p", "", "quiet");
  result.setAttribute("aria-live", "polite");
  const paused = levelOf(team) === "paused";
  const wake = el("button", `Wake ${person.name}`, "primary");
  wake.type = "button";
  wake.style.minHeight = "44px";
  let key = null;
  if (paused || !team.controls) {
    wake.disabled = true;
    result.textContent = paused ? "Team is paused; resume it first" : "Waking needs the supervisor's controls.";
  }
  wake.addEventListener("click", async () => {
    wake.disabled = true;
    result.textContent = "Waking…";
    try {
      key = key || `wk-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
      await post("/api/wake", { team: team.name, member: person.id, client_key: key });
      key = null;
      result.textContent = "Wake requested";
    } catch (error) {
      result.textContent = `Not allowed: ${error && error.message ? error.message : "the wake was refused"}`;
    }
    wake.disabled = false;
  });
  const see = el("a", "See what happened");
  see.href = `/member?${new URLSearchParams({ team: team.name, member: person.id })}`;
  see.className = "btn see-link";
  const row = el("div", null, "failed-row");
  row.append(wake, see);
  box.append(note, row, result);
  return box;
}

function personTile(team, person) {
  const tile = el("li", null, "person");
  const name = el("button", person.name, "link");
  name.type = "button";
  name.title = person.id;
  name.addEventListener("click", () => location.assign(`/member?${new URLSearchParams({ team: team.name, member: person.id })}`));
  tile.append(name);
  const state = el("p", null, "pstate");
  const text = el("span", null, "wrap");
  const last = person.last_run;
  let dot = "idle";
  if (person.status === "working") {
    dot = "working";
    text.append(person.working_on ? `Working on “${person.working_on}”` : "Working");
  } else if (person.status === "paused") {
    dot = "paused";
    text.append("Paused");
  } else if (last && last.failed) {
    dot = "failed";
    tile.classList.add("has-failed");
    text.append(span(`Last run failed: ${last.words}`, "bad-text"), " · ", when(last.at));
  } else if (person.claims.length) {
    text.append(`Holding “${person.claims[0]}”`);
  } else {
    text.append("Idle");
    if (last) text.append(" · ", when(last.at));
  }
  state.append(span("", `dot ${dot}`), text);
  tile.append(state);
  if (dot === "failed") tile.append(failedActions(team, person));
  return tile;
}

function rosterList(team) {
  if (!team.roster || !team.roster.length) return [];
  if (levelOf(team) === "paused") return [el("h3", "Members", "eyebrow"), el("p", `${plural(team.roster.length, "member")} paused.`, "quiet")];
  const list = el("ul", null, "people");
  team.roster.forEach((p) => list.append(personTile(team, p)));
  return [el("h3", "Members", "eyebrow"), list];
}

function flightRow(team, item, paused) {
  const row = el("li", null, "item");
  row.append(span(item.holder.name, "who"));
  const what = el("div", null, "what");
  what.append(el("p", item.title, "flight-title clamp"));
  const meta = el("p", null, "flight-meta");
  if (item.waiting_name) {
    meta.append(`Waiting on ${item.waiting_name}`);
    if (item.since) {
      const late = Date.now() - Date.parse(item.since) > STALE_MS;
      const age = el("span", null, late ? "warn-text" : "");
      age.append(" for ", elapsed(item.since));
      meta.append(age);
    }
  } else meta.append(item.state === "in_review" ? "In review" : "In progress");
  if (item.stuck && item.changed_at) {
    const quiet = span(" · no change for ", "warn-text");
    quiet.append(elapsed(item.changed_at));
    meta.append(quiet);
  }
  what.append(meta);
  row.append(what);
  if (team.controls && item.stuck) {
    const act = el("div", null, "act");
    act.append(releaseButton(team, item, paused));
    row.append(act);
  }
  return row;
}

function workBlock(team) {
  const out = [];
  const paused = levelOf(team) === "paused";
  (team.work || []).filter((w) => w.available === false || w.stateful || w.total).forEach((w, index) => {
    const label = w.name.charAt(0).toUpperCase() + w.name.slice(1);
    if (!w.available) {
      out.push(el("p", `${label}: unavailable. Try again in a moment.`, "bad-text"));
      return;
    }
    if (!w.stateful) {
      return; // a collection without states is not shown: it tells the owner nothing to act on
    }
    if (index) {
      const line = el("p", `${label}: ${w.summary}.`, "quiet");
      line.style.marginTop = "16px";
      out.push(line);
      return;
    }
    out.push(el("h3", "Work", "eyebrow"));
    const stats = el("div", null, "stats");
    w.stats.forEach((s) => {
      const box = el("div", null, "stat");
      box.append(el("b", s.count), span(s.label));
      stats.append(box);
    });
    out.push(stats);
    if (w.other.length) out.push(el("p", `Also ${w.other.map((o) => `${o.count} ${o.label.toLowerCase()}`).join(", ")}.`, "quiet"));
    if (paused) out.push(el("p", PAUSED_RELEASE, "quiet small"));
    if (w.in_flight.length) {
      out.push(el("h3", `In flight (${w.in_flight.length + (w.in_flight_more || 0)})`, "eyebrow"));
      const list = el("ul", null, "rows items-3");
      w.in_flight.forEach((item, i) => {
        const row = flightRow(team, item, paused);
        if (i >= FLIGHT_SHOWN) row.hidden = true;
        list.append(row);
      });
      out.push(list);
      if (w.in_flight.length > FLIGHT_SHOWN) {
        const more = el("button", `Show ${w.in_flight.length - FLIGHT_SHOWN} more`, "ghost");
        more.type = "button";
        more.addEventListener("click", () => {
          list.querySelectorAll("li[hidden]").forEach((row) => { row.hidden = false; });
          more.remove();
        });
        out.push(more);
      }
    }
  });
  return out;
}

// ---- pause, resume and releasing a claim -------------------------------------------------

let confirmMessage = "";
let confirmRole = "status";
const wakeKeys = {};
let autoOpen = new URLSearchParams(location.search).get("confirm");

// Every action asks first; the kernel and the host decide, not this page.
function ask(team, { title, text, yes, reasonLabel, reasonRequired, act, done, failed }) {
  const box = el("div", null, "confirm");
  box.setAttribute("role", "alertdialog");
  box.setAttribute("aria-labelledby", "confirm-title");
  const heading = el("b", title);
  heading.id = "confirm-title";
  box.append(heading, el("p", text));
  const reason = el("input");
  reason.placeholder = reasonLabel;
  reason.maxLength = reasonRequired ? 500 : 200;
  reason.setAttribute("aria-label", reasonLabel);
  const inline = el("p", "", "error");
  inline.setAttribute("role", "alert");
  if (reasonLabel) box.append(reason, inline);
  const confirm = el("button", yes, "danger");
  confirm.type = "button";
  const cancel = el("button", "Cancel");
  cancel.type = "button";
  const row = el("div", null, "actions");
  row.append(confirm, cancel);
  box.append(row);
  cancel.addEventListener("click", () => closeDialog());
  confirm.addEventListener("click", async () => {
    if (reasonRequired && !reason.value.trim()) {
      inline.textContent = "Give a reason.";
      reason.setAttribute("aria-invalid", "true");
      reason.focus();
      return;
    }
    confirm.disabled = cancel.disabled = true;
    try {
      await act(reason.value);
      confirmMessage = done;
    } catch (error) {
      confirmMessage = failed;
    }
    await refresh();
    closeDialog();
  });
  view.slots.confirm.replaceChildren(box);
  view.sig.confirm = "dialog";
  (reasonLabel ? reason : confirm).focus();
  box.scrollIntoView({ block: "center" });
}

function statusNote(text, role = "status") {
  const note = el("p", text, role === "alert" ? "error" : "quiet");
  note.setAttribute("role", role);
  return note;
}

function closeDialog() {
  view.sig.confirm = "";
  view.slots.confirm.replaceChildren(...(confirmMessage ? [statusNote(confirmMessage, confirmRole)] : []));
  confirmRole = "status";
}

function controlDialog(team, verb) {
  const resume = verb === "resume";
  ask(team, {
    title: resume ? `Resume ${team.name}?` : `Pause ${team.name}?`,
    text: resume
      ? "The members can start new runs again. This is recorded in the audit log."
      : "Every unfinished run stops and nothing new starts until you resume. This is recorded in the audit log.",
    yes: resume ? "Yes, resume the team" : "Yes, pause the team",
    reasonLabel: resume ? "" : "Reason (optional)",
    act: (reason) => post("/api/control", { team: team.name, action: verb, confirm: true, ...(resume ? {} : { reason }) }),
    done: resume ? "Team resumed." : "Team paused.",
    failed: `Could not ${verb} the team. Check the team status, then try again.`,
  });
}

function releaseButton(team, item, paused) {
  const button = el("button", "Release claim…", "ghost");
  button.type = "button";
  button.setAttribute("aria-label", `Release claim on ${item.title}`);
  if (paused) {
    button.disabled = true;
    return button;
  }
  button.addEventListener("click", () => ask(team, {
    title: "Take this claim back?",
    text: `${item.title} goes back to the queue and its holder stops working on it. This is recorded with your reason.`,
    yes: "Yes, release the claim",
    reasonLabel: "Reason (required)",
    reasonRequired: true,
    act: (reason) => post("/api/release", { team: team.name, collection: item.collection, record_id: item.record_id, reason: reason.trim() }),
    done: "Claim released.",
    failed: "Could not release the claim. Give a reason, check that it is still held, then try again.",
  }));
  return button;
}

// ---- message box --------------------------------------------------------------------------

let pendingSend = null;

function recipients(team) {
  const pools = [];
  const seen = new Set();
  team.roster.forEach((p) => {
    const size = team.roster.filter((q) => q.pool === p.pool).length;
    if (size > 1 && !seen.has(p.pool)) {
      seen.add(p.pool);
      pools.push({ label: `Any ${p.name.replace(/ \d+$/, "").toLowerCase()}`, to: { pool: p.pool } });
    }
  });
  return { pools, people: team.roster.map((p) => ({ label: p.name, to: { instance: p.id } })) };
}

function optGroup(label, list) {
  const group = el("optgroup");
  group.label = label;
  list.forEach((r) => {
    const option = el("option", r.label);
    option.value = JSON.stringify(r.to);
    group.append(option);
  });
  return group;
}

async function sendMessage(team, select, text, status, button) {
  status.className = "note";
  if (!text.value.trim()) {
    status.textContent = "Write a message first.";
    status.className = "note bad";
    status.setAttribute("role", "alert");
    return;
  }
  if (!pendingSend || pendingSend.value !== select.value || pendingSend.text !== text.value) {
    pendingSend = { value: select.value, text: text.value, key: "dash-" + crypto.randomUUID() };
  }
  button.disabled = true;
  status.textContent = "Sending…";
  try {
    await post("/api/team-message", { team: team.name, to: JSON.parse(select.value), text: text.value, client_key: pendingSend.key });
    status.textContent = `Sent to ${select.selectedOptions[0].textContent}.`;
    status.className = "note ok";
    status.setAttribute("role", "status");
    text.value = "";
    pendingSend = null;
    loadReplies(team.name);
  } catch (error) {
    status.textContent = SEND_FAILED;
    status.className = "note bad";
    status.setAttribute("role", "alert");
  } finally {
    button.disabled = false;
  }
}

async function loadReplies(name) {
  const run = ++view.replies;
  const list = document.getElementById("replies");
  if (!list) return;
  try {
    const found = await get(`/api/team-replies?${new URLSearchParams({ team: name })}`);
    if (run !== view.replies) return;
    if (!found.length) return list.replaceChildren(el("p", "No replies yet.", "quiet"));
    const team = teams.find((t) => t.name === name);
    const names = Object.fromEntries(((team && team.roster) || []).map((p) => [p.id, p.name]));
    const replies = found.map((m, i) => {
      const item = el("div", null, "reply");
      const who = el("div");
      who.append(el("b", names[m.sender_id] || m.sender_id), " ", when(m.created_at));
      const text = m.parts.map((p) => (p.text !== undefined ? p.text : JSON.stringify(p.data))).join("\n");
      item.append(who, expandable(el("pre", text, "clamp three")));
      item.hidden = i >= REPLIES_SHOWN;
      return item;
    });
    list.replaceChildren(...replies);
    const hidden = replies.filter((r) => r.hidden);
    if (hidden.length) {
      const more = el("button", `Show ${hidden.length} more`, "ghost");
      more.type = "button";
      more.addEventListener("click", () => {
        hidden.forEach((r) => { r.hidden = false; });
        more.remove();
      });
      list.append(more);
    }
  } catch (error) {
    if (run === view.replies) list.replaceChildren(el("p", "We could not load the replies. Try again in a moment.", "bad-text"));
  }
}

// Built once per team and state, so what is being typed survives a refresh.
function messageBox(team) {
  const paused = levelOf(team) === "paused";
  const body = el("div", null, "body");
  const card = el("div", null, "composer");
  const { pools, people } = recipients(team);
  const label = el("label", "To");
  label.htmlFor = "msg-to";
  const select = el("select");
  select.id = "msg-to";
  if (pools.length) select.append(optGroup("Whoever is free", pools));
  select.append(optGroup("A member", people));
  const text = el("textarea");
  text.id = "msg-text";
  text.maxLength = 4000;
  text.rows = 3;
  text.setAttribute("aria-label", "Message");
  const button = el("button", "Send", "primary");
  button.type = "button";
  const status = el("p", "", "note");
  status.id = "msg-status";
  const row = el("div", null, "send-row");
  row.append(button, status);
  if (paused) {
    select.disabled = text.disabled = button.disabled = true;
    card.append(el("p", PAUSED_SEND, "quiet"));
  }
  button.addEventListener("click", () => sendMessage(team, select, text, status, button));
  card.append(label, select, text, row);
  const replies = el("div");
  replies.id = "replies";
  body.append(card, el("h3", "Replies", "eyebrow"), replies);
  return panel("message", "Message the team", "", body, () => loadReplies(team.name));
}

// ---- details: queues, spend, activity, every message ------------------------------------

function table(head, rows) {
  const t = el("table");
  const tr = el("tr");
  head.forEach((h) => tr.append(el("th", h)));
  t.append(tr);
  rows.forEach((row) => {
    const r = el("tr");
    row.forEach((cell) => r.append(el("td", cell)));
    t.append(r);
  });
  const box = el("div", null, "table-wrap");
  box.append(t);
  return box;
}

function who(team, party) {
  if (party.role === "supervisor") return "You";
  const found = (team.roster || []).find((p) => p.id === party.address);
  if (found) return found.name;
  const same = (team.roster || []).find((p) => p.pool === party.role);
  if (same) return party.address.split(".").length > 2 ? same.name : `Any ${same.name.replace(/ \d+$/, "").toLowerCase()}`;
  return party.address.split(".").slice(-2).join(".");
}

function message(team, m) {
  const box = el("details", null, "message");
  const texts = m.parts.map((part) => (typeof part.text === "string" ? part.text : JSON.stringify(part.data === undefined ? part : part.data, null, 2)));
  const first = (texts[0] || "").split("\n").find((l) => l.trim()) || "(no text)";
  const summary = el("summary");
  const headLine = el("span", null, "head");
  headLine.append(`${who(team, m.from)} to ${who(team, m.to)} · `, when(m.sent_at));
  const failed = Object.keys(m.deliveries || {}).filter((k) => k === "dead" || k === "failed");
  if (failed.length) headLine.append(" ", span("undelivered", "tag bad"));
  summary.append(headLine, el("span", first.length > 110 ? `${first.slice(0, 110)}…` : first, "first"));
  box.append(summary);
  texts.forEach((text) => box.append(el("pre", text)));
  return box;
}

async function loadMail(team, after, list, more, run, filter) {
  const query = new URLSearchParams({ team: team.name });
  if (filter.member) query.set("member", filter.member);
  if (after) query.set("after", after);
  try {
    const page = await get(`/api/mail?${query}`);
    if (run !== view.mail) return;
    list.append(...page.items.map((m) => message(team, m)));
    if (!list.children.length) list.append(el("p", "No messages.", "quiet"));
    more.replaceChildren();
    if (page.next) {
      const next = el("button", "Load older");
      next.type = "button";
      next.addEventListener("click", () => loadMail(team, page.next, list, more, run, filter));
      more.append(next);
    }
    more.append(el("p", `${page.total.toLocaleString()} matching`, "quiet"));
  } catch (error) {
    if (run === view.mail) more.replaceChildren(el("p", "We could not load the messages. Try again in a moment.", "bad-text"));
  }
}

function mailFeed(team) {
  const body = el("div");
  const filter = { member: "" };
  const list = el("div");
  const more = el("div");
  const start = () => {
    const run = (view.mail = (view.mail || 0) + 1);
    list.replaceChildren();
    loadMail(team, "", list, more, run, filter);
  };
  const select = el("select");
  select.setAttribute("aria-label", "Filter by member");
  const any = el("option", "Everyone");
  any.value = "";
  select.append(any);
  (team.roster || []).forEach((p) => {
    const option = el("option", p.name);
    option.value = p.id;
    select.append(option);
  });
  select.addEventListener("change", () => {
    filter.member = select.value;
    start();
  });
  const filters = el("div", null, "filters");
  filters.append(select);
  body.append(filters, list, more);
  let loaded = false;
  return panel("mail", "All messages", "", body, () => {
    if (!loaded) start();
    loaded = true;
  });
}

function detailsBlock(team) {
  const v = team.view;
  const body = el("div", null, "body");
  if (!v) return panel("details", "Details", "", body);
  const strip = (a) => a.replace(`${v.group}.`, "");
  const queued = v.mailbox.addresses.filter((a) => a.pending || a.in_flight || a.dead);
  body.append(el("h3", "Mail queues", "eyebrow"));
  body.append(queued.length
    ? table(["Address", "Waiting", "Undeliverable"], queued.map((a) => [strip(a.address), a.pending + a.in_flight, a.dead]))
    : el("p", `Nothing is queued. ${sum(v.mailbox.addresses, (a) => a.consumed).toLocaleString()} messages delivered so far.`, "quiet"));
  body.append(el("h3", "Spend today", "eyebrow"));
  const spend = v.spend.accounts.map((a) => [
    a.account.replace("pool:", ""),
    a.usd === null ? `${money(a.used_usd) || "$0.00"}, no limit` : `${money(a.used_usd)} of ${money(a.usd)}`,
    a.runs === null || a.runs === undefined ? "" : `${a.used_runs} of ${a.runs}`,
  ]);
  body.append(spend.length ? table(["Account", "Spent", "Runs"], spend) : el("p", "No limits are set.", "quiet"));
  body.append(el("h3", "Recent activity", "eyebrow"));
  const recent = team.recent || [];
  body.append(recent.length ? activity(recent) : el("p", "No activity yet.", "quiet"));
  body.append(mailFeed(team));
  return panel("details", "Details", "mail, spend, activity", body);
}

function activity(recent) {
  const list = el("ul", null, "rows");
  recent.forEach((e) => {
    const row = el("li", null, "item");
    const left = el("span", null, "who");
    left.append(when(e.at));
    const text = [e.what, e.about ? `: ${e.about}` : "", e.by ? ` (by ${e.by})` : ""].join("");
    row.append(left, el("span", text, "what"));
    list.append(row);
  });
  return list;
}

// ---- drawing ------------------------------------------------------------------------------

function renderTeam() {
  const team = teams.find((t) => t.name === selected);
  const root = document.getElementById("team");
  if (!team) {
    view = null;
    return root.replaceChildren(el("p", "No team.", "quiet"));
  }
  if (!view || view.name !== team.name) buildView(team);
  const lvl = levelOf(team);
  mount("head", [lvl, team.pause, team.controls, team.error, team.health && team.health.headline, team.health && team.health.spend, team.health && team.health.last_run_at, team.health && team.health.stall_cause], () => head(team));
  if (!view.sig.confirm || view.sig.confirm === "") {
    mount("confirm", `msg:${confirmMessage}`, () => (confirmMessage ? [statusNote(confirmMessage)] : []));
  }
  if (!team.view) {
    mount("alerts", [lvl, team.error], () => alerts(team));
    for (const key of ["roster", "work", "message", "details"]) mount(key, "none", () => []);
    return;
  }
  mount("alerts", [team.health, team.view.approvals, lvl], () => alerts(team));
  mount("roster", [team.roster, team.name], () => rosterList(team));
  mount("work", [team.work, lvl], () => workBlock(team));
  mount("message", [team.name, lvl, (team.roster || []).map((p) => p.id)], () => messageBox(team));
  mount("details", [team.name, team.view.mailbox, team.view.spend, team.recent, team.roster && team.roster.map((p) => p.id)], () => detailsBlock(team));
  if (autoOpen) {
    const wanted = autoOpen === "release" ? document.querySelector("button.ghost[aria-label^='Release']") : document.getElementById("team-control");
    autoOpen = null;
    if (wanted && !wanted.disabled) wanted.click();
  }
}

// `?view=paused` shows every team as paused, for screenshots of the Resume state (preview only).
function previewPaused(list) {
  if (new URLSearchParams(location.search).get("view") !== "paused") return list;
  return list.map((t) => {
    if (!t.view) return t;
    const since = new Date(Date.now() - 95 * 60000).toISOString();
    const pause = { since, reason: "Release branch frozen for the app-store review." };
    const roster = (t.roster || []).map((p) => ({ ...p, status: "paused" }));
    return { ...t, state: "paused", pause, roster, health: { ...t.health, level: "paused", headline: "Paused", blockers: [] } };
  });
}

function stamp() {
  const node = document.getElementById("stamp");
  setText(node, lastOk ? `Updated ${ago(new Date(lastOk).toISOString())}` : "Loading…");
}

function render() {
  if (!selected || !teams.some((t) => t.name === selected)) {
    const pick = teams.find((t) => levelOf(t) === "blocked") || teams[0];
    selected = pick ? pick.name : null;
  }
  renderAnswers();
  renderTeamList();
  renderTeam();
  tick();
  stamp();
}

function offline(on) {
  const box = document.getElementById("offline");
  box.hidden = !on;
  if (on) box.textContent = lastOk ? `Cannot reach the dashboard. Showing the last data, from ${ago(new Date(lastOk).toISOString())}.` : "Cannot reach the dashboard. Retrying.";
}

async function refresh() {
  try {
    teams = previewPaused((await get("/api/status")).teams).sort((a, b) => RANK[levelOf(a)] - RANK[levelOf(b)]);
    lastOk = Date.now();
    offline(false);
    render();
  } catch (error) {
    offline(true);
    if (!teams.length) {
      document.getElementById("team").replaceChildren(el("div", "We could not load the team status. Try again in a moment.", "skeleton"));
    }
  }
}

setInterval(() => { tick(); stamp(); }, 30000);

refresh();
setInterval(refresh, REFRESH_MS);
