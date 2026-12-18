/* Расписание преподавателя / группы — клиентская логика (vanilla JS).
   Преподаватель ищет себя по ВСЕМ файлам сразу и выбирает неделю;
   группы из разных файлов образуют один список. Страница показывает
   только само расписание: пересечения (конфликты) собраны отдельно —
   в панели администратора /admin. */
"use strict";

const $ = (id) => document.getElementById(id);
const els = {
  sourceStatus: $("sourceStatus"),
  sourceFile: $("sourceFile"),
  modeTeacher: $("modeTeacher"),
  modeGroup: $("modeGroup"),
  modeRoom: $("modeRoom"),
  modeNow: $("modeNow"),
  nowField: $("nowField"),
  nowSearch: $("nowSearch"),
  nowSelf: $("nowSelf"),
  nowHint: $("nowHint"),
  weekField: $("weekField"),
  teacherField: $("teacherField"),
  groupField: $("groupField"),
  roomField: $("roomField"),
  roomSelect: $("roomSelect"),
  roomCount: $("roomCount"),
  teacherSearch: $("teacherSearch"),
  teacherSelect: $("teacherSelect"),
  teacherCount: $("teacherCount"),
  groupSelect: $("groupSelect"),
  groupCount: $("groupCount"),
  weekSelect: $("weekSelect"),
  weekHint: $("weekHint"),
  summary: $("summary"),
  placeholder: $("placeholder"),
  emptyState: $("emptyState"),
  emptyText: $("emptyText"),
  jumpWeekBtn: $("jumpWeekBtn"),
  grid: $("grid"),
  loader: $("loader"),
  errorBox: $("errorBox"),
  printBtn: $("printBtn"),
  exportBtn: $("exportBtn"),
  footerInfo: $("footerInfo"),
  toast: $("toast"),
};

let SCHEDULES = [];        // /api/schedules — статусы файлов
let META = null;           // /api/meta — объединённые данные всех файлов
let MODE = "teacher";      // "teacher" | "group" | "room" | "now"
let NOW = null;            // последний ответ /api/now
let GROUP_OFF = new Set(); // файлы, группы которых скрыты в списке (галочки в строке статусов, только «По группе»)
const NOW_REFRESH_MS = 60000;   // «Сейчас» обновляется сам раз в минуту
let currentAbort = null;
let lastSchedule = null;
let exportUrl = null;
let toastTimer = null;
const POLL_MS = 30000;     // как часто спрашиваем сервер об обновлениях

/* ---------------- утилиты ---------------- */
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
));
const linkify = (escaped) => escaped.replace(
  /(https?:\/\/[^\s<>"']+)/g,
  (url) => {
    const clean = url.replace(/[.,;:)]+$/, "");
    const tail = url.slice(clean.length);
    return `<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>${tail}`;
  }
);

const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
  "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн",
  "июл", "авг", "сен", "окт", "ноя", "дек"];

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
const pairsWord = (n) => plural(n, "пара", "пары", "пар");

function weekById(id) { return META.weeks.find((w) => w.id === id); }

/* Неделя с текущей датой — по ЧАСАМ ПОЛЬЗОВАТЕЛЯ (сервер может жить
   в другом поясе: в понедельник утром иначе выбиралась прошлая неделя).
   Если сегодняшней даты в файлах нет — ближайшая неделя по расстоянию. */
function currentWeekId() {
  if (!META || !META.weeks || !META.weeks.length) return null;
  const n = new Date();
  const iso = `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, "0")}-${String(n.getDate()).padStart(2, "0")}`;
  const t = new Date(`${iso}T00:00:00`).getTime();
  let best = null;
  for (const w of META.weeks) {
    if (w.start <= iso && iso <= w.end) return w.id;
    const d = w.start > iso
      ? new Date(`${w.start}T00:00:00`).getTime() - t
      : t - new Date(`${w.end}T00:00:00`).getTime();
    if (!best || d < best.d) best = { id: w.id, d };
  }
  return best ? best.id : (META.current_week_id || null);
}
function teacherByName(name) { return META.teachers.find((t) => t.name === name); }
function groupByCode(code) { return META.groups.find((g) => g.code === code); }
function weekBadge(w) {      // сессионная неделя — без чётности
  return w.session ? '<span class="badge badge-session">сессия</span>' : parityBadge(w.parity);
}
function parityBadge(p) {
  return p === "odd"
    ? '<span class="badge badge-odd">нечётная неделя</span>'
    : '<span class="badge badge-even">чётная неделя</span>';
}
function fmtDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getDate())}.${p(d.getMonth() + 1)}.${d.getFullYear()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function entityValue() { return MODE === "now" ? "" : MODE === "teacher" ? els.teacherSelect.value : MODE === "group" ? els.groupSelect.value : els.roomSelect.value; }
function entityObj() {
  const v = entityValue();
  if (!v) return null;
  return MODE === "teacher" ? teacherByName(v) : MODE === "group" ? groupByCode(v) : META.rooms.find((r) => r.name === v);
}
function entityTitle(ent) {
  if (!ent) return "";
  return ent.kind === "group" ? ent.code + (ent.spec ? ` (${ent.spec})` : "") : ent.name;
}
/* query-параметры (все файлы сразу — schedule не указываем) */
function scheduleQuery() {
  const p = new URLSearchParams();
  p.set(MODE === "teacher" ? "teacher" : MODE === "group" ? "group" : "room", entityValue());
  p.set("week", els.weekSelect.value);
  return p.toString();
}

function showToast(msg) {
  els.toast.textContent = msg;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 6000);
}

