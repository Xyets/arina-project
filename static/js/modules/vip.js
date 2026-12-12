// static/js/modules/vip.js

export let VIP_SORT = "total";
export let VIP_DELETE_ID = null;

/* ------------------------------------------------------------
   ИНИЦИАЛИЗАЦИЯ СТРАНИЦЫ VIP (вызывается после загрузки контента)
------------------------------------------------------------ */
export function initVipPage() {
    if (!document.querySelector(".vip-grid")) return;

    // WebSocket-модуль вызывает эту функцию при событиях vip_update.
    // Делаем её доступной глобально только после загрузки VIP-страницы.
    window.loadVipList = loadVipList;

    initVipSortButtons();
    initVipSearch();
    initVipModals();

    loadVipList();
}

/* ------------------------------------------------------------
   ЗАГРУЗКА СПИСКА VIP
------------------------------------------------------------ */
export async function loadVipList() {
    const grid = document.getElementById("vipGrid");
    if (!grid) return;

    try {
        const res = await fetch("/vip_data");
        const data = await res.json();

        const query = document.getElementById("vipSearchInput")?.value
            ?.trim()
            .toLowerCase() || "";

        let list = Object.entries(data.members || {});

        // При автоматическом обновлении сохраняем текущий поисковый фильтр.
        if (query) {
            list = list.filter(([id, info]) => {
                const searchable = (
                    id + " " + (info.name || "") + " " + (info.notes || "")
                ).toLowerCase();
                return searchable.includes(query);
            });
        }

        // Обновляем только изменившиеся данные существующих карточек.
        // Это сохраняет DOM-элементы, фокус в полях и убирает мигание всей сетки.
        const existingCards = new Map(
            Array.from(grid.children).map(card => [card.id.replace(/^vip_/, ""), card])
        );
        const visibleIds = new Set(list.map(([id]) => String(id)));

        // Удаляем только карточки, которые больше не подходят под фильтр.
        existingCards.forEach((card, id) => {
            if (!visibleIds.has(id)) card.remove();
        });

        list.forEach(([userId, info]) => {
            const id = String(userId);
            const card = document.getElementById("vip_" + id);

            if (!card) {
                // Новую карточку создаём отдельно, не перерисовывая остальные.
                renderVipCards([[userId, info]], false);
                return;
            }

            card.classList.toggle("blocked", !!info.blocked);

            const rawDate = info.last_login || "";
            const d = rawDate ? new Date(rawDate.replace(" ", "T")) : null;
            const formattedDate =
                d && !isNaN(d.getTime())
                    ? d.toLocaleString("ru-RU", {
                          day: "numeric",
                          month: "long",
                          hour: "2-digit",
                          minute: "2-digit"
                      })
                    : rawDate;

            const meta = card.querySelector(".meta");
            if (meta) {
                meta.innerHTML = `
                    💗 ${info.total} | 📅 ${info.login_count} входов<br>
                    🕒 Последний визит:
                    <span class="date" data-last-login="${rawDate}">${formattedDate}</span><br>
                    🆔 ID: <code>${userId}</code>
                `;
            }
        });

        sortVipList(VIP_SORT);
    } catch (e) {
        console.error("VIP load error", e);
    }
}

/* ------------------------------------------------------------
   РЕНДЕР КАРТОЧЕК
------------------------------------------------------------ */
export function renderVipCards(list, clearGrid = true) {
    const grid = document.getElementById("vipGrid");
    if (!grid) return;

    if (clearGrid) grid.innerHTML = "";

    list.forEach(([user_id, info]) => {
        const rawDate = info.last_login || "";
        const d = rawDate ? new Date(rawDate.replace(" ", "T")) : null;

        const formattedDate =
            d && !isNaN(d.getTime())
                ? d.toLocaleString("ru-RU", {
                      day: "numeric",
                      month: "long",
                      hour: "2-digit",
                      minute: "2-digit"
                  })
                : rawDate;

        const card = document.createElement("div");
        card.className = "vip-card" + (info.blocked ? " blocked" : "");
        card.id = "vip_" + user_id;

        card.innerHTML = `
            <form class="vip-form" data-id="${user_id}">
                <input type="hidden" name="user_id" value="${user_id}">
                <input type="hidden" name="sort" value="${VIP_SORT}">
                <input type="hidden" name="q" value="${document.getElementById('vipSearchInput')?.value || ''}">

                <input type="text" name="name" value="${info.name}" placeholder="Имя">
                <input type="text" name="notes" value="${info.notes || ""}" placeholder="Заметки">

                <div class="meta">
                    💗 ${info.total} | 📅 ${info.login_count} входов<br>
                    🕒 Последний визит:
                    <span class="date" data-last-login="${rawDate}">${formattedDate}</span><br>
                    🆔 ID: <code>${user_id}</code>
                </div>

                <div class="actions">
                    <button type="submit" class="vip-icon-btn">💾</button>
                    <button type="button" class="vip-icon-btn vip-icon-delete vip-delete-btn" data-id="${user_id}">🗑️</button>
                </div>
            </form>
        `;

        grid.appendChild(card);

        attachVipFormHandlers(card.querySelector(".vip-form"));
        attachVipDeleteHandler(card.querySelector(".vip-delete-btn"));
    });
}

