"""TCPMate server, phase 5: register/login/resume, public/private/group chat, typing,
chat history and offline messages (stored in SQLite), file sharing.

One port does two jobs:
  - plain HTTP GET  -> sends the frontend files, and shared files (/files/<id>?token=...)
  - HTTP Upgrade    -> becomes a WebSocket used for chat (JSON text frames) and uploads (binary frames)
"""
import asyncio
import hashlib
import json
import mimetypes
import re
import secrets
import ssl
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, quote

from websockets.asyncio.server import broadcast, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

import database

HOST = "0.0.0.0"          # listen on every network card, so other devices can connect
PORT = 8765
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
STATIC = {"/": "index.html", "/index.html": "index.html",
          "/app.js": "app.js", "/style.css": "style.css", "/bg.jpg": "bg.jpg",
          "/bg3d.js": "bg3d.js",                                   # 3D background (Three.js, MIT licence)
          "/vendor/three.module.min.js": "vendor/three.module.min.js",
          "/vendor/RoomEnvironment.js": "vendor/RoomEnvironment.js"}

MAX_FRAME = 64 * 1024     # bytes; bigger WebSocket frames close the connection (file chunks are 32 KB)
MAX_JSON = 16 * 1024      # text (JSON) frames stay small (a voice call offer is ~2-6 KB); only file chunks may be bigger
MAX_FILE = 5 * 1024 * 1024    # 5 MB per shared file
MAX_AVATAR = 1024 * 1024      # 1 MB per profile picture
UPLOADS = Path(__file__).resolve().parent / "uploads"   # shared files, stored under random ids
CERT = Path(__file__).resolve().parent / "cert.pem"     # made by make_cert.py: with both files we serve HTTPS/WSS
KEY = CERT.with_name("key.pem")                          # PRIVATE key: never share it
MAX_TEXT = 500            # characters in one chat message
MAX_NAME = 20            # nickname length
MAX_EMAIL = 254           # longest valid email address
# shortcut: only checks the email's shape, not that it exists; send a confirmation email if that matters
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MIN_PASS, MAX_PASS = 8, 64
# shortcut: per-connection limit, a guesser can reconnect; add a per-name/IP lockout if exposed beyond the LAN
RATE_COUNT, RATE_WINDOW = 5, 5.0   # at most 5 requests per 5 seconds

MAX_GROUPS = 50
TEXT_ERROR = f"Message must be 1-{MAX_TEXT} chars"
TYPING_GAP = 1.0          # at most one "typing" signal per second per connection; extras are dropped
TOKEN_LIFE = 12 * 3600    # a session token lets a dropped connection log back in for 12 hours

clients = {}              # websocket -> name  (only logged-in users)
# group name -> set of member names. Members are names, not sockets, so membership survives a disconnect.
# Loaded from SQLite at start; every change is also written to SQLite, so groups survive a restart.
groups = {}
known = {}                # lower-case nickname -> nickname, for every registered user (offline messages)
last_id = 0               # id of the newest message; each new message gets last_id + 1
# sha256(token) -> (name, expiry time). Given out on login; "resume" with it after a reconnect,
# no password needed. Also saved in SQLite (sessions table), so logins survive a server restart.
sessions = {}
blocks = {}               # nickname -> set of nicknames they blocked (loaded from SQLite)
pins = {}                 # pin key -> pinned message id: "cn" (group), "*public", "@alice|bob" (private)
admins = {}               # group -> its admin (the creator); only the admin adds and removes people
requests = {}             # group -> people who asked to join, waiting for the admin's answer
seen_at = {}              # nickname -> time they last went offline (for "last seen")
avatars = {}              # nickname -> file id of their profile picture
calls = {}                # group -> names in its voice call now (memory only: calls end with the server)
archived = {}             # nickname -> chat keys they archived ("public", "@bob", "#cn"), synced to all their devices
REACTIONS = ("👍", "❤️", "😂", "😮", "😢", "🙏")   # the only reactions the server accepts
background = set()        # running background tasks; asyncio only keeps weak references to tasks
db_jobs = asyncio.Queue() # database work for the single database worker (see db_worker)


async def process_request(connection, request):
    """Plain HTTP requests: shared files or frontend files. Returns None for the WebSocket upgrade."""
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None
    path, _, query = request.path.partition("?")
    if path.startswith("/files/"):
        return await send_file(connection, path[len("/files/"):], query, request.headers)
    return send_static(connection, path)


def send_static(connection, path):
    """Serve a frontend file."""
    if path not in STATIC:  # whitelist: the client can never ask for other files
        return connection.respond(HTTPStatus.NOT_FOUND, "Not found\n")
    body = (FRONTEND / STATIC[path]).read_bytes()
    ctype = mimetypes.guess_type(STATIC[path])[0]
    if ctype.startswith("text/"):       # charset only makes sense for text, not for the image
        ctype += "; charset=utf-8"
    headers = Headers([("Content-Type", ctype), ("Content-Length", str(len(body)))])
    return Response(200, "OK", headers, body)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def session_user(token):
    """Nickname for a valid session token, else None."""
    session = sessions.get(token_hash(token)) if isinstance(token, str) else None
    return session[0] if session and session[1] > time.time() else None


