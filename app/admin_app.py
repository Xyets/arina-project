"""Owner-only FlowTip Admin starter.

Credentials are supplied through environment variables:
  FLOWTIP_ADMIN_USERNAME
  FLOWTIP_ADMIN_PASSWORD_HASH

Generate the password hash with:
  python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash(input('Admin password: ')))"
"""
from functools import wraps
import hmac
import os
import secrets
import threading
import json
import time
import socket
import math
import hashlib
import shutil
from datetime import datetime, date, timedelta
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from services.database import get_connection, create_registration_code as db_create_registration_code
from services.logs_service import add_error_log, load_error_logs

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

# Per-process defense-in-depth throttling. In a multi-worker deployment, also
# configure request rate limiting at Nginx/the reverse proxy.
_ATTEMPTS = {}
_ATTEMPTS_LOCK = threading.Lock()
_MAX_ATTEMPTS = 5
_LOCK_SECONDS = 15 * 60


def _credentials():
    username = os.environ.get("FLOWTIP_ADMIN_USERNAME", "").strip()
    password_hash = os.environ.get("FLOWTIP_ADMIN_PASSWORD_HASH", "").strip()
    if not username or not password_hash:
        current_app.logger.error(
            "FlowTip Admin is disabled: FLOWTIP_ADMIN_USERNAME and/or "
            "FLOWTIP_ADMIN_PASSWORD_HASH is not configured."
        )
        return None, None
    return username, password_hash


