"""Универсальный парсер расписаний .xlsx. Никаких знаний о конкретных файлах: всё — в профиле (YAML).
Результат: недели, занятия (с адресами ячеек), проблемы разбора (issues)."""
import datetime as dt, re, statistics
from collections import defaultdict, Counter
import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter as L, column_index_from_string as CI
from .grammar import Grammar, norm_text
from .profile import variants as profile_variants
from .semester import Calendar

ENGINE_VERSION = '2.3.0'
WEEKDAYS = ['понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье']
WD_SHORT = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс']
MONTHS = {m: i + 1 for i, m in enumerate(['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля',
                                          'августа', 'сентября', 'октября', 'ноября', 'декабря'])}

def clean(v):
    if v is None: return None
    if isinstance(v, str):
        v = v.replace('\xa0', ' ').strip()
        if not v or (v.startswith('#') and v.endswith(('!', '?'))): return None
    return v

def txt(v):
    v = clean(v)
    if v is None: return ''
    if isinstance(v, float) and v.is_integer(): v = int(v)
    return str(v)

def as_date(v):
    v = clean(v)
    if isinstance(v, dt.datetime): return v.date()
    if isinstance(v, dt.date): return v
    if isinstance(v, str):
        m = re.search(r'(\d{1,2})\.(\d{1,2})\.(\d{2,4})', v)
        if m:
            y = int(m[3]); y += 2000 if y < 100 else 0
            try: return dt.date(y, int(m[2]), int(m[1]))
            except ValueError: return None
        m = re.search(r'(\d{1,2})\s+([а-я]+)\s+(\d{4})', v.lower())
        if m and m[2] in MONTHS:
            return dt.date(int(m[3]), MONTHS[m[2]], int(m[1]))
    return None

def weekday_of(s):
    s = txt(s).lower().strip()
    for i, n in enumerate(WEEKDAYS):
        if s == n or s == WD_SHORT[i] or (len(s) > 3 and s.startswith(n[:5])): return i
    return None

def monday(d): return d - dt.timedelta(days=d.weekday())
def sept1_monday(y): return monday(dt.date(y, 9, 1))

def area(ws, spec):
    return [c for row in ws[spec] for c in row] if ':' in spec else [ws[spec]]

class Issue(dict):
    pass

class Sheet:
    """Вспомогательная обёртка: значения с учётом объединённых ячеек."""
    def __init__(self, ws):
        self.ws = ws
        self.anchor = {}
        for m in ws.merged_cells.ranges:
            self.anchor[(m.min_row, m.min_col)] = m
    def v(self, r, c):
        cell = self.ws.cell(r, c)
        return None if isinstance(cell, MergedCell) else clean(cell.value)
    def t(self, r, c): return txt(self.v(r, c))
    def link(self, r, c):
        """Внешняя гиперссылка ячейки (http/https/mailto) или None. Внутренние переходы по книге игнорируются."""
        cell = self.ws.cell(r, c)
        if isinstance(cell, MergedCell) or cell.hyperlink is None: return None
        u = (cell.hyperlink.target or '').strip()
        return u if re.match(r'(https?://|mailto:)', u, re.I) else None
    @property
    def max_row(self): return self.ws.max_row
    @property
    def max_col(self): return self.ws.max_column

# ------------------------------------------------------------------ шапка / группы / слоты
def col(spec): return CI(spec) if isinstance(spec, str) else spec

def find_header(sh, lay):
    """Строка шапки («Пара»): колонка из layout.header.col или первая подходящая из layout.header.cols."""
    h = lay['header']; cols = [col(c) for c in (h.get('cols') or [h['col']])]; rx = re.compile(h['regex'])
    for r in range(h['rows'][0], min(h['rows'][1], sh.max_row) + 1):
        for c in cols:
            if rx.search(sh.t(r, c)): return r, c
    return None

def layout_cols(lay, hc):
    """(колонка номера пары, колонка времени, колонка дня или None). 'auto' — по найденной шапке: время правее пары, день левее."""
    lc = hc if lay.get('label_col', 'auto') in (None, 'auto') else col(lay['label_col'])
    tc = lc + 1 if lay.get('time_col', 'auto') in (None, 'auto') else col(lay['time_col'])
    d = lay.get('day_col', 'A')
    dc = (lc - 1 if lc > 1 else None) if d == 'auto' else (None if d in (None, 'none') else col(d))
    return lc, tc, dc

