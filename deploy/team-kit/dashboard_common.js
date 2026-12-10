"use strict";

// Helpers shared by the Teams and Needs-you pages. Everything from the API is untrusted text:
// it is only ever put in with textContent, and nothing from the API becomes a link.

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many || one + "s"}`;
}

// "just now", "5 min ago", "2 h ago", "3 d ago", then the date. Never microseconds, never ISO.
function ago(iso, now) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const s = Math.max(0, Math.round(((now || Date.now()) - t) / 1000));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  if (s < 14 * 86400) return `${Math.floor(s / 86400)} d ago`;
  return new Date(t).toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

// "45 min", "3 h 10 min", "2 d 4 h": a length of time.
function waitAge(ms) {
  const minutes = Math.max(0, Math.floor(ms / 60000));
  if (minutes < 1) return "under 1 min";
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
  const days = Math.floor(hours / 24);
  return hours % 24 ? `${days} d ${hours % 24} h` : `${days} d`;
}

function exact(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "medium" });
}

// A relative time that shows the exact one on hover. `tick()` keeps it current between refreshes.
function when(iso) {
  const node = el("time", ago(iso) || "-");
  node.dateTime = typeof iso === "string" ? iso : "";
  node.title = exact(iso);
  node.dataset.ago = iso || "";
  return node;
}

// A length of time that keeps counting: "waiting for 3 h 10 min".
function elapsed(iso) {
  const node = el("span", waitAge(Date.now() - Date.parse(iso)));
  node.dataset.since = iso;
  return node;
}

function tick() {
  document.querySelectorAll("time[data-ago]").forEach((node) => {
    const text = ago(node.dataset.ago);
    if (text && node.textContent !== text) node.textContent = text;
  });
  document.querySelectorAll("span[data-since]").forEach((node) => {
    const text = waitAge(Date.now() - Date.parse(node.dataset.since));
    if (node.textContent !== text) node.textContent = text;
  });
}

function pill(level, label) {
  return el("span", label, `pill ${level}`);
}

async function request(method, path, body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let found = {};
  try {
    found = await response.json();
  } catch (error) {
    found = {};
  }
  if (!response.ok) throw new Error(found.code || "failed");
  return found;
}

function get(path) {
  return request("GET", path);
}

function post(path, body) {
  return request("POST", path, body);
}

// A clamped text that opens on a tap or Enter, so the whole message can be read.
function expandable(node) {
  node.classList.add("expand");
  node.tabIndex = 0;
  node.setAttribute("role", "button");
  node.setAttribute("aria-expanded", "false");
  node.title = "Show the whole message";
  const toggle = () => {
    node.setAttribute("aria-expanded", String(node.classList.toggle("open")));
  };
  node.addEventListener("click", toggle);
  node.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle();
    }
  });
  return node;
}

// "Review approval refused" inside a sentence: the first letter in lower case.
function lowerFirst(text) {
  return text.charAt(0).toLowerCase() + text.slice(1);
}
