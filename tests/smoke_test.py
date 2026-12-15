"""TCPMate smoke test (phases 1-5). Run from the tcpmate folder:  python tests/smoke_test.py

Starts its own server process on port 8799 with a temporary database, so it does not
touch your real server (8765) or your real accounts.
"""
import asyncio
import json
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
from make_cert import make_cert   # noqa: E402
PORT = 8799
TEXT_ERROR = "Message must be 1-500 chars"
TMP = Path(tempfile.mkdtemp())          # test database and test uploads: the real ones are never touched
# runs the real server as its own process with a test port, a temp DB and a chosen rate limit
SERVER_CODE = f"""
import asyncio, database, server
from pathlib import Path
database.DB = r"{TMP / 'test.db'}"
server.UPLOADS = Path(r"{TMP / 'uploads'}")
server.PORT = {PORT}
server.RATE_COUNT = int(__import__("sys").argv[1])
server.CERT = Path(__import__("sys").argv[2]) / "cert.pem"     # tests use their own (or no) certificate,
server.KEY = server.CERT.with_name("key.pem")                  # never the real one in backend/
asyncio.run(server.main())
"""
URL = f"ws://127.0.0.1:{PORT}"
NOISE = {"users", "groups", "system", "history", "blocked", "pinned", "reactions", "edited", "deleted", "hidden", "cleared", "requests", "archived"}   # updates that can arrive at any time


async def recv(ws, kind):
    """Next message of this type (skips others)."""
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
        if m["type"] == kind:
            return m


async def next_msg(ws):
    """Next real message: chat, private, group_msg or error."""
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
        if m["type"] not in NOISE:
            return m


async def wait_groups(ws, expected):
    while (await recv(ws, "groups"))["groups"] != expected:
        pass


async def wait_call(ws, members):
    """Skip group call updates until the call has exactly these members."""
    while (await recv(ws, "group_call"))["members"] != members:
        pass


async def req(ws, **msg):
    await ws.send(json.dumps(msg))


async def user(name):
    ws = await connect(URL)
    await req(ws, type="register", email=f"{name}@test.com", nickname=name, password="password1")
    await recv(ws, "welcome")
    return ws


def http_status(path):
    try:
        return urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}").status
    except urllib.error.HTTPError as e:
        return e.code


async def run_with_server(rate_count, test, cert_dir=TMP / "no-cert"):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", SERVER_CODE, str(rate_count), str(cert_dir),
                                                cwd=BACKEND)
    try:
        await asyncio.sleep(1.5)                        # time for the server to start listening
        await test()
    finally:
        proc.kill()                                     # always stop the server, even if a check failed
        await proc.wait()


async def main():
    await run_with_server(5, limits_test)              # real limit: 5 requests per 5 s
    await run_with_server(1000, features_test)         # the feature test sends fast on purpose
    await run_with_server(1000, files_test)
    await run_with_server(1000, blocks_test)
    await run_with_server(1000, calls_test)
    await run_with_server(1000, react_pin_test)
    await run_with_server(1000, edit_delete_test)
    await run_with_server(1000, profile_test)
    await run_with_server(1000, restart_test)          # same temp database, fresh server process
    (TMP / "tls").mkdir()
    make_cert(TMP / "tls", ["127.0.0.1"])
    await run_with_server(1000, tls_test, TMP / "tls")
    print("ALL TESTS PASSED")


async def tls_test():
    # --- HTTPS and WSS: same port, now encrypted ---
    trust = ssl.create_default_context(cafile=TMP / "tls" / "cert.pem")   # trust only our test certificate
    page = urllib.request.urlopen(f"https://127.0.0.1:{PORT}/", context=trust)
    assert page.status == 200 and b"TCPMate" in page.read()
    async with connect(f"wss://127.0.0.1:{PORT}", ssl=trust) as ws:
        await req(ws, type="login", email="alice@test.com", password="password1")
        assert (await recv(ws, "welcome"))["name"] == "alice"
    try:                                                # an unknown certificate is refused by default
        await connect(f"wss://127.0.0.1:{PORT}", ssl=ssl.create_default_context())
        raise AssertionError("untrusted certificate accepted")
    except ssl.SSLCertVerificationError:
        pass
    try:                                                # plain ws:// cannot talk to a TLS port
        async with connect(URL, open_timeout=3):
            plain_works = True
    except Exception:
        plain_works = False
    assert not plain_works, "plain ws:// worked on a TLS server"