def day_starts(sh, hdr, dc):
    """Раскладка «по дням»: строка дня начинается с дня недели (пн…вс) в колонке дня, дата — в одной из двух следующих строк."""
    out = []
    if not dc: return out
    for r in range(hdr + 1, sh.max_row + 1):
        wd = weekday_of(sh.t(r, dc))
        if wd is None: continue
        date = next((d for d in (as_date(sh.v(rr, dc)) for rr in (r + 1, r + 2)) if d), None)
        if date: out.append((r, wd, date))
    return out

def detect_variant(sh, V):
    """Подходит ли лист под раскладку — по содержимому, а не по названию листа."""
    lay = V['layout']; kind = lay['kind']
    if kind == 'time_blocks':
        rx = re.compile(V['groups']['header_regex'])
        return any(sum(1 for c in range(1, sh.max_col + 1) if rx.search(sh.t(r, c))) >= 3 for r in range(1, min(sh.max_row, 30) + 1))
    found = find_header(sh, lay)
    if not found: return False
    hdr, hc = found; lc, tc, dc = layout_cols(lay, hc)
    if kind == 'numbered_rows':
        return any(re.fullmatch(r'\s*[1-9]\s*', sh.t(r, lc)) for r in range(hdr + 1, sh.max_row + 1))
    if kind == 'day_rows':
        return len(day_starts(sh, hdr, dc)) >= 1
    return False

def parse_clock(v):
    h, m = str(v).replace('.', ':').split(':')
    return int(h) * 60 + int(m)

def find_groups_numbered(sh, prof, hdr, lc=None):
    """Группы в строке шапки; область ограничена правой копией колонки «Пара» (mirror)."""
    rx = re.compile(prof['groups']['regex'])
    prog = re.compile(prof['groups'].get('program', r'\(([^)]+)\)'))
    lc = lc if lc is not None else col(prof['layout']['label_col'])
    mirror = None
    mh = prof['layout'].get('mirror_header')
    if mh:
        for c in range(lc + 1, sh.max_col + 1):
            if sh.t(hdr, c) == mh: mirror = c; break
    groups = {}
    for c in range(lc + 2, (mirror or sh.max_col + 1)):
        t = sh.t(hdr, c)
        m = rx.search(t)
        if m:
            pm = prog.search(t.replace('\n', ' '))
            groups[c] = dict(code=m['code'], program=pm.group(1).strip() if pm else None)
    return groups, mirror

def parse_hhmm(s, prof=None):
    m = re.search(r'(\d{1,2})[:.]?(\d{2})\s*[-–—]\s*(\d{1,2})[:.]?(\d{2})', s)
    return (int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])) if m else None

def slots_numbered(sh, prof, hdr, mirror, issues, sheet, lc, tc, dc):
    lay = prof['layout']
    defaults = [parse_hhmm(x) for x in prof['pair_times']]
    rows = []
    for r in range(hdr + 1, sh.max_row + 1):
        n, tcol, dcol = None, tc, dc
        for lcol, tcol_, dcol_ in ((lc, tc, dc), (mirror, (mirror + 1) if mirror else None, (mirror - 1) if mirror else None)):
            if not lcol: continue
            m = re.fullmatch(r'\s*([1-9])\s*', sh.t(r, lcol))
            if m: n, tcol, dcol = int(m[1]), tcol_, dcol_; break
        if n: rows.append((r, n, tcol, dcol))
    if not rows:
        issues.append(Issue(severity='error', code='no_slots', sheet=sheet, cell='', message='Не найдены строки пар')); return []
    slots, day, prev = [], -1, 99
    day_start = []
    for i, (r, n, tcol, dcol) in enumerate(rows):
        if n <= prev: day += 1; day_start.append(i)
        prev = n
        r1 = rows[i + 1][0] - 1 if i + 1 < len(rows) else None
        std = parse_hhmm(sh.t(r, tcol)) if tcol else None
        if not std and n - 1 < len(defaults): std = defaults[n - 1]
        slots.append(dict(day=day, no=n, r0=r, r1=r1, std=std, date=None, dcol=dcol))
    hs = [s['r1'] - s['r0'] + 1 for s in slots if s['r1']]
    h = int(statistics.median(hs)) if hs else 3
    if slots[-1]['r1'] is None: slots[-1]['r1'] = min(sh.max_row, slots[-1]['r0'] + h - 1)
    # дата / день недели каждого дня: из колонки дня внутри диапазона строк дня
    by_day = defaultdict(list)
    for s in slots: by_day[s['day']].append(s)
    prev_wd = -1
    for d, ss in sorted(by_day.items()):
        r0, r1 = ss[0]['r0'], ss[-1]['r1']
        date, wd = None, None
        for r in range(r0, r1 + 1):
            for dcol in {s['dcol'] for s in ss}:
                if not dcol: continue
                v = sh.v(r, dcol)
                date = date or as_date(v) if not isinstance(v, str) or re.search(r'\d', v) else date
                if wd is None and isinstance(v, str): wd = weekday_of(v)
        if date and wd is not None and date.weekday() != wd:
            issues.append(Issue(severity='warn', code='day_name_date_mismatch', sheet=sheet, cell=f'{L(ss[0]["dcol"] or 1)}{r0}',
                                message=f'День недели в файле не совпадает с датой {date:%d.%m.%Y}'))
        if date: wd_final = date.weekday()
        elif wd is not None: wd_final = wd
        else: wd_final = prev_wd + 1
        for s in ss: s['wd'], s['date'] = wd_final, date
        prev_wd = wd_final
    return slots

