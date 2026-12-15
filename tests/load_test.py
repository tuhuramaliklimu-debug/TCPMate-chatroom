"""Phase 6: 10 users at the same time. Run from the tcpmate folder:  python tests/load_test.py

Starts its own server (port 8797, temporary database: your real accounts are never touched) with the
REAL limits (5 requests per 5 s per connection). 10 users connect at once and use every kind of
delivery. The test checks that each message reaches exactly the right people, once, in order,
and measures how long it takes.
"""
import asyncio
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from websockets.asyncio.client import connect

USERS = 10
PORT = 8797
GAP = 1.1                  # seconds between one user's requests: stays under 5 per 5 s, like a real person
BACKEND = Path(__file__).resolve().parent.parent / "backend"
TMP = Path(tempfile.mkdtemp())
SERVER_CODE = f"""
import asyncio, database, server
from pathlib import Path
database.DB = r"{TMP / 'load.db'}"
server.UPLOADS = Path(r"{TMP / 'uploads'}")
server.CERT = Path(r"{TMP / 'no-cert.pem'}")     # plain ws:// even if backend/cert.pem exists
server.PORT = {PORT}
asyncio.run(server.main())
"""
URL = f"ws://127.0.0.1:{PORT}"


class User:
    """One simulated person: a WebSocket, and an inbox filled by a reader task."""

    def __init__(self, i):
        self.name = f"user{i}"
        self.inbox = []
        self.last = 0.0
        self.token = None

    async def open(self):
        self.ws = await connect(URL, max_size=None)
        self.reader = asyncio.create_task(self.read())

    async def read(self):
        try:
            async for raw in self.ws:
                m = json.loads(raw)
                m["_at"] = time.perf_counter()     # arrival time, for latency
                self.inbox.append(m)
        except Exception:
            pass                                   # connection dropped on purpose (Wi-Fi loss test)

    async def send(self, **msg):
        wait = self.last + GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self.last = time.monotonic()
        if "text" in msg:                          # stamp the send time now, after the pacing wait
            msg["text"] = msg["text"].replace("@T", f"{time.perf_counter():.6f}")
        await self.ws.send(json.dumps(msg))

    def got(self, kind, tag=None):
        """Messages of this type (and, for test messages, with this tag in the text)."""
        return [m for m in self.inbox if m["type"] == kind and (tag is None or str(m.get("text", "")).startswith(tag + "|"))]


async def until(check, what, timeout=15):
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for: {what}")
        await asyncio.sleep(0.02)


def text(tag, sender, seq):
    return f"{tag}|{sender}|{seq}|@T"          # @T becomes the send time: it travels inside the message


def check_delivery(users, kind, tag, expected, latencies):
    """Every user got exactly the expected messages: none lost, none twice, each sender in order."""
    for u in users:
        msgs = u.got(kind, tag)
        ids = [m["id"] for m in msgs]
        assert len(ids) == len(set(ids)), f"{u.name}: duplicate {tag} messages"
        want = expected(u)
        have = sorted((m["text"].split("|")[1], int(m["text"].split("|")[2])) for m in msgs)
        assert have == sorted(want), f"{u.name}: {tag} expected {len(want)}, got {len(have)}"
        per_sender = {}
        for m in msgs:                              # TCP keeps order: each sender's numbers must rise
            _, sender, seq, _ = m["text"].split("|")
            assert int(seq) > per_sender.get(sender, -1), f"{u.name}: {tag} from {sender} out of order"
            per_sender[sender] = int(seq)
        latencies += [(m["_at"] - float(m["text"].split("|")[3])) * 1000 for m in msgs]
    return sum(len(expected(u)) for u in users)


def report(label, value):
    print(f"  {label:<48} {value}")


def ms(values):
    values = sorted(values)
    p95 = values[int(len(values) * 0.95) - 1]
    return f"latency avg {statistics.mean(values):.1f} ms, p95 {p95:.1f} ms, max {values[-1]:.1f} ms"


