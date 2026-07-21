#!/usr/bin/env python3
"""BotHub — All-in-one Telegram Bot deployment platform."""

import os, sys, json, time, shutil, signal, threading, subprocess, urllib.request
from pathlib import Path
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, jsonify, session, flash
)
from flask_session import Session
import bcrypt

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "bothub-khalid-secret-2026")
app.config.update(
    SESSION_TYPE="filesystem",
    SESSION_FILE_DIR=os.path.join(app.root_path, "data", "sessions"),
    SESSION_PERMANENT=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
os.makedirs(app.config["SESSION_FILE_DIR"], exist_ok=True)
Session(app)

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
BOTS_DIR = BASE_DIR / "bots"
USERS_PATH = DATA_DIR / "users.json"
BOTS_PATH = DATA_DIR / "bots.json"
for d in [DATA_DIR, BOTS_DIR]:
    d.mkdir(parents=True, exist_ok=True)
for f in [USERS_PATH, BOTS_PATH]:
    if not f.exists():
        f.write_text("[]")

PORT = int(os.environ.get("PORT", 5000))
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "nyash")
APP_PY_URL = "https://raw.githubusercontent.com/FuriousGamer414/telegram-python-userbot/main/app.py"
BOT_REQUIREMENTS = ["telethon", "python-dotenv", "aiohttp", "yt-dlp", "hachoir",
                    "python-dateutil", "Pillow", "gtts"]

UP_SINCE = datetime.now(timezone.utc)
running_bots = {}
_lock = threading.Lock()

# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------
def _jload(p):
    try: return json.loads(p.read_text() or "[]")
    except: return []

def _jsave(p, d):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, default=str))
    tmp.replace(p)

def _find_user(username):
    for u in _jload(USERS_PATH):
        if u.get("username") == username: return u
    return None

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def d(*a, **kw):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Not authenticated"}), 401
            flash("Sign in first.", "warning")
            return redirect(url_for("index"))
        return f(*a, **kw)
    return d

@app.route("/api/register", methods=["POST"])
def api_register():
    d = request.get_json(silent=True) or {}
    username = (d.get("username") or "").strip()
    password = (d.get("password") or "").strip()
    email = (d.get("email") or "").strip()
    if not all([username, password, email]) or len(username) < 3 or len(password) < 6:
        return jsonify({"error": "Username 3+, password 6+, email required"}), 400
    if _find_user(username):
        return jsonify({"error": "Username taken"}), 409
    users = _jload(USERS_PATH)
    uid = max((u.get("id", 0) for u in users), default=0) + 1
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    users.append({"id": uid, "username": username, "password": hashed,
                  "email": email, "created_at": datetime.now(timezone.utc).isoformat()})
    _jsave(USERS_PATH, users)
    session["user_id"] = uid
    session["username"] = username
    return jsonify({"message": "OK", "user": {"id": uid, "username": username}}), 201

@app.route("/api/login", methods=["POST"])
def api_login():
    d = request.get_json(silent=True) or {}
    u = _find_user((d.get("username") or "").strip())
    if not u or not bcrypt.checkpw((d.get("password") or "").encode(), u["password"].encode()):
        return jsonify({"error": "Invalid credentials"}), 401
    session["user_id"] = u["id"]
    session["username"] = u["username"]
    return jsonify({"message": "OK", "user": {"id": u["id"], "username": u["username"]}}), 200

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.pop("user_id", None); session.pop("username", None)
    return jsonify({"message": "Logged out"}), 200

@app.route("/api/me")
def api_me():
    if "user_id" not in session: return jsonify({"error": "Not auth"}), 401
    return jsonify({"id": session["user_id"], "username": session["username"]})

# ---------------------------------------------------------------------------
# Bot helpers
# ---------------------------------------------------------------------------
def _get_bot_dir(bid): return BOTS_DIR / bid

def _load_bots():
    data = _jload(BOTS_PATH)
    if isinstance(data, list): return {b.get("id", str(i)): b for i, b in enumerate(data)}
    return data if isinstance(data, dict) else {}

def _save_bots(d):
    _jsave(BOTS_PATH, d)

def _bot_status(bid):
    with _lock:
        e = running_bots.get(bid)
    if e and e["process"].poll() is None:
        return "running", int(time.time() - e["start_time"])
    return None, 0

