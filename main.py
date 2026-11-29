import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

import requests
from flask import Flask, Response, request

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=256 * 1024)
ID = re.compile(r"[1-9][0-9]{0,19}")


@contextmanager
def state():
    root = Path(os.environ.get("STATE_DIR", "."))
    with closing(sqlite3.connect(root / "moderation.sqlite3", timeout=10)) as db, db:
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("CREATE TABLE entries (kind TEXT, id TEXT, value TEXT NOT NULL, PRIMARY KEY(kind,id))")
                for kind, file in (("ban", "blocked.json"), ("user", "users.json")):
                    path = root / file
                    raw = path.read_text(encoding="utf-8").strip() if path.exists() else ""
                    data = json.loads(raw) if raw else {}
                    if not isinstance(data, dict):
                        raise ValueError(f"Invalid legacy state in {file}")
                    db.executemany("INSERT INTO entries VALUES (?,?,?)",
                                   ((kind, str(key), json.dumps(value)) for key, value in data.items()))
                db.execute("PRAGMA user_version=1")
            db.commit()
        yield db


def put(db, kind, key, value):
    db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?)", (kind, key, json.dumps(value)))


def read(db, kind, key):
    row = db.execute("SELECT value FROM entries WHERE kind=? AND id=?", (kind, key)).fetchone()
    return json.loads(row[0]) if row else {}


def authorized(header, env):
    expected = os.environ.get(env, "")
    supplied = request.headers.get(header, "")
    return bool(expected) and hmac.compare_digest(supplied.encode(), expected.encode())


def get_user_info(user_id):
    try:
        response = requests.get(f"https://users.roblox.com/v1/users/{user_id}", timeout=5)
        response.raise_for_status()
        data = response.json()
        name = data.get("name") or "Unknown"
        return f"{data.get('displayName') or name} (@{name})"
    except (requests.RequestException, ValueError, AttributeError):
        return user_id


def send(text):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    for offset in range(0, len(text), 4000):
        try:
            response = requests.post(url, data={"chat_id": os.environ["TELEGRAM_CHAT_ID"],
                                               "text": text[offset:offset + 4000]}, timeout=10)
            response.raise_for_status()
        except requests.RequestException:
            app.logger.warning("Could not deliver Telegram reply")
            return


def active(ban):
    return bool(ban.get("perm") or ban.get("expire", 0) > time.time())


def command(chat, text, update_id):
    parts = text.split()
    with state() as db:
        db.execute("BEGIN IMMEDIATE")
        # Telegram retries undelivered updates. Consume each command only once.
        if db.execute("SELECT 1 FROM entries WHERE kind='seen' AND id=?", (update_id,)).fetchone():
            return None
        put(db, "seen", update_id, int(time.time()))
        db.execute("DELETE FROM entries WHERE kind='seen' AND CAST(value AS INTEGER) < ?",
                   (int(time.time()) - 2 * 86400,))
        pending = read(db, "pending", chat)
        cmd = parts[0]
        if pending:
            uid = pending["id"]
            minutes = pending.get("mins")
            ban = {"perm": minutes is None, "msg": text}
            if minutes is not None:
                ban["expire"] = time.time() + minutes * 60
            put(db, "ban", uid, ban)
            db.execute("DELETE FROM entries WHERE kind='pending' AND id=?", (chat,))
            result = f"{'PERM BANNED' if minutes is None else f'TEMP BANNED ({minutes}m)'}\nID: {uid}\nReason: {text}"
        elif cmd in ("/add", "/tempban", "/remove"):
            if len(parts) < 2 or not ID.fullmatch(parts[1]):
                return "Enter a positive numeric Roblox user ID."
            uid = parts[1]
            if cmd == "/remove":
                db.execute("DELETE FROM entries WHERE kind='ban' AND id=?", (uid,))
                result = f"UNBANNED\nID: {uid}"
            else:
                entry = {"id": uid}
                if cmd == "/tempban":
                    if len(parts) != 3 or not re.fullmatch(r"[0-9]{1,7}", parts[2]) or int(parts[2]) < 1:
                        return "Enter the duration as a positive number of minutes."
                    entry["mins"] = int(parts[2])
                put(db, "pending", chat, entry)
                result = f"{'PERM BAN' if cmd == '/add' else 'TEMP BAN (' + parts[2] + 'm)'}\nID: {uid}\nType kick reason:"
        elif cmd == "/clear":
            db.execute("DELETE FROM entries WHERE kind='ban'")
            return "All bans cleared!"
        elif cmd == "/list":
            rows = [(key, json.loads(value)) for key, value in db.execute("SELECT id,value FROM entries WHERE kind='ban'")]
            rows = [(key, val) for key, val in rows if active(val)]
            if not rows:
                return "No one blocked."
        elif cmd == "/users":
            rows = db.execute("SELECT id,value FROM entries WHERE kind='user' ORDER BY id").fetchall()
            if not rows:
                return "No users tracked yet."
            lines = []
            for key, value in rows:
                user = json.loads(value)
                stamp = datetime.fromtimestamp(user['time']).strftime('%d %b %I:%M %p')
                lines.append(f"{user.get('display', key)} (@{user.get('username', key)})\n   ID: {key}\n   Time: {stamp}")
            return "SCRIPT USERS:\n\n" + "\n\n".join(lines)
        else:
            return None
    if not pending and cmd == "/list":
        lines = []
        for key, val in rows:
            duration = "PERM" if val.get("perm") else f"{max(0, int((val['expire'] - time.time())/60))}m left"
            lines.append(f"{get_user_info(key)}\n   ID: {key} [{duration}]\n   Reason: {val.get('msg', '')}")
        return "BLOCKED USERS:\n\n" + "\n\n".join(lines)
    return f"{result}\nName: {get_user_info(uid)}"


@app.route("/", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return "OK"
    if not all(os.environ.get(key) for key in ("TELEGRAM_CHAT_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET")):
        return "Webhook unavailable", 503
    if not authorized("X-Telegram-Bot-Api-Secret-Token", "TELEGRAM_WEBHOOK_SECRET"):
        return "Forbidden", 403
    update = request.get_json(silent=True)
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return "Invalid update", 400
    msg = update.get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("chat"), dict):
        return "OK"
    chat = str(msg["chat"].get("id"))
    text = msg.get("text")
    if chat == os.environ["TELEGRAM_CHAT_ID"] and isinstance(text, str) and text.strip():
        reply = command(chat, text.strip(), str(update["update_id"]))
        if reply:
            send(reply)
    return "OK"


@app.get("/check/<user_id>")
def check(user_id):
    with state() as db:
        return Response("true" if active(read(db, "ban", user_id)) else "false", mimetype="text/plain")


@app.get("/track/<user_id>/<username>/<display>")
def track(user_id, username, display):
    if not authorized("X-Tracking-Secret", "TRACKING_SECRET"):
        return "Forbidden", 403
    if not ID.fullmatch(user_id) or max(len(username), len(display)) > 128:
        return "Invalid user", 400
    with state() as db:
        put(db, "user", user_id, {"username": username, "display": display, "time": time.time()})
    return "OK"


@app.get("/reason/<user_id>")
def reason(user_id):
    with state() as db:
        ban = read(db, "ban", user_id)
        return Response(ban.get("msg", "Banned by Subhu Jaat") if active(ban) else "", mimetype="text/plain")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
