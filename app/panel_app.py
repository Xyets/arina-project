from flask import Blueprint, render_template, session, redirect, url_for, request, jsonify
from functools import wraps
import hashlib
import secrets
from datetime import datetime, timedelta

from services.database import get_model_by_username, get_connection, register_model_with_code, RegistrationError
from services.logs_service import load_logs_from_file, clear_logs_file
from services.goal_service import load_goal
from services.audit import audit_event
from services.redis_client import redis_client

panel_bp = Blueprint("panel", __name__)


# -------------------- AUTH --------------------

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("panel.login"))
        return f(*args, **kwargs)
    return wrapper


# -------------------- FLOWTIP EXTENSION PAIRING --------------------

def _ensure_extension_auth_tables():
    """Create extension pairing/token tables without changing existing tables."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS extension_pair_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS extension_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                device_label TEXT NOT NULL DEFAULT 'Chrome extension',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_used_at DATETIME,
                revoked INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            )
        """)
        conn.commit()
    finally:
        conn.close()

def _sha256(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _ensure_account_deletion_requests_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_deletion_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_id INTEGER NOT NULL UNIQUE,
            requested_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
        )
    """)
    conn.commit()


@panel_bp.route("/request-account-deletion", methods=["POST"])
@login_required
def request_account_deletion():
    model_id = session.get("user_id")
    if not model_id:
        return jsonify({"status": "error", "message": "Не удалось определить аккаунт"}), 401

    conn = get_connection()
    try:
        _ensure_account_deletion_requests_table(conn)
        model = conn.execute(
            "SELECT id FROM models WHERE id = ?", (model_id,)
        ).fetchone()
        if not model:
            session.clear()
            return redirect(url_for("panel.login"))

        conn.execute(
            "INSERT OR IGNORE INTO account_deletion_requests (model_id) VALUES (?)",
            (model_id,),
        )
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("panel.beta_page") + "#account-deletion")


@panel_bp.route("/extension/pair-code", methods=["POST"])
@login_required
def extension_pair_code():
    """Issue a short-lived, single-use code for linking a browser extension."""
    model_id = session.get("user_id")
    if not model_id:
        return jsonify({"status": "error", "message": "Требуется повторный вход в FlowTip"}), 401

    _ensure_extension_auth_tables()
    code = f"{secrets.randbelow(100000000):08d}"
    code_hash = _sha256(code)
    expires_at = (datetime.utcnow() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")

    conn = get_connection()
    try:
        cur = conn.cursor()
        # Invalidate previous unused codes for this model.
        cur.execute("UPDATE extension_pair_codes SET used = 1 WHERE model_id = ? AND used = 0", (model_id,))
        cur.execute(
            "INSERT INTO extension_pair_codes (model_id, code_hash, expires_at) VALUES (?, ?, ?)",
            (model_id, code_hash, expires_at)
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok", "code": code, "expires_in": 300})


@panel_bp.route("/extension/exchange", methods=["POST"])
def extension_exchange():
    """Exchange a one-time pairing code for a persistent opaque extension token."""
    payload = request.get_json(silent=True) or {}
    code = str(payload.get("code") or "").strip()
    if len(code) != 8 or not code.isdigit():
        return jsonify({"status": "error", "message": "Неверный код подключения"}), 400

    _ensure_extension_auth_tables()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, model_id FROM extension_pair_codes
            WHERE code_hash = ? AND used = 0 AND expires_at > ?
            ORDER BY id DESC LIMIT 1
        """, (_sha256(code), datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
        pair = cur.fetchone()
        if not pair:
            return jsonify({"status": "error", "message": "Код истёк или уже использован"}), 400

        token = secrets.token_urlsafe(32)
        cur.execute("UPDATE extension_pair_codes SET used = 1 WHERE id = ? AND used = 0", (pair["id"],))
        if cur.rowcount != 1:
            conn.rollback()
            return jsonify({"status": "error", "message": "Код уже использован"}), 409
        cur.execute(
            "INSERT INTO extension_tokens (model_id, token_hash) VALUES (?, ?)",
            (pair["model_id"], _sha256(token))
        )
        conn.commit()
        return jsonify({"status": "ok", "token": token, "message": "Расширение подключено"})
    finally:
        conn.close()


@panel_bp.route("/extension/revoke", methods=["POST"])
@login_required
def extension_revoke():
    """Revoke all extension tokens belonging to the currently signed-in model."""
    model_id = session.get("user_id")
    if not model_id:
        return jsonify({"status": "error", "message": "Требуется повторный вход в FlowTip"}), 401
    _ensure_extension_auth_tables()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE extension_tokens SET revoked = 1 WHERE model_id = ? AND revoked = 0", (model_id,))
        count = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return jsonify({"status": "ok", "revoked": count})


def get_profile_from_db(username, mode):
    conn = get_connection()
    cur = conn.cursor()
    profile_key = f"{username}_{mode}"
    cur.execute("SELECT * FROM profiles WHERE profile_key = ?", (profile_key,))
    row = cur.fetchone()
    conn.close()
    return row


@panel_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        pwd = request.form.get("password", "").strip()

        model = get_model_by_username(username)

        if not model:
            return render_template("login_beta.html", error="Неверный логин или пароль")


        if model["password_hash"] != pwd:
            return render_template("login_beta.html", error="Неверный логин или пароль")


        # Постоянная сессия: срок жизни задаётся в main.py (12 часов).
        # Flask обновляет срок cookie при последующих запросах.
        session.permanent = True
        session["user_id"] = model["id"]
        session["username"] = model["username"]
        session["mode"] = "private"

        return redirect(url_for("panel.beta_page"))


    return render_template("login_beta.html")


@panel_bp.route("/logout")
def logout():
    username = session.get("username")
    mode = session.get("mode", "private")

    if username:
        profile_key = f"{username}_{mode}"
        audit_event(profile_key, "system", {"type": "logout"})

    session.clear()
    return redirect(url_for("panel.login"))




# -------------------- PUBLIC PRIVACY POLICY --------------------

@panel_bp.route("/privacy", methods=["GET"])
def privacy_policy():
    """Public privacy policy for the FlowTip browser extension."""
    return render_template("privacy_policy.html")

# -------------------- ПАНЕЛЬ --------------------

@panel_bp.route("/")
@login_required
def index():
    username = session["username"]
    mode = session.get("mode", "private")

    profile = get_profile_from_db(username, mode)
    if not profile:
        return "Профиль не найден", 404

    profile_key = profile["profile_key"]

    logs = load_logs_from_file(profile_key)
    goal = load_goal(profile_key)

    return render_template(
        "index.html",
        user=username,
        profile=profile,
        logs=logs,
        current_mode=mode,
        goal=goal,
        current_profile=profile_key
    )

@panel_bp.route("/beta")
@login_required
def beta_page():
    username = session["username"]
    mode = session.get("mode", "private")

    profile = get_profile_from_db(username, mode)
    if not profile:
        return "Профиль не найден", 404

    profile_key = profile["profile_key"]
    goal = load_goal(profile_key)

    conn = get_connection()
    try:
        _ensure_account_deletion_requests_table(conn)
        deletion_request = conn.execute(
            "SELECT requested_at FROM account_deletion_requests WHERE model_id = ?",
            (session.get("user_id"),),
        ).fetchone()
    finally:
        conn.close()

    return render_template(
        "index_beta.html",
        user=username,
        current_mode=mode,
        current_profile=profile_key,
        goal=goal,
        deletion_request=deletion_request,
    )


# -------------------- AJAX: смена режима --------------------

@panel_bp.route("/set_mode", methods=["POST"])
@login_required
def set_mode():
    data = request.get_json()
    mode = data.get("mode")

    if mode not in ("public", "private"):
        return {"status": "error", "message": "Неверный режим"}

    session["mode"] = mode
    redis_client.hset("user_modes", session["username"], mode)
    print("DEBUG set_mode:", mode)

    return {"status": "ok", "mode": mode}


# -------------------- AJAX: логи --------------------

@panel_bp.route("/logs_data")
@login_required
def logs_data():
    username = session["username"]
    mode = session.get("mode", "private")

    profile = get_profile_from_db(username, mode)
    if not profile:
        return jsonify({"logs": []})

    logs = load_logs_from_file(profile["profile_key"])
    return jsonify({"logs": logs})


@panel_bp.route("/clear_logs", methods=["POST"])
@login_required
def clear_logs():
    username = session["username"]
    mode = session.get("mode", "private")

    profile = get_profile_from_db(username, mode)
    if not profile:
        return {"status": "error"}

    clear_logs_file(profile["profile_key"])
    return {"status": "ok"}

@panel_bp.route("/fc2_view")
@login_required
def fc2_view_page():
    return render_template("fc2_view.html")

@panel_bp.route("/run_fc2_fetch")
@login_required
def run_fc2_fetch():
    import requests

    # 1. Узнаём информацию о текущем стриме
    STREAM_ID = "58702021"  # основной streamid твоего канала
    info_url = f"https://live.fc2.com/api/memberApi.php?streamid={STREAM_ID}&channel=1"
    info = requests.get(info_url).json()

    # Проверка структуры ответа
    if "data" not in info or "channel_data" not in info["data"]:
        return {"status": "error", "message": "FC2 не вернул данные о канале"}

    channel_data = info["data"]["channel_data"]

    # 2. Получаем channelid комнаты (общая или two-shot)
    channel_id = channel_data.get("channelid")

    # 3. Определяем тип комнаты
    room_type = "two-shot" if channel_data.get("twoshot") == 1 else "main"

    # 4. Загружаем комментарии из нужной комнаты
    API_URL = "https://live.fc2.com/api/getChannelComment.php"
    TOKEN = "ca09371d2972f3c0"

    params = {
        "channel_id": channel_id,
        "token": TOKEN,
        "last_comment_index": -1
    }

    comment_data = requests.get(API_URL, params=params).json()

    # 5. Возвращаем данные в браузер
    return {
        "room_type": room_type,
        "channel_id": channel_id,
        "comments": comment_data.get("comments", []),
        "last_comment_index": comment_data.get("last_comment_index"),
        "status": comment_data.get("status")
    }

# -------------------- PUBLIC PRIVACY POLICY --------------------

PRIVACY_POLICY_VERSION = "2026-12-12"

@panel_bp.route("/privacy", methods=["GET"])
def privacy_policy():
    """Public privacy policy; available without signing in."""
    return render_template("privacy_policy.html")


def _record_privacy_acceptance(model_id):
    """Keep a minimal record of the policy version accepted at registration."""
    conn = get_connection()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS privacy_policy_acceptances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id INTEGER NOT NULL,
                policy_version TEXT NOT NULL,
                accepted_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            )
        """)
        conn.execute(
            "INSERT INTO privacy_policy_acceptances (model_id, policy_version) VALUES (?, ?)",
            (model_id, PRIVACY_POLICY_VERSION)
        )
        conn.commit()
    finally:
        conn.close()


@panel_bp.route("/register", methods=["GET", "POST"])
def register():

    # ЗАМЕНИ этот адрес на свой рабочий email.
    contact_email = "YOUR_EMAIL@example.com"

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        pwd = request.form.get("password", "").strip()
        confirm = request.form.get("confirm", "").strip()
        registration_code = request.form.get("registration_code", "").strip()
        privacy_accepted = request.form.get("privacy_policy_accept") == "on"

        if not privacy_accepted:
            return render_template(
                "register.html",
                error="Для регистрации необходимо ознакомиться с политикой конфиденциальности и подтвердить согласие.",
                contact_email=contact_email
            )

        if not registration_code:
            return render_template(
                "register.html",
                error="Для регистрации нужен персональный код приглашения.",
                contact_email=contact_email
            )

        if pwd != confirm:
            return render_template(
                "register.html",
                error="Пароли не совпадают",
                contact_email=contact_email
            )

        try:
            register_model_with_code(
                registration_code=registration_code,
                username=username,
                password_hash=pwd,
                display_name=username,
                lovense_token=None,
                uid=None
            )
            model = get_model_by_username(username)
            if model:
                _record_privacy_acceptance(model["id"])
        except RegistrationError as exc:
            return render_template(
                "register.html",
                error=str(exc),
                contact_email=contact_email
            )

        return redirect(url_for("panel.login"))

    return render_template(
        "register.html",
        contact_email=contact_email
    )