async def send_file(connection, fid, query, request_headers):
    """HTTP GET /files/<id>?token=...: only for a logged-in user who may read the chat it was sent to."""
    user = session_user(parse_qs(query).get("token", [None])[0])
    if user is None:
        return connection.respond(HTTPStatus.FORBIDDEN, "Log in first\n")
    info = await db_later(database.file_info, fid) if re.fullmatch(r"[\w-]{22}", fid) else None
    is_avatar = info is None and fid in avatars.values()
    if is_avatar:                       # a profile picture: every logged-in user may see it
        info = ("chat", "", None, None, "avatar")
    if info is None:
        return connection.respond(HTTPStatus.NOT_FOUND, "Not found\n")
    kind, sender, target, ftype, fname = info
    if not can_read(user, kind, sender, target):
        return connection.respond(HTTPStatus.FORBIDDEN, "Not your chat\n")
    try:
        body = await asyncio.to_thread((UPLOADS / fid).read_bytes)   # disk read off the event loop
    except FileNotFoundError:
        return connection.respond(HTTPStatus.NOT_FOUND, "Not found\n")
    if is_avatar:
        ftype = image_type(body)
    # Images and audio (checked by their bytes) may show in the page. Everything else is a download
    # ("attachment"), and nosniff stops the browser guessing: an uploaded .html can never run here.
    headers = Headers([
        ("Content-Type", ftype or "application/octet-stream"),
        ("Content-Disposition", f"{'inline' if ftype else 'attachment'}; filename*=UTF-8''{quote(fname)}"),
        ("X-Content-Type-Options", "nosniff"),
        ("Cache-Control", "private, max-age=86400"),     # a file id never changes, so caching is safe
        ("Accept-Ranges", "bytes"),
    ])
    # Range request ("bytes=0-1023"): audio players (Safari above all) fetch media in parts
    wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", request_headers.get("Range", ""))
    if wanted and (wanted[1] or wanted[2]):
        last = len(body) - 1
        if wanted[1]:
            start, end = int(wanted[1]), min(int(wanted[2] or last), last)
        else:                                            # "bytes=-500": the last 500 bytes
            start, end = max(len(body) - int(wanted[2]), 0), last
        if start > end:
            return Response(416, "Range Not Satisfiable", Headers([("Content-Range", f"bytes */{len(body)}"),
                                                                   ("Content-Length", "0")]), b"")
        headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
        headers["Content-Length"] = str(end - start + 1)
        return Response(206, "Partial Content", headers, body[start:end + 1])
    headers["Content-Length"] = str(len(body))
    return Response(200, "OK", headers, body)


def can_read(user, kind, sender, target):
    """May `user` see a message of this chat? Public: everyone; private: the two; group: members."""
    return (kind == "chat"
            or (kind == "private" and user.lower() in (sender.lower(), target.lower()))
            or (kind == "group" and user in groups.get(target, ())))


def chat_sockets(kind, sender, target):
    """Sockets online now that see messages of this chat."""
    if kind == "chat":
        return list(clients)
    if kind == "private":
        return [w for w in (find_socket(sender), find_socket(target)) if w is not None]
    return [w for w, n in clients.items() if n in groups.get(target, ())]


async def react(name, msg):
    """Toggle a reaction on a message the user may read; everyone in that chat gets the new counts."""
    mid, emoji = msg.get("id"), msg.get("emoji")
    if not isinstance(mid, int) or isinstance(mid, bool) or emoji not in REACTIONS:
        return "Bad reaction"
    rows = await db_later(database.message_rows, [mid])
    if not rows or not can_read(name, *rows[0][1:4]):     # row[1:4] = kind, sender, target
        return "No such message"
    now = await db_later(database.toggle_reaction, mid, name, emoji)
    broadcast(chat_sockets(*rows[0][1:4]), pack(type="reactions", id=mid, reactions=now))
    return None


def pin_key(kind, sender, target):
    """Where a chat's pin is stored. "*" and "|" cannot appear in group names, so keys never clash."""
    if kind == "group":
        return target
    if kind == "chat":
        return "*public"
    return "@" + "|".join(sorted((sender, target), key=str.lower))   # the same for both people


def send_pinned(kind, sender, target, row):
    """Tell everyone in the chat its new pin (row=None: unpinned). Each gets the chat key as they see it."""
    message = as_event(row) if row else None
    if kind == "private":
        for me, other in ((sender, target), (target, sender)):
            broadcast([w for w in (find_socket(me),) if w], pack(type="pinned", chat="@" + other, message=message))
    else:
        key = "public" if kind == "chat" else "#" + target
        broadcast(chat_sockets(kind, sender, target), pack(type="pinned", chat=key, message=message))


async def pin(name, kind, msg):
    """Pin (or unpin) one message in a chat: "public", "@user" or "#group".
    Anyone who may read the chat may; everyone in it sees the pin."""
    chat = msg.get("chat")
    if chat is None and isinstance(msg.get("group"), str):   # older pages send {"group": "cn"}
        chat = "#" + msg["group"]
    if chat == "public":
        ckind, other = "chat", None
    elif isinstance(chat, str) and chat[:1] == "@" and known.get(chat[1:].lower()) not in (None, name):
        ckind, other = "private", known[chat[1:].lower()]
    elif isinstance(chat, str) and chat[:1] == "#" and clean_group(chat[1:]):
        ckind, other = "group", chat[1:].lower()
        if name not in groups.get(other, ()):
            return "You are not in this group"
    else:
        return "Unknown chat"
    row = None
    if kind == "pin":
        row = await one_message(msg.get("id"))
        # the message must really belong to this chat (never trust the client), and not be deleted
        same = row is not None and not row[10] and row[1] == ckind and (
            ckind == "chat"
            or (ckind == "group" and row[3] == other)
            or (ckind == "private" and {row[2].lower(), row[3].lower()} == {name.lower(), other.lower()}))
        if not same:
            return "You can only pin a message of this chat"
    sender, target = (name, other) if ckind == "private" else (None, other)
    key = pin_key(ckind, sender, target)
    if row:
        pins[key] = row[0]
    else:
        pins.pop(key, None)
    db_later(database.set_pin, key, row[0] if row else None)
    send_pinned(ckind, sender, target, row)
    return None


