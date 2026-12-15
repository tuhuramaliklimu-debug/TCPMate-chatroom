<div align="center">

# 💬 TCPMate

**A real-time web chatroom over WebSocket on TCP, with TLS, voice calls and a 3D web UI.**

*Connect. Chat. Stay Connected.*

A computer-networking course project. One Python asyncio server serves the page and the live chat
on a single TCP port, stores everything in SQLite, and works across phones and laptops on the same Wi-Fi.
Plain HTML, CSS and JavaScript on the client, with no frontend framework.

![Python](https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white)
![Transport](https://img.shields.io/badge/transport-WebSocket%20%2B%20TCP%20%2B%20TLS-aa88ff)
![Database](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![WebRTC](https://img.shields.io/badge/calls-WebRTC-333333?logo=webrtc)
![Three.js](https://img.shields.io/badge/UI-Three.js-000000?logo=threedotjs)
![Tests](https://img.shields.io/badge/tests-smoke%20%2B%2010--user%20load-2ea44f)
![License](https://img.shields.io/badge/license-MIT-blue)

[Quick start](#2-quick-start) · [Features](#1-features) · [Networking](#networking-features) · [Architecture](#3-architecture) ·
[How it works](#310-key-flows) · [Database](#38-data-model) · [Protocol](#6-message-protocol-json-over-websocket) · [Tests](#8-testing)

</div>

Viva preparation notes are in [VIVA.md](VIVA.md).

| | |
|---|---|
| **Server** | Python 3, `asyncio`, [`websockets`](https://websockets.readthedocs.io/) ≥ 14, SQLite (`sqlite3`, built in) |
| **Client** | HTML + CSS + vanilla JavaScript; Three.js (vendored, MIT) only for the 3D background |
| **Wire format** | JSON text frames over WebSocket; binary frames for file data; HTTP GET for pages and downloads |
| **Transport** | TCP, port 8765, optionally inside TLS (HTTPS / WSS) |
| **Voice calls** | WebRTC, browser to browser (UDP); the server only relays the call set-up messages |
| **Code size** | about 1,600 lines of Python, 1,700 lines of JavaScript, 950 lines of tests |

---

## Contents

1. [Features](#1-features)
   - [Networking features](#networking-features)
2. [Quick start](#2-quick-start)
3. [Architecture](#3-architecture)
   - [3.1 System overview](#31-system-overview)
   - [3.2 Protocol stack](#32-protocol-stack)
   - [3.3 Layers of the code](#33-layers-of-the-code)
   - [3.4 Backend components](#34-backend-components)
   - [3.5 Request pipeline](#35-request-pipeline)
   - [3.6 Concurrency model](#36-concurrency-model)
   - [3.7 State: memory and SQLite](#37-state-memory-and-sqlite)
   - [3.8 Data model](#38-data-model)
   - [3.9 Frontend architecture](#39-frontend-architecture)
   - [3.10 Key flows](#310-key-flows)
4. [Security model](#4-security-model)
5. [Reliability](#5-reliability)
6. [Message protocol](#6-message-protocol-json-over-websocket)
7. [Limits](#7-limits)
8. [Testing](#8-testing)
9. [Project structure](#9-project-structure)
10. [Design decisions](#10-design-decisions)
11. [Known limitations](#11-known-limitations)

---

## 1. Features

| Area | Features |
|---|---|
| **Accounts** | Separate sign-up and log-in forms (email + nickname + password); salted scrypt password hashes; login survives a refresh and a server restart; log out; change password (logs out your other devices); profile picture |
| **Chats** | **Everyone** (public, broadcast), **private** (one-to-one, unicast), **groups** (multicast) with any name |
| **Groups** | Creator is the **admin**; others **ask to join** and the admin approves or declines; the admin adds and removes people; if the admin leaves, the next member takes over |
| **Messages** | Emoji reactions, edit, delete for me / for everyone, delete a whole chat for me, pin a message in any chat, search in a chat and across all chats |
| **Media** | File and photo sharing (5 MB, images previewed), voice messages, one-to-one and group **voice calls** |
| **Presence** | Online / offline lists, "last seen", typing indicator, clickable profiles |
| **Inbox** | Unread badges that survive a refresh, tabs (All / Unread / Groups / Archived), archive (synced through the server), pin chats to the top, block users |
| **Reliability** | Heartbeat (ping/pong), auto-reconnect with a session token, offline messages, chat history |
| **Security** | HTTPS / WSS (TLS), server-side checks on every request, size and rate limits |
| **Interface** | Three columns (chats, messages, members/info), works on phones, three themes, 3D animated background, welcome page with logo |

---

## Networking features

Every networking concept the project uses, how TCPMate applies it, and where to find it in the code.

| # | Concept | How TCPMate uses it | Where in the code |
|---|---|---|---|
| 1 | **Client–server model** | Every browser talks only to the server; the server checks, stores and forwards every message | `server.py` → `handler()` |
| 2 | **TCP** (transport layer) | One long-lived TCP connection per browser, port 8765: reliable, ordered, full-duplex | `main()` → `websockets.serve(...)` |
| 3 | **Sockets** | Each connection is a socket the server keeps open; `clients` maps each socket to a user | `clients`, `chat_sockets()` |
| 4 | **HTTP** | The same port serves the page files and file downloads with plain HTTP GET | `process_request()`, `send_static()` |
| 5 | **HTTP → WebSocket upgrade** | The browser sends `Upgrade: websocket`; the server answers `101 Switching Protocols` and the TCP connection becomes a WebSocket | `process_request()` (lets the upgrade through), `app.js` → `connect()` |
| 6 | **WebSocket frames** | Text frames carry JSON messages; binary frames carry file data; control frames carry ping/pong | `handler()` |
| 7 | **Application protocol** | Own JSON protocol with a `type` field for each message kind (see [Message protocol](#6-message-protocol-json-over-websocket)) | `command()` |
| 8 | **Broadcast** | Public messages go to every logged-in socket | `receivers()` → all `clients`, then `post()` |
| 9 | **Unicast** | Private messages go only to the receiver and the sender | `receivers()` → `find_socket(target)` + sender |
| 10 | **Multicast** | Group messages go only to the group members' sockets | `receivers()` → members of `groups[target]` |
| 11 | **Heartbeat (ping/pong)** | The server pings every 20 s; no pong within 20 s means the connection is dead and is closed | `main()` → `ping_interval=20, ping_timeout=20` |
| 12 | **Auto-reconnect with back-off** | After a drop the page retries after 1, 2, 4, 8, then 15 s, and waits for the `online` event when there is no network | `app.js` → `connect()` |
| 13 | **Session resume** | After reconnecting, the page sends its token (`resume`) instead of the password; the server sends the missed messages | `authenticate()`, `send_history()` |
| 14 | **Store-and-forward (offline delivery)** | Every message is saved in SQLite; offline users get it at their next login | `post()`, `send_history()` |
| 15 | **Fragmentation (chunking)** | Files are split into 32 KB binary frames and joined again on the server | `app.js` → `sendFile()`, `finish_upload()` |
| 16 | **Flow control (back-pressure)** | The uploader waits while more than 1 MB is still queued in the browser; `broadcast()` never waits for a slow receiver | `app.js` → `sendFile()`, `websockets.broadcast()` |
| 17 | **Rate limiting** | At most 5 requests per 5 s per connection; typing max 1 per second | `handler()` → `RATE_COUNT`, `RATE_WINDOW`, `TYPING_GAP` |
| 18 | **Message size limits** | JSON frames up to 16 KB, any frame up to 64 KB, files up to 5 MB | `MAX_JSON`, `MAX_FRAME`, `MAX_FILE` |
| 19 | **HTTP Range requests** | File downloads support `Range: bytes=...` → `206 Partial Content` (or `416`), so audio players can seek | `send_file()` |
| 20 | **TLS encryption (HTTPS / WSS)** | With a certificate, all traffic (page, chat, files) is encrypted with TLS 1.2 or newer | `tls_context()`, `make_cert.py` |
| 21 | **Signalling** | For voice calls the server only relays offer / answer / hangup messages (SDP) between the two browsers | `relay_call()` |
| 22 | **Peer-to-peer over UDP (WebRTC)** | Call audio goes directly between the browsers over UDP, not through the server | `app.js` → `RTCPeerConnection` |
| 23 | **Mesh topology** | In a group call every two people have their own WebRTC connection | `app.js` → group voice calls |
| 24 | **Presence** | The server tracks who is online and when they left, and tells everyone on each change | `send_users()`, `leave()` |
| 25 | **LAN addressing and NAT** | The server listens on `0.0.0.0` (all interfaces); devices reach it by the PC's private IP. The router's NAT is why it is LAN only | `HOST`, `PORT`; [Known limitations](#11-known-limitations) |

---

## 2. Quick start

```
pip install -r requirements.txt
python backend/server.py
```

Open `http://localhost:8765` on this PC. On other devices on the same Wi-Fi,
open `http://<this-PC-IP>:8765` (find the IP with `ipconfig`, "IPv4 Address").

If other devices cannot connect, allow Python through Windows Firewall
on **Private** networks, and make sure the Wi-Fi is set to "Private".

Users are stored in `backend/tcpmate.db` (created on first start).
Delete that file to remove all accounts. Shared files are kept in `backend/uploads/`.

### HTTPS / WSS (encrypted)

```
cd backend
python make_cert.py
python server.py
```

`make_cert.py` writes `cert.pem` and `key.pem` (keep `key.pem` private) for this PC's
current IP addresses. While both files exist the server speaks **only** HTTPS/WSS on the same
port: open `https://<this-PC-IP>:8765`. The certificate is self-signed, so each browser warns
once: choose "Advanced" → "Proceed" (Safari: "Show details" → "visit this website").
Delete the two files to go back to plain HTTP. Run `make_cert.py` again if the PC's IP changes.
The microphone (voice messages and calls) only works on `https://` or `localhost`.

---

## 3. Architecture

### 3.1 System overview

TCPMate is a **client–server** system. Every browser keeps **one long-lived TCP connection** to the
server. Messages never go directly from one phone to another: the server receives each one, checks it,
stores it and forwards it to the right sockets. The only exception is voice-call audio, which flows
directly between browsers once the server has helped them connect.

```mermaid
flowchart TB
    subgraph LAN["Same LAN: Wi-Fi or a phone hotspot"]
        A["📱 Phone browser<br/>app.js"]
        B["💻 Laptop browser<br/>app.js"]
        C["📱 Phone browser<br/>app.js"]
    end

    subgraph SRV["server.py: one asyncio process, port 8765"]
        H["HTTP<br/>page files, /files/id"]
        W["WebSocket<br/>chat, uploads, call signalling"]
        M["In-memory state<br/>online users, groups, sessions"]
        Q["DB worker thread<br/>one ordered job queue"]
    end

    DB[("tcpmate.db<br/>SQLite")]
    UP[("uploads/<br/>shared files")]

    A -- "TCP + TLS<br/>HTTP(S) and WebSocket" --> SRV
    B -- "TCP + TLS" --> SRV
    C -- "TCP + TLS" --> SRV
    H --- M
    W --- M
    W --> Q
    Q --> DB
    W --> UP
    H --> UP
    A <-. "voice call audio<br/>WebRTC over UDP, peer to peer" .-> B
```

### 3.2 Protocol stack

```mermaid
flowchart TB
    subgraph L5["Application protocol"]
        J["TCPMate messages in JSON<br/>{type: chat, text: hi}"]
    end
    subgraph L4["Application layer"]
        WS["WebSocket: ws:// or wss://<br/>starts as HTTP Upgrade,<br/>answered 101 Switching Protocols"]
        HT["HTTP GET<br/>page files, /files/id"]
    end
    subgraph L3["Encryption"]
        TLS["TLS 1.2 or newer<br/>only when cert.pem and key.pem exist"]
    end
    subgraph L2["Transport layer"]
        TCP["TCP, port 8765<br/>reliable, ordered, full-duplex"]
    end
    subgraph L1["Network layer"]
        IP["IP<br/>private LAN addresses, e.g. 192.168.x.x"]
    end
    subgraph L0["Link layer"]
        LINK["Wi-Fi / Ethernet"]
    end

    J --> WS
    WS --> TLS
    HT --> TLS
    TLS --> TCP
    TCP --> IP
    IP --> LINK

    subgraph RTC["Voice call audio only"]
        UDP["WebRTC media over UDP<br/>browser to browser"]
    end
    UDP -.-> IP
```

- **One port, two jobs.** A plain `GET /` returns the page. A `GET` with `Upgrade: websocket`
  becomes the chat connection. `process_request()` decides which.
- **Text frames** carry JSON (max 16 KB). **Binary frames** carry file pieces (32 KB each, max 64 KB).
- **WebSocket ping / pong** control frames are the heartbeat.
- **Voice calls** add a second path: WebRTC media over UDP between the browsers. TCPMate's WebSocket
  only carries the set-up messages (SDP offer and answer).

### 3.3 Layers of the code

| Layer | Where | Responsibility |
|---|---|---|
| **Presentation** | `frontend/index.html`, `style.css`, `bg3d.js` | Markup, layout, themes, the 3D background. No network code |
| **Client logic** | `frontend/app.js` | State, rendering (`textContent` only), forms, connection, reconnect, uploads, recording, WebRTC |
| **Transport** | WebSocket / HTTP over TCP (+ TLS) | Provided by the browser and the `websockets` library |
| **Server application** | `backend/server.py` | Validation, permissions, routing (broadcast / unicast / multicast), limits, sessions, signalling |
| **Data access** | `backend/database.py` | Every SQL statement; password hashing. Called only through the DB worker |
| **Storage** | `backend/tcpmate.db`, `backend/uploads/` | SQLite database; shared files under random ids |
| **Tooling** | `backend/make_cert.py`, `tests/` | TLS certificate; automated smoke and load tests |

Rules that keep the layers clean:

- `server.py` never contains SQL; `database.py` never touches sockets.
- The browser never decides who may see what. It only displays what the server sends.

### 3.4 Backend components

`server.py` is one module, organised by responsibility:

| Component | Main functions | What it does |
|---|---|---|
| **HTTP** | `process_request`, `send_static`, `send_file` | Static whitelist; `/files/<id>?token=` downloads with a permission check, `Content-Disposition`, `nosniff`, HTTP Range (206 / 416) |
| **Connection loop** | `handler` | One coroutine per WebSocket: binary pieces, size check, JSON parse, rate limit, dispatch; `leave()` on every kind of disconnect |
| **Authentication** | `authenticate`, `new_token`, `session_user`, `token_hash` | register / login / resume; random 256-bit tokens stored as SHA-256 |
| **Command router** | `command` | Chat, private, groups, admin actions, blocks, archive, avatar, calls |
| **Delivery** | `post`, `receivers`, `chat_sockets`, `unblocked` | Gives each message an id, saves it, sends it to the right sockets |
| **Message actions** | `react`, `pin`, `edit`, `delete`, `clear` | Each checks `can_read()` / ownership before acting |
| **Files** | `finish_upload`, `save_avatar`, `image_type`, `audio_type`, `clean_filename` | Type decided by the first bytes ("magic number"), never by the name |
| **State pushes** | `send_users`, `send_groups`, `send_requests`, `send_archived`, `send_pinned`, `send_blocks` | Send state changes to the clients that need them |
| **History** | `history_for`, `history_of_group`, `send_history`, `send_pins` | After login, reconnect or joining a group |
| **Calls** | `relay_call`, `send_group_call`, `leave_call` | WebRTC signalling relay; group-call membership |
| **Validation** | `clean_name`, `clean_group`, `clean_email`, `clean_text` | Server-side checks of every user-supplied string |
| **Database bridge** | `db_worker`, `db_later`, `spawn` | Runs blocking SQLite work off the event loop, in order |
| **Start-up** | `main`, `tls_context` | Loads state from SQLite, starts the worker, opens the port (with TLS if a certificate exists) |

`database.py` has one function per query (register, login check, history, save message, reactions,
pins, requests, ...). It opens a short-lived SQLite connection per call and uses `?` placeholders
everywhere, so user text never becomes SQL.

### 3.5 Request pipeline

Every frame from a client goes through the same steps in `handler()`:

```mermaid
flowchart TD
    F(["Frame arrives on the TCP connection"]) --> BIN{"Binary frame?"}

    BIN -- yes --> UP{"Upload announced?"}
    UP -- no --> IGN["Ignore"]
    UP -- yes --> MORE{"More bytes than announced?"}
    MORE -- yes --> DROP["Drop upload, send error"]
    MORE -- no --> LAST{"Last byte arrived?"}
    LAST -- no --> WAIT["Keep the piece, wait for more"]
    LAST -- yes --> FIN["finish_upload()<br/>save file, post message"]

    BIN -- no --> BIG{"Text over 16 KB?"}
    BIG -- yes --> CLOSE["Close connection (code 1009)"]
    BIG -- no --> PARSE["Parse JSON"]
    PARSE --> TYP{"typing?"}
    TYP -- yes --> TRELAY["Max 1 per second, extras dropped<br/>relay to that chat, no reply"]
    TYP -- no --> CALL{"Call answer or hangup?"}
    CALL -- yes --> CRELAY["Relay without rate limit<br/>a call must always be able to end"]
    CALL -- no --> RATE{"More than 5 requests in 5 s?"}
    RATE -- yes --> SLOW["Error: Slow down"]
    RATE -- no --> AUTH{"Logged in?"}
    AUTH -- no --> LOGIN["register / login / resume<br/>authenticate(), welcome + history"]
    AUTH -- yes --> CMD["Validate, check permission<br/>command(): update state,<br/>db_later(save), broadcast()"]
```

### 3.6 Concurrency model

```mermaid
flowchart LR
    C1["📱 Client 1"] <--> H1
    C2["💻 Client 2"] <--> H2
    C3["📱 Client N"] <--> H3

    subgraph LOOP["Main thread: one asyncio event loop, no locks"]
        H1["handler() coroutine<br/>connection 1"]
        H2["handler() coroutine<br/>connection 2"]
        H3["handler() coroutine<br/>connection N"]
        BC["broadcast()<br/>queues frames, never waits"]
        SP["spawn()<br/>fire-and-forget tasks<br/>history, closing old connections"]
        Q[["db_jobs queue<br/>jobs in order"]]
        DW["db_worker()<br/>one job at a time"]
    end

    subgraph THREADS["Worker threads: asyncio.to_thread"]
        SQL["SQLite queries<br/>database.py"]
        SCR["scrypt password hashing"]
        DISK["reading and writing<br/>uploaded files"]
    end

    H1 & H2 & H3 -- "db_later(job)" --> Q
    Q --> DW
    DW -- "await" --> SQL
    SQL --> DB[("tcpmate.db")]
    H1 & H2 & H3 -. "await" .-> SCR
    H1 & H2 & H3 -. "await" .-> DISK
    DISK --> UP[("uploads/")]
    H1 & H2 & H3 --> BC
    H1 & H2 & H3 --> SP
    BC -- "frames to every receiver" --> C1 & C2 & C3
```

- **One process, one event loop.** The asyncio loop runs one `handler()` coroutine per connection.
  While one client waits for data, the loop serves the others. No thread per client, no locks.
- **The database never blocks the loop.** Every SQLite call goes through `db_later()` into one queue.
  A single **DB worker** takes jobs in order and runs each in a worker thread (`asyncio.to_thread`).
  Because jobs run in order, a history read always sees every message saved before it.
- **Other slow work is also moved off the loop:** scrypt password hashing (slow by design) and
  reading or writing uploaded files.
- **Sending never waits for slow clients.** `websockets.broadcast()` queues the frame for every socket and
  returns at once, so one slow phone cannot delay everyone else.
- **Fire-and-forget tasks** (sending history, closing an old connection) use `spawn()`, which keeps a
  reference so the task is not garbage-collected.

### 3.7 State: memory and SQLite

The server keeps the "hot" state in memory for speed, and mirrors everything that must survive a
restart into SQLite (written through the DB worker).

| In memory (`server.py`) | Meaning | Persisted in |
|---|---|---|
| `clients` | websocket → nickname, logged-in connections only | not stored: rebuilt as users connect |
| `known` | lower-case nickname → nickname, all registered users | `users` |
| `groups` | group → set of member names | `group_members` |
| `admins` | group → admin name | `group_admins` |
| `requests` | group → names waiting for approval | `group_requests` |
| `sessions` | SHA-256(token) → (nickname, expiry) | `sessions` |
| `blocks` | nickname → names they blocked | `blocks` |
| `pins` | chat key → pinned message id | `pins` |
| `archived` | nickname → archived chat keys | `archived` |
| `seen_at`, `avatars` | last-seen time, profile picture file id | `users` columns |
| `calls` | group → names in its voice call now | memory only: calls end with the server |
| `last_id` | newest message id; the next message gets `last_id + 1` | `MAX(messages.id)` |

On start-up, `main()` loads all of these from SQLite before opening the port.

### 3.8 Data model

The links below are logical: tables refer to users by nickname and to messages by id
(SQLite foreign keys are not declared).

```mermaid
erDiagram
    users {
        TEXT email PK "case ignored"
        TEXT nickname UK "case ignored"
        BLOB salt
        BLOB hash "scrypt"
        INTEGER last_seen "newest message id seen"
        REAL seen_at "last online time"
        TEXT avatar "file id or NULL"
    }
    messages {
        INTEGER id PK "chosen by the server"
        TEXT kind "chat, private or group"
        TEXT sender FK
        TEXT target "receiver or group, NULL = public"
        TEXT text
        REAL time
        TEXT file_id "uploads file, or NULL"
        INTEGER file_size
        TEXT file_type
        INTEGER edited
        INTEGER deleted
    }
    sessions {
        TEXT token_hash PK "SHA-256 of the token"
        TEXT nickname FK
        REAL expiry
    }
    group_members {
        TEXT grp PK
        TEXT nickname PK
    }
    group_admins {
        TEXT grp PK
        TEXT admin FK
    }
    group_requests {
        TEXT grp PK
        TEXT nickname PK
    }
    reactions {
        INTEGER msg_id PK
        TEXT nickname PK
        TEXT emoji PK
    }
    pins {
        TEXT grp PK "group, *public or @alice|bob"
        INTEGER msg_id FK
    }
    hidden {
        TEXT nickname PK
        INTEGER msg_id PK
    }
    blocks {
        TEXT blocker PK
        TEXT blocked PK
    }
    archived {
        TEXT nickname PK
        TEXT chat PK "public, @user or #group"
    }

    users ||--o{ messages : sends
    users ||--o{ sessions : "logs in with"
    users ||--o{ group_members : "is member"
    users ||--o{ group_admins : administers
    users ||--o{ group_requests : "asks to join"
    users ||--o{ reactions : reacts
    users ||--o{ hidden : hides
    users ||--o{ blocks : blocks
    users ||--o{ archived : archives
    messages ||--o{ reactions : has
    messages ||--o{ pins : "pinned as"
    messages ||--o{ hidden : "hidden by"
```

| Table | Primary key | Purpose |
|---|---|---|
| `users` | `email` | Account: unique email and nickname (case ignored), salt + scrypt hash, last seen, avatar |
| `messages` | `id` | Every public, private and group message; file metadata; edited / deleted flags |
| `group_members` | `(grp, nickname)` | Who is in which group; a group exists while it has members |
| `group_admins` | `grp` | Each group's admin |
| `group_requests` | `(grp, nickname)` | Join requests waiting for the admin |
| `reactions` | `(msg_id, nickname, emoji)` | One row per reaction |
| `pins` | `grp` | One pinned message per chat; key is the group name, `*public`, or `@alice\|bob` |
| `hidden` | `(nickname, msg_id)` | "Delete for me" and "clear chat" |
| `blocks` | `(blocker, blocked)` | Who blocked whom |
| `archived` | `(nickname, chat)` | Archived chats, synced to all of a user's devices |
| `sessions` | `token_hash` | Login sessions (SHA-256 of the token only) |

Indexes: `messages(kind, target)` for history queries, `messages(file_id)` for file downloads.
File bytes are not in the database: they live in `backend/uploads/<random id>`.

### 3.9 Frontend architecture

| File | Role |
|---|---|
| `index.html` | Static markup: login and sign-up forms, welcome page, three columns, dialogs, the logo (inline SVG) |
| `style.css` | Glass design, themes via CSS variables, responsive layout for phones |
| `app.js` | All behaviour, in sections: helpers, connection, messages, typing, chat list, chat info, profiles, server messages, themes, forms, file sharing, own profile, voice messages, voice calls, group calls |
| `bg3d.js` | Three.js 3D background; purely visual |
| `vendor/` | `three.module.min.js`, `RoomEnvironment.js` (MIT licence), served locally so no internet is needed |

How the client works:

- **One socket.** The page opens a WebSocket to the same host and port (`wss://` when the page is
  `https://`). If it drops, it shows "reconnecting", retries, then sends `resume` with its session token.
- **Event-driven rendering.** Each server message updates the page's state (conversations, users, groups,
  pins, ...) and redraws only the affected column.
- **Safe output.** User text is always inserted with `textContent`, never `innerHTML`, so a message like
  `<script>` is shown as text and never runs.
- **Browser storage** (personal, per device):

  | Key | Why |
  |---|---|
  | session token | A refresh logs back in without the password |
  | theme | Chosen colour theme |
  | `read:<me>` (`localStorage`) | Per-chat read marks, so unread counts survive a refresh |
  | `top:<me>` (`localStorage`) | Chats pinned to the top of the list |

### 3.10 Key flows

**Connect and log in**

```mermaid
sequenceDiagram
    participant B as Browser
    participant S as server.py
    participant D as DB worker + SQLite
    B->>S: TCP handshake (SYN, SYN-ACK, ACK), then TLS handshake with HTTPS
    B->>S: GET /
    S-->>B: index.html, style.css, app.js (send_static)
    B->>S: GET / with Upgrade: websocket
    S-->>B: 101 Switching Protocols (same TCP connection is now a WebSocket)
    B->>S: {"type":"login", email, password}
    Note over S: rate limit, then authenticate()<br/>scrypt runs in a worker thread
    S->>D: check password, save SHA-256 of the new token
    S-->>B: {"type":"welcome", name, token}
    S-->>B: users, groups, requests, blocked, archived
    S->>D: load history
    D-->>S: recent and offline messages
    S-->>B: {"type":"history", messages}, then pins
```

**Send a message (three delivery types)**

```mermaid
sequenceDiagram
    participant A as alice
    participant S as server.py
    participant D as SQLite
    participant B as bob
    A->>S: {"type":"private", "to":"bob", "text":"hi"}
    Note over S: checks: logged in, rate limit, text 1-500,<br/>bob exists, not blocked
    S->>S: id = last_id + 1
    S->>D: save message (db_later)
    S-->>B: {"type":"private", "id":42, "sender":"alice", ...} if online
    S-->>A: same message (her own copy)
    Note over S,B: public = broadcast to every logged-in socket<br/>private = unicast to receiver and sender, stored if offline<br/>group = multicast to the members' sockets only
```

**Share a file** (voice messages use exactly this path: the recording is uploaded as a file)

```mermaid
sequenceDiagram
    participant A as Sender browser
    participant S as server.py
    participant O as Other browsers
    A->>S: {"type":"file_start", name, size, to}
    Note over S: size up to 5 MB?<br/>allowed to post in that chat?
    S-->>A: {"type":"upload_ready"}
    loop every 32 KB piece
        A->>S: binary frame
    end
    Note over S: never more bytes than announced<br/>type from the first bytes (magic number)<br/>saved as uploads/random-id
    S-->>A: normal message with "file": {id, size, image, audio}
    S-->>O: same message
    O->>S: GET /files/id?token=...
    S-->>O: 200 or 206 (Range), only if they may read that chat, else 403
```

**Drop and reconnect**

```mermaid
sequenceDiagram
    participant B as bob's browser
    participant S as server.py
    participant D as SQLite
    S->>B: ping (every 20 s)
    Note over B: Wi-Fi lost, no pong
    Note over S: no pong within 20 s: close<br/>leave(): "bob left", last seen saved
    Note over S,D: messages sent meanwhile are stored
    B->>S: Wi-Fi back: new TCP + WebSocket connection
    B->>S: {"type":"resume", token}
    S-->>B: {"type":"welcome"}
    D-->>S: messages bob missed
    S-->>B: {"type":"history"} fills the gap
```

**Voice call** (signalling through the server, audio peer to peer)

```mermaid
sequenceDiagram
    participant A as alice
    participant S as server.py
    participant B as bob
    A->>S: call offer (SDP)
    S->>B: offer (sender: alice), bob's phone rings
    B->>S: answer (SDP)
    S->>A: answer
    Note over A,B: audio: WebRTC over UDP, directly between the browsers (the server is not in the path)
    A->>S: hangup
    S->>B: hangup
```

Group calls use a **mesh**: each newcomer sends an offer to every member already in the call.

**Join a group** (admin approval)

```mermaid
sequenceDiagram
    participant B as bob
    participant S as server.py
    participant A as alice (admin)
    participant G as group members
    B->>S: {"type":"group_join", "group":"cn"}
    S->>S: store the request (group_requests)
    S-->>A: {"type":"requests"}: bob asked to join cn
    A->>S: {"type":"group_approve", "group":"cn", "name":"bob"}
    S-->>B: history of cn
    S-->>G: updated groups list
```

---

## 4. Security model

| Threat | Defence |
|---|---|
| A modified client sends forbidden requests | **The server checks every request**: login, membership, admin rights, ownership (edit / delete), `can_read()` for reactions, pins and downloads |
| Impersonation | The server fills in `sender` itself; the client never chooses its name in a message |
| Stolen database file | Passwords: random salt + **scrypt** (slow on purpose), compared with `hmac.compare_digest` (no timing leak). Sessions: only SHA-256 of the token is stored |
| Password guessing / flooding | 5 requests per 5 s per connection; typing is capped at 1 per second |
| Memory exhaustion | 16 KB JSON frames, 64 KB binary frames, 5 MB files, 500-character messages, upload dropped if bigger than announced |
| Cross-site scripting (XSS) | User text only via `textContent`; uploads served with `nosniff`, and only images and audio inline (everything else as a download) |
| Path traversal (`/../server.py`) | Static files from a fixed whitelist; uploads stored under random 22-character ids, never the user's file name |
| SQL injection | `?` placeholders in every query |
| Sniffing on Wi-Fi | HTTPS / WSS with TLS 1.2 or newer (`make_cert.py`); the microphone is only available on secure pages |
| Reading other people's files | `/files/<id>` needs a valid session token **and** permission to read that chat (403 otherwise) |
| Unwanted contact | Blocking: no private messages, typing or calls from a blocked user |

---

## 5. Reliability

| Mechanism | How |
|---|---|
| **TCP** | Ordered, reliable delivery inside one connection |
| **Heartbeat** | Server pings every 20 s; no pong within 20 s → connection closed, user shown as left |
| **Clean disconnects** | `leave()` runs in `finally` for every kind of disconnect: online list, last seen, calls |
| **Auto-reconnect** | The page retries and sends `resume` with its token; the server closes a stale connection of the same user (close code 4000) |
| **Offline messages** | Everything is stored; history at login brings what was missed (100 public, 200 private, 200 group) |
| **No duplicates** | Every message has a server-chosen id; the page skips ids it already has |
| **Restart-safe** | Users, groups, admins, requests, sessions, pins, blocks and archives are reloaded from SQLite |

---

## 6. Message protocol (JSON over WebSocket)

| Direction | Message |
|-----------|---------|
| client → server | `{"type":"register","email":"a@x.com","nickname":"alice","password":"..."}` |
| client → server | `{"type":"login","email":"a@x.com","password":"..."}` |
| client → server | `{"type":"chat","text":"hello"}` (public) |
| client → server | `{"type":"private","to":"bob","text":"hi"}` |
| client → server | `{"type":"group_create","group":"cn"}` (also `group_join`, `group_leave`). `group_join` is only a **request**: the admin must approve it |
| client → server | `{"type":"group_msg","group":"cn","text":"hi all"}` |
| server → client | `{"type":"private","sender":"alice","to":"bob","text":"hi","time":...}` (to both) |
| server → client | `{"type":"group_msg","group":"cn","sender":"alice","text":"hi all","time":...}` (members only) |
| server → client | `{"type":"groups","groups":{"cn":["alice","bob"]}}` |
| client → server | `{"type":"typing","to":"public"}` (or `"@bob"`, `"#cn"`; max 1 per second, never answered) |
| client → server | `{"type":"resume","token":"..."}` (log back in after a reconnect) |
| client → server | `{"type":"block","name":"bob"}` / `{"type":"unblock","name":"bob"}` → server answers `{"type":"blocked","names":["bob"]}` (only to you) |
| client → server | `{"type":"archive","chat":"@bob"}` / `{"type":"unarchive",...}` (chat: `public`, `@user` or `#group`) → server answers `{"type":"archived","chats":["@bob"]}` (only to you; also sent at login, so every device shows the same Archived tab) |
| client → server | `{"type":"react","id":42,"emoji":"👍"}` (toggle; only 👍 ❤️ 😂 😮 😢 🙏) → to everyone in that chat: `{"type":"reactions","id":42,"reactions":{"👍":["alice"]}}` |
| client → server | `{"type":"pin","chat":"#cn","id":42}` / `{"type":"unpin","chat":"#cn"}` (chat: `"public"`, `"@bob"` or `"#cn"`) → to everyone in that chat: `{"type":"pinned","chat":"#cn","message":{...} or null}` (private: each person gets `"@<the other>"`) |
| client → server | `{"type":"edit","id":42,"text":"new text"}` (own text messages) → `{"type":"edited","id":42,"text":"..."}`; history messages carry `"edited":true` |
| client → server | `{"type":"delete","id":42,"everyone":true}` (own message, for all; its file is removed) → `{"type":"deleted","id":42}` |
| client → server | `{"type":"delete","id":42,"everyone":false}` (any message you can see, for you only) → `{"type":"hidden","ids":[42]}` |
| client → server | `{"type":"clear","chat":"@bob"}` (or `"public"`, `"#cn"`: delete a whole chat for you) → `{"type":"cleared","chat":"@bob"}` |
| client → server | `{"type":"change_password","old":"...","new":"..."}` → `{"type":"password_changed"}`; your other devices are logged out |
| client → server | `{"type":"file_start","to":"avatar",...}` + binary frames: profile picture (max 1 MB, PNG/JPEG/GIF/WebP by its bytes); `{"type":"avatar_remove"}` |
| server → client | `users` also has `"seen":{"bob":1765600000.0}` (when offline users were last online) and `"avatars":{"bob":"<file id>"}` |
| client → server | `{"type":"group_add","group":"cn","name":"bob"}` / `{"type":"group_kick",...}` (**admin only**: the creator; `groups` also carries `"admins":{"cn":"alice"}`) |
| client → server | `{"type":"group_approve","group":"cn","name":"bob"}` / `{"type":"group_decline",...}` (**admin only**, and only for someone who asked) |
| server → client | `{"type":"requests","pending":{"cn":["bob"]},"mine":["net"]}` (sent to each user: requests waiting for them as admin, and their own) |
| client → server | `{"type":"logout"}` (the server deletes this session token and answers `logged_out`; the connection stays open for a new login) |
| server → client | `{"type":"welcome","name":"alice","token":"..."}` |
| server → client | `{"type":"typing","sender":"alice","chat":"@alice"}` (chat as the receiver sees it) |
| server → client | `{"type":"logged_out","text":"Session expired, please log in"}` (resume failed) |
| server → client | `{"type":"history","messages":[...],"last_seen":41}` (after login/reconnect/join; same shapes as live messages; id > last_seen = new) |
| server → client | every `chat` / `private` / `group_msg` now has an `"id"` (the page uses it to skip duplicates) |
| server → client | `{"type":"chat","sender":"alice","text":"hello","time":1765600000.0}` |
| server → client | `{"type":"system","text":"alice joined"}` |
| server → client | `{"type":"users","users":["alice","bob"],"everyone":["alice","bob","carol"]}` (online now / all registered: the rest are offline) |
| server → client | `{"type":"error","text":"Nickname already taken"}` |
| client → server | `{"type":"file_start","name":"notes.pdf","size":81234,"to":"public"}` (or `"@bob"`, `"#cn"`) |
| server → client | `{"type":"upload_ready"}` (then the client sends the bytes) |
| client → server | **binary** frames of 32 KB with the file bytes; the last byte makes the server save and post it |
| server → client | a normal `chat` / `private` / `group_msg` whose `text` is the file name, plus `"file":{"id":"...","size":81234,"image":true/false,"audio":true/false}` (type decided by the file's first bytes) |
| client → server | **voice message**: the page records with the microphone and sends it exactly like a file (`file_start` + binary frames), named `Voice message 12s.webm`; `"audio":true` shows a player. `GET /files/<id>` supports `Range: bytes=...` (`206 Partial Content`) for audio players |
| both | **voice call** (1-to-1): `{"type":"call","what":"offer"\|"answer"\|"hangup","to":"bob","sdp":"..."}` → the other person gets `{"type":"call","what":...,"sender":"alice","sdp":"..."}`. The server only relays these; the audio goes straight between the two browsers (WebRTC, UDP). Offline or blocked: the caller gets `hangup` with a `reason`. LAN only (no STUN/TURN server); needs HTTPS for the microphone |
| both | **group voice call** (mesh: one WebRTC connection between every two people): `{"type":"group_call","what":"join"\|"leave","group":"cn"}` → the group's members online get `{"type":"group_call","group":"cn","members":["alice","bob"]}` (also at login for calls going on). The newcomer sends a `call` offer with `"group":"cn"` to each member; they answer automatically. Disconnecting or leaving the group leaves its call. Best for up to ~6 people |
| HTTP GET | `/files/<id>?token=<session token>`: the file, only for people allowed to read that chat (403 otherwise) |

---

## 7. Limits

- JSON text frame: 16 KB max (a call offer is ~2-6 KB) (bigger closes the connection); binary frame: 64 KB max
- Files: 1 byte to 5 MB, one upload at a time per connection, more bytes than announced = upload dropped.
  Names are cleaned (no `/ \ : * ? " < > |`, max 100 chars); stored under a random id, never the user's name.
  Only PNG/JPEG/GIF/WebP (checked by their first bytes) are shown inline; everything else downloads
- Chat text: 500 characters; nickname: 1–20 letters, digits or `_`; password: 8–64 characters
- Email: must look like `name@domain.tld` (max 254); email and nickname are each unique (case ignored)
- Rate: 5 requests (chat or login) per 5 seconds per connection
- One login per account at a time
- Up to 50 groups; group names are any 1–20 characters except `*` and `|` (case ignored)
- Groups are stored in SQLite (`group_members`) and survive a restart
- Session tokens last 12 hours and are saved in SQLite (only their SHA-256), so a server restart keeps everyone logged in
- History at login: last 100 public, 200 private, 200 group messages. Everything is stored (no automatic deletion)
- Private messages go to any registered user; offline ones get them at their next login

---

## 8. Testing

```
python tests/smoke_test.py
```

Starts its own server on port 8799 with a temporary database (your real
server and accounts are not touched) and checks every feature. Prints
`ALL TESTS PASSED`.

### Phase 6: 10 users at once

```
python tests/load_test.py
```

Own server on port 8797 (temporary database), with the **real** limits. 10 users connect at the same
time and use broadcast, private, group, a 1 MB file and a dropped connection. It checks that every
message reaches exactly the right people, once, in order, and prints the delivery time. A run on
the development PC (about 25 s, most of it waiting to stay under the rate limit):

| Check | Result |
|---|---|
| 10 TCP connections + register at once | 0.5 s, everyone sees 10 online |
| Broadcast: 50 messages → 500 deliveries | 500/500, 0 lost, 0 twice, in order, avg 3.7 ms |
| Unicast: 10 private messages | each only to sender + receiver, avg 2.2 ms |
| Multicast: 20 group messages → 200 deliveries | 200/200, 0 lost, 0 twice, in order, avg 4.0 ms |
| 1 MB file: upload + 10 parallel HTTP downloads | 0.1 s + 0.2 s, all byte-identical (SHA-256) |
| Drop TCP, miss 4 messages, resume | all 4 delivered from history |
| Errors / rate-limit refusals | 0 |

For the real-device part, open the app on 2–3 phones/laptops on the same Wi-Fi at the same time.

---

## 9. Project structure

```
tcpmate/
├── backend/
│   ├── server.py         HTTP + WebSocket server: every rule, all routing (asyncio)
│   ├── database.py       every SQL statement and password hashing (SQLite)
│   ├── make_cert.py      makes a self-signed TLS certificate for HTTPS / WSS
│   ├── tcpmate.db        the database (created on first start)
│   ├── uploads/          shared files, under random ids
│   └── cert.pem, key.pem only after make_cert.py (keep key.pem private)
├── frontend/
│   ├── index.html        page structure, forms, dialogs, logo
│   ├── style.css         glass design, themes, phone layout
│   ├── app.js            all client behaviour
│   ├── bg3d.js           3D background (Three.js)
│   └── vendor/           three.module.min.js, RoomEnvironment.js (MIT licence)
├── tests/
│   ├── smoke_test.py     every feature
│   └── load_test.py      phase 6: 10 users at once
├── requirements.txt      websockets, cryptography
├── README.md
└── VIVA.md               viva questions and answers
```

---

## 10. Design decisions

| Decision | Why |
|---|---|
| **TCP** (not UDP) for chat | Every message must arrive, once, in order. TCP guarantees this; browsers cannot open raw TCP or UDP sockets anyway |
| **WebSocket** (not polling) | One open connection, full-duplex: the server pushes new messages instantly, with no repeated requests |
| **One port for HTTP and WebSocket** | A WebSocket starts as an HTTP request, so one server and one firewall rule serve both |
| **asyncio** (not one thread per client) | Idle connections cost almost nothing; no locks are needed because only one coroutine runs at a time |
| **One DB worker** | SQLite allows one writer; one ordered queue avoids "database is locked" and keeps reads consistent with earlier writes |
| **Server-chosen message ids** | The live message and its stored copy share an id, so reconnects and history never show duplicates |
| **WebRTC for calls** | Voice needs low delay and can lose a packet; UDP peer-to-peer fits. The server only introduces the peers |
| **Mesh for group calls** | No media server needed; fine for small groups (about 6 people) |
| **Personal preferences in the browser** | Read marks and chats pinned to the top are per device; anything shared (archive, pins, groups) goes through the server |

---

## 11. Known limitations

- **LAN only.** The server has a private IP behind the router's NAT. Reaching it from the internet needs a
  tunnel, port forwarding or a cloud server. Voice calls have no STUN/TURN server, so they also stay on the LAN.
- **Self-signed certificate:** browsers warn once; a public site would use a CA-signed certificate and a domain name.
- **SQLite:** one writer at a time; fine for a class or office, not for thousands of users.
- **Uploads** are held in memory while they arrive (max 5 MB each), and there is no total disk quota.
- **Group lists** are sent to everyone on each change; per-user lists would be needed for hundreds of groups.
- **Read marks and pinned-to-top chats** are kept per browser and do not sync between devices.
- **Group calls** use a mesh, so each person's upload grows with every extra participant.
