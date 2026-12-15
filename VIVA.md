# TCPMate: Viva Preparation Notes

Covers what is built so far: **Phase 1 (public chat)**, **Phase 2 (login + database)**
and **Phase 3 (private chat + groups)**, which is in section 11 at the end.

---

## 1. One-minute summary (say this first)

> TCPMate is a chatroom that runs in the browser. The server is written in Python
> with `asyncio` and the `websockets` library. The browser opens one TCP connection to the
> server, upgrades it from HTTP to a WebSocket, and then both sides send JSON messages
> over that connection. Users register with an email and a nickname, and log in with the
> email; everyone else sees them by their nickname. Passwords are stored as salted
> scrypt hashes in SQLite. The server checks every request, limits message size and rate,
> and handles disconnects cleanly. It works across devices on the same Wi-Fi.

---

## 2. Architecture

```
 Phone / Laptop (browser)                       PC running server.py
 ┌──────────────────────┐                      ┌──────────────────────────┐
 │ index.html           │  1. HTTP GET /       │ send_static()            │
 │ style.css            │ ───────────────────► │  serves frontend files   │
 │ app.js               │ ◄─────────────────── │                          │
 │                      │                      │                          │
 │ new WebSocket(ws://) │  2. HTTP Upgrade     │ websockets handshake     │
 │                      │ ───────────────────► │  101 Switching Protocols │
 │                      │                      │                          │
 │  JSON messages       │  3. WebSocket frames │ handler(ws)  one per user│
 │  {"type":"chat",...} │ ◄══════════════════► │  clients = {ws: name}    │
 └──────────────────────┘   (same TCP conn)    │        │                 │
                                               │ database.py ──► SQLite   │
                                               │ (in worker thread)       │
                                               └──────────────────────────┘
```

**Network stack for one chat message:**

