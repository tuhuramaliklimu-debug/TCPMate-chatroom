"""TCPMate database (SQLite): users with salted password hashes, messages, group members.

These functions use blocking file I/O (and scrypt is slow on purpose),
so server.py never calls them directly on the event loop: always in a worker thread.
"""
import hashlib
import hmac
import os
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent / "tcpmate.db"
HISTORY = 100           # public messages sent at login (private and group: twice this)


def run(sql, args=(), all_rows=False):
    """Run one SQL statement in its own connection (safe to call from any thread).
    Returns the first row, or every row with all_rows=True."""
    db = sqlite3.connect(DB)
    try:
        with db:                        # commits on success, rolls back on error
            cur = db.execute(sql, args)
            return cur.fetchall() if all_rows else cur.fetchone()
    finally:
        db.close()


def init():
    # the email is the login; the nickname is what other users see.
    # COLLATE NOCASE: "Alice" and "alice" count as the same, for both
    run("CREATE TABLE IF NOT EXISTS users ("
        " email TEXT PRIMARY KEY COLLATE NOCASE,"
        " nickname TEXT NOT NULL UNIQUE COLLATE NOCASE,"
        " salt BLOB NOT NULL,"
        " hash BLOB NOT NULL)")
    # last_seen = id of the newest message when the user last went offline: newer ones are "new".
    # Added in phase 5, so a database from an earlier phase gets the column here.
    if "last_seen" not in [col[1] for col in run("PRAGMA table_info(users)", all_rows=True)]:
        run("ALTER TABLE users ADD COLUMN last_seen INTEGER NOT NULL DEFAULT 0")
    # seen_at = time the user last went offline ("last seen 5 min ago")
    if "seen_at" not in [col[1] for col in run("PRAGMA table_info(users)", all_rows=True)]:
        run("ALTER TABLE users ADD COLUMN seen_at REAL NOT NULL DEFAULT 0")
    # avatar = file id of the profile picture in backend/uploads (NULL = initials)
    if "avatar" not in [col[1] for col in run("PRAGMA table_info(users)", all_rows=True)]:
        run("ALTER TABLE users ADD COLUMN avatar TEXT")
    # every message. id is chosen by the server, so a live message and its stored copy share it
    run("CREATE TABLE IF NOT EXISTS messages ("
        " id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL,"              # 'chat' (public), 'private' or 'group'
        " sender TEXT NOT NULL,"
        " target TEXT COLLATE NOCASE,"      # receiver (private) or group name (group); NULL for public
        " text TEXT NOT NULL,"
        " time REAL NOT NULL)")
    # shared files (phase 5): the message text is the file name; the bytes are in backend/uploads/<file_id>
    columns = [col[1] for col in run("PRAGMA table_info(messages)", all_rows=True)]
    # edited / deleted: 1 after "edit" or "delete for everyone"
    for column, sql_type in (("file_id", "TEXT"), ("file_size", "INTEGER"), ("file_type", "TEXT"),
                             ("edited", "INTEGER NOT NULL DEFAULT 0"), ("deleted", "INTEGER NOT NULL DEFAULT 0")):
        if column not in columns:
            run(f"ALTER TABLE messages ADD COLUMN {column} {sql_type}")   # fixed names only, no user text
    run("CREATE INDEX IF NOT EXISTS messages_by_target ON messages (kind, target)")
    run("CREATE INDEX IF NOT EXISTS messages_by_file ON messages (file_id)")
    run("CREATE TABLE IF NOT EXISTS group_members ("
        " grp TEXT NOT NULL, nickname TEXT NOT NULL, PRIMARY KEY (grp, nickname))")
    # login sessions, so a server restart does not log everyone out.
    # Only a SHA-256 of the token is stored: a copied database file cannot be used to log in.
    # reactions: one row per (message, user, emoji); pins: one pinned message per group
    run("CREATE TABLE IF NOT EXISTS reactions ("
        " msg_id INTEGER NOT NULL, nickname TEXT NOT NULL, emoji TEXT NOT NULL,"
        " PRIMARY KEY (msg_id, nickname, emoji))")
    run("CREATE TABLE IF NOT EXISTS pins (grp TEXT PRIMARY KEY, msg_id INTEGER NOT NULL)")
    # each group's admin (its creator), and join requests waiting for the admin's answer
    run("CREATE TABLE IF NOT EXISTS group_admins (grp TEXT PRIMARY KEY, admin TEXT NOT NULL)")
    run("CREATE TABLE IF NOT EXISTS group_requests ("
        " grp TEXT NOT NULL, nickname TEXT NOT NULL, PRIMARY KEY (grp, nickname))")
    # messages one user removed for themselves only ("delete for me", "clear chat")
    run("CREATE TABLE IF NOT EXISTS hidden ("
        " nickname TEXT NOT NULL, msg_id INTEGER NOT NULL, PRIMARY KEY (nickname, msg_id))")
    # blocker does not want anything from blocked (both are nicknames)
    run("CREATE TABLE IF NOT EXISTS blocks ("
        " blocker TEXT NOT NULL, blocked TEXT NOT NULL, PRIMARY KEY (blocker, blocked))")
    # chats a user archived, as they see them: "public", "@bob" or "#cn"
    run("CREATE TABLE IF NOT EXISTS archived ("
        " nickname TEXT NOT NULL, chat TEXT NOT NULL, PRIMARY KEY (nickname, chat))")
    run("CREATE TABLE IF NOT EXISTS sessions ("
        " token_hash TEXT PRIMARY KEY, nickname TEXT NOT NULL, expiry REAL NOT NULL)")