async def one_message(mid):
    """The stored row of message `mid`, or None (also for an id that is not a number)."""
    if not isinstance(mid, int) or isinstance(mid, bool):
        return None
    rows = await db_later(database.message_rows, [mid])
    return rows[0] if rows else None


async def edit(name, msg):
    """Change the text of my own message; everyone in that chat gets the new text."""
    text = clean_text(msg.get("text"))
    if text is None:
        return TEXT_ERROR
    row = await one_message(msg.get("id"))
    if row is None or row[2] != name or row[6] or row[10]:   # row: 2 sender, 6 file id, 10 deleted
        return "You can only edit your own text messages"
    db_later(database.edit_message, row[0], text)
    broadcast(unblocked(chat_sockets(*row[1:4]), name), pack(type="edited", id=row[0], text=text))
    return None


async def delete(ws, name, msg):
    """everyone=True: my own message is deleted for all (file too). Otherwise: hidden for me only."""
    row = await one_message(msg.get("id"))
    if row is None or not can_read(name, *row[1:4]):
        return "No such message"
    mid, kind, sender, target = row[:4]
    if msg.get("everyone") is not True:
        db_later(database.hide, name, [mid])
        await ws.send(pack(type="hidden", ids=[mid]))
        return None
    if sender != name:
        return "You can only delete your own messages for everyone"
    if row[10]:
        return None                                       # already deleted
    db_later(database.delete_message, mid)
    if row[6]:
        spawn(asyncio.to_thread((UPLOADS / row[6]).unlink, True))   # True = missing_ok
    broadcast(chat_sockets(kind, sender, target), pack(type="deleted", id=mid))
    key = pin_key(kind, sender, target)
    if pins.get(key) == mid:                             # a deleted message cannot stay pinned
        pins.pop(key)
        db_later(database.set_pin, key, None)
        send_pinned(kind, sender, target, None)
    return None


async def clear(ws, name, msg):
    """Delete a whole chat for me: "public", "@user" or "#group". Others keep their messages."""
    chat = msg.get("chat")
    if chat == "public":
        kind, other, key = "chat", None, "public"
    elif isinstance(chat, str) and chat[:1] == "@" and chat[1:].lower() in known:
        other = known[chat[1:].lower()]
        kind, key = "private", "@" + other
    elif isinstance(chat, str) and chat[:1] == "#" and clean_group(chat[1:]):
        other = chat[1:].lower()
        kind, key = "group", "#" + other
    else:
        return "Unknown chat"
    await db_later(database.hide_chat, name, kind, other)
    await ws.send(pack(type="cleared", chat=key))
    return None


def my_pins(name, group_names):
    """{pin key: chat key as this user sees it} for every pin this user may see."""
    keys = {g: "#" + g for g in group_names}
    keys["*public"] = "public"
    for key in pins:
        if key.startswith("@"):
            a, b = key[1:].split("|")
            if name in (a, b):
                keys[key] = "@" + (b if name == a else a)
    return keys


async def send_pins(ws, keys):
    """Tell this user the pinned messages of these chats (after login or joining a group)."""
    wanted = {pins[k]: chat for k, chat in keys.items() if k in pins}
    for row in await db_later(database.message_rows, list(wanted)):
        try:
            await ws.send(pack(type="pinned", chat=wanted[row[0]], message=as_event(row)))
        except ConnectionClosed:
            return