/* ------------------------------------------------------------
   ОБРАБОТЧИКИ ФОРМ VIP
------------------------------------------------------------ */
function attachVipFormHandlers(form) {
    if (!form) return;

    const userId = form.dataset.id;

    form.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            e.preventDefault();
            form.requestSubmit();
        }
    });

    form.addEventListener("submit", async (e) => {
        e.preventDefault();

        const formData = new FormData(form);

        try {
            const res = await fetch("/vip", {
                method: "POST",
                body: formData
            });

            if (res.ok) {
                await refreshVipCard(userId);
                sortVipList(VIP_SORT);
                window.showToast?.("Сохранено");
            } else {
                window.showToast?.("Ошибка сохранения");
            }
        } catch {
            window.showToast?.("Ошибка сохранения");
        }
    });
}

/* ------------------------------------------------------------
   ОБНОВЛЕНИЕ ОДНОЙ КАРТОЧКИ
------------------------------------------------------------ */
export async function refreshVipCard(userId) {
    const grid = document.getElementById("vipGrid");
    if (!grid) return;

    try {
        const res = await fetch("/vip_data");
        const data = await res.json();
        const info = data.members?.[userId];
        if (!info) return;

        const rawDate = info.last_login || "";
        const d = rawDate ? new Date(rawDate.replace(" ", "T")) : null;

        const formattedDate =
            d && !isNaN(d.getTime())
                ? d.toLocaleString("ru-RU", {
                      day: "numeric",
                      month: "long",
                      hour: "2-digit",
                      minute: "2-digit"
                  })
                : rawDate;

        const oldCard = document.getElementById("vip_" + userId);
        const newCard = document.createElement("div");
        newCard.className = "vip-card" + (info.blocked ? " blocked" : "");
        newCard.id = "vip_" + userId;

        newCard.innerHTML = `
            <form class="vip-form" data-id="${userId}">
                <input type="hidden" name="user_id" value="${userId}">
                <input type="hidden" name="sort" value="${VIP_SORT}">
                <input type="hidden" name="q" value="${document.getElementById('vipSearchInput')?.value || ''}">

                <input type="text" name="name" value="${info.name}" placeholder="Имя">
                <input type="text" name="notes" value="${info.notes || ""}" placeholder="Заметки">

                <div class="meta">
                    💗 ${info.total} | 📅 ${info.login_count} входов<br>
                    🕒 Последний визит:
                    <span class="date" data-last-login="${rawDate}">${formattedDate}</span><br>
                    🆔 ID: <code>${userId}</code>
                </div>

                <div class="actions">
                    <button type="submit" class="vip-icon-btn">💾</button>
                    <button type="button" class="vip-icon-btn vip-icon-delete vip-delete-btn" data-id="${userId}">🗑️</button>
                </div>
            </form>
        `;

        if (oldCard) {
            oldCard.replaceWith(newCard);
        } else {
            grid.appendChild(newCard);
        }

        attachVipFormHandlers(newCard.querySelector(".vip-form"));
        attachVipDeleteHandler(newCard.querySelector(".vip-delete-btn"));
    } catch (e) {
        console.error("VIP refresh error", e);
    }
}

/* ------------------------------------------------------------
   СОРТИРОВКА
------------------------------------------------------------ */
export function initVipSortButtons() {
    document.querySelectorAll(".vip-sort-btn").forEach(btn => {
        btn.onclick = () => {
            VIP_SORT = btn.dataset.sort;
            sortVipList(VIP_SORT);
        };
    });
}

