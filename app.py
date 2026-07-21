#!/usr/bin/env python3
"""
BotHub — Unified Flask App
Combines BotHub Website + Bot Runner API into ONE application.
All subprocess management runs locally. No external API calls.
"""

import os
import sys
import json
import time
import uuid
import signal
import hashlib
import subprocess
import threading
import logging
from datetime import datetime, timezone
from pathlib import Path

from flask import (
    Flask, request, jsonify, session, redirect, url_for,
    render_template, abort, send_from_directory
)

import bcrypt

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
BOTS_DIR = BASE_DIR / "bots"
SESSIONS_DIR = DATA_DIR / "sessions"

DATA_DIR.mkdir(exist_ok=True)
BOTS_DIR.mkdir(exist_ok=True)
SESSIONS_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "bothub-secret-" + uuid.uuid4().hex[:16])
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_FILE_DIR"] = str(SESSIONS_DIR)
app.config["SESSION_PERMANENT"] = True

PORT = int(os.environ.get("PORT", 5000))
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "nyash"
GITHUB_BOT_SOURCE = "https://raw.githubusercontent.com/nicegram/Nicegram-Bot/main/app.py"
APP_START_TIME = datetime.now(timezone.utc)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bothub")

# ---------------------------------------------------------------------------
# In-memory state
# ---------------------------------------------------------------------------

running_bots: dict = {}   # bot_id -> { process, start_time, logs }
bot_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _users_file() -> Path:
    return DATA_DIR / "users.json"

def _bots_file() -> Path:
    return DATA_DIR / "bots.json"

def _load_users() -> dict:
    f = _users_file()
    if f.exists():
        return json.loads(f.read_text())
    return {}

def _save_users(users: dict):
    _users_file().write_text(json.dumps(users, indent=2))

def _load_bots() -> dict:
    f = _bots_file()
    if f.exists():
        return json.loads(f.read_text())
    return {}

def _save_bots(bots: dict):
    _bots_file().write_text(json.dumps(bots, indent=2))

def _get_user() -> dict | None:
    uid = session.get("user_id")
    if not uid:
        return None
    users = _load_users()
    return users.get(uid)

def _require_auth():
    user = _get_user()
    if not user:
        return None
    return user

def _require_admin():
    user = _require_auth()
    if not user or not user.get("is_admin"):
        return None
    return user

def _hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()

def _check_password(pw: str, hashed: str) -> bool:
    return bcrypt.checkpw(pw.encode(), hashed.encode())

def _bot_status(bot_id: str) -> str:
    with bot_lock:
        if bot_id in running_bots:
            return "running"
    bots = _load_bots()
    bot = bots.get(bot_id, {})
    return bot.get("status", "stopped")

# ---------------------------------------------------------------------------
# Auto-create admin on first run
# ---------------------------------------------------------------------------

