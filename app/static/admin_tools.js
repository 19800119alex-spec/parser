/* Панель администратора: вкладки «Правки», «Проблемы разбора», «История», «Экспорт xlsx» и форма исправления занятия.
   Правки хранятся в SQLite поверх снимка xlsx (оригинал на NAS не меняется); «Экспорт xlsx» записывает их в копию файла
   и проверяет копию повторным разбором. Использует глобальные esc(), showToast(), loadReport() из admin.js. */
"use strict";
(() => {
  const api = async (url, opts) => {
    const r = await fetch(url, opts);
    if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(e.detail || `Ошибка сервера (${r.status})`); }
    return r.json();
  };
  const jpost = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const hm = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
  const fail = (e) => showToast(e.message || String(e));
  const CONFLICT_IDS = ["statRow", "sourceStatus", "loader", "report"];
  const TABS = [["conflicts", "Конфликты"], ["edits", "Правки и поиск"], ["directory", "Справочники"], ["issues", "Проблемы разбора"],
                ["history", "История"], ["export", "Экспорт xlsx"]];
  let tab = "conflicts", META = null, SCH = [];

  /* ---------- каркас: вкладки + панель ---------- */
  const main = document.querySelector("main.wrap");
  const filters = main.querySelector(".admin-controls");
  const nav = document.createElement("nav"); nav.className = "admin-tabs";
  nav.innerHTML = TABS.map(([k, t]) => `<button type="button" data-tab="${k}">${t}</button>`).join("");
  main.insertBefore(nav, filters);
  const panel = document.createElement("section"); panel.id = "adminPanel"; panel.hidden = true;
  main.insertBefore(panel, document.getElementById("report").nextSibling);

  function setTab(t) {
    tab = t;
    nav.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
    const c = t === "conflicts";
    filters.hidden = !c; CONFLICT_IDS.forEach((id) => { const el = document.getElementById(id); if (el && !c) el.hidden = true; });
    if (c) { document.getElementById("statRow").hidden = false; document.getElementById("report").hidden = false; }
    panel.hidden = c;
    if (!c) ({ edits: renderEdits, directory: renderDirectory, issues: renderIssues, history: renderHistory, export: renderExport })[t]().catch(fail);
  }
  nav.addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setTab(b.dataset.tab); });

  const refreshAll = () => { if (typeof loadReport === "function") loadReport(); if (tab !== "conflicts") setTab(tab); };

  /* ---------- модальная форма правки ---------- */
  const modal = document.createElement("div"); modal.className = "modal-back"; modal.hidden = true;
  modal.innerHTML = `<div class="modal card" role="dialog" aria-modal="true">
    <h3>Исправление занятия</h3><div id="mMeta" class="hint"></div>
    <div class="hint" style="margin-top:8px"><b>В xlsx:</b> <span id="mCells"></span></div><pre id="mRaw"></pre>
    <label>Дисциплина<input id="mSubject" type="text"></label>
    <label>Преподаватели (по одному в строке: «Фамилия И.О.»)<textarea id="mTeachers" rows="2"></textarea></label>
    <label>Аудитории (через запятую)<input id="mRooms" type="text" placeholder="216, 318"></label>
    <div class="row2"><label>Начало<input id="mStart" type="time"></label><label>Конец<input id="mEnd" type="time"></label></div>
    <label class="check"><input id="mCancelled" type="checkbox"> Занятие отменено</label>
    <label class="check"><input id="mDeleted" type="checkbox"> Убрать занятие из расписания</label>
    <label>Комментарий<input id="mNote" type="text" placeholder="что и почему исправлено"></label>
    <div id="mBase" class="hint"></div>
    <div id="mErr" class="banner banner-error" hidden></div>
    <div class="modal-actions"><button id="mSave" class="btn" type="button">Сохранить</button>
      <button id="mRevert" class="btn btn-ghost" type="button">Вернуть как в xlsx</button>
      <button id="mClose" class="btn btn-ghost" type="button">Закрыть</button></div></div>`;
  document.body.appendChild(modal);
  const $m = (id) => modal.querySelector("#" + id);
  let cur = null;

  async function openEditor(id) {
    const res = await api(`/api/admin/lessons?id=${encodeURIComponent(id)}&inactive=1`);
    cur = res.lessons[0];
    if (!cur) throw new Error("Занятие не найдено — обновите список (файл мог измениться)");
    $m("mMeta").textContent = `${cur.weekday}, ${cur.date} · ${cur.source_short} · ${cur.groups.join(", ")}`;
    $m("mCells").textContent = cur.cells; $m("mRaw").textContent = cur.raw || "";
    $m("mSubject").value = cur.subject; $m("mTeachers").value = cur.teachers.join("\n");
    $m("mRooms").value = cur.rooms.map((r) => r.replace(/^ауд\.\s*/i, "")).join(", ");
    $m("mStart").value = hm(cur.start_min); $m("mEnd").value = hm(cur.end_min);
    $m("mCancelled").checked = !!cur.cancelled; $m("mDeleted").checked = !!cur.deleted; $m("mNote").value = "";
    const b = cur.base;
    $m("mBase").textContent = cur.edited && b
      ? `Исправлено (${cur.edit_fields.join(", ")}). В xlsx было: ${b.subject} · ${b.teachers.join(", ") || "—"} · ${b.rooms.join(", ") || "—"} · ${hm(b.start_min)}–${hm(b.end_min)}${b.cancelled ? " · отменено" : ""}` : "";
    $m("mRevert").hidden = !cur.edited; $m("mErr").hidden = true; modal.hidden = false;
  }
  const closeEditor = () => { modal.hidden = true; cur = null; };
  $m("mClose").onclick = closeEditor;
  modal.addEventListener("click", (e) => { if (e.target === modal) closeEditor(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !modal.hidden) closeEditor(); });

  $m("mSave").onclick = async () => {
    try {
      const r = await jpost("/api/admin/overrides", {
        lesson_id: cur.id, subject: $m("mSubject").value, teachers: $m("mTeachers").value.split("\n"),
        rooms: $m("mRooms").value, start: $m("mStart").value, end: $m("mEnd").value,
        cancelled: $m("mCancelled").checked, deleted: $m("mDeleted").checked, note: $m("mNote").value });
      closeEditor();
      showToast(r.status === "reverted" ? "Правка снята: занятие как в xlsx"
        : r.conflicts_now.length ? `Сохранено. Пересечений у занятия осталось: ${r.conflicts_now.length}` : "Сохранено. Пересечений у занятия нет");
      refreshAll();
    } catch (e) { $m("mErr").textContent = e.message; $m("mErr").hidden = false; }
  };
  $m("mRevert").onclick = async () => {
    try { await api(`/api/admin/overrides/${cur.override_id}`, { method: "DELETE" }); closeEditor(); showToast("Правка снята"); refreshAll(); }
    catch (e) { $m("mErr").textContent = e.message; $m("mErr").hidden = false; }
  };
  document.addEventListener("click", (e) => {
    const b = e.target.closest(".edit-lesson"); if (b) openEditor(b.dataset.id).catch(fail);
  });

  /* ---------- вкладка «Правки и поиск» ---------- */
  async function loadMeta() {
    if (!META) META = await api("/api/meta");
    if (!SCH.length) SCH = await api("/api/schedules");
  }
  const lessonRow = (l) => `<tr>
    <td>${esc(l.date.slice(5).split("-").reverse().join("."))}<br><span class="muted">${esc(l.weekday)}</span></td>
    <td>${esc(l.time)}</td>
    <td class="${l.cancelled ? "cancelled" : ""}"><b>${esc(l.subject)}</b>
      ${l.kind !== "lesson" ? `<span class="badge badge-other">${esc(l.kind)}</span>` : ""}
      ${l.edited ? '<span class="badge badge-edited">исправлено</span>' : ""}
      ${!l.active ? `<span class="badge badge-other">не проходит: ${esc(l.inactive_reason || "")}</span>` : ""}</td>
    <td>${esc(l.teachers.join(", ") || "—")}</td><td>${esc(l.rooms.join(", ") || "—")}</td>
    <td>${esc(l.groups.join(", "))}</td><td class="muted">${esc(l.source_short)} · ${esc(l.cells)}</td>
    <td><button type="button" class="btn-mini edit-lesson" data-id="${esc(l.id)}">Исправить</button></td></tr>`;

  async function renderEdits() {
    await loadMeta();
    const ovs = await api("/api/admin/overrides");
    const ovHtml = ovs.total ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Занятие</th><th>Что исправлено</th><th>Состояние</th><th></th></tr></thead><tbody>${
      ovs.overrides.map((o) => {
        const f = o.fields, bits = [];
        if (f.subject) bits.push(`название: ${esc(f.subject)}`); if (f.teachers) bits.push(`преподаватели: ${esc(f.teachers.join(", ") || "—")}`);
        if (f.rooms) bits.push(`аудитории: ${esc(f.rooms.join(", ") || "—")}`);
        if (f.start_min != null || f.end_min != null) bits.push("время"); if (f.cancelled != null) bits.push(f.cancelled ? "отменено" : "отмена снята");
        if (f.deleted) bits.push("убрано");
        const l = o.lesson;
        return `<tr><td>${l ? `<b>${esc(l.subject)}</b><br><span class="muted">${esc(l.date)} · ${esc(l.time)} · ${esc(l.groups.join(", "))}</span>` : `<span class="muted">${esc(o.source_title)}</span>`}</td>
          <td>${bits.join("; ")}${o.note ? `<br><span class="muted">${esc(o.note)}</span>` : ""}</td>
          <td>${o.status === "applied" ? '<span class="ok-pill">действует</span>' : '<span class="bad-pill" title="Занятие в xlsx изменилось — правка к нему больше не относится">устарела</span>'}</td>
          <td>${l ? `<button class="btn-mini edit-lesson" data-id="${esc(l.id)}">Изменить</button>` : ""}<button class="btn-mini del-ov" data-id="${o.id}">Отменить</button></td></tr>`;
      }).join("")}</tbody></table></div>` : '<p class="muted">Правок пока нет. Найдите занятие ниже или нажмите «Исправить» у занятия в конфликте.</p>';
    panel.innerHTML = `<div class="card panel"><h3>Правки (${ovs.total}${ovs.stale ? `, устаревших: ${ovs.stale}` : ""})</h3>${ovHtml}</div>
      <div class="card panel"><h3>Найти занятие</h3><div class="row">
        <label>Неделя<select id="fWeek"><option value="">все</option>${META.weeks.map((w) => `<option value="${w.id}">${w.number} · ${w.start}</option>`).join("")}</select></label>
        <label>Файл<select id="fSrc"><option value="">все</option>${SCH.map((s) => `<option value="${s.key}">${esc(s.title)}</option>`).join("")}</select></label>
        <label>Поиск<input id="fQ" type="search" placeholder="ФИО, группа, аудитория, дисциплина…"></label>
        <label class="check-label"><input id="fEd" type="checkbox"> только исправленные</label>
        <label class="check-label"><input id="fIn" type="checkbox"> и не проходящие</label></div>
        <div id="lessonList"></div></div>`;
    const run = async () => {
      const q = new URLSearchParams({ week: panel.querySelector("#fWeek").value, source: panel.querySelector("#fSrc").value, q: panel.querySelector("#fQ").value,
        edited: panel.querySelector("#fEd").checked ? 1 : 0, inactive: panel.querySelector("#fIn").checked ? 1 : 0 });
      for (const k of [...q.keys()]) if (!q.get(k)) q.delete(k);
      const r = await api("/api/admin/lessons?" + q);
      panel.querySelector("#lessonList").innerHTML = `<p class="muted">Найдено: ${r.total}${r.total > r.lessons.length ? ` (показаны первые ${r.lessons.length} — уточните поиск)` : ""}</p>
        <div class="tbl-wrap"><table class="tbl"><thead><tr><th>Дата</th><th>Время</th><th>Занятие</th><th>Преподаватель</th><th>Ауд.</th><th>Группы</th><th>Где в файле</th><th></th></tr></thead><tbody>${r.lessons.map(lessonRow).join("")}</tbody></table></div>`;
    };
    let t; ["fWeek", "fSrc", "fEd", "fIn"].forEach((id) => panel.querySelector("#" + id).addEventListener("change", () => run().catch(fail)));
    panel.querySelector("#fQ").addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => run().catch(fail), 300); });
    run().catch(fail);
  }
  panel.addEventListener("click", async (e) => {
    const d = e.target.closest(".del-ov");
    if (d) { try { await api(`/api/admin/overrides/${d.dataset.id}`, { method: "DELETE" }); showToast("Правка отменена"); refreshAll(); } catch (er) { fail(er); } }
  });

  /* ---------- вкладка «Справочники»: преподаватели и аудитории ---------- */
  let DIRKIND = "teacher", DIRQ = "";
  const KIND_RU = { teacher: { many: "Преподаватели", one: "преподавателя", ph: "Фамилия И.О., по одному в строке", ex: "Иванов И.И.", cfg: "directory.auto_add_teachers" },
                    room: { many: "Аудитории", one: "аудиторию", ph: "Номер аудитории, по одному в строке (216, 316б)", ex: "ауд. 216", cfg: "directory.auto_add_rooms" } };
  const plural = (n, a, b, c) => { const m = n % 100, d = n % 10; return m > 10 && m < 20 ? c : d === 1 ? a : d >= 2 && d <= 4 ? b : c; };
  const usageTxt = (n) => (n ? `${n} ${plural(n, "занятие", "занятия", "занятий")}` : "нет занятий");

  async function updateDirBadge() {
    try {
      const d = await api("/api/admin/directory"), b = nav.querySelector('[data-tab="directory"]');
      b.textContent = d.unknown_total ? `Справочники ⚠ ${d.unknown_total}` : "Справочники";
      b.title = d.unknown_total ? "В файлах найдены имена, которых нет в справочнике (автодобавление выключено)" : "";
    } catch (_) { /* не критично */ }
  }

  async function renderDirectory() {
    const D = await api("/api/admin/directory"), K = KIND_RU[DIRKIND], cur = D[DIRKIND];
    const active = cur.entries.filter((e) => e.status === "active"), blocked = cur.entries.filter((e) => e.status === "blocked");
    const q = DIRQ.trim().toLowerCase(), shown = active.filter((e) => !q || e.display.toLowerCase().includes(q));
    const tabBtn = (k) => `<button type="button" data-dk="${k}" class="${k === DIRKIND ? "active" : ""}">${KIND_RU[k].many} <span class="muted">${D[k].entries.filter((e) => e.status === "active").length}${D[k].unknown.length ? ` · ⚠ ${D[k].unknown.length}` : ""}</span></button>`;
    const row = (e) => `<tr><td><b>${esc(e.display)}</b></td><td>${e.origin === "manual" ? '<span class="badge badge-edited">вручную</span>' : '<span class="badge badge-other">из файлов</span>'}</td>
      <td class="${e.usage ? "" : "muted"}">${usageTxt(e.usage)}</td><td><button type="button" class="btn-mini dir-del" data-key="${esc(e.key)}" data-display="${esc(e.display)}" data-usage="${e.usage}">Удалить</button></td></tr>`;
    panel.innerHTML = `<div class="admin-tabs" id="dirTabs">${tabBtn("teacher")}${tabBtn("room")}</div>
      <div class="card panel"><h3>${K.many}</h3>
        <p class="muted">${cur.auto_add
          ? `Новые имена из файлов добавляются сюда <b>автоматически</b>. Отключить: <code>${K.cfg}: false</code> в config.yaml.`
          : `Новые имена из файлов <b>не добавляются</b> (config.yaml → <code>${K.cfg}: false</code>): имя, которого нет в списке, не попадает в расписание и ждёт вашего решения ниже.`}
          «Удалить» убирает имя из занятий, списков и проверки конфликтов — файлы вернуть его не смогут.</p>
        <div class="row"><label style="flex:1;min-width:260px">Добавить ${K.one}<textarea id="dirNew" rows="2" placeholder="${esc(K.ph)}"></textarea></label>
          <button class="btn" id="dirAdd" type="button">Добавить</button></div><div id="dirMsg"></div></div>
      ${cur.unknown.length ? `<div class="card panel dir-unknown"><h3>Найдено в файлах, но нет в справочнике (${cur.unknown.length})</h3>
        <p class="muted">Пока вы не добавите, эти имена в расписание не попадают.</p>
        <div class="row"><button class="btn" id="dirImport" type="button">Добавить все (${cur.unknown.length})</button></div>
        <div class="tbl-wrap"><table class="tbl"><thead><tr><th>Имя</th><th>Встречается</th><th></th></tr></thead><tbody>${cur.unknown.map((u) => `<tr><td><b>${esc(u.display)}</b></td><td>${usageTxt(u.usage)}</td>
          <td><button class="btn-mini dir-ok" data-display="${esc(u.display)}">Добавить</button><button class="btn-mini dir-del" data-key="${esc(u.key)}" data-display="${esc(u.display)}" data-usage="${u.usage}">Игнорировать</button></td></tr>`).join("")}</tbody></table></div></div>` : ""}
      <div class="card panel"><h3>Список (${active.length})</h3>
        <div class="row"><label style="flex:1;min-width:240px">Поиск<input id="dirQ" type="search" value="${esc(DIRQ)}" placeholder="часть имени…"></label></div>
        ${shown.length ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Название</th><th>Откуда</th><th>В расписании</th><th></th></tr></thead><tbody>${shown.map(row).join("")}</tbody></table></div>` : '<p class="muted">Ничего не найдено.</p>'}</div>
      ${blocked.length ? `<details class="card panel"><summary><b>Удалённые (${blocked.length})</b> <span class="muted">— скрыты из расписания, файлы их не вернут</span></summary>
        <div class="tbl-wrap"><table class="tbl"><tbody>${blocked.map((e) => `<tr><td>${esc(e.display)}</td><td class="muted">${e.usage ? "всё ещё в файлах: " + usageTxt(e.usage) : "в файлах не встречается"}</td>
          <td><button class="btn-mini dir-restore" data-key="${esc(e.key)}">Вернуть</button></td></tr>`).join("")}</tbody></table></div></details>` : ""}`;
    panel.querySelectorAll("#dirTabs button").forEach((b) => b.addEventListener("click", () => { DIRKIND = b.dataset.dk; DIRQ = ""; renderDirectory().catch(fail); }));
    panel.querySelector("#dirQ").addEventListener("input", (e) => { DIRQ = e.target.value; const pos = e.target.selectionStart; renderDirectory().then(() => { const i = panel.querySelector("#dirQ"); i.focus(); i.setSelectionRange(pos, pos); }).catch(fail); });
    panel.querySelector("#dirAdd").onclick = async () => {
      const box = panel.querySelector("#dirMsg");
      try {
        const r = await jpost("/api/admin/directory/add", { kind: DIRKIND, names: panel.querySelector("#dirNew").value });
        const parts = [r.added && `добавлено: ${r.added}`, r.restored && `возвращено из удалённых: ${r.restored}`, r.exists && `уже есть: ${r.exists}`].filter(Boolean).join(" · ");
        await renderDirectory();
        const m = panel.querySelector("#dirMsg");
        m.innerHTML = `${parts ? `<p class="ok-pill" style="display:inline-block">${parts}</p>` : ""}${r.errors.length ? `<div class="banner banner-error">Не распознано: ${r.errors.map((e) => `<b>${esc(e.name)}</b> — ${esc(e.error)}`).join("; ")}</div>` : ""}`;
        if (r.errors.length) panel.querySelector("#dirNew").value = r.errors.map((e) => e.name).join("\n");
      } catch (e) { box.innerHTML = `<div class="banner banner-error">${esc(e.message)}</div>`; }
      updateDirBadge();
    };
    const imp = panel.querySelector("#dirImport");
    if (imp) imp.onclick = async () => { try { const r = await jpost("/api/admin/directory/import-unknown", { kind: DIRKIND }); showToast(`Добавлено в справочник: ${r.added}`); await renderDirectory(); updateDirBadge(); } catch (e) { fail(e); } };
  }

  panel.addEventListener("click", async (e) => {
    const t = e.target;
    try {
      let el;
      if ((el = t.closest(".dir-ok"))) {
        await jpost("/api/admin/directory/add", { kind: DIRKIND, names: el.dataset.display }); showToast("Добавлено в справочник"); await renderDirectory(); updateDirBadge();
      } else if ((el = t.closest(".dir-restore"))) {
        await jpost("/api/admin/directory/restore", { kind: DIRKIND, key: el.dataset.key }); showToast("Возвращено в справочник"); await renderDirectory(); updateDirBadge();
      } else if ((el = t.closest(".dir-del"))) {
        const { key, display, usage } = el.dataset;
        dialog({
          title: `Удалить «${esc(display)}»?`, confirm: "Удалить", danger: true,
          html: `<p>Имя будет <b>убрано из занятий, списков и проверки конфликтов</b>. Файлы вернуть его не смогут${+usage ? `, хотя сейчас оно встречается в файлах: <b>${usageTxt(+usage)}</b>` : ""}.</p>
            <p class="muted">Передумаете — найдите его в блоке «Удалённые» и нажмите «Вернуть».</p>`,
          onConfirm: async () => { await jpost("/api/admin/directory/remove", { kind: DIRKIND, key, display }); showToast("Удалено из справочника"); renderDirectory().catch(fail); updateDirBadge(); },
        });
      }
    } catch (er) { fail(er); }
  });

  /* ---------- вкладка «Проблемы разбора» ---------- */
  const CODES = { no_teacher: "нет преподавателя", no_room: "нет аудитории", no_subject: "нет названия", day_date_mismatch: "дата дня не совпадает с неделей",
    week_date_mismatch: "даты недели расходятся", cancel_date_mismatch: "дата отмены ≠ дате занятия", note: "заметка без занятия",
    time_default: "время не указано — принято по умолчанию", sheet_skipped: "лист не распознан", no_header: "нет шапки", no_groups: "нет групп", no_slots: "нет строк пар", no_time: "не определено время", sheet_failed: "лист не разобран" };
  async function renderIssues(sev = "warn,error") {
    const r = await api("/api/admin/issues?severity=" + sev);
    const by = {}; r.issues.forEach((i) => (by[i.source_title] = by[i.source_title] || []).push(i));
    panel.innerHTML = `<div class="card panel"><h3>Проблемы разбора xlsx (${r.total})</h3>
      <div class="row"><label class="check-label"><input type="checkbox" data-sev="error" ${sev.includes("error") ? "checked" : ""}> ошибки</label>
      <label class="check-label"><input type="checkbox" data-sev="warn" ${sev.includes("warn") ? "checked" : ""}> предупреждения</label>
      <label class="check-label"><input type="checkbox" data-sev="info" ${sev.includes("info") ? "checked" : ""}> справочно</label></div>
      <p class="muted">Каждая строка — место в файле, которое парсер не смог разобрать однозначно. Исправьте ячейку в xlsx на NAS (или занятие — вкладка «Правки»).</p>
      ${r.total ? Object.entries(by).map(([t, lst]) => `<h4>${esc(t)}</h4><div class="tbl-wrap"><table class="tbl"><thead><tr><th>Важность</th><th>Где</th><th>Что</th><th>Сообщение</th></tr></thead><tbody>${lst.map((i) => `<tr>
        <td class="sev-${i.severity}">${{ error: "ошибка", warn: "внимание", info: "справка" }[i.severity]}</td><td><b>${esc(i.sheet)}</b>${i.cell ? "!" + esc(i.cell) : ""}</td>
        <td>${esc(CODES[i.code] || i.code)}</td><td>${esc(i.message)}</td></tr>`).join("")}</tbody></table></div>`).join("") : '<p class="ok-pill">Проблем нет</p>'}</div>`;
    panel.querySelectorAll("[data-sev]").forEach((cb) => cb.addEventListener("change", () => {
      const v = [...panel.querySelectorAll("[data-sev]")].filter((x) => x.checked).map((x) => x.dataset.sev).join(",") || "error";
      renderIssues(v).catch(fail); }));
  }

  /* ---------- вкладка «История»: снимки, сравнение, откат, очистка ---------- */
  const fmtDt = (iso) => (iso ? iso.replace("T", " ").slice(0, 16).split(" ").map((x, i) => (i ? x : x.split("-").reverse().join("."))).join(" ") : "—");
  const fmtBytes = (b) => (b >= 1048576 ? `${(b / 1048576).toFixed(1)} МБ` : `${Math.max(1, Math.round(b / 1024))} КБ`);
  const dayShort = (iso) => `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
  const timeRange = (a, b) => `${hm(a)}–${hm(b)}`;
  const FIELD_RU = { subject: "название", teachers: "преподаватели", rooms: "аудитории", cancelled: "отмена", active: "проходит", ltype: "тип" };
  const fmtVal = (k, v) => (Array.isArray(v) ? (v.join(", ") || "—") : typeof v === "boolean" ? (v ? "да" : "нет") : (v == null || v === "" ? "—" : v));
  const SHOW_ROWS = 25;
  let HIST = null;
  const openSrc = new Set();                                   // раскрытые файлы переживают перерисовку

  /* маленький диалог поверх страницы */
  function dialog({ title, html, confirm, danger, onOpen, onConfirm }) {
    const back = document.createElement("div"); back.className = "modal-back";
    back.innerHTML = `<div class="modal card wide" role="dialog" aria-modal="true"><h3>${title}</h3><div class="dlg-body">${html}</div>
      <div id="dlgErr" class="banner banner-error" hidden></div>
      <div class="modal-actions">${confirm ? `<button class="btn ${danger ? "btn-danger" : ""}" id="dlgOk" type="button">${confirm}</button>` : ""}
      <button class="btn btn-ghost" id="dlgNo" type="button">${confirm ? "Отмена" : "Закрыть"}</button></div></div>`;
    document.body.appendChild(back);
    const close = () => { back.remove(); document.removeEventListener("keydown", onKey); };
    const onKey = (e) => { if (e.key === "Escape") close(); };
    document.addEventListener("keydown", onKey);
    back.addEventListener("click", (e) => { if (e.target === back) close(); });
    back.querySelector("#dlgNo").onclick = close;
    const ok = back.querySelector("#dlgOk");
    if (ok) ok.onclick = async () => {
      ok.disabled = true;
      try { await onConfirm(back); close(); } catch (e) { const er = back.querySelector("#dlgErr"); er.textContent = e.message; er.hidden = false; ok.disabled = false; }
    };
    if (onOpen) onOpen(back);
    return back;
  }

  /* результат сравнения двух снимков */
  function diffHtml(d, opts = {}) {
    const byDay = (items, fn) => {
      const g = {}; items.forEach((x) => (g[x.date] = g[x.date] || []).push(x));
      return Object.keys(g).sort().map((day) => `<div class="diff-day"><b>${dayShort(day)}</b> <span class="muted">${esc(g[day][0].weekday || "")}</span>
        <ul>${g[day].map(fn).join("")}</ul></div>`).join("");
    };
    const cut = (arr, n = 150) => arr.slice(0, n);
    const lesson = (l) => `<li>${timeRange(l.start_min, l.end_min)} · <b>${esc(l.subject)}</b> · ${esc(l.groups.join(", "))}
      <span class="muted">${esc(l.teachers.join(", ") || "—")} · ${esc(l.rooms.join(", ") || "—")}</span>${l.cancelled ? ' <span class="badge badge-cancel">отменено</span>' : ""}${l.active ? "" : ' <span class="badge badge-other">не проходит</span>'}</li>`;
    const chg = (c) => {
      const lines = [];
      if (c.changes.start_min || c.changes.end_min) {
        const sa = c.changes.start_min ? c.changes.start_min[0] : c.start_min, ea = c.changes.end_min ? c.changes.end_min[0] : c.end_min;
        lines.push(`время: ${timeRange(sa, ea)} → ${timeRange(c.start_min, c.end_min)}`);
      }
      for (const [k, v] of Object.entries(c.changes)) if (FIELD_RU[k]) lines.push(`${FIELD_RU[k]}: ${esc(fmtVal(k, v[0]))} → <b>${esc(fmtVal(k, v[1]))}</b>`);
      return `<li>${timeRange(c.start_min, c.end_min)} · <b>${esc(c.subject)}</b> · ${esc(c.groups.join(", "))}<div class="chg">${lines.join("<br>")}</div></li>`;
    };
    const cf = d.conflicts, ci = cf.b - cf.a;
    const confChip = `<span class="chip ${ci > 0 ? "chip-bad" : ci < 0 ? "chip-good" : ""}">конфликтов в файле: ${cf.a} → ${cf.b}</span>`;
    const confLine = (c) => `<li><b>${c.kind === "teacher" ? "преподаватель" : "аудитория"} ${esc(c.entity)}</b> · ${dayShort(c.date)} ${esc(c.time)} · <span class="muted">${esc(c.subjects.join(" ⟷ "))}</span></li>`;
    const issLine = (i) => `<li>${esc(i.sheet)}${i.cell ? "!" + esc(i.cell) : ""} · ${esc(i.message)}</li>`;
    const n = d.added.length + d.removed.length + d.changed.length;
    return `<div class="diff-head">Снимок <b>#${d.a.id}</b> (${fmtDt(d.a.created)}) → <b>#${d.b.id}</b> (${fmtDt(d.b.created)})</div>
      <div class="chips">
        <span class="chip chip-add">добавлено ${d.added.length}</span><span class="chip chip-del">удалено ${d.removed.length}</span><span class="chip chip-chg">изменено ${d.changed.length}</span>
        ${confChip}<span class="chip">проблем: +${d.issues.new.length} / −${d.issues.gone.length}</span></div>
      ${n === 0 && !cf.new.length && !cf.gone.length ? '<p class="muted">Различий в расписании нет.</p>' : ""}
      ${cf.new.length ? `<details open><summary class="sec-bad">Появились конфликты (${cf.new.length})</summary><ul>${cf.new.map(confLine).join("")}</ul></details>` : ""}
      ${cf.gone.length ? `<details ${opts.collapseGood ? "" : "open"}><summary class="sec-good">Исчезли конфликты (${cf.gone.length})</summary><ul>${cf.gone.map(confLine).join("")}</ul></details>` : ""}
      ${d.changed.length ? `<details open><summary>Изменено (${d.changed.length})</summary>${byDay(cut(d.changed), chg)}${d.changed.length > 150 ? '<p class="muted">показаны первые 150</p>' : ""}</details>` : ""}
      ${d.added.length ? `<details><summary>Добавлено (${d.added.length})</summary>${byDay(cut(d.added), lesson)}</details>` : ""}
      ${d.removed.length ? `<details><summary>Удалено (${d.removed.length})</summary>${byDay(cut(d.removed), lesson)}</details>` : ""}
      ${d.issues.new.length || d.issues.gone.length ? `<details><summary>Проблемы разбора</summary>
        ${d.issues.new.length ? `<p class="sec-bad">Появились</p><ul>${d.issues.new.map(issLine).join("")}</ul>` : ""}
        ${d.issues.gone.length ? `<p class="sec-good">Исчезли</p><ul>${d.issues.gone.map(issLine).join("")}</ul>` : ""}</details>` : ""}`;
  }

  async function runCompare(a, b, target) {
    target.innerHTML = '<p class="muted">Сравниваем…</p>';
    try { target.innerHTML = diffHtml(await api(`/api/admin/diff?a=${a}&b=${b}`)); }
    catch (e) { target.innerHTML = `<div class="banner banner-error">${esc(e.message)}</div>`; }
  }

  async function renderHistory() {
    await loadMeta();
    HIST = await api("/api/admin/history");
    const { snapshots: snaps, sources, retention: ret } = HIST;
    const bySrc = {}; snaps.forEach((s) => (bySrc[s.source] = bySrc[s.source] || []).push(s));
    const title = (k) => (sources.find((x) => x.key === k) || {}).title || k;
    const banners = sources.filter((x) => x.pinned).map((x) => `<div class="banner banner-warn"><b>${esc(x.title)}:</b> ${esc(x.message)}
      <button class="btn-mini hist-unpin" data-src="${esc(x.key)}">Вернуться к актуальному файлу</button></div>`).join("");
    const headHtml = `<div class="card panel"><h3>История снимков</h3>
      <p class="muted">Каждая версия xlsx, изменившая расписание, фиксируется как снимок (как коммит в git). Снимки можно сравнивать, подписывать, закреплять и
      делать текущими (откат). Файлы на NAS при этом не меняются.</p>
      <div class="chips"><span class="chip">снимков: ${snaps.length}</span><span class="chip">база: ${fmtBytes(HIST.db_bytes)}</span>
        <span class="chip">${ret && ret.auto ? `автоочистка: храним ≥ ${ret.keep_last} последних и всё моложе ${ret.keep_days} дн.` : "автоочистка выключена"}</span>
        <button class="btn-mini" id="histCleanup" type="button">Очистить…</button></div></div>`;
    const cmpCard = `<div class="card panel"><h3>Сравнить два снимка</h3><div class="row">
        <label>Файл<select id="cmpSrc">${Object.keys(bySrc).map((k) => `<option value="${esc(k)}">${esc(title(k))}</option>`).join("")}</select></label>
        <label>Было (A)<select id="cmpA"></select></label><label>Стало (B)<select id="cmpB"></select></label>
        <button class="btn" id="cmpGo" type="button">Сравнить</button></div><div id="cmpOut"></div></div>`;
    const table = (k) => {
      const list = bySrc[k], showAll = openSrc.has(k + ":all"), rows = showAll ? list : list.slice(0, SHOW_ROWS);
      const head = list.find((x) => x.head);
      return `<details class="card panel hist-src" data-src="${esc(k)}" ${openSrc.has(k) || Object.keys(bySrc).length === 1 ? "open" : ""}>
        <summary><b>${esc(title(k))}</b> <span class="muted">· снимков: ${list.length}${head ? ` · текущий #${head.id}` : ""}</span></summary>
        <div class="tbl-wrap"><table class="tbl hist-tbl"><thead><tr><th>#</th><th>Когда</th><th>Занятий</th><th>Изменения к прежнему</th><th>Проблем</th><th>Метка</th><th></th></tr></thead><tbody>
        ${rows.map((r) => `<tr class="${r.head ? "is-head" : ""}">
          <td><b>${r.id}</b>${r.head ? ' <span class="ok-pill">текущий</span>' : ""}${r.rolled_back ? ' <span class="bad-pill" title="Выбран откатом">откат</span>' : ""}</td>
          <td>${fmtDt(r.created)}<br><span class="muted">${esc(r.file_sha)}</span></td><td>${r.n_lessons}</td>
          <td>${r.d_added == null ? '<span class="muted">' + (r.parent_id ? "—" : "первый снимок") + "</span>" :
            `<span class="d-add">+${r.d_added}</span> <span class="d-del">−${r.d_removed}</span> <span class="d-chg">~${r.d_changed}</span>`}</td>
          <td>${r.n_issues}</td>
          <td><button class="pin-btn ${r.pinned ? "on" : ""}" data-id="${r.id}" data-pinned="${r.pinned ? 1 : 0}" title="${r.pinned ? "Закреплён: очистка не удалит" : "Закрепить: очистка не удалит"}">📌</button>
            <span class="lbl" data-id="${r.id}" title="Нажмите, чтобы изменить">${r.label ? esc(r.label) : '<span class="muted">добавить…</span>'}</span></td>
          <td class="nowrap">${r.parent_id ? `<button class="btn-mini hist-cmp" data-a="${r.parent_id}" data-b="${r.id}">Что изменилось</button>` : ""}
            ${r.head ? "" : `<button class="btn-mini hist-cmp" data-a="${r.id}" data-b="${head ? head.id : r.id}">С текущим</button>
            <button class="btn-mini hist-go" data-id="${r.id}">Сделать текущим</button>`}</td></tr>`).join("")}
        </tbody></table></div>
        ${list.length > SHOW_ROWS && !showAll ? `<p><button class="btn-mini hist-all" data-src="${esc(k)}">Показать все (${list.length})</button></p>` : ""}
        <div class="hist-out" data-out="${esc(k)}"></div></details>`;
    };
    panel.innerHTML = banners + headHtml + (snaps.length ? cmpCard + Object.keys(bySrc).map(table).join("") : '<p class="muted">Снимков пока нет.</p>');
    if (!snaps.length) return;

    /* селекторы сравнения */
    const fillCmp = () => {
      const k = panel.querySelector("#cmpSrc").value, list = bySrc[k];
      const opt = (r) => `<option value="${r.id}">#${r.id} · ${fmtDt(r.created)}${r.head ? " · текущий" : ""}${r.label ? " · " + esc(r.label) : ""}</option>`;
      panel.querySelector("#cmpA").innerHTML = list.map(opt).join(""); panel.querySelector("#cmpB").innerHTML = list.map(opt).join("");
      if (list.length > 1) panel.querySelector("#cmpA").value = list[1].id;
    };
    panel.querySelector("#cmpSrc").onchange = fillCmp; fillCmp();
    panel.querySelector("#cmpGo").onclick = () => runCompare(panel.querySelector("#cmpA").value, panel.querySelector("#cmpB").value, panel.querySelector("#cmpOut"));
    panel.querySelector("#histCleanup").onclick = () => openCleanup();
    panel.querySelectorAll(".hist-src").forEach((d) => d.addEventListener("toggle", () => (d.open ? openSrc.add(d.dataset.src) : openSrc.delete(d.dataset.src))));
  }

  /* действия в таблицах истории */
  panel.addEventListener("click", async (e) => {
    const t = e.target;
    try {
      let el;
      if ((el = t.closest(".hist-cmp"))) {
        const out = el.closest(".hist-src").querySelector(".hist-out"); await runCompare(el.dataset.a, el.dataset.b, out); out.scrollIntoView({ block: "nearest", behavior: "smooth" });
      } else if ((el = t.closest(".hist-go"))) {
        openRollback(+el.dataset.id);
      } else if ((el = t.closest(".hist-all"))) {
        openSrc.add(el.dataset.src); openSrc.add(el.dataset.src + ":all"); renderHistory().catch(fail);
      } else if ((el = t.closest(".pin-btn"))) {
        await jpost(`/api/admin/history/${el.dataset.id}/meta`, { pinned: el.dataset.pinned !== "1" }); renderHistory().catch(fail);
      } else if ((el = t.closest(".lbl"))) {
        const cur = el.textContent.trim() === "добавить…" ? "" : el.textContent.trim();
        const inp = document.createElement("input"); inp.type = "text"; inp.value = cur; inp.maxLength = 200; inp.placeholder = "метка снимка"; inp.className = "lbl-edit";
        el.replaceWith(inp); inp.focus();
        const save = async () => { try { await jpost(`/api/admin/history/${el.dataset.id}/meta`, { label: inp.value }); } catch (er) { fail(er); } renderHistory().catch(fail); };
        inp.onkeydown = (ev) => { if (ev.key === "Enter") save(); if (ev.key === "Escape") renderHistory().catch(fail); };
        inp.onblur = save;
      } else if ((el = t.closest(".hist-unpin"))) {
        if (!confirm("Вернуться к актуальному файлу на диске? Расписание будет снова строиться по нему.")) return;
        await jpost(`/api/admin/history/unpin?source=${encodeURIComponent(el.dataset.src)}`, {}); showToast("Показано расписание по актуальному файлу"); renderHistory().catch(fail); refreshConflictsOnly();
      }
    } catch (er) { fail(er); }
  });
  const refreshConflictsOnly = () => { if (typeof loadReport === "function") loadReport(); };

  /* откат: показываем, что изменится на сайте, и просим подтверждение */
  function openRollback(id) {
    const snap = HIST.snapshots.find((x) => x.id === id), head = HIST.snapshots.find((x) => x.source === snap.source && x.head);
    dialog({
      title: `Сделать текущим снимок #${id}?`, confirm: `Да, показать снимок #${id}`,
      html: `<p>Сайт покажет расписание из снимка <b>#${id}</b> (${fmtDt(snap.created)}). Файл на NAS не меняется. Пока файл остаётся прежним, этот выбор сохраняется
        (в том числе после перезапуска); как только файл на NAS изменится — расписание снова строится по новой версии. Вернуться можно в любой момент кнопкой
        «Вернуться к актуальному файлу» или выбрав другой снимок. Правки администратора применяются к любому снимку.</p>
        <p><b>Что изменится на сайте</b> (было → будет):</p><div id="rbDiff"><p class="muted">Считаем…</p></div>`,
      onOpen: (b) => (head ? api(`/api/admin/diff?a=${head.id}&b=${id}`).then((d) => (b.querySelector("#rbDiff").innerHTML = diffHtml(d, { collapseGood: true })))
        .catch((er) => (b.querySelector("#rbDiff").innerHTML = `<div class="banner banner-error">${esc(er.message)}</div>`)) : null),
      onConfirm: async () => {
        const r = await jpost(`/api/admin/history/${id}/checkout`, {});
        showToast(r.pinned ? `Откат выполнен: показан снимок #${id}` : `Снимок #${id} — актуальный, соответствует файлу на диске`);
        refreshConflictsOnly(); renderHistory().catch(fail);
      },
    });
  }

  /* очистка: сначала предпросмотр, потом удаление */
  function openCleanup() {
    const ret = HIST.retention || { keep_last: 100, keep_days: 180 };
    const srcs = HIST.sources;
    const b = dialog({
      title: "Очистка истории", confirm: "Удалить", danger: true,
      html: `<p class="muted">По каждому файлу остаются <b>последние N</b> снимков; из остальных удаляются те, что <b>старше M дней</b>.
        Текущие, откатные и закреплённые (📌) снимки, а также правки администратора не удаляются никогда.</p>
        <div class="row"><label>Оставлять последних<input id="clKeep" type="number" min="1" value="${ret.keep_last}" style="width:90px"></label>
        <label>Удалять старше (дней)<input id="clDays" type="number" min="0" value="${ret.keep_days}" style="width:90px"></label>
        <label>Файл<select id="clSrc"><option value="">все</option>${srcs.map((s) => `<option value="${esc(s.key)}">${esc(s.title)}</option>`).join("")}</select></label>
        <label class="check-label"><input id="clVac" type="checkbox" checked> сжать базу после очистки</label>
        <button class="btn btn-ghost" id="clPrev" type="button">Показать, что удалится</button></div><div id="clOut"></div>`,
      onOpen: (back) => {
        const ok = back.querySelector("#dlgOk"); ok.disabled = true;
        const q = () => new URLSearchParams({ keep_last: back.querySelector("#clKeep").value, older_than_days: back.querySelector("#clDays").value, source: back.querySelector("#clSrc").value });
        const preview = async () => {
          const p = q(); if (!p.get("source")) p.delete("source");
          const r = await api("/api/admin/history/cleanup/preview?" + p);
          back.querySelector("#clOut").innerHTML = `<table class="tbl"><thead><tr><th>Файл</th><th>Сейчас</th><th>Удалится</th><th>Останется</th><th>Защищено</th><th>Период удаляемых</th></tr></thead><tbody>
            ${r.per_source.map((x) => `<tr><td>${esc(x.title)}</td><td>${x.total}</td><td><b>${x.delete}</b></td><td>${x.kept}</td><td>${x.protected}</td>
            <td class="muted">${x.delete ? `${fmtDt(x.oldest)} … ${fmtDt(x.newest)}` : "—"}</td></tr>`).join("")}</tbody></table>
            <p>${r.total ? `Будет удалено снимков: <b>${r.total}</b>.` : "Удалять нечего."}</p>`;
          ok.disabled = !r.total; ok.textContent = r.total ? `Удалить ${r.total} снимк.` : "Удалить";
        };
        back.querySelector("#clPrev").onclick = () => preview().catch((er) => { back.querySelector("#clOut").innerHTML = `<div class="banner banner-error">${esc(er.message)}</div>`; });
        ["clKeep", "clDays", "clSrc"].forEach((id) => back.querySelector("#" + id).addEventListener("input", () => { ok.disabled = true; back.querySelector("#clOut").innerHTML = ""; }));
      },
      onConfirm: async (back) => {
        const r = await jpost("/api/admin/history/cleanup", { keep_last: +back.querySelector("#clKeep").value, older_than_days: +back.querySelector("#clDays").value,
          source: back.querySelector("#clSrc").value || null, vacuum: back.querySelector("#clVac").checked });
        showToast(`Удалено снимков: ${r.snapshots}, занятий без снимков: ${r.lessons}. База: ${fmtBytes(r.bytes_before)} → ${fmtBytes(r.bytes_after)}`);
        renderHistory().catch(fail);
      },
    });
    return b;
  }

  /* ---------- вкладка «Экспорт xlsx» ---------- */
  async function renderExport() {
    await loadMeta();
    panel.innerHTML = `<div class="card panel"><h3>Экспорт исправленного xlsx</h3>
      <p class="muted">Правки записываются в ту же ячейку, откуда занятие прочитано, в <b>копию</b> файла — оригинал на NAS не меняется.
      Копия сразу разбирается тем же парсером и сверяется с расписанием на сайте: если расхождений нет — «проверено». После замены файла на NAS правки снимаются сами.</p>
      ${SCH.map((s) => `<div class="card" style="margin:10px 0;padding:14px"><b>${esc(s.title)}</b> <span class="muted">${esc(s.file)}</span>
        <div class="row" style="margin-top:8px"><button class="btn btn-ghost exp-check" data-src="${esc(s.key)}" type="button">Проверить экспорт</button>
        <a class="btn" href="/api/admin/export/xlsx?source=${encodeURIComponent(s.key)}">Скачать исправленный xlsx</a></div><div class="exp-out" data-out="${esc(s.key)}"></div></div>`).join("")}</div>`;
    panel.querySelectorAll(".exp-check").forEach((b) => b.addEventListener("click", async () => {
      const out = panel.querySelector(`[data-out="${CSS.escape(b.dataset.src)}"]`); out.textContent = "Проверяем…"; b.disabled = true;
      try {
        const r = await api("/api/admin/export/report?source=" + encodeURIComponent(b.dataset.src));
        out.innerHTML = `<p>${r.verified ? '<span class="ok-pill">проверено: копия даёт ровно то расписание, что на сайте</span>' : '<span class="bad-pill">есть расхождения — см. ниже</span>'}
          · правок: ${r.total}, записано в ячейки: ${r.total - r.not_applied.length}${r.stale_override_ids.length ? `, устаревших пропущено: ${r.stale_override_ids.length}` : ""}</p>
          ${r.not_applied.length ? `<p><b>Не удалось записать (измените вручную):</b></p><ul>${r.not_applied.map((x) => `<li>${esc(x.lesson)} — ${esc(x.failed.map((f) => f.reason).join("; "))}</li>`).join("")}</ul>` : ""}`;
      } catch (e) { out.textContent = e.message; } finally { b.disabled = false; }
    }));
  }

  setTab("conflicts");
  updateDirBadge();
})();
