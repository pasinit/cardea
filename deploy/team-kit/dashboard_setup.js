"use strict";

// Team setup: one role at a time, over the settings API (preview, then confirm). Everything from the API is untrusted text: it goes in with textContent or value only.
const ROLES = ["pm", "tl", "dev", "pe"];
const ROLE_NAMES = { pm: "Product manager", tl: "Team lead", dev: "Developer", pe: "Principal engineer" };
// The triggers a role can start on, as cron schedules the host file holds. "keep" leaves a custom schedule as it is.
const TRIGGERS = [
  ["none", "When work arrives (no schedule)", []],
  ["hourly", "Every hour", ["0 * * * *"]],
  ["weekdays", "Weekdays at 9:00", ["0 9 * * 1-5"]],
  ["daily", "Every day at 9:00", ["0 9 * * *"]],
];
let current = null;
let selected = "dev";
let draft = {}; // role -> {count, trigger, budget, runs}
let pending = null;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}
const $ = (id) => document.getElementById(id);
const team = () => $("team").value;

function say(text, className, alert) {
  const p = el("p", text, className);
  if (alert) p.setAttribute("role", "alert");
  $("status").replaceChildren(p);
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

function triggerOf(crons) {
  const key = JSON.stringify(crons || []);
  const hit = TRIGGERS.find((t) => JSON.stringify(t[2]) === key);
  return hit ? hit[0] : "keep";
}

function startDraft(settings) {
  draft = {};
  ROLES.forEach((r) => {
    draft[r] = {
      count: r === "dev" ? settings.developers : 1,
      trigger: triggerOf(settings.schedules[r]),
      budget: settings.spend_limits.roles_usd[r],
      runs: settings.run_limits.roles[r],
    };
  });
}

function summary(r) {
  const d = draft[r];
  const t = d.trigger === "keep" ? "custom schedule" : TRIGGERS.find((x) => x[0] === d.trigger)[1].toLowerCase();
  return `${d.count} running · starts ${t}`;
}

function drawRoles() {
  const box = $("roles");
  box.replaceChildren(...ROLES.map((r) => {
    const b = el("button", null, "role");
    b.type = "button";
    b.append(el("strong", ROLE_NAMES[r]), el("span", summary(r), "meta"));
    if (r === selected) b.setAttribute("aria-current", "true");
    b.addEventListener("click", () => {
      selected = r;
      $("app").classList.add("editing");
      draw();
    });
    return b;
  }));
  $("empty").hidden = true;
}

function numberField(id, label, value, min, step, onChange) {
  const wrap = el("label", null, "field");
  wrap.append(el("span", label));
  const input = el("input");
  input.type = "number";
  input.id = id;
  input.min = String(min);
  input.step = step;
  input.value = value === null || value === undefined ? "" : value;
  input.setAttribute("aria-describedby", `${id}-e`);
  const err = el("p", "", "err");
  err.id = `${id}-e`;
  err.setAttribute("role", "alert");
  input.addEventListener("input", () => {
    onChange(input.value === "" ? null : Number(input.value));
    err.textContent = "";
    pending = null;
  });
  wrap.append(input);
  return [wrap, err];
}

function drawEditor() {
  const d = draft[selected];
  $("ed").textContent = `Edit role: ${ROLE_NAMES[selected]}`;
  const fields = [];
  const name = el("label", null, "field");
  name.append(el("span", "Name"));
  const nameIn = el("input");
  nameIn.value = ROLE_NAMES[selected];
  nameIn.readOnly = true;
  nameIn.setAttribute("aria-describedby", "name-h");
  name.append(nameIn);
  fields.push(name, el("p", "Role names are fixed by the team's host file.", "hint"));
  fields[1].id = "name-h";
  if (selected === "dev") {
    fields.push(...numberField("f-count", "Count", d.count, 1, "1", (v) => (d.count = v)));
  } else {
    fields.push(el("p", "Count: 1. Only developers run in parallel.", "hint"));
  }
  const trig = el("label", null, "field");
  trig.append(el("span", "Starts"));
  const select = el("select");
  const options = TRIGGERS.map((t) => [t[0], t[1]]);
  if (d.trigger === "keep") options.push(["keep", "Custom schedule (keep as is)"]);
  options.forEach(([value, text]) => {
    const o = el("option", text);
    o.value = value;
    select.append(o);
  });
  select.value = d.trigger;
  select.addEventListener("change", () => { d.trigger = select.value; pending = null; drawRoles(); });
  trig.append(select);
  fields.push(trig);
  fields.push(...numberField("f-budget", "Budget per day (US dollars)", d.budget, 0.01, "any", (v) => (d.budget = v)));
  fields.push(...numberField("f-runs", "Runs per day", d.runs, 1, "1", (v) => (d.runs = v)));
  const grants = el("fieldset");
  grants.append(el("legend", "Grants"), el("p", "Grants are set by the team's host file and are not editable here yet. A role is never given more than the supervisor holds.", "hint"));
  fields.push(grants);
  $("fields").replaceChildren(...fields);
}

function draw() {
  $("app").hidden = false;
  drawRoles();
  drawEditor();
}

// Only what differs from the settings now is sent.
function changes() {
  const out = {};
  const nest = (setting, ...path) => (value) => {
    let node = (out[setting] = out[setting] || {});
    path.slice(0, -1).forEach((k) => (node = node[k] = node[k] || {}));
    node[path[path.length - 1]] = value;
  };
  const errors = [];
  ROLES.forEach((r) => {
    const d = draft[r];
    if (r === "dev" && d.count !== current.developers) {
      if (!Number.isInteger(d.count) || d.count < 1) errors.push(["f-count", "Count must be a whole number of 1 or more."]);
      else nest("developers")(d.count);
    }
    if (d.budget !== current.spend_limits.roles_usd[r]) {
      if (d.budget === null || !(d.budget > 0)) errors.push([r === selected ? "f-budget" : null, `${ROLE_NAMES[r]}: budget must be more than 0 dollars.`]);
      else nest("spend_limits", "roles_usd", r)(d.budget);
    }
    if (d.runs !== current.run_limits.roles[r]) {
      if (!Number.isInteger(d.runs) || d.runs < 1) errors.push([r === selected ? "f-runs" : null, `${ROLE_NAMES[r]}: runs per day must be a whole number of 1 or more.`]);
      else nest("run_limits", "roles", r)(d.runs);
    }
    if (d.trigger !== triggerOf(current.schedules[r]) && d.trigger !== "keep") {
      nest("schedules", r)(TRIGGERS.find((t) => t[0] === d.trigger)[2]);
    }
  });
  return { out, errors };
}

function plain(settings) {
  const lines = [];
  const role = (r) => ROLE_NAMES[r];
  if ("developers" in settings) lines.push(`Developer: count ${current.developers} to ${settings.developers}`);
  Object.entries((settings.spend_limits || {}).roles_usd || {}).forEach(([r, v]) => lines.push(`${role(r)}: budget ${current.spend_limits.roles_usd[r]} to ${v} dollars per day`));
  Object.entries((settings.run_limits || {}).roles || {}).forEach(([r, v]) => lines.push(`${role(r)}: runs per day ${current.run_limits.roles[r]} to ${v}`));
  Object.entries(settings.schedules || {}).forEach(([r, v]) => lines.push(`${role(r)}: starts ${v.length ? v.join(", ") : "only when work arrives"}`));
  return lines;
}

async function review() {
  const { out, errors } = changes();
  document.querySelectorAll(".err").forEach((e) => (e.textContent = ""));
  if (errors.length) {
    errors.forEach(([id, text]) => { if (id) $(`${id}-e`).textContent = text; });
    return say(errors.map((e) => e[1]).join(" "), "bad", true);
  }
  if (!Object.keys(out).length) return say("No changes to apply. Edit a field first.", "muted");
  say("Loading team setup...", "muted");
  try {
    const found = await call("POST", "/api/settings/preview", { team: team(), settings: out });
    if (found.status === "unchanged") return say("Already in effect; nothing to apply.", "muted");
    pending = { settings: out, confirm: found.confirm };
    $("changelist").replaceChildren(...plain(out).map((t) => el("li", t)));
    $("diff").replaceChildren(...found.lines.map((line, i) => {
      const text = String(line);
      return el("span", text + (i < found.lines.length - 1 ? "\n" : ""), text.startsWith("-") ? "del" : text.startsWith("+") ? "add" : "");
    }));
    $("app").hidden = true;
    $("reviewbox").hidden = false;
    $("status").replaceChildren();
    $("confirm").focus();
  } catch (error) {
    say(`Could not apply: ${error.message}`, "bad", true);
  }
}

function backToEditing() {
  $("reviewbox").hidden = true;
  $("app").hidden = false;
}

async function confirmApply() {
  const sent = pending;
  if (!sent) return;
  pending = null;
  $("confirm").disabled = true;
  say("Applying...", "muted");
  try {
    await call("POST", "/api/settings/apply", { team: team(), settings: sent.settings, confirm: sent.confirm });
    $("reviewbox").hidden = true;
    await load();
    say("Team updated. Running team now matches the host file.", "ok");
  } catch (error) {
    pending = sent;
    const box = el("div", null, "banner bad");
    box.setAttribute("role", "alert");
    box.append(document.createTextNode(`Could not apply: ${error.message} `));
    const retry = el("button", "Retry");
    retry.type = "button";
    retry.addEventListener("click", confirmApply);
    box.append(retry);
    $("status").replaceChildren(box);
  }
  $("confirm").disabled = false;
}

async function load() {
  say("Loading team setup...", "muted");
  $("app").hidden = true;
  try {
    const found = await call("GET", `/api/settings?team=${encodeURIComponent(team())}`);
    if (found.read_only) {
      current = null;
      return say("This team is paused, so its setup can't be changed. Resume it from Settings first.", "muted");
    }
    current = found.settings;
    startDraft(current);
    $("status").replaceChildren();
    draw();
  } catch (error) {
    current = null;
    say(`Could not load: ${error.message}`, "bad", true);
  }
}

async function start() {
  $("review").addEventListener("click", review);
  $("confirm").addEventListener("click", confirmApply);
  $("backedit").addEventListener("click", backToEditing);
  $("backroles").addEventListener("click", () => $("app").classList.remove("editing"));
  try {
    const found = await call("GET", "/api/status");
    found.teams.forEach((t) => {
      const option = el("option", t.name);
      option.value = t.name;
      $("team").append(option);
    });
    const wanted = new URLSearchParams(location.search).get("team");
    if (wanted && found.teams.some((t) => t.name === wanted)) $("team").value = wanted;
    $("team").addEventListener("change", load);
    await load();
  } catch (error) {
    say(`Cannot read the dashboard: ${error.message}`, "bad", true);
  }
}

start();
