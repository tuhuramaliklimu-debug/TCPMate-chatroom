// TCPMate client, phase 5: three-column chat, auto-reconnect, history, offline messages, file sharing.
// All user text is shown with textContent (no HTML injection).
const $ = (id) => document.getElementById(id);

const EMOJIS = ["😀", "😂", "😊", "😍", "😎", "🤔", "😢", "😡", "👍", "👎", "👏", "🙏",
  "💪", "🎉", "❤️", "🔥", "✅", "❌", "⭐", "☕", "📚", "💻", "📡", "🌐"];
const REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"];   // same list as the server
const MAX_KEEP = 500;           // messages kept per chat in the page (older ones stay on the server)
const TYPING_SEND_GAP = 2000;   // send "typing" at most every 2 s (the server also drops extras)
const TYPING_SHOW = 3000;       // hide "x is typing" 3 s after the last signal
const MAX_FILE = 5 * 1024 * 1024;   // same limit as the server (the server checks again)
const CHUNK = 32 * 1024;           // bytes per binary WebSocket frame (server allows 64 KB)

let ws = null;
let retries = 0;
let retryTimer = null;
let me = null;                  // my nickname, set by "welcome"
let users = [];                 // online names
let avatars = {};               // name -> file id of their profile picture
let seen = {};                  // name -> time they went offline ("last seen")
let editing = null;             // my message being edited, or null
let joinReq = { pending: {}, mine: [] };   // join requests: waiting for me (as admin), and my own
let admins = {};                // group -> its admin (creator)
let pins = {};                  // chat key -> its pinned message (or null)
let topChats = [];              // chats I pinned to the top of my list (kept in this browser)
let archived = [];              // chats I archived: only listed in the Archived tab (the server sends the list)
let blocked = new Set();        // names I blocked (the server sends the list)
let everyone = [];              // all registered names (online and offline)
let groups = {};                // group name -> member names
let convs = {};                 // chat key -> { messages: [], unread: 0 }. Keys: "public", "@bob", "#cn"
let current = "";               // the open chat ("" = none yet: the user picks one)
let typing = {};                // chat key -> { name: timer }
let lastTypingSent = 0;
let errorTimer;
let pendingFile = null;         // the file waiting for "upload_ready" or being sent

// ---------- small helpers ----------

// Make an element; text goes in with textContent, so it is never run as HTML.
function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

// ids: server message ids already in this chat, so a message is never shown twice
// Read marks: per chat, the newest message id I have seen. Kept in this browser (localStorage),
// so unread counts survive a refresh (the server counts everything as seen when the page disconnects).
let reads = {};
const saveReads = () => localStorage.setItem("read:" + me, JSON.stringify(reads));
function markRead(key) {
  let top = 0;
  for (const id of conv(key).ids) top = Math.max(top, id);
  if (top > (reads[key] ?? 0)) {
    reads[key] = top;
    saveReads();
  }
}

const conv = (key) => (convs[key] ??= { messages: [], unread: 0, ids: new Set() });
// which chat a message belongs to: "public", "@other-person" or "#group"
const keyOf = (m) => (m.type === "private" ? "@" + (m.sender === me ? m.to : m.sender)
  : m.type === "group_msg" ? "#" + m.group : "public");
const chatName = (key) => (key === "public" ? "Everyone" : key[0] === "@" ? key.slice(1) : key);
const isOnline = (name) => users.some((u) => u.toLowerCase() === name.toLowerCase());
const timeText = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
const sameDay = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();

function dayText(t) {
  const now = Date.now() / 1000;
  if (sameDay(t, now)) return "Today";
  if (sameDay(t, now - 86400)) return "Yesterday";
  return new Date(t * 1000).toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" });
}

