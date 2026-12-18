/* Панель администратора: все конфликты всех недель.
   Данные: GET /api/admin/conflicts?include_hidden=1 (доступ по IP из config.yaml).
   У каждого конфликта — галочка «больше не показывать» (POST
   /api/admin/conflicts/hide); скрытые пропадают из панели, с карточек
   расписания и из экспорта. Галочка «показывать скрытые» возвращает их
   в приглушённом виде (снять галочку — вернуть).
   Кнопка «Проверить сейчас»: POST /api/reload + обновление отчёта.
   Фильтры работают по уже загруженному отчёту (без запросов к серверу). */
"use strict";

const $ = (id) => document.getElementById(id);
const els = {
  errorBox: $("errorBox"),
  filterAll: $("filterAll"),
  filterTeacher: $("filterTeacher"),
  filterRoom: $("filterRoom"),
  weekFilter: $("weekFilter"),
  searchInput: $("searchInput"),
  showEmpty: $("showEmpty"),
  showHidden: $("showHidden"),
  filterHint: $("filterHint"),
  statRow: $("statRow"),
  sourceStatus: $("sourceStatus"),
  loader: $("loader"),
  report: $("report"),
  footerInfo: $("footerInfo"),
  reloadBtn: $("reloadBtn"),
  toast: $("toast"),
  logoutBtn: $("logoutBtn"),
};

let REPORT = null;          // последний отчёт /api/admin/conflicts
let SCHEDULES = [];
let TYPE = "all";           // all | teacher | room
let toastTimer = null;

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
));

const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн",
  "июл", "авг", "сен", "окт", "ноя", "дек"];
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
  "июля", "августа", "сентября", "октября", "ноября", "декабря"];

function dparts(iso) { const [y, m, d] = iso.split("-").map(Number); return { y, m: m - 1, d }; }
function fmtDay(iso) { const { d, m } = dparts(iso); return `${d} ${MONTHS_SHORT[m]}`; }
function fmtRange(s, e) {
  const a = dparts(s), b = dparts(e);
  if (a.y === b.y && a.m === b.m) return `${a.d}–${b.d} ${MONTHS_GEN[b.m]} ${b.y}`;
  if (a.y === b.y) return `${a.d} ${MONTHS_SHORT[a.m]} – ${b.d} ${MONTHS_SHORT[b.m]} ${b.y}`;
  return `${a.d} ${MONTHS_SHORT[a.m]} ${a.y} – ${b.d} ${MONTHS_SHORT[b.m]} ${b.y}`;
}
function plural(n, one, few, many) {
  const n10 = n % 10, n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return one;
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
  return many;
}
const lessonsWord = (n) => plural(n, "занятие", "занятия", "занятий");
const conflictsWord = (n) => plural(n, "конфликт", "конфликта", "конфликтов");
const weeksWord = (n) => plural(n, "неделя", "недели", "недель");

function fmtDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getDate())}.${p(d.getMonth() + 1)}.${d.getFullYear()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function showToast(msg) {
  els.toast.textContent = msg;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 6000);
}

function showError(msg) {
  els.errorBox.textContent = msg;
  els.errorBox.hidden = false;
  els.loader.hidden = true;
  els.statRow.innerHTML = "";
  els.sourceStatus.hidden = true;
  els.report.innerHTML = "";
  els.footerInfo.textContent = "";
}

/* ---------------- статусы файлов ---------------- */
const STATE_LABELS = { ok: "актуально", stale: "локальная копия", error: "ошибка", pending: "загрузка…" };

function renderSourceStatus() {
  if (!SCHEDULES.length) { els.sourceStatus.hidden = true; return; }
  els.sourceStatus.innerHTML = SCHEDULES.map((s) => {
    const state = s.state || "ok";
    const bits = [`${esc(s.title)} · ${STATE_LABELS[state] || state}`];
    if (s.last_updated) bits.push(`обновлено ${fmtDateTime(s.last_updated)}`);
    let chip = `<span class="file-chip ${state}" title="${esc(s.message || "")}">` +
      `<span class="dot"></span><span>${bits.join(" · ")}</span>`;
    if (s.message) chip += `<span class="msg">${esc(s.message)}</span>`;
    return chip + `</span>`;
  }).join("");
  els.sourceStatus.hidden = false;
}