def image_type(data):
    """Image type from the first bytes (the "magic number"), never from the user's file name."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def audio_type(data):
    """Audio type from the first bytes. Browsers record WebM (Chrome, Firefox) or MP4 (Safari)."""
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    return None


def clean_filename(value):
    """A file name that is safe to show: no path parts or control characters, at most 100 chars.
    It is only shown to people; on disk the file is stored under a random id."""
    if not isinstance(value, str):
        return None
    name = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", value).strip(" .")[-100:]
    return name or None


def chat_target(name, to):
    """Where a file goes: ("chat" | "private" | "group", target, None) or (None, None, error).
    The same rules as text messages."""
    if to == "public":
        return "chat", None, None
    if isinstance(to, str) and to.startswith("@"):
        user = known.get(to[1:].lower())
        if user is None:
            return None, None, "No such user"
        if user == name:
            return None, None, "You cannot message yourself"
        error = block_error(name, user)
        return ("private", user, None) if error is None else (None, None, error)
    if isinstance(to, str) and to.startswith("#"):
        group = clean_group(to[1:])
        group = group.lower() if group else None
        if group not in groups:
            return None, None, "No such group"
        if name not in groups[group]:
            return None, None, "You are not in this group"
        return "group", group, None
    return None, None, "Unknown chat"


def unblocked(sockets, sender):
    """Drop the sockets of users who blocked `sender`."""
    return [w for w in sockets if sender not in blocks.get(clients.get(w), ())]


def block_error(name, other):
    """Private chat is refused in both directions when one of the two blocked the other."""
    if other in blocks.get(name, ()):
        return f"You blocked {other}. Unblock them to send messages"
    if name in blocks.get(other, ()):
        return f"You cannot message {other}"
    return None


def receivers(ws, kind, target):
    """Sockets that get a message right now: everyone, the two people, or the group members online."""
    if kind == "chat":
        return list(clients)
    if kind == "private":
        return [w for w in (find_socket(target), ws) if w is not None]
    return [w for w, n in clients.items() if n in groups.get(target, ())]


async def finish_upload(ws, name, upload):
    """All bytes are in: store the file under a random id and post it like a message."""
    if upload["to"] == "avatar":
        await save_avatar(ws, name, bytes(upload["data"]))
        return
    kind, target, error = chat_target(name, upload["to"])   # again: membership may have changed meanwhile
    if error:
        await ws.send(pack(type="error", text=error))
        return
    data = bytes(upload["data"])
    fid = secrets.token_urlsafe(16)     # 22 random characters: the user's file name never touches the disk path
    # shortcut: no total disk quota, only 5 MB per file; add one (or delete old files) before real use
    await asyncio.to_thread((UPLOADS / fid).write_bytes, data)
    post(kind, name, target, upload["name"], receivers(ws, kind, target),
         file=(fid, len(data), image_type(data) or audio_type(data)))


async def save_avatar(ws, name, data):
    """A new profile picture: must really be an image (checked by its bytes, not its name)."""
    if image_type(data) is None:
        await ws.send(pack(type="error", text="Profile picture: PNG, JPEG, GIF or WebP only"))
        return
    fid = secrets.token_urlsafe(16)
    await asyncio.to_thread((UPLOADS / fid).write_bytes, data)
    old = avatars.get(name)
    avatars[name] = fid
    db_later(database.set_avatar, name, fid)
    if old:
        spawn(asyncio.to_thread((UPLOADS / old).unlink, True))   # True = missing_ok
    send_users()                        # everyone's page shows the new picture


async def change_password(name, token, msg):
    """Needs the current password. Afterwards only this device stays logged in."""
    old, new = msg.get("old"), msg.get("new")
    if not isinstance(new, str) or not MIN_PASS <= len(new) <= MAX_PASS:
        return f"New password: {MIN_PASS}-{MAX_PASS} characters"
    if not isinstance(old, str) or len(old) > MAX_PASS:
        return "Wrong current password"
    if not await db_later(database.change_password, name, old, new):   # scrypt runs in the worker thread
        return "Wrong current password"
    keep = token_hash(token)
    for h in [h for h, (n, _) in sessions.items() if n == name and h != keep]:
        del sessions[h]
    db_later(database.delete_other_sessions, name, keep)
    return None


def pack(**msg):
    return json.dumps(msg)


def spawn(coro):
    """Run a coroutine in the background (and keep a reference so it is not garbage-collected)."""
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)


async def db_worker():
    """The one place where messages and groups are written. Jobs run one at a time, in the order
    they were queued, in a worker thread: the event loop never waits for the disk, and a history
    read always sees every message saved before it."""
    while True:
        func, args, result = await db_jobs.get()
        try:
            result.set_result(await asyncio.to_thread(func, *args))
        except Exception as e:          # report it; one bad job must not stop the worker
            print("database error:", e)
            result.set_exception(e)


def db_later(func, *args):
    """Queue a database job. Returns a future: await it for the result, or ignore it for a write."""
    result = asyncio.get_running_loop().create_future()
    db_jobs.put_nowait((func, args, result))
    return result


def as_event(row, reactions=None):
    """A message row (id, kind, sender, target, text, time, file_id, file_size, file_type, edited, deleted)
    -> the JSON the client gets, live or from history. For a file, text is the file name."""
    mid, kind, sender, target, text, sent, fid, fsize, ftype, edited, deleted = row
    if kind == "private":
        event = dict(type="private", id=mid, sender=sender, to=target, text=text, time=sent)
    elif kind == "group":
        event = dict(type="group_msg", id=mid, group=target, sender=sender, text=text, time=sent)
    else:
        event = dict(type="chat", id=mid, sender=sender, text=text, time=sent)
    if deleted:
        event["deleted"] = True                     # text is "" and the file is gone
        return event
    if edited:
        event["edited"] = True
    if fid:
        event["file"] = {"id": fid, "size": fsize, "image": (ftype or "").startswith("image/"),
                         "audio": (ftype or "").startswith("audio/")}   # voice messages play in the page
    if reactions:
        event["reactions"] = reactions              # {emoji: [nicknames]}
    return event


def post(kind, sender, target, text, to_sockets, file=(None, None, None)):
    """Give a message the next id, store it (in the background) and send it to the receivers online now.
    Offline receivers get it later from the history sent at login. file = (id, size, image type)."""
    global last_id
    last_id += 1
    row = (last_id, kind, sender, target, text, time.time(), *file, 0, 0)   # last two: edited, deleted
    db_later(database.save_message, *row[:9])
    # broadcast() does not wait for slow clients, so one slow phone cannot block everyone
    broadcast(unblocked(to_sockets, sender), json.dumps(as_event(row)))


async def send_history(ws, rows, last_seen):
    reactions = await db_later(database.reactions_for, [r[0] for r in rows])
    try:
        await ws.send(pack(type="history", messages=[as_event(r, reactions.get(r[0])) for r in rows],
                           last_seen=last_seen))
    except ConnectionClosed:
        pass                            # they left while we were reading the database


async def history_for(ws, name):
    """After login: recent public, private and group messages (offline messages included)."""
    mine = [g for g, members in groups.items() if name in members]
    rows, last_seen = await db_later(database.history, name, mine)
    rows = [r for r in rows if r[2] not in blocks.get(name, ())]   # r[2] = sender
    await send_history(ws, rows, last_seen)
    await send_pins(ws, my_pins(name, mine))


async def history_of_group(ws, group):
    """After joining a group: its recent messages. last_seen=last_id: old messages are not "new"."""
    seen = last_id
    rows = await db_later(database.group_history, group, clients.get(ws))
    me = clients.get(ws)
    await send_history(ws, [r for r in rows if r[2] not in blocks.get(me, ())], seen)
    await send_pins(ws, {group: "#" + group})


def send_blocks(ws, name):
    """Tell this user whom they have blocked (only them: nobody learns who blocked them)."""
    broadcast([ws], pack(type="blocked", names=sorted(blocks.get(name, ()))))


def send_archived(ws, name):
    """Tell this user which chats they archived."""
    broadcast([ws], pack(type="archived", chats=sorted(archived.get(name, ()))))


def send_users():
    # users = online now; everyone = all registered nicknames (so the page can list who is offline)
    # seen = when offline users were last online
    broadcast(clients.keys(), pack(type="users", users=sorted(clients.values()),
                                   everyone=sorted(known.values(), key=str.lower), seen=seen_at,
                                   avatars=avatars))


def clean_name(value):
    """Return a valid name or None. Server-side check: never trust the client."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not 1 <= len(name) <= MAX_NAME or not name.replace("_", "").isalnum():
        return None
    return name