def _ensure_admin():
    users = _load_users()
    for u in users.values():
        if u.get("is_admin"):
            return
    admin_id = "admin"
    users[admin_id] = {
        "id": admin_id,
        "username": ADMIN_USERNAME,
        "email": "admin@bothub.local",
        "password": _hash_password(ADMIN_PASSWORD),
        "is_admin": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_users(users)
    log.info("Admin user created (admin / nyash)")

def _reset_running_bots():
    """On startup, mark any previously-running bots as stopped."""
    bots = _load_bots()
    changed = False
    for bid, bot in bots.items():
        if bot.get("status") == "running":
            bot["status"] = "stopped"
            changed = True
    if changed:
        _save_bots(bots)
        log.info("Reset running bots to stopped on startup")

# ---------------------------------------------------------------------------
# Auth API
# ---------------------------------------------------------------------------

@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    email = (data.get("email") or "").strip()

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    users = _load_users()

    # Check duplicate
    for u in users.values():
        if u["username"] == username:
            return jsonify({"error": "Username already taken"}), 400

    user_id = uuid.uuid4().hex[:12]
    users[user_id] = {
        "id": user_id,
        "username": username,
        "email": email,
        "password": _hash_password(password),
        "is_admin": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_users(users)

    session["user_id"] = user_id
    return jsonify({"ok": True, "user": {"id": user_id, "username": username}}), 201

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    users = _load_users()
    for uid, u in users.items():
        if u["username"] == username and _check_password(password, u["password"]):
            session["user_id"] = uid
            return jsonify({"ok": True, "user": {"id": uid, "username": username, "is_admin": u.get("is_admin", False)}})

    return jsonify({"error": "Invalid credentials"}), 401

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/me")
def api_me():
    user = _get_user()
    if not user:
        return jsonify({"logged_in": False}), 401
    return jsonify({
        "logged_in": True,
        "user": {"id": user["id"], "username": user["username"], "is_admin": user.get("is_admin", False)},
    })

# ---------------------------------------------------------------------------
# Bot Deploy (creates directory, downloads source, installs deps)
# ---------------------------------------------------------------------------

def _install_bot_deps(bot_id: str):
    """Background thread: create venv + pip install."""
    bots_dir = BOTS_DIR / bot_id
    venv_dir = bots_dir / "venv"
    try:
        log.info(f"[{bot_id}] Creating virtualenv...")
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=str(bots_dir), capture_output=True, timeout=120
        )
        pip = venv_dir / "bin" / "pip"
        log.info(f"[{bot_id}] Installing dependencies...")
        subprocess.run(
            [str(pip), "install", "-r", "requirements.txt"],
            cwd=str(bots_dir), capture_output=True, timeout=300
        )
        # Auto-start the bot after install finishes
        bots = _load_bots()
        if bot_id in bots:
            bots[bot_id]["installed"] = True
            _save_bots(bots)
        log.info(f"[{bot_id}] Install complete, auto-starting...")
        ok, err = _launch_bot_process(bot_id)
        if ok:
            log.info(f"[{bot_id}] Auto-start launched")
        else:
            log.error(f"[{bot_id}] Auto-start failed: {err}")
    except Exception as e:
        log.error(f"[{bot_id}] Install failed: {e}")
        bots = _load_bots()
        if bot_id in bots:
            bots[bot_id]["status"] = "error"
            bots[bot_id]["error"] = str(e)
            _save_bots(bots)


@app.route("/api/deploy", methods=["POST"])
def api_deploy():
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    api_id = (data.get("apiId") or "").strip()
    api_hash = (data.get("apiHash") or "").strip()
    phone = (data.get("phone") or "").strip()
    sudo_user = (data.get("sudoUser") or "").strip()
    bot_token = (data.get("botToken") or "").strip()

    if not name or not api_id or not api_hash or not phone:
        return jsonify({"error": "Name, API ID, API Hash, and Phone are required"}), 400

    # Sanitize name
    safe_name = "".join(c if c.isalnum() or c in "-_" else "" for c in name).lower()
    if not safe_name:
        safe_name = "bot-" + uuid.uuid4().hex[:6]

    bot_id = f"{user['id'][:8]}-{safe_name}"
    bots_dir = BOTS_DIR / bot_id

    if bots_dir.exists():
        return jsonify({"error": "Bot name already taken for this user"}), 409

    # Create bot directory
    bots_dir.mkdir(parents=True)

    # Write .env
    env_content = f"""API_ID={api_id}
API_HASH={api_hash}
PHONE={phone}
SUDO_USER={sudo_user}
BOT_TOKEN={bot_token}
"""
    (bots_dir / ".env").write_text(env_content)

    # Write a minimal requirements.txt for the bot
    bot_requirements = """telethon
aiohttp
yt-dlp
hachoir
python-dateutil
Pillow
gtts
python-dotenv
"""
    (bots_dir / "requirements.txt").write_text(bot_requirements)

    # Write the bot's app.py — a stub that reads .env and uses Telethon
    bot_app = '''#!/usr/bin/env python3
"""Auto-deployed BotHub bot runner."""
import os, sys, asyncio, signal
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
PHONE = os.getenv("PHONE", "")
SUDO_USER = int(os.getenv("SUDO_USER", "0")) if os.getenv("SUDO_USER") else None

print("[BotRunner] Starting up...")
print(f"[BotRunner] API_ID={API_ID}")
print(f"[BotRunner] PHONE={PHONE}")
print(f"[BotRunner] Waiting for Telethon initialization...")

try:
    from telethon import TelegramClient, events
except ImportError:
    print("[BotRunner] ERROR: telethon not installed. Run: pip install telethon")
    sys.exit(1)

client = TelegramClient(f"bot_session", API_ID, API_HASH)

@client.on(events.NewMessage(pattern=r"/start"))
async def handler(event):
    await event.respond("Hello from BotHub! Bot is running.")

@client.on(events.NewMessage)
async def auto_reply(event):
    if event.is_private and SUDO_USER:
        if event.sender_id == SUDO_USER:
            print(f"[BotRunner] Message from sudo: {event.text[:80]}")

async def main():
    print("[BotRunner] Connecting to Telegram...")
    await client.start(phone=PHONE)
    print("[BotRunner] Connected! Bot is now running.")
    print("[BotRunner] STATUS: RUNNING")
    await client.run_until_disconnected()

if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        print("[BotRunner] Shutting down...")
    finally:
        loop.close()
        print("[BotRunner] Stopped.")
'''
    (bots_dir / "app.py").write_text(bot_app)

    # Save to bots.json
    bots = _load_bots()
    bots[bot_id] = {
        "id": bot_id,
        "name": name,
        "owner": user["id"],
        "owner_name": user["username"],
        "api_id": api_id,
        "phone": phone,
        "status": "installing",
        "installed": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "error": None,
    }
    _save_bots(bots)

    # Start background install
    thread = threading.Thread(target=_install_bot_deps, args=(bot_id,), daemon=True)
    thread.start()

    return jsonify({"ok": True, "bot_id": bot_id, "status": "installing"}), 201

# ---------------------------------------------------------------------------
# Bot Lifecycle
# ---------------------------------------------------------------------------


def _launch_bot_process(bot_id):
    """Launch bot subprocess. Returns (success: bool, error: str|None)."""
    bots_dir = BOTS_DIR / bot_id
    venv_python = bots_dir / "venv" / "bin" / "python3"
    bot_script = bots_dir / "app.py"
    log_file = bots_dir / "bot.log"

    if not venv_python.exists():
        return False, "Virtual environment not ready yet"
    if not bot_script.exists():
        return False, "Bot script not found"

    with bot_lock:
        if bot_id in running_bots:
            return False, "Bot is already running"

    try:
        # Clear log
        log_fh = open(str(log_file), "w")
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        # Load .env values
        env_file = bots_dir / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"')
        proc = subprocess.Popen(
            [str(venv_python), str(bot_script)],
            stdin=subprocess.PIPE,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(bots_dir),
            env=env,
        )
        with bot_lock:
            running_bots[bot_id] = {
                "process": proc,
                "start_time": time.time(),
                "log_file": str(log_file),
                "log_fh": log_fh,
            }

        bots = _load_bots()
        if bot_id in bots:
            bots[bot_id]["status"] = "starting"
            _save_bots(bots)

        phone = None
        if bot_id in bots:
            phone = bots[bot_id].get("phone")

        def _auto_phone():
            time.sleep(3)
            try:
                if proc.poll() is None and proc.stdin:
                    proc.stdin.write((phone or "").encode())
                    proc.stdin.write(b"\n")
                    proc.stdin.flush()
                    log.info(f"[{bot_id}] Auto-sent phone number")
            except Exception as e:
                log.warning(f"[{bot_id}] Auto phone send failed: {e}")

        threading.Thread(target=_auto_phone, daemon=True).start()
        log.info(f"[{bot_id}] Bot process launched")
        return True, None
    except Exception as e:
        log.error(f"[{bot_id}] Launch failed: {e}")
        return False, str(e)

@app.route("/api/bot/<bot_id>/start", methods=["POST"])
def api_bot_start(bot_id):
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    bot = bots.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != user["id"] and not user.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 403

    ok, err = _launch_bot_process(bot_id)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "status": "starting"})