/* ---------------- фильтрация ---------------- */
function matchSearch(c, q) {
  const hay = [
    c.entity, c.weekday, c.time,
    ...c.lessons.flatMap((l) => [
      l.subject, l.groups.join(" "), l.teachers.join(" "), l.rooms.join(" "),
      l.source_title || "",
    ]),
  ].join(" ").toLowerCase().replace(/ё/g, "е");
  return hay.includes(q);
}

/* итоги пересчитываем на клиенте — галочки меняют состав показанных
   конфликтов без перезагрузки отчёта с сервера */
function localStats() {
  let total = 0, weeksWith = 0, hiddenCount = 0;
  for (const w of REPORT.weeks) {
    let vis = 0;
    for (const c of w.conflicts) {
      if (c.hidden) hiddenCount++;
      else vis++;
    }
    total += vis;
    weeksWith += vis > 0 ? 1 : 0;
  }
  return { total, weeksWith, hiddenCount };
}

function filteredWeeks() {
  const q = els.searchInput.value.trim().toLowerCase().replace(/ё/g, "е");
  const week = els.weekFilter.value;
  const showEmpty = els.showEmpty.checked;
  const showHidden = els.showHidden.checked;
  let visible = 0, shownConflicts = 0;
  const out = [];
  for (const w of REPORT.weeks) {
    if (week && w.week.id !== week) continue;
    let conf = w.conflicts;
    if (!showHidden) conf = conf.filter((c) => !c.hidden);
    if (TYPE !== "all") conf = conf.filter((c) => c.kind === TYPE);
    if (q) conf = conf.filter((c) => matchSearch(c, q));
    const weekVis = w.conflicts.reduce((n, c) => n + (c.hidden ? 0 : 1), 0);
    if (!conf.length && !showEmpty) continue;
    if (week && !showEmpty && weekVis === 0) continue;   // выбранная пустая неделя
    if (week && weekVis === 0 && !conf.length) continue;
    out.push({ ...w, shown: conf });
    shownConflicts += conf.length;
    if (conf.length) visible++;
  }
  return { weeks: out, visible, shownConflicts };
}

/* ---------------- «больше не показывать» ---------------- */
function findConflict(key) {
  for (const w of REPORT.weeks) {
    const c = w.conflicts.find((x) => x.key === key);
    if (c) return { c, wk: w.week };
  }
  return null;
}

function conflictInfo(c, wk) {
  const kind = c.kind === "teacher" ? "преподаватель" : "ауд. ";
  return `неделя ${wk.number} · ${kind} ${c.entity} · ${c.weekday} ${c.time}`;
}

async function onHideToggle(box) {
  const key = box.dataset.key;
  const found = findConflict(key);
  if (!found || !REPORT) return;
  const { c, wk } = found;
  const prev = c.hidden;
  const checked = box.checked;
  if (prev === checked) return;
  c.hidden = checked;                     // оптимистично: перерисовать сразу
  if (checked) c.hidden_at = new Date().toISOString();
  render();
  try {
    const resp = await fetch("/api/admin/conflicts/hide", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, hidden: checked, info: conflictInfo(c, wk) }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `Ошибка сервера (${resp.status})`);
    }
    const data = await resp.json();
    showToast(checked
      ? `Скрыто «больше не показывать» · осталось скрытых: ${data.hidden_count}`
      : `Пересечение снова показывается`);
  } catch (e) {
    c.hidden = prev;                      // сервер не принял — вернуть как было
    render();
    showToast(`Не удалось сохранить: ${e.message}`);
  }
}