def clean_group(value):
    """Return a group name or None: any 1-20 printable characters except * and | (reserved for pin keys)."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not 1 <= len(name) <= MAX_NAME or not name.isprintable() or "*" in name or "|" in name:
        return None
    return name


def clean_email(value):
    """Return the email, or None if it does not look like name@domain.tld (max 254 chars)."""
    if not isinstance(value, str):
        return None
    email = value.strip()
    return email if len(email) <= MAX_EMAIL and EMAIL_RE.fullmatch(email) else None


def clean_text(value):
    """Return the message text, or None if it is not 1-MAX_TEXT characters."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
        return None
    return value.strip()


def find_socket(user):
    """WebSocket of an online user (name case ignored), or None."""
    if not isinstance(user, str):
        return None
    return next((w for w, n in clients.items() if n.lower() == user.lower()), None)


def drop_request(group, nickname):
    if nickname in requests.get(group, ()):
        requests[group].discard(nickname)
        db_later(database.remove_request, group, nickname)


def send_requests(only=None):
    """To each user: join requests for the groups they are admin of, and their own requests."""
    for w, n in only or list(clients.items()):
        broadcast([w], pack(type="requests",
                            pending={g: sorted(r) for g, r in requests.items() if r and admins.get(g) == n},
                            mine=sorted(g for g, r in requests.items() if n in r)))


def send_groups():
    # shortcut: everyone gets the full group list on each change; send per-user lists if groups grow to hundreds
    broadcast(clients.keys(), pack(type="groups", groups={g: sorted(m) for g, m in sorted(groups.items())},
                                   admins=admins))


def new_token(name):
    """Make a random session token for `name` (and forget expired ones)."""
    now = time.time()
    for token in [t for t, (_, expiry) in sessions.items() if expiry < now]:
        del sessions[token]
    token = secrets.token_urlsafe(32)    # 256 random bits: cannot be guessed
    sessions[token_hash(token)] = (name, now + TOKEN_LIFE)
    db_later(database.save_session, token_hash(token), name, now + TOKEN_LIFE)   # survives a restart
    return token


def relay_call(ws, name, msg):
    """Voice call signalling: pass "offer" / "answer" / "hangup" to the other person.
    The audio itself goes straight between the two browsers (WebRTC), never through this server."""
    what, sdp, to = msg.get("what"), msg.get("sdp"), msg.get("to")
    to = known.get(to.lower()) if isinstance(to, str) else None
    if what not in ("offer", "answer", "hangup") or to is None or to == name:
        return "Bad call message"
    if sdp is not None and not isinstance(sdp, str):
        return "Bad call message"
    group = msg.get("group")            # set inside a group call: both people must be in that call
    if group is not None and not (isinstance(group, str) and {name, to} <= calls.get(group, set())):
        return "Not in this call"
    target = find_socket(to)
    error = block_error(name, to) or (None if target else f"{to} is offline")
    if error:
        if what == "offer":             # end the caller's "Calling..." at once
            broadcast([ws], pack(type="call", what="hangup", sender=to, reason=error, group=group))
        return None
    broadcast([target], pack(type="call", what=what, sender=name, sdp=sdp, group=group))
    return None


def send_group_call(group, extra=None):
    """Tell the group's members online (and `extra`, who just left the group) who is in its call."""
    members = groups.get(group, ())
    to = [w for w, n in clients.items() if n in members or n == extra]
    broadcast(to, pack(type="group_call", group=group, members=sorted(calls.get(group, ()))))


def leave_call(group, name):
    """Take `name` out of the group's voice call, if they are in it."""
    if name in calls.get(group, ()):
        calls[group].discard(name)
        if not calls[group]:
            del calls[group]
        send_group_call(group, name)


def relay_typing(ws, name, to):
    """Tell the others in chat `to` ("public", "@user" or "#group") that `name` is typing.
    `chat` in the reply is the chat key as the RECEIVER sees it. Bad targets are ignored silently."""
    if to == "public":
        targets, chat = [w for w in clients if w is not ws], "public"
    elif isinstance(to, str) and to.startswith("@"):
        target = find_socket(to[1:])
        targets, chat = ([target] if target not in (None, ws) else []), "@" + name
    elif isinstance(to, str) and to.startswith("#"):
        group = clean_group(to[1:])
        members = groups.get(group.lower()) if group else None
        if not members or name not in members:    # only members may signal in a group
            return
        targets = [w for w, n in clients.items() if n in members and w is not ws]
        chat = "#" + group.lower()
    else:
        return
    broadcast(unblocked(targets, name), pack(type="typing", sender=name, chat=chat))