# ---- loaded once at server start ----

def nicknames():
    return [row[0] for row in run("SELECT nickname FROM users", all_rows=True)]


def load_groups():
    """{group: set of member nicknames}. A group exists while it has members."""
    groups = {}
    for grp, nickname in run("SELECT grp, nickname FROM group_members", all_rows=True):
        groups.setdefault(grp, set()).add(nickname)
    return groups


def load_admins():
    """{group: admin nickname}"""
    return dict(run("SELECT grp, admin FROM group_admins", all_rows=True))


def set_admin(grp, admin):
    """admin=None: the group is gone."""
    if admin is None:
        run("DELETE FROM group_admins WHERE grp = ?", (grp,))
    else:
        run("INSERT OR REPLACE INTO group_admins (grp, admin) VALUES (?, ?)", (grp, admin))


def load_requests():
    """{group: set of nicknames who asked to join}"""
    requests = {}
    for grp, nickname in run("SELECT grp, nickname FROM group_requests", all_rows=True):
        requests.setdefault(grp, set()).add(nickname)
    return requests


def add_request(grp, nickname):
    run("INSERT OR IGNORE INTO group_requests (grp, nickname) VALUES (?, ?)", (grp, nickname))


def remove_request(grp, nickname):
    """nickname=None: forget every request of the group (it was deleted)."""
    if nickname is None:
        run("DELETE FROM group_requests WHERE grp = ?", (grp,))
    else:
        run("DELETE FROM group_requests WHERE grp = ? AND nickname = ?", (grp, nickname))


def load_pins():
    """{pin key: pinned message id}. Key: group name, "*public" or "@alice|bob"."""
    return dict(run("SELECT grp, msg_id FROM pins", all_rows=True))


def load_blocks():
    """{blocker: set of nicknames they blocked}"""
    blocks = {}
    for blocker, blocked in run("SELECT blocker, blocked FROM blocks", all_rows=True):
        blocks.setdefault(blocker, set()).add(blocked)
    return blocks


def load_sessions(now):
    """{token hash: (nickname, expiry)} of sessions still valid; expired ones are deleted."""
    run("DELETE FROM sessions WHERE expiry < ?", (now,))
    rows = run("SELECT token_hash, nickname, expiry FROM sessions", all_rows=True)
    return {h: (nickname, expiry) for h, nickname, expiry in rows}


def last_message_id():
    return run("SELECT COALESCE(MAX(id), 0) FROM messages")[0]


# ---- called through the server's single database worker, one at a time, in order ----

