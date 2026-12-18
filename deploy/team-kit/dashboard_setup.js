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
// Grants a role may hold, with a plain label. A grant the host file holds that is not here is shown by its own name.
const GRANTS = [
  ["records:work", "Change work items", "Start, submit and update items."],
  ["env.try", "Run checks", "Run the repository's checks on a change."],
  ["vcs.merge", "Merge pull requests", "Merge approved changes."],
  ["claims:read", "Read claims", "See which paths others are building."],
  ["claims:acquire", "Claim paths", "Claim a path or name before building it."],
  ["web.fetch", "Fetch web pages", "Read pages the host allows."],
  ["groups.manage", "Manage groups", "Add or remove members of the team."],
];
const SENSITIVE = ["vcs.merge", "groups.manage"];
const NAME_OK = /^[a-z][a-z0-9-]{0,31}$/;
let current = null;
let selected = "pool:dev";
let adding = false;
let draft = {}; // role -> {count, trigger, budget, runs}
let custom = []; // [{id, orig, name, grants, count}]: roles of the host file's team section; orig is null for a new one
let nextId = 0;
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
  custom = Object.entries(settings.roles || {}).map(([name, role]) => ({
    id: `r${nextId++}`, orig: name, name, grants: [...role.grants], count: role.count || 1,
  }));
  selected = "pool:dev";
  adding = false;
}

const grantLabel = (g) => (GRANTS.find((x) => x[0] === g) || [g, g])[1];
const customOf = () => custom.find((c) => `role:${c.id}` === selected);

function summary(r) {
  const d = draft[r];
  const t = d.trigger === "keep" ? "custom schedule" : TRIGGERS.find((x) => x[0] === d.trigger)[1].toLowerCase();
  const n = r === "dev" ? d.count : 1;
  return `${n} ${n === 1 ? "member" : "members"} · grants set by host file · starts ${t}`;
}

function drawRoles() {
  const box = $("roles");
  box.replaceChildren(...ROLES.map((r) => {
    const b = el("button", null, "role");
    b.type = "button";
    b.append(el("strong", ROLE_NAMES[r]), el("span", summary(r), "meta"));
    if (!adding && selected === `pool:${r}`) b.setAttribute("aria-current", "true");
    b.addEventListener("click", () => pick(`pool:${r}`));
    return b;
  }).concat(custom.map((c) => {
    const b = el("button", null, "role");
    b.type = "button";
    const n = c.grants.length;
    const meta = `${c.count} ${c.count === 1 ? "member" : "members"} · ${n} ${n === 1 ? "grant" : "grants"}${c.orig === null ? " · new" : ""}`;
    b.append(el("strong", c.name), el("span", meta, "meta"));
    if (!adding && selected === `role:${c.id}`) b.setAttribute("aria-current", "true");
    b.addEventListener("click", () => pick(`role:${c.id}`));
    return b;
  })));
  $("empty").hidden = true;
}

function pick(key) {
  selected = key;
  adding = false;
  $("app").classList.add("editing");
  draw();
}

// One checkbox per grant, 44px rows, a label and a one-line description. `held` is the array the boxes edit.
function grantsFieldset(held, prefix) {
  const set = el("fieldset");
  set.append(el("legend", "Grants"));
  const grid = el("div", null, "grants");
  const known = GRANTS.map((g) => g[0]);
  const rows = GRANTS.concat(held.filter((g) => !known.includes(g)).map((g) => [g, g, "Held in the host file."]));
  rows.forEach(([name, label, text], i) => {
    const row = el("label", null, "check");
    const box = el("input");
    box.type = "checkbox";
    box.id = `${prefix}-${i}`;
    box.checked = held.includes(name);
    box.addEventListener("change", () => {
      const at = held.indexOf(name);
      if (box.checked && at < 0) held.push(name);
      if (!box.checked && at >= 0) held.splice(at, 1);
      pending = null;
      drawRoles();
    });
    const words = el("span", label);
    if (SENSITIVE.includes(name)) text = `${text} Sensitive grant.`;
    words.append(el("small", text));
    row.append(box, words);
    grid.append(row);
  });
  set.append(grid);
  return set;
}

// A role name, checked as the host file checks it. Returns an error text or "".
function nameError(value, skip) {
  if (!NAME_OK.test(value)) return "Name must be lowercase letters, digits and dashes.";
  if (custom.some((c) => c !== skip && c.name === value)) return "Name already used. Pick another name.";
  return "";
}