async def authenticate(kind, msg):
    """Check a register / login / resume request. Return (nickname, None) or (None, error text)."""
    if kind == "resume":                # reconnect: the token from "welcome" replaces the password
        user = session_user(msg.get("token"))
        if user is None:
            return None, "Session expired, please log in"
        return user, None
    email = clean_email(msg.get("email"))
    password = msg.get("password")
    if email is None:
        return None, "Enter a valid email"
    if not isinstance(password, str) or not MIN_PASS <= len(password) <= MAX_PASS:
        return None, f"Password: {MIN_PASS}-{MAX_PASS} characters"
    # hashing takes ~50 ms: run it in a worker thread so other users are not frozen
    if kind == "register":
        user = clean_name(msg.get("nickname"))
        if user is None:
            return None, "Nickname: 1-20 letters, digits or _"
        error = await asyncio.to_thread(database.register, email, user, password)
        if error:
            return None, error
        known[user.lower()] = user      # from now on others can send them (offline) messages
        return user, None
    user = await asyncio.to_thread(database.check_login, email, password)
    return (user, None) if user else (None, "Wrong email or password")   # same reply for both cases


def command(ws, name, kind, msg):
    """Handle one request from logged-in user `name`. Return an error text, or None if OK."""
    if kind == "chat":                                  # public: everyone online
        text = clean_text(msg.get("text"))
        if text is None:
            return TEXT_ERROR
        post("chat", name, None, text, clients.keys())

    elif kind == "private":                             # one user: sent to receiver AND sender
        text = clean_text(msg.get("text"))
        to = msg.get("to")
        to = known.get(to.lower()) if isinstance(to, str) else None   # any registered user, online or not
        if text is None:
            return TEXT_ERROR
        if to is None:
            return "No such user"
        if to == name:
            return "You cannot message yourself"
        if block_error(name, to):
            return block_error(name, to)
        # the sender copy lets the sender's screen show what was really sent.
        # Receiver offline: it is stored and reaches them in their history when they log in.
        post("private", name, to, text, [w for w in (find_socket(to), ws) if w is not None])

    elif kind == "call":                                # only "offer" gets here (rate-limited: it rings someone)
        return relay_call(ws, name, msg)

    elif kind == "group_call":                          # join / leave a group's voice call
        group = clean_group(msg.get("group"))
        group = group.lower() if group else None
        if name not in groups.get(group, ()):
            return "You are not in this group"
        if msg.get("what") == "join":
            for g in list(calls):                       # one call at a time
                leave_call(g, name)
            calls.setdefault(group, set()).add(name)
            send_group_call(group)
        elif msg.get("what") == "leave":
            leave_call(group, name)
        else:
            return "Bad call message"

    elif kind == "avatar_remove":
        old = avatars.pop(name, None)
        if old:
            db_later(database.set_avatar, name, None)
            spawn(asyncio.to_thread((UPLOADS / old).unlink, True))
            send_users()

    elif kind in ("archive", "unarchive"):
        chat = msg.get("chat")
        if chat == "public":
            key = chat
        elif isinstance(chat, str) and chat[:1] == "@" and known.get(chat[1:].lower()) not in (None, name):
            key = "@" + known[chat[1:].lower()]
        elif isinstance(chat, str) and chat[:1] == "#" and clean_group(chat[1:]):
            key = "#" + chat[1:].lower()
        else:
            return "Unknown chat"
        mine = archived.setdefault(name, set())
        if kind == "archive":
            mine.add(key)
        else:
            mine.discard(key)
        db_later(database.set_archived, name, key, kind == "archive")
        send_archived(ws, name)

    elif kind in ("block", "unblock"):
        other = msg.get("name")
        other = known.get(other.lower()) if isinstance(other, str) else None
        if other is None:
            return "No such user"
        if other == name:
            return "You cannot block yourself"
        mine = blocks.setdefault(name, set())
        if kind == "block":
            mine.add(other)
            db_later(database.add_block, name, other)
        else:
            mine.discard(other)
            db_later(database.remove_block, name, other)
        send_blocks(ws, name)

    elif kind in ("group_add", "group_kick", "group_approve", "group_decline"):   # admin only
        group = clean_group(msg.get("group"))
        group = group.lower() if group else None
        members = groups.get(group)
        other = msg.get("name")
        other = known.get(other.strip().lower()) if isinstance(other, str) else None
        if members is None or name not in members:
            return "You are not in this group"
        if admins.get(group) != name:
            return "Only the admin can add or remove people"
        if other is None:
            return "No such user"
        if kind in ("group_approve", "group_decline") and other not in requests.get(group, ()):
            return f"{other} did not ask to join #{group}"
        if kind == "group_decline":
            drop_request(group, other)
            broadcast([w for w in (find_socket(other),) if w],
                      pack(type="system", text=f"Your request to join #{group} was declined"))
            send_requests()
            return None
        if kind in ("group_add", "group_approve"):
            if other in members:
                return f"{other} is already in #{group}"
            # adding someone against a block is refused; approving is fine (they asked themselves)
            if kind == "group_add" and (name in blocks.get(other, ()) or other in blocks.get(name, ())):
                return f"You cannot add {other}"
            members.add(other)
            db_later(database.add_member, group, other)
            drop_request(group, other)                  # in the group now: the request is answered
            target = find_socket(other)
            if target is not None:                      # online: they get the group's past messages now
                spawn(history_of_group(target, group))
            text = f"{name} added {other} to #{group}"
        else:
            if other == name:
                return "You are the admin: use Leave group"
            if other not in members:
                return f"{other} is not in #{group}"
            members.discard(other)
            db_later(database.remove_member, group, other)
            leave_call(group, other)
            text = f"{name} removed {other} from #{group}"
        to = [w for w, n in clients.items() if n in members or n == other]
        broadcast(to, pack(type="system", text=text))
        send_groups()
        send_requests()

    elif kind in ("group_create", "group_join", "group_leave", "group_msg"):
        group = clean_group(msg.get("group"))
        if group is None:
            return "Group: 1-20 characters, no * or |"
        group = group.lower()                           # "CN" and "cn" are the same group
        members = groups.get(group)
        if kind == "group_create":
            if members is not None:
                return "Group already exists"
            if len(groups) >= MAX_GROUPS:
                return "Too many groups"
            groups[group] = {name}
            db_later(database.add_member, group, name)  # memory first (instant), SQLite in the background
            admins[group] = name                        # the creator is the admin
            db_later(database.set_admin, group, name)
        elif members is None:
            return "No such group"
        elif kind == "group_join":                      # not a join: a request the admin answers
            if name in members:
                return None
            if name in requests.get(group, ()):
                return "You already asked to join. Wait for the admin"
            requests.setdefault(group, set()).add(name)
            db_later(database.add_request, group, name)
            broadcast([w for w in (find_socket(admins.get(group)),) if w],
                      pack(type="system", text=f"{name} asked to join #{group}"))
            send_requests()
            return None
        elif name not in members:                       # leave and send need membership
            return "You are not in this group"
        elif kind == "group_leave":
            leave_call(group, name)
            members.discard(name)
            db_later(database.remove_member, group, name)
            if not members:
                del groups[group]                       # empty groups disappear (no members left in SQLite)
                if pins.pop(group, None) is not None:   # a new group with the same name starts unpinned
                    db_later(database.set_pin, group, None)
                admins.pop(group, None)
                db_later(database.set_admin, group, None)
                if requests.pop(group, None):
                    db_later(database.remove_request, group, None)
            elif admins.get(group) == name:             # the admin left: the next member takes over
                admins[group] = sorted(members, key=str.lower)[0]
                db_later(database.set_admin, group, admins[group])
                broadcast([w for w, n in clients.items() if n in members],
                          pack(type="system", text=f"{admins[group]} is now the admin of #{group}"))
        else:                                           # group_msg: members online now; the others get it later
            text = clean_text(msg.get("text"))
            if text is None:
                return TEXT_ERROR
            post("group", name, group, text, [w for w, n in clients.items() if n in members])
            return None
        send_groups()                                   # create/leave changed the group list
        send_requests()                                 # (a new admin now sees the requests)

    else:
        return "Not allowed"
    return None


