
import sys
import os
import hmac
import hashlib
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import logging
logging.basicConfig(level=logging.INFO)
import uuid
import random
import asyncio
import json
import websockets
import aiohttp
from services.vip_service import update_vip
from services.logs_service import add_log
from services.lovense_service import send_vibration_cloud_async
from services.database import get_profile_by_key, get_connection
from services.goal_service import load_goal
from services.vibration_manager import vibration_queues, stop_events, ensure_profile
from services.redis_client import redis_client
from services.vibration_manager import init_vibration_queues

# ---------------- ГЛОБАЛЬНЫЕ СТРУКТУРЫ ----------------

CONNECTED_SOCKETS = set()
CLIENT_TYPES = {}          # ws -> "panel" / "obs"
CLIENT_PROFILES = {}       # ws -> profile_key (panel/obs) or username (extension)
CLIENT_EXTENSION_USERS = {} # ws -> authenticated model username
CLIENT_EXTENSION_MODES = {} # ws -> "private" / "public" from FC2 page
WS_EVENT_LOOP = None

MAX_QUEUE_SIZE = 50  # максимум вибраций в очереди на профиль

# Задачи worker хранятся по profile_key, чтобы не запускать дубликаты.
WORKER_TASKS = {}
# Результаты вращений, заранее выбранные сервером и ожидающие ответа OBS.
PENDING_WHEEL_RESULTS = {}


def ensure_profile_worker(profile_key):
    """Создаёт очередь и запускает worker для существующего профиля при необходимости."""
    if not profile_key or not get_profile_by_key(profile_key):
        return False

    ensure_profile(profile_key)

    task = WORKER_TASKS.get(profile_key)
    if task is None or task.done():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            print(f"⚠ Нет активного event loop для worker {profile_key}")
            return False

        WORKER_TASKS[profile_key] = loop.create_task(
            vibration_worker(profile_key)
        )
        print(f"🚀 DYNAMIC WORKER STARTING FOR {profile_key}")

    return True


def safe_enqueue_vibration(profile_key, strength, duration):
    """
    Добавляет вибрацию в очередь с ограничением размера.
    Если очередь переполнена — удаляем самый старый элемент.
    """
    if not ensure_profile_worker(profile_key):
        print(f"⚠ safe_enqueue_vibration: unknown profile_key {profile_key}")
        return

    q = vibration_queues[profile_key]

    # если очередь слишком большая — удаляем старые элементы
    while q.qsize() >= MAX_QUEUE_SIZE:
        try:
            q.get_nowait()
            q.task_done()
        except Exception:
            break

    q.put_nowait((strength, duration))

# ---------------- УТИЛИТА ДЛЯ РАССЫЛКИ ----------------

def ws_send(data, role=None, profile_key=None):
    if WS_EVENT_LOOP is None:
        print("⚠ ws_send: WS_EVENT_LOOP is None, message skipped:", data)
        return

    message = json.dumps(data)
    dead_sockets = []

    for ws in list(CONNECTED_SOCKETS):

        if role and CLIENT_TYPES.get(ws) != role:
            continue

        if profile_key:
            if CLIENT_TYPES.get(ws) == "extension":
                extension_user = CLIENT_EXTENSION_USERS.get(ws)
                if not extension_user or not profile_key.startswith(f"{extension_user}_"):
                    continue
                # Карточка мембера показывается только в private-вкладке FC2.
                if data.get("type") in ("member_entry", "member_exit") and CLIENT_EXTENSION_MODES.get(ws) != "private":
                    continue
            elif CLIENT_PROFILES.get(ws) != profile_key:
                continue

        try:
            # единственный корректный способ проверить сокет в websockets 12.x+
            future = asyncio.run_coroutine_threadsafe(ws.send(message), WS_EVENT_LOOP)
        except Exception as e:
            print("❌ ws_send error:", e)
            dead_sockets.append(ws)

    for ws in dead_sockets:
        CONNECTED_SOCKETS.discard(ws)
        CLIENT_TYPES.pop(ws, None)
        CLIENT_PROFILES.pop(ws, None)
        CLIENT_EXTENSION_USERS.pop(ws, None)
        CLIENT_EXTENSION_MODES.pop(ws, None)