def _download_app_py(dest):
    req = urllib.request.Request(APP_PY_URL, headers={"User-Agent": "BotHub/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        dest.write_bytes(r.read())

def _install_deps(bot_id, bot_dir):
    """Background: pip install in venv."""
    try:
        subprocess.run([sys.executable, "-m", "venv", "venv"],
                       cwd=str(bot_dir), capture_output=True, timeout=120)
        pip = str(bot_dir / "venv" / "bin" / "pip")
        subprocess.run([pip, "install", "-q"] + BOT_REQUIREMENTS,
                       cwd=str(bot_dir), capture_output=True, timeout=600)
        bots = _load_bots()
        if bot_id in bots:
            bots[bot_id]["status"] = "ready"
            _save_bots(bots)
    except Exception as e:
        bots = _load_bots()
        if bot_id in bots:
            bots[bot_id]["status"] = "error"
            bots[bot_id]["error"] = str(e)
            _save_bots(bots)

# ---------------------------------------------------------------------------
# Bot management API
# ---------------------------------------------------------------------------
@app.route("/api/deploy", methods=["POST"])
@login_required
def api_deploy():
    d = request.get_json(silent=True) or {}
    name = (d.get("name") or "").strip()
    api_id = (d.get("apiId") or "").strip()
    api_hash = (d.get("apiHash") or "").strip()
    phone = (d.get("phone") or "").strip()
    sudo = (d.get("sudoUser") or "").strip()
    token = (d.get("botToken") or "").strip()

    if not all([name, api_id, api_hash, phone, sudo]):
        return jsonify({"error": "All fields except Bot Token required"}), 400

    bd = _get_bot_dir(name)
    if bd.exists():
        return jsonify({"error": "Bot name already exists"}), 409

    bd.mkdir(parents=True, exist_ok=True)
    try:
        _download_app_py(bd / "app.py")
    except Exception as e:
        shutil.rmtree(bd, ignore_errors=True)
        return jsonify({"error": f"Download failed: {e}"}), 502

    env = f'API_ID="{api_id}"\nAPI_HASH="{api_hash}"\nSUDO_USER="{sudo}"\nPHONE="{phone}"\n'
    if token: env += f'BOT_TOKEN="{token}"\n'
    (bd / ".env").write_text(env)

    bots = _load_bots()
    bots[name] = {"id": name, "name": name, "user_id": session["user_id"],
                  "phone": phone, "status": "installing",
                  "created_at": datetime.now(timezone.utc).isoformat()}
    _save_bots(bots)

    threading.Thread(target=_install_deps, args=(name, bd), daemon=True).start()

    return jsonify({"message": "Bot deploying", "bot": {"id": name, "name": name}}), 201


@app.route("/api/my-bots")
@login_required
def api_my_bots():
    bots = _load_bots()
    result = []
    for bid, meta in bots.items():
        if meta.get("user_id") != session.get("user_id"): continue
        st, up = _bot_status(bid)
        if st: meta["status"] = st
        meta["uptime"] = up
        result.append(meta)
    return jsonify({"bots": result}), 200


@app.route("/api/bot/<bid>/start", methods=["POST"])
@login_required
def api_bot_start(bid):
    bd = _get_bot_dir(bid)
    if not bd.exists(): return jsonify({"error": "Bot not found"}), 404

    venv_py = bd / "venv" / "bin" / "python3"
    if not venv_py.exists():
        bots = _load_bots()
        s = bots.get(bid, {}).get("status", "unknown")
        if s == "installing":
            return jsonify({"error": "Still installing deps. Wait a moment."}), 409
        return jsonify({"error": "Venv missing. Re-deploy."}), 400

    with _lock:
        if bid in running_bots and running_bots[bid]["process"].poll() is None:
            return jsonify({"message": "Already running"}), 200

    env = dict(os.environ)
    env_file = bd / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')

    log = bd / "bot.log"
    log.write_text("")

    proc = subprocess.Popen(
        [str(venv_py), str(bd / "app.py")],
        cwd=str(bd), env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1
    )

    log_lines = []
    def reader():
        for line in proc.stdout:
            log_lines.append(line)
            with open(log, "a") as f: f.write(line)
    threading.Thread(target=reader, daemon=True).start()

    with _lock:
        running_bots[bid] = {"process": proc, "start_time": time.time(), "logs": log_lines}

    def auto_phone():
        time.sleep(3)
        with _lock: e = running_bots.get(bid)
        if e and e["process"].poll() is None:
            try: e["process"].stdin.write(env.get("phone", "") + "\n"); e["process"].stdin.flush()
            except: pass
    threading.Thread(target=auto_phone, daemon=True).start()

    def on_exit():
        proc.wait()
        with _lock: running_bots.pop(bid, None)
        bots = _load_bots()
        if bid in bots: bots[bid]["status"] = "stopped"; _save_bots(bots)
    threading.Thread(target=on_exit, daemon=True).start()

    bots = _load_bots()
    if bid in bots: bots[bid]["status"] = "starting"; _save_bots(bots)
    return jsonify({"message": "Bot started"}), 200


@app.route("/api/bot/<bid>/otp", methods=["POST"])
@login_required
def api_bot_otp(bid):
    d = request.get_json(silent=True) or {}
    otp = (d.get("otp_code") or d.get("otp") or "").strip()
    if not otp: return jsonify({"error": "OTP required"}), 400
    with _lock: e = running_bots.get(bid)
    if not e: return jsonify({"error": "Bot not running"}), 404
    try:
        e["process"].stdin.write(otp + "\n")
        e["process"].stdin.flush()
    except Exception as ex:
        return jsonify({"error": str(ex)}), 500

    def upd():
        time.sleep(5)
        bots = _load_bots()
        if bid in bots: bots[bid]["status"] = "running"; _save_bots(bots)
    threading.Thread(target=upd, daemon=True).start()
    return jsonify({"message": "OTP sent"}), 200


@app.route("/api/bot/<bid>/stop", methods=["POST"])
@login_required
def api_bot_stop(bid):
    with _lock: e = running_bots.pop(bid, None)
    if e:
        try: e["process"].terminate(); time.sleep(2)
        except: pass
        if e["process"].poll() is None:
            try: e["process"].kill()
            except: pass
    bots = _load_bots()
    if bid in bots: bots[bid]["status"] = "stopped"; _save_bots(bots)
    return jsonify({"message": "Stopped"}), 200


@app.route("/api/bot/<bid>/delete", methods=["POST"])
@login_required
def api_bot_delete(bid):
    with _lock: e = running_bots.pop(bid, None)
    if e:
        try: e["process"].kill()
        except: pass
    shutil.rmtree(_get_bot_dir(bid), ignore_errors=True)
    bots = _load_bots(); bots.pop(bid, None); _save_bots(bots)
    return jsonify({"message": "Deleted"}), 200


@app.route("/api/bot/<bid>/logs")
@login_required
def api_bot_logs(bid):
    log = _get_bot_dir(bid) / "bot.log"
    txt = log.read_text() if log.exists() else ""
    lines = int(request.args.get("lines", 200))
    return jsonify({"logs": "\n".join(txt.split("\n")[-lines:])}), 200


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------
@app.route("/api/stats")
def api_stats():
    users = _jload(USERS_PATH)
    bots = _load_bots()
    running = sum(1 for bid in bots if running_bots.get(bid) and running_bots[bid]["process"].poll() is None)
    return jsonify({"total_bots": len(bots), "running_bots": running,
                    "total_users": len(users),
                    "uptime_seconds": int((datetime.now(timezone.utc) - UP_SINCE).total_seconds())}), 200


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
@app.route("/admin")
@login_required
def admin_page():
    if session.get("username") != ADMIN_USERNAME:
        flash("Admin only.", "danger"); return redirect(url_for("dashboard"))
    return render_template("admin.html")

@app.route("/api/admin/bots")
@login_required
def admin_bots():
    if session.get("username") != ADMIN_USERNAME: return jsonify({"error": "Denied"}), 403
    bots = _load_bots()
    result = []
    for bid, meta in bots.items():
        st, up = _bot_status(bid)
        if st: meta["status"] = st
        meta["uptime"] = up
        result.append(meta)
    return jsonify({"bots": result}), 200


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.route("/")
def index(): return render_template("index.html")

@app.route("/dashboard")
@login_required
def dashboard(): return render_template("dashboard.html")

@app.route("/deploy")
@login_required
def deploy(): return render_template("deploy.html")


# ---------------------------------------------------------------------------
# Seed admin
# ---------------------------------------------------------------------------
def seed_admin():
    if not _find_user(ADMIN_USERNAME):
        users = _jload(USERS_PATH)
        h = bcrypt.hashpw(ADMIN_PASSWORD.encode(), bcrypt.gensalt()).decode()
        users.append({"id": 1, "username": ADMIN_USERNAME, "password": h,
                      "email": "admin@bothub.io", "created_at": datetime.now(timezone.utc).isoformat()})
        _jsave(USERS_PATH, users)
        print(f"✅ Admin '{ADMIN_USERNAME}' created.")

# Reset stale bots
def reset_stale():
    bots = _load_bots()
    changed = False
    for bid in bots:
        if bots[bid].get("status") in ("running", "starting"):
            bots[bid]["status"] = "stopped"; changed = True
    if changed: _save_bots(bots)

seed_admin()
reset_stale()

# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"🚀 BotHub running on port {PORT}", flush=True)
    app.run(host="0.0.0.0", port=PORT, debug=False)