function nameField(id, value, onKey) {
  const wrap = el("label", null, "field");
  wrap.append(el("span", "Role name"));
  const input = el("input");
  input.id = id;
  input.value = value;
  input.setAttribute("aria-describedby", `${id}-h ${id}-e`);
  input.addEventListener("keydown", onKey);
  wrap.append(input);
  const hint = el("p", "Lowercase letters, digits and dashes.", "hint");
  hint.id = `${id}-h`;
  const err = el("p", "", "err");
  err.id = `${id}-e`;
  err.setAttribute("role", "alert");
  return [wrap, hint, err, input];
}

function drawCustomEditor(role) {
  $("ed").textContent = `Edit role: ${role.name}`;
  const rename = $("rename");
  rename.hidden = false;
  rename.onclick = () => {
    const [wrap, hint, err, input] = nameField("f-name", role.name, (e) => { if (e.key === "Escape") { drawEditor(); $("rename").focus(); } });
    const save = el("button", "Save name", "primary");
    save.type = "button";
    const cancel = el("button", "Cancel");
    cancel.type = "button";
    const done = () => { drawEditor(); $("rename").focus(); };
    save.addEventListener("click", () => {
      const value = input.value.trim();
      const bad = value === role.name ? "" : nameError(value, role);
      if (bad) { err.textContent = bad; input.setAttribute("aria-invalid", "true"); return; }
      role.name = value;
      pending = null;
      drawRoles();
      done();
    });
    cancel.addEventListener("click", done);
    const bar = el("div", null, "bar");
    bar.append(save, cancel);
    $("fields").replaceChildren(wrap, hint, err, bar);
    $("ed").textContent = `Edit role: ${role.name}`;
    input.focus();
  };
  const parts = [grantsFieldset(role.grants, "g")];
  if (role.orig !== null && role.count > 0) {
    const warn = el("p", `${role.count} ${role.count === 1 ? "member uses" : "members use"} this role. Removing a grant takes it from ${role.count === 1 ? "them" : "all of them"}.`, "warn");
    parts.push(warn);
  }
  $("fields").replaceChildren(...parts);
}

function drawAdding() {
  $("ed").textContent = "Add role";
  $("rename").hidden = true;
  const held = [];
  const [wrap, hint, err, input] = nameField("f-new", "", () => {});
  const add = el("button", "Add", "primary");
  add.type = "button";
  const cancel = el("button", "Cancel");
  cancel.type = "button";
  add.addEventListener("click", () => {
    const value = input.value.trim();
    const bad = nameError(value, null);
    if (bad) { err.textContent = bad; input.setAttribute("aria-invalid", "true"); input.focus(); return; }
    const role = { id: `r${nextId++}`, orig: null, name: value, grants: held, count: 0 };
    custom.push(role);
    pending = null;
    pick(`role:${role.id}`);
  });
  cancel.addEventListener("click", () => { adding = false; draw(); });
  const bar = el("div", null, "bar");
  bar.append(add, cancel);
  $("fields").replaceChildren(wrap, hint, err, grantsFieldset(held, "n"), bar);
  $("review").hidden = true;
  input.focus();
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
  $("review").hidden = false;
  $("rename").hidden = true;
  if (adding) return drawAdding();
  const role = customOf();
  if (role) return drawCustomEditor(role);
  const pool = selected.replace("pool:", "");
  const d = draft[pool];
  $("ed").textContent = `Edit role: ${ROLE_NAMES[pool]}`;
  const fields = [];
  const name = el("label", null, "field");
  name.append(el("span", "Name"));
  const nameIn = el("input");
  nameIn.value = ROLE_NAMES[pool];
  nameIn.readOnly = true;
  nameIn.setAttribute("aria-describedby", "name-h");
  name.append(nameIn);
  fields.push(name, el("p", "Role names are fixed by the team's host file.", "hint"));
  fields[1].id = "name-h";
  if (pool === "dev") {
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
  fields.push(el("p", "Grants for this role are set by the team's host file and are not editable here.", "hint"));
  $("fields").replaceChildren(...fields);
}

function draw() {
  $("app").hidden = false;
  drawRoles();
  drawEditor();
}

const selectedPool = () => (selected.startsWith("pool:") && !adding ? selected.slice(5) : null);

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
      if (d.budget === null || !(d.budget > 0)) errors.push([r === selectedPool() ? "f-budget" : null, `${ROLE_NAMES[r]}: budget must be more than 0 dollars.`]);
      else nest("spend_limits", "roles_usd", r)(d.budget);
    }
    if (d.runs !== current.run_limits.roles[r]) {
      if (!Number.isInteger(d.runs) || d.runs < 1) errors.push([r === selectedPool() ? "f-runs" : null, `${ROLE_NAMES[r]}: runs per day must be a whole number of 1 or more.`]);
      else nest("run_limits", "roles", r)(d.runs);
    }
    if (d.trigger !== triggerOf(current.schedules[r]) && d.trigger !== "keep") {
      nest("schedules", r)(TRIGGERS.find((t) => t[0] === d.trigger)[2]);
    }
  });
  const roles = {};
  custom.forEach((c) => {
    const was = c.orig === null ? null : current.roles[c.orig];
    const same = was && was.grants.length === c.grants.length && was.grants.every((g) => c.grants.includes(g));
    if (c.orig === null) roles[c.name] = { grants: [...c.grants] };
    else if (c.name !== c.orig) roles[c.name] = { grants: [...c.grants], rename_from: c.orig };
    else if (!same) roles[c.name] = { grants: [...c.grants] };
  });
  if (Object.keys(roles).length) out.roles = roles;
  return { out, errors };
}

