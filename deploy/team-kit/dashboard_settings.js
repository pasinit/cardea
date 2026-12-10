"use strict";

// Everything from the API is untrusted text: it is only ever put in with textContent or value. (Settings page script.)
const ROLES = ["pm", "tl", "dev", "pe"];
const inputs = {};
let current = null;
let pending = null; // the settings and token of the preview now on screen

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function say(text, className) {
  document.getElementById("status").replaceChildren(el("p", text, className));
}

async function call(method, path, body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const found = await response.json();
  if (!response.ok) throw new Error(found.code);
  return found;
}

function field(key, label, kind, wide) {
  const box = el("div", null, wide ? "wide" : "");
  const label_ = el("label", label);
  label_.htmlFor = `f-${key}`;
  box.append(label_);
  const input = el(kind === "text" ? "textarea" : "input");
  input.id = `f-${key}`;
  if (kind === "number") {
    input.type = "number";
    input.step = "any";
  }
  inputs[key] = input;
  input.addEventListener("input", dropPreview);
  box.append(input);
  return box;
}

function group(id, title, hint, cls, ...boxes) {
  const card = el("section", null, "card");
  card.id = id;
  const grid = el("div", null, `grid ${cls}`.trim());
  grid.append(...boxes);
  card.append(el("h2", title), el("p", hint, "hint"), grid);
  return card;
}

const ROLE_NAMES = { pm: "Product manager", tl: "Team lead", dev: "Developer", pe: "Principal engineer" };

function build() {
  const form = document.getElementById("form");
  const roles = (prefix, kind) => ROLES.map((r) => field(`${prefix}.${r}`, ROLE_NAMES[r], kind));
  const pause = el("input");
  pause.type = "checkbox";
  pause.id = "f-paused.paused";
  pause.addEventListener("input", dropPreview);
  inputs["paused.paused"] = pause;
  const pauseBox = el("div", null, "check wide");
  const pauseLabel = el("label", "Team is paused");
  pauseLabel.htmlFor = pause.id;
  pauseBox.append(pause, pauseLabel);
  const reason = field("paused.reason", "Reason (shown on the dashboard)", "line", true);
  const limits = group("limits", "Run limits", "How many runs may start per day. Leave a field as is for no change.", "",
    field("run_limits.team", "Whole team", "number", true), ...roles("run_limits.roles", "number"));
  const spend = el("div", null, "grid");
  spend.append(field("spend_limits.team_usd", "Whole team", "number"), field("spend_limits.per_run_usd", "Per run", "number"),
    el("div", null, "wide"), ...roles("spend_limits.roles_usd", "number"));
  limits.append(el("h2", "Spend limits (USD)"), spend);
  limits.lastChild.previousSibling.style.marginTop = "1.2rem";
  form.replaceChildren(
    limits,
    group("pause", "Pause", "Pausing stops new runs for the whole team. Runs in progress finish.", "", pauseBox, reason),
    group("schedules", "Schedules", "When each role wakes by itself. One cron expression per line, for example 0 9 * * 1-5.", "two sched",
      ...ROLES.map((r) => field(`schedules.${r}`, ROLE_NAMES[r], "text"))),
    group("team-card", "Team", "How many developers work in parallel, and which model they use.", "two",
      field("developers", "Developers", "number"), field("model", "Model", "line")),
    group("product", "Product", "What the team builds, and what it leaves alone.", "two",
      field("product_goals.goals", "Goals", "text"), field("product_goals.non_goals", "Non-goals", "text")),
  );
}

function setBusy(busy) {
  Object.values(inputs).forEach((input) => (input.disabled = busy));
}