/* ---------------- статус источников ---------------- */
const STATE_LABELS = { ok: "OK", stale: "локальная копия", error: "ошибка", pending: "загрузка…" };

/* фильтр списка групп по файлам: включён в config.yaml (ui.group_source_filter), нужен только при 2+ файлах и только в «По группе» */
function groupFilterOn() {
  return !!(META && META.ui && META.ui.group_source_filter) && MODE === "group" && SCHEDULES.length > 1;
}

function renderSourceStatus() {
  const list = (META && META.files) ? META.files : [];
  if (!SCHEDULES.length) { els.sourceStatus.hidden = true; return; }
  const withBoxes = groupFilterOn();
  const html = SCHEDULES.map((s) => {
    const state = s.state || "ok";
    let bits = state === "ok"
      ? [`${STATE_LABELS.ok} ${fmtDateTime(s.last_updated)}`]
      : [`${esc(s.title)} · ${STATE_LABELS[state] || state}`, ...(s.last_updated ? [fmtDateTime(s.last_updated)] : [])];
    let chip = `<span class="file-chip ${state}" title="${esc(s.message || "")}">` +
      `<span class="dot"></span><span>${bits.join(" · ")}</span>`;
    if (s.message) chip += `<span class="msg">${esc(s.message)}</span>`;
    chip += `</span>`;
    if (!withBoxes) return chip;
    const on = !GROUP_OFF.has(s.key);
    return `<label class="src-filter${on ? "" : " off"}" title="Показывать группы этого файла в списке"><input type="checkbox" data-src="${esc(s.key)}"${on ? " checked" : ""}>${chip}</label>`;
  }).join("");
  els.sourceStatus.innerHTML = html;
  els.sourceStatus.hidden = false;
}