async def limits_test():
    # --- phase 1: static files, limits ---
    assert http_status("/") == 200
    assert http_status("/../backend/server.py") == 404
    async with connect(URL) as r:                       # rate limit: 6th request in 5 s refused
        for _ in range(6):
            await req(r, type="chat", text="x")
        errs = [(await next_msg(r))["text"] for _ in range(6)]
        assert errs == ["Not allowed"] * 5 + ["Slow down: too many requests"], errs
    async with connect(URL) as big:                     # text frame over 16 KB closes the connection
        await big.send("x" * 17000)
        try:
            await asyncio.wait_for(big.recv(), 3)
            raise AssertionError("big frame was accepted")
        except Exception as e:
            assert "ConnectionClosed" in type(e).__name__, e


async def features_test():
    # --- phase 2: register / login ---
    a, b, c = await user("alice"), await user("bob"), await user("carol")
    async with connect(URL) as x:
        await req(x, type="register", email="ALICE@test.com", nickname="alice2", password="password2")
        assert (await next_msg(x))["text"] == "Email already registered"
        await req(x, type="register", email="new@test.com", nickname="ALICE", password="password2")
        assert (await next_msg(x))["text"] == "Nickname already taken"
        await req(x, type="register", email="not-an-email", nickname="dave", password="password2")
        assert (await next_msg(x))["text"] == "Enter a valid email"
        await req(x, type="register", email="dave@test.com", nickname="bad name!", password="password2")
        assert (await next_msg(x))["text"].startswith("Nickname:")
        await req(x, type="login", email="alice@test.com", password="wrongpass")
        assert (await next_msg(x))["text"] == "Wrong email or password"
        await req(x, type="login", email="nobody@test.com", password="password1")
        assert (await next_msg(x))["text"] == "Wrong email or password"     # same reply: no email probing
        await req(x, type="login", email="ALICE@test.com", password="password1")
        assert (await next_msg(x))["text"] == "Already logged in on another device"
        await req(x, type="private", to="bob", text="hi")
        assert (await next_msg(x))["text"] == "Not allowed"   # not logged in
    async with connect(URL) as d:                       # login by email gives back the nickname
        await req(d, type="register", email="dave@test.com", nickname="Dave", password="password1")
        await recv(d, "welcome")
    async with connect(URL) as d:
        await req(d, type="login", email="DAVE@test.com", password="password1")
        assert (await recv(d, "welcome"))["name"] == "Dave"

    # --- phase 3: private ---
    await req(a, type="private", to="BOB", text="secret")
    m = await next_msg(b)
    assert (m["type"], m["sender"], m["to"], m["text"]) == ("private", "alice", "bob", "secret"), m
    assert (await next_msg(a))["text"] == "secret"     # sender gets a copy
    await req(a, type="private", to="alice", text="x")
    assert (await next_msg(a))["text"] == "You cannot message yourself"
    await req(a, type="private", to="nobody", text="x")
    assert (await next_msg(a))["text"] == "No such user"
    await req(a, type="private", to="bob", text=" ")
    assert (await next_msg(a))["text"] == TEXT_ERROR

    # --- phase 3: groups ---
    await req(a, type="group_create", group="CN")
    await wait_groups(a, {"cn": ["alice"]})
    await req(b, type="group_create", group="cn")
    assert (await next_msg(b))["text"] == "Group already exists"
    await req(b, type="group_create", group="bad|name")
    assert (await next_msg(b))["text"].startswith("Group:")
    await req(b, type="group_create", group="My Team! 🎉")
    await wait_groups(b, {"cn": ["alice"], "my team! 🎉": ["bob"]})
    await req(b, type="group_leave", group="my team! 🎉")
    await wait_groups(b, {"cn": ["alice"]})
    await req(c, type="group_msg", group="cn", text="let me in")
    assert (await next_msg(c))["text"] == "You are not in this group"
    await req(c, type="group_join", group="nope")
    assert (await next_msg(c))["text"] == "No such group"
    await req(b, type="group_join", group="cn")                       # a request, not a join
    r = await recv(a, "requests")
    while r["pending"] != {"cn": ["bob"]}:
        r = await recv(a, "requests")
    await req(b, type="group_join", group="cn")
    assert (await next_msg(b))["text"] == "You already asked to join. Wait for the admin"
    await req(c, type="group_approve", group="cn", name="bob")        # carol is not in the group
    assert (await next_msg(c))["text"] == "You are not in this group"
    await req(a, type="group_approve", group="cn", name="carol")      # carol did not ask
    assert (await next_msg(a))["text"] == "carol did not ask to join #cn"
    await req(a, type="group_approve", group="cn", name="bob")
    await wait_groups(a, {"cn": ["alice", "bob"]})

    await req(a, type="group_msg", group="cn", text="hello group")
    for ws in (a, b):
        m = await next_msg(ws)
        assert (m["type"], m["group"], m["sender"], m["text"]) == ("group_msg", "cn", "alice", "hello group"), m
    # carol must have received neither the private nor the group message:
    # her next real message is this public one
    await req(a, type="chat", text="marker")
    for ws in (a, b, c):                                # everyone gets the public one
        assert (await next_msg(ws))["text"] == "marker"

    # --- phase 4: typing indicator ---
    await req(a, type="typing", to="#cn")
    m = await recv(b, "typing")
    assert (m["sender"], m["chat"]) == ("alice", "#cn"), m
    await req(c, type="typing", to="#cn")               # carol is not a member: ignored silently
    await req(b, type="typing", to="public")
    await req(b, type="typing", to="public")            # second one within 1 s: dropped
    for ws in (a, c):
        m = await recv(ws, "typing")
        assert (m["sender"], m["chat"]) == ("bob", "public"), m
    await asyncio.sleep(1.1)
    await req(c, type="typing", to="@ALICE")
    m = await recv(a, "typing")
    assert (m["sender"], m["chat"]) == ("carol", "@carol"), m   # alice sees it in her chat with carol
    # nobody got an extra typing signal: the next real message for each is this one
    await req(a, type="chat", text="marker2")
    for ws in (a, b, c):
        assert (await next_msg(ws))["text"] == "marker2"

    await req(b, type="group_leave", group="cn")
    await wait_groups(a, {"cn": ["alice"]})
    await req(b, type="group_leave", group="cn")
    assert (await next_msg(b))["text"] == "You are not in this group"
    await req(a, type="group_leave", group="cn")
    await wait_groups(a, {})                            # last member left: group deleted
    await req(a, type="group_create", group="keep")     # checked again after the server restart
    await wait_groups(a, {"keep": ["alice"]})

    # --- disconnect, then phase 5: offline message ---
    await b.close()
    while (await recv(a, "system"))["text"] != "bob left":
        pass
    await req(a, type="private", to="BOB", text="while you were away")
    m = await next_msg(a)                               # sender's copy; bob is offline
    assert (m["type"], m["to"], m["text"]) == ("private", "bob", "while you were away"), m
    async with connect(URL) as b2:                      # bob logs in again: history brings it
        await req(b2, type="login", email="bob@test.com", password="password1")
        h = await recv(b2, "history")
        by_text = {x["text"]: x for x in h["messages"]}
        away, marker = by_text["while you were away"], by_text["marker"]
        assert away["sender"] == "alice" and away["id"] > h["last_seen"], h   # new since bob left
        assert marker["id"] <= h["last_seen"], h        # bob was online for this one: not new
        assert "secret" in by_text                      # his earlier private chat is there too
        assert "let me in" not in by_text               # refused messages are never stored

    # --- phase 4: reconnect with the session token ---
    async with connect(URL) as e:
        await req(e, type="register", email="erin@test.com", nickname="erin", password="password1")
        token = (await recv(e, "welcome"))["token"]
        async with connect(URL) as e2:                  # same token, new connection: no password needed
            await req(e2, type="resume", token=token)
            assert (await recv(e2, "welcome"))["name"] == "erin"
            try:                                        # the old connection is closed with code 4000
                while True:
                    await asyncio.wait_for(e.recv(), 3)
            except ConnectionClosed as closed:
                assert closed.rcvd.code == 4000, closed
    async with connect(URL) as f:
        await req(f, type="resume", token="made-up")
        assert (await recv(f, "logged_out"))["text"] == "Session expired, please log in"

    for ws in (a, c):
        await ws.close()