function fill(settings) {
  const run = settings.run_limits;
  const spend = settings.spend_limits;
  const set = (key, value) => {
    inputs[key].value = value === null || value === undefined ? "" : value;
  };
  set("run_limits.team", run.team);
  set("spend_limits.team_usd", spend.team_usd);
  set("spend_limits.per_run_usd", spend.per_run_usd);
  ROLES.forEach((r) => {
    set(`run_limits.roles.${r}`, run.roles[r]);
    set(`spend_limits.roles_usd.${r}`, spend.roles_usd[r]);
    set(`schedules.${r}`, (settings.schedules[r] || []).join("\n"));
  });
  inputs["paused.paused"].checked = settings.paused.paused;
  set("paused.reason", "");
  set("developers", settings.developers);
  set("model", settings.model);
  set("product_goals.goals", settings.product_goals.goals);
  set("product_goals.non_goals", settings.product_goals.non_goals);
}

// Only what differs from the settings now is sent; a blank number or text means "no change".
function changes() {
  const out = {};
  const num = (key, before, put) => {
    const raw = inputs[key].value.trim();
    if (raw !== "" && Number(raw) !== before) put(Number(raw));
  };
  const nest = (setting, ...path) => (value) => {
    let node = (out[setting] = out[setting] || {});
    path.slice(0, -1).forEach((k) => (node = node[k] = node[k] || {}));
    node[path[path.length - 1]] = value;
  };
  const run = current.run_limits;
  const spend = current.spend_limits;
  num("run_limits.team", run.team, nest("run_limits", "team"));
  num("spend_limits.team_usd", spend.team_usd, nest("spend_limits", "team_usd"));
  num("spend_limits.per_run_usd", spend.per_run_usd, nest("spend_limits", "per_run_usd"));
  ROLES.forEach((r) => {
    num(`run_limits.roles.${r}`, run.roles[r], nest("run_limits", "roles", r));
    num(`spend_limits.roles_usd.${r}`, spend.roles_usd[r], nest("spend_limits", "roles_usd", r));
    const lines = inputs[`schedules.${r}`].value.split("\n").map((l) => l.trim()).filter(Boolean);
    if (JSON.stringify(lines) !== JSON.stringify(current.schedules[r] || [])) nest("schedules", r)(lines);
  });
  const paused = inputs["paused.paused"].checked;
  if (paused !== current.paused.paused) {
    const reason = inputs["paused.reason"].value.trim();
    out.paused = paused && reason ? { paused, reason } : { paused };
  }
  num("developers", current.developers, (v) => (out.developers = v));
  const model = inputs.model.value.trim();
  if (model && model !== current.model) out.model = model;
  const goals = inputs["product_goals.goals"].value;
  const non = inputs["product_goals.non_goals"].value;
  const before = current.product_goals;
  if (goals !== (before.goals || "") || non !== (before.non_goals || "")) {
    out.product_goals = { goals, non_goals: non };
  }
  return out;
}

function dropPreview() {
  const had = pending;
  pending = null;
  if (had) {
    document.getElementById("preview").textContent = "Preview dropped, preview again.";
    say("Preview dropped, preview again.", "muted");
  }
  actions();
}

function actions() {
  const bar = document.getElementById("actions");
  const preview = el("button", "Preview changes", "primary");
  preview.type = "button";
  preview.addEventListener("click", showPreview);
  const reset = el("button", "Reset fields");
  reset.type = "button";
  reset.addEventListener("click", () => current && (fill(current), dropPreview()));
  bar.replaceChildren(preview, reset);
  if (!pending) return;
  const n = Object.keys(pending.settings).length;
  const confirm = el("button", `Confirm and apply ${n} change${n === 1 ? "" : "s"}`, "apply");
  confirm.type = "button";
  confirm.addEventListener("click", applyChange);
  const cancel = el("button", "Discard preview");
  cancel.type = "button";
  cancel.addEventListener("click", cancelChange);
  bar.replaceChildren(confirm, cancel);
}

// The preview text with each line coloured by its sign: - old in red, + new in green.
function showLines(lines) {
  const pre = document.getElementById("preview");
  pre.replaceChildren(...lines.map((line, i) => {
    const text = String(line);
    const cls = text.startsWith("-") ? "del" : text.startsWith("+") ? "add" : "";
    return el("span", text + (i < lines.length - 1 ? "\n" : ""), cls);
  }));
}