| Layer | What it is here |
|---|---|
| Application | Our JSON protocol (`type`, `text`, ...) inside WebSocket frames |
| Application | WebSocket (started by an HTTP Upgrade) |
| Transport | **TCP**, port 8765 (reliable, ordered, connection-oriented) |
| Network | IP, e.g. 192.168.1.20 (the PC's LAN address) |
| Link | Wi-Fi / Ethernet |

---

## 3. Files and what each part does

### `backend/server.py`
| Part | Job | Why |
|---|---|---|
| `HOST = "0.0.0.0"` | Listen on every network card | Other devices on the LAN can connect; `127.0.0.1` = this PC only |
| `PORT = 8765` | One port for both HTTP and WebSocket | One address to type on every device |
| `send_static()` | Normal GET → send a file; Upgrade request → return `None` so the handshake continues | Whitelist `STATIC` means `/../backend/server.py` gets **404** (no path traversal) |
| `clients = {}` | Maps each open WebSocket to its username | Used for the online list and for broadcasting |
| `clean_email()` | Email must look like `name@domain.tld`, max 254 chars | Server-side validation; never trust the client |
| `clean_name()` | Nickname: 1–20 letters, digits, `_` (group names use `clean_group()`: any 1–20 characters except `*` and `|`) | Safe to show and to use as a message address |
| `handler(ws)` | One coroutine per connection; `async for raw in ws` reads messages until the TCP connection closes | asyncio lets one thread serve many sockets |
| Rate limit (`sent` list) | Max 5 requests per 5 s per connection | Stops spam and slows password guessing |
| `register` / `login` branch | Validate → hash in a thread → check not already online → add to `clients` | `asyncio.to_thread` keeps the event loop free |
| `chat` branch | Allowed only after login; 1–500 chars | Server enforces the state machine |
| `broadcast()` | Queues the message to every client and does **not** wait | One slow phone can't block everyone |
| `finally:` | Removes the user and tells others "X left" | Runs on **every** disconnect: clean close, error or timeout |
| `serve(... max_size=4096, ping_interval=20, ping_timeout=20)` | Frames over 4 KB close the connection; ping every 20 s | Size limit + detect dead clients |

### `backend/database.py`
| Part | Job |
|---|---|
| `run(sql, args)` | Opens a connection, runs one statement, commits, closes. Safe from any thread |
| `users` table | `email TEXT PRIMARY KEY COLLATE NOCASE, nickname TEXT NOT NULL UNIQUE COLLATE NOCASE, salt BLOB, hash BLOB` |
| `hash_password()` | `hashlib.scrypt(password, salt, n=2**14, r=8, p=1)`: slow and memory-hard on purpose |
| `register(email, nickname, password)` | New 16-byte random salt from `os.urandom`; `IntegrityError` → "Email already registered" or "Nickname already taken" (SQLite names the clashing column) |
| `check_login(email, password)` | Finds the row by email, recomputes the hash, compares with `hmac.compare_digest` (constant time), returns the **nickname**. Unknown email still does a dummy hash so the timing is the same |

**Why email + nickname?** The email is private and used only to log in. The nickname is public and used everywhere else: online list, chat lines, private message targets and group members. The server never sends anyone's email to other users.
| `?` placeholders | Prevent **SQL injection**: user text is never pasted into the SQL string |

### `frontend/app.js`
| Part | Job |
|---|---|
| `new WebSocket(\`ws://${location.host}\`)` | Connects to the same host:port that served the page |
| `send(obj)` | `JSON.stringify` and send, only if the socket is OPEN |
| `ws.onmessage` | Checks `msg.type`: welcome, chat, system, users, error |
| `textContent` everywhere | User text is never parsed as HTML → no **XSS** (`<img onerror=...>` shows as plain text) |
| `e.submitter.value` | Which button was clicked: `"login"` or `"register"` |

### `frontend/index.html` / `style.css`
Login form, message list (`aria-live` for screen readers), online list, send box.
`[hidden] { display: none !important; }` is needed because `main { display: flex }` would otherwise override the `hidden` attribute.
Phase 4 layout: see section 12.

---

## 4. Message protocol

| Direction | Message |
|---|---|
| C → S | `{"type":"register","email":"a@x.com","nickname":"alice","password":"..."}` |
| C → S | `{"type":"login","email":"a@x.com","password":"..."}` |
| C → S | `{"type":"chat","text":"hello"}` |
| S → C | `{"type":"welcome","name":"alice"}` |
| S → C | `{"type":"chat","sender":"alice","text":"hello","time":1765600000.0}` |
| S → C | `{"type":"system","text":"alice joined"}` |
| S → C | `{"type":"users","users":["alice","bob"]}` |
| S → C | `{"type":"error","text":"Wrong email or password"}` |

**Server state machine per connection:**

```
 [connected, not logged in] --register/login OK--> [logged in] --TCP closes--> [removed]
   allowed: register, login                          allowed: chat
   anything else -> "Not allowed"                    anything else -> "Not allowed"
```

The `sender` field is set **by the server** from the logged-in name, so a client can't pretend to be someone else.

---

## 5. What happens, step by step

**Opening the page**
1. Browser resolves `192.168.1.20:8765` and opens TCP: **SYN → SYN-ACK → ACK**.
2. Sends `GET / HTTP/1.1`; `send_static()` returns `index.html`. Then `app.js` and `style.css` are fetched the same way.
3. `app.js` runs `new WebSocket(...)`: a new TCP connection sends
   `GET / HTTP/1.1` + `Upgrade: websocket` + `Sec-WebSocket-Key: ...`.
4. Server replies **`101 Switching Protocols`** + `Sec-WebSocket-Accept` (a hash of the key, which proves it speaks WebSocket).
5. That TCP connection now carries WebSocket frames in both directions, full duplex.

**Sending a chat message**
1. User presses Send → `{"type":"chat","text":"hi"}` → one WebSocket frame → TCP segments.
2. Server `handler` wakes up at `async for raw in ws`, checks rate, JSON, state, length.
3. `broadcast()` writes the same JSON to every logged-in socket.

**Disconnect**
- *Clean* (tab closed): browser sends a WebSocket **close frame**, then TCP **FIN**. The `async for` loop ends → `finally` runs.
- *Dirty* (Wi-Fi lost, battery dies): no FIN arrives. TCP alone can wait a very long time. Our server sends a **ping** every 20 s; no **pong** within 20 s → connection closed → `finally` runs. So it's detected in about 20–40 s.

---

## 6. Key networking concepts (be ready to define)

- **TCP vs UDP**: TCP is connection-oriented, reliable, ordered, with flow and congestion control. UDP is connectionless with no delivery guarantee. Chat needs every message in order → TCP.
- **Socket**: an endpoint = (IP, port). A TCP connection is identified by the 4-tuple (src IP, src port, dst IP, dst port). That's why many clients can all use server port 8765.
- **Port**: a 16-bit number that picks the process on a host. We use 8765 (not a well-known port, so no admin rights needed).
- **Why WebSocket, not plain HTTP?** HTTP is request/response: the server can't push. Polling wastes requests. WebSocket keeps one TCP connection open and lets the **server push** messages at any time.
- **Why not raw TCP sockets?** Browsers can't open raw TCP sockets. WebSocket is the browser's way to get a TCP-like stream. It also adds **message framing** (TCP is just a byte stream with no message boundaries).
- **Full duplex**: both sides send at any time over the same connection.
- **`0.0.0.0` vs `127.0.0.1`**: all interfaces vs loopback only.
- **Private IP ranges**: 192.168.x.x, 10.x.x.x, 172.16–31.x.x. Only reachable inside the LAN (NAT hides them from the internet).
- **Firewall**: Windows blocks incoming connections by default. Allowing Python on *Private* networks opens port 8765 to the LAN.
- **asyncio / event loop**: one thread and many coroutines. `await` gives control back while waiting for I/O. Good for many idle network connections. CPU-heavy work (scrypt) must go to a thread or it freezes everyone.
- **Keepalive (ping/pong)**: an application-level heartbeat to detect dead peers faster than TCP does.
- **Backpressure / slow consumer**: `broadcast()` doesn't wait for each client, so one slow receiver can't stall the sender loop.

---

## 7. Security points (examiners love these)

| Threat | Our defence |
|---|---|
| Fake/edited client sends bad data | Server validates type, JSON, state, name, password and length on **every** request |
| XSS (script in a message) | Frontend uses `textContent`, never `innerHTML` |
| SQL injection | `?` placeholders in every query |
| Stolen database | Only salt + scrypt hash stored, never the password |
| Rainbow tables | Unique random salt per user |
| Fast password guessing | scrypt is slow; 5 requests / 5 s rate limit |
| Email probing at login | Same error for unknown email and wrong password + dummy hash for equal timing. (Register still says "Email already registered", as most sites do; a confirmation email would hide even that) |
| Leaking emails | Emails never leave the server; other users only ever see nicknames |
| Timing attack on the hash compare | `hmac.compare_digest` |
| Huge messages (memory DoS) | `max_size=4096` frame limit + 500 char text limit |
| Spam/flood | Rate limit |
| Path traversal (`/../server.py`) | Static file whitelist |
| Impersonation in chat | Server fills in `sender` itself |
| Sniffing on Wi-Fi | Without a certificate `ws://` is **plain text** (passwords visible in Wireshark). With `make_cert.py` the server uses **HTTPS/WSS** (TLS): Wireshark only sees encrypted bytes |

---

## 8. Likely viva questions with answers

**Q1. Why does the server listen on `0.0.0.0` and not `127.0.0.1`?**
`127.0.0.1` is the loopback interface, which only accepts connections from the same machine. `0.0.0.0` binds to all interfaces, including the Wi-Fi adapter, so a phone at 192.168.1.x can connect. With `127.0.0.1` the phone would get "connection refused" or a timeout.

**Q2. How does the server notice a phone that lost Wi-Fi?**
No FIN or close frame is sent, so TCP doesn't know the peer is gone until a send fails or TCP keepalive (hours by default) triggers. Our server sends a WebSocket ping every 20 s; if no pong arrives within 20 s it closes the connection, and `finally` removes the user and broadcasts "left".

**Q3. The HTML input has `maxlength="500"`. Why check on the server too?**
The client is under the user's control. Anyone can edit the page in DevTools or write their own WebSocket client (our test script does exactly that). Only server-side checks are real security.

**Q4. Why store a salt with each password?**
Without a salt, equal passwords have equal hashes, and attackers can use precomputed tables (rainbow tables). A random per-user salt makes each hash unique, so each password has to be cracked separately.

**Q5. What happens if `check_login` runs without `asyncio.to_thread`?**
scrypt takes about 50 ms of CPU. In the event loop thread it blocks everything: no messages, pings or logins for anyone during that time. With 10 logins at once that's about 0.5 s of total freeze. `to_thread` runs it on a worker thread and the loop keeps serving.

**Q6. Can someone with Wireshark see your password?**
Yes, with `ws://` the frames are unencrypted on the network. (Client-to-server frames are XOR-masked, but the mask key is sent in the frame, so it isn't encryption.) Phase 5 adds TLS (HTTPS/WSS), which encrypts everything.

**Q7. Why WebSocket instead of HTTP polling?**
Polling sends a request every N seconds even when nothing happened (wasted bandwidth and delay up to N seconds). WebSocket keeps one open TCP connection and the server pushes instantly.

**Q8. TCP is a byte stream. How do we know where one message ends?**
WebSocket framing: each frame has a header with the payload length. The library splits the stream into whole messages for us, and each message is one JSON object.

**Q9. How do many clients connect to the same port 8765?**
Each TCP connection is identified by the 4-tuple (client IP, client port, server IP, server port). Clients use different ephemeral source ports and IPs, so every connection is unique.

**Q10. What is the 101 status code?**
"Switching Protocols". The server agrees to upgrade the HTTP connection to WebSocket.

**Q11. Why can't two people log in as the same user?**
After the password check, the server looks in `clients`. There is no `await` between that check and adding the user, and asyncio only switches tasks at `await`, so two logins can't both pass.

**Q12. What does `broadcast()` do differently from `await ws.send()` in a loop?**
`await send` in a loop would wait for each client's buffer. A slow client would delay everyone after it. `broadcast()` writes to each buffer without waiting and skips clients that are closing.

**Q13. Why SQLite?**
Built into Python, a single file, no server process. Fine for a LAN chatroom. Limit: one writer at a time.

**Q14. What does `COLLATE NOCASE` do?**
Makes the comparison case-insensitive, so `Alice@X.com` and `alice@x.com` are the same email, and `Alice` and `alice` are the same nickname.

**Q14b. Why log in with an email but show a nickname?**
The email is a private, stable identifier for the account. The nickname is the public identity in the chat and the "address" for private messages and groups. Keeping them separate means the server never has to show anyone's email.

**Q14c. Does the server check that the email really exists?**
No. It only checks the shape (`something@domain.tld`) with a regular expression. Proving an email exists needs a confirmation email (SMTP), which is outside this LAN project.

**Q15. What if the client sends `{"type": 5}` or `[1,2]` or garbage?**
JSON errors and missing keys are caught → "Bad JSON message". Unknown or wrong-state types → "Not allowed". The connection stays open and the server never crashes.

---

## 9. Demo script (2–3 minutes)

1. `ipconfig` → show the IPv4 address. Start `python backend/server.py`.
2. PC: open `http://localhost:8765`, **Register** with an email, nickname `alice` and a password.
3. Phone: open `http://<IP>:8765`, **Register** with another email and nickname `bob`. Both nicknames appear in the Online list.
4. Chat both ways. Send `<b>hi</b>`: it shows as text (XSS defence).
5. Phone: try to log in with alice's email → "Already logged in on another device".
6. Send 6 messages fast → "Slow down".
7. Turn off the phone's Wi-Fi → after ~20–40 s the PC shows "bob left" (ping timeout).
8. Optional: open `tcpmate.db` in DB Browser for SQLite → only random salt/hash bytes.
9. Optional: Wireshark on the PC, filter `tcp.port == 8765` → show the handshake, the `101`, and that the password is visible (why Phase 5 needs WSS).

---

## 10. Known limitations (say them before the examiner does)

- The HTTPS certificate is self-signed, so each browser warns once (a real site uses a certificate from a trusted authority).
- No chat history: messages exist only while delivered. Phase 5.
- If the connection drops, the user must reload and log in again. Phase 5 adds auto-reconnect.
- Rate limit is per connection, so a guesser can reconnect. A per-IP/per-name lockout would fix it.
- Everything is in one process, so all users are lost if the server restarts (accounts stay in the DB).
- Same-LAN only: no NAT/port forwarding for internet access (by design).
- Groups are kept in memory, so they vanish when the server restarts.
- Private messages to an offline user are refused (offline delivery comes in Phase 5).

---

## 11. Phase 3: private chat and groups

### What was added
| Part (`server.py`) | Job |
|---|---|
| `command(ws, name, kind, msg)` | Handles every request from a logged-in user. Returns an error text or `None`. One place for all checks |
| `clean_text()` | Shared check: text must be a string of 1–500 characters (not just spaces) |
| `find_socket(user)` | Finds the WebSocket of an online user, ignoring case |
| `groups = {}` | `group name → set of member names` (in memory) |
| `send_groups()` | Sends the full group list to everyone after create, join or leave |

### Three kinds of delivery (the core networking idea)
| Kind | Who receives it | Code | Comparable to |
|---|---|---|---|
| Public `chat` | Every online user | `broadcast(clients.keys(), ...)` | **Broadcast** |
| `private` | Receiver + sender | `broadcast([target, ws], ...)` | **Unicast** |
| `group_msg` | Online members only | `broadcast([sockets of members], ...)` | **Multicast** (one sender, a chosen group) |

Every message still goes over a **separate TCP connection to each receiver**: the
server copies it once per receiver. This is *application-level* routing. The server acts
like a router or switch: it reads the "destination" (`to` / `group`) and forwards only
to the right sockets. Real IP multicast is a different, network-level mechanism.

### New messages
| Direction | Message |
|---|---|
| C → S | `{"type":"private","to":"bob","text":"hi"}` |
| C → S | `{"type":"group_create" / "group_join" / "group_leave","group":"cn"}` |
| C → S | `{"type":"group_msg","group":"cn","text":"hi all"}` |
| S → C | `{"type":"private","sender":"alice","to":"bob","text":"hi","time":...}` |
| S → C | `{"type":"group_msg","group":"cn","sender":"alice","text":"hi all","time":...}` |
| S → C | `{"type":"groups","groups":{"cn":["alice","bob"]}}` |

### Server checks (never trust the client)
- Private: text valid, receiver online, not yourself. `sender` and `to` are filled in **by the server**.
- Groups: name any 1–20 characters except `*` and `|`, lowercased (`CN` = `cn`), max 50 groups.
- `group_msg` and `group_leave` need **membership**, checked on the server. Hiding the group in the dropdown is only a convenience; a hand-written client could still try, and the server refuses.
- Joining twice is harmless (a Python `set`). The last member leaving deletes the group.

### Design decisions to defend
- **Members are stored by name, not by socket.** If your Wi-Fi drops and you log in again, you are still in your groups (like WhatsApp). Group messages only go to members who are online right now.
- **The sender gets a copy of their private message.** The sender's screen then shows what the server actually delivered, after it was checked and trimmed.
- **`command()` is a plain (non-async) function.** It never waits for anything, because `broadcast()` doesn't wait. So nothing can interleave inside it; there's no race between checking membership and sending.

### Phase 3 viva questions with answers
**Q16. How does the server make sure a private message reaches only Bob?**
It looks up Bob's WebSocket with `find_socket("bob")` and writes only to that socket (plus the sender's copy). Other users' TCP connections never carry those bytes. (It is still unencrypted on the Wi-Fi until Phase 5.)

**Q17. What happens if a modified client sends `group_msg` to a group it isn't in?**
The server checks `name not in members` and replies "You are not in this group". Nothing is forwarded. The dropdown hiding the group is not the security; the server check is.

**Q18. Broadcast, unicast, multicast: which does each message type use?**
Public = broadcast to all clients, private = unicast, group = multicast to the members. All of them are done by the server copying the message onto each receiver's own TCP connection.

**Q19. Why are group members stored by name and not by WebSocket?**
A WebSocket only lives as long as one TCP connection. Names survive reconnects, so membership belongs to the account, not to the connection.

**Q20. What happens to groups when the server restarts?**
They are lost, because they are in memory. Accounts survive because they are in SQLite. Storing groups in a table would fix this.

### Demo additions
1. Alice creates group `cn`; Bob clicks **Join** → both see `#cn (2)`.
2. Alice picks "Group: #cn" and sends → Bob sees it (green); a third user Carol does **not**.
3. Bob picks "Private: alice" and sends → only Alice and Bob see it (purple).
4. Bob clicks **Leave** → Alice sees `#cn (1)`.
5. Run `python tests/smoke_test.py` → `ALL TESTS PASSED`.

---

## 12. Phase 4: better interface, works on phones

Only the frontend changed. **Server and JSON protocol are identical** (smoke test still passes).

| Part | Job |
|---|---|
| `<meta name="viewport" content="width=device-width">` | Phone renders at its real width; without it, it pretends to be a 980px desktop and shrinks everything |
| `@media (max-width: 700px)` | One CSS file, two layouts. Phones: sidebar becomes a drawer (`transform: translateX(-100%)`), opened by ☰ |
| `height: 100dvh` | Visible screen height on phones (address bar excluded), so the send box is not hidden |
| `min-height: 0` on `main` | Lets the message list scroll inside the page instead of stretching it |
| 16px font, 44px buttons | iPhone zooms into inputs smaller than 16px; 44px is a finger-sized tap target |
| `el(tag, text, cls)` in app.js | Builds every element with `textContent`: still no XSS |
| Chat bubbles, `mine` class | Your own messages on the right, others on the left; purple edge = private, green = group |
| `pick(target)` | Tap a user → `@user` selected in "Send to"; tap a group you are in → `#group` |
| `atBottom` check | Auto-scroll only if you are already at the bottom, so reading old messages is not interrupted |
| Error toast | `#error:empty { display: none }`, shown for 3 seconds |
| Liquid glass | Panels are see-through white + `backdrop-filter: blur()` of `bg.jpg` behind them; inset top highlight + drop shadow give the 3D edge. Bubbles skip the blur (too slow on phones) |
| `bg.jpg` in `STATIC` | The whitelist must list every file the server may send. `Content-Type: image/jpeg`, no charset (only text has a charset) |

**Security note:** the nicer interface changes nothing about trust. Hiding a button is convenience; the server still checks every request.

### Phase 4 viva questions with answers
**Q21. Does the server know whether the user is on a phone or a PC?**
No. Both send the same HTTP GETs and the same WebSocket JSON frames. The browser chooses the layout with CSS media queries; the network traffic is identical.

**Q22. Why did the interface change need no server change?**
Because the protocol is the contract between client and server. As long as the JSON messages stay the same, either side can be rewritten. This is the same layering idea as TCP/IP: change one layer without touching the others.

**Q23. Why does a phone get the new files after a refresh without restarting the server?**
`send_static()` reads the file from disk on every HTTP request. A browser cache may still keep the old copy, so use a hard refresh (Ctrl+Shift+R) on the PC.

### Demo additions
1. Open the page on a phone, log in: chat fills the screen, ☰ in the header.
2. Tap ☰ → tap a name → "Send to" switches to `@name`, drawer closes.
3. On the PC, narrow the window below 700px → the same drawer layout appears.

### Phase 4, part 2: three-column interface (chats | messages | members)

| Feature | How it really works |
|---|---|
| Chat list, unread badges | The page keeps one message list per chat (`"public"`, `"@bob"`, `"#cn"`). A message for a chat that is not open adds 1 to its `unread` |
| Avatars, date separators | Initials + a colour computed from the name; a "Today" / "Yesterday" / date line where the day changes. Browser only |
| Green dot | Green if the name is in the server's latest `users` list |
| Search | Filters the open chat's messages in the page (only messages received since the page opened, until Phase 5) |
| Emoji picker | Inserts the emoji at the cursor. Emojis are just Unicode text, so the server needs no change |
| **Typing indicator** | Client sends `{"type":"typing","to":"#cn"}` at most every 2 s. The server checks membership and relays it to the others; the page hides it after 3 s |
| **Reconnect** | On login the server gives a random **session token** (`secrets.token_urlsafe(32)`). When the TCP connection drops, the page retries after 1, 2, 4, 8, 15 s and sends `resume` with the token instead of the password |
| Status | `connecting` / `connected` / `reconnecting in Ns` / `offline` (the browser's `navigator.onLine`) |

**Why typing has its own limit:** typing signals are frequent. Counting them in the 5-per-5 s limit would block real messages, so the server allows 1 per second and silently drops the extras (no reply = nothing to flood back).

**Why close code 4000:** if the same token connects twice (a duplicated tab, or a dead Wi-Fi link the server has not noticed yet), the server keeps the new connection and closes the old one with its own code 4000. The old page sees 4000 and does **not** reconnect; otherwise two tabs would keep kicking each other.

**Q24. The Wi-Fi drops for 10 seconds. What happens?**
The TCP connection breaks; the browser fires `onclose`. The page shows "reconnecting", opens a new TCP connection + WebSocket handshake, and sends `resume` with its token. The server checks the token, replaces the dead connection, and sends `welcome`, `users`, `groups` again. Messages sent during the gap are not delivered until Phase 5 adds history.

**Q25. Why a token and not the saved password?**
The password never stays in the page. The token is random, expires after 12 hours, only lives in this tab's `sessionStorage`, and is useless on other sites. (On `ws://` it can still be sniffed, like the password: Phase 5's WSS fixes both.)

**Q26. How does "Rahim is typing" reach only the right people?**
The server works out the receivers exactly as for a message: everyone for public, one socket for private, online members for a group (and only if Rahim is a member). The client cannot choose who receives it.

### 3D background (`frontend/bg3d.js`, Three.js)

| Part | What to say |
|---|---|
| What it is | A WebGL scene drawn with **Three.js** (a 3D drawing library, MIT licence, not a UI framework): a mint wave plus 12 glossy spheres, rings and capsules that float and turn. The camera leans slightly toward the mouse |
| Where the files come from | `frontend/vendor/` (downloaded once from npm, version 0.169.0). Our own server sends them, so phones on the Wi-Fi need **no internet** |
| Import map | `<script type="importmap">` in `index.html` tells the browser that `import ... from "three"` means `/vendor/three.module.min.js`. No bundler or build step |
| Whitelist | The three new files are added to `STATIC` in `server.py`; every other path is still 404 |
| Network cost | About 690 KB once per page load, over the LAN. After that, 0 bytes: the animation runs only on the device's GPU |
| Fallback | No WebGL2, or the GPU drops the context → the CSS bubbles show instead. "Reduce motion" → one still frame |

**Q27. Does the 3D background slow down the chat?**
No network effect: it is drawn locally on each device's graphics card, and WebSocket messages are handled by separate event callbacks. The only cost is the one-time download of the files.

---

## 13. Phase 5 (part 1): chat history, offline messages, auto-reconnect

| Part | How it works |
|---|---|
| `messages` table | `id, kind ('chat'/'private'/'group'), sender, target, text, time`. Every message the server accepts is stored; refused ones never are |
| Message id | The server numbers messages itself (`last_id + 1`, loaded from `MAX(id)` at start). The live copy and the stored copy share the id |
| History | After login, after a reconnect, and after joining a group, the server sends `{"type":"history"}`: last 100 public + 200 private + 200 group messages the user may read |
| Offline messages | A private message to a registered user who is offline is stored and the sender gets their copy. At login it arrives in the history. `users.last_seen` (newest id when they went offline) decides which ones are **new** → unread badges |
| Auto-reconnect | From phase 4: backoff 1-2-4-8-15 s + `resume` with the session token. Now the history after a reconnect **fills the gap**: messages sent while you were away appear |
| No duplicates | The page keeps the ids of each chat in a `Set`; a message already shown is skipped |
| Groups | `group_members` table, loaded at start: groups (and so group history) survive a restart |

**Not blocking the event loop: one database worker.** `post()` updates memory and sends to online users immediately, then puts the SQLite write on a queue (`db_later`). One background task (`db_worker`) takes the jobs **one at a time, in order**, each in a worker thread (`asyncio.to_thread`). History reads go through the same queue, so a read always sees every message saved before it.

**Q28. Bob is offline. Alice sends him a private message. Follow it.**
Server checks Alice is logged in, the text (1-500 chars) and that "bob" is a registered user → gives it id 42 → queues the save → sends Alice her copy (Bob has no socket, so nothing else is sent). Bob logs in later: the server reads his messages and his `last_seen` (say 40). He receives id 42 in the history; 42 > 40, so his page shows it as unread.

**Q29. The Wi-Fi drops for 30 s while people are chatting. What does the user miss?**
Nothing. The page reconnects (new TCP connection + `resume`) and the server sends the history; messages from the gap are in it. Ones the page already had are skipped by id.

**Q30. Why does the server pick the message id and not SQLite?**
The live message must be sent at once, before the background save has run. If SQLite chose the id we would have to wait for the disk first. Only one server writes, so `last_id + 1` cannot clash.

**Q31. What if two users log in while a message is being saved?**
Their history reads are queued after the save, so both see the message. The worker runs one job at a time in order.

**Limits to mention:** a job still queued when the server is stopped with Ctrl+C is lost; old messages are never deleted (the table just grows); `last_seen` is per account, not per chat.

## 14. Phase 5 (part 2): file sharing with a size limit

```
page                                  server
 | {"type":"file_start", name, size, to} ->  checks: logged in, 1 B..5 MB, clean name,
 |                                           may write to "to"?, no upload already running
 | <- {"type":"upload_ready"}
 | binary frame 32 KB  ->                    adds to a buffer; more than "size" = drop + error
 | binary frame 32 KB  ->   ...
 | last frame          ->                    size reached: checks "to" again, saves to
 |                                           uploads/<random id>, stores a message with file_id
 | <- {"type":"chat", text:"pic.png", file:{id,size,image}}   (to everyone allowed, like text)
 | GET /files/<id>?token=...  (HTTP, same port) -> session ok? may read that chat? -> bytes
```

| Part | Why |
|---|---|
| Binary frames, not base64 in JSON | Base64 is 33% bigger and the 16 KB JSON limit stays small. WebSocket has a binary frame type made for this |
| 32 KB chunks | The browser and server never hold one huge frame; the progress bar moves; the server keeps `max_size` at 64 KB |
| Size announced first | The server knows when the file is complete and refuses a file over 5 MB **before** any byte is sent; it still counts the bytes (never trust the client) |
| Random id on disk | `secrets.token_urlsafe(16)`: a name like `../../server.py` can never become a path; ids can't be guessed |
| Download needs the token | The file id alone is not enough: the server checks the session and that the user may read that chat (public, sender/receiver, group member) |
| Images by magic bytes | The server looks at the first bytes (PNG `89 50 4E 47`, JPEG `FF D8 FF`...), not the file name. Other files are sent as `attachment` with `nosniff`, so an `.html` upload can't run in the page |
| Back-pressure | The page waits while `ws.bufferedAmount` > 1 MB, so it does not fill memory faster than TCP can send |
| Not blocking the loop | The file is written and read with `asyncio.to_thread` |

**Q32. Why not put the file in the JSON message as base64?**
Base64 makes it a third bigger, and the server would need a big text frame limit, which lets anyone send huge JSON. Binary frames keep JSON small (16 KB) and the file limit separate (5 MB, counted by the server).

**Q33. A modified client announces 10 KB and sends 6 MB. What happens?**
As soon as the buffer passes 10 KB the server drops the upload and answers "File is bigger than announced". Nothing is saved. Each frame is also limited to 64 KB, so one frame can't be huge either.

**Q34. Carol copies the link of a file Alice sent privately to Bob. Can she open it?**
No. The link needs a session token, and the server checks the token belongs to Alice or Bob (for a group: a member). Carol gets 403. Without any token: 403. A made-up id: 404.

**Limits to mention:** the file is collected in memory during upload (max 5 MB per connection); files are never deleted; a download link works only while the session token is valid (12 h).

### Logins survive a server restart
Each session token is stored in the `sessions` table as **SHA-256(token)**, with the nickname and expiry (12 h). At start the server loads the valid ones and deletes expired ones. After a restart the page reconnects (backoff 1-2-4-8-15 s), sends `resume` with its token, the server hashes it and finds the session: no password needed.

**Q35. Why store a hash of the token and not the token itself?**
A token works like a password for 12 hours. If someone copies `tcpmate.db`, hashes are useless to them: they cannot turn a hash back into the token. A plain SHA-256 (no salt, no scrypt) is enough here because the token is 256 random bits, not a human password, so it cannot be guessed.

**Q36. What does "Log out" do on the network?**
The page sends `{"type":"logout"}` on the same WebSocket. The server deletes that session (memory and SQLite), removes the user from the online list, tells the others "left", and answers `logged_out`. The TCP connection stays open, so the login form can use it at once. Only that one token is deleted: another device stays logged in. Using the old token again gets "Session expired".

### Blocking
Alice blocks Bob: the server stores `(alice, bob)` in the `blocks` table (and in memory). From then on:
- **Private chat and files** between them are refused in both directions (checked in `block_error`).
- **Public and group messages and typing** from Bob are still sent to everyone else, but the server leaves Alice's socket out (`unblocked()` filters the receivers in `post()` and `relay_typing()`).
- **History** sent to Alice skips Bob's messages.
- Only Alice gets the `blocked` list; Bob is never told who blocked him.

**Q37. Why is blocking done on the server and not just hidden in Alice's page?**
If the page only hid them, Bob's messages would still travel to Alice's device (anyone can read them in the browser's network tools), and a modified client could show them. Filtering on the server means the bytes are never sent: never trust the client.

### Reactions and pinned messages
- **Reaction:** `{"type":"react","id":42,"emoji":"👍"}`. The server loads message 42, checks the user may read it (`can_read`: public, sender/receiver, or group member), toggles the row in `reactions (msg_id, nickname, emoji)` and sends the new counts to everyone who sees that chat. History messages carry their `reactions`.
- **Pin a message:** one per chat (Everyone, a private chat or a group), in `pins (grp, msg_id)`. The key is the group name, `*public`, or `@alice|bob` for a private chat (the two names sorted, so both people share it; `*` and `|` cannot be in group names, so keys never clash). Only someone who may read the chat may pin, and the server checks the message really belongs to that chat. Everyone in the chat gets `{"type":"pinned"}` live, after login and after joining.
- **Pin a chat to the top:** a personal choice (like WhatsApp), so it is not sent to the server: the list of pinned chats is kept in the browser (`localStorage`). Pinned chats come first in the chat list with a 📌.

**Q38. Why does the client send the message id and not the message text when reacting?**
Ids are unique and chosen by the server; texts are not ("ok" can appear 50 times). The id is a small number, and the server can look it up and check permissions. Never trust the client: the server checks the id exists and that this user may see it.

### Edit, delete, clear, last seen, search, profile
| Feature | How it works |
|---|---|
| Edit | Only the sender, only text. The server updates the row (`edited = 1`) and sends `edited` to everyone in that chat |
| Delete for everyone | Only the sender. The row stays (ids keep their order) but text, file and reactions are removed and `deleted = 1`; the file on disk is deleted |
| Delete for me | Any message you can see: a row in `hidden (nickname, msg_id)`. History skips it for you only |
| Clear chat | All messages of one chat go into `hidden` for you (one `INSERT ... SELECT`) |
| Last seen | `users.seen_at` is set when a user's connection closes; the `users` message carries the times |
| Search chats | In the page, over the messages it already has (up to 500 per chat), only in the selected tab (All / Unread / Groups): no server work |
| Change password | Needs the current password (scrypt check, constant-time compare). A new salt is made; all other sessions are deleted |
| Profile picture | Same binary upload as files, `to: "avatar"`, max 1 MB, must be a real image (magic bytes). Stored in `users.avatar`; any logged-in user may download it |

**Q39. Why does "delete for everyone" keep the row in the database?**
Message ids must stay in order and never be reused: other users' pages, reactions and "last seen" ids point to them. So the row stays, but the text and file are wiped and `deleted = 1`. Everyone's page shows "This message was deleted".

**Q40. Why does changing the password log out other devices?**
If someone stole your session token (or your old password and logged in), changing the password should lock them out. The server deletes every session of that user except the one that made the change.

### Group admin
The creator is the admin (`group_admins` table). Only the admin may `group_add` or `group_kick`; the server checks `admins[group] == name` for every request. Nobody joins by themselves: `group_join` only stores a request (`group_requests` table) and tells the admin, who sends `group_approve` or `group_decline`. A removed member can ask again; the admin decides. If the admin leaves, the next member (A-Z) becomes admin and gets the waiting requests; when the last member leaves, the group, its admin, pin and requests are deleted.

**Q41. The admin button is hidden for normal members. Is that enough?**
No. Hiding a button is only for comfort: anyone can send `{"type":"group_kick"}` by hand from the browser console. The server checks that the sender is the admin of that group on every request: never trust the client.

**Q42. Could someone approve their own join request, or skip the request?**
No. `group_approve` is checked like `group_kick`: the sender must be the group's admin, and the person must really be in `requests[group]`. Sending `group_join` again only answers "You already asked". The only ways into a group are: create it, be approved, or be added by the admin. All three are decided on the server.

---

## 15. Phase 5 (part 3): HTTPS and WSS

**Layers:** `HTTP / WebSocket` → **TLS** → `TCP` → `IP`. TLS sits between the app and TCP: our JSON code does not change at all. The server only passes `ssl=context` to `serve()`, and the page picks `wss://` when it was loaded over `https://` (browsers block plain `ws://` from an `https://` page: "mixed content").

**What happens on connect:**
1. TCP 3-way handshake (SYN, SYN-ACK, ACK), same as before.
2. TLS handshake: the server sends its **certificate** (its public key + the names/IPs it is valid for); both sides agree on a fresh session key (ECDHE).
3. Then the normal HTTP request, or the WebSocket upgrade (`101 Switching Protocols`), inside the encrypted tunnel.

**Files:** `backend/make_cert.py` makes `cert.pem` (public, sent to every browser) and `key.pem` (private, stays on the PC). The certificate lists `localhost`, `127.0.0.1` and the PC's LAN IPs (Subject Alternative Name), because the browser checks that the address it typed is in that list.

**Demo:** Wireshark, filter `tcp.port == 8765`: before, the login JSON with the password is readable; after, only `TLSv1.3 Application Data`.

**Q43. What does TLS protect, and what not?**
It encrypts everything after the TCP handshake (pages, passwords, tokens, messages, files) and detects any change on the way (integrity). It also proves the server holds the private key of the certificate. It does not hide *who* talks to *whom*: IP addresses, the port and the amount of data are still visible.

**Q44. Why does the browser warn "Not secure / Your connection is not private"?**
The certificate is self-signed: no trusted authority (CA) vouches for it, so the browser cannot know it is really our PC and not an attacker in the middle. The traffic is still encrypted. On the internet you would use a CA-signed certificate (for example Let's Encrypt), which needs a domain name.

**Q45. Why one port for both HTTPS and WSS?**
A WebSocket starts as an HTTP request (`Upgrade: websocket`), so both use the same TLS tunnel on the same TCP port. The server decides per request: a normal GET gets a file, an upgrade request becomes the chat connection.

---

## 16. Voice messages

**How:** the 🎤 button asks the browser for the microphone (`getUserMedia`). `MediaRecorder` compresses the sound (Opus codec in a WebM file on Chrome/Android, MP4 on iPhone): about 4 KB per second. On **Send**, the recording becomes a normal file and goes through the **same upload path** as file sharing: `file_start` → `upload_ready` → 32 KB binary WebSocket frames over TCP. Max 2 minutes (well under the 5 MB file limit).

**Server:** nothing trusts the name. `audio_type()` looks at the first bytes (WebM starts with `1A 45 DF A3`, MP4 has `ftyp` at byte 4), like `image_type()` does for pictures. Only then is the file marked `"audio": true` and served `inline` with an audio Content-Type. The same login + chat-membership check as every file applies.

**HTTP Range:** an audio player asks for parts of the file (`Range: bytes=0-`), especially Safari. The server answers `206 Partial Content` with `Content-Range`, or `416` for an impossible range.

**Q46. Why does the microphone not work on `http://192.168.x.x`?**
Browsers only allow the microphone (and camera) on a **secure context**: `https://` or `localhost`. Otherwise any page on the Wi-Fi path could secretly listen. That is one more reason the project has HTTPS (`make_cert.py`). The page explains this instead of failing silently.

**Q47. Is a voice message sent as a stream (like a call)?**
No. It is recorded first, then sent as one file over TCP, so it is reliable and can be played later or delivered to offline users. A live voice call would need low delay and would accept lost packets: that is WebRTC over **UDP**, a different design.

**Q48. Why not send the audio as base64 inside JSON?**
Base64 makes it 33% bigger and would break the 16 KB JSON limit. Binary WebSocket frames carry the raw bytes.


**Q49. How do unread counts survive a refresh?**
A refresh closes the WebSocket, so the server marks everything up to now as seen (`last_seen`). The page therefore keeps its own **read mark per chat** (the newest message id seen there) in `localStorage`. After the refresh the history arrives again, and every message newer than the chat's mark (and not sent by me) counts as unread. Message ids only grow, so one number per chat is enough. Limitation: the marks live in that browser, so reading on the phone does not clear the badge on the PC.

---

## 17. Phase 6: test with 10 users

`python tests/load_test.py` starts a test server with the real limits and 10 simulated users (10 TCP connections, one asyncio task each reading its socket).

| What | Networking idea it proves |
|---|---|
| 10 connect + register at once | One asyncio loop serves many TCP connections concurrently, no thread per user |
| 50 public → 500 deliveries, in order | **Broadcast**; TCP keeps each sender's messages in order; nothing lost or doubled |
| Private ring user0→user1→…→user0 | **Unicast**: only sender and receiver get it (checked for all 10) |
| 20 group → 200 deliveries | **Multicast** to group members only |
| 1 MB file in 32 KB frames + 10 parallel HTTP GETs | Binary framing, back-pressure, HTTP on the same port, integrity (SHA-256) |
| `transport.abort()` (TCP drop, no close frame) then `resume` | Disconnect detection, "left" notice, offline messages from SQLite |
| 0 errors at 1 request / 1.1 s per user | The rate limit stops floods but never a normal user |

**Latency** = arrival time − send time (both on the same PC, so the clocks agree). Measured: about 4 ms on average, under 10 ms for 95% of messages. On real Wi-Fi add the radio delay (typically 2–20 ms).

**Q50. Why is the test paced at 1 request per 1.1 s per user?**
The server allows 5 requests per 5 s per connection. A real person types slower than that, so pacing makes the test realistic, and "0 rate-limit refusals" proves normal use is never blocked. The smoke test separately proves that a flood is refused.

**Q51. How do you know no message was lost or duplicated?**
Every test message carries `tag|sender|number|send time`. For each user the test builds the exact list it should have received (for example all 10 senders × 5 numbers) and compares: missing = lost, a repeated message id = duplicate, a smaller number after a bigger one from the same sender = out of order.

**Q52. What would break first with many more users?**
Broadcast cost grows with users × messages (every public message is sent to everyone), SQLite allows one writer at a time, and uploads are held in memory while they arrive. For hundreds of users: per-user group lists, a write batching queue or PostgreSQL, and streaming uploads to disk.