def http_get(path, headers=None):
    """(status, headers, body) of an HTTP GET to the test server."""
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers=headers or {})) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b""


async def login(email):
    """Log in an existing test user; returns (socket, session token)."""
    ws = await connect(URL)
    await req(ws, type="login", email=email, password="password1")
    return ws, (await recv(ws, "welcome"))["token"]


async def upload(ws, to, name, data, chunk=32 * 1024):
    """Announce a file, wait for upload_ready, send it in binary pieces."""
    await req(ws, type="file_start", to=to, name=name, size=len(data))
    assert (await next_msg(ws))["type"] == "upload_ready"
    for i in range(0, len(data), chunk):
        await ws.send(data[i:i + chunk])          # bytes -> a binary WebSocket frame


async def files_test():
    # --- phase 5: file sharing with a size limit ---
    global OLD_TOKEN
    a, token_a = await login("alice@test.com")
    c, token_c = await login("carol@test.com")
    OLD_TOKEN = token_a                           # restart_test resumes with it on a new server process
    await req(a, type="file_start", to="public", name="big.bin", size=5 * 1024 * 1024 + 1)
    assert (await next_msg(a))["text"] == "Files: 1 byte to 5 MB"                       # over the limit
    await req(a, type="file_start", to="public", name="x", size="10")
    assert (await next_msg(a))["text"] == "Files: 1 byte to 5 MB"                       # size not a number
    await req(c, type="file_start", to="#keep", name="x.txt", size=3)
    assert (await next_msg(c))["text"] == "You are not in this group"                   # same rules as messages
    await c.send(b"stray bytes")                                                       # no upload announced: ignored

    data = bytes(range(256)) * 300                                  # 76,800 bytes = 3 pieces
    await upload(a, "public", "../../notes.txt", data)
    m = await next_msg(a)
    assert m["type"] == "chat" and m["text"] == "_.._notes.txt" and m["file"]["size"] == len(data), m
    assert (await next_msg(c))["file"]["id"] == m["file"]["id"]     # carol got it too
    fid = m["file"]["id"]
    status, headers, body = http_get(f"/files/{fid}?token={token_c}")
    assert status == 200 and body == data, status                   # every byte arrived intact
    assert headers["Content-Disposition"].startswith("attachment") and headers["X-Content-Type-Options"] == "nosniff"
    assert http_get(f"/files/{fid}")[0] == 403                      # no token: refused
    assert http_get(f"/files/{fid}?token=made-up")[0] == 403
    assert http_get(f"/files/{'x' * 22}?token={token_c}")[0] == 404

    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 100                       # an image is recognised by its bytes
    await upload(a, "@bob", "pic.png", png)                         # bob is offline: kept for him
    m = await next_msg(a)
    assert m["type"] == "private" and m["file"]["image"] is True and m["file"]["audio"] is False, m
    pid = m["file"]["id"]
    status, headers, body = http_get(f"/files/{pid}?token={token_a}")
    assert status == 200 and headers["Content-Type"] == "image/png" and body == png
    assert http_get(f"/files/{pid}?token={token_c}")[0] == 403      # carol is not in that private chat

    voice = b"\x1a\x45\xdf\xa3" + bytes(range(100))               # WebM, as Chrome records it
    await upload(a, "public", "Voice message 3s.webm", voice)
    m = await next_msg(a)
    assert m["file"]["audio"] is True and m["file"]["image"] is False, m
    vid = m["file"]["id"]
    status, headers, body = http_get(f"/files/{vid}?token={token_c}")
    assert status == 200 and headers["Content-Type"] == "audio/webm" and body == voice
    assert headers["Content-Disposition"].startswith("inline") and headers["Accept-Ranges"] == "bytes"
    status, headers, body = http_get(f"/files/{vid}?token={token_c}", {"Range": "bytes=0-9"})
    assert status == 206 and body == voice[:10] and headers["Content-Range"] == f"bytes 0-9/{len(voice)}"
    status, headers, body = http_get(f"/files/{vid}?token={token_c}", {"Range": "bytes=-4"})
    assert status == 206 and body == voice[-4:]
    assert http_get(f"/files/{vid}?token={token_c}", {"Range": "bytes=999-"})[0] == 416

    await req(a, type="file_start", to="public", name="lie.bin", size=10)
    assert (await next_msg(a))["type"] == "upload_ready"
    await a.send(b"x" * 11)                                         # more bytes than announced
    assert (await next_msg(a))["text"] == "File is bigger than announced"
    b, _ = await login("bob@test.com")                              # bob gets the picture in his history
    h = await recv(b, "history")
    assert any(x.get("file", {}).get("id") == pid for x in h["messages"]), h
    for ws in (a, b, c):
        await ws.close()