def slots_day_rows(sh, V, hdr, dc, issues, sheet):
    """Лист сессии: строка на день (день недели + дата), в колонках групп — название / преподаватель / аудитория (3 строки).
    Время — внутри текста ячейки. На листе может быть несколько недель: недели определяются по датам."""
    starts = day_starts(sh, hdr, dc)
    if not starts:
        issues.append(Issue(severity='error', code='no_slots', sheet=sheet, cell='', message='Не найдены строки дней')); return []
    maxb = V.get('max_block_rows', 6)
    slots = []
    for i, (r, wd, date) in enumerate(starts):
        nxt = starts[i + 1][0] if i + 1 < len(starts) else sh.max_row + 1
        if date.weekday() != wd:
            issues.append(Issue(severity='warn', code='day_name_date_mismatch', sheet=sheet, cell=f'{L(dc)}{r}',
                                message=f'День недели «{sh.t(r, dc)}» не совпадает с датой {date:%d.%m.%Y}'))
        slots.append(dict(day=i, no=None, r0=r, r1=min(nxt - 1, r + maxb - 1), std=None, labels=None, date=date, wd=date.weekday()))
    return slots

def slots_time_blocks(sh, prof, issues, sheet):
    lay = prof['layout']
    lab_cols = [col(c) for c in lay['time_label_cols']]
    lab_rx = re.compile(lay['label_regex'])
    nc, dtc = col(lay['day_row']['name_col']), col(lay['day_row']['date_col'])
    hdr_rx = re.compile(prof['groups']['header_regex'])
    groups, hdr_rows = {}, []
    for r in range(1, sh.max_row + 1):
        hits = {c: hdr_rx.search(sh.t(r, c)) for c in range(1, sh.max_col + 1)}
        hits = {c: m for c, m in hits.items() if m}
        if len(hits) >= 3:
            hdr_rows.append(r)
            if not groups: groups = {c: dict(code=m['code'], program=None) for c, m in hits.items()}
    if not groups:
        issues.append(Issue(severity='error', code='no_groups', sheet=sheet, cell='', message='Не найдена шапка групп')); return [], {}
    day_rows = []
    for r in range(1, sh.max_row + 1):
        wd = weekday_of(sh.t(r, nc)); d = as_date(sh.v(r, dtc))
        if wd is not None and d: day_rows.append((r, d, wd))
    label_rows = [r for r in range(1, sh.max_row + 1) if any(lab_rx.match(sh.t(r, c)) for c in lab_cols)]
    bounds = sorted(set(hdr_rows) | {r for r, _, _ in day_rows} | set(label_rows))
    wide = {r for (r, c0), m in sh.anchor.items() if m.max_col - m.min_col >= 5 and r not in hdr_rows}
    slots = []
    for i, r in enumerate(label_rows):
        nxt = [b for b in bounds if b > r] + [x for x in wide if x > r]
        r1 = min(min(nxt) - 1 if nxt else sh.max_row, r + prof['max_block_rows'] - 1)
        drow = [(rr, d, wd) for rr, d, wd in day_rows if rr <= r]
        rr_, d_, wd_ = drow[-1] if drow else (None, None, None)
        labels = {c: parse_hhmm(sh.t(r, c)) for c in lab_cols if lab_rx.match(sh.t(r, c))}
        no_ = 1 + sum(1 for x in slots if x['day_row'] == rr_)
        slots.append(dict(day=len(drow) - 1, no=no_, r0=r, r1=r1, std=None, date=d_, wd=wd_, day_row=rr_,
                          implied_monday=(d_ - dt.timedelta(days=wd_)) if d_ else None, labels=labels))
    return slots, groups

def slot_time(slot, c, end=False):
    if slot.get('labels') is not None and slot.get('std') is None:
        cands = [lc for lc in slot['labels'] if lc < c] or list(slot['labels'])
        tm = slot['labels'][max(cands)] if cands else None
    else:
        tm = slot['std']
    return None if tm is None else tm[1 if end else 0]