/* ---------------- заполнение меню ---------------- */
function fillTeachers() {
  els.teacherSelect.innerHTML = '<option value="">— выберите преподавателя —</option>' +
    META.teachers.map((t) => `<option value="${esc(t.name)}">${esc(t.name)}</option>`).join("");
  const n = META.teachers.length;
  els.teacherCount.textContent =
    `${n} ${plural(n, "преподаватель", "преподавателя", "преподавателей")} во всех файлах`;
}
function fillRooms(keep) {
  const selected = keep !== undefined ? keep : els.roomSelect.value;
  const rooms = META.rooms || [];
  els.roomSelect.innerHTML = '<option value="">— выберите аудиторию —</option>' +
    rooms.map((r) => `<option value="${esc(r.name)}">${esc(r.name)}</option>`).join("");
  if (selected && rooms.some((r) => r.name === selected)) els.roomSelect.value = selected;
  els.roomCount.textContent = `${rooms.length} ${plural(rooms.length, "аудитория", "аудитории", "аудиторий")} во всех файлах`;
}
function fillGroups(keep) {
  // выбранная группа остаётся в списке, даже если её файл отключён галочкой — чтобы выбор не «пропадал»
  const sel = keep !== undefined ? keep : els.groupSelect.value;
  const on = groupFilterOn();
  const shown = META.groups.filter((g) => !on || g.code === sel || !(g.files && g.files.length) || g.files.some((f) => !GROUP_OFF.has(f)));
  els.groupSelect.innerHTML = '<option value="">— выберите группу —</option>' +
    shown.map((g) =>
      `<option value="${esc(g.code)}">${esc(g.code)}${g.spec ? " · " + esc(g.spec) : ""}</option>`).join("");
  if (sel && shown.some((g) => g.code === sel)) els.groupSelect.value = sel;
  const n = shown.length, all = META.groups.length;
  els.groupCount.textContent = on && n < all
    ? `${n} ${plural(n, "группа", "группы", "групп")} из ${all} (выбраны файлы галочками выше)`
    : `${n} ${plural(n, "группа", "группы", "групп")} во всех файлах`;
}
function weekOptionLabel(w, ent) {
  let label = `Неделя ${w.number}${w.session ? " (сессия)" : ""}${w.semester ? " · " + w.semester : ""} · ${fmtRange(w.start, w.end)}${w.approx_dates ? " ≈" : ""}`;
  if (ent) {
    const n = ent.week_counts[w.id] || 0;
    label += n ? ` · ${n} ${lessonsWord(n)}` : " · нет занятий";
  }
  return label;
}
function fillWeeks(keepId) {
  const ent = entityObj();
  const years = [...new Set(META.weeks.map((w) => w.year))];
  els.weekSelect.innerHTML = years.map((year) => {
    const opts = META.weeks.filter((w) => w.year === year).map((w) =>
      `<option value="${esc(w.id)}">${esc(weekOptionLabel(w, ent))}</option>`).join("");
    return `<optgroup label="${esc(year)} учебный год">${opts}</optgroup>`;
  }).join("");
  els.weekSelect.value = keepId || currentWeekId() || META.weeks[0].id;
  updateWeekHint();
}
function updateWeekHint() {
  const w = weekById(els.weekSelect.value);
  if (!w) { els.weekHint.textContent = ""; return; }
  const bits = [w.session ? "сессия" : w.parity === "odd" ? "нечётная" : "чётная"];
  if (w.id === currentWeekId()) bits.push("текущая неделя");
  if (w.files && w.files.length < META.files.length) {
    bits.push(`только: ${w.files.map((f) => f.title.split("—").pop().trim()).join(", ")}`);
  }
  if (w.approx_dates) bits.push("≈ даты восстановлены");
  els.weekHint.textContent = bits.join(" · ");
}
function filterTeachers() {
  const q = els.teacherSearch.value.trim().toLowerCase().replace(/ё/g, "е");
  let visible = 0;
  for (const opt of els.teacherSelect.options) {
    if (!opt.value) { opt.hidden = false; continue; }
    const hit = !q || opt.value.toLowerCase().replace(/ё/g, "е").includes(q);
    opt.hidden = !hit;
    if (hit) visible++;
  }
  const n = META.teachers.length;
  els.teacherCount.textContent = q
    ? `Найдено: ${visible} из ${n}`
    : `${n} ${plural(n, "преподаватель", "преподавателя", "преподавателей")} во всех файлах`;
  if (q && visible === 1) {
    const opt = [...els.teacherSelect.options].find((o) => o.value && !o.hidden);
    if (opt && els.teacherSelect.value !== opt.value) {
      els.teacherSelect.value = opt.value;
      onEntityChange();
    }
  }
}

/* ---------------- режимы ---------------- */
function setMode(mode, silent) {
  MODE = mode;
  els.modeTeacher.classList.toggle("active", mode === "teacher");
  els.modeGroup.classList.toggle("active", mode === "group");
  els.modeRoom.classList.toggle("active", mode === "room");
  els.modeNow.classList.toggle("active", mode === "now");
  els.teacherField.hidden = mode !== "teacher";
  els.groupField.hidden = mode !== "group";
  els.roomField.hidden = mode !== "room";
  els.nowField.hidden = mode !== "now";
  els.weekField.hidden = mode === "now";
  els.grid.classList.toggle("now-mode", mode === "now");
  if (META) { renderSourceStatus(); fillGroups(); fillRooms(); }
  if (mode === "now") {
    els.placeholder.hidden = true; els.emptyState.hidden = true; els.exportBtn.disabled = true;
    if (!silent) loadNow();
    return;
  }
  NOW = null;
  if (!silent) { fillWeeks(els.weekSelect.value); loadSchedule(); }
}

/* ---------------- «Сейчас»: занятия на сегодня у всех, без закончившихся ---------------- */
function clientNow() {
  // время берём из браузера (у вуза и сервера могут быть разные пояса); для проверки можно задать ?date=ГГГГ-ММ-ДД&time=ЧЧ:ММ
  const p = new URLSearchParams(location.search);
  const n = new Date();
  const pad = (x) => String(x).padStart(2, "0");
  const date = p.get("date") || `${n.getFullYear()}-${pad(n.getMonth() + 1)}-${pad(n.getDate())}`;
  const t = (p.get("time") || `${pad(n.getHours())}:${pad(n.getMinutes())}`).split(":").map(Number);
  return { date, minutes: t[0] * 60 + (t[1] || 0) };
}