async def blocks_test():
    # --- blocking: alice blocks bob ---
    a, _ = await login("alice@test.com")
    b, _ = await login("bob@test.com")
    c, _ = await login("carol@test.com")
    await req(a, type="block", name="nobody")
    assert (await next_msg(a))["text"] == "No such user"
    await req(a, type="block", name="alice")
    assert (await next_msg(a))["text"] == "You cannot block yourself"
    await req(a, type="block", name="BOB")
    assert (await recv(a, "blocked"))["names"] == ["bob"]
    await req(b, type="private", to="alice", text="hey")                      # both directions refused
    assert (await next_msg(b))["text"] == "You cannot message alice"
    await req(a, type="private", to="bob", text="hey")
    assert (await next_msg(a))["text"] == "You blocked bob. Unblock them to send messages"
    await req(b, type="file_start", to="@alice", name="x.txt", size=3)       # files too
    assert (await next_msg(b))["text"] == "You cannot message alice"
    await req(b, type="typing", to="public")
    await req(b, type="chat", text="from bob")                               # public: carol gets it, alice not
    assert (await recv(c, "chat"))["text"] == "from bob"
    await req(c, type="chat", text="from carol")
    m = await next_msg(a)
    assert m["text"] == "from carol", m                                      # bob's message and typing skipped
    for ws in (b, c):
        await ws.close()
    await a.close()
    a, _ = await login("alice@test.com")                                     # history hides bob too
    texts = [m["text"] for m in (await recv(a, "history"))["messages"]]
    assert "from carol" in texts and "from bob" not in texts, texts
    await a.close()