# ---------------- ВИБРАЦИИ ----------------
async def vibration_worker(profile_key):
    import time
    worker_id = f"{profile_key}-{int(time.time()*1000)}"
    print(f"🔥 WORKER STARTED id={worker_id} for {profile_key}")

    from services.vibration_manager import vibration_queues, stop_events
    from services.lovense_service import start_vibration_cloud_async, stop_vibration_cloud_async

    if not get_profile_by_key(profile_key):
        print(f"❌ Worker: profile {profile_key} no longer exists")
        return

    q = vibration_queues[profile_key]

    while True:
        try:
            print(f"⏳ [{profile_key}] [{worker_id}] WAITING FOR NEXT VIBRATION…")
            strength, duration = await q.get()
            print(f"🚀 [{profile_key}] [{worker_id}] START NEW VIBRATION: strength={strength}, duration={duration}")

            ws_send({"queue_update": True, "queue": list(q._queue)}, role="panel", profile_key=profile_key)

            stop_events[profile_key].clear()
            print(f"🔄 [{profile_key}] [{worker_id}] stop_event CLEARED")

            # 🔥 LAN API — duration НЕ работает → вызываем только strength
            await start_vibration_cloud_async(profile_key, strength)

            ws_send({"vibration": {"strength": strength, "duration": duration, "target": profile_key}},
                    role="panel", profile_key=profile_key)
            ws_send({"vibration": {"strength": strength, "duration": duration, "target": profile_key}},
                    role="obs", profile_key=profile_key)

            print(f"⏳ [{profile_key}] [{worker_id}] WAITING {duration}s OR STOP…")

            # -----------------------------
            # 🔥 ТОЧНЫЙ ТАЙМЕР С МЕТКАМИ
            # -----------------------------
            start_time = time.time()
            stopped = False

            while True:
                await asyncio.sleep(0.1)
                elapsed = time.time() - start_time

                # Лог каждые 5 секунд
                if int(elapsed) % 5 == 0 and int(elapsed) != 0:
                    print(f"⏱ [{profile_key}] [{worker_id}] elapsed={elapsed:.1f}s (duration={duration})")

                # STOP от панели
                if stop_events[profile_key].is_set():
                    print(f"🛑 [{profile_key}] [{worker_id}] STOP RECEIVED at {elapsed:.1f}s")

                    await stop_vibration_cloud_async(profile_key)

                    ws_send({"stop": True, "target": profile_key}, role="panel", profile_key=profile_key)
                    ws_send({"stop": True, "target": profile_key}, role="obs", profile_key=profile_key)

                    stopped = True
                    break

                # NATURAL END по duration
                if elapsed >= duration:
                    print(f"⏳ [{profile_key}] [{worker_id}] NATURAL END at {elapsed:.1f}s — sending STOP")
                    await stop_vibration_cloud_async(profile_key)
                    break

            # -----------------------------
            # 🔥 ПОСЛЕ ОСТАНОВКИ
            # -----------------------------
            if not q.empty():
                print(f"✨ [{profile_key}] [{worker_id}] NEXT VIBRATION FOUND — STARTING IMMEDIATELY")
            else:
                print(f"🛑 [{profile_key}] [{worker_id}] QUEUE EMPTY — NO NEXT VIBRATION")

        except Exception as e:
            print(f"❌ [{profile_key}] [{worker_id}] ERROR IN WORKER:", e)

        finally:
            q.task_done()

# ---------------- REDIS LISTENER ----------------

async def redis_listener():
    pubsub = redis_client.pubsub()
    pubsub.subscribe("obs_reactions", "vibrations")
    print("🔥 Redis listener started")

    while True:
        try:
            msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
        except Exception as e:
            print("❌ Redis pubsub error:", e)
            await asyncio.sleep(0.5)
            continue

        if msg:
            try:
                raw = msg["data"]
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")

                data = json.loads(raw)

                # ---------- VIBRATIONS ----------
                if "strength" in data and "duration" in data and "profile_key" in data:
                    pk = data["profile_key"]
                    if not get_profile_by_key(pk):
                        print(f"⚠ Redis: vibration for unknown profile {pk}")
                        continue

                    else:
                        safe_enqueue_vibration(pk, data["strength"], data["duration"])
                        print(f"🔥 Redis vibration queued for {pk}: {data['strength']} / {data['duration']}")

                        ws_send({
                            "queue_update": True,
                            "queue": list(vibration_queues[pk]._queue)
                        }, role="panel", profile_key=pk)

                    continue

                # ---------- OBS REACTIONS ----------
                profile_key = data.get("profile")
                # ---------- WHEEL SPIN ----------
                if data.get("wheel_spin"):
                    segments = data.get("segments") or []
                    eligible = []
                    weights = []
                    for index, segment in enumerate(segments):
                        try:
                            chance = int(segment.get("chance", 0))
                        except (TypeError, ValueError):
                            chance = 0
                        if chance > 0:
                            eligible.append(index)
                            weights.append(chance)

                    if not eligible or sum(weights) != 100:
                        print(f"⚠ Wheel not started for {data.get('profile')}: chance total must be 100")
                        ws_send({
                            "type": "wheel_error",
                            "profile": data.get("profile"),
                            "message": "Сумма вероятностей сегментов должна быть ровно 100%."
                        }, role="obs", profile_key=data.get("profile"))
                        ws_send({
                            "type": "wheel_error",
                            "profile": data.get("profile"),
                            "message": "Сумма вероятностей сегментов должна быть ровно 100%."
                        }, role="panel", profile_key=data.get("profile"))
                        continue

                    winner_index = random.choices(eligible, weights=weights, k=1)[0]
                    spin_id = uuid.uuid4().hex
                    PENDING_WHEEL_RESULTS[spin_id] = {
                        "profile": data["profile"],
                        "winner_index": winner_index,
                        "segments": segments
                    }
                    ws_send({
                        "type": "wheel_spin",
                        "profile": data["profile"],
                        "segments": segments,
                        "winner_index": winner_index,
                        "spin_id": spin_id
                    }, role="obs", profile_key=data["profile"])
                    continue
                # ---------- OTHER OBS + WEB REACTIONS ----------
                if get_profile_by_key(profile_key):
                    ws_send(data, role="obs", profile_key=profile_key)
                    ws_send(data, role="web", profile_key=profile_key)
                else:
                    print(f"⚠ Redis: reaction for unknown profile {profile_key}")



            except Exception as e:
                print("❌ Redis parse error:", e)

        # чуть меньше частота опроса
        await asyncio.sleep(0.05)


