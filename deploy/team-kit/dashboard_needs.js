"use strict";

// The page renders what the kernel says waits on the owner (GET /api/needs) and sends the
// owner's decision (POST /api/decide). Everything from the API is untrusted text: it is only
// ever put in with textContent, and a link only when it is an https or same-site address.

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function banner(text, className, role, action) {
  const box = el("p", text + " ", "banner" + (className ? " " + className : ""));
  box.setAttribute("role", role || "status");
  if (action) box.append(action);
  return box;
}

function link(url, label, fragment) {
  if (typeof url !== "string" || !/^(https:\/\/|\/)[^\s<>"']+$/.test(url)) return null;
  const a = el("a", label);
  a.href = url + fragment;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function ago(stamp) {
  const seconds = (Date.now() - Date.parse(stamp)) / 1000;
  if (!isFinite(seconds) || seconds < 0) return "";
  const units = [["day", 86400], ["hour", 3600], ["minute", 60]];
  for (const [name, size] of units) {
    if (seconds >= size) {
      const n = Math.floor(seconds / size);
      return n + " " + name + (n === 1 ? "" : "s") + " ago";
    }
  }
  return "just now";
}

async function call(method, path, body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const found = await response.json();
  if (!response.ok) throw new Error(found.code || "failed");
  return found;
}

const status = document.getElementById("status");
const list = document.getElementById("list");

function card(team, item) {
  const mock = item.kind === "mock";
  const article = el("article", null, "post");
  article.append(el("h3", item.needed));
  const since = item.waiting_since ? "waiting since " + ago(item.waiting_since) : "waiting";
  article.append(
    el("div", `${team} · Work item ${item.record_id.slice(0, 8)}… · ${since}${mock ? "" : " · no mock"}`, "meta"),
  );
  if (mock) {
    const phone = link(item.mock_url, "Phone (390px)", "#width=390");
    const desktop = link(item.mock_url, "Desktop (1280px)", "#width=1280");
    const open = link(item.mock_url, "Open the mock", "");
    const links = el("p", "Link: ", "sub");
    if (phone && desktop && open) {
      links.append(phone, " · ", desktop, " · ", open);
    } else {
      links.append("the item names no mock address yet");
    }
    article.append(links);
  }
  const form = el("form");
  const label = el("label", null, "field");
  label.append(el("span", mock ? "Comment (needed when you request changes)" : "Your answer"));
  const text = el("textarea");
  text.maxLength = 4000;
  label.append(text);
  const row = el("div", null, "row");
  const message = el("div");
  const buttons = [];
  let last = null;

  function lock(on) {
    for (const b of buttons) b.disabled = on;
    text.disabled = on;
  }

  async function send(decision) {
    last = decision;
    message.replaceChildren();
    if (decision !== "approve" && !text.value.trim()) {
      message.append(
        banner(
          decision === "answer" ? "Write your answer first." : "Add a comment to request changes.",
          "bad",
          "alert",
        ),
      );
      text.focus();
      return;
    }
    lock(true);
    try {
      const done = await call("POST", "/api/decide", {
        team,
        record_id: item.record_id,
        decision,
        comment: text.value,
      });
      const what =
        decision === "approve" ? "Approved" : decision === "answer" ? "Answer sent" : "Changes requested";
      article.replaceChildren(banner(`${what}. Recorded as “${done.recorded_as}”.`, "ok", "status"));
      await refresh(false);
    } catch (error) {
      lock(false);
      const again = el("button", "Try again");
      again.type = "button";
      again.addEventListener("click", () => send(last));
      message.append(banner("Could not record your decision. Nothing was saved.", "bad", "alert", again));
    }
  }

  function button(name, decision, primary) {
    const b = el("button", name);
    b.type = "button";
    if (primary) b.className = "primary";
    b.addEventListener("click", () => send(decision));
    buttons.push(b);
    row.append(b);
  }
  if (mock) {
    button("Approve", "approve", true);
    button("Request changes", "request_changes", false);
  } else {
    button("Send answer", "answer", true);
  }
  form.addEventListener("submit", (event) => event.preventDefault());
  form.append(label, row, message);
  article.append(form);
  return article;
}

function badge(count) {
  const node = document.getElementById("badge");
  node.hidden = count === 0;
  node.textContent = String(count);
  node.setAttribute("aria-label", count + " waiting");
}

async function refresh(first) {
  if (first) status.replaceChildren(banner("Loading what is waiting on you…", "", "status"));
  let found;
  try {
    found = await call("GET", "/api/needs");
  } catch (error) {
    const retry = el("button", "Retry");
    retry.type = "button";
    retry.addEventListener("click", () => refresh(true));
    status.replaceChildren(banner("Could not load the list.", "bad", "alert", retry));
    return;
  }
  const failed = found.teams.filter((t) => t.error).map((t) => t.team);
  const cards = [];
  for (const t of found.teams) for (const item of t.items || []) cards.push([t, item]);
  cards.sort((a, b) => (a[1].waiting_since || "￿").localeCompare(b[1].waiting_since || "￿"));
  const n = cards.length;
  document.getElementById("heading").textContent =
    n === 1 ? "1 item waiting on you" : `${n} items waiting on you`;
  document.title = "Needs you (" + n + ")";
  badge(n);
  status.replaceChildren();
  if (failed.length) {
    status.append(banner("Could not read: " + failed.join(", ") + ".", "bad", "alert"));
  }
  if (n === 0 && !failed.length) {
    const back = el("a", "Back to Overview");
    back.href = "/";
    status.append(banner("Nothing is waiting on you.", "", "status", back));
  }
  // After a decision the cards stay as they are, so the confirmation and any typing remain.
  if (first) {
    list.replaceChildren(
      ...cards.map(([t, i]) => {
        const c = card(t.team, i);
        c.dataset.id = i.record_id;
        return c;
      }),
    );
  }
}

refresh(true);