async def calls_test():
    # --- voice call signalling: the server only passes offer / answer / hangup along ---
    a, _ = await login("alice@test.com")
    c, _ = await login("carol@test.com")
    # --- archived chats: stored on the server, so every device gets the same list ---
    assert (await recv(a, "archived"))["chats"] == []
    await req(a, type="archive", chat="@CAROL")             # stored with the real name
    assert (await recv(a, "archived"))["chats"] == ["@carol"]
    await req(a, type="archive", chat="public")
    assert (await recv(a, "archived"))["chats"] == ["@carol", "public"]
    await req(a, type="unarchive", chat="public")
    assert (await recv(a, "archived"))["chats"] == ["@carol"]
    for bad in ("@nobody", "@alice", "#a|b", 5):
        await req(a, type="archive", chat=bad)
        assert (await next_msg(a))["text"] == "Unknown chat", bad
    sdp = "v=0\r\n" + "a=x\r\n" * 1500                   # ~10 KB: bigger than a normal chat frame
    await req(c, type="call", what="offer", to="ALICE", sdp=sdp)
    m = await recv(a, "call")
    assert (m["what"], m["sender"], m["sdp"]) == ("offer", "carol", sdp), m
    await req(a, type="call", what="answer", to="carol", sdp="v=0")
    m = await recv(c, "call")
    assert (m["what"], m["sender"], m["sdp"]) == ("answer", "alice", "v=0"), m
    await req(a, type="call", what="hangup", to="carol")
    assert (await recv(c, "call"))["what"] == "hangup"
    await req(c, type="call", what="ring", to="alice")
    assert (await next_msg(c))["text"] == "Bad call message"
    await req(c, type="call", what="offer", to="carol")    # yourself
    assert (await next_msg(c))["text"] == "Bad call message"
    b, _ = await login("bob@test.com")                       # alice blocked bob (blocks_test): refused at once
    await req(b, type="call", what="offer", to="alice", sdp="v=0")
    m = await recv(b, "call")
    assert (m["what"], m["sender"], m["reason"]) == ("hangup", "alice", "You cannot message alice"), m
    # --- group calls: the server keeps who is in each group's call ---
    await req(a, type="group_create", group="talk")
    await req(a, type="group_add", group="talk", name="carol")
    await req(b, type="group_call", what="join", group="talk")
    assert (await next_msg(b))["text"] == "You are not in this group"
    await req(a, type="group_call", what="join", group="talk")
    assert (await recv(c, "group_call"))["members"] == ["alice"]           # carol can join it now
    await req(c, type="group_call", what="join", group="talk")
    await wait_call(a, ["alice", "carol"])
    await req(c, type="call", what="offer", to="alice", group="talk", sdp="g")   # newcomer offers to each
    m = await recv(a, "call")
    assert (m["what"], m["sender"], m["group"], m["sdp"]) == ("offer", "carol", "talk", "g"), m
    await req(b, type="call", what="offer", to="alice", group="talk", sdp="g")   # not in the call
    assert (await next_msg(b))["text"] == "Not in this call"
    await a.close()                                                          # disconnect = leave the call
    await wait_call(c, ["carol"])
    await req(c, type="group_call", what="leave", group="talk")
    await wait_call(c, [])
    await req(c, type="call", what="offer", to="alice", sdp="v=0")   # offline: the caller stops ringing
    m = await recv(c, "call")
    assert (m["what"], m["reason"]) == ("hangup", "alice is offline"), m
    for ws in (b, c):
        await ws.close()