export function sortVipList(sortBy) {
    const grid = document.getElementById("vipGrid");
    if (!grid) return;

    const cards = Array.from(grid.children);

    cards.sort((a, b) => {
        const dateA = new Date(a.querySelector(".date")?.dataset.lastLogin?.replace(" ", "T") || 0);
        const dateB = new Date(b.querySelector(".date")?.dataset.lastLogin?.replace(" ", "T") || 0);

        const metaA = a.querySelector(".meta").textContent;
        const metaB = b.querySelector(".meta").textContent;

        const visitsA = parseInt((metaA.match(/📅\s*(\d+)\s*вход/) || [])[1]);
        const visitsB = parseInt((metaB.match(/📅\s*(\d+)\s*вход/) || [])[1]);

        const totalA = parseFloat((metaA.match(/💗\s*([\d\.]+)/) || [])[1]);
        const totalB = parseFloat((metaB.match(/💗\s*([\d\.]+)/) || [])[1]);

        if (sortBy === "last_login") return dateB - dateA;
        if (sortBy === "login_count") return (visitsB || 0) - (visitsA || 0);
        if (sortBy === "total") return (totalB || 0) - (totalA || 0);

        return 0;
    });

    // Перемещаем только те карточки, которые действительно стоят не на месте.
    // Не очищаем сетку целиком — так браузер не мигает при каждом обновлении.
    cards.forEach((card, index) => {
        const currentAtIndex = grid.children[index];
        if (currentAtIndex !== card) {
            grid.insertBefore(card, currentAtIndex || null);
        }
    });
}

/* ------------------------------------------------------------
   ПОИСК
------------------------------------------------------------ */
export function initVipSearch() {
    const input = document.getElementById("vipSearchInput");
    const btn = document.getElementById("vipSearchBtn");

    if (!input || !btn) return;

    btn.onclick = doVipSearch;
    input.oninput = () => {
        if (input.value.trim() === "") loadVipList();
    };
}

export async function doVipSearch() {
    const input = document.getElementById("vipSearchInput");
    const grid = document.getElementById("vipGrid");
    if (!input || !grid) return;

    const q = input.value.trim().toLowerCase();
    if (!q) return loadVipList();

    const res = await fetch("/vip_data");
    const data = await res.json();

    const filtered = Object.entries(data.members || {}).filter(([id, info]) => {
        const text = (id + " " + info.name + " " + (info.notes || "")).toLowerCase();
        return text.includes(q);
    });

    renderVipCards(filtered);
    sortVipList(VIP_SORT);
}

/* ------------------------------------------------------------
   МОДАЛКА УДАЛЕНИЯ
------------------------------------------------------------ */
export function initVipModals() {
    const yesBtn = document.getElementById("vipDeleteYes");
    if (!yesBtn) return;

    yesBtn.onclick = () => {
        if (!VIP_DELETE_ID) return;
        deleteVipMember(VIP_DELETE_ID);
        closeVipDeleteModal();
    };
}

export function initVipDeleteButtons() {
    document.querySelectorAll(".vip-delete-btn").forEach(btn => {
        attachVipDeleteHandler(btn);
    });
}

function attachVipDeleteHandler(btn) {
    if (!btn) return;

    btn.onclick = () => {
        VIP_DELETE_ID = btn.dataset.id;
        openVipDeleteModal();
    };
}

export function openVipDeleteModal() {
    const modal = document.getElementById("vipDeleteModal");
    if (!modal) return;
    modal.classList.add("show");
}

export function closeVipDeleteModal() {
    const modal = document.getElementById("vipDeleteModal");
    if (!modal) return;
    modal.classList.remove("show");
    VIP_DELETE_ID = null;
}

/* ------------------------------------------------------------
   УДАЛЕНИЕ VIP
------------------------------------------------------------ */
export async function deleteVipMember(userId) {
    try {
        const res = await fetch("/remove_member", {
            method: "POST",
            headers: { "Content-Type": "application/x-www-form-urlencoded" },
            body: "user_id=" + encodeURIComponent(userId)
        });

        const data = await res.json();

        if (data.status === "ok") {
            document.getElementById("vip_" + userId)?.remove();
            sortVipList(VIP_SORT);
            window.showToast?.("Удалено");
        } else {
            window.showToast?.("Ошибка удаления");
        }
    } catch {
        window.showToast?.("Ошибка удаления");
    }
}
