#!/usr/bin/env python3
"""
BotHub — Unified Telegram Bot Hosting Platform
Combines website + bot runner API into one Flask app.
All subprocess management runs locally — no inter-service HTTP calls.
"""

import os
import sys
import json
import time
import signal
import hashlib
import secrets
import subprocess
import threading
import shutil
import uuid
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

import bcrypt
from flask import (
    Flask, render_template, request, jsonify, session,
    redirect, url_for, flash, abort
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
BOTS_DIR = BASE_DIR / "bots"
USERS_FILE = DATA_DIR / "users.json"
BOTS_FILE = DATA_DIR / "bots.json"
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "nyash")

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", secrets.token_hex(32))
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_PERMANENT"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = 86400 * 7  # 7 days

# Ensure directories exist
DATA_DIR.mkdir(parents=True, exist_ok=True)
BOTS_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "sessions").mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# In-memory state
# ---------------------------------------------------------------------------

running_bots: dict = {}  # bot_id -> { process, start_time, logs }
APP_START_TIME = time.time()

# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _load_json(path: Path, default=None):
    if default is None:
        default = {}
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return default


def _save_json(path: Path, data):
    path.write_text(json.dumps(data, indent=2, default=str))


def _hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def _check_password(pw: str, hashed: str) -> bool:
    return bcrypt.checkpw(pw.encode(), hashed.encode())


def _bot_id(name: str, user: str) -> str:
    return hashlib.sha256(f"{user}:{name}".encode()).hexdigest()[:12]


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _get_bot(bot_id: str):
    bots = _load_json(BOTS_FILE, {})
    return bots.get(bot_id)


def _save_bot(bot_id: str, bot_data: dict):
    bots = _load_json(BOTS_FILE, {})
    bots[bot_id] = bot_data
    _save_json(BOTS_FILE, bots)


def _delete_bot(bot_id: str):
    bots = _load_json(BOTS_FILE, {})
    bots.pop(bot_id, None)
    _save_json(BOTS_FILE, bots)


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            flash("Please log in to continue.", "warning")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            flash("Please log in.", "warning")
            return redirect(url_for("index"))
        if not session.get("is_admin"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Admin access required"}), 403
            flash("Admin access required.", "danger")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Auth Routes
# ---------------------------------------------------------------------------

@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password", "")
    email = (data.get("email") or "").strip().lower()

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400
    if len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters"}), 400
    if len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters"}), 400

    users = _load_json(USERS_FILE, {"users": []})
    for u in users.get("users", []):
        if u["username"] == username:
            return jsonify({"error": "Username already taken"}), 409

    user_id = hashlib.sha256(username.encode()).hexdigest()[:12]
    is_admin = (username == ADMIN_USERNAME and password == ADMIN_PASSWORD)

    user = {
        "id": user_id,
        "username": username,
        "email": email,
        "password": _hash_password(password),
        "is_admin": is_admin,
        "created_at": _now_iso(),
    }

    users.setdefault("users", []).append(user)
    _save_json(USERS_FILE, users)

    session["user_id"] = user_id
    session["username"] = username
    session["is_admin"] = is_admin
    session.permanent = True

    return jsonify({"ok": True, "user_id": user_id, "username": username})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password", "")

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400

    users = _load_json(USERS_FILE, {"users": []})
    user = None
    for u in users.get("users", []):
        if u["username"] == username:
            user = u
            break

    if not user or not _check_password(password, user["password"]):
        return jsonify({"error": "Invalid credentials"}), 401

    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["is_admin"] = user.get("is_admin", False)
    session.permanent = True

    return jsonify({"ok": True, "user_id": user["id"], "username": user["username"]})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    if "user_id" not in session:
        return jsonify({"logged_in": False})
    return jsonify({
        "logged_in": True,
        "user_id": session["user_id"],
        "username": session["username"],
        "is_admin": session.get("is_admin", False),
    })


# ---------------------------------------------------------------------------
# Bot Management — ALL LOCAL subprocess management
# ---------------------------------------------------------------------------

@app.route("/api/deploy", methods=["POST"])
@login_required
def api_deploy():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    api_id = data.get("apiId", "")
    api_hash = (data.get("apiHash") or "").strip()
    phone = (data.get("phone") or "").strip()
    sudo_user = (data.get("sudoUser") or "").strip()
    bot_token = (data.get("botToken") or "").strip()

    if not name:
        return jsonify({"error": "Bot name is required"}), 400
    if not api_id:
        return jsonify({"error": "API ID is required"}), 400
    if not api_hash:
        return jsonify({"error": "API Hash is required"}), 400
    if not phone:
        return jsonify({"error": "Phone number is required"}), 400

    # Normalize phone
    phone = phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not phone.startswith("+"):
        phone = "+" + phone

    bot_id = _bot_id(name, session["user_id"])

    # Check if already exists
    existing = _get_bot(bot_id)
    if existing and existing.get("status") in ("running", "installing"):
        return jsonify({"error": "Bot already exists and is active"}), 409

    bot_dir = BOTS_DIR / bot_id
    if bot_dir.exists():
        shutil.rmtree(bot_dir)
    bot_dir.mkdir(parents=True, exist_ok=True)

    # Create bot entry
    bot_data = {
        "id": bot_id,
        "name": name,
        "owner": session["user_id"],
        "owner_name": session["username"],
        "api_id": str(api_id),
        "api_hash": api_hash,
        "phone": phone,
        "sudo_user": sudo_user,
        "bot_token": bot_token,
        "status": "installing",
        "created_at": _now_iso(),
        "started_at": None,
        "session_file": None,
    }
    _save_bot(bot_id, bot_data)

    # Write .env file
    env_lines = [
        f'API_ID="{api_id}"',
        f'API_HASH="{api_hash}"',
        f'PHONE="{phone}"',
        f'SUDO_USER="{sudo_user}"',
    ]
    if bot_token:
        env_lines.append(f'BOT_TOKEN="{bot_token}"')
    (bot_dir / ".env").write_text("\n".join(env_lines) + "\n")

    # Copy the bot template app.py into the bot's directory
    bot_template = BASE_DIR / "bot_template" / "app.py"
    if bot_template.exists():
        shutil.copy2(str(bot_template), str(bot_dir / "app.py"))
    else:
        (bot_dir / "app.py").write_text("# Bot template not found. Contact admin.")

    # Create requirements.txt for the bot
    (bot_dir / "requirements.txt").write_text(
        "telethon\npython-dotenv\naiohttp\nyt-dlp\nhachoir\npython-dateutil\nPillow\ngtts\n"
    )

    # Start venv + pip install in background thread
    def _install_deps():
        try:
            venv_path = bot_dir / "venv"
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_path)],
                capture_output=True, timeout=60,
            )
            pip_bin = venv_path / "bin" / "pip"
            subprocess.run(
                [str(pip_bin), "install", "-r", str(bot_dir / "requirements.txt")],
                capture_output=True, timeout=300,
            )
            _save_bot(bot_id, {**_get_bot(bot_id), "status": "stopped"})
        except Exception as e:
            bot = _get_bot(bot_id)
            if bot:
                bot["status"] = "error"
                bot["error"] = str(e)
                _save_bot(bot_id, bot)

    threading.Thread(target=_install_deps, daemon=True).start()

    return jsonify({"ok": True, "bot_id": bot_id, "status": "installing"})