async def react_pin_test():
    # --- reactions and pins ---
    a, _ = await login("alice@test.com")
    b, _ = await login("bob@test.com")
    c, _ = await login("carol@test.com")
    await req(a, type="chat", text="react to me")
    pub = await recv(a, "chat")
    await recv(b, "chat"), await recv(c, "chat")
    await req(b, type="react", id=pub["id"], emoji="👍")
    for ws in (a, b, c):                                          # everyone in the chat sees the count
        r = await recv(ws, "reactions")
        assert r == {"type": "reactions", "id": pub["id"], "reactions": {"👍": ["bob"]}}, r
    await req(b, type="react", id=pub["id"], emoji="👍")          # same again = take it back
    for ws in (a, b, c):
        assert (await recv(ws, "reactions"))["reactions"] == {}
    await req(b, type="react", id=pub["id"], emoji="💩")          # not in the list
    assert (await next_msg(b))["text"] == "Bad reaction"
    await req(b, type="react", id=True, emoji="👍")
    assert (await next_msg(b))["text"] == "Bad reaction"
    await req(a, type="private", to="carol", text="just us")    # bob cannot react to a private message
    priv = await recv(a, "private")                             # (alice blocked bob in blocks_test)
    await req(b, type="react", id=priv["id"], emoji="❤️")
    assert (await next_msg(b))["text"] == "No such message"
    await req(c, type="react", id=999999, emoji="❤️")
    assert (await recv(c, "error"))["text"] == "No such message"
    await req(a, type="react", id=pub["id"], emoji="❤️")          # stays for the history check

    # pins: group "pins" with alice and bob; carol is not a member
    await req(a, type="group_create", group="pins")
    while (await recv(b, "groups"))["groups"].get("pins") != ["alice"]:   # created before bob joins
        pass
    await req(b, type="group_join", group="pins")
    while (await recv(a, "requests"))["pending"].get("pins") != ["bob"]:
        pass
    await req(a, type="group_approve", group="pins", name="bob")
    while (await recv(a, "groups"))["groups"].get("pins") != ["alice", "bob"]:
        pass
    await req(a, type="group_msg", group="pins", text="read the rules")
    gm = await recv(a, "group_msg")
    await req(c, type="pin", group="pins", id=gm["id"])
    assert (await recv(c, "error"))["text"] == "You are not in this group"
    await req(a, type="pin", group="pins", id=pub["id"])          # a public message cannot be pinned here
    assert (await recv(a, "error"))["text"] == "You can only pin a message of this chat"
    await req(b, type="pin", group="pins", id=gm["id"])
    for ws in (a, b):
        p = await recv(ws, "pinned")
        assert p["chat"] == "#pins" and p["message"]["text"] == "read the rules", p
    # pins in the public chat and in a private chat
    await req(c, type="pin", chat="public", id=pub["id"])
    for ws in (a, b, c):
        p = await recv(ws, "pinned")
        assert p["chat"] == "public" and p["message"]["id"] == pub["id"], p
    await req(b, type="pin", chat="@alice", id=priv["id"])        # alice -> carol: not bob's chat
    assert (await recv(b, "error"))["text"] == "You can only pin a message of this chat"
    await req(c, type="pin", chat="@ALICE", id=priv["id"])
    pa, pc = await recv(a, "pinned"), await recv(c, "pinned")
    assert pa["chat"] == "@carol" and pc["chat"] == "@alice" and pa["message"]["id"] == priv["id"], (pa, pc)
    await req(a, type="unpin", chat="@carol")
    assert (await recv(c, "pinned"))["message"] is None
    await req(a, type="unpin", chat="public")
    assert (await recv(b, "pinned"))["message"] is None
    await req(a, type="pin", chat="nowhere", id=pub["id"])
    assert (await recv(a, "error"))["text"] == "Unknown chat"
    # adding people to a group
    await req(c, type="group_add", group="pins", name="alice")
    assert (await recv(c, "error"))["text"] == "You are not in this group"
    await req(a, type="group_add", group="pins", name="nobody")
    assert (await recv(a, "error"))["text"] == "No such user"
    await req(a, type="group_add", group="pins", name="BOB")
    assert (await recv(a, "error"))["text"] == "bob is already in #pins"
    await req(a, type="group_add", group="pins", name="Carol")
    while (await recv(c, "groups"))["groups"].get("pins") != ["alice", "bob", "carol"]:
        pass
    h = await recv(c, "history")                                     # carol gets the group's past messages
    assert any(m["text"] == "read the rules" for m in h["messages"]), h
    # admin: alice created "pins", so only she adds and removes people
    await req(b, type="group_add", group="pins", name="carol")
    assert (await recv(b, "error"))["text"] == "Only the admin can add or remove people"
    await req(b, type="group_kick", group="pins", name="carol")
    assert (await recv(b, "error"))["text"] == "Only the admin can add or remove people"
    await req(a, type="group_kick", group="pins", name="alice")
    assert (await recv(a, "error"))["text"] == "You are the admin: use Leave group"
    await req(a, type="group_kick", group="pins", name="carol")
    g = await recv(c, "groups")
    while g["groups"].get("pins") != ["alice", "bob"]:
        g = await recv(c, "groups")
    assert g["admins"]["pins"] == "alice", g
    await req(c, type="group_join", group="pins")                     # removed: she can only ask again
    while (await recv(a, "requests"))["pending"].get("pins") != ["carol"]:
        pass
    await req(a, type="group_decline", group="pins", name="carol")
    while (await recv(c, "system"))["text"] != "Your request to join #pins was declined":
        pass
    await req(a, type="group_add", group="pins", name="carol")        # the admin can still add her
    while (await recv(c, "groups"))["groups"].get("pins") != ["alice", "bob", "carol"]:
        pass
    # the admin leaves: the next member takes over; the last one out deletes the group
    await req(c, type="group_create", group="adm")
    await req(b, type="group_join", group="adm")
    while (await recv(c, "requests"))["pending"].get("adm") != ["bob"]:
        pass
    await req(c, type="group_approve", group="adm", name="bob")
    while (await recv(c, "groups"))["groups"].get("adm") != ["bob", "carol"]:
        pass
    await req(c, type="group_leave", group="adm")
    g = await recv(b, "groups")
    while g["groups"].get("adm") != ["bob"]:
        g = await recv(b, "groups")
    assert g["admins"]["adm"] == "bob", g
    await req(b, type="group_leave", group="adm")
    g = await recv(b, "groups")
    while "adm" in g["groups"]:
        g = await recv(b, "groups")
    assert "adm" not in g["admins"], g
    for ws in (a, b, c):
        await ws.close()
    # after login: reactions are in the history, the pin is sent too
    a, _ = await login("alice@test.com")
    h = {m["id"]: m for m in (await recv(a, "history"))["messages"]}
    assert h[pub["id"]]["reactions"] == {"❤️": ["alice"]}, h[pub["id"]]
    assert (await recv(a, "pinned"))["message"]["id"] == gm["id"]
    await req(a, type="unpin", group="pins")
    assert (await recv(a, "pinned"))["message"] is None
    await a.close()