def leave(ws, name):
    """This connection is no longer logged in (disconnect or logout): tell the others."""
    if clients.pop(ws, None):
        # everything up to now counts as seen; newer messages will be "new" at the next login
        db_later(database.set_last_seen, name, last_id)
        seen_at[name] = time.time()
        db_later(database.set_seen_at, name, seen_at[name])
        broadcast(clients.keys(), pack(type="system", text=f"{name} left"))
        send_users()
        for g in list(calls):           # a dropped connection leaves its group call
            leave_call(g, name)


async def handler(ws):
    name = None
    token = None                        # this connection's session token (for logout)
    sent = []                           # timestamps of this connection's recent requests
    last_typing = 0.0
    upload = None                       # the file this connection is uploading, if any
    try:
        async for raw in ws:            # loop ends when the TCP connection closes
            # binary frame = the next piece of the file announced with "file_start"
            if isinstance(raw, bytes):
                if upload is None:
                    continue            # no upload announced: ignore (never trust the client)
                upload["data"] += raw
                if len(upload["data"]) > upload["size"]:
                    upload = None       # more bytes than announced: drop the whole upload
                    await ws.send(pack(type="error", text="File is bigger than announced"))
                elif len(upload["data"]) == upload["size"]:
                    done, upload = upload, None
                    await finish_upload(ws, name, done)
                continue
            if len(raw) > MAX_JSON:     # big frames are only allowed for file pieces
                await ws.close(1009, "Message too big")
                break

            now = time.monotonic()
            try:
                msg = json.loads(raw)
                kind = msg["type"]
            except (ValueError, TypeError, KeyError):
                msg = kind = None

            # "typing" comes often and is never answered: its own limit (1 per second), extras dropped.
            # It does not count toward the rate limit below, so typing never blocks sending.
            if kind == "typing":
                if name is not None and now - last_typing >= TYPING_GAP:
                    last_typing = now
                    relay_typing(ws, name, msg.get("to"))
                continue

            # call answer / hangup skip the rate limit: a dropped hangup would leave the other side ringing
            # group call offers too: they only reach people already in the same call (nobody is rung),
            # and a newcomer sends one to each of them at once
            if name is not None and ((kind == "call" and (msg.get("what") != "offer" or msg.get("group") is not None))
                                     or (kind == "group_call" and msg.get("what") == "leave")):
                error = relay_call(ws, name, msg) if kind == "call" else command(ws, name, kind, msg)
                if error:
                    await ws.send(pack(type="error", text=error))
                continue

            # rate limit every other request (chat and login), which also slows password guessing
            sent = [t for t in sent if now - t < RATE_WINDOW]
            if len(sent) >= RATE_COUNT:
                await ws.send(pack(type="error", text="Slow down: too many requests"))
                continue
            sent.append(now)

            if msg is None:
                await ws.send(pack(type="error", text="Bad JSON message"))
                continue

            if kind in ("register", "login", "resume") and name is None:
                user, error = await authenticate(kind, msg)
                if error:
                    # a failed resume gets its own type, so the page knows to show the login form
                    await ws.send(pack(type="logged_out" if kind == "resume" else "error", text=error))
                    continue
                # no await between this check and clients[ws] = ..., so two logins cannot both pass
                old = find_socket(user)
                if old is not None:
                    if kind != "resume":
                        await ws.send(pack(type="error", text="Already logged in on another device"))
                        continue
                    # The token proves it is the same person: the old connection is a dead Wi-Fi link
                    # the server has not noticed yet, or another tab. Close it with our own code 4000.
                    del clients[old]
                    spawn(old.close(4000, "Signed in from another tab"))
                name = user
                clients[ws] = name
                token = msg["token"] if kind == "resume" else new_token(name)
                await ws.send(pack(type="welcome", name=name, token=token))
                if old is None:         # a resume that replaced a connection is not a new arrival
                    broadcast(clients.keys(), pack(type="system", text=f"{name} joined"))
                send_users()
                send_groups()
                send_requests([(ws, name)])
                send_blocks(ws, name)
                send_archived(ws, name)
                for g, people in calls.items():     # group calls going on now: the page offers "Join"
                    if name in groups.get(g, ()):
                        broadcast([ws], pack(type="group_call", group=g, members=sorted(people)))
                # history (and offline messages). Also after a reconnect: it fills the gap.
                # Live messages can arrive before it; the page skips the ones it already has (same id).
                await history_for(ws, name)

            elif kind == "logout" and name is not None:
                # forget this session everywhere (memory + SQLite): the token can never log in again
                sessions.pop(token_hash(token), None)
                db_later(database.delete_session, token_hash(token))
                leave(ws, name)
                name, upload = None, None   # the same connection can log in again
                await ws.send(pack(type="logged_out", text="You have logged out"))

            elif kind == "change_password" and name is not None:
                error = await change_password(name, token, msg)
                await ws.send(pack(type="error", text=error) if error else pack(type="password_changed"))

            elif kind in ("edit", "delete", "clear") and name is not None:
                if kind == "edit":
                    error = await edit(name, msg)
                elif kind == "delete":
                    error = await delete(ws, name, msg)
                else:
                    error = await clear(ws, name, msg)
                if error:
                    await ws.send(pack(type="error", text=error))

            elif kind == "react" and name is not None:
                error = await react(name, msg)
                if error:
                    await ws.send(pack(type="error", text=error))

            elif kind in ("pin", "unpin") and name is not None:
                error = await pin(name, kind, msg)
                if error:
                    await ws.send(pack(type="error", text=error))

            elif kind == "file_start" and name is not None:
                # announce a file: checked BEFORE any byte is accepted
                size = msg.get("size")
                fname = clean_filename(msg.get("name"))
                if msg.get("to") == "avatar":   # a profile picture, not a chat message
                    error = None if isinstance(size, int) and size <= MAX_AVATAR else "Profile picture: max 1 MB"
                else:
                    _, _, error = chat_target(name, msg.get("to"))
                if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_FILE:
                    error = f"Files: 1 byte to {MAX_FILE // (1024 * 1024)} MB"
                elif fname is None:
                    error = "Bad file name"
                elif upload is not None:
                    error = "Wait for your current upload to finish"
                if error:
                    await ws.send(pack(type="error", text=error))
                    continue
                # shortcut: the file is collected in memory (max 5 MB per connection); write to a temp file if many upload at once
                upload = {"to": msg.get("to"), "name": fname, "size": size, "data": bytearray()}
                await ws.send(pack(type="upload_ready"))

            elif name is not None:      # every other request needs a logged-in user
                error = command(ws, name, kind, msg)
                if error:
                    await ws.send(pack(type="error", text=error))

            else:
                await ws.send(pack(type="error", text="Not allowed"))
    except ConnectionClosed:
        pass                            # closed without a clean close frame (Wi-Fi lost, tab killed)
    finally:
        leave(ws, name)                 # runs on every kind of disconnect