@app.route("/api/bot/<bot_id>/otp", methods=["POST"])
def api_bot_otp(bot_id):
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    bot = bots.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != user["id"] and not user.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 403

    data = request.get_json(force=True, silent=True) or {}
    otp_code = (data.get("otp") or "").strip()

    if not otp_code:
        return jsonify({"error": "OTP code required"}), 400

    with bot_lock:
        proc_info = running_bots.get(bot_id)
        if not proc_info:
            return jsonify({"error": "Bot process not running"}), 400

        proc = proc_info["process"]
        if proc.poll() is not None:
            return jsonify({"error": "Bot process has exited"}), 400

        try:
            proc.stdin.write((otp_code + "\n").encode())
            proc.stdin.flush()
        except Exception as e:
            return jsonify({"error": f"Failed to send OTP: {e}"}), 500

    # Update status to running after delay
    def _mark_running():
        time.sleep(5)
        bots = _load_bots()
        if bot_id in bots and bots[bot_id]["status"] != "stopped":
            bots[bot_id]["status"] = "running"
            _save_bots(bots)

    threading.Thread(target=_mark_running, daemon=True).start()
    return jsonify({"ok": True, "status": "otp_sent"})

@app.route("/api/bot/<bot_id>/stop", methods=["POST"])
def api_bot_stop(bot_id):
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    bot = bots.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != user["id"] and not user.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 403

    with bot_lock:
        proc_info = running_bots.pop(bot_id, None)

    if proc_info:
        proc = proc_info["process"]
        try:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        except Exception:
            pass
        try:
            proc_info["log_fh"].close()
        except Exception:
            pass

    bots[bot_id]["status"] = "stopped"
    _save_bots(bots)

    return jsonify({"ok": True, "status": "stopped"})

