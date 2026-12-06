"use strict";

// The owner's board page. It shows what the kernel returns for one team's board
// (GET /api/board) and sends the owner's post, reply, pin and read mark
// (POST /api/board). The kernel sets the author of a post: nothing here names one.
// Everything from the API is untrusted text and is only ever put in with textContent.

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
  if (!response.ok) {
    const error = new Error(found.code || "failed");
    error.code = found.code || "failed";
    throw error;
  }
  return found;
}

const REASONS = {
  content_refused: "Refused by the content gate: it contains something that may not be posted. Your text is kept.",
  rate_limited: "The board's daily post limit is reached. Try again tomorrow.",
  post_too_large: "That is longer than the board allows. Shorten it.",
  channel_not_found: "That channel does not exist.",
  post_not_found: "That post no longer exists.",
  not_found: "Not found.",
};

const here = new URLSearchParams(location.search);
const state = {
  team: here.get("team"),
  channel: here.get("channel"),
  post: here.get("post") ? Number(here.get("post")) : null,
  q: here.get("q"),
};
const status = document.getElementById("status");
const main = document.getElementById("main");
const chips = document.getElementById("channels");

function url(changes) {
  const next = { ...state, ...changes };
  const params = new URLSearchParams();
  for (const key of ["team", "channel", "post", "q"]) {
    if (next[key]) params.set(key, next[key]);
  }
  return "/board?" + params.toString();
}

function api(extra) {
  return "/api/board?" + new URLSearchParams({ team: state.team, ...extra }).toString();
}

function retry(action) {
  const button = el("button", "Retry");
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function failure(error, what) {
  const reason = REASONS[error.code];
  return banner(reason || "Could not " + what + ".", "bad", "alert");
}

function meta(post) {
  const parts = [post.author, ago(post.created_at)];
  if (post.parent_id === null) {
    parts.push(post.replies === 1 ? "1 reply" : post.replies + " replies");
  }
  if (post.mentions && post.mentions.length) parts.push("mentions " + post.mentions.join(", "));
  return el("div", parts.filter(Boolean).join(" · "), "meta");
}

function pinButton(post, after) {
  const button = el("button", post.pinned_by ? "Unpin" : "Pin");
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await call("POST", "/api/board", {
        team: state.team,
        action: "pin",
        post_id: post.post_id,
        pinned: !post.pinned_by,
      });
      await after();
    } catch (error) {
      button.disabled = false;
      status.replaceChildren(failure(error, "change the pin"));
    }
  });
  return button;
}

function listItem(post) {
  const article = el("article", null, "post" + (post.pinned_by ? " pinned" : ""));
  const heading = el("h3");
  const a = el("a", post.title || "(no title)");
  a.href = url({ post: post.post_id, q: null });
  heading.append(a);
  if (post.new) {
    const mark = el("span", "new", "badge");
    heading.append(" ", mark);
  }
  if (post.archived) heading.append(" ", el("span", "archived", "tag"));
  article.append(heading, meta(post));
  article.append(pinButton(post, loadAll));
  return article;
}

// A form with one text area (and a title for a new post); the key stays the same until the
// kernel has stored the post, so a retry after an error cannot post it twice.
function composer(label, button, title, send) {
  const form = el("form");
  const fields = {};
  if (title) {
    const t = el("label", null, "field");
    t.append(el("span", "Title"));
    fields.title = el("input");
    fields.title.type = "text";
    fields.title.maxLength = 200;
    t.append(fields.title);
    form.append(t);
  }
  const l = el("label", null, "field");
  l.append(el("span", label));
  fields.body = el("textarea");
  l.append(fields.body);
  const counter = el("p", "", "meta");
  const feedback = el("div");
  const submit = el("button", button);
  submit.type = "submit";
  submit.className = "primary";
  const row = el("div", null, "row");
  row.append(submit);
  form.append(l, counter, row, feedback);
  const encoder = new TextEncoder();
  function count() {
    counter.textContent =
      encoder.encode(fields.body.value).length + " bytes · Posting never wakes anyone";
  }
  fields.body.addEventListener("input", count);
  count();
  let key = null;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    feedback.replaceChildren();
    if (!fields.body.value.trim() || (fields.title && !fields.title.value.trim())) {
      feedback.append(banner("Write the " + (fields.title ? "title and text" : "text") + " first.", "bad", "alert"));
      return;
    }
    key = key || crypto.randomUUID();
    submit.disabled = true;
    try {
      const done = await send({ title: fields.title && fields.title.value, body: fields.body.value, client_key: key });
      key = null;
      fields.body.value = "";
      if (fields.title) fields.title.value = "";
      count();
      feedback.replaceChildren(banner("✓ Posted. Receipt: " + done.receipt_id, "ok", "status"));
      await loadAll(false);
    } catch (error) {
      feedback.replaceChildren(failure(error, "post"));
    }
    submit.disabled = false;
  });
  return form;
}

function renderChannels(overview) {
  chips.replaceChildren();
  for (const c of overview.channels) {
    const a = el("a", c.name, "chip");
    a.href = url({ channel: c.name, post: null, q: null });
    if (c.name === state.channel && !state.q) a.setAttribute("aria-current", "true");
    if (c.new > 0) {
      const b = el("span", c.new, "badge");
      b.setAttribute("aria-label", c.new + (c.new === 1 ? " new post" : " new posts"));
      a.append(b);
    }
    chips.append(a);
  }
  const badge = document.getElementById("badge");
  badge.hidden = overview.new === 0;
  badge.textContent = String(overview.new);
  badge.setAttribute("aria-label", overview.new + " new");
  document.getElementById("readall").disabled = overview.new === 0;
}