# ------------------------------------------------------------------ неделя
def _cell_text_for_join(cell):
    if isinstance(cell, MergedCell) or cell.value is None: return ''
    v = cell.value
    if isinstance(v, (dt.datetime, dt.date)): return (v.date() if isinstance(v, dt.datetime) else v).strftime('%d.%m.%y')
    return txt(v)

def week_info(sh, prof, slots, sheet, issues, cal=None):
    ws = sh.ws
    cal = cal or Calendar()
    cands = {}
    for st in prof['week']['start']:
        try:
            if 'cell' in st:
                d = as_date(sh.v(ws[st['cell']].row, ws[st['cell']].column))
                if d: cands['cell'] = monday(d)
            elif 'text' in st:
                rx = re.compile(st['text']['regex'])
                cells = area(ws, st['text']['cells'])
                texts = [' '.join(_cell_text_for_join(c) for c in cells)] if st['text'].get('join') else [_cell_text_for_join(c) for c in cells]
                for t in texts:
                    m = rx.search(t)
                    if m:
                        y = int(m['y']); y += 2000 if y < 100 else 0
                        cands['text'] = monday(dt.date(y, int(m['m']), int(m['d']))); break
            elif 'sheet_name' in st:
                m = re.search(st['sheet_name'], sheet)
                if m:
                    y = int(m['y']); y += 2000 if y < 100 else 0
                    cands['sheet_name'] = monday(dt.date(y, int(m['m']), int(m['d'])))
            elif 'week_number' in st:
                wn = st['week_number']
                n = txt(ws[wn['cell']].value)
                if re.fullmatch(r'\d+', n):
                    if cal.configured:                        # календарь из config.yaml: номер недели → дата
                        cands['week_number'] = cal.monday_of(int(n))
                    else:                                     # прежнее правило: неделя 1 — понедельник до 1 сентября
                        ym = None
                        for cell in area(ws, wn['year_regex']['cells']):
                            ym = ym or re.search(wn['year_regex']['regex'], txt(cell.value) if not isinstance(cell, MergedCell) else '')
                        if ym: cands['week_number'] = sept1_monday(int(ym[1])) + dt.timedelta(weeks=int(n) - 1)
            elif st.get('day_dates'):
                from collections import Counter
                imp = {s_['day_row']: s_['implied_monday'] for s_ in slots if s_.get('implied_monday')}
                if imp:
                    top = Counter(imp.values()).most_common(1)[0][0]
                    cands['day_dates'] = top
                    for rr, m_ in imp.items():
                        if m_ != top:
                            sl = next(x for x in slots if x['day_row'] == rr)
                            issues.append(Issue(severity='warn', code='day_date_mismatch', sheet=sheet, cell=f'B{rr}',
                                message=f"Дата дня {sl['date']:%d.%m.%Y} не совпадает с неделей (ожидалась {top + dt.timedelta(days=sl['wd']):%d.%m.%Y} по дню недели) — использована ожидаемая"))
        except Exception as e:
            issues.append(Issue(severity='warn', code='week_strategy_failed', sheet=sheet, cell='', message=str(e)))
    if not cands:
        issues.append(Issue(severity='error', code='no_week_date', sheet=sheet, cell='', message='Не удалось определить дату недели')); return None, None, None, None
    if len(set(cands.values())) > 1:
        issues.append(Issue(severity='warn', code='week_date_mismatch', sheet=sheet, cell='',
                            message='Даты недели по разным признакам расходятся: ' + ', '.join(f'{k}={v}' for k, v in cands.items())))
    order = []                                                # приоритет — порядок стратегий в профиле
    for st in prof['week']['start']:
        order.append('cell' if 'cell' in st else 'text' if 'text' in st else 'sheet_name' if 'sheet_name' in st
                     else 'week_number' if 'week_number' in st else 'day_dates')
    src = next(k for k in order if k in cands)
    start = cands[src]
    # номер недели и чётность
    par_mode = prof['week'].get('parity', 'none')
    number = None
    if par_mode == 'week_number':
        n = txt(ws[prof['week']['number_cell']].value)
        number = int(n) if re.fullmatch(r'\d+', n) else None
    if number is None and par_mode in ('week_number', 'week_date'):
        number = (cal.number(start) if cal.configured else None) or (start - sept1_monday(start.year if start.month >= 9 else start.year - 1)).days // 7 + 1
    parity = None if par_mode == 'none' or number is None else ('odd' if number % 2 else 'even')
    return start, number, parity, src