function team() {
  return document.getElementById("team").value;
}

async function showPreview() {
  if (!current) return;
  const settings = changes();
  pending = null;
  if (!Object.keys(settings).length) {
    document.getElementById("preview").textContent = "No changes to apply. Edit a field first.";
    return actions();
  }
  try {
    const found = await call("POST", "/api/settings/preview", { team: team(), settings });
    showLines(found.lines);
    if (found.status === "unchanged") say("Already in effect; nothing to apply.", "muted");
    else {
      pending = { settings, confirm: found.confirm };
      say("Review the preview, then confirm or cancel. Nothing has changed yet.", "muted");
    }
  } catch (error) {
    document.getElementById("preview").textContent = "No preview.";
    say(`Refused: ${error.message}`, "bad");
  }
  actions();
}

async function applyChange() {
  const sent = pending;
  pending = null;
  actions();
  try {
    const done = await call("POST", "/api/settings/apply", { team: team(), settings: sent.settings, confirm: sent.confirm });
    const n = Object.keys(sent.settings).length;
    const receipt = done.receipt ? ` Receipt: ${done.receipt}` : "";
    await load();
    say(`✓ Applied. ${n} setting${n === 1 ? "" : "s"} changed.${receipt}`, "ok");
  } catch (error) {
    say(`Not applied: ${error.message}`, "bad");
  }
}

// Cancel sends nothing: the token is dropped and the form goes back to the settings now.
function cancelChange() {
  pending = null;
  fill(current);
  document.getElementById("preview").textContent = "Cancelled; nothing was changed.";
  say("Cancelled.", "muted");
  actions();
}

const REFUSALS = {
  settings_unavailable: [
    "Settings can't be shown for this team",
    "This team has no settings file connected to the dashboard, so there is nothing to read or change here. Its work and mail are not affected.",
    "ask whoever runs the team's host to connect its settings file, then try again.",
  ],
  settings_paused: [
    "This team is paused, and its settings can't be shown here",
    "The team is paused and the dashboard has no settings file connected for it, so there is nothing to read or change. Its work and mail are not affected.",
    "resume the team from the teams page, or ask whoever runs the team's host to connect its settings file.",
  ],
  unknown_team: [
    "Team not found",
    "The team name in the link is wrong.",
    "go back to the teams list and pick it again.",
  ],
  not_supervisor: [
    "You are not allowed to see these settings",
    "The kernel refused to show them to you.",
    "ask the owner to grant you access.",
  ],
};
const UNREACHABLE = [
  "The dashboard could not be reached",
  "The request failed before the dashboard answered.",
  "try again in a minute; if it keeps failing, tell the owner.",
];

// Hide the form and its controls unless settings loaded. A plain-words alert for a failed read: headline, cause, next step, the raw code in small text, and a retry.
function showForm(on) {
  document.querySelectorAll("nav.jump, #form, #actions, #pvbox").forEach((node) => (node.hidden = !on));
}

function explain(error) {
  const code = String(error.message || "");
  showForm(code !== "settings_unavailable" && code !== "settings_paused");
  const known = REFUSALS[code] || (/^(kernel|forbidden|denied|refused)/.test(code) ? REFUSALS.not_supervisor : null);
  const [headline, cause, todo] = known || UNREACHABLE;
  const box = el("div", null, "alert");
  box.setAttribute("role", "alert");
  box.append(el("p", headline, "headline"), el("p", cause));
  const next = el("p");
  next.append(el("strong", "What to do:"), document.createTextNode(` ${todo}`));
  box.append(next);
  if (known) box.append(el("p", `Code: ${code}`, "code"));
  const retry = el("button", "Retry", "retry");
  retry.type = "button";
  retry.addEventListener("click", load);
  document.getElementById("status").replaceChildren(box, retry);
}