async def edit_delete_test():
    # --- edit, delete for me / for everyone, clear chat, last seen ---
    a, _ = await login("alice@test.com")
    c, _ = await login("carol@test.com")
    await req(c, type="chat", text="typo heer")
    m = await recv(a, "chat")
    await recv(c, "chat")
    await req(c, type="edit", id=m["id"], text="typo here")
    for ws in (a, c):
        e = await recv(ws, "edited")
        assert (e["id"], e["text"]) == (m["id"], "typo here"), e
    await req(a, type="edit", id=m["id"], text="hacked")                  # not her message
    assert (await recv(a, "error"))["text"] == "You can only edit your own text messages"
    await req(a, type="delete", id=m["id"], everyone=True)
    assert (await recv(a, "error"))["text"] == "You can only delete your own messages for everyone"
    await req(a, type="delete", id=m["id"], everyone=False)              # delete for me
    assert (await recv(a, "hidden"))["ids"] == [m["id"]]
    await req(c, type="delete", id=m["id"], everyone=True)               # delete for everyone
    assert (await recv(c, "deleted"))["id"] == m["id"]
    await req(c, type="edit", id=m["id"], text="again")                  # a deleted message cannot be edited
    assert (await recv(c, "error"))["text"] == "You can only edit your own text messages"
    await req(a, type="private", to="carol", text="private one")
    await recv(c, "private")
    await req(a, type="clear", chat="@CAROL")                             # clear the chat with carol, for alice
    assert (await recv(a, "cleared"))["chat"] == "@carol"
    await req(a, type="clear", chat="@nobody")
    assert (await recv(a, "error"))["text"] == "Unknown chat"
    await c.close()
    u = await recv(a, "users")
    while "carol" in u["users"]:                                         # wait for carol to be offline
        u = await recv(a, "users")
    assert u["seen"]["carol"] > time.time() - 60, u["seen"]
    await a.close()
    a, _ = await login("alice@test.com")
    h = {x["id"]: x for x in (await recv(a, "history"))["messages"]}
    assert m["id"] not in h                                              # deleted for alice only
    assert all(x["text"] != "private one" for x in h.values())          # cleared chat
    await a.close()
    c, _ = await login("carol@test.com")
    h = {x["id"]: x for x in (await recv(c, "history"))["messages"]}
    assert h[m["id"]].get("deleted") is True and h[m["id"]]["text"] == "", h[m["id"]]
    assert any(x["text"] == "private one" for x in h.values())          # carol still has it
    await c.close()