function plain(settings) {
  const lines = [];
  const role = (r) => ROLE_NAMES[r];
  if ("developers" in settings) lines.push(`Developer: count ${current.developers} to ${settings.developers}`);
  Object.entries((settings.spend_limits || {}).roles_usd || {}).forEach(([r, v]) => lines.push(`${role(r)}: budget ${current.spend_limits.roles_usd[r]} to ${v} dollars per day`));
  Object.entries((settings.run_limits || {}).roles || {}).forEach(([r, v]) => lines.push(`${role(r)}: runs per day ${current.run_limits.roles[r]} to ${v}`));
  Object.entries(settings.schedules || {}).forEach(([r, v]) => lines.push(`${role(r)}: starts ${v.length ? v.join(", ") : "only when work arrives"}`));
  custom.forEach((c) => {
    const was = c.orig === null ? null : current.roles[c.orig];
    if (!was) { lines.push(`+ new role “${c.name}” (${c.grants.length} ${c.grants.length === 1 ? "grant" : "grants"})`); c.grants.filter((g) => SENSITIVE.includes(g)).forEach((g) => lines.push(`+ grant: ${c.name} gets “${grantLabel(g)}” (sensitive)`)); return; }
    if (c.name !== c.orig) lines.push(`${c.orig} renamed to “${c.name}”`);
    c.grants.filter((g) => !was.grants.includes(g)).forEach((g) => lines.push(`+ grant: ${c.name} gets “${grantLabel(g)}”${SENSITIVE.includes(g) ? " (sensitive)" : ""}`));
    was.grants.filter((g) => !c.grants.includes(g)).forEach((g) => lines.push(`− ${c.name}: grant “${grantLabel(g)}” removed`));
  });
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
  say("Checking changes…", "muted");
  try {
    const found = await call("POST", "/api/settings/preview", { team: team(), settings: out });
    if (found.status === "unchanged") return say("Already in effect; nothing to apply.", "muted");
    pending = { settings: out, confirm: found.confirm };
    $("changelist").replaceChildren(...plain(out).map((t) => el("li", t, t.startsWith("+") ? "add" : t.startsWith("−") ? "del" : "")));
    const used = custom.filter((c) => c.orig !== null && c.count > 0 && out.roles && (out.roles[c.name]));
    $("members").replaceChildren(...used.map((c) => el("p", `${c.count} ${c.count === 1 ? "member uses" : "members use"} “${c.orig}”.`, "warn")));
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
    say("Changes applied. Roles saved.", "ok");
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
  say("Loading roles…", "muted");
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

// ?view=role|rename|add|review opens that state, so a link (and a screenshot route) can show it.
async function openView(view) {
  if (!view) return;
  if (view === "add") return $("addrole").click();
  if (!custom.length) return;
  pick(`role:${custom[0].id}`);
  if (view === "rename") $("rename").click();
  if (view === "review") {
    const box = document.querySelector("#fields input[type=checkbox]:not(:checked)");
    if (box) box.click();
    await review();
  }
}

async function start() {
  $("review").addEventListener("click", review);
  $("confirm").addEventListener("click", confirmApply);
  $("backedit").addEventListener("click", backToEditing);
  $("addrole").addEventListener("click", () => { adding = true; $("app").classList.add("editing"); draw(); });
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
    await openView(new URLSearchParams(location.search).get("view"));
  } catch (error) {
    say(`Cannot read the dashboard: ${error.message}`, "bad", true);
  }
}

start();