@app.route("/api/bot/<bot_id>/delete", methods=["POST"])
def api_bot_delete(bot_id):
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    bot = bots.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != user["id"] and not user.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 403

    # Stop if running
    with bot_lock:
        proc_info = running_bots.pop(bot_id, None)
    if proc_info:
        try:
            proc_info["process"].send_signal(signal.SIGTERM)
            proc_info["process"].wait(timeout=3)
        except Exception:
            pass
        try:
            proc_info["log_fh"].close()
        except Exception:
            pass

    # Remove directory
    import shutil
    bots_dir = BOTS_DIR / bot_id
    if bots_dir.exists():
        shutil.rmtree(str(bots_dir), ignore_errors=True)

    # Remove from JSON
    del bots[bot_id]
    _save_bots(bots)

    return jsonify({"ok": True})

@app.route("/api/bot/<bot_id>/logs")
def api_bot_logs(bot_id):
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    bot = bots.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != user["id"] and not user.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 403

    log_file = BOTS_DIR / bot_id / "bot.log"
    if not log_file.exists():
        return jsonify({"logs": "No logs yet."})

    try:
        lines = log_file.read_text().splitlines()
        last_200 = lines[-200:] if len(lines) > 200 else lines
        return jsonify({"logs": "\n".join(last_200)})
    except Exception as e:
        return jsonify({"logs": f"Error reading logs: {e}"})

# ---------------------------------------------------------------------------
# My Bots & Stats
# ---------------------------------------------------------------------------