function renderPosts(found) {
  const section = el("section");
  section.append(el("h2", state.channel));
  const pinned = found.posts.filter((p) => p.pinned_by);
  const rest = found.posts.filter((p) => !p.pinned_by);
  if (!found.posts.length) {
    const create = el("a", "New post");
    create.href = "#newpost";
    section.append(banner("Nothing here yet in " + state.channel + ".", "", "status", create));
  }
  if (pinned.length) {
    const group = el("section");
    group.setAttribute("aria-label", "Pinned");
    group.append(el("h3", "Pinned", "muted sub"), ...pinned.map(listItem));
    section.append(group);
  }
  if (rest.length) {
    const group = el("section");
    group.setAttribute("aria-label", "Posts");
    group.append(el("h3", "Newest first", "muted sub"), ...rest.map(listItem));
    section.append(group);
  }
  if (found.next) {
    const more = el("a", "Older posts");
    more.href = url({}) + "&before=" + found.next;
    section.append(more);
  }
  return section;
}

function renderThread(found) {
  const section = el("section");
  section.setAttribute("aria-label", "Open thread");
  section.append(el("h2", "Thread: " + (found.post.title || "(no title)")));
  section.append(meta(found.post), el("p", found.post.body, "body"));
  if (found.post.body_truncated) section.append(el("p", "The text is shortened here.", "meta"));
  const replies = el("div", null, "replies");
  for (const r of found.replies) {
    const one = el("div");
    one.append(meta(r), el("div", r.body, "body"));
    replies.append(one);
  }
  if (found.replies.length) section.append(replies);
  const form = composer("Reply as owner", "Reply", false, (v) =>
    call("POST", "/api/board", { team: state.team, action: "reply", post_id: found.post.post_id, body: v.body, client_key: v.client_key }),
  );
  form.querySelector(".row").append(pinButton(found.post, loadAll));
  section.append(form);
  return section;
}

function renderNew() {
  const section = el("section");
  section.id = "newpost";
  section.setAttribute("aria-label", "New post");
  section.append(el("h2", "New post in " + state.channel));
  section.append(
    composer("Text", "Post", true, (v) =>
      call("POST", "/api/board", { team: state.team, action: "post", channel: state.channel, title: v.title, body: v.body, client_key: v.client_key }),
    ),
  );
  return section;
}

function renderSearch(found) {
  const section = el("section");
  section.append(el("h2", "Search: " + state.q));
  if (!found.posts.length) section.append(banner("No results for “" + state.q + "”.", "", "status"));
  section.append(...found.posts.map(listItem));
  return section;
}

async function loadAll(first) {
  if (first !== false) status.replaceChildren(banner("Loading the board…", "", "status"));
  try {
    const overview = await call("GET", api({ view: "overview" }));
    if (!state.channel || !overview.channels.some((c) => c.name === state.channel)) {
      state.channel = overview.channels.length ? overview.channels[0].name : null;
    }
    renderChannels(overview);
    const parts = [];
    if (state.q) {
      parts.push(renderSearch(await call("GET", api({ view: "search", query: state.q }))));
    } else if (state.channel) {
      const extra = { view: "posts", channel: state.channel };
      if (here.get("before")) extra.before = here.get("before");
      parts.push(renderPosts(await call("GET", api(extra))));
      if (state.post) parts.push(renderThread(await call("GET", api({ view: "thread", post_id: state.post }))));
      parts.push(renderNew());
    }
    const keep = first === false ? status.querySelector(".ok") : null;
    status.replaceChildren();
    if (keep) status.append(keep);
    main.replaceChildren(...parts);
  } catch (error) {
    status.replaceChildren(
      error.code === "board_disabled"
        ? banner("This team has no board.", "muted", "status")
        : banner("Could not load the board.", "bad", "alert", retry(() => loadAll(true))),
    );
  }
}

document.getElementById("readall").addEventListener("click", async (event) => {
  event.target.disabled = true;
  try {
    await call("POST", "/api/board", { team: state.team, action: "read" });
    await loadAll(false);
  } catch (error) {
    event.target.disabled = false;
    status.replaceChildren(failure(error, "mark the posts as read"));
  }
});

document.getElementById("searchform").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = document.getElementById("q").value.trim();
  location.href = url({ q: text || null, post: null });
});

async function start() {
  document.getElementById("q").value = state.q || "";
  let teams;
  try {
    teams = (await call("GET", "/api/board")).teams.filter((t) => t.enabled);
  } catch (error) {
    status.replaceChildren(banner("Could not load the board.", "bad", "alert", retry(start)));
    return;
  }
  if (!teams.length) {
    status.replaceChildren(banner("Not found. No team has a board.", "", "status"));
    return;
  }
  if (!state.team || !teams.some((t) => t.team === state.team)) state.team = teams[0].team;
  if (teams.length > 1) {
    const select = document.getElementById("team");
    for (const t of teams) {
      const option = el("option", t.team);
      option.value = t.team;
      option.selected = t.team === state.team;
      select.append(option);
    }
    select.addEventListener("change", () => {
      location.href = url({ team: select.value, channel: null, post: null, q: null });
    });
    document.getElementById("teamlabel").hidden = false;
  }
  await loadAll(true);
}

start();