function readOnlyView(settings) {
  const view = (id, title, ...pairs) => {
    const card = el("section", null, "card");
    card.id = id;
    const list = el("dl", null, "grid values");
    pairs.forEach(([label, value]) => {
      const box = el("div");
      const unset = value === null || value === undefined || value === "" || (Array.isArray(value) && !value.length);
      const text = typeof value === "boolean" ? (value ? "On" : "Off") : Array.isArray(value) ? value.join("; ") : value;
      box.append(el("dt", label, "muted"), unset ? el("dd", "Not set", "muted") : el("dd", text));
      list.append(box);
    });
    card.append(el("h2", title), list);
    return card;
  };
  const run = settings.run_limits || {};
  const spend = settings.spend_limits || {};
  const goals = settings.product_goals || {};
  const paused = settings.paused || {};
  const roles = (obj) => ROLES.map((r) => [ROLE_NAMES[r], (obj || {})[r]]);
  const banner = el("div", null, "banner card");
  banner.setAttribute("role", "status");
  const text = el("p");
  text.append(el("b", "Paused:"), document.createTextNode(" changes are disabled until you resume."));
  banner.append(text);
  if (paused.reason) banner.append(el("p", `Reason: ${paused.reason}`, "muted"));
  const resume = el("button", "Resume team", "primary resume");
  resume.type = "button";
  const note = el("p", null, "muted");
  resume.addEventListener("click", async () => {
    if (!resume.dataset.sure) {
      resume.dataset.sure = "1";
      resume.textContent = "Confirm resume";
      note.textContent = "Resuming lets the team start new runs. Press again to confirm.";
      return;
    }
    resume.disabled = true;
    try {
      await call("POST", "/api/control", { team: team(), action: "resume", confirm: true });
      await load();
      say("Team resumed", "ok");
    } catch (error) {
      resume.disabled = false;
      say(`Not resumed: ${error.message}`, "bad");
    }
  });
  banner.append(resume, note);
  document.getElementById("form").replaceChildren(
    banner,
    view("limits", "Run limits", ["Whole team", run.team], ...roles(run.roles)),
    view("limits-spend", "Spend limits (USD)", ["Whole team", spend.team_usd], ["Per run", spend.per_run_usd], ...roles(spend.roles_usd)),
    view("schedules", "Schedules", ...ROLES.map((r) => [ROLE_NAMES[r], (settings.schedules || {})[r]])),
    view("team-card", "Team", ["Developers", settings.developers], ["Model", settings.model]),
    view("product", "Product", ["Goals", goals.goals], ["Non-goals", goals.non_goals]),
    el("p", "Showing the last known settings. Resume the team to change them.", "muted"),
  );
}

async function load() {
  const loading = el("p", "Loading settings…", "muted");
  document.getElementById("status").replaceChildren(loading);
  setBusy(true);
  try {
    const found = await call("GET", `/api/settings?team=${encodeURIComponent(team())}`);
    if (found.read_only) {
      current = null;
      showForm(false);
      document.querySelector("nav.jump").hidden = false;
      document.getElementById("form").hidden = false;
      readOnlyView(found.settings);
      document.getElementById("status").replaceChildren();
      return;
    }
    current = found.settings;
    if (!document.getElementById("f-model")) build();
    showForm(true);
    fill(current);
    document.getElementById("status").replaceChildren();
    document.getElementById("preview").textContent = "No preview yet.";
  } catch (error) {
    current = null;
    explain(error);
  }
  setBusy(!current);
  actions();
}

async function start() {
  build();
  actions();
  // A screenshot fixture: /settings?refusal=CODE shows that refusal's alert without asking the dashboard.
  const shown = new URLSearchParams(location.search).get("refusal");
  if (shown) {
    explain(new Error(shown === "unreachable" ? "network" : shown));
    return;
  }
  try {
    const found = await call("GET", "/api/status");
    const select = document.getElementById("team");
    found.teams.forEach((t) => {
      const option = el("option", t.name);
      option.value = t.name;
      select.append(option);
    });
    select.addEventListener("change", load);
    await load();
  } catch (error) {
    say(`Cannot read the dashboard: ${error.message}`, "bad");
  }
}

start();