async function loadNow(silent) {
  if (MODE !== "now") return;
  els.errorBox.hidden = true; els.placeholder.hidden = true; els.emptyState.hidden = true;
  if (!silent) showLoaderSoon();
  if (currentAbort) currentAbort.abort();
  currentAbort = new AbortController();
  try {
    const c = clientNow();
    const resp = await fetch(`/api/now?date=${c.date}&minutes=${c.minutes}`, { signal: currentAbort.signal });
    if (!resp.ok) { const err = await resp.json().catch(() => ({})); throw new Error(err.detail || `Ошибка сервера (${resp.status})`); }
    NOW = await resp.json();
    hideLoader();
    renderNow();
  } catch (e) {
    if (e.name === "AbortError") return;
    hideLoader();
    els.errorBox.textContent = `Не удалось загрузить занятия на сегодня: ${e.message}`;
    els.errorBox.hidden = false;
  }
}

function renderNow() {
  if (!NOW) return;
  lastSchedule = { entity: { kind: "all" } };
  const q = els.nowSearch.value.trim().toLowerCase();
  const withSelf = els.nowSelf.checked;
  const list = NOW.lessons.filter((l) => {
    if (l.kind === "selfstudy" && !withSelf) return false;
    if (!q) return true;
    const hay = [l.subject, ...l.teachers, ...l.rooms, ...l.groups.map((g) => g.code + " " + (g.spec || "")), l.source_short].join(" ").toLowerCase();
    return q.split(/\s+/).every((w) => hay.includes(w));
  });
  const going = list.filter((l) => l.now_status === "now");
  const rest = list.filter((l) => l.now_status !== "now");
  const { d, m } = dparts(NOW.date);
  els.summary.innerHTML = `<div class="summary-row">
      <h2>Сейчас · ${esc(NOW.weekday)}, ${d} ${MONTHS_SHORT[m]}, ${esc(NOW.now)}</h2>
      ${NOW.week ? `${weekBadge(NOW.week)}<span class="week-label">Неделя ${NOW.week.number} · ${esc(NOW.week.year)} уч. год</span>` : ""}
      <span class="totals"><b>${going.length}</b> идут · <b>${rest.length}</b> впереди</span>
    </div><div class="entity-files">Все преподаватели и группы · уже закончившиеся занятия не показываются · обновляется само раз в минуту</div>`;
  els.summary.hidden = false;
  els.nowHint.textContent = `обновлено в ${NOW.now}`;
  els.printBtn.disabled = list.length === 0;
  if (!list.length) {
    const more = NOW.next_date ? ` Ближайшие занятия — ${fmtDay(NOW.next_date)} (${NOW.next_weekday}).` : "";
    const why = !NOW.week ? "Сегодняшней даты нет в загруженном расписании."
      : (q || NOW.total) ? "По фильтру ничего не найдено." : "На сегодня занятий больше нет.";
    els.grid.innerHTML = `<section class="placeholder card"><div class="placeholder-icon" aria-hidden="true">🗓️</div><h2>${esc(why)}</h2><p>${esc(more.trim())}</p></section>`;
    return;
  }
  // одна сплошная лента карточек по времени: слева направо, затем вниз, без заголовков-разрывов и пустых мест
  // (занятия «идут сейчас» начались раньше остальных, поэтому по времени они и так идут первыми)
  els.grid.innerHTML = `<div class="now-grid">${list.map(lessonHtml).join("")}</div>`;
}

/* ---------------- рендер расписания ---------------- */
const TYPE_CLASS = { "лекция": "t-lecture", "практика": "t-practice", "лабораторная": "t-lab" };
const TYPE_BADGE = { "лекция": "badge-lecture", "практика": "badge-practice", "лабораторная": "badge-lab" };

/* бейдж пересечения на карточке занятия (виден всем, детали — при наведении;
   полный список конфликтов — в панели администратора /admin) */
function conflictBadge(c) {
  const what = (c.soft ? "возможно: " : "") + (c.kind === "teacher"
    ? "преподаватель занят в это время"
    : `${c.entity} занята в это время`);
  const tip = c.others.map((o) =>
    `${o.subject} · ${o.time} · ${o.groups.join(", ") || "без группы"} · ${o.source_title}`
  ).join("\n");
  return `<span class="badge badge-conflict" title="${esc(what + "\n" + tip)}">⚠ ${esc(what)}</span>`;
}