def tls_context():
    """TLS settings if cert.pem and key.pem exist, else None (plain HTTP/WS)."""
    if not (CERT.exists() and KEY.exists()):
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2     # refuse old, broken TLS versions
    ctx.load_cert_chain(CERT, KEY)
    return ctx


async def main():
    global last_id
    # once, before any client connects (blocking is fine here: nobody is waiting yet)
    database.init()
    groups.update(database.load_groups())
    admins.update(database.load_admins())
    requests.update(database.load_requests())
    for g, members in groups.items():   # groups made before admins existed: the first member (A-Z) is admin
        if g not in admins:
            admins[g] = sorted(members, key=str.lower)[0]
            database.set_admin(g, admins[g])
    known.update({n.lower(): n for n in database.nicknames()})
    last_id = database.last_message_id()
    blocks.update(database.load_blocks())
    archived.update(database.load_archived())
    pins.update(database.load_pins())
    seen_at.update(database.seen_times())
    avatars.update(database.load_avatars())
    sessions.update(database.load_sessions(time.time()))   # logins from before the restart still work
    UPLOADS.mkdir(exist_ok=True)
    # shortcut: jobs still queued when the server is stopped (Ctrl+C) are lost; flush the queue on shutdown if that matters
    spawn(db_worker())
    # ping_interval: server pings every 20 s; a dead client is dropped after 20 s more
    def quiet(loop, context):           # Windows prints a traceback when a browser resets a spare connection
        if not isinstance(context.get("exception"), ConnectionResetError):
            loop.default_exception_handler(context)
    asyncio.get_running_loop().set_exception_handler(quiet)
    tls = tls_context()
    # same port, same code: with ssl= the TCP bytes are encrypted (HTTPS for pages, WSS for chat)
    async with serve(handler, HOST, PORT, process_request=process_request, ssl=tls,
                     max_size=MAX_FRAME, ping_interval=20, ping_timeout=20) as server:
        print(f"TCPMate running: open {'https' if tls else 'http'}://<this-PC-IP>:{PORT} on any device")
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