async def handle_ping(websocket):
    await websocket.send(json.dumps({"type": "pong"}))

async def handle_hello(websocket, data):
    role = data.get("role")
    profile_key = data.get("profile_key")

    # Universal extension authentication: token is looked up by hash.
    # The model identity is taken from the database, never from content.js.
    if role == "extension":
        supplied_token = str(data.get("token") or "")
        if not supplied_token:
            await websocket.send(json.dumps({"error": "extension_auth_failed"}))
            return

        token_hash = hashlib.sha256(supplied_token.encode("utf-8")).hexdigest()
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT m.username, t.id AS token_id
                FROM extension_tokens t
                JOIN models m ON m.id = t.model_id
                WHERE t.token_hash = ? AND t.revoked = 0
                LIMIT 1
                """,
                (token_hash,)
            )
            auth_row = cur.fetchone()
            if not auth_row:
                await websocket.send(json.dumps({"error": "extension_auth_failed"}))
                return

            username = auth_row["username"]
            cur.execute(
                "UPDATE extension_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?",
                (auth_row["token_id"],)
            )
            conn.commit()
        finally:
            conn.close()

        # Режим берём из URL FC2, но модель всегда определяется только токеном.
        mode = str(data.get("mode") or "").lower()
        if mode not in ("private", "public"):
            await websocket.send(json.dumps({"error": "invalid_extension_mode"}))
            return

        profile_key = f"{username}_{mode}"
        if not get_profile_by_key(profile_key):
            await websocket.send(json.dumps({"error": "profile_not_found"}))
            return

        CLIENT_TYPES[websocket] = "extension"
        CLIENT_EXTENSION_USERS[websocket] = username
        CLIENT_EXTENSION_MODES[websocket] = mode
        CLIENT_PROFILES[websocket] = profile_key
        await websocket.send(json.dumps({
            "status": "hello_ok",
            "role": "extension",
            "username": username,
            "mode": mode,
            "profile_key": profile_key
        }))
        print(f"🔐 Universal extension authenticated: {profile_key}")
        return

    if role == "panel":
        CLIENT_TYPES[websocket] = "panel"
        CLIENT_PROFILES[websocket] = profile_key
        if not get_profile_by_key(profile_key):
            await websocket.send(json.dumps({"error": "profile_not_found"}))
            return

        try:
            user, mode = profile_key.split("_")
            redis_client.hset("user_modes", user, mode)
        except Exception as e:
            print("❌ Ошибка обновления режима:", e)

        if profile_key in vibration_queues:
            ws_send({
                "queue_update": True,
                "queue": list(vibration_queues[profile_key]._queue)
            }, role="panel", profile_key=profile_key)

        await websocket.send(json.dumps({"status": "hello_ok", "role": "panel"}))
        return

    if role == "obs":
        CLIENT_TYPES[websocket] = "obs"
        CLIENT_PROFILES[websocket] = profile_key
        if not get_profile_by_key(profile_key):
            await websocket.send(json.dumps({"error": "profile_not_found"}))
            return

        await websocket.send(json.dumps({"status": "hello_ok", "role": "obs"}))

        # OBS goal source is public-only. Send the persisted snapshot on every
        # successful connection so the overlay recovers after reconnect/reload.
        if profile_key.endswith("_public"):
            goal = load_goal(profile_key)
            await websocket.send(json.dumps({
                "goal_update": True,
                "goal": {
                    "current": goal.get("current", 0),
                    "target": goal.get("target", 0),
                    "title": goal.get("title", "")
                },
                "profile": profile_key
            }))
        return

    await websocket.send(json.dumps({"error": "unknown_role"}))

async def handle_viewer_event(websocket, data):
    event = data["event"].lower()
    viewer_id = data.get("user_id")
    viewer_name = data.get("name", "Анонимно")
    text = data.get("text", "")
    user = (
        CLIENT_EXTENSION_USERS.get(websocket)
        if CLIENT_TYPES.get(websocket) == "extension"
        else data.get("user")
    )

    if not user:
        print("⚠ viewer_event rejected: missing authenticated model")
        return

    if CLIENT_TYPES.get(websocket) == "extension":
        mode = CLIENT_EXTENSION_MODES.get(websocket)
        # В публичном эфире входы/выходы не используются для карточки мембера.
        if mode != "private":
            return
    else:
        mode = redis_client.hget("user_modes", user)
        if isinstance(mode, bytes):
            mode = mode.decode("utf-8")
        if mode not in ("private", "public"):
            mode = "private"

    profile_key = f"{user}_{mode}"

    if not get_profile_by_key(profile_key):
        print(f"❌ viewer_event: unknown profile_key {profile_key}")
        return

    profile = update_vip(profile_key, viewer_id, name=viewer_name, event=event)

    ws_send({
        "vip_update": True,
        "user_id": viewer_id,
        "profile_key": profile_key
    }, role="panel", profile_key=profile_key)

    if event == "login":
        ws_send({
            "entry": {
                "user_id": viewer_id,
                # Берём сохранённое VIP-имя, а не временное имя из события входа.
                "name": profile.get("name") or viewer_name,
                "visits": profile["login_count"],
                "total_tips": profile["total"],
                "notes": profile.get("notes", ""),
                "last_login": profile.get("last_login", "")
            }
        }, role="panel", profile_key=profile_key)

        # Separate, read-only notification for Arina's extension.
        # This does not alter the existing panel event or donation pipeline.
        ws_send({
            "type": "member_entry",
            "entry": {
                "user_id": viewer_id,
                "name": profile.get("name") or viewer_name,
                "visits": profile.get("login_count", 0),
                "total_tips": profile.get("total", 0),
                "notes": profile.get("notes", ""),
                "last_login": profile.get("last_login", "")
            }
        }, role="extension", profile_key=profile_key)

        name = profile.get("name", viewer_name)
        notes = profile.get("notes", "").strip() or "нет"
        total = profile.get("total", 0)
        login_count = profile.get("login_count", 0)
        prev_login = profile.get("_previous_login", "нет данных")

        log_message = (
            f"🔵 LOGIN | {name} | "
            f"📝 {notes} | "
            f"💗 {total} | "
            f"Предыдущий вход: {prev_login} | "
            f"Входов: {login_count}"
        )

        add_log(profile_key, log_message)

    elif event == "logout":
        add_log(profile_key, f"🔴 LOGOUT | {viewer_name} ({viewer_id})")

        ws_send({
            "event": "logout",
            "user": user,
            "user_id": viewer_id,
            "name": viewer_name,
            "text": text
        }, role="panel", profile_key=profile_key)

        ws_send({
            "type": "member_exit",
            "user_id": viewer_id
        }, role="extension", profile_key=profile_key)

    else:
        add_log(profile_key, f"📥 EVENT | {event.upper()} | {viewer_name} ({viewer_id}) → {text}")

    ws_send({"type": "refresh_logs"}, role="panel", profile_key=profile_key)


async def _handle_donation_event_impl(websocket, data):
    from services.donation_service import handle_donation

    user = (
        CLIENT_EXTENSION_USERS.get(websocket)
        if CLIENT_TYPES.get(websocket) == "extension"
        else data.get("user")
    )
    user_id = data.get("user_id")
    name = (data.get("name") or "Аноним").strip()
    text = data.get("text", "")
    amount = float(data.get("amount") or 0)

    if CLIENT_TYPES.get(websocket) == "extension":
        mode = CLIENT_EXTENSION_MODES.get(websocket)
        if mode not in ("private", "public"):
            await websocket.send(json.dumps({"error": "extension_mode_missing"}))
            return
    else:
        mode = redis_client.hget("user_modes", user)
        if isinstance(mode, bytes):
            mode = mode.decode("utf-8")
        if mode not in ("private", "public"):
            mode = "private"

    profile_key = f"{user}_{mode}"
    if not get_profile_by_key(profile_key):
        await websocket.send(json.dumps({"error": "profile_not_found"}))
        return
    if not user_id or amount <= 0:
        await websocket.send(json.dumps({"error": "invalid_donation"}))
        return

    result = handle_donation(profile_key, user_id, name, amount, text)

    # Отправляем итоговую накопленную сумму в открытую карточку этого мембера.
    from services.vip_service import load_vip
    member = load_vip(profile_key).get(user_id, {})
    ws_send({
        "member_card_update": {
            "user_id": user_id,
            "tips": member.get("total", 0)
        }
    }, role="panel", profile_key=profile_key)

    ws_send({"vip_update": True, "user_id": user_id, "profile_key": profile_key},
            role="panel", profile_key=profile_key)
    ws_send({"goal_update": True, "goal": result["goal"]}, role="panel", profile_key=profile_key)
    ws_send({"type": "refresh_logs"}, role="panel", profile_key=profile_key)

async def handle_stop(websocket, data):
    profile_key = data.get("profile_key")
    if not get_profile_by_key(profile_key):
        print(f"❌ stop: unknown profile_key {profile_key}")
        return
    if profile_key not in stop_events:
        stop_events[profile_key] = asyncio.Event()

    stop_events[profile_key].set()

    await send_vibration_cloud_async(profile_key, 0, 0)

    ws_send({"stop": True, "target": profile_key}, role="panel", profile_key=profile_key)
    ws_send({"stop": True, "target": profile_key}, role="obs", profile_key=profile_key)

async def handle_vibration(websocket, data):
    profile_key = data.get("profile_key")
    if not get_profile_by_key(profile_key):
        print(f"❌ vibration: unknown profile_key {profile_key}")
        return
    strength = data.get("strength")
    duration = data.get("duration")

    if not profile_key or strength is None or duration is None:
        return

    safe_enqueue_vibration(profile_key, strength, duration)

    ws_send({
        "queue_update": True,
        "queue": list(vibration_queues[profile_key]._queue)
    }, role="panel", profile_key=profile_key)

    ws_send({
        "vibration": {
            "strength": strength,
            "duration": duration,
            "target": profile_key
        }
    }, role="panel", profile_key=profile_key)

    ws_send({
        "vibration": {
            "strength": strength,
            "duration": duration,
            "target": profile_key
        }
    }, role="obs", profile_key=profile_key)

async def handle_clear_queue(websocket, data):
    profile_key = data.get("profile_key")
    if not get_profile_by_key(profile_key):
        print(f"❌ clear_queue: unknown profile_key {profile_key}")
        return
    if profile_key in vibration_queues:
        q = vibration_queues[profile_key]
        while not q.empty():
            try:
                q.get_nowait()
                q.task_done()
            except:
                break

    ws_send({
        "queue_update": True,
        "queue": []
    }, role="panel", profile_key=profile_key)

async def handle_get_queue(websocket, data):
    profile_key = data.get("profile_key")
    if not get_profile_by_key(profile_key):
        print(f"❌ get_queue: unknown profile_key {profile_key}")
        return
    if profile_key in vibration_queues:
        q = list(vibration_queues[profile_key]._queue)
    else:
        q = []

    ws_send({
        "queue_update": True,
        "queue": q
    }, role="panel", profile_key=profile_key)

async def handle_wheel_result(websocket, data):
    profile_key = data.get("profile")
    winner_index = data.get("winner_index")
    spin_id = data.get("spin_id")

    pending = PENDING_WHEEL_RESULTS.pop(spin_id, None) if spin_id else None
    if not pending or pending.get("profile") != profile_key or pending.get("winner_index") != winner_index:
        print("⚠ wheel_result rejected: spin id/result does not match server selection")
        return

    profile = get_profile_by_key(profile_key)
    if not profile:
        print("❌ wheel_result: unknown profile_key")
        return

    # Используем снимок сегментов, с которым запустили именно этот спин.
    # Если настройки изменились во время вращения, приз всё равно совпадёт с OBS.
    segments = pending.get("segments") or []
    if not isinstance(winner_index, int) or winner_index < 0 or winner_index >= len(segments):
        print("❌ wheel_result: invalid winner_index or missing segment snapshot")
        return

    seg = segments[winner_index]
    seg_type = seg.get("type")

    # --- ВИБРАЦИЯ ---
    if seg_type == "vibration":
        strength = int(seg.get("strength", 0))
        duration = int(seg.get("duration", 0))

        add_log(profile_key, f"🏰 Вибрация (колесо): сила={strength}, время={duration}")
        safe_enqueue_vibration(profile_key, strength, duration)

        ws_send({
            "queue_update": True,
            "queue": list(vibration_queues[profile_key]._queue)
        }, role="panel", profile_key=profile_key)
        return

    # --- ДЕЙСТВИЕ ---
    if seg_type == "action":
        action_text = seg.get("action", "")

        add_log(profile_key, f"🎬 Действие (колесо): {action_text}")

        ws_send({
            "reaction": {
                "image": action_text,
                "duration": 5
            },
            "profile": profile_key
        }, role="obs", profile_key=profile_key)

        ws_send({
            "reaction": {
                "image": action_text,
                "duration": 5
            },
            "profile": profile_key
        }, role="web", profile_key=profile_key)


        ws_send({"type": "refresh_logs"}, role="panel", profile_key=profile_key)
        return

    # --- ПОВТОР ---
    if seg_type == "retry":
        # Повтор выбирается сервером заново по тем же весам и снимку сегментов.
        # OBS поставит новый wheel_spin в свою очередь после завершения текущего попапа.
        eligible = []
        weights = []
        for index, segment in enumerate(segments):
            try:
                chance = int(segment.get("chance", 0))
            except (TypeError, ValueError):
                chance = 0

            if chance < 0 or chance > 100:
                print(f"⚠ Wheel retry skipped for {profile_key}: invalid chance")
                return

            if chance > 0:
                eligible.append(index)
                weights.append(chance)

        if not eligible or sum(weights) != 100:
            print(f"⚠ Wheel retry skipped for {profile_key}: chance total must be 100")
            ws_send({
                "type": "wheel_error",
                "profile": profile_key,
                "message": "Сумма вероятностей сегментов должна быть ровно 100%."
            }, role="obs", profile_key=profile_key)
            return

        next_winner_index = random.choices(eligible, weights=weights, k=1)[0]
        next_spin_id = uuid.uuid4().hex
        PENDING_WHEEL_RESULTS[next_spin_id] = {
            "profile": profile_key,
            "winner_index": next_winner_index,
            "segments": segments
        }

        ws_send({
            "type": "wheel_spin",
            "profile": profile_key,
            "segments": segments,
            "winner_index": next_winner_index,
            "spin_id": next_spin_id
        }, role="obs", profile_key=profile_key)

        add_log(profile_key, "🔁 Колесо: повтор")
        return

# ---------------- ОСНОВНОЙ WS HANDLER ----------------

async def ws_handler(websocket):
    CONNECTED_SOCKETS.add(websocket)
    CLIENT_TYPES[websocket] = None

    try:
        async for message in websocket:
            print("📩 WS received:", message)

            # JSON парсинг
            try:
                data = json.loads(message)
            except Exception:
                print("⚠ Невозможно распарсить JSON:", message)
                continue

            # Определяем тип сообщения
            msg_type = data.get("type")

            if msg_type == "set_mode":
                user = data.get("user")
                mode = data.get("mode")

                # сохраняем режим в Redis
                redis_client.hset("user_modes", user, mode)

                # отправляем обновление панели
                ws_send(
                    {
                        "mode_update": True,
                        "user": user,
                        "mode": mode
                    },
                    role="panel",
                    profile_key=f"{user}_{mode}"
                )

                continue


            # Донаты приходят без type
            if msg_type is None and "amount" in data:
                msg_type = "donation"

            # ---------- РОУТЕР СООБЩЕНИЙ ----------
            if msg_type == "ping":
                await handle_ping(websocket)
                continue

            if msg_type == "hello":
                await handle_hello(websocket, data)
                continue

            if "event" in data:
                if CLIENT_TYPES.get(websocket) != "extension":
                    await websocket.send(json.dumps({"error": "extension_auth_required"}))
                    continue
                await handle_viewer_event(websocket, data)
                continue

            if msg_type == "donation":
                if CLIENT_TYPES.get(websocket) != "extension":
                    await websocket.send(json.dumps({"error": "extension_auth_required"}))
                    continue
                await handle_donation_event(websocket, data)
                continue

            if msg_type == "stop":
                await handle_stop(websocket, data)
                continue

            if msg_type == "vibration":
                await handle_vibration(websocket, data)
                continue

            if msg_type == "clear_queue":
                await handle_clear_queue(websocket, data)
                continue

            if msg_type == "get_queue":
                await handle_get_queue(websocket, data)
                continue

            if msg_type == "wheel_result":
                await handle_wheel_result(websocket, data)
                continue


            if msg_type == "wheel_spin":
                # ТЕСТОВОЕ ВРАЩЕНИЕ: тот же выбор победителя, что и при донате
                profile_key = data.get("profile")
                segments = data.get("segments") or []

                if not profile_key or not get_profile_by_key(profile_key):
                    ws_send({
                        "type": "wheel_error",
                        "profile": profile_key,
                        "message": "Профиль не найден."
                    }, role="obs", profile_key=profile_key)
                    continue

                eligible = []
                weights = []

                for index, segment in enumerate(segments):
                    try:
                        chance = int(segment.get("chance", 0))
                    except (TypeError, ValueError):
                        chance = 0

                    if chance < 0 or chance > 100:
                        weights = []
                        eligible = []
                        break

                    if chance > 0:
                        eligible.append(index)
                        weights.append(chance)

                if not eligible or sum(weights) != 100:
                    ws_send({
                        "type": "wheel_error",
                        "profile": profile_key,
                        "message": "Сумма вероятностей сегментов должна быть ровно 100%."
                    }, role="obs", profile_key=profile_key)
                    continue

                winner_index = random.choices(
                    eligible,
                    weights=weights,
                    k=1
                )[0]

                spin_id = uuid.uuid4().hex

                PENDING_WHEEL_RESULTS[spin_id] = {
                    "profile": profile_key,
                    "winner_index": winner_index,
                    "segments": segments
                }

                ws_send({
                    "type": "wheel_spin",
                    "profile": profile_key,
                    "segments": segments,
                    "winner_index": winner_index,
                    "spin_id": spin_id
                }, role="obs", profile_key=profile_key)

                continue


            # ---------- RULES: ADD RULE ----------
            if msg_type == "add_rule":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rules = load_rules(profile_key)

                new_rule = {
                    "id": str(uuid.uuid4()),
                    "min": int(data.get("min", 0)),
                    "max": int(data.get("max", 0)),
                    "strength": int(data.get("strength", 0)),
                    "duration": int(data.get("duration", 0)),
                    "type": data.get("action_type"),
                    "name": data.get("name") or data.get("action") or None,
                    "action": data.get("action") or None,
                    "segments": []
                }

                rules["rules"].append(new_rule)
                save_rules(profile_key, rules)

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="panel",
                    profile_key=profile_key
                )

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="obs",
                    profile_key=profile_key
                )

                continue


            # ---------- RULES: EDIT RULE ----------
            if msg_type == "edit_rule":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("id")

                rules = load_rules(profile_key)

                for r in rules["rules"]:
                    if r["id"] == rule_id:
                        r["min"] = int(data.get("min", 0))
                        r["max"] = int(data.get("max", 0))
                        r["strength"] = int(data.get("strength", 0))
                        r["duration"] = int(data.get("duration", 0))
                        r["type"] = data.get("action_type")

                        if r["type"] == "custom":
                            r["name"] = data.get("name") or data.get("action") or None
                            r["action"] = data.get("action") or None

                        elif r["type"] == "wheel":
                            r["action"] = "wheel"

                        elif r["type"] == "vibration":
                            r["name"] = None
                            r["action"] = None

                save_rules(profile_key, rules)

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="panel",
                    profile_key=profile_key
                )

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="obs",
                    profile_key=profile_key
                )

                continue


            # ---------- RULES: EDIT WHEEL SETTINGS ----------
            if msg_type == "edit_wheel_settings":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("id")
                if not profile_key or not get_profile_by_key(profile_key):
                    await websocket.send(json.dumps({"type": "wheel_settings_error", "message": "Профиль не найден"}))
                    continue

                try:
                    minimum = int(data.get("min", 0))
                    maximum = int(data.get("max", 0))
                    incoming = data.get("segments") or []
                    chances = {int(item["index"]): int(item["chance"]) for item in incoming}
                except (TypeError, ValueError, KeyError):
                    await websocket.send(json.dumps({"type": "wheel_settings_error", "message": "Некорректные настройки колеса"}))
                    continue

                if minimum < 0 or maximum < minimum:
                    await websocket.send(json.dumps({"type": "wheel_settings_error", "message": "Проверь диапазон доната: максимум должен быть не меньше минимума"}))
                    continue
                if not chances or any(chance < 0 or chance > 100 for chance in chances.values()) or sum(chances.values()) != 100:
                    await websocket.send(json.dumps({"type": "wheel_settings_error", "message": "Сумма вероятностей должна быть ровно 100%"}))
                    continue

                rules = load_rules(profile_key)
                found = False
                for rule in rules.get("rules", []):
                    if rule.get("id") != rule_id or rule.get("type") != "wheel":
                        continue
                    segments = rule.get("segments", [])
                    if len(chances) != len(segments) or set(chances) != set(range(len(segments))):
                        break
                    rule["min"] = minimum
                    rule["max"] = maximum
                    for index, segment in enumerate(segments):
                        segment["chance"] = chances[index]
                    found = True
                    break

                if not found:
                    await websocket.send(json.dumps({"type": "wheel_settings_error", "message": "Колесо не найдено или список сегментов изменился. Открой настройки заново."}))
                    continue

                save_rules(profile_key, rules)
                ws_send({"rules_update": True, "profile_key": profile_key}, role="panel", profile_key=profile_key)
                ws_send({"rules_update": True, "profile_key": profile_key}, role="obs", profile_key=profile_key)
                await websocket.send(json.dumps({"type": "wheel_settings_saved", "message": "Настройки колеса сохранены"}))
                continue

            # ---------- RULES: DELETE RULE ----------
            if msg_type == "delete_rule":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("id")

                rules = load_rules(profile_key)
                rules["rules"] = [r for r in rules["rules"] if r["id"] != rule_id]
                save_rules(profile_key, rules)

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="panel",
                    profile_key=profile_key
                )

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="obs",
                    profile_key=profile_key
                )

                continue


            # ---------- RULES: ADD SEGMENT ----------
            if msg_type == "add_segment":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("rule_id")

                rules = load_rules(profile_key)

                for r in rules["rules"]:
                    if r["id"] == rule_id:
                        segment_type = data.get("seg_type")
                        emoji = "🔁" if segment_type == "retry" else str(data.get("emoji") or "🎯").strip()[:16]
                        seg = {
                            "name": "もう一回" if segment_type == "retry" else data.get("name"),
                            "emoji": emoji or "🎯",
                            "chance": 0,
                            "type": segment_type,
                            "strength": int(data.get("strength", 0)),
                            "duration": int(data.get("duration", 0)),
                            "action": data.get("action") or ""
                        }
                        r.setdefault("segments", []).append(seg)

                save_rules(profile_key, rules)
                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="panel",
                    profile_key=profile_key
                )

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="obs",
                    profile_key=profile_key
                )                
                continue


            # ---------- RULES: EDIT SEGMENT ----------
            if msg_type == "edit_segment":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("rule_id")

                try:
                    seg_index = int(data.get("seg_index", -1))
                except (TypeError, ValueError):
                    seg_index = -1

                if not profile_key or not get_profile_by_key(profile_key):
                    print("⚠ edit_segment: unknown profile")
                    continue

                rules_data = load_rules(profile_key)
                updated = False

                for rule in rules_data.get("rules", []):
                    if rule.get("id") != rule_id or rule.get("type") != "wheel":
                        continue

                    segments = rule.get("segments") or []
                    if seg_index < 0 or seg_index >= len(segments):
                        break

                    segment = segments[seg_index]
                    segment_type = segment.get("type")

                    # Разрешаем изменять только название и поля текущего типа.
                    # chance и type сохраняются из существующего объекта без изменений.
                    name = data.get("name")
                    if isinstance(name, str) and name.strip():
                        segment["name"] = name.strip()[:120]

                    if segment_type == "retry":
                        segment["name"] = "もう一回"
                        segment["emoji"] = "🔁"
                    else:
                        emoji = data.get("emoji")
                        if isinstance(emoji, str):
                            segment["emoji"] = emoji.strip()[:16] or "🎯"

                    if segment_type == "vibration":
                        try:
                            strength = int(data.get("strength", segment.get("strength", 0)))
                            duration = int(data.get("duration", segment.get("duration", 0)))
                        except (TypeError, ValueError):
                            print("⚠ edit_segment: invalid vibration values")
                            break

                        if not (1 <= strength <= 20 and 1 <= duration <= 3600):
                            print("⚠ edit_segment: vibration values out of range")
                            break

                        segment["strength"] = strength
                        segment["duration"] = duration

                    elif segment_type == "action":
                        action = data.get("action")
                        if isinstance(action, str) and action.strip():
                            segment["action"] = action.strip()[:240]
                        else:
                            print("⚠ edit_segment: action description is empty")
                            break

                    elif segment_type == "retry":
                        # У сегмента «Повтор» можно менять только название.
                        pass

                    else:
                        print(f"⚠ edit_segment: unsupported segment type {segment_type!r}")
                        break

                    updated = True
                    break

                if not updated:
                    ws_send({
                        "type": "rules_error",
                        "message": "Не удалось сохранить сегмент. Проверь заполнение полей."
                    }, role="panel", profile_key=profile_key)
                    continue

                save_rules(profile_key, rules_data)

                ws_send({
                    "rules_update": True,
                    "profile_key": profile_key
                }, role="panel", profile_key=profile_key)

                ws_send({
                    "rules_update": True,
                    "profile_key": profile_key
                }, role="obs", profile_key=profile_key)
                continue


            # ---------- RULES: DELETE SEGMENT ----------
            if msg_type == "delete_segment":
                from services.rules_service import load_rules, save_rules

                profile_key = data.get("profile_key")
                rule_id = data.get("rule_id")
                seg_index = int(data.get("seg_index", -1))

                rules = load_rules(profile_key)

                for r in rules["rules"]:
                    if r["id"] == rule_id:
                        if 0 <= seg_index < len(r.get("segments", [])):
                            r["segments"].pop(seg_index)

                save_rules(profile_key, rules)
                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="panel",
                    profile_key=profile_key
                )

                ws_send(
                    {
                        "rules_update": True,
                        "profile_key": profile_key
                    },
                    role="obs",
                    profile_key=profile_key
                )                
                continue


            # Если тип неизвестен
            print("⚠ Unknown WS message type:", msg_type)

    except websockets.exceptions.ConnectionClosed as exc:
        # Клиент мог закрыть приложение/сеть без close frame.
        # Не превращаем ожидаемый обрыв соединения в traceback от handler.
        remote = getattr(websocket, "remote_address", None)
        print(
            f"ℹ WS client disconnected: remote={remote!r}, "
            f"code={getattr(exc, 'code', None)}, "
            f"reason={getattr(exc, 'reason', '')!r}, "
            f"clean={not isinstance(exc, websockets.exceptions.ConnectionClosedError)}"
        )
    finally:
        # Удаляем сокет при отключении
        CONNECTED_SOCKETS.discard(websocket)
        CLIENT_TYPES.pop(websocket, None)
        CLIENT_PROFILES.pop(websocket, None)
        CLIENT_EXTENSION_USERS.pop(websocket, None)
        CLIENT_EXTENSION_MODES.pop(websocket, None)


async def handle_donation_event(websocket, data):
    """Логирует ошибки маршрутизации события доната и сохраняет исходное поведение."""
    try:
        return await _handle_donation_event_impl(websocket, data)
    except Exception as exc:
        try:
            from services.logs_service import add_error_log
            import traceback
            user = data.get("user")
            amount = data.get("amount")
            # Не записываем имя зрителя и текст сообщения, чтобы не собирать лишние данные.
            add_error_log(
                "ERROR",
                "component=websocket event=handle_donation_event "
                f"profile_user={user!r} amount={amount!r} "
                f"exception={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            )
        except Exception:
            pass
        raise


# ---------------- ЗАПУСК WS ----------------

async def ws_server():
    global WS_EVENT_LOOP
    WS_EVENT_LOOP = asyncio.get_running_loop()

    from services.database import get_connection

    def get_all_profile_keys():
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT profile_key FROM profiles")
        rows = cur.fetchall()
        conn.close()
        return [r["profile_key"] for r in rows]

    # 👉 ВОТ ЭТА СТРОКА БЫЛА ОТСУТСТВУЮЩЕЙ
    profile_keys = get_all_profile_keys()

    print("🔥 WS SERVER PROFILE KEYS:", profile_keys)

    # Инициализация очередей и STOP событий
    init_vibration_queues(profile_keys)

    # Запуск фоновых задач
    asyncio.create_task(redis_listener())

    for key in profile_keys:
        print("🚀 STARTING WORKER FOR", key)
        WORKER_TASKS[key] = asyncio.create_task(vibration_worker(key))

    server = await websockets.serve(ws_handler, "127.0.0.1", 8765)
    await server.wait_closed()


def run_websocket_server():
    asyncio.run(ws_server())


if __name__ == "__main__":
    run_websocket_server()