@app.route("/api/bot/<bot_id>/start", methods=["POST"])
@login_required
def api_bot_start(bot_id):
    bot = _get_bot(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != session["user_id"] and not session.get("is_admin"):
        return jsonify({"error": "Access denied"}), 403

    bot_dir = BOTS_DIR / bot_id
    venv_python = bot_dir / "venv" / "bin" / "python3"

    if not venv_python.exists():
        return jsonify({"error": "Virtual environment not ready yet. Wait and try again."}), 400

    if bot_id in running_bots and running_bots[bot_id].get("process"):
        proc = running_bots[bot_id]["process"]
        if proc.poll() is None:
            return jsonify({"error": "Bot is already running"}), 409

    log_file = bot_dir / "bot.log"
    log_handle = open(log_file, "a")

    try:
        proc = subprocess.Popen(
            [str(venv_python), "app.py"],
            cwd=str(bot_dir),
            stdin=subprocess.PIPE,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except Exception as e:
        log_handle.close()
        return jsonify({"error": f"Failed to start process: {str(e)}"}), 500

    running_bots[bot_id] = {
        "process": proc,
        "start_time": time.time(),
        "log_file": str(log_file),
        "logs": [],
    }

    bot["status"] = "starting"
    bot["started_at"] = _now_iso()
    _save_bot(bot_id, bot)

    # Auto-send phone number after 3 seconds (for Telethon login flow)
    def _auto_phone():
        time.sleep(3)
        if proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(bot.get("phone", "") + "\n")
                proc.stdin.flush()
            except Exception:
                pass

    threading.Thread(target=_auto_phone, daemon=True).start()

    return jsonify({"ok": True, "status": "starting"})


@app.route("/api/bot/<bot_id>/otp", methods=["POST"])
@login_required
def api_bot_otp(bot_id):
    bot = _get_bot(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != session["user_id"] and not session.get("is_admin"):
        return jsonify({"error": "Access denied"}), 403

    if bot_id not in running_bots:
        return jsonify({"error": "Bot is not running. Start it first."}), 400

    data = request.get_json(silent=True) or {}
    otp_code = (data.get("otp") or "").strip()
    if not otp_code:
        return jsonify({"error": "OTP code is required"}), 400

    entry = running_bots[bot_id]
    proc = entry.get("process")
    if not proc or proc.poll() is not None:
        return jsonify({"error": "Bot process is not running"}), 400

    try:
        proc.stdin.write(otp_code + "\n")
        proc.stdin.flush()
    except Exception as e:
        return jsonify({"error": f"Failed to send OTP: {str(e)}"}), 500

    # After sending OTP, wait 5 seconds then update status
    def _finalize():
        time.sleep(5)
        if bot_id in running_bots and running_bots[bot_id]["process"].poll() is None:
            _save_bot(bot_id, {**_get_bot(bot_id), "status": "running"})
        else:
            _save_bot(bot_id, {**_get_bot(bot_id), "status": "stopped"})

    threading.Thread(target=_finalize, daemon=True).start()

    return jsonify({"ok": True, "status": "otp_sent"})


@app.route("/api/bot/<bot_id>/stop", methods=["POST"])
@login_required
def api_bot_stop(bot_id):
    bot = _get_bot(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != session["user_id"] and not session.get("is_admin"):
        return jsonify({"error": "Access denied"}), 403

    if bot_id in running_bots:
        proc = running_bots[bot_id].get("process")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        del running_bots[bot_id]

    _save_bot(bot_id, {**bot, "status": "stopped", "started_at": None})
    return jsonify({"ok": True, "status": "stopped"})


@app.route("/api/bot/<bot_id>/delete", methods=["POST"])
@login_required
def api_bot_delete(bot_id):
    bot = _get_bot(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != session["user_id"] and not session.get("is_admin"):
        return jsonify({"error": "Access denied"}), 403

    # Stop if running
    if bot_id in running_bots:
        proc = running_bots[bot_id].get("process")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        del running_bots[bot_id]

    # Remove directory
    bot_dir = BOTS_DIR / bot_id
    if bot_dir.exists():
        shutil.rmtree(bot_dir, ignore_errors=True)

    _delete_bot(bot_id)
    return jsonify({"ok": True})


@app.route("/api/bot/<bot_id>/logs")
@login_required
def api_bot_logs(bot_id):
    bot = _get_bot(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404
    if bot["owner"] != session["user_id"] and not session.get("is_admin"):
        return jsonify({"error": "Access denied"}), 403

    log_file = BOTS_DIR / bot_id / "bot.log"
    lines = []
    if log_file.exists():
        try:
            all_lines = log_file.read_text().splitlines()
            lines = all_lines[-200:]
        except Exception:
            lines = []

    return jsonify({"ok": True, "logs": lines})


@app.route("/api/my-bots")
@login_required
def api_my_bots():
    bots = _load_json(BOTS_FILE, {})
    my_bots = []
    for bid, bdata in bots.items():
        if bdata.get("owner") == session["user_id"]:
            # Update live status
            if bid in running_bots:
                proc = running_bots[bid].get("process")
                if proc and proc.poll() is None:
                    bdata["status"] = "running"
                    bdata["uptime"] = int(time.time() - running_bots[bid]["start_time"])
                else:
                    bdata["status"] = "stopped"
                    if bid in running_bots:
                        del running_bots[bid]
            my_bots.append(bdata)

    return jsonify({"ok": True, "bots": my_bots})


@app.route("/api/stats")
def api_stats():
    bots = _load_json(BOTS_FILE, {})
    users = _load_json(USERS_FILE, {"users": []})

    running_count = 0
    for bid, bdata in bots.items():
        if bid in running_bots:
            proc = running_bots[bid].get("process")
            if proc and proc.poll() is None:
                running_count += 1

    uptime = int(time.time() - APP_START_TIME)
    hours = uptime // 3600
    minutes = (uptime % 3600) // 60
    return jsonify({
        "ok": True,
        "total_bots": len(bots),
        "running_bots": running_count,
        "total_users": len(users.get("users", [])),
        "uptime": f"{hours}h {minutes}m",
        "uptime_seconds": uptime,
    })


# ---------------------------------------------------------------------------
# Admin Routes
# ---------------------------------------------------------------------------

@app.route("/api/admin/bots")
@admin_required
def api_admin_bots():
    bots = _load_json(BOTS_FILE, {})
    all_bots = []
    for bid, bdata in bots.items():
        if bid in running_bots:
            proc = running_bots[bid].get("process")
            if proc and proc.poll() is None:
                bdata["status"] = "running"
                bdata["uptime"] = int(time.time() - running_bots[bid]["start_time"])
            else:
                bdata["status"] = "stopped"
        all_bots.append(bdata)
    return jsonify({"ok": True, "bots": all_bots})


@app.route("/api/admin/stats")
@admin_required
def api_admin_stats():
    bots = _load_json(BOTS_FILE, {})
    users = _load_json(USERS_FILE, {"users": []})
    running_count = sum(
        1 for bid in running_bots
        if running_bots[bid].get("process") and running_bots[bid]["process"].poll() is None
    )
    uptime = int(time.time() - APP_START_TIME)
    return jsonify({
        "ok": True,
        "total_bots": len(bots),
        "running_bots": running_count,
        "total_users": len(users.get("users", [])),
        "uptime_seconds": uptime,
    })


# ---------------------------------------------------------------------------
# Page Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html")


@app.route("/deploy")
@login_required
def deploy():
    return render_template("deploy.html")


@app.route("/admin")
@admin_required
def admin():
    return render_template("admin.html")


# ---------------------------------------------------------------------------
# Startup — reset any stale "running" bots to "stopped"
# ---------------------------------------------------------------------------

def _reset_stale_bots():
    bots = _load_json(BOTS_FILE, {})
    changed = False
    for bid, bdata in bots.items():
        if bdata.get("status") in ("running", "starting"):
            bdata["status"] = "stopped"
            bdata["started_at"] = None
            changed = True
    if changed:
        _save_json(BOTS_FILE, bots)
    print("[Bothub] Stale bot statuses reset on startup.")


_reset_stale_bots()


# ---------------------------------------------------------------------------
# Bot template lives in bot_template/app.py
# Admin can edit that file to add commands, then push to all bots
# ---------------------------------------------------------------------------

@app.route("/api/admin/update-bots", methods=["POST"])
def admin_update_bots():
    """Admin: push latest bot_template/app.py to all deployed bots."""
    if not session.get("is_admin"):
        return jsonify({"error": "Admin only"}), 403
    
    bot_template = BASE_DIR / "bot_template" / "app.py"
    if not bot_template.exists():
        return jsonify({"error": "bot_template/app.py not found"}), 400
    
    template_code = bot_template.read_text()
    bots = _load_json(BOTS_FILE, {})
    updated = 0
    
    for bot_id, meta in bots.items():
        bot_dir = BOTS_DIR / bot_id
        if bot_dir.exists():
            (bot_dir / "app.py").write_text(template_code)
            # Remove old session so bot re-authenticates with new code
            for f in bot_dir.glob("*.session"):
                f.unlink(missing_ok=True)
            updated += 1
            meta["update_available"] = False
    
    _save_json(BOTS_FILE, bots)
    
    # Restart running bots
    restarted = 0
    for bot_id in list(running_bots.keys()):
        if running_bots.get(bot_id, {}).get("process") and running_bots[bot_id]["process"].poll() is None:
            try:
                running_bots[bot_id]["process"].terminate()
            except:
                pass
    
    return jsonify({"message": f"Updated {updated} bots", "updated": updated}), 200


@app.route("/api/admin/broadcast", methods=["POST"])
def admin_broadcast():
    """Admin: send a message to all running bots' sudo users."""
    if not session.get("is_admin"):
        return jsonify({"error": "Admin only"}), 403
    
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message required"}), 400
    
    # Store broadcast in a file that bots can check
    broadcasts = _load_json(DATA_DIR / "broadcasts.json", [])
    broadcasts.append({
        "message": message,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sent": True
    })
    _save_json(DATA_DIR / "broadcasts.json", broadcasts)
    
    return jsonify({"message": "Broadcast sent", "text": message}), 200


@app.route("/api/bot-template", methods=["GET"])
def get_bot_template():
    """Get the current bot template code (admin only)."""
    if not session.get("is_admin"):
        return jsonify({"error": "Admin only"}), 403
    
    bot_template = BASE_DIR / "bot_template" / "app.py"
    if bot_template.exists():
        return jsonify({"code": bot_template.read_text()}), 200
    return jsonify({"error": "Template not found"}), 404


@app.route("/api/bot-template", methods=["PUT"])
def update_bot_template():
    """Update the bot template code (admin only)."""
    if not session.get("is_admin"):
        return jsonify({"error": "Admin only"}), 403
    
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "Code required"}), 400
    
    bot_template = BASE_DIR / "bot_template" / "app.py"
    bot_template.parent.mkdir(parents=True, exist_ok=True)
    bot_template.write_text(code)
    
    return jsonify({"message": "Template updated. Use Update Bots to push to all deployments."}), 200


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True, threaded=True)