// Circle with initials; the green shade is worked out from the name, so each person keeps theirs.
// online: true/false adds a green/grey dot; undefined adds none.
function avatar(name, size, online) {
  const a = el("span", name.replace(/^[#@]/, "").slice(0, 2).toUpperCase(), "avatar" + (size ? " " + size : ""));
  let h = 0;
  for (const ch of name.toLowerCase()) h = (h * 31 + ch.codePointAt(0)) % 997;
  // greens or roses (follows the theme), always dark enough for white text
  const base = { pink: 325, dark: 175 }[document.documentElement.dataset.theme] ?? 135;   // rose / teal / green
  a.style.background = `hsl(${base + (h % 30)} 38% ${30 + (h % 9)}%)`;
  if (avatars[name]) {                           // profile picture instead of initials
    const img = el("img");
    img.src = `/files/${encodeURIComponent(avatars[name])}?token=${encodeURIComponent(sessionStorage.getItem("token") || "")}`;
    img.alt = "";
    a.textContent = "";
    a.append(img);
  }
  a.setAttribute("aria-hidden", "true");
  if (online !== undefined) a.append(el("span", undefined, "dot" + (online ? " on" : "")));
  return a;
}

function showError(text) {
  $("error").textContent = text;
  clearTimeout(errorTimer);
  errorTimer = setTimeout(() => { $("error").textContent = ""; }, 3500);
}

function setStatus(state, text) {   // state: connecting | connected | reconnecting | offline
  $("status").className = state;
  $("status").textContent = text;
}

// ---------- connection with auto-reconnect ----------

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
    return true;
  }
  return false;
}

function connect() {
  clearTimeout(retryTimer);
  setStatus("connecting", retries ? "reconnecting…" : "connecting…");
  // Same host and port that served this page; "ws:" is WebSocket over plain TCP.
  // page loaded over HTTPS: the chat must use WSS too (browsers block ws:// on an https:// page)
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}`);
  ws.onopen = () => {
    retries = 0;
    const token = sessionStorage.getItem("token");
    if (token) {                    // we were logged in: log back in with the token, not the password
      send({ type: "resume", token });
      setStatus("connecting", "logging back in…");
    } else {
      setStatus("connected", "connected");
    }
  };
  ws.onmessage = onMessage;
  ws.onclose = (e) => {
    endUpload();                    // a half-sent file is dropped by the server too
    if (e.code === 4000) {          // our server code: this account was opened in another tab
      setStatus("offline", "open in another tab");
      showError("You signed in from another tab. Reload this page to use it here.");
      return;                       // do not reconnect, or the two tabs would keep kicking each other
    }
    if (!navigator.onLine) {        // no network at all: wait for the "online" event below
      setStatus("offline", "offline");
      return;
    }
    // wait 1, 2, 4, 8, then 15 s between tries, so a down server is not hammered
    const wait = Math.min(1000 * 2 ** retries, 15000);
    retries++;
    setStatus("reconnecting", `reconnecting in ${wait / 1000}s…`);
    retryTimer = setTimeout(connect, wait);
  };
}

addEventListener("online", () => {
  if (!ws || ws.readyState === WebSocket.CLOSED) connect();
});
addEventListener("offline", () => setStatus("offline", "offline"));

// ---------- messages ----------

function messageNode(m) {
  if (m.kind === "system") return el("li", m.text, "system");
  // small "name · time" line above the bubble (only the time for my own messages)
  const li = el("li", undefined, "msg" + (m.sender === me ? " mine" : ""));
  const meta = el("div", undefined, "meta");
  if (m.sender !== me) {                        // their name opens their profile
    const who = el("button", m.sender, "who");
    who.type = "button";
    who.onclick = () => showUser(m.sender);
    meta.append(who, " · ");                    // a plain string becomes a text node: safe
  }
  meta.append(el("time", timeText(m.time)));
  if (m.edited && !m.deleted) meta.append(" · edited");
  if (m.deleted) {                              // deleted for everyone: only a note stays
    li.append(meta, el("div", "🚫 This message was deleted", "bubble deleted"));
    if (m.id) li.dataset.id = m.id;
    return li;
  }
  li.append(meta, m.file ? fileBubble(m) : el("div", m.text, "bubble"));
  if (m.id) {
    li.dataset.id = m.id;
    meta.append(messageActions(m, li));   // the ☺ / 📌 buttons sit on the name · time line
    li.append(reactionChips(m));
  }
  return li;
}

// "👍 2" buttons under a message; mine are highlighted; click = add / take back my reaction
function reactionChips(m) {
  const box = el("div", undefined, "reactions");
  for (const [emoji, names] of Object.entries(m.reactions || {})) {
    const b = el("button", `${emoji} ${names.length}`, "chip" + (names.includes(me) ? " mine-react" : ""));
    b.type = "button";
    b.title = names.join(", ");
    b.setAttribute("aria-label", `${emoji} by ${names.join(", ")}`);
    b.onclick = () => send({ type: "react", id: m.id, emoji });
    box.append(b);
  }
  return box;
}

// small toolbar: ☺ opens the six reactions; in a group also 📌 pin
function messageActions(m, li) {
  const bar = el("div", undefined, "actions");
  const open = el("button", "☺", "act");
  open.type = "button";
  open.setAttribute("aria-label", "React");
  open.onclick = () => li.classList.toggle("picking");
  bar.append(open);
  const picker = el("div", undefined, "picker");
  for (const emoji of REACTIONS) {
    const b = el("button", emoji);
    b.type = "button";
    b.setAttribute("aria-label", `React ${emoji}`);
    b.onclick = () => { li.classList.remove("picking"); send({ type: "react", id: m.id, emoji }); };
    picker.append(b);
  }
  bar.append(picker);
  if (m.sender === me && !m.file) {             // edit: only my own text messages
    const ed = el("button", "✏️", "act");
    ed.type = "button";
    ed.setAttribute("aria-label", "Edit message");
    ed.onclick = () => startEdit(m);
    bar.append(ed);
  }
  const del = el("button", "🗑", "act");
  del.type = "button";
  del.setAttribute("aria-label", "Delete message");
  del.onclick = () => li.classList.toggle("deleting");
  bar.append(del);
  const menu = el("div", undefined, "delmenu");
  const forMe = el("button", "Delete for me");
  forMe.type = "button";
  forMe.onclick = () => send({ type: "delete", id: m.id, everyone: false });
  menu.append(forMe);
  if (m.sender === me) {
    const forAll = el("button", "Delete for everyone");
    forAll.type = "button";
    forAll.onclick = () => send({ type: "delete", id: m.id, everyone: true });
    menu.append(forAll);
  }
  bar.append(menu);
  const p = el("button", "📌", "act");      // any chat: Everyone, private or group
  p.type = "button";
  p.setAttribute("aria-label", "Pin this message");
  p.onclick = () => send({ type: "pin", chat: keyOf(m), id: m.id });
  bar.append(p);
  return bar;
}

// the bar under the chat header showing the group's pinned message
function renderPin() {
  const p = current ? pins[current] : null;
  $("pin-bar").hidden = !p;
  if (p) $("pin-jump").textContent = `📌 ${p.sender}: ${p.file ? "📎 " : ""}${p.text}`;
}

function sizeText(n) {
  return n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// A shared file: images show a preview, other files a download link.
// The link carries my session token, because the server only gives files to people allowed to see them.
function fileBubble(m) {
  const url = `/files/${encodeURIComponent(m.file.id)}?token=${encodeURIComponent(sessionStorage.getItem("token") || "")}`;
  if (m.file.audio) {                 // a voice message: play it right here
    const box = el("div", undefined, "bubble file voice");
    const audio = el("audio");
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = url;
    box.append(audio, el("span", `🎤 ${m.text} · ${sizeText(m.file.size)}`, "file-name"));
    return box;
  }
  const a = el("a", undefined, "bubble file");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener";
  if (m.file.image) {
    const img = el("img");
    img.src = url;
    img.alt = m.text;                 // the file name, set as a property: safe
    img.loading = "lazy";
    a.append(img);
  } else {
    a.download = m.text;
    a.append(el("span", "📎", "file-icon"));
  }
  a.append(el("span", `${m.text} · ${sizeText(m.file.size)}`, "file-name"));
  return a;
}

// Rebuild the message list of the open chat (with date separators and the search filter).
function renderMessages() {
  if (!current) return $("messages").replaceChildren();
  const q = $("search").value.trim().toLowerCase();
  const list = conv(current).messages.filter((m) => !blocked.has(m.sender)).filter((m) =>
    !q || m.text.toLowerCase().includes(q) || (m.sender || "").toLowerCase().includes(q));
  const items = [];
  list.forEach((m, i) => {
    if (i === 0 || !sameDay(list[i - 1].time, m.time)) items.push(el("li", dayText(m.time), "day"));
    items.push(messageNode(m));
  });
  if (!items.length) items.push(el("li", q ? "No messages found" : "No messages yet. Say hi!", "empty"));
  $("messages").replaceChildren(...items);
  $("messages").scrollTop = $("messages").scrollHeight;
}

// Add one message to the open chat without rebuilding everything.
function showNew(m, prev) {
  if ($("search").value.trim()) return renderMessages();   // searching: rebuild the filtered list
  const box = $("messages");
  // only jump to the bottom if the user is already there (do not yank them away from old messages)
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  box.querySelector(".empty")?.remove();
  if (!prev || !sameDay(prev.time, m.time)) box.append(el("li", dayText(m.time), "day"));
  box.append(messageNode(m));
  if (atBottom || m.sender === me) box.scrollTop = box.scrollHeight;
}

function addMessage(key, m) {
  const c = conv(key);
  if (m.id) {
    if (c.ids.has(m.id)) return;             // already here (e.g. it also came in the history)
    c.ids.add(m.id);
  }
  c.messages.push(m);
  if (c.messages.length > MAX_KEEP) c.messages.shift();
  if (m.sender) stopTyping(key, m.sender);   // they sent it, so they stopped typing
  if (key === current) {
    showNew(m, c.messages.at(-2));
    if (m.id) markRead(key);
  } else if (m.kind !== "system") {
    c.unread++;
    if (m.id && reads[key] === undefined) {  // first message of a chat new to this browser
      reads[key] = m.id - 1;
      saveReads();
    }
  }
  renderChats();
}

// ---------- typing indicator ----------

function startTyping(key, name) {
  const t = (typing[key] ??= {});
  clearTimeout(t[name]);
  t[name] = setTimeout(() => stopTyping(key, name), TYPING_SHOW);
  renderTyping();
  renderChats();
}

function stopTyping(key, name) {
  const t = typing[key];
  if (!t || !(name in t)) return;
  clearTimeout(t[name]);
  delete t[name];
  renderTyping();
  renderChats();
}

function renderTyping() {
  const n = Object.keys(typing[current] || {});
  $("typing").textContent = n.length === 0 ? "" : n.length === 1 ? `${n[0]} is typing…`
    : n.length === 2 ? `${n[0]} and ${n[1]} are typing…` : "Several people are typing…";
}

// ---------- column 1: chats and groups ----------

// Everyone, my groups, then people: everyone online plus anyone I already have a chat with.
// inbox tabs: which chats the list shows (the chat open now stays visible, so it does not vanish on click)
let chatFilter = "all";
const FILTERS = {
  all: () => true,
  unread: (k) => convs[k]?.unread > 0 || k === current,
  groups: (k) => k[0] === "#",
  archived: () => true,
};
// archived chats show only in the Archived tab, every other chat only in the other tabs
const inTab = (f, k) => (f === "archived") === archived.includes(k) && FILTERS[f](k);

function chatKeys() {
  const mine = Object.keys(groups).filter((g) => groups[g].includes(me)).map((g) => "#" + g);
  const people = new Set(users.filter((u) => u !== me).map((u) => "@" + u));
  Object.keys(convs).filter((k) => k[0] === "@").forEach((k) => people.add(k));
  const all = ["public", ...mine, ...[...people].sort()];
  // chats I pinned come first (newest pin on top), then the rest in the usual order
  return [...topChats.filter((k) => all.includes(k)), ...all.filter((k) => !topChats.includes(k))];
}

// "online", "last seen 5 min ago" or "offline"
function presence(name) {
  if (isOnline(name)) return "online";
  const t = seen[name];
  if (!t) return "offline";
  const s = Date.now() / 1000 - t;
  if (s < 60) return "last seen just now";
  if (s < 3600) return `last seen ${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `last seen ${Math.floor(s / 3600)} h ago`;
  return `last seen ${dayText(t)} ${timeText(t)}`;
}

// Messages matching q in the chats of the selected tab; click one to open it there.
function searchHits(q) {
  const hits = [];
  for (const [key, c] of Object.entries(convs)) {
    if (!inTab(chatFilter, key)) continue;
    for (const m of c.messages) {
      if (m.id && !m.deleted && !blocked.has(m.sender) && m.text.toLowerCase().includes(q)) hits.push([key, m]);
    }
  }
  hits.sort((a, b) => b[1].time - a[1].time);
  return hits.slice(0, 50).map(([key, m]) => {
    const btn = el("button", undefined, "chat-item");
    btn.type = "button";
    btn.append(avatar(chatName(key), null));
    const text = el("span", undefined, "chat-text");
    text.append(el("span", chatName(key), "chat-name"), el("span", `${m.sender}: ${m.text}`, "chat-line"));
    btn.append(text);
    btn.onclick = () => {
      $("global-search").value = "";
      openChat(key);
      flashMessage(m.id);
    };
    const li = el("li");
    li.append(btn);
    return li;
  });
}

function flashMessage(id) {
  const node = document.querySelector(`#messages li[data-id="${id}"]`);
  if (!node) return false;
  node.scrollIntoView({ behavior: "smooth", block: "center" });
  node.classList.add("flash");
  setTimeout(() => node.classList.remove("flash"), 1200);
  return true;
}

function renderChats() {
  const q = $("global-search").value.trim().toLowerCase();
  const all = chatKeys();
  $("chat-count").textContent = all.length;
  const isUnread = (k) => convs[k]?.unread > 0;
  for (const b of $("chat-filter").children) {   // the count on each tab, e.g. "Unread 2"
    const f = b.dataset.filter;
    const n = all.filter((k) => inTab(f, k) && (f !== "unread" || isUnread(k))).length;   // the open chat is not counted as unread
    b.replaceChildren(f[0].toUpperCase() + f.slice(1), el("span", String(n), "n"));
  }
  // searching: chats whose name matches, then matching messages below them
  const keys = all.filter((k) => inTab(chatFilter, k)).filter((k) => !q || chatName(k).toLowerCase().includes(q));
  const hits = q ? searchHits(q) : [];
  if (q && !keys.length && !hits.length) return $("chats").replaceChildren(el("li", "No chats or messages found", "empty"));
  if (!keys.length && !q) {
    return $("chats").replaceChildren(el("li", chatFilter === "groups" ? "No groups yet: create one below" : `No ${chatFilter} chats`, "empty"));
  }
  $("chats").replaceChildren(...keys.map((key) => {
    const c = convs[key];
    const name = chatName(key);
    const btn = el("button", undefined, "chat-item");
    btn.type = "button";
    if (key === current) btn.setAttribute("aria-current", "true");
    btn.append(avatar(name, null, key[0] === "@" ? isOnline(name) : undefined));

    const text = el("span", undefined, "chat-text");
    const last = c?.messages.filter((m) => m.kind !== "system" && !blocked.has(m.sender)).at(-1);
    const lastText = last?.deleted ? "🚫 deleted" : `${last?.file ? (last.file.audio ? "🎤 " : "📎 ") : ""}${last?.text}`;
    let line = last ? `${last.sender === me ? "You" : last.sender}: ${lastText}` : "";
    if (!last && key[0] === "@") line = presence(name);
    if (key[0] === "@" && blocked.has(name)) line = "blocked";
    const isTyping = Object.keys(typing[key] || {}).length > 0;
    text.append(el("span", name, "chat-name"), el("span", isTyping ? "typing…" : line, "chat-line" + (isTyping ? " typing" : "")));
    btn.append(text);

    if (topChats.includes(key)) {             // pinned to the top of the list
      const mark = el("span", "📌", "top-pin");
      mark.append(el("span", " pinned", "hidden-label"));
      btn.append(mark);
    }
    const asking = key[0] === "#" ? (joinReq.pending[key.slice(1)] || []).length : 0;
    if (asking) {                               // I am the admin: people wait for my answer
      const req = el("span", `+${asking}`, "badge req");
      req.append(el("span", " asking to join", "hidden-label"));
      btn.append(req);
    }
    if (c?.unread) {
      const badge = el("span", String(c.unread), "badge");
      badge.append(el("span", " unread", "hidden-label"));   // screen readers hear "3 unread"
      btn.append(badge);
    }
    btn.onclick = () => {
      $("global-search").value = "";
      openChat(key);
    };
    const li = el("li");
    li.append(btn);
    return li;
  }), ...hits);

  const others = Object.entries(groups).filter(([, members]) => !members.includes(me));
  $("other-title").hidden = others.length === 0;
  $("other-groups").replaceChildren(...others.map(([g, members]) => {
    const li = el("li");
    const asked = joinReq.mine.includes(g);
    const join = el("button", asked ? "Requested" : "Ask to join", "secondary");
    join.type = "button";
    join.disabled = asked;                      // waiting for the admin's answer
    join.onclick = () => send({ type: "group_join", group: g });
    li.append(avatar("#" + g, "small"), el("span", `#${g} (${members.length})`, "chat-name chat-text"), join);
    return li;
  }));
}

// ---------- column 2 header, column 3: info ----------

function renderHead() {
  if (!current) return;
  const name = chatName(current);
  $("room-title").textContent = name;
  $("room-avatar").replaceChildren(avatar(name, null, current[0] === "@" ? isOnline(name) : undefined));
  let sub = `${users.length} online`;
  if (current[0] === "#") {
    const inCall = (groupCalls[current.slice(1)] || []).length;
    sub = `${(groups[current.slice(1)] || []).length} members` + (inCall ? ` · 🔊 ${inCall} in call` : "");
  }
  if (current[0] === "@") sub = presence(name);
  $("room-sub").textContent = sub;
  $("call-btn").hidden = current === "public";   // calls: a person or a group
  $("call-btn").title = current[0] === "#" ? ((groupCalls[current.slice(1)] || []).length ? "Join the group call" : "Start a group call") : "Voice call";
  $("call-btn").setAttribute("aria-label", $("call-btn").title);
}

// One person in the info column: green/grey dot; tap to see their profile.
function memberRow(name) {
  const online = isOnline(name);
  const row = el(name === me ? "div" : "button", undefined, "chat-item");
  row.append(avatar(name, "small", online));
  const text = el("span", undefined, "chat-text");
  const state = presence(name) + (blocked.has(name) ? " · blocked" : "");
  text.append(el("span", name === me ? `${name} (you)` : name, "chat-name"), el("span", state, "chat-line"));
  row.append(text);
  if (name !== me) {
    row.type = "button";
    row.onclick = () => showUser(name);
  }
  const li = el("li");
  li.append(row);
  return li;
}

function renderInfo() {
  const head = el("div", undefined, "center");
  const parts = [head];
  const list = el("ul");
  if (!current) {
    return $("info").replaceChildren(el("p", "Open a chat to see its members and info.", "admin-note"));
  }
  if (current === "public") {
    const offline = everyone.filter((u) => !isOnline(u));
    head.append(avatar("Everyone", "big"), el("h2", "Everyone"),
      el("p", `Public chat · ${users.length} online · ${offline.length} offline`));
    list.append(...users.map(memberRow));
    const offList = el("ul");
    offList.append(...offline.map(memberRow));
    parts.push(el("h3", `Online · ${users.length}`), list, el("h3", `Offline · ${offline.length}`), offList);
  } else if (current[0] === "#") {
    const g = current.slice(1);
    const members = groups[g] || [];
    head.append(avatar(current, "big"), el("h2", current),
      el("p", `${members.length} members · ${members.filter(isOnline).length} online`));
    const admin = admins[g];
    const iAmAdmin = admin === me;
    list.append(...members.map((n) => {
      const li = memberRow(n);
      if (n === admin) li.querySelector(".chat-line").append(" · admin");
      if (iAmAdmin && n !== me) {               // the admin can remove anyone else
        const kick = el("button", "Remove", "kick");
        kick.type = "button";
        kick.setAttribute("aria-label", `Remove ${n} from ${current}`);
        kick.onclick = () => {
          if (confirm(`Remove ${n} from #${g}?`)) send({ type: "group_kick", group: g, name: n });
        };
        li.classList.add("member-li");
        li.append(kick);
      }
      return li;
    }));
    const leave = el("button", "Leave group", "secondary");
    leave.type = "button";
    leave.onclick = () => send({ type: "group_leave", group: g });
    // add someone: type a name (the list suggests registered users who are not members yet)
    const form = el("form", undefined, "add-member");
    const input = el("input");
    input.placeholder = "Name";
    input.maxLength = 20;
    input.required = true;
    input.autocomplete = "off";
    input.setAttribute("list", "add-options");
    input.setAttribute("aria-label", "Name of the person to add");
    const options = el("datalist");
    options.id = "add-options";
    options.append(...everyone.filter((u) => !members.includes(u)).map((u) => {
      const o = el("option");
      o.value = u;
      return o;
    }));
    form.append(input, options, el("button", "Add"));
    form.onsubmit = (e) => {
      e.preventDefault();
      if (send({ type: "group_add", group: g, name: input.value.trim() })) input.value = "";
    };
    parts.push(el("h3", "Members"), list);
    const waiting = iAmAdmin ? joinReq.pending[g] || [] : [];
    if (waiting.length) {                       // join requests: approve or decline each
      const reqList = el("ul");
      reqList.append(...waiting.map((n) => {
        const li = memberRow(n);
        li.classList.add("member-li", "req-li");
        const ok = el("button", "Approve", "approve");
        ok.type = "button";
        ok.setAttribute("aria-label", `Let ${n} join`);
        ok.onclick = () => send({ type: "group_approve", group: g, name: n });
        const no = el("button", "Decline", "kick");
        no.type = "button";
        no.setAttribute("aria-label", `Decline ${n}`);
        no.onclick = () => send({ type: "group_decline", group: g, name: n });
        li.append(ok, no);
        return li;
      }));
      parts.push(el("h3", `Join requests · ${waiting.length}`), reqList);
    }
    if (iAmAdmin) parts.push(form);
    else parts.push(el("p", `Only the admin (${admin || "nobody"}) can add or remove people.`, "admin-note"));
    parts.push(leave);
  } else {
    const name = current.slice(1);
    const online = isOnline(name);
    const isBlocked = blocked.has(name);
    head.append(avatar(name, "big", online), el("h2", name),
      el("p", isBlocked ? "Blocked: you don't get their messages, and you can't message each other"
        : online ? "Online" : `${presence(name)}. Your messages are kept and delivered when they log in`));
    const btn = el("button", isBlocked ? `Unblock ${name}` : `Block ${name}`, "secondary");
    btn.type = "button";
    btn.onclick = () => {
      if (isBlocked || confirm(`Block ${name}? You will not see their messages anywhere.`)) {
        send({ type: isBlocked ? "unblock" : "block", name });
      }
    };
    parts.push(btn);
  }
  parts.push(...chatButtons(current));
  $("info").replaceChildren(...parts);
}

// Pin to top, archive, delete: in the info column, and for a private chat in the person's profile.
function chatButtons(key) {
  const isTop = topChats.includes(key);
  const top = el("button", isTop ? "Unpin chat" : "📌 Pin chat to top", "secondary");
  top.type = "button";
  top.onclick = () => {
    topChats = isTop ? topChats.filter((k) => k !== key) : [key, ...topChats];
    localStorage.setItem("top:" + me, JSON.stringify(topChats));
    renderSides();
  };
  const isArchived = archived.includes(key);
  const arch = el("button", isArchived ? "Unarchive chat" : "🗄 Archive chat", "secondary");
  arch.type = "button";
  arch.onclick = () => send({ type: isArchived ? "unarchive" : "archive", chat: key });   // the server answers "archived"
  const clr = el("button", "Delete chat (for me)", "secondary");
  clr.type = "button";
  clr.onclick = () => {
    if (confirm("Delete all messages of this chat for you? The others keep theirs.")) send({ type: "clear", chat: key });
  };
  return [top, arch, clr];
}

const renderSides = () => {
  renderHead();
  renderChats();
  renderInfo();
  if ($("user-dialog").open) renderUser();   // presence, groups or block changed
};

// ---------- someone's profile ----------
let shownUser = null;

function showUser(name) {
  if (name === me) return $("profile-btn").click();   // my own: the profile window with picture and password
  shownUser = name;
  renderUser();
  if (!$("user-dialog").open) $("user-dialog").showModal();
}

function renderUser() {
  const name = shownUser;
  const isBlocked = blocked.has(name);
  $("user-avatar").replaceChildren(avatar(name, "big", isOnline(name)));
  $("user-name").textContent = name;
  $("user-presence").textContent = isBlocked ? "Blocked" : presence(name);
  const common = Object.keys(groups).filter((g) => groups[g].includes(me) && groups[g].includes(name));
  $("user-groups").textContent = common.length ? `Groups in common: ${common.map((g) => "#" + g).join(", ")}` : "No groups in common";
  $("user-block").textContent = isBlocked ? "Unblock" : "Block";
  $("user-call").disabled = isBlocked;
  $("user-chat").replaceChildren(...chatButtons("@" + name));
}

$("user-message").onclick = () => { $("user-dialog").close(); openChat("@" + shownUser); };
$("user-call").onclick = () => { $("user-dialog").close(); startCall(shownUser); };
$("user-block").onclick = () => {
  const name = shownUser;
  const isBlocked = blocked.has(name);
  if (isBlocked || confirm(`Block ${name}? You will not see their messages anywhere.`)) {
    send({ type: isBlocked ? "unblock" : "block", name });
  }
};
$("user-close").onclick = () => $("user-dialog").close();
$("room-who").onclick = (e) => {
  e.stopPropagation();                       // a click in the room closes the drawers
  if (current[0] === "@") showUser(current.slice(1));
  else setDrawer("info", true);              // narrow screens: the group / Everyone info drawer
};

function openChat(key) {
  current = key;
  if (editing) cancelEdit();
  if (key) {
    sessionStorage.setItem("chat", key);   // a refresh reopens this chat
    conv(key).unread = 0;
    markRead(key);
  } else {
    sessionStorage.removeItem("chat");
  }
  $("room").classList.toggle("no-chat", !key);
  $("chat").classList.toggle("private", key[0] === "@");   // private chat: no info column, wider chat list
  $("search").value = "";
  renderMessages();
  renderSides();
  renderTyping();
  renderPin();
  setDrawer("side", false);
  setDrawer("info", false);
  if (key && !matchMedia("(pointer: coarse)").matches) $("text").focus();   // phones: no keyboard pop-up
}

// ---------- server messages ----------

function resetToLogin(text) {
  sessionStorage.removeItem("token");
  sessionStorage.removeItem("chat");
  me = null;
  blocked = new Set();
  pins = {};
  topChats = [];
  archived = [];
  joinReq = { pending: {}, mine: [] };
  convs = {};
  typing = {};
  current = "";
  $("chat").hidden = true;
  $("welcome").hidden = true;
  $("auth").hidden = false;
  showAuth("login-form");
  $("logout").hidden = true;
  $("profile-btn").hidden = true;
  if ($("profile-dialog").open) $("profile-dialog").close();
  if ($("user-dialog").open) $("user-dialog").close();
  endUpload();                              // stop sending a file that was still uploading
  stopVoice(false);                         // and drop a recording in progress
  endCall(false);                           // and end a voice call
  leaveGroupCall(false);
  groupCalls = {};
  invite = null;
  setStatus("connected", "connected");
  if (text) showError(text);
}

// Stored messages from the server (after login, a reconnect, or joining a group).
// Adds the ones not on screen yet; those newer than what I had seen count as unread.
function mergeHistory(list, lastSeen) {
  for (const m of list) {
    const key = keyOf(m);
    const c = conv(key);
    if (c.ids.has(m.id)) continue;
    c.ids.add(m.id);
    c.messages.push(m);
    if (reads[key] === undefined) reads[key] = lastSeen;   // a chat new to this browser: the server's guess
    if (m.id > reads[key] && m.sender !== me && key !== current) c.unread++;
  }
  saveReads();
  if (current) markRead(current);
  for (const c of Object.values(convs)) {
    c.messages.sort((a, b) => a.time - b.time);   // history can land between live messages
    c.messages.splice(0, c.messages.length - MAX_KEEP);   // keep the newest MAX_KEEP
  }
  renderMessages();
  renderSides();
}

function onMessage(event) {
  const msg = JSON.parse(event.data);
  const now = Date.now() / 1000;
  if (msg.type === "welcome") {
    const again = me === msg.name;          // reconnected: keep the chats already on screen
    me = msg.name;
    try {
      reads = JSON.parse(localStorage.getItem("read:" + me)) || {};
      topChats = JSON.parse(localStorage.getItem("top:" + me)) || [];
    } catch {
      reads = {};                            // damaged storage: start fresh
      topChats = [];
    }
    sessionStorage.setItem("token", msg.token);   // per tab; gone when the tab is closed
    setStatus("connected", `connected as ${me}`);
    $("auth").hidden = true;
    for (const f of ["login-form", "signup-form"]) $(f).reset();   // do not keep passwords in the page
    // the welcome page only right after Log in / Register (not after a refresh or a reconnect)
    const greet = freshLogin && !again;
    freshLogin = false;
    $("chat").hidden = greet;
    $("welcome").hidden = !greet;
    $("logout").hidden = false;
    $("profile-btn").hidden = false;
    if (again && current) addMessage(current, { kind: "system", text: "Reconnected.", time: now });
    // a refresh reopens the chat that was open; after a login no chat is open until the user picks one
    openChat(again ? current : sessionStorage.getItem("chat") || "");
    if (greet) {
      $("welcome-title").textContent = `Welcome, ${me}!`;
      $("welcome-link").textContent = location.protocol === "https:"
        ? "🔒 Encrypted connection (WSS over TCP)" : "Connected over WebSocket (TCP)";
      $("welcome-go").focus();
    }
  } else if (msg.type === "chat" || msg.type === "private" || msg.type === "group_msg") {
    addMessage(keyOf(msg), msg);
  } else if (msg.type === "history") {
    mergeHistory(msg.messages, msg.last_seen);
  } else if (msg.type === "system") {
    addMessage("public", { kind: "system", text: msg.text, time: now });
  } else if (msg.type === "typing") {
    if (msg.sender !== me && typeof msg.chat === "string") startTyping(msg.chat, msg.sender);
  } else if (msg.type === "reactions") {
    updateMessage(msg.id, (m) => { m.reactions = msg.reactions; });
  } else if (msg.type === "edited") {
    updateMessage(msg.id, (m) => { m.text = msg.text; m.edited = true; });
  } else if (msg.type === "deleted") {
    updateMessage(msg.id, (m) => { m.deleted = true; m.text = ""; delete m.file; delete m.reactions; });
  } else if (msg.type === "hidden") {          // deleted for me (the ids stay known, so history won't re-add them)
    const ids = new Set(msg.ids);
    for (const c of Object.values(convs)) c.messages = c.messages.filter((m) => !ids.has(m.id));
    renderMessages();
    renderSides();
  } else if (msg.type === "cleared") {
    const c = conv(msg.chat);
    c.messages = [];
    c.unread = 0;
    renderMessages();
    renderSides();
  } else if (msg.type === "pinned") {
    pins[msg.chat] = msg.message;
    renderPin();
  } else if (msg.type === "requests") {
    joinReq = msg;
    renderSides();
  } else if (msg.type === "archived") {
    archived = msg.chats;
    renderSides();
  } else if (msg.type === "blocked") {
    blocked = new Set(msg.names);
    renderMessages();
    renderSides();
  } else if (msg.type === "users") {
    users = msg.users;
    seen = msg.seen || {};
    avatars = msg.avatars || {};
    if ($("profile-dialog").open) renderProfile();
    everyone = Array.isArray(msg.everyone) ? msg.everyone : users;   // an older server sends only "users"
    renderSides();
  } else if (msg.type === "groups") {
    groups = msg.groups;
    admins = msg.admins || {};
    // I left (or lost) the open group: go back to the public chat
    if (current[0] === "#" && !(groups[current.slice(1)] || []).includes(me)) openChat("");
    else renderSides();
  } else if (msg.type === "logged_out") {
    resetToLogin(msg.text);
  } else if (msg.type === "call") {
    onCall(msg);
  } else if (msg.type === "group_call") {
    onGroupCall(msg);
  } else if (msg.type === "upload_ready") {
    sendFile();
  } else if (msg.type === "password_changed") {
    $("old-pass").value = "";
    $("new-pass").value = "";
    $("profile-note").textContent = "Password changed. Other devices have to log in again.";
  } else if (msg.type === "error") {
    if ($("profile-dialog").open) return ($("profile-note").textContent = msg.text);   // the toast would be behind it
    endUpload();                  // the server refused the file (or something else failed): stop sending
    if (!me) {                    // not logged in (e.g. a resume the server refused): always offer the login form
      sessionStorage.removeItem("token");
      $("auth").hidden = false;
    }
    showError(msg.text);
  }
}

// ---------- colour theme (green / pink), remembered in this browser ----------

function setTheme(name) {
  document.documentElement.dataset.theme = name;          // CSS: [data-theme="pink"] swaps the colours
  try { localStorage.setItem("theme", name); } catch {}   // storage can be blocked in private mode
  document.querySelectorAll("#theme-switch button")
    .forEach((b) => b.setAttribute("aria-pressed", b.dataset.theme === name));
  document.dispatchEvent(new CustomEvent("themechange", { detail: name }));   // bg3d.js recolours the 3D scene
  if (me) renderSides();                                    // avatar colours follow the theme
}
document.querySelectorAll("#theme-switch button").forEach((b) => { b.onclick = () => setTheme(b.dataset.theme); });
setTheme(document.documentElement.dataset.theme);

// ---------- buttons and forms ----------

// Drawers are used on narrow screens only (CSS); on wide screens the columns are always visible.
function setDrawer(id, open) {
  $(id).classList.toggle("open", open);
  $(id === "side" ? "menu" : "info-btn").setAttribute("aria-expanded", open);
}
$("menu").onclick = (e) => { e.stopPropagation(); setDrawer("side", !$("side").classList.contains("open")); };
$("info-btn").onclick = (e) => {
  e.stopPropagation();
  if (current[0] === "@") return showUser(current.slice(1));   // private chat: their profile instead of a column
  setDrawer("info", !$("info").classList.contains("open"));
};
$("no-chat-open").onclick = (e) => { e.stopPropagation(); setDrawer("side", true); };
$("room").onclick = () => { setDrawer("side", false); setDrawer("info", false); };   // tap the chat to close

function setEmoji(open) {
  $("emoji-panel").hidden = !open;
  $("emoji-btn").setAttribute("aria-expanded", open);
}
$("emoji-panel").append(...EMOJIS.map((em) => {
  const b = el("button", em);
  b.type = "button";
  b.setAttribute("aria-label", `Insert ${em}`);
  b.onclick = () => {
    const t = $("text");
    if (t.value.length + em.length > t.maxLength) return;
    const start = t.selectionStart ?? t.value.length;
    const end = t.selectionEnd ?? t.value.length;
    t.value = t.value.slice(0, start) + em + t.value.slice(end);   // insert at the cursor
    t.selectionStart = t.selectionEnd = start + em.length;
    if (!matchMedia("(pointer: coarse)").matches) t.focus();      // on phones, keep the keyboard closed
  };
  return b;
}));
$("emoji-btn").onclick = () => setEmoji($("emoji-panel").hidden);
document.addEventListener("click", (e) => {      // click anywhere else closes the emoji panel
  if (!$("emoji-panel").hidden && !e.target.closest("#emoji-panel, #emoji-btn")) setEmoji(false);
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  setEmoji(false);
  setDrawer("side", false);
  setDrawer("info", false);
});

$("search").oninput = renderMessages;

$("text").oninput = () => {
  const now = Date.now();
  if ($("text").value.trim() && now - lastTypingSent > TYPING_SEND_GAP) {
    lastTypingSent = now;
    send({ type: "typing", to: current });
  }
};

let freshLogin = false;                   // true between pressing Log in/Register and the server's "welcome"
$("welcome-go").onclick = () => {
  $("welcome").hidden = true;
  $("chat").hidden = false;
  if (!matchMedia("(pointer: coarse)").matches) $("text").focus();   // phones: no keyboard pop-up
};

// Log in and Sign up are two forms; one is shown at a time. The server checks every field again.
function showAuth(id, focus = false) {
  $("login-form").hidden = id !== "login-form";
  $("signup-form").hidden = id !== "signup-form";
  if (focus) $(id).querySelector("input").focus();
}
for (const b of document.querySelectorAll("[data-show]")) b.onclick = () => showAuth(b.dataset.show, true);

$("login-form").onsubmit = (e) => {
  e.preventDefault();
  freshLogin = true;
  if (!send({ type: "login", email: $("login-email").value, password: $("login-password").value })) {
    showError("Not connected to the server yet");
  }
};
$("signup-form").onsubmit = (e) => {
  e.preventDefault();
  if ($("signup-password").value !== $("signup-confirm").value) return showError("Passwords do not match");
  freshLogin = true;
  const msg = { type: "register", email: $("signup-email").value, nickname: $("signup-nickname").value,
                password: $("signup-password").value };
  if (!send(msg)) showError("Not connected to the server yet");
};

$("send-form").onsubmit = (e) => {
  e.preventDefault();
  const text = $("text").value;
  if (editing) {
    if (send({ type: "edit", id: editing.id, text })) cancelEdit();
    else showError("Not connected");
    return;
  }
  let msg = { type: "chat", text };
  if (current[0] === "@") msg = { type: "private", to: current.slice(1), text };
  if (current[0] === "#") msg = { type: "group_msg", group: current.slice(1), text };
  if (!send(msg)) return showError("Not connected. Your message is kept: send it again when connected.");
  $("text").value = "";
  lastTypingSent = 0;
  setEmoji(false);
};

// ---------- file sharing ----------
// 1. ask: {"type":"file_start"}  2. server answers "upload_ready"  3. send the bytes as binary frames.
// When the last byte arrives the server saves the file and sends the chat message to everyone allowed.

function showUpload(text, done) {
  $("upload-bar").hidden = false;
  $("upload-text").textContent = text;
  $("upload-progress").value = done;
}

function endUpload() {
  pendingFile = null;
  $("upload-bar").hidden = true;
  $("file-btn").disabled = false;
}

async function sendFile() {
  const job = pendingFile;
  if (!job) return;
  const data = await job.file.arrayBuffer();
  const sock = ws;
  for (let at = 0; at < data.byteLength; at += CHUNK) {
    if (pendingFile !== job || sock !== ws || sock.readyState !== WebSocket.OPEN) return;   // cancelled or disconnected
    // back-pressure: wait while more than 1 MB is still queued in the browser
    while (sock.bufferedAmount > 1024 * 1024) await new Promise((r) => setTimeout(r, 50));
    sock.send(data.slice(at, at + CHUNK));
    showUpload(`Sending ${job.file.name}`, (at + CHUNK) / data.byteLength);
  }
  if (job.avatar) $("profile-note").textContent = "Picture sent";
  if (pendingFile === job) endUpload();   // all sent; the server now posts the message
}

// ---------- profile: picture and password ----------
function renderProfile() {
  $("profile-avatar").replaceChildren(avatar(me, "big"));
  $("avatar-remove").hidden = !avatars[me];
}
$("profile-btn").onclick = () => {
  renderProfile();
  $("profile-note").textContent = "";
  $("profile-dialog").showModal();
};
$("profile-close").onclick = () => $("profile-dialog").close();
$("avatar-btn").onclick = () => $("avatar-input").click();
$("avatar-remove").onclick = () => send({ type: "avatar_remove" });
$("avatar-input").onchange = () => {
  const file = $("avatar-input").files[0];
  $("avatar-input").value = "";
  if (!file) return;
  if (pendingFile) return ($("profile-note").textContent = "Wait for your current upload to finish");
  if (file.size > 1024 * 1024) return ($("profile-note").textContent = "Profile picture: max 1 MB");
  if (!send({ type: "file_start", name: file.name, size: file.size, to: "avatar" })) return;
  pendingFile = { file, avatar: true };          // same upload path as chat files
  $("profile-note").textContent = "Uploading…";
};
$("pass-form").onsubmit = (e) => {
  e.preventDefault();
  if (!send({ type: "change_password", old: $("old-pass").value, new: $("new-pass").value })) {
    $("profile-note").textContent = "Not connected";
  }
};

function uploadFile(file, to) {
  if (pendingFile) return showError("Wait for your current upload to finish");
  if (file.size < 1 || file.size > MAX_FILE) return showError("Files: 1 byte to 5 MB");
  if (!send({ type: "file_start", name: file.name, size: file.size, to })) return showError("Not connected");
  pendingFile = { file };
  $("file-btn").disabled = true;
  showUpload(`Waiting to send ${file.name}`, 0);
}
$("chat-filter").onclick = (e) => {
  const b = e.target.closest("button[data-filter]");
  if (!b) return;
  chatFilter = b.dataset.filter;
  for (const x of $("chat-filter").children) x.setAttribute("aria-pressed", String(x === b));
  renderChats();
};

$("file-btn").onclick = () => $("file-input").click();
$("file-input").onchange = () => {
  const file = $("file-input").files[0];
  $("file-input").value = "";             // so picking the same file again still fires "change"
  if (file) uploadFile(file, current);
};

// ---------- voice messages ----------
// The browser records the microphone (MediaRecorder); the recording is then sent like any other file.
const MAX_VOICE = 120;                    // seconds (about 0.5 MB, far below the 5 MB file limit)
let rec = null;                           // the recording in progress

$("mic-btn").onclick = async () => {
  if (rec) return;
  if (pendingFile) return showError("Wait for your current upload to finish");
  // browsers only give the microphone to secure pages: https:// or localhost
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    return showError(window.isSecureContext ? "This browser cannot record audio"
      : "Voice messages need HTTPS: run make_cert.py and open https://");
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    return showError("Microphone not allowed: allow it in the browser settings");
  }
  const recorder = new MediaRecorder(stream);
  const job = { recorder, chunks: [], to: current, start: Date.now(), send: false };
  rec = job;
  recorder.ondataavailable = (e) => { if (e.data.size) job.chunks.push(e.data); };
  recorder.onstop = () => {
    stream.getTracks().forEach((t) => t.stop());      // turn the microphone off
    clearInterval(job.timer);
    if (rec === job) rec = null;
    $("rec-bar").hidden = true;
    $("mic-btn").disabled = false;
    const secs = Math.round((Date.now() - job.start) / 1000);
    if (!job.send) return;
    if (secs < 1) return showError("Too short: hold on a bit longer");
    const type = recorder.mimeType || "audio/webm";
    const ext = type.includes("mp4") ? "m4a" : type.includes("ogg") ? "ogg" : "webm";
    uploadFile(new File(job.chunks, `Voice message ${secs}s.${ext}`, { type }), job.to);
  };
  recorder.start(1000);                   // a chunk every second
  $("rec-bar").hidden = false;
  $("mic-btn").disabled = true;
  const tick = () => {
    const s = Math.floor((Date.now() - job.start) / 1000);
    $("rec-time").textContent = `Recording ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
    if (s >= MAX_VOICE) stopVoice(true);  // time limit: send what we have
  };
  tick();
  job.timer = setInterval(tick, 500);
};

function stopVoice(sendIt) {
  if (!rec || rec.recorder.state === "inactive") return;
  rec.send = sendIt;
  rec.recorder.stop();                    // "onstop" above sends it (or drops it)
}
$("rec-send").onclick = () => stopVoice(true);
$("rec-cancel").onclick = () => stopVoice(false);

// ---------- voice calls ----------
// WebRTC: the two browsers send audio straight to each other (UDP, peer to peer on the LAN).
// The chat WebSocket only carries the setup: "offer" (ring), "answer" (accepted), "hangup".
// The offer/answer carry every network address (ICE candidate) at once, so 3 messages are enough.
// shortcut: no STUN/TURN server, so calls only work inside one network (LAN); add iceServers to go beyond it
const RING_TIME = 30000;                  // unanswered calls stop after 30 s
let call = null;                          // { peer, state: "calling" | "ringing" | "live", pc, stream, offer }

function showCall(text, ringing = false) {
  $("call-bar").hidden = false;
  $("call-text").textContent = text;
  $("call-accept").hidden = !ringing;
}

async function getMic() {
  if (!navigator.mediaDevices?.getUserMedia) {
    showError(window.isSecureContext ? "This browser cannot make calls" : "Calls need HTTPS: run make_cert.py and open https://");
    return null;
  }
  try {
    return await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    showError("Microphone not allowed: allow it in the browser settings");
    return null;
  }
}

// A connection to one other person: sends my microphone, plays their audio.
function newPeer(stream, onState) {
  const pc = new RTCPeerConnection();
  stream.getTracks().forEach((t) => pc.addTrack(t, stream));
  pc.ontrack = (e) => {                   // one audio player per person (a group call has several)
    pc.audio = new Audio();
    pc.audio.srcObject = e.streams[0];
    pc.audio.play().catch(() => {});
  };
  pc.onconnectionstatechange = () => onState(pc.connectionState);
  return pc;
}

function closePeer(pc) {
  pc.close();
  if (pc.audio) pc.audio.srcObject = null;
}

// The offer (no remoteOffer) or the answer to it, with every local address; resolves with the SDP.
async function describe(pc, remoteOffer) {
  if (remoteOffer) await pc.setRemoteDescription({ type: "offer", sdp: remoteOffer });
  await pc.setLocalDescription(remoteOffer ? await pc.createAnswer() : await pc.createOffer());
  // wait for every local address (on a LAN this takes well under a second); give up waiting after 3 s
  await new Promise((done) => {
    if (pc.iceGatheringState === "complete") return done();
    pc.onicegatheringstatechange = () => { if (pc.iceGatheringState === "complete") done(); };
    setTimeout(done, 3000);
  });
  return pc.localDescription.sdp;
}

function connectPeer(job, remoteOffer) {
  job.pc = newPeer(job.stream, (state) => {
    if (call !== job) return;
    if (state === "connected") liveCall(job);
    if (state === "failed") { endCall(true); showError("Call lost"); }
  });
  return describe(job.pc, remoteOffer);
}

function liveCall(job) {
  if (job.state === "live") return;
  job.state = "live";
  clearTimeout(job.ringTimer);
  const start = Date.now();
  const tick = () => {
    const s = Math.floor((Date.now() - start) / 1000);
    showCall(`📞 ${job.peer} · ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`);
  };
  tick();
  job.timer = setInterval(tick, 1000);
}

async function startCall(peer) {
  if (call || gcall) return showError("You are already in a call");
  invite = null;
  const job = { peer, state: "calling" };
  call = job;
  showCall(`Calling ${peer}…`);
  job.stream = await getMic();
  if (call !== job) return job.stream?.getTracks().forEach((t) => t.stop());   // hung up meanwhile
  if (!job.stream) return endCall(false);
  const sdp = await connectPeer(job);
  if (call !== job) return;
  if (!send({ type: "call", what: "offer", to: peer, sdp })) return endCall(false), showError("Not connected");
  job.ringTimer = setTimeout(() => { if (call === job) { endCall(true); showError(`${peer} did not answer`); } }, RING_TIME);
}

async function acceptCall() {
  const job = call;
  if (!job || job.state !== "ringing") return;
  job.state = "connecting";
  clearTimeout(job.ringTimer);
  showCall(`Connecting to ${job.peer}…`);
  job.stream = await getMic();
  if (call !== job) return job.stream?.getTracks().forEach((t) => t.stop());
  if (!job.stream) return endCall(true);
  const sdp = await connectPeer(job, job.offer);
  if (call === job) send({ type: "call", what: "answer", to: job.peer, sdp });
}

// tell: also tell the other person (they hang up too)
function endCall(tell) {
  const job = call;
  if (!job) return;
  call = null;
  if (tell) send({ type: "call", what: "hangup", to: job.peer });
  clearTimeout(job.ringTimer);
  clearInterval(job.timer);
  if (job.pc) closePeer(job.pc);
  job.stream?.getTracks().forEach((t) => t.stop());   // microphone off
  $("call-bar").hidden = true;
}

function onCall(msg) {
  if (msg.group) return onGroupSignal(msg);
  const fromPeer = call && call.peer.toLowerCase() === String(msg.sender).toLowerCase();
  if (msg.what === "offer") {
    if (call || gcall) return send({ type: "call", what: "hangup", to: msg.sender });   // busy
    if (blocked.has(msg.sender) || typeof msg.sdp !== "string") return;
    invite = null;
    call = { peer: msg.sender, state: "ringing", offer: msg.sdp };
    const job = call;
    job.ringTimer = setTimeout(() => { if (call === job) endCall(true); }, RING_TIME);
    showCall(`📞 ${msg.sender} is calling…`, true);
    navigator.vibrate?.([300, 200, 300]);
  } else if (msg.what === "answer" && fromPeer && call.state === "calling" && typeof msg.sdp === "string") {
    call.state = "connecting";
    clearTimeout(call.ringTimer);
    showCall(`Connecting to ${call.peer}…`);
    call.pc.setRemoteDescription({ type: "answer", sdp: msg.sdp }).catch(() => endCall(true));
  } else if (msg.what === "hangup" && fromPeer) {
    const was = call.state;
    endCall(false);
    showError(msg.reason || (was === "calling" ? `${msg.sender} is busy or declined` : "Call ended"));
  }
}

// ---------- group voice calls ----------
// Mesh: everyone in the call has one WebRTC connection to every other person.
// The server keeps who is in each group's call. A newcomer sends an offer to each person already
// in it (the same "call" messages, with "group" set); they answer automatically.
// shortcut: mesh sends my audio once per person, fine for ~6 people; use a media server (SFU) for bigger calls
let groupCalls = {};                      // group -> names in its call now (the server sends it)
let gcall = null;                         // my group call: { group, stream, peers: { name: RTCPeerConnection } }
let invite = null;                        // group whose call I am asked to join (Join / Hang up shown)

function showGroupCall() {
  const s = Math.floor((Date.now() - gcall.start) / 1000);
  showCall(`🔊 #${gcall.group} · ${(groupCalls[gcall.group] || []).length} in call · ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`);
}

async function joinGroupCall(group) {
  if (call || gcall) return showError("You are already in a call");
  invite = null;
  const job = { group, peers: {}, start: Date.now(), joined: false };
  gcall = job;
  showCall(`Joining #${group}…`);
  job.stream = await getMic();
  if (gcall !== job) return job.stream?.getTracks().forEach((t) => t.stop());
  if (!job.stream) return leaveGroupCall(false);
  if (!send({ type: "group_call", what: "join", group })) return leaveGroupCall(false), showError("Not connected");
  job.timer = setInterval(showGroupCall, 1000);
}

function dropPeer(name, only) {
  const pc = gcall?.peers[name];
  if (!pc || (only && pc !== only)) return;
  delete gcall.peers[name];
  closePeer(pc);
}

function leaveGroupCall(tell) {
  const job = gcall;
  if (!job) return;
  if (tell) send({ type: "group_call", what: "leave", group: job.group });
  Object.keys(job.peers).forEach((n) => dropPeer(n));
  gcall = null;
  clearInterval(job.timer);
  job.stream?.getTracks().forEach((t) => t.stop());   // microphone off
  $("call-bar").hidden = true;
}

async function callPeer(job, name, remoteOffer) {
  dropPeer(name);                         // a re-join replaces the old connection
  const pc = newPeer(job.stream, (state) => { if (state === "failed") dropPeer(name, pc); });
  job.peers[name] = pc;
  const sdp = await describe(pc, remoteOffer);
  if (job.peers[name] === pc) send({ type: "call", what: remoteOffer ? "answer" : "offer", to: name, group: job.group, sdp });
}

// who is in a group's call changed
function onGroupCall(msg) {
  const before = groupCalls[msg.group] || [];
  if (msg.members.length) groupCalls[msg.group] = msg.members;
  else delete groupCalls[msg.group];
  const job = gcall;
  if (job?.group === msg.group && msg.members.includes(me)) {
    if (!job.joined) {                    // I just joined: connect to everyone already here
      job.joined = true;
      msg.members.filter((n) => n !== me).forEach((n) => callPeer(job, n));
    }
    Object.keys(job.peers).filter((n) => !msg.members.includes(n)).forEach((n) => dropPeer(n));
    showGroupCall();
  } else if (job?.group === msg.group && job.joined) {
    leaveGroupCall(false);                // the server took me out (removed from the group)
  } else if (!before.length && msg.members.length && !call && !gcall && !blocked.has(msg.members[0])) {
    invite = msg.group;                   // a call just started (or is on when I log in): offer Join
    showCall(`📞 ${msg.members[0]} is in a call in #${msg.group}`, true);
  } else if (invite === msg.group && !msg.members.length) {
    invite = null;
    $("call-bar").hidden = true;
  }
  renderHead();
}

function onGroupSignal(msg) {
  const job = gcall;
  if (!job?.joined || job.group !== msg.group || typeof msg.sender !== "string") return;
  if (msg.what === "offer" && typeof msg.sdp === "string") {
    callPeer(job, msg.sender, msg.sdp);
  } else if (msg.what === "answer" && typeof msg.sdp === "string") {
    job.peers[msg.sender]?.setRemoteDescription({ type: "answer", sdp: msg.sdp }).catch(() => dropPeer(msg.sender));
  } else if (msg.what === "hangup") {     // offline or blocked
    dropPeer(msg.sender);
  }
}

$("call-btn").onclick = () => (current[0] === "#" ? joinGroupCall(current.slice(1)) : startCall(current.slice(1)));
$("call-accept").onclick = () => (invite ? joinGroupCall(invite) : acceptCall());
$("call-end").onclick = () => {
  if (invite) {                           // "not now" to a group call
    invite = null;
    $("call-bar").hidden = true;
  } else if (gcall) leaveGroupCall(true);
  else endCall(true);
};
addEventListener("pagehide", () => { endCall(true); leaveGroupCall(true); });   // closing the tab hangs up

// The server deletes the session and answers "logged_out"; offline, just forget the token here.
$("logout").onclick = () => {
  if (!send({ type: "logout" })) resetToLogin("Logged out");
};

$("pin-jump").onclick = () => {
  const p = pins[current];
  if (!p || !flashMessage(p.id)) showError("That message is older than the messages loaded here");
};

// Change a message wherever it is kept, and redraw only its own row (keeps the scroll position).
function updateMessage(id, change) {
  for (const c of Object.values(convs)) {
    const m = c.messages.find((x) => x.id === id);
    if (!m) continue;
    change(m);
    const node = document.querySelector(`#messages li[data-id="${id}"]`);
    if (node) node.replaceWith(messageNode(m));
  }
  renderChats();
}

// Editing: the text goes back into the message box; Send saves the new text.
function startEdit(m) {
  editing = m;
  $("text").value = m.text;
  $("edit-text").textContent = `Editing: ${m.text}`;
  $("edit-bar").hidden = false;
  $("text").focus();
}
function cancelEdit() {
  editing = null;
  $("edit-bar").hidden = true;
  $("text").value = "";
}
$("edit-cancel").onclick = cancelEdit;
$("global-search").oninput = renderChats;
$("unpin").onclick = () => send({ type: "unpin", chat: current });

$("group-form").onsubmit = (e) => {
  e.preventDefault();
  if (send({ type: "group_create", group: $("group-name").value })) $("group-name").value = "";
};

// After a reload in the same tab the token is still there: skip the login form while resuming.
$("auth").hidden = Boolean(sessionStorage.getItem("token"));
connect();