async def run():
    users = [User(i) for i in range(USERS)]
    names = [u.name for u in users]
    admin = users[0]
    all_lat = []

    # 1. everyone connects and registers at the same moment
    t = time.perf_counter()
    await asyncio.gather(*(u.open() for u in users))
    await asyncio.gather(*(u.send(type="register", email=f"{u.name}@load.test", nickname=u.name,
                                  password="password1") for u in users))
    await until(lambda: all(u.got("welcome") for u in users), "10 welcomes")
    for u in users:
        u.token = u.got("welcome")[0]["token"]
    await until(lambda: all(u.got("users") and len(u.got("users")[-1]["users"]) == USERS for u in users),
                "everyone sees 10 online")
    report("10 TCP connections + register at once", f"{time.perf_counter() - t:.2f} s, all 10 see 10 online")

    # 2. a group: 9 people ask to join, the admin approves each
    t = time.perf_counter()
    await admin.send(type="group_create", group="load")
    await until(lambda: all("load" in (u.got("groups") or [{"groups": {}}])[-1]["groups"] for u in users), "group visible")
    await asyncio.gather(*(u.send(type="group_join", group="load") for u in users[1:]))
    await until(lambda: len((admin.got("requests") or [{"pending": {}}])[-1]["pending"].get("load", [])) == USERS - 1,
                "9 join requests")
    for u in users[1:]:
        await admin.send(type="group_approve", group="load", name=u.name)
    await until(lambda: all(len(u.got("groups")[-1]["groups"].get("load", [])) == USERS for u in users), "10 members")
    report("group: 9 requests + 9 approvals", f"{time.perf_counter() - t:.2f} s (paced by the rate limit)")

    # 3. public chat: everyone sends 5 at the same time -> each message to all 10 (broadcast)
    lat = []

    async def burst(u, n, tag, **where):
        for i in range(n):
            await u.send(text=text(tag, u.name, i), **where)

    await asyncio.gather(*(burst(u, 5, "pub", type="chat") for u in users))
    await until(lambda: all(len(u.got("chat", "pub")) == 50 for u in users), "500 public deliveries", 30)
    n = check_delivery(users, "chat", "pub", lambda u: [(s, i) for s in names for i in range(5)], lat)
    report(f"broadcast: 50 messages -> {n} deliveries", f"{n}/{n}, 0 lost, 0 twice, in order, {ms(lat)}")
    all_lat += lat

    # 4. private ring: user i -> user i+1. Only those two may see it (unicast)
    lat = []
    await asyncio.gather(*(u.send(type="private", to=names[(i + 1) % USERS], text=text("prv", u.name, 0))
                           for i, u in enumerate(users)))
    await until(lambda: all(len(u.got("private", "prv")) == 2 for u in users), "private ring")
    n = check_delivery(users, "private", "prv",
                       lambda u: [(u.name, 0), (names[(names.index(u.name) - 1) % USERS], 0)], lat)
    report(f"unicast: 10 private messages", f"each reached only sender + receiver, {ms(lat)}")
    all_lat += lat

    # 5. group: every member sends 2 -> 20 to each member (multicast)
    lat = []
    await asyncio.gather(*(burst(u, 2, "grp", type="group_msg", group="load") for u in users))
    await until(lambda: all(len(u.got("group_msg", "grp")) == 20 for u in users), "200 group deliveries", 30)
    n = check_delivery(users, "group_msg", "grp", lambda u: [(s, i) for s in names for i in range(2)], lat)
    report(f"multicast: 20 group messages -> {n} deliveries", f"{n}/{n}, 0 lost, 0 twice, in order, {ms(lat)}")
    all_lat += lat

    # 6. a 1 MB file to the group, then all 10 download it over HTTP at the same time
    data = os.urandom(1024 * 1024)
    t = time.perf_counter()
    sender = users[1]
    await sender.send(type="file_start", to="#load", name="big.bin", size=len(data))
    await until(lambda: sender.got("upload_ready"), "upload_ready")
    for i in range(0, len(data), 32 * 1024):
        await sender.ws.send(data[i:i + 32 * 1024])          # binary frames: not counted by the rate limit
    file_msg = lambda u: [m for m in u.got("group_msg") if m.get("file")]
    await until(lambda: all(file_msg(u) for u in users), "file message to all 10")
    up = time.perf_counter() - t
    fid = file_msg(admin)[0]["file"]["id"]

    def download(u):
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/files/{fid}?token={u.token}") as r:
            return hashlib.sha256(r.read()).hexdigest()

    t = time.perf_counter()
    hashes = await asyncio.gather(*(asyncio.to_thread(download, u) for u in users))
    assert set(hashes) == {hashlib.sha256(data).hexdigest()}, "a download was corrupted"
    report("1 MB file: upload (32 KB frames) + notify 10", f"{up:.2f} s")
    report("1 MB file: 10 HTTP downloads at once", f"{time.perf_counter() - t:.2f} s, all 10 byte-identical (SHA-256)")

    # 7. one user loses Wi-Fi (TCP dropped, no close frame), misses messages, comes back
    lost = users[9]
    lost.ws.transport.abort()
    await until(lambda: any(m.get("text") == f"{lost.name} left" for m in admin.got("system")), "left notice")
    for i in range(3):
        await admin.send(type="chat", text=text("off", admin.name, i))
    await admin.send(type="private", to=lost.name, text=text("offp", admin.name, 0))
    await until(lambda: len(admin.got("chat", "off")) == 3 and admin.got("private", "offp"), "offline messages sent")
    lost.inbox = []
    await lost.open()
    await lost.send(type="resume", token=lost.token)       # same session, no password
    await until(lambda: lost.got("history"), "history after reconnect")
    texts = [m["text"].split("|")[0] for m in lost.got("history")[0]["messages"]]
    assert texts.count("off") == 3 and texts.count("offp") == 1, "missed messages not delivered"
    report("drop TCP, miss 4 messages, resume", "all 4 delivered from history (offline messages)")

    # 8. nothing went wrong anywhere, and the server still answers
    errors = [(u.name, m["text"]) for u in users for m in u.inbox if m["type"] == "error"]
    assert not errors, f"unexpected errors: {errors}"
    assert urllib.request.urlopen(f"http://127.0.0.1:{PORT}/").status == 200
    report("errors / rate-limit refusals", "0")
    report("all messages", ms(all_lat))
    for u in users:
        await u.ws.close()


async def main():
    print(f"TCPMate load test: {USERS} users, real limits (5 requests / 5 s per connection)")
    server = await asyncio.create_subprocess_exec(sys.executable, "-c", SERVER_CODE, cwd=BACKEND)
    try:
        await asyncio.sleep(1.5)                   # time for the server to start listening
        start = time.perf_counter()
        await run()
        print(f"PASSED in {time.perf_counter() - start:.1f} s")
    finally:
        server.kill()                              # always stop the test server, even if a check failed
        await server.wait()


if __name__ == "__main__":
    asyncio.run(main())