function lessonHtml(l) {
  const pairLabel = !l.period_start ? "" : l.period_start === l.period_end
    ? `${l.period_start}-я пара` : `${l.period_start}–${l.period_end} пары`;
  const badges = [];
  if (l.source_short) badges.push(
    `<span class="badge badge-source" title="Файл: ${esc(l.source_title || "")}">${esc(l.source_short)}</span>`);
  if (l.cancelled) badges.push('<span class="badge badge-cancel">отменено</span>');
  if (l.kind === "selfstudy") badges.push('<span class="badge badge-self">самостоятельно</span>');
  else if (l.kind === "event") badges.push('<span class="badge badge-event">событие</span>');
  if (l.type) badges.push(`<span class="badge ${TYPE_BADGE[l.type] || "badge-other"}" title="${esc(l.type_raw || "")}">${esc(l.type)}</span>`);
  if (l.hybrid) badges.push('<span class="badge badge-hybrid">гибридный формат</span>');
  else if (l.online) badges.push('<span class="badge badge-online">онлайн</span>');
  const groups = l.groups.map((g) =>
    `<span class="group-chip" title="${esc(g.spec || "")}">${esc(g.code)}</span>`).join("");
  const room = l.rooms.length ? `<div class="room">${esc(l.rooms.join(", "))}</div>` : "";
  const place = l.place_details.length
    ? `<div class="place-details">${l.place_details.map((p) => linkify(esc(p))).join("<br>")}</div>` : "";
  // гиперссылки ячеек (текст в файле — «Ссылка …», адрес прикреплён к ячейке) → кликабельные ссылки; такие же примечания не дублируем
  const links = l.links || [];
  const nrm = (t) => String(t || "").toLowerCase().replace(/\s+/g, " ").trim();
  const linkTexts = links.map((x) => nrm(x.text)).filter(Boolean);
  const shownNotes = l.notes.filter((n) => !linkTexts.some((t) => t.includes(nrm(n)) || nrm(n).includes(t)));
  const linkHtml = links.length
    ? `<div class="lesson-links">${links.map((x) => {
        const own = nrm(x.text) === nrm(l.subject) || !x.text;
        const label = own ? "Ссылка на занятие / курс" : x.text;
        return `<a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer" title="${esc(x.url)}">🔗 ${esc(label)}</a>`;
      }).join("")}</div>` : "";
  const notes = (shownNotes.length
    ? `<ul class="notes">${shownNotes.map((n) => `<li>${linkify(esc(n))}</li>`).join("")}</ul>` : "") + linkHtml;
  let people = "";
  if (lastSchedule.entity.kind === "group" || lastSchedule.entity.kind === "all") {
    people = `<div class="lesson-teacher">${esc(l.teachers.join(", "))}</div>`;
  } else {
    const co = l.teachers.filter((t) => t !== lastSchedule.entity.name);
    if (co.length) people = `<div class="place-details">вместе с: ${esc(co.join(", "))}</div>`;
  }
  const conflictBadges = (l.conflicts || []).map(conflictBadge).join("");
  const dur = (m) => (m >= 60 ? `${Math.floor(m / 60)} ч ${m % 60 ? (m % 60) + " мин" : ""}`.trim() : `${m} мин`);
  const nowStatus = l.now_status === "now" ? `<span class="badge badge-now">идёт сейчас · ещё ${dur(l.ends_in)}</span>`
    : l.now_status === "soon" ? `<span class="badge badge-soon">через ${dur(l.starts_in)}</span>` : "";
  return `<article class="lesson ${TYPE_CLASS[l.type] || ""}${l.now_status === "now" ? " is-now" : ""}${l.cancelled ? " is-cancelled" : ""}${l.conflicts && l.conflicts.length ? " has-conflict" : ""}">
    <div class="lesson-top">
      <span class="lesson-time">${esc(l.time)}</span>
      <span class="lesson-pair">${esc(pairLabel)}${l.time_src === "default" ? " · время в файле не указано" : l.time_custom && l.period_start ? " · время из файла" : ""}</span>
    </div>
    ${nowStatus ? `<div class="lesson-badges">${nowStatus}</div>` : ""}
    <div class="lesson-subject">${esc(l.subject)}</div>
    <div class="lesson-badges">${badges.join("")}</div>
    ${people}
    <div class="groups">${groups}</div>
    ${room}${place}${notes}
    ${conflictBadges ? `<div class="lesson-conflicts">${conflictBadges}</div>` : ""}
    <details class="raw"><summary>исходный текст ячейки</summary><pre>${esc(l.raw)}</pre></details>
  </article>`;
}

function noticeText(n) { return typeof n === "string" ? n : n.text; }
function noticeSource(n) { return typeof n === "string" ? null : n.source; }

function renderSchedule(data) {
  lastSchedule = data;
  const w = data.week;
  const notices = (w.notices || []).map((n) => {
    const src = noticeSource(n);
    return `<div class="notice">⚠️ ${esc(noticeText(n))}${src ? ` <span class="notice-src">(${esc(src)})</span>` : ""}</div>`;
  }).join("");
  const approx = w.approx_dates
    ? '<div class="approx-note">≈ Даты этой недели восстановлены: в исходном файле ячейки с датами содержат ошибку #REF!.</div>' : "";
  const entityFiles = data.entity.files && data.entity.files.length
    ? `<span class="entity-files">файлы: ${data.entity.files.map(esc).join(", ")}</span>` : "";
  els.summary.innerHTML = `
    <div class="summary-row">
      <h2>${esc(entityTitle(data.entity))}</h2>
      ${weekBadge(w)}
      <span class="week-label">Неделя ${w.number} · ${fmtRange(w.start, w.end)} · ${esc(w.year)} уч. год</span>
      <span class="totals"><b>${data.total_lessons}</b> ${lessonsWord(data.total_lessons)} · <b>${data.total_pairs}</b> ${pairsWord(data.total_pairs)}</span>
    </div>${entityFiles}${notices}${approx}`;
  els.summary.hidden = false;

  exportUrl = `/api/export?${scheduleQuery()}`;
  els.exportBtn.disabled = false;

  if (data.total_lessons === 0) {
    els.grid.innerHTML = "";
    showEmpty(data);
    els.printBtn.disabled = true;
    return;
  }
  els.emptyState.hidden = true;
  els.grid.innerHTML = data.days.map((day) => {
    const isToday = day.date === META.today;
    const empty = day.lessons.length === 0;
    const body = empty ? '<div class="no-lessons">Нет занятий</div>' : day.lessons.map(lessonHtml).join("");
    return `<section class="day card${isToday ? " today" : ""}${empty ? " empty-day" : ""}">
      <header class="day-head">
        <span class="dow">${esc(day.weekday)}</span>
        <span class="date">${fmtDay(day.date)}</span>
        ${isToday ? '<span class="badge badge-today">сегодня</span>' : ""}
      </header>
      <div class="day-body">${body}</div>
    </section>`;
  }).join("");
  els.printBtn.disabled = false;
}

function showEmpty(data) {
  const ent = entityObj();
  const counts = ent ? ent.week_counts : {};
  const withLessons = META.weeks.filter((w) => counts[w.id] > 0);
  const who = data.entity.kind === "group" ? `У группы ${data.entity.code}`
    : data.entity.kind === "room" ? `В аудитории ${data.entity.name}` : `У преподавателя ${data.entity.name}`;
  els.emptyText.textContent =
    `${who} нет занятий на неделе ${data.week.number} (${fmtRange(data.week.start, data.week.end)}).`;
  const next = withLessons.find((w) => w.start > data.week.end) || withLessons[0];
  if (next) {
    els.jumpWeekBtn.hidden = false;
    els.jumpWeekBtn.textContent = `Перейти к неделе ${next.number} · ${fmtRange(next.start, next.end)} →`;
    els.jumpWeekBtn.onclick = () => { els.weekSelect.value = next.id; onWeekChange(); };
  } else {
    els.jumpWeekBtn.hidden = true;
  }
  els.emptyState.hidden = false;
}

/* ---------------- загрузка ---------------- */
/* спиннер показываем, только если загрузка длится дольше LOADER_DELAY_MS —
   быстрые ответы не заставляют страницу «мигать» индикатором */
const LOADER_DELAY_MS = 350;
let loaderTimer = null;
function showLoaderSoon() {
  clearTimeout(loaderTimer);
  loaderTimer = setTimeout(() => { els.loader.hidden = false; }, LOADER_DELAY_MS);
}
function hideLoader() {
  clearTimeout(loaderTimer);
  els.loader.hidden = true;
}

async function loadSchedule() {
  const value = entityValue();
  const week = els.weekSelect.value;
  syncUrl();
  if (!value || !week) {
    hideLoader();
    els.summary.hidden = true;
    els.grid.innerHTML = "";
    els.emptyState.hidden = true;
    els.placeholder.hidden = false;
    els.printBtn.disabled = true;
    els.exportBtn.disabled = true;
    return;
  }
  els.placeholder.hidden = true;
  els.emptyState.hidden = true;
  els.errorBox.hidden = true;
  showLoaderSoon();
  els.grid.innerHTML = "";
  if (currentAbort) currentAbort.abort();
  currentAbort = new AbortController();
  try {
    const resp = await fetch(`/api/schedule?${scheduleQuery()}`, { signal: currentAbort.signal });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `Ошибка сервера (${resp.status})`);
    }
    const data = await resp.json();
    hideLoader();
    renderSchedule(data);
  } catch (e) {
    if (e.name === "AbortError") return;
    hideLoader();
    els.summary.hidden = true;
    els.errorBox.textContent = `Не удалось загрузить расписание: ${e.message}`;
    els.errorBox.hidden = false;
    els.printBtn.disabled = true;
    els.exportBtn.disabled = true;
  }
}

/* ---------------- запоминание последнего выбора (в этом браузере) ---------------- */
const PREFS_KEY = "schedule.prefs.v1";
function loadPrefs() {
  try { return JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") || {}; } catch (_) { return {}; }
}
function savePrefs() {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify({
      mode: MODE, teacher: els.teacherSelect.value, group: els.groupSelect.value, room: els.roomSelect.value, nowSelf: els.nowSelf.checked,
      groupOff: [...GROUP_OFF],
    }));
  } catch (_) { /* хранилище недоступно (приватный режим, iframe) — просто не запоминаем */ }
}

function syncUrl() {
  try {
    const p = new URLSearchParams();
    const cur = new URLSearchParams(location.search);
    if (MODE === "group" || MODE === "room" || MODE === "now") p.set("mode", MODE);
    const v = entityValue();
    if (v) p.set(MODE === "teacher" ? "teacher" : MODE === "group" ? "group" : "room", v);
    if (MODE !== "now" && els.weekSelect.value) p.set("week", els.weekSelect.value);
    for (const k of ["date", "time"]) if (cur.get(k)) p.set(k, cur.get(k));   // служебные параметры проверки «Сейчас»
    const qs = p.toString();
    history.replaceState(null, "", qs ? `?${qs}` : location.pathname);
  } catch (_) { /* iframe с ограничениями */ }
  savePrefs();
}

function onEntityChange() { fillWeeks(els.weekSelect.value); loadSchedule(); }
function onWeekChange() { updateWeekHint(); loadSchedule(); }

/* ---------------- статусы файлов ---------------- */
async function loadSchedules() {
  const resp = await fetch("/api/schedules");
  if (!resp.ok) throw new Error(`Ошибка сервера (${resp.status})`);
  SCHEDULES = await resp.json();
}

/* загрузка объединённых данных; preserve — сохранить выбор препода/группы/недели */
async function loadMeta(preserve) {
  const prevTeacher = els.teacherSelect.value;
  const prevGroup = els.groupSelect.value;
  const prevRoom = els.roomSelect.value;
  const prevWeek = els.weekSelect.value;
  const resp = await fetch("/api/meta");
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({}));
    throw new Error(err.detail || `Ошибка сервера (${resp.status})`);
  }
  META = await resp.json();
  const shorts = META.files.map((f) => f.short);
  els.sourceFile.textContent = shorts.length > 1
    ? shorts.join(" + ")
    : (shorts[0] || "—");
  const nFiles = META.files.length;
  els.footerInfo.textContent =
    `Источники: ${META.files.map((f) => f.title).join(" + ")} (${nFiles} ${plural(nFiles, "файл", "файла", "файлов")}) · ` +
    `недель: ${META.weeks.length} · преподавателей: ${META.teachers.length} · групп: ${META.groups.length}. ` +
    `Данные обновляются автоматически при изменении файлов на сервере.`;
  fillTeachers();
  fillGroups();
  renderSourceStatus();
  if (preserve) {
    if (prevTeacher && teacherByName(prevTeacher)) els.teacherSelect.value = prevTeacher;
    if (prevGroup && groupByCode(prevGroup)) els.groupSelect.value = prevGroup;
    if (prevRoom && META.rooms.some((r) => r.name === prevRoom)) els.roomSelect.value = prevRoom;
  }
  fillRooms(preserve ? prevRoom : undefined);
  const keepWeek = preserve && prevWeek && weekById(prevWeek) ? prevWeek : null;
  fillWeeks(keepWeek);
}

/* ---------------- опрос обновлений ---------------- */
async function pollUpdates() {
  try {
    const resp = await fetch("/api/schedules");
    if (!resp.ok) return;
    const list = await resp.json();
    SCHEDULES = list;
    // файл изменился, если у любого из них сменился revision
    const changed = list.some((s) => {
      const old = META && META.files && META.files.find((f) => f.key === s.key);
      return old && old.revision && s.revision && old.revision !== s.revision;
    });
    if (changed) {
      await loadMeta(true);
      if (MODE === "now") await loadNow(true);
      else if (entityValue()) await loadSchedule();
      const names = list.map((s) => s.title).join(", ");
      showToast(`🔄 Файлы расписания обновились на сервере (${names}) — данные перезагружены`);
    } else {
      renderSourceStatus();
    }
  } catch (_) { /* сеть моргнула — попробуем в следующий раз */ }
}

/* ---------------- инициализация ---------------- */
async function init() {
  try {
    await loadSchedules();
  } catch (e) {
    els.errorBox.textContent = `Не удалось загрузить статусы файлов: ${e.message}. Проверьте, что сервер запущен.`;
    els.errorBox.hidden = false;
    els.placeholder.hidden = true;
    return;
  }
  if (!SCHEDULES.length) {
    els.errorBox.textContent = "Нет настроенных расписаний. Проверьте config.yaml.";
    els.errorBox.hidden = false;
    els.placeholder.hidden = true;
    return;
  }

  try {
    await loadMeta(false);
  } catch (e) {
    els.errorBox.textContent = `Не удалось загрузить данные расписания: ${e.message}`;
    els.errorBox.hidden = false;
    els.placeholder.hidden = true;
    return;
  }

  const params = new URLSearchParams(location.search);
  const pWeek = params.get("week");
  // ссылка с параметрами важнее сохранённого выбора; иначе берём то, что человек выбирал в прошлый раз
  const fromUrl = ["mode", "teacher", "group", "room"].some((k) => params.has(k));
  const prefs = loadPrefs();
  GROUP_OFF = new Set(Array.isArray(prefs.groupOff) ? prefs.groupOff : []);
  const src = fromUrl ? { mode: params.get("mode"), teacher: params.get("teacher"), group: params.get("group"), room: params.get("room") } : prefs;
  const teacherOk = !!(src.teacher && teacherByName(src.teacher));
  const groupOk = !!(src.group && groupByCode(src.group));
  const roomOk = !!(src.room && META.rooms.some((r) => r.name === src.room));
  if (teacherOk) els.teacherSelect.value = src.teacher;
  if (groupOk) { fillGroups(src.group); els.groupSelect.value = src.group; }
  fillRooms(roomOk ? src.room : undefined);
  if (roomOk) els.roomSelect.value = src.room;
  els.nowSelf.checked = !!prefs.nowSelf;
  let mode = src.mode;
  if (!["teacher", "group", "room", "now"].includes(mode)) mode = roomOk && !teacherOk && !groupOk ? "room" : groupOk && !teacherOk ? "group" : "teacher";
  setMode(mode, true);
  fillWeeks(pWeek && weekById(pWeek) ? pWeek : null);
  syncUrl();

  els.teacherSearch.addEventListener("input", filterTeachers);
  els.teacherSelect.addEventListener("change", onEntityChange);
  els.groupSelect.addEventListener("change", onEntityChange);
  els.roomSelect.addEventListener("change", onEntityChange);
  els.weekSelect.addEventListener("change", onWeekChange);
  els.modeTeacher.addEventListener("click", () => setMode("teacher"));
  els.modeGroup.addEventListener("click", () => setMode("group"));
  els.modeRoom.addEventListener("click", () => setMode("room"));
  els.modeNow.addEventListener("click", () => { setMode("now"); syncUrl(); });
  els.sourceStatus.addEventListener("change", (e) => {
    const cb = e.target.closest("input[data-src]");
    if (!cb) return;
    if (cb.checked) GROUP_OFF.delete(cb.dataset.src); else GROUP_OFF.add(cb.dataset.src);
    if (SCHEDULES.every((s2) => GROUP_OFF.has(s2.key))) {          // нельзя отключить все файлы — список групп стал бы пустым
      GROUP_OFF.delete(cb.dataset.src); showToast("Должен остаться выбранным хотя бы один файл");
    }
    renderSourceStatus(); fillGroups(); savePrefs();
  });
  els.nowSearch.addEventListener("input", renderNow);
  els.nowSelf.addEventListener("change", () => { renderNow(); savePrefs(); });
  setInterval(() => { if (MODE === "now" && !document.hidden) loadNow(true); }, NOW_REFRESH_MS);
  document.addEventListener("visibilitychange", () => { if (MODE === "now" && !document.hidden) loadNow(true); });
  els.printBtn.addEventListener("click", () => window.print());
  els.exportBtn.addEventListener("click", () => { if (exportUrl) location.assign(exportUrl); });

  if (MODE === "now") loadNow();
  else if (entityValue()) loadSchedule();
  setInterval(pollUpdates, POLL_MS);
}

init();