def _csrf_token():
    token = session.get("admin_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["admin_csrf_token"] = token
    return token


def _valid_csrf():
    supplied = request.form.get("csrf_token", "")
    expected = session.get("admin_csrf_token", "")
    return bool(supplied and expected and hmac.compare_digest(supplied, expected))


def _client_key():
    # Do not trust X-Forwarded-For here; only use it if ProxyFix is deliberately
    # configured for the known reverse proxy elsewhere in the application.
    return request.remote_addr or "unknown"


def _is_rate_limited(key):
    now = time.monotonic()
    with _ATTEMPTS_LOCK:
        entry = _ATTEMPTS.get(key)
        if not entry:
            return False
        failures, locked_until = entry
        if locked_until > now:
            return True
        if locked_until:
            _ATTEMPTS.pop(key, None)
    return False


def _record_failure(key):
    now = time.monotonic()
    with _ATTEMPTS_LOCK:
        failures, locked_until = _ATTEMPTS.get(key, (0, 0))
        if locked_until > now:
            return
        failures += 1
        _ATTEMPTS[key] = (failures, now + _LOCK_SECONDS if failures >= _MAX_ATTEMPTS else 0)


def _clear_failures(key):
    with _ATTEMPTS_LOCK:
        _ATTEMPTS.pop(key, None)


class _FlowTipErrorHandler(__import__("logging").Handler):
    """Writes application errors to a separate, bounded diagnostic file."""
    def emit(self, record):
        try:
            message = self.format(record)
            add_error_log(record.levelname, message)
        except Exception:
            self.handleError(record)


def _ensure_error_log_handler(app):
    # Attach once per Flask app instance, not once per request.
    if not getattr(app, "_flowtip_error_handler_installed", False):
        import logging
        handler = _FlowTipErrorHandler(level=logging.ERROR)
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        app.logger.addHandler(handler)
        app._flowtip_error_handler_installed = True


def _check_tcp_service(host, port, timeout=0.6):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False

def _monitoring_snapshot(app):
    _ensure_error_log_handler(app)
    checks = [{"name": "Flask / админ-панель", "ok": True, "detail": "Текущий запрос успешно обработан"}]
    # Redis ping is read-only; it does not change keys or donation data.
    try:
        from services.redis_client import redis_client
        redis_client.ping()
        checks.append({"name": "Redis", "ok": True, "detail": "Ответ получен"})
    except Exception as exc:
        checks.append({"name": "Redis", "ok": False, "detail": f"Нет ответа ({type(exc).__name__})"})
    ws_ok = _check_tcp_service("127.0.0.1", 8765)
    checks.append({"name": "WebSocket :8765", "ok": ws_ok, "detail": "Порт принимает соединения" if ws_ok else "Нет соединения на 127.0.0.1:8765"})
    return checks, load_error_logs(100)


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        configured_username, _ = _credentials()
        authenticated_as = session.get("flowtip_admin_username")
        if (
            session.get("flowtip_admin_authenticated") is not True
            or not configured_username
            or not isinstance(authenticated_as, str)
            or not hmac.compare_digest(authenticated_as, configured_username)
        ):
            session.pop("flowtip_admin_authenticated", None)
            session.pop("flowtip_admin_username", None)
            return redirect(url_for("admin.login"))
        return view(*args, **kwargs)
    return wrapped


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    configured_username, password_hash = _credentials()
    if not configured_username or not password_hash:
        return render_template("admin_login.html", disabled=True, csrf_token=_csrf_token()), 503

    if session.get("flowtip_admin_authenticated") is True:
        return redirect(url_for("admin.dashboard"))

    client_key = _client_key()
    if _is_rate_limited(client_key):
        return render_template(
            "admin_login.html", error="Слишком много неудачных попыток. Попробуйте позже.",
            csrf_token=_csrf_token(),
        ), 429

    error = None
    if request.method == "POST":
        if not _valid_csrf():
            abort(400, description="Недействительный CSRF-токен")

        submitted_username = request.form.get("username", "").strip()
        submitted_password = request.form.get("password", "")
        username_ok = hmac.compare_digest(submitted_username, configured_username)
        try:
            password_ok = check_password_hash(password_hash, submitted_password)
        except (ValueError, TypeError):
            current_app.logger.exception("Invalid FLOWTIP_ADMIN_PASSWORD_HASH format")
            password_ok = False

        if username_ok and password_ok:
            _clear_failures(client_key)
            # Clear any model session first: admin and model auth must not mix.
            session.clear()
            session["flowtip_admin_authenticated"] = True
            session["flowtip_admin_username"] = configured_username
            session["admin_csrf_token"] = secrets.token_urlsafe(32)
            session.permanent = True
            return redirect(url_for("admin.dashboard"))

        _record_failure(client_key)
        error = "Неверный логин или пароль"

    return render_template("admin_login.html", error=error, csrf_token=_csrf_token())


@admin_bp.route("/logout", methods=["POST"])
@admin_required
def logout():
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")
    session.clear()
    return redirect(url_for("admin.login"))


@admin_bp.route("/registration-codes/create", methods=["POST"])
@admin_required
def create_registration_code_route():
    """Create one high-entropy registration code without exposing model credentials."""
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")

    # The DB helper normalizes codes to uppercase. Hex keeps the code easy to copy
    # and avoids ambiguous characters such as O/0 and I/1.
    for _ in range(5):
        code = secrets.token_hex(5).upper()
        try:
            db_create_registration_code(code)
            flash(f"Создан регистрационный ключ: {code}", "success")
            break
        except ValueError:
            # Extremely unlikely collision; retry with a new random value.
            continue
    else:
        current_app.logger.exception("Could not create a registration code after retries")
        flash("Не удалось создать ключ. Проверь журнал приложения.", "error")

    return redirect(url_for("admin.dashboard") + "#registration-codes")


@admin_bp.route("/registration-codes/<int:code_id>/delete", methods=["POST"])
@admin_required
def delete_registration_code_route(code_id):
    """Delete only an unused registration code; preserve used-code history."""
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")

    conn = get_connection()
    try:
        # Do not delete a key if it was consumed after the page was rendered.
        cursor = conn.execute(
            "DELETE FROM registration_codes WHERE id = ? AND used = 0",
            (code_id,),
        )
        conn.commit()
        if cursor.rowcount == 1:
            flash("Неиспользованный регистрационный ключ удалён.", "success")
        else:
            flash(
                "Ключ не удалён: он уже использован или не существует. "
                "Использованные ключи сохраняются в истории.",
                "error",
            )
    except Exception:
        conn.rollback()
        current_app.logger.exception("Could not delete registration code id=%s", code_id)
        flash("Не удалось удалить ключ. Проверь журнал приложения.", "error")
    finally:
        conn.close()

    return redirect(url_for("admin.dashboard") + "#registration-codes")




# -------------------- ACCOUNT DELETION --------------------

def _ensure_deletion_requests_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_deletion_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_id INTEGER NOT NULL UNIQUE,
            requested_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
        )
    """)
    conn.commit()


def _remove_file_if_exists(path, errors):
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
    except Exception as exc:
        errors.append(f"{path}: {type(exc).__name__}")


def _delete_model_files(profile_keys):
    """Remove only files whose names/locations are tied to the selected profile keys."""
    errors = []
    data_dirs = {
        "rules": Path("data/rules"),
        "vip": Path("data/vip"),
        "stats": Path("data/stats"),
        "goals": Path("data/goals"),
        "reactions": Path("data/reactions"),
        "donations": Path("data/donations"),
        "adjustments": Path("data/admin_donation_adjustments"),
    }

    for key in profile_keys:
        exact_files = [
            data_dirs["rules"] / f"rules_{key}.json",
            data_dirs["vip"] / f"vip_{key}.json",
            data_dirs["vip"] / f"vip_{key}.json.tmp",
            data_dirs["stats"] / f"stats_{key}.json",
            data_dirs["stats"] / f"stats_archive_{key}.json",
            data_dirs["goals"] / f"goal_{key}.json",
            data_dirs["reactions"] / f"reactions_{key}.json",
            data_dirs["donations"] / f"donations_{key}.log",
            data_dirs["adjustments"] / f"{key}.json",
            data_dirs["adjustments"] / f"{key}_history.jsonl",
        ]
        for path in exact_files:
            _remove_file_if_exists(path, errors)

        # VIP backups are named vip_<profile_key>.<date>.bak.
        vip_dir = data_dirs["vip"]
        if vip_dir.exists():
            for path in vip_dir.iterdir():
                if path.name.startswith(f"vip_{key}.") and path.suffix in {".bak", ".tmp"}:
                    _remove_file_if_exists(path, errors)

        # Profile-specific reaction images use <profile_key>_<uuid>_<filename>.
        for image_dir in (Path("data/reactions/images"), Path("static/reactions")):
            if image_dir.exists():
                for path in image_dir.iterdir():
                    if path.name.startswith(f"{key}_"):
                        _remove_file_if_exists(path, errors)

        # Audit records are stored in a dedicated directory per profile.
        audit_dir = Path("logs/audit") / key
        try:
            if audit_dir.exists():
                shutil.rmtree(audit_dir)
        except Exception as exc:
            errors.append(f"{audit_dir}: {type(exc).__name__}")

    return errors


@admin_bp.route("/models/<int:model_id>/delete", methods=["POST"])
@admin_required
def delete_model_route(model_id):
    """Permanently delete a model and all profile-scoped data after owner confirmation."""
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")

    conn = get_connection()
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        model = conn.execute(
            "SELECT id, username, uid FROM models WHERE id = ?", (model_id,)
        ).fetchone()
        if not model:
            flash("Модель не найдена. Возможно, она уже удалена.", "error")
            return redirect(url_for("admin.dashboard") + "#models")

        confirmed_username = request.form.get("confirm_username", "").strip()
        if confirmed_username != model["username"]:
            flash("Удаление отменено: логин не совпадает.", "error")
            return redirect(url_for("admin.dashboard") + "#models")

        profiles = conn.execute(
            "SELECT profile_key FROM profiles WHERE model_id = ?", (model_id,)
        ).fetchall()
        profile_keys = [row["profile_key"] for row in profiles]

        # Remove filesystem data first. If any deletion fails, keep the account row
        # so the owner can retry rather than leaving an inaccessible partial account.
        errors = _delete_model_files(profile_keys)
        if errors:
            current_app.logger.error(
                "Account deletion incomplete for model_id=%s: %s", model_id, errors
            )
            flash(
                "Не все файлы удалось удалить. Запись модели сохранена; проверь права доступа и повтори удаление.",
                "error",
            )
            return redirect(url_for("admin.dashboard") + "#models")

        try:
            # Explicit deletes also cover databases created before FK enforcement was enabled.
            tables = {
                row["name"] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "extension_tokens" in tables:
                conn.execute("DELETE FROM extension_tokens WHERE model_id = ?", (model_id,))
            if "extension_pair_codes" in tables:
                conn.execute("DELETE FROM extension_pair_codes WHERE model_id = ?", (model_id,))
            if "account_deletion_requests" in tables:
                conn.execute("DELETE FROM account_deletion_requests WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM models WHERE id = ?", (model_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            current_app.logger.exception("Database deletion failed for model_id=%s", model_id)
            flash(
                "Файлы модели удалены, но запись в базе удалить не удалось. Обратись к журналу ошибок.",
                "error",
            )
            return redirect(url_for("admin.dashboard") + "#models")

        # Clear model-scoped ephemeral Redis state.
        try:
            from services.redis_client import redis_client
            redis_client.hdel("user_modes", model["username"])
            if model["uid"]:
                redis_client.hdel("connected_users", model["uid"])
        except Exception:
            current_app.logger.exception("Could not clear Redis state for deleted model_id=%s", model_id)

        flash(
            f"Аккаунт {model['username']} и данные его профилей удалены.",
            "success",
        )
    except Exception:
        conn.rollback()
        current_app.logger.exception("Could not delete model id=%s", model_id)
        flash("Не удалось выполнить удаление. Проверь журнал ошибок.", "error")
    finally:
        conn.close()

    return redirect(url_for("admin.dashboard") + "#models")


_ADMIN_ADJUSTMENTS_ROOT = Path("data/admin_donation_adjustments")
_ALLOWED_CATEGORIES = {"vibrations", "actions", "wheel", "other"}
_CATEGORY_LABELS = {
    "vibrations": "Вибрация",
    "actions": "Действие",
    "wheel": "Колесо фортуны",
    "other": "Обычный донат",
}


def _adjustments_path(profile_key):
    return _ADMIN_ADJUSTMENTS_ROOT / f"{profile_key}.json"


def _load_adjustments(profile_key):
    path = _adjustments_path(profile_key)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        current_app.logger.exception("Could not read donation adjustments for %s", profile_key)
        return {}


def _save_adjustments(profile_key, adjustments):
    path = _adjustments_path(profile_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(adjustments, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _append_adjustment_history(profile_key, entry):
    path = _ADMIN_ADJUSTMENTS_ROOT / f"{profile_key}_history.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _atomic_json_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _recalculate_period_summary(period, profile_key):
    """Rebuild archived totals from its daily rows after an admin correction."""
    days = period.get("days") or {}
    for data in days.values():
        for key in _ALLOWED_CATEGORIES:
            data[key] = float(data.get(key, 0.0) or 0.0)
        data["total"] = sum(data[key] for key in _ALLOWED_CATEGORIES)

    total_vibr = sum(float(d.get("vibrations", 0.0)) for d in days.values())
    total_actions = sum(float(d.get("actions", 0.0)) for d in days.values())
    total_wheel = sum(float(d.get("wheel", 0.0)) for d in days.values())
    total_other = sum(float(d.get("other", 0.0)) for d in days.values())
    total_points = sum(float(d.get("total", 0.0)) for d in days.values())
    admin_fee = (total_vibr + total_wheel) * 0.7 * 0.1 if profile_key.split("_")[0].lower() == "irina" else 0.0

    period["vibrations"] = total_vibr
    period["actions"] = total_actions
    period["wheel"] = total_wheel
    period["other"] = total_other
    period["total_points"] = total_points
    # Keep the legacy field name used by existing archive templates.
    period["archi_fee"] = admin_fee
    period["admin_fee"] = admin_fee
    period["total_income"] = total_points * 0.7 - admin_fee
    period["days"] = days


def _change_stats_or_archive(profile_key, day_string, category, delta):
    """Apply a category delta to an open day or a day inside a closed archive period."""
    if category not in _ALLOWED_CATEGORIES or abs(delta) < 1e-9:
        return

    stats_path = Path("data/stats") / f"stats_{profile_key}.json"
    if stats_path.exists():
        try:
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Не удалось прочитать текущую статистику.") from exc
        if day_string in stats:
            day = stats[day_string]
            for key in (*_ALLOWED_CATEGORIES, "donations_sum"):
                day.setdefault(key, 0.0)
            day[category] = max(0.0, float(day.get(category, 0.0)) + delta)
            day["total"] = sum(float(day.get(key, 0.0)) for key in _ALLOWED_CATEGORIES)
            _atomic_json_write(stats_path, stats)
            return

    archive_path = Path("data/stats") / f"stats_archive_{profile_key}.json"
    if archive_path.exists():
        try:
            archive = json.loads(archive_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Не удалось прочитать архив статистики.") from exc
        matched_periods = []
        for period in archive.get("periods", []):
            days = period.get("days") or {}
            if day_string not in days:
                continue
            day = days[day_string]
            for key in _ALLOWED_CATEGORIES:
                day.setdefault(key, 0.0)
            day[category] = max(0.0, float(day.get(category, 0.0)) + delta)
            day["total"] = sum(float(day.get(key, 0.0)) for key in _ALLOWED_CATEGORIES)
            _recalculate_period_summary(period, profile_key)
            matched_periods.append(period)
        if matched_periods:
            _atomic_json_write(archive_path, archive)
            return

    raise RuntimeError("Дата не найдена ни в текущей статистике, ни в архиве. Изменение отменено.")


def _find_audit_donation(profile_key, mode, event_id, day_string):
    path = Path("logs/audit") / profile_key / str(mode) / day_string / "events.jsonl"
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            raw = record.get("raw") or {}
            if str(record.get("event_id") or "") == event_id and (
                record.get("type") == "donation" or raw.get("type") == "donation"
            ):
                return record
    return None


@admin_bp.route("/donations/<profile_key>/<day_string>/<event_id>/edit", methods=["POST"])
@admin_required
def edit_donation_route(profile_key, day_string, event_id):
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")
    try:
        date.fromisoformat(day_string)
        new_amount = float(request.form.get("amount", ""))
        category = request.form.get("category", "")
        if not math.isfinite(new_amount) or new_amount < 0 or category not in _ALLOWED_CATEGORIES:
            raise ValueError
    except (ValueError, TypeError):
        flash("Укажи корректную неотрицательную сумму и тип действия.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")

    conn = get_connection()
    try:
        profile_row = conn.execute("SELECT profile_key, mode FROM profiles WHERE profile_key = ?", (profile_key,)).fetchone()
    finally:
        conn.close()
    if not profile_row:
        abort(404)
    record = _find_audit_donation(profile_key, profile_row["mode"], event_id, day_string)
    if not record:
        flash("Запись не найдена в аудите за указанную дату.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")

    raw = record.get("raw") or {}
    original_amount = float(raw.get("amount") or 0)
    adjustments = _load_adjustments(profile_key)
    old = adjustments.get(event_id, {})
    old_effective = 0.0 if old.get("excluded") else float(old.get("amount", original_amount))
    old_category = old.get("category") or raw.get("category") or request.form.get("old_category") or category
    if old_category not in _ALLOWED_CATEGORIES:
        flash("Для старого события выбери категорию, в которой сумма сейчас учтена.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")
    new_effective = 0.0 if old.get("excluded") else new_amount
    try:
        _change_stats_or_archive(profile_key, day_string, old_category, -old_effective)
        _change_stats_or_archive(profile_key, day_string, category, new_effective)
    except Exception:
        current_app.logger.exception("Could not update stats for donation %s", event_id)
        # Best-effort rollback to previous aggregate state.
        try:
            _change_stats_or_archive(profile_key, day_string, old_category, old_effective)
            _change_stats_or_archive(profile_key, day_string, category, -new_effective)
        except Exception:
            current_app.logger.exception("Could not roll back stats for donation %s", event_id)
        flash("Не удалось изменить статистику. Проверь журнал приложения.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")

    adjustments[event_id] = {
        "amount": new_amount,
        "category": category,
        "action_label": (
            (raw.get("action_label") or _CATEGORY_LABELS[category])
            if (raw.get("category") == category or old.get("category") == category)
            else _CATEGORY_LABELS[category]
        ),
        "excluded": bool(old.get("excluded", False)),
        "original_amount": float(old.get("original_amount", original_amount)),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "updated_by": session.get("flowtip_admin_username", "admin"),
    }
    _save_adjustments(profile_key, adjustments)
    _append_adjustment_history(profile_key, {
        "event_id": event_id, "day": day_string, "operation": "edit",
        "before_amount": original_amount, "after_amount": new_amount,
        "before_category": old_category, "after_category": category,
        "excluded": bool(old.get("excluded", False)),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "updated_by": session.get("flowtip_admin_username", "admin"),
    })
    flash("Донат исправлен; дневная статистика обновлена.", "success")
    return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")


@admin_bp.route("/donations/<profile_key>/<day_string>/<event_id>/exclude", methods=["POST"])
@admin_required
def exclude_donation_route(profile_key, day_string, event_id):
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")
    try:
        date.fromisoformat(day_string)
    except ValueError:
        abort(400)
    conn = get_connection()
    try:
        profile_row = conn.execute("SELECT profile_key, mode FROM profiles WHERE profile_key = ?", (profile_key,)).fetchone()
    finally:
        conn.close()
    if not profile_row:
        abort(404)
    record = _find_audit_donation(profile_key, profile_row["mode"], event_id, day_string)
    if not record:
        flash("Запись не найдена в аудите за указанную дату.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")

    raw = record.get("raw") or {}
    adjustments = _load_adjustments(profile_key)
    old = adjustments.get(event_id, {})
    if old.get("excluded"):
        flash("Этот донат уже исключён из статистики.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")
    amount = float(old.get("amount", raw.get("amount") or 0))
    category = old.get("category") or raw.get("category") or request.form.get("old_category", "")
    if category not in _ALLOWED_CATEGORIES:
        flash("Для старого события укажи, в какую категорию оно сейчас включено в статистике.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")
    try:
        _change_stats_or_archive(profile_key, day_string, category, -amount)
    except Exception:
        current_app.logger.exception("Could not exclude donation %s", event_id)
        flash("Не удалось скорректировать статистику. Проверь журнал приложения.", "error")
        return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")

    adjustments[event_id] = {
        "amount": float(old.get("amount", raw.get("amount") or 0)),
        "category": category,
        "excluded": True,
        "original_amount": float(old.get("original_amount", raw.get("amount") or 0)),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "updated_by": session.get("flowtip_admin_username", "admin"),
    }
    _save_adjustments(profile_key, adjustments)
    _append_adjustment_history(profile_key, {
        "event_id": event_id, "day": day_string, "operation": "exclude",
        "amount": amount, "category": category,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "updated_by": session.get("flowtip_admin_username", "admin"),
    })
    flash("Донат исключён из дневной статистики; запись сохранена в аудите.", "success")
    return redirect(url_for("admin.dashboard", profile=profile_key, date_from=day_string, date_to=day_string) + "#donation-journal")


@admin_bp.route("/errors/<error_hash>/delete", methods=["POST"])
@admin_required
def delete_error(error_hash):
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")
    if not re.fullmatch(r"[a-f0-9]{64}", error_hash or ""):
        abort(400, description="Некорректный идентификатор ошибки")
    from services.logs_service import delete_error_log_by_hash
    if delete_error_log_by_hash(error_hash):
        flash("Запись ошибки удалена из журнала.", "success")
    else:
        flash("Запись уже удалена или журнал изменился. Обнови страницу.", "error")
    return redirect(url_for("admin.dashboard") + "#system-monitoring")


@admin_bp.route("/errors/clear", methods=["POST"])
@admin_required
def clear_errors():
    if not _valid_csrf():
        abort(400, description="Недействительный CSRF-токен")
    from services.logs_service import clear_error_logs
    if clear_error_logs():
        flash("Журнал ошибок очищен. Новые ошибки будут записываться как обычно.", "success")
    else:
        flash("Не удалось очистить журнал ошибок. Проверь права доступа к файлу.", "error")
    return redirect(url_for("admin.dashboard") + "#system-monitoring")


@admin_bp.route("/")
@admin_required
def dashboard():
    _ensure_error_log_handler(current_app)
    monitoring_checks, recent_errors = _monitoring_snapshot(current_app)
    recent_error_items = [
        {"line": line, "key": hashlib.sha256(line.encode("utf-8")).hexdigest()}
        for line in recent_errors
    ]
    conn = get_connection()
    try:
        model_count = conn.execute("SELECT COUNT(*) FROM models").fetchone()[0]
        profile_count = conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
        try:
            unused_codes = conn.execute(
                "SELECT COUNT(*) FROM registration_codes WHERE used = 0"
            ).fetchone()[0]
        except Exception:
            # Allows the dashboard to open if an older DB lacks this optional table.
            unused_codes = None

        models = conn.execute("""
            SELECT m.id, m.username, m.display_name, m.created_at, m.uid,
                   COUNT(p.id) AS profile_count
            FROM models AS m
            LEFT JOIN profiles AS p ON p.model_id = m.id
            GROUP BY m.id, m.username, m.display_name, m.created_at, m.uid
            ORDER BY m.created_at DESC, m.id DESC
        """).fetchall()
        codes = conn.execute("""
            SELECT rc.id, rc.code, rc.used, rc.created_at, rc.used_at,
                   m.username AS used_by_username
            FROM registration_codes AS rc
            LEFT JOIN models AS m ON m.id = rc.used_by
            ORDER BY rc.created_at DESC, rc.id DESC
        """).fetchall()
        _ensure_deletion_requests_table(conn)
        deletion_requests = conn.execute("""
            SELECT r.id, r.model_id, r.requested_at,
                   m.username, m.display_name
            FROM account_deletion_requests AS r
            JOIN models AS m ON m.id = r.model_id
            ORDER BY r.requested_at ASC, r.id ASC
        """).fetchall()
    except Exception:
        current_app.logger.exception("Could not load FlowTip Admin overview")
        abort(500)
    finally:
        conn.close()

    conn = get_connection()
    try:
        profiles = conn.execute("""
            SELECT p.profile_key, p.mode, m.username
            FROM profiles AS p
            JOIN models AS m ON m.id = p.model_id
            ORDER BY m.username COLLATE NOCASE, p.mode
        """).fetchall()
    finally:
        conn.close()

    selected_profile = (request.args.get("profile") or "").strip()
    allowed_profiles = {row["profile_key"] for row in profiles}
    if selected_profile not in allowed_profiles:
        selected_profile = profiles[0]["profile_key"] if profiles else ""

    today = date.today().isoformat()
    date_from = (request.args.get("date_from") or today).strip()
    date_to = (request.args.get("date_to") or today).strip()
    sender_query = (request.args.get("sender") or "").strip()[:100]
    amount_query = (request.args.get("amount") or "").strip()[:30]
    try:
        from_day = date.fromisoformat(date_from)
        to_day = date.fromisoformat(date_to)
        if from_day > to_day:
            raise ValueError("date_from after date_to")
    except ValueError:
        date_from = date_to = today
        from_day = to_day = date.today()

    try:
        amount_min = float(amount_query) if amount_query else None
        if amount_min is not None and amount_min < 0:
            raise ValueError("negative amount")
    except ValueError:
        amount_min = None
        amount_query = ""

    donations = []
    adjustments = _load_adjustments(selected_profile) if selected_profile else {}
    if selected_profile:
        profile_row = next((p for p in profiles if p["profile_key"] == selected_profile), None)
        if profile_row:
            audit_root = Path("logs/audit") / selected_profile / str(profile_row["mode"])
            day = from_day
            while day <= to_day:
                event_file = audit_root / day.isoformat() / "events.jsonl"
                try:
                    with event_file.open("r", encoding="utf-8") as handle:
                        for line in handle:
                            try:
                                record = json.loads(line)
                                raw = record.get("raw") or {}
                                if record.get("type") != "donation" and raw.get("type") != "donation":
                                    continue
                                sender = str(raw.get("sender") or raw.get("name") or "Аноним")
                                amount = float(raw.get("amount") or 0)
                                if sender_query and sender_query.casefold() not in sender.casefold():
                                    continue
                                event_id = str(record.get("event_id") or "")
                                adjustment = adjustments.get(event_id, {})
                                if adjustment.get("excluded"):
                                    continue
                                amount = float(adjustment.get("amount", amount))
                                if amount_min is not None and amount < amount_min:
                                    continue
                                category = adjustment.get("category") or raw.get("category") or "unknown"
                                action_label = adjustment.get("action_label") or raw.get("action_label") or ("Тип не записан" if category == "unknown" else _CATEGORY_LABELS.get(category, "Обычный донат"))
                                timestamp = record.get("ts_local") or record.get("ts_utc") or "—"
                                donations.append({
                                    "timestamp": timestamp,
                                    "day": timestamp[:10],
                                    "sender": sender,
                                    "amount": amount,
                                    "category": category,
                                    "action_label": action_label,
                                    "event_id": event_id,
                                    "excluded": False,
                                })
                            except (ValueError, TypeError, json.JSONDecodeError):
                                continue
                except FileNotFoundError:
                    pass
                except OSError:
                    current_app.logger.exception("Could not read donation audit file %s", event_file)
                day += timedelta(days=1)

    donations.sort(key=lambda item: item["timestamp"], reverse=True)
    donation_count = len(donations)
    donations = donations[:500]

    return render_template(
        "admin_dashboard.html",
        admin_username=session.get("flowtip_admin_username", "admin"),
        model_count=model_count,
        profile_count=profile_count,
        unused_codes=unused_codes,
        models=models,
        codes=codes,
        deletion_requests=deletion_requests,
        profiles=profiles,
        selected_profile=selected_profile,
        date_from=date_from,
        date_to=date_to,
        sender_query=sender_query,
        amount_query=amount_query,
        donations=donations,
        donation_count=donation_count,
        csrf_token=_csrf_token(),
        flashes=[],
        monitoring_checks=monitoring_checks,
        recent_errors=recent_errors,
        recent_error_items=recent_error_items,
    )