# ------------------------------------------------------------------ регионы ячеек
def _cell_fill_rgb(cell):
    """Явная сплошная RGB-заливка ячейки; ошибки/темы/индексы не влияют на разбор."""
    try:
        fill = cell.fill
        if fill.fill_type != 'solid' or not fill.fgColor or fill.fgColor.type != 'rgb':
            return None
        rgb = str(fill.fgColor.rgb or '')[-6:].upper()
        if not re.fullmatch(r'[0-9A-F]{6}', rgb) or rgb == 'FFFFFF':
            return None
        return '#' + rgb
    except Exception:
        return None

def _region_fill_color(sh, c0, c1, r0, r1):
    """Самый частый непустой цвет заливки в прямоугольнике ячеек занятия."""
    colors = [_cell_fill_rgb(sh.ws.cell(r, c))
              for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)]
    colors = [x for x in colors if x]
    return Counter(colors).most_common(1)[0][0] if colors else None

def regions(sh, slots, group_cols):
    row_slot = {}
    for i, s in enumerate(slots):
        for r in range(s['r0'], s['r1'] + 1): row_slot[r] = i
    consumed, out = set(), []
    for si, s in enumerate(slots):
        for c in group_cols:
            if (si, c) in consumed: continue
            cells = [(r, c) for r in range(s['r0'], s['r1'] + 1) if sh.v(r, c) is not None]
            if not cells: continue
            c0, c1, end = c, c, s['r1']
            for (r, cc) in cells:
                m = sh.anchor.get((r, cc))
                if m: c1 = max(c1, m.max_col); end = max(end, m.max_row)
            ei = row_slot.get(end, si) if end <= slots[-1]['r1'] else len(slots) - 1
            ei = max(ei, si)
            rmax = slots[ei]['r1']
            lines, addr_rows, hl = [], [], []
            for r in range(s['r0'], rmax + 1):
                prev = None
                for cc in range(c0, c1 + 1):
                    v = sh.v(r, cc)
                    if v is None: continue
                    u = sh.link(r, cc)
                    if u and u not in [h['url'] for h in hl]:
                        hl.append(dict(url=u, text=' '.join(str(v).split())[:160]))
                    for ln in str(v).replace('\r', '').split('\n'):
                        ln = re.sub(r'[ \t]+', ' ', ln).strip()
                        if ln and ln != prev: lines.append(ln); prev = ln
                    addr_rows.append(r)
            for k in range(si, ei + 1):
                for cc in range(c0, c1 + 1): consumed.add((k, cc))
            if lines:
                out.append(dict(si=si, ei=ei, c0=c0, c1=c1, lines=lines, links=hl,
                                cells=f"{L(c0)}{min(addr_rows)}:{L(c1)}{max(addr_rows)}",
                                fill_color=_region_fill_color(sh, c0, c1, min(addr_rows), max(addr_rows))))
    return out

# ------------------------------------------------------------------ основной разбор
def _has_content(ws):
    return ws.max_row > 1 or ws.max_column > 1

def parse_workbook(path, prof, sheets_filter=None, calendar=None):
    """Разбор xlsx по профилю. Для каждого листа выбирается первая подходящая раскладка (variants) — по содержимому;
    лист, не подошедший ни под одну, не пропадает молча, а попадает в проблемы разбора (sheet_skipped)."""
    cal = calendar or Calendar()
    vs = profile_variants(prof)
    G = Grammar(prof['grammar'])
    wb = openpyxl.load_workbook(path, data_only=True)
    issues, lessons, weeks, stats = [], [], {}, defaultdict(int)
    for ws in wb.worksheets:
        name = ws.title
        if sheets_filter and name not in sheets_filter: continue
        sh = Sheet(ws)
        V = next((v for v in vs if re.search(v['sheets']['include'], name) and detect_variant(sh, v)), None)
        if V is None:
            if _has_content(ws):
                issues.append(Issue(severity='info', code='sheet_skipped', sheet=name, cell='',
                                    message='Лист не подошёл ни под одну раскладку профиля — пропущен'))
            continue
        iss = []
        try:
            res = _parse_sheet(sh, V, G, name, iss, cal)
        except Exception as e:                               # изоляция ошибок по листам
            iss.append(Issue(severity='error', code='sheet_failed', sheet=name, cell='', message=f'{type(e).__name__}: {e}'))
            res = None
        issues += iss
        if not res: stats['sheets_failed'] += 1; continue
        for wk, ls in res:
            if wk['start'] in weeks:
                w0 = weeks[wk['start']]; w0['sheets'] += [x for x in wk['sheets'] if x not in w0['sheets']]
                w0['groups'] = sorted(set(w0['groups']) | set(wk['groups']))
                for k_, v_ in wk['group_info'].items():
                    if not w0['group_info'].get(k_): w0['group_info'][k_] = v_
                w0['notices'] += [n for n in wk['notices'] if n not in w0['notices']]
                w0['approx'] = w0['approx'] and wk['approx']
            else:
                weeks[wk['start']] = wk
            lessons += ls
        stats['sheets_ok'] += 1
    for l in lessons: stats['kind_' + l['kind']] += 1
    for i in issues: stats['issue_' + i['code']] += 1
    return dict(weeks=sorted(weeks.values(), key=lambda w: w['start']), lessons=lessons, issues=issues, stats=dict(stats),
                profile=prof['id'])