/* ---------------- отрисовка ---------------- */
function conflictItemHtml(c) {
  const kindLabel = c.kind === "teacher" ? "преподаватель" : "аудитория";
  const when = `${c.weekday}, ${fmtDay(c.date)} · ${c.time}`;
  const lessons = c.lessons.map((o) => {
    const bits = [esc(o.time), esc(o.groups.join(", ") || "без группы")];
    if (o.rooms && o.rooms.length) bits.push(esc(o.rooms.join(", ")));
    const teacher = o.teachers && o.teachers.length ? ` · ${esc(o.teachers.join(", "))}` : "";
    return `<div class="conflict-lesson">
      <b>${esc(o.subject)}</b>
      <span class="muted">${bits.join(" · ")}</span>
      ${teacher}
      ${o.source_short ? `<span class="badge badge-source">${esc(o.source_short)}</span>` : ""}
      ${o.edited ? '<span class="badge badge-edited" title="Занятие исправлено в панели (в xlsx — по-другому)">исправлено</span>' : ""}
      ${o.id ? `<button type="button" class="btn-mini edit-lesson" data-id="${esc(o.id)}" title="Исправить занятие: ${esc(o.cells || "")}">Исправить</button>` : ""}
    </div>`;
  }).join("");
  const hiddenTitle = c.hidden && c.hidden_at
    ? ` · скрыто ${fmtDateTime(c.hidden_at)}` : "";
  const hideCheck = `<label class="conflict-hide" title="Скрыть пересечение: пропадёт из панели, с карточек расписания и из экспорта. Вернуть можно галочкой «показывать скрытые».">
    <input type="checkbox" class="hide-toggle" data-key="${esc(c.key || "")}"${c.hidden ? " checked" : ""}>
    <span>больше не показывать${esc(hiddenTitle)}</span>
  </label>`;
  return `<div class="conflict-item ${c.kind === "teacher" ? "kind-teacher" : "kind-room"}${c.hidden ? " is-hidden" : ""}">
    <div class="conflict-what">
      <span class="badge badge-conflict-kind">${kindLabel}</span>
      <b>${esc(c.entity)}</b>
      <span class="conflict-when">${esc(when)}</span>
      <span class="conflict-srcs">${c.sources.map(esc).join(" + ")}</span>
    </div>
    <div class="conflict-lessons">${lessons}</div>
    ${hideCheck}
  </div>`;
}

function statChip(value, label, cls) {
  return `<div class="stat-chip ${cls || ""}"><b>${value}</b><span>${label}</span></div>`;
}

function render() {
  if (!REPORT) return;
  const { weeks, visible, shownConflicts } = filteredWeeks();
  const stats = localStats();

  els.statRow.innerHTML =
    statChip(stats.total, `${stats.total ? conflictsWord(stats.total) : "конфликтов нет"}`,
             stats.total ? "bad" : "good") +
    statChip(`${stats.weeksWith} / ${REPORT.weeks_checked}`,
             `${weeksWord(REPORT.weeks_checked)} проверено`) +
    statChip(REPORT.lessons_checked, `${lessonsWord(REPORT.lessons_checked)} проверено`) +
    statChip(REPORT.files.length, `${plural(REPORT.files.length, "файл", "файла", "файлов")} расписания`) +
    (stats.hiddenCount
      ? statChip(stats.hiddenCount, `скрыто «больше не показывать»`, "")
      : "");

  els.filterHint.textContent = (TYPE !== "all" || els.weekFilter.value || els.searchInput.value.trim())
    ? `Показано: ${shownConflicts} ${conflictsWord(shownConflicts)} на ${visible} ${weeksWord(visible) || visible}`
    : "";

  if (!REPORT.weeks.length) {
    els.report.innerHTML = `<div class="placeholder card">
      <h2>Нет данных расписания</h2>
      <p>Файлы ещё не загружены — нажмите «Проверить сейчас».</p></div>`;
    els.footerInfo.textContent = "";
    return;
  }
  if (!weeks.length) {
    els.report.innerHTML = `<div class="placeholder card">
      <div class="placeholder-icon">✓</div>
      <h2>Ничего не найдено по заданному фильтру</h2>
      <p>Измените тип пересечения, неделю или поисковый запрос.</p></div>`;
    els.footerInfo.textContent = `Отчёт сформирован: ${fmtDateTime(REPORT.generated_at)}`;
    return;
  }

  els.report.innerHTML = weeks.map((w) => {
    const wk = w.week;
    const parity = wk.parity === "odd" ? "нечётная" : "чётная";
    const badgeCls = wk.parity === "odd" ? "badge-odd" : "badge-even";
    const visCount = w.shown.reduce((n, c) => n + (c.hidden ? 0 : 1), 0);
    const countBadge = visCount
      ? `<span class="conflicts-badge">${visCount}</span>`
      : `<span class="conflicts-badge zero">0</span>`;
    const approx = wk.approx_dates ? " ≈" : "";
    const body = w.shown.length
      ? w.shown.map(conflictItemHtml).join("")
      : `<div class="conflicts-ok">✓ Пересечений не найдено (проверено ${w.lessons_checked} ${lessonsWord(w.lessons_checked)})</div>`;
    return `<section class="week-block card${visCount ? " has-issues" : ""}">
      <header class="week-head">
        <span class="week-num">Неделя ${wk.number}</span>
        <span class="week-dates">${fmtRange(wk.start, wk.end)}${approx} · ${parity}</span>
        <span class="badge ${badgeCls}">${esc(wk.year)} уч. год</span>
        ${countBadge}
      </header>
      <div class="week-body">${body}</div>
    </section>`;
  }).join("");

  els.footerInfo.textContent = `Отчёт сформирован: ${fmtDateTime(REPORT.generated_at)}` +
    (REPORT.client_ip ? ` · ваш IP: ${REPORT.client_ip}` : "");
}