def save_message(mid, kind, sender, target, text, time, file_id=None, file_size=None, file_type=None):
    run("INSERT INTO messages (id, kind, sender, target, text, time, file_id, file_size, file_type)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (mid, kind, sender, target, text, time, file_id, file_size, file_type))


def file_info(file_id):
    """(kind, sender, target, file_type, file name) of a shared file, or None."""
    return run("SELECT kind, sender, target, file_type, text FROM messages WHERE file_id = ?", (file_id,))


def save_session(token_hash, nickname, expiry):
    run("INSERT INTO sessions (token_hash, nickname, expiry) VALUES (?, ?, ?)", (token_hash, nickname, expiry))


def message_rows(ids):
    """Message rows (same columns as history) for these ids."""
    if not ids:
        return []
    marks = ", ".join("?" * len(ids))
    return run(f"{COLUMNS} WHERE id IN ({marks})", tuple(ids), all_rows=True)


def reactions_for(ids):
    """{message id: {emoji: [nicknames]}} for these ids (only messages that have reactions)."""
    result = {}
    for start in range(0, len(ids), 500):          # SQLite limits the number of ? marks in one query
        part = ids[start:start + 500]
        marks = ", ".join("?" * len(part))
        rows = run(f"SELECT msg_id, emoji, nickname FROM reactions WHERE msg_id IN ({marks})"
                   " ORDER BY rowid", tuple(part), all_rows=True)
        for mid, emoji, nickname in rows:
            result.setdefault(mid, {}).setdefault(emoji, []).append(nickname)
    return result


def toggle_reaction(mid, nickname, emoji):
    """Add the reaction, or take it away if it is there. Returns the message's reactions now."""
    key = (mid, nickname, emoji)
    if run("SELECT 1 FROM reactions WHERE msg_id = ? AND nickname = ? AND emoji = ?", key):
        run("DELETE FROM reactions WHERE msg_id = ? AND nickname = ? AND emoji = ?", key)
    else:
        run("INSERT INTO reactions (msg_id, nickname, emoji) VALUES (?, ?, ?)", key)
    return reactions_for([mid]).get(mid, {})


def set_pin(grp, mid):
    """Pin message `mid` in chat `grp` (a pin key, see server.pin_key); mid=None unpins."""
    if mid is None:
        run("DELETE FROM pins WHERE grp = ?", (grp,))
    else:
        run("INSERT OR REPLACE INTO pins (grp, msg_id) VALUES (?, ?)", (grp, mid))


def load_archived():
    """{nickname: set of chat keys they archived}"""
    archived = {}
    for nickname, chat in run("SELECT nickname, chat FROM archived", all_rows=True):
        archived.setdefault(nickname, set()).add(chat)
    return archived


def set_archived(nickname, chat, on):
    if on:
        run("INSERT OR IGNORE INTO archived (nickname, chat) VALUES (?, ?)", (nickname, chat))
    else:
        run("DELETE FROM archived WHERE nickname = ? AND chat = ?", (nickname, chat))


def add_block(blocker, blocked):
    run("INSERT OR IGNORE INTO blocks (blocker, blocked) VALUES (?, ?)", (blocker, blocked))


def remove_block(blocker, blocked):
    run("DELETE FROM blocks WHERE blocker = ? AND blocked = ?", (blocker, blocked))


def delete_session(token_hash):
    run("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def add_member(grp, nickname):
    run("INSERT OR IGNORE INTO group_members (grp, nickname) VALUES (?, ?)", (grp, nickname))


def remove_member(grp, nickname):
    run("DELETE FROM group_members WHERE grp = ? AND nickname = ?", (grp, nickname))


def set_last_seen(nickname, mid):
    run("UPDATE users SET last_seen = MAX(last_seen, ?) WHERE nickname = ?", (mid, nickname))


COLUMNS = ("SELECT id, kind, sender, target, text, time, file_id, file_size, file_type, edited, deleted"
           " FROM messages")


def history(nickname, my_groups):
    """Recent messages this user may read (oldest first), and their last_seen id."""
    rows = run(f"{COLUMNS} WHERE kind = 'chat' ORDER BY id DESC LIMIT ?", (HISTORY,), all_rows=True)
    rows += run(f"{COLUMNS} WHERE kind = 'private' AND (sender = ? COLLATE NOCASE OR target = ?)"
                " ORDER BY id DESC LIMIT ?", (nickname, nickname, HISTORY * 2), all_rows=True)
    if my_groups:
        marks = ", ".join("?" * len(my_groups))   # only "?" marks go into the SQL; the names are parameters
        rows += run(f"{COLUMNS} WHERE kind = 'group' AND target IN ({marks}) ORDER BY id DESC LIMIT ?",
                    (*my_groups, HISTORY * 2), all_rows=True)
    seen = run("SELECT last_seen FROM users WHERE nickname = ?", (nickname,))
    hidden = hidden_ids(nickname)
    return sorted(r for r in rows if r[0] not in hidden), (seen[0] if seen else 0)


def group_history(grp, nickname):
    """Recent messages of one group (for a new member), oldest first."""
    rows = run(f"{COLUMNS} WHERE kind = 'group' AND target = ? ORDER BY id DESC LIMIT ?",
               (grp, HISTORY * 2), all_rows=True)
    hidden = hidden_ids(nickname)
    return sorted(r for r in rows if r[0] not in hidden)


def hidden_ids(nickname):
    return {row[0] for row in run("SELECT msg_id FROM hidden WHERE nickname = ?", (nickname,), all_rows=True)}


def hide(nickname, ids):
    """Delete for me: these messages are no longer sent to this user."""
    for mid in ids:
        run("INSERT OR IGNORE INTO hidden (nickname, msg_id) VALUES (?, ?)", (nickname, mid))


def hide_chat(nickname, kind, other):
    """Clear a whole chat for this user: public, one group, or the private chat with `other`."""
    sql = "INSERT OR IGNORE INTO hidden (nickname, msg_id) SELECT ?, id FROM messages WHERE "
    if kind == "chat":
        run(sql + "kind = 'chat'", (nickname,))
    elif kind == "group":
        run(sql + "kind = 'group' AND target = ?", (nickname, other))
    else:
        run(sql + "kind = 'private' AND ((sender = ? COLLATE NOCASE AND target = ?)"
                  " OR (sender = ? COLLATE NOCASE AND target = ?))", (nickname, nickname, other, other, nickname))


def edit_message(mid, text):
    run("UPDATE messages SET text = ?, edited = 1 WHERE id = ?", (text, mid))


def delete_message(mid):
    """Delete for everyone: the row stays (ids keep their order) but text and file are gone."""
    run("UPDATE messages SET deleted = 1, text = '', file_id = NULL, file_size = NULL, file_type = NULL"
        " WHERE id = ?", (mid,))
    run("DELETE FROM reactions WHERE msg_id = ?", (mid,))


def load_avatars():
    """{nickname: file id of their profile picture}"""
    return dict(run("SELECT nickname, avatar FROM users WHERE avatar IS NOT NULL", all_rows=True))


def set_avatar(nickname, file_id):
    run("UPDATE users SET avatar = ? WHERE nickname = ?", (file_id, nickname))


def change_password(nickname, old, new):
    """Check the current password, then store the new one with a NEW salt. True if changed."""
    row = run("SELECT salt, hash FROM users WHERE nickname = ?", (nickname,))
    if row is None or not hmac.compare_digest(hash_password(old, row[0]), row[1]):
        return False
    salt = os.urandom(16)
    run("UPDATE users SET salt = ?, hash = ? WHERE nickname = ?", (salt, hash_password(new, salt), nickname))
    return True


def delete_other_sessions(nickname, keep_hash):
    """After a password change: every other device has to log in again."""
    run("DELETE FROM sessions WHERE nickname = ? AND token_hash != ?", (nickname, keep_hash))


def seen_times():
    """{nickname: time they last went offline}"""
    return dict(run("SELECT nickname, seen_at FROM users WHERE seen_at > 0", all_rows=True))


def set_seen_at(nickname, when):
    run("UPDATE users SET seen_at = ? WHERE nickname = ?", (when, nickname))


def hash_password(password, salt):
    # scrypt is slow and memory-hard, so guessing passwords from a stolen DB is expensive
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def register(email, nickname, password):
    """Create a user. Return None if OK, else an error text."""
    salt = os.urandom(16)               # new random salt per user: same password -> different hash
    try:
        run("INSERT INTO users (email, nickname, salt, hash) VALUES (?, ?, ?, ?)",
            (email, nickname, salt, hash_password(password, salt)))   # ? placeholders stop SQL injection
        return None
    except sqlite3.IntegrityError as e: # a UNIQUE column clashed; SQLite names it in the message
        return "Nickname already taken" if "nickname" in str(e) else "Email already registered"


def check_login(email, password):
    """Return the user's nickname if email and password are right, else None."""
    row = run("SELECT nickname, salt, hash FROM users WHERE email = ?", (email,))
    if row is None:
        hash_password(password, b"\0" * 16)   # same work as a real check: timing does not reveal which emails exist
        return None
    nickname, salt, stored_hash = row
    # compare_digest takes the same time wherever the bytes differ (no timing leak)
    return nickname if hmac.compare_digest(hash_password(password, salt), stored_hash) else None
