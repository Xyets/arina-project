// websocket.js — модуль WebSocket для FlowTip
import { showMemberCard, hideMemberCard, updateMemberCardTips } from "./member_card.js";
import { updateGoalCircle } from "./goal.js";
import {
    createDeleteRule,
    createDeleteSegment
} from "./rules.js";

export let socket = null;
let wsReconnectAttempts = 0;
const WS_MAX_RECONNECT = 10;
let wsInitialized = false;

export let vibrationQueue = [];

/* ============================================================
   🚀 Инициализация WebSocket (один раз)
============================================================ */
export function initWebSocket(CURRENT_USER, CURRENT_MODE, CURRENT_PROFILE, reloadInnerContent, showToast) {
    if (wsInitialized) return;
    wsInitialized = true;

    window.CURRENT_USER = CURRENT_USER;
    window.CURRENT_MODE = CURRENT_MODE;
    window.CURRENT_PROFILE = CURRENT_PROFILE;

    function connectWS() {
        if (socket && socket.readyState === WebSocket.OPEN) return;

        const wsUrl = `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;
        socket = new WebSocket(wsUrl);

        socket.onopen = () => {
            wsReconnectAttempts = 0;

            const profile_key = window.CURRENT_PROFILE || `${window.CURRENT_USER}_${window.CURRENT_MODE}`;

            socket.send(JSON.stringify({
                type: "hello",
                role: "panel",
                profile_key
            }));

            if (socket._pingInterval) clearInterval(socket._pingInterval);
            socket._pingInterval = setInterval(() => {
                if (socket.readyState === WebSocket.OPEN) {
                    socket.send(JSON.stringify({ type: "ping" }));
                }
            }, 30000);
        };

        // Глобальные функции удаления правил/сегментов
        window.deleteRule = createDeleteRule(
            socket,
            window.CURRENT_PROFILE,
            showToast
        );

        window.deleteSegment = createDeleteSegment(
            socket,
            window.CURRENT_PROFILE,
            showToast
        );
        socket.onclose = () => {
            if (socket._pingInterval) clearInterval(socket._pingInterval);

            if (wsReconnectAttempts < WS_MAX_RECONNECT) {
                wsReconnectAttempts++;
                setTimeout(connectWS, 2000);
            }
        };

        socket.onmessage = (event) => {
            let data;
            try { data = JSON.parse(event.data); }
            catch { return; }

            handleWSMessage(data, reloadInnerContent, showToast);
        };
    }

    connectWS();
}

/* ============================================================
   📩 Обработка сообщений WebSocket
============================================================ */
function handleWSMessage(data, reloadInnerContent, showToast) {

    // 🔴 LOGOUT / выход мембера
    if (data.event === "logout" || data.type === "member_exit") {
        hideMemberCard();
        return;
    }

    // 👤 VIP entry (старый формат)
    if (data.entry) {
        if (window.CURRENT_MODE === "private") {
            showMemberCard({
                user_id: data.entry.user_id,
                username: data.entry.name,
                note: data.entry.notes || "—",
                last_seen: data.entry.last_login || "",
                tips: data.entry.total_tips || 0,
                visits: data.entry.visits || 0
            });
        }
        return;
    }

    // 👤 login fallback
    if (data.event === "login") {
        if (window.CURRENT_MODE === "private") {
            showMemberCard({
                username: data.name || data.user,
                note: data.note || "—",
                last_seen: new Date().toLocaleString(),
                tips: data.tips || 0
            });
        }
        return;
    }

    // 👤 новый формат входа
    if (data.type === "member_enter") {
        if (window.CURRENT_MODE === "private") {
            showMemberCard({
                username: data.username,
                note: data.note,
                last_seen: data.last_seen,
                tips: data.tips,
                visits: data.visits
            });
        }
        return;
    }

    // 💗 Обновление суммы во всплывающей карточке без её перерисовки
    if (data.member_card_update) {
        updateMemberCardTips(data.member_card_update);
        return;
    }

    // 🔄 Логи
    if (data.type === "refresh_logs") {
        window.loadLogs?.();
        return;
    }

    if (data.status === "hello_ok") {
        return;
    }

    // 🔔 Вибрация
    if (data.vibration) {
        startVibrationTimer(data.vibration.duration, data.vibration.strength);
        return;
    }

    // 🔁 Очередь вибраций
    if (data.queue_update) {
        vibrationQueue.length = 0;
        (data.queue || []).forEach(v => {
            vibrationQueue.push({ strength: v[0], duration: v[1] });
        });
        updateQueueUI();
        return;
    }

    // 🎯 Обновление цели
    if (data.goal_update) {
        updateGoalCircle(data.goal, window.CURRENT_MODE);
        return;
    }

    // ⚙️ Обновление правил
    if (data.rules_update) {
        reloadInnerContent();
        return;
    }

    // 👑 Обновление VIP
    if (data.vip_update) {
        window.loadVipList?.();
        return;
    }
}

/* ============================================================
   🔁 Очередь вибраций
============================================================ */
export function updateQueueUI() {
    const box = document.getElementById("queuebox");
    if (!box) return;

    if (vibrationQueue.length === 0) {
        box.innerHTML = `<div class="empty">Очередь пуста</div>`;
        return;
    }

    box.innerHTML = vibrationQueue
        .map((v, i) => `
            <div class="queue-item">
                <strong>#${i + 1}</strong> • сила ${v.strength}, ${v.duration}s
            </div>
        `)
        .join("");
}

/* ============================================================
   💖 Таймер вибрации
============================================================ */
export function startVibrationTimer(duration, strength) {
    if (window._vibrationTimerActive) return;
    window._vibrationTimerActive = true;

    const container = document.getElementById("vibrationOverlay");
    if (!container) return;

    const box = document.createElement("div");
    box.className = "vibration-timer";

    box.innerHTML = `
        <div class="vibration-title">💖 Вибрация • Сила ${strength}</div>
        <div class="vibration-time">Осталось: <span class="time">${Math.ceil(duration)}</span> сек</div>
        <div class="vibration-progress"><div class="vibration-progress-fill"></div></div>
        <button class="vibration-stop-btn">Остановить</button>
    `;

    container.appendChild(box);

    let remaining = duration;
    const timeSpan = box.querySelector(".time");
    const progressFill = box.querySelector(".vibration-progress-fill");

    const interval = setInterval(() => {
        remaining -= 1;

        if (remaining <= 0) {
            clearInterval(interval);
            box.remove();
            window._vibrationTimerActive = false;
        } else {
            timeSpan.textContent = Math.ceil(remaining);
            progressFill.style.width = `${(remaining / duration) * 100}%`;
        }
    }, 1000);

    box.querySelector(".vibration-stop-btn").onclick = () => {
        sendStop();
        clearInterval(interval);
        box.remove();
        window._vibrationTimerActive = false;
    };
}

/* ============================================================
   ⛔ Остановка вибрации
============================================================ */
export function sendStop() {
    const profile_key = window.CURRENT_PROFILE || `${window.CURRENT_USER}_${window.CURRENT_MODE}`;

    socket.send(JSON.stringify({
        type: "stop",
        user: window.CURRENT_USER,
        profile_key
    }));
}