function fillWeekFilter() {
  const cur = els.weekFilter.value;
  els.weekFilter.innerHTML = '<option value="">Все недели</option>' +
    REPORT.weeks.map((w) => {
      const n = w.conflicts.reduce((acc, c) => acc + (c.hidden ? 0 : 1), 0);
      const label = `Неделя ${w.week.number} · ${fmtRange(w.week.start, w.week.end)}` +
        (n ? ` — ${n}` : "");
      return `<option value="${esc(w.week.id)}">${esc(label)}</option>`;
    }).join("");
  if (cur && REPORT.weeks.some((w) => w.week.id === cur)) els.weekFilter.value = cur;
}

/* ---------------- загрузка ---------------- */
async function loadSchedules() {
  try {
    const resp = await fetch("/api/schedules");
    if (!resp.ok) return;
    SCHEDULES = await resp.json();
    renderSourceStatus();
  } catch (_) { /* второстепенные данные */ }
}

async function loadReport() {
  els.errorBox.hidden = true;
  els.loader.hidden = false;
  try {
    const resp = await fetch("/api/admin/conflicts?include_hidden=1");
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      if (resp.status === 403) {
        throw new Error((err.detail || "Доступ запрещён") +
          " — панель открыта только с IP из admin.allowed_ips (config.yaml).");
      }
      throw new Error(err.detail || `Ошибка сервера (${resp.status})`);
    }
    REPORT = await resp.json();
    fillWeekFilter();
    render();
  } catch (e) {
    showError(`Не удалось загрузить конфликты: ${e.message}`);
  } finally {
    els.loader.hidden = true;
  }
}

async function reloadAll() {
  els.reloadBtn.disabled = true;
  showToast("Проверяем файлы на сервере…");
  try {
    const resp = await fetch("/api/reload", { method: "POST" });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `Ошибка сервера (${resp.status})`);
    }
    const data = await resp.json();
    SCHEDULES = data.schedules || SCHEDULES;
    renderSourceStatus();
    await loadReport();
    showToast("Файлы проверены, отчёт обновлён");
  } catch (e) {
    showError(`Не удалось обновить данные: ${e.message}`);
  } finally {
    els.reloadBtn.disabled = false;
  }
}

/* ---------------- события ---------------- */
function setType(t) {
  TYPE = t;
  els.filterAll.classList.toggle("active", t === "all");
  els.filterTeacher.classList.toggle("active", t === "teacher");
  els.filterRoom.classList.toggle("active", t === "room");
  render();
}

els.filterAll.addEventListener("click", () => setType("all"));
els.filterTeacher.addEventListener("click", () => setType("teacher"));
els.filterRoom.addEventListener("click", () => setType("room"));
els.weekFilter.addEventListener("change", render);
els.searchInput.addEventListener("input", render);
els.showEmpty.addEventListener("change", render);
els.showHidden.addEventListener("change", render);
els.reloadBtn.addEventListener("click", reloadAll);

/* галочки «больше не показывать» — делегирование на контейнер отчёта:
   после render() элементы пересоздаются */
els.report.addEventListener("change", (ev) => {
  const box = ev.target.closest(".hide-toggle");
  if (box) onHideToggle(box);
});

/* автообновление раз в 5 минут, только когда вкладка видима */
setInterval(() => {
  if (document.visibilityState === "visible" && !els.reloadBtn.disabled) loadReport();
}, 5 * 60 * 1000);

loadSchedules();
loadReport();

if (els.logoutBtn) els.logoutBtn.addEventListener("click", async () => {
  try { await fetch("/api/logout", {method:"POST"}); } finally { location.assign("/login"); }
});