async def profile_test():
    # --- change password, profile picture (carol) ---
    old_c, old_token = await login("carol@test.com")
    await old_c.close()
    c, token = await login("carol@test.com")
    await req(c, type="change_password", old="wrong-one", new="password2")
    assert (await recv(c, "error"))["text"] == "Wrong current password"
    await req(c, type="change_password", old="password1", new="short")
    assert (await recv(c, "error"))["text"] == "New password: 8-64 characters"
    await req(c, type="change_password", old="password1", new="password2")
    await recv(c, "password_changed")
    async with connect(URL) as x:                                     # the older session is logged out
        await req(x, type="resume", token=old_token)
        assert (await recv(x, "logged_out"))["text"] == "Session expired, please log in"
        await req(x, type="login", email="carol@test.com", password="password1")
        assert (await recv(x, "error"))["text"] == "Wrong email or password"

    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 100
    await req(c, type="file_start", to="avatar", name="me.png", size=2 * 1024 * 1024)
    assert (await recv(c, "error"))["text"] == "Profile picture: max 1 MB"
    await upload(c, "avatar", "me.txt", b"not an image")
    assert (await recv(c, "error"))["text"] == "Profile picture: PNG, JPEG, GIF or WebP only"
    await upload(c, "avatar", "me.png", png)
    u = await recv(c, "users")
    while "carol" not in u["avatars"]:
        u = await recv(c, "users")
    fid = u["avatars"]["carol"]
    a, token_a = await login("alice@test.com")                        # any logged-in user may see it
    status, headers, body = http_get(f"/files/{fid}?token={token_a}")
    assert (status, headers["Content-Type"], body) == (200, "image/png", png), status
    assert http_get(f"/files/{fid}")[0] == 403                        # but not without logging in
    await req(c, type="avatar_remove")
    u = await recv(c, "users")
    while "carol" in u["avatars"]:
        u = await recv(c, "users")
    assert http_get(f"/files/{fid}?token={token_a}")[0] == 404        # old picture is gone
    await req(c, type="change_password", old="password2", new="password1")   # back, for the other tests
    await recv(c, "password_changed")
    await a.close()
    await c.close()


async def restart_test():
    # --- phase 5: a new server process on the same database: history and groups survived ---
    async with connect(URL) as a:
        await req(a, type="login", email="alice@test.com", password="password1")
        g = await recv(a, "groups")
        assert g["groups"]["keep"] == ["alice"] and g["admins"]["pins"] == "alice", g   # admins survive
        h = await recv(a, "history")
        texts = [m["text"] for m in h["messages"]]
        assert texts.count("marker") == 1 and "while you were away" in texts, texts
        ids = [m["id"] for m in h["messages"]]
        assert ids == sorted(ids) and len(set(ids)) == len(ids), ids   # oldest first, no duplicates
        # message ids keep counting after a restart (no clash with the stored ones)
        await req(a, type="chat", text="after restart")
        assert (await next_msg(a))["id"] > max(ids)
    # blocks survive a restart, and unblock works
    async with connect(URL) as a:
        await req(a, type="login", email="alice@test.com", password="password1")
        assert (await recv(a, "blocked"))["names"] == ["bob"]
        assert (await recv(a, "archived"))["chats"] == ["@carol"]        # archived chats survive too
        await req(a, type="unblock", name="bob")
        assert (await recv(a, "blocked"))["names"] == []
        await req(a, type="private", to="bob", text="friends again")
        assert (await next_msg(a))["text"] == "friends again"
    # logins survive a restart: the token from the previous server process still works
    async with connect(URL) as a:
        await req(a, type="resume", token=OLD_TOKEN)
        assert (await recv(a, "welcome"))["name"] == "alice"
        # logout: the token is deleted, and the same connection can log in again
        await req(a, type="logout")
        assert (await recv(a, "logged_out"))["text"] == "You have logged out"
        await req(a, type="chat", text="after logout")
        assert (await next_msg(a))["text"] == "Not allowed"
        await req(a, type="login", email="alice@test.com", password="password1")
        assert (await recv(a, "welcome"))["name"] == "alice"
    async with connect(URL) as b:
        await req(b, type="resume", token=OLD_TOKEN)
        assert (await recv(b, "logged_out"))["text"] == "Session expired, please log in"


asyncio.run(main())