@app.route("/api/my-bots")
def api_my_bots():
    user = _require_auth()
    if not user:
        return jsonify({"error": "Login required"}), 401

    bots = _load_bots()
    my_bots = []
    for bid, bot in bots.items():
        if bot["owner"] == user["id"]:
            # Check live status
            with bot_lock:
                live = bid in running_bots
            bot_info = {
                "id": bid,
                "name": bot["name"],
                "status": "running" if live else bot.get("status", "stopped"),
                "phone": bot.get("phone", ""),
                "created_at": bot.get("created_at", ""),
                "installed": bot.get("installed", False),
                "error": bot.get("error"),
            }
            if live:
                elapsed = time.time() - running_bots[bid]["start_time"]
                hours = int(elapsed // 3600)
                mins = int((elapsed % 3600) // 60)
                bot_info["uptime"] = f"{hours}h {mins}m"
            else:
                bot_info["uptime"] = "N/A"
            my_bots.append(bot_info)

    return jsonify({"bots": my_bots})

@app.route("/api/stats")
def api_stats():
    bots = _load_bots()
    users = _load_users()
    total = len(bots)
    with bot_lock:
        running = len(running_bots)
    uptime_secs = (datetime.now(timezone.utc) - APP_START_TIME).total_seconds()
    hours = int(uptime_secs // 3600)
    mins = int((uptime_secs % 3600) // 60)
    return jsonify({
        "total_bots": total,
        "running_bots": running,
        "total_users": len(users),
        "uptime": f"{hours}h {mins}m",
    })

# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@app.route("/api/admin/bots")
def api_admin_bots():
    user = _require_admin()
    if not user:
        return jsonify({"error": "Admin access required"}), 403

    bots = _load_bots()
    all_bots = []
    for bid, bot in bots.items():
        with bot_lock:
            live = bid in running_bots
        bot_info = {
            "id": bid,
            "name": bot["name"],
            "owner_name": bot.get("owner_name", "unknown"),
            "status": "running" if live else bot.get("status", "stopped"),
            "phone": bot.get("phone", ""),
            "created_at": bot.get("created_at", ""),
        }
        if live:
            elapsed = time.time() - running_bots[bid]["start_time"]
            hours = int(elapsed // 3600)
            mins = int((elapsed % 3600) // 60)
            bot_info["uptime"] = f"{hours}h {mins}m"
        else:
            bot_info["uptime"] = "N/A"
        all_bots.append(bot_info)

    return jsonify({"bots": all_bots})

@app.route("/api/admin/stats")
def api_admin_stats():
    user = _require_admin()
    if not user:
        return jsonify({"error": "Admin access required"}), 403

    bots = _load_bots()
    users = _load_users()
    with bot_lock:
        running = len(running_bots)
    uptime_secs = (datetime.now(timezone.utc) - APP_START_TIME).total_seconds()
    hours = int(uptime_secs // 3600)
    mins = int((uptime_secs % 3600) // 60)
    return jsonify({
        "total_bots": len(bots),
        "running_bots": running,
        "stopped_bots": len([b for b in bots.values() if b.get("status") == "stopped"]),
        "installing_bots": len([b for b in bots.values() if b.get("status") == "installing"]),
        "total_users": len(users),
        "uptime": f"{hours}h {mins}m",
        "api_status": "Connected",
    })

# ---------------------------------------------------------------------------
# HTML Pages
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/dashboard")
def dashboard():
    user = _get_user()
    if not user:
        return redirect(url_for("index"))
    return render_template("dashboard.html", user=user)

@app.route("/deploy")
def deploy_page():
    user = _get_user()
    if not user:
        return redirect(url_for("index"))
    return render_template("deploy.html", user=user)

@app.route("/admin")
def admin_page():
    user = _get_user()
    if not user or not user.get("is_admin"):
        return redirect(url_for("index"))
    return render_template("admin.html", user=user)

# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

_ensure_admin()
_reset_running_bots()

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=True)