def _parse_sheet(sh, prof, G, name, issues, cal=None):
    """→ [(неделя, занятия)]: обычно одна неделя; на листе сессии «по дням» их может быть несколько (определяются по датам)."""
    cal = cal or Calendar()
    lay = prof['layout']; kind = lay['kind']
    if kind in ('numbered_rows', 'day_rows'):
        found = find_header(sh, lay)
        if not found:
            issues.append(Issue(severity='error', code='no_header', sheet=name, cell='', message='Не найдена строка шапки')); return None
        hdr, hc = found
        lc, tc, dc = layout_cols(lay, hc)
        groups, mirror = find_groups_numbered(sh, prof, hdr, lc)
        if not groups:
            issues.append(Issue(severity='error', code='no_groups', sheet=name, cell='', message='В шапке нет групп')); return None
        slots = (slots_numbered(sh, prof, hdr, mirror, issues, name, lc, tc, dc) if kind == 'numbered_rows'
                 else slots_day_rows(sh, prof, hdr, dc, issues, name))
    else:
        slots, groups = slots_time_blocks(sh, prof, issues, name)
    if not slots: return None
    notices = collect_notices(sh, prof, slots, name, issues)
    gi = {}
    for g in groups.values():
        if g['code'] not in gi or (not gi[g['code']] and g.get('program')): gi[g['code']] = g.get('program')

    def make_wk(start, number, parity_, dsrc):
        year = start.year if start.month >= 9 else start.year - 1
        by_cal = cal.number(start) if cal.configured else None            # неделя вне всех семестров календаря → прежнее правило
        shown = by_cal if by_cal is not None else (number if number is not None else (start - sept1_monday(year)).days // 7 + 1)
        return dict(start=start, number=shown, parity=parity_, display_parity='odd' if shown % 2 else 'even',
                    year=f'{year}/{year + 1}', approx=(dsrc == 'week_number' and not cal.configured), date_source=dsrc,
                    notices=list(notices), sheets=[name], groups=sorted(gi), group_info=dict(gi))

    weeks, parity, start = {}, None, None
    if kind == 'day_rows':                                    # недели создаются по датам дней
        pass
    else:
        start, number, parity, dsrc = week_info(sh, prof, slots, name, issues, cal)
        if start is None: return None
        weeks[start] = make_wk(start, number, parity, dsrc)

    # 1) ячейки -> элементы
    flows = {}
    for rg in regions(sh, slots, sorted(groups)):
        s0 = slots[rg['si']]
        if s0.get('wd') is None: continue
        segs = G.split_parity(rg['lines'])
        for par, seg in segs:
            segn = norm_text(seg)
            for pi, it in enumerate(G.analyze_cell(seg, par)):
                it['hyperlinks'] = [h for h in rg['links'] if len(segs) == 1 or norm_text([h['text']]) in segn]
                if it['kind'] == 'calendar': continue
                if it['kind'] == 'note':
                    issues.append(Issue(severity='info', code='note', sheet=name, cell=rg['cells'], message=it['raw'][:120].replace('\n', ' / '), raw=it['raw']))
                    continue
                grp = sorted({groups[c]['code'] for c in groups if rg['c0'] <= c <= rg['c1']})
                k = (s0['day'], rg['si'], rg['ei'], par, pi, norm_text(it['raw'].split('\n')) if pi else segn)
                if k in flows:                                # тот же текст в соседних колонках → один поток
                    f = flows[k]; f['groups'] = sorted(set(f['groups']) | set(grp)); f['cells'] += ' + ' + rg['cells']; f['c0'] = min(f['c0'], rg['c0']);
                    if rg.get('fill_color'): f['fill_colors'].append(rg['fill_color'])
                    for h in it['hyperlinks']:
                        if h['url'] not in [x['url'] for x in f['it']['hyperlinks']]: f['it']['hyperlinks'].append(h)
                else:
                    flows[k] = dict(si=rg['si'], ei=rg['ei'], c0=rg['c0'], day=s0['day'], par=par, it=it, groups=grp, cells=rg['cells'],
                                    fill_colors=[rg['fill_color']] if rg.get('fill_color') else [])
    # 2) склейка соседних пар одного занятия
    items = sorted(flows.values(), key=lambda f: (f['day'], tuple(f['groups']), f['par'] or '', f['si']))
    merged = []
    for f in items:
        p = merged[-1] if merged else None
        if prof.get('glue_adjacent', True) and p and _can_glue(p, f):
            _glue(p, f)
        else:
            merged.append(f)
    # 3) время, дата, активность
    out = []
    for f in merged:
        it, s0, s1 = f['it'], slots[f['si']], slots[f['ei']]
        date = s0['date'] if kind == 'day_rows' else start + dt.timedelta(days=s0['wd'])
        ws_ = monday(date)
        if ws_ not in weeks: weeks[ws_] = make_wk(ws_, None, None, 'dates')
        a0, b0 = slot_time(s0, f['c0']), slot_time(s1, f['c0'], end=True)
        if it['t_range']: a, b, tsrc = it['t_range'][0], it['t_range'][1], 'range'
        elif it['t_start'] is not None:
            a = it['t_start']; b = b0 if (b0 and b0 > a) else a + int(lay.get('default_minutes', prof['grammar']['default_lesson_minutes'])); tsrc = 'start'
        elif a0 is not None: a, b, tsrc = a0, b0, 'slot'
        elif lay.get('default_start'):                       # в листе сессии время указано не у всех — берём время по умолчанию из профиля
            a = parse_clock(lay['default_start']); b = a + int(lay.get('default_minutes', prof['grammar']['default_lesson_minutes'])); tsrc = 'default'
            if it['kind'] == 'lesson':
                issues.append(Issue(severity='warn', code='time_default', sheet=name, cell=f['cells'],
                                    message=f"Время не указано в ячейке — принято {lay['default_start']}: {it['subject'][:60]}", raw=it['raw']))
        else:
            issues.append(Issue(severity='error', code='no_time', sheet=name, cell=f['cells'], message='Не определено время', raw=it['raw'])); continue
        cancelled = it['cancelled']
        if cancelled and it['cancel_date']:
            cd = as_date(it['cancel_date'])
            if cd and cd != date:
                cancelled = False
                issues.append(Issue(severity='warn', code='cancel_date_mismatch', sheet=name, cell=f['cells'],
                                    message=f"«Отменяется {it['cancel_date']}», а занятие в {date:%d.%m.%Y}", raw=it['raw']))
        reason = None
        par_ok = (f['par'] is None) or (parity is None) or (f['par'] == parity)
        if not par_ok: reason = 'другая чётность недели'
        if it['d_moved']: reason = f"перенесено на {it['d_moved']:%d.%m.%Y}"
        if it['d_only'] and not any((x == date) if isinstance(x, dt.date) else (x == (date.day, date.month)) for x in it['d_only']):
            reason = reason or 'только ' + ', '.join(x.strftime('%d.%m') if isinstance(x, dt.date) else f'{x[0]:02d}.{x[1]:02d}' for x in it['d_only'])
        if it['d_from'] and date < it['d_from']: reason = reason or f"с {it['d_from']:%d.%m.%Y}"
        if it['d_until'] and date > it['d_until']: reason = reason or f"до {it['d_until']:%d.%m.%Y}"
        active = reason is None
        les = dict(sheet=name, cells=f['cells'], week_start=ws_, date=date, day=date.weekday(), start_min=a, end_min=b, time_src=tsrc,
                   slot_from=s0.get('no'), slot_to=s1.get('no'), kind=it['kind'], subject=it['subject'], ltype=it['ltype'],
                   teachers=it['teachers'], teacher_keys=it['teacher_keys'], rooms=it['rooms'], groups=f['groups'],
                   online=it['online'], hybrid=it['hybrid'], cancelled=cancelled, active=active, inactive_reason=reason, parity=f['par'],
                   notes=it['notes'], links=_merge_links(it['links'], it.get('hyperlinks', [])), places=it['places'], raw=it['raw'],
                   type_raw=it.get('type_raw'),
                   fill_color=Counter(f.get('fill_colors', [])).most_common(1)[0][0] if f.get('fill_colors') else None)
        if it['kind'] == 'lesson' and active and not cancelled:
            if not it['teachers'] and not it.get('has_staff'):
                issues.append(Issue(severity='warn', code='no_teacher', sheet=name, cell=f['cells'],
                                    message=f"Нет преподавателя: {it['subject'] or it['raw'][:60]}", raw=it['raw']))
            if not it['subject']:
                issues.append(Issue(severity='warn', code='no_subject', sheet=name, cell=f['cells'], message='Нет названия предмета', raw=it['raw']))
            if not it['rooms'] and not it['online'] and not it['places'] and not it['hybrid']:
                issues.append(Issue(severity='info', code='no_room', sheet=name, cell=f['cells'],
                                    message=f"Нет аудитории: {it['subject'][:60]}", raw=it['raw']))
        out.append(les)
    by_week = {}
    for les in out: by_week.setdefault(les['week_start'], []).append(les)
    if not by_week and weeks: by_week = {k: [] for k in weeks}
    return [(weeks[k], by_week[k]) for k in sorted(by_week)]

def collect_notices(sh, prof, slots, name, issues):
    """Объявления листа: по регулярке над таблицей и/или широкие объединённые ячейки (профиль: notices)."""
    cfg = prof.get('notices') or {}
    out = []
    def add(t):
        t = re.sub(r'\s+', ' ', t).strip()
        if t and t not in out: out.append(t)
    if cfg.get('regex'):
        rx = re.compile(cfg['regex'])
        top = min(s['r0'] for s in slots)
        for r in range(1, top):
            for c in range(1, sh.max_col + 1):
                for m in rx.finditer(sh.t(r, c)): add(m.group(0))
    if cfg.get('wide_merged'):
        hdr = re.compile(prof['groups'].get('header_regex', '^$'))
        first_hdr = next((r for r in range(1, sh.max_row + 1)
                          if sum(1 for c in range(1, sh.max_col + 1) if hdr.search(sh.t(r, c))) >= 3), 0)
        for (r, c0), m in sorted(sh.anchor.items()):
            t_ = sh.t(r, c0)
            if (m.max_col - m.min_col >= cfg.get('min_width', 3) - 1 and r > first_hdr
                    and not hdr.search(t_) and as_date(t_) is None and weekday_of(t_) is None):
                add(t_)
    return out          # технические расхождения (например, опечатка в дате дня) — только в «Проблемах разбора», не на сайте

def _merge_links(text_urls, hyperlinks):
    """[{url, text}]: гиперссылки ячеек (с подписью) и URL, написанные прямо в тексте; без повторов."""
    out = []
    for h in hyperlinks:
        if h['url'] not in [x['url'] for x in out]: out.append(dict(h))
    for u in text_urls:
        if u not in [x['url'] for x in out]: out.append(dict(url=u if re.match(r'https?://', u, re.I) else 'https://' + u, text=None))
    return out

def _snorm(it): return ' '.join(re.sub(r'[^\w ]', ' ', it['subject'].lower()).split())

def _can_glue(p, f):
    a, b = p['it'], f['it']
    return (p['day'] == f['day'] and f['si'] == p['ei'] + 1 and p['groups'] == f['groups'] and p['par'] == f['par']
            and a['kind'] == b['kind'] == 'lesson' and _snorm(a) and _snorm(a) == _snorm(b) and a['cancelled'] == b['cancelled']
            and (not a['teacher_keys'] or not b['teacher_keys'] or a['teacher_keys'] == b['teacher_keys'])
            and (not a['rooms'] or not b['rooms'] or a['rooms'] == b['rooms']))

def _glue(p, f):
    a, b = p['it'], f['it']
    p.setdefault('fill_colors', []).extend(x for x in f.get('fill_colors', []) if x)
    for k in ('teachers', 'teacher_keys', 'rooms', 'notes', 'links', 'places'):
        for x in b[k]:
            if x not in a[k]: a[k].append(x)
    for h in b.get('hyperlinks', []):
        if h['url'] not in [x['url'] for x in a.setdefault('hyperlinks', [])]: a['hyperlinks'].append(h)
    a['online'] |= b['online']; a['hybrid'] |= b['hybrid']
    for k in ('d_from', 'd_until', 'd_moved'): a[k] = a[k] or b[k]
    a['d_only'] = a['d_only'] + [x for x in b['d_only'] if x not in a['d_only']]
    if b['t_range'] and a['t_range']: a['t_range'] = (min(a['t_range'][0], b['t_range'][0]), max(a['t_range'][1], b['t_range'][1]))
    else: a['t_range'] = a['t_range'] or b['t_range']
    if a['t_start'] is None: a['t_start'] = b['t_start']
    elif b['t_start'] is not None: a['t_start'] = min(a['t_start'], b['t_start'])
    a['raw'] += '\n' + b['raw']
    p['ei'] = f['ei']; p['cells'] += ' + ' + f['cells']
