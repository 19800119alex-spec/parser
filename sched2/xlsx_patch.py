"""Экспорт исправленного xlsx: правки администратора записываются в те же ячейки, откуда занятие было прочитано.
Оригинал на NAS не трогается — создаётся копия. Файл НЕ пересохраняется библиотекой (она портит рисунки, ссылки на картинках и
вызывает «восстановление» в Excel 2007): изменяются только нужные <c>-ячейки в XML листов, все остальные части файла
(рисунки, стили, формулы, гиперссылки, ширины, объединения) остаются байт-в-байт как в оригинале. После записи копия РАЗБИРАЕТСЯ ТЕМ ЖЕ ПАРСЕРОМ и сверяется с «действующим»
расписанием (снимок + правки): если расхождений нет, отчёт говорит verified=True."""
import re, shutil, zipfile
from collections import Counter
from xml.sax.saxutils import escape as _xml_escape, unescape as _xml_unescape
import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.utils.cell import range_boundaries
from . import db as D, effective as E
from .engine import parse_workbook

def _hm(m): return f"{m // 60:02d}:{m % 60:02d}"

# ---------------------------------------------------------------- чистые функции правки текста ячейки
def tidy(text):
    lines = []
    for ln in text.split('\n'):
        ln = re.sub(r'\s*,\s*(?=,)', '', ln)
        ln = re.sub(r'[ \t]{2,}', ' ', ln).strip(' ,;')
        if ln: lines.append(ln)
    return '\n'.join(lines)

def insert_line(text, line, G, parity=None):
    lines = text.split('\n')
    pos = 0
    if parity:
        for i, ln in enumerate(lines):
            m = G.par_re.match(ln)
            if m and ('odd' if m['p'].lower().startswith('не') else 'even') == parity:
                pos = i + 1; break
    lines.insert(pos, line)
    return '\n'.join(lines)

def subject_regex(old):
    old = re.sub(r'\(\s*\)', '', old)          # «( )» остаётся после вырезанной даты в скобках
    return re.compile(r'\s+'.join(re.escape(t) for t in old.split()))

def edit_teachers(text, G, mapping):
    """mapping: ключ преподавателя -> новое отображаемое имя или None (удалить). Возвращает (текст, изменён)."""
    out, changed = text, False
    for m in reversed(list(G.teacher.finditer(text))):
        k, _ = G.parse_teacher(m.group(0))
        if k in mapping:
            out = out[:m.start()] + (mapping[k] or '') + out[m.end():]; changed = True
    return (tidy(out) if changed else text), changed

def edit_rooms(text, G, new_rooms):
    """Заменяет первое упоминание аудиторий на полный новый список, остальные удаляет. new_rooms=[] — удалить все."""
    ms = list(G.room.finditer(text))
    bare = None
    if not ms and (b := G.bare_room.search(text)): bare = b
    if not ms and not bare: return text, False
    nums = ', '.join(r.replace('ауд. ', '') for r in new_rooms)
    out = text
    if ms:
        for i, m in reversed(list(enumerate(ms))):
            out = out[:m.start()] + (f'ауд. {nums}' if i == 0 and nums else '') + out[m.end():]
    else:
        out = out[:bare.start('room')] + (f'ауд. {nums}' if nums else '') + out[bare.end('room'):]
    return tidy(out), True

TIME_RES = ('rng', 'rng_w', 't_colon', 't_dot')
def edit_time(text, G, token):
    for name in TIME_RES:
        m = getattr(G, name).search(text)
        if m:
            return tidy(text[:m.start()] + ' ' + token + ' ' + text[m.end():]), True
    return text, False

def strip_cancel(text, G):
    lines = []
    for ln in text.split('\n'):
        m = G.cancel.match(ln)
        if m:
            ln = ln[m.end():]
            if not ln.strip(): continue
        lines.append(ln)
    return '\n'.join(lines)

# ---------------------------------------------------------------- работа с книгой
def _cell_text(cell):
    """Текст ячейки или None. Формулы не правим (их результат пересчитывается), объединённые не-якорные ячейки пусты."""
    if isinstance(cell, MergedCell) or cell.value is None or cell.data_type == 'f': return None
    v = cell.value
    return str(v) if isinstance(v, str) else None

def _bands(wb, locs):
    """Диапазоны ячеек занятия → [(sheet, r0, r1, [cells])], отсортировано сверху вниз."""
    seen, out = set(), []
    for sheet, cells in locs:
        if sheet not in wb.sheetnames: continue
        ws = wb[sheet]
        for part in cells.split(' + '):
            if (sheet, part) in seen: continue
            seen.add((sheet, part))
            c0, r0, c1, r1 = range_boundaries(part)
            out.append((sheet, r0, r1, [ws.cell(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)]))
    return sorted(out, key=lambda b: (b[0], b[1], b[2]))

# --- в одной ячейке бывает несколько вариантов («Нечетная неделя … / Четная неделя …»): правим только свой сегмент
def _marks(lines, G):
    return [(i, 'odd' if m['p'].lower().startswith('не') else 'even') for i, ln in enumerate(lines) if (m := G.par_re.match(ln))]

def seg_range(text, parity, G):
    """(с, по) — индексы строк ячейки, относящиеся к занятию данной чётности; None — его варианта в ячейке нет."""
    lines = text.split('\n'); marks = _marks(lines, G)
    if not marks: return (0, len(lines))
    if parity is None: return (0, marks[0][0]) if marks[0][0] > 0 else None
    for k, (i, p) in enumerate(marks):
        if p == parity: return (i, marks[k + 1][0] if k + 1 < len(marks) else len(lines))
    return None

def in_segment(text, parity, G, fn):
    r = seg_range(text, parity, G)
    if r is None: return text, False
    lines = text.split('\n'); new_sub, ch = fn('\n'.join(lines[r[0]:r[1]]))
    if not ch: return text, False
    return '\n'.join(lines[:r[0]] + ([new_sub] if new_sub else []) + lines[r[1]:]), True

def patch_item(wb, lesson, fields, G, overlay=None):
    """Применяет одну правку. Книга только читается; изменения копятся в overlay {(лист, адрес): текст|None} и затем
    записываются в XML. → {'applied': [...], 'failed': [...], 'cells': [...]}"""
    overlay = {} if overlay is None else overlay
    rep = {'applied': [], 'failed': [], 'cells': []}
    bands = _bands(wb, lesson['locs'])
    if not bands:
        rep['failed'].append({'field': '*', 'reason': 'ячейки занятия не найдены в файле'}); return rep
    par = lesson.get('parity')
    first = [b for b in bands if (b[0], b[1], b[2]) == (bands[0][0], bands[0][1], bands[0][2])]
    new, touched = {}, set()
    ckey = lambda c: (c.parent.title, c.coordinate)
    cur = lambda c: overlay[ckey(c)] if ckey(c) in overlay else _cell_text(c)   # текст с учётом прежних правок
    get = lambda c: new[c] if c in new else cur(c)
    def put(c, t): new[c] = t; touched.add(c)
    def seg_edit(c, fn):                       # правка в сегменте нужной чётности; True, если что-то изменилось
        t = get(c)
        if not t: return False
        t2, ch = in_segment(t, par, G, fn)
        if ch: put(c, t2 if t2 else None)
        return ch
    srx = subject_regex(lesson['subject']) if lesson['subject'] else None
    def pick(b):                               # ячейка области, где лежит именно наше занятие
        cands = []
        for c in b[3]:
            t = get(c); r = seg_range(t, par, G) if t else None
            if r is None: continue
            seg = '\n'.join(t.split('\n')[r[0]:r[1]])
            if seg.strip(): cands.append((c, seg))
        return next((c for c, seg in cands if srx and srx.search(seg)), cands[0][0] if cands else None)

    if fields.get('deleted'):
        for b in bands:
            for c in b[3]: seg_edit(c, lambda sub: ('', True))
        rep['applied'].append('deleted')
    else:
        if 'subject' in fields:
            hit = 0
            for b in bands:
                for c in b[3]:
                    hit += seg_edit(c, lambda sub: ((srx.sub(lambda _m: fields['subject'], sub, count=1), True) if srx.search(sub) else (sub, False)))
            if hit: rep['applied'].append('subject')
            else: rep['failed'].append({'field': 'subject', 'reason': 'название не найдено в ячейках одной строкой — измените вручную'})
        if 'teachers' in fields:
            old_k = lesson['teacher_keys']
            parsed = [G.parse_teacher(t) for t in fields['teachers'] if str(t).strip()]
            new_k = [k for k, _ in parsed]
            removed = [k for k in old_k if k not in new_k]
            added = [d for k, d in parsed if k not in old_k]
            mapping = {k: (added.pop(0) if added else None) for k in removed}
            for b in bands:
                for c in b[3]: seg_edit(c, lambda sub: edit_teachers(sub, G, mapping))
            if added:                              # новых больше, чем заменяемых: дописываем во ВСЕ части занятия,
                names = ', '.join(added)           # иначе продолжения (другие пары) перестанут склеиваться с первой
                def add_t(sub):
                    ms = list(G.teacher.finditer(sub))
                    return (sub[:ms[-1].end()] + ', ' + names + sub[ms[-1].end():], True) if ms else (sub, False)
                for b in bands:
                    if not any(seg_edit(c, add_t) for c in b[3]) and b in first:
                        c = pick(b)
                        if c: seg_edit(c, lambda sub: (sub + '\n' + names, True))
            rep['applied'].append('teachers')
        if 'rooms' in fields:
            rooms = [x for r in fields['rooms'] if str(r).strip() for x in G.parse_rooms(str(r))]
            nums = ', '.join(r.replace('ауд. ', '') for r in rooms)
            for b in bands:
                done = False
                for c in b[3]:
                    if seg_edit(c, lambda sub, d=done: edit_rooms(sub, G, rooms if not d else [])): done = True
                if not done and rooms and b in first:     # в этой области аудитории не было — дописываем строку
                    c = pick(b)
                    if c: seg_edit(c, lambda sub: (sub + '\nауд. ' + nums, True))
            rep['applied'].append('rooms')
        if 'start_min' in fields or 'end_min' in fields:
            a, bb = fields.get('start_min', lesson['start_min']), fields.get('end_min', lesson['end_min'])
            token = f'{_hm(a)}-{_hm(bb)}'
            for b in bands:
                done = any(seg_edit(c, lambda sub: edit_time(sub, G, token)) for c in b[3])
                if not done and b in first:
                    c = pick(b)
                    if c: seg_edit(c, lambda sub: (insert_line(sub, token, G, par if G.par_re.match(sub.split('\n')[0]) else None), True))
            rep['applied'].append('time')
        if 'cancelled' in fields:
            marker = f"Отменяется {lesson['date']:%d.%m.%Y}"
            for b in bands:
                if fields['cancelled']:
                    c = pick(b)
                    if c and not any(G.cancel.match(ln) for ln in (in_segment(get(c), par, G, lambda s: (s, False)) and [] or '\n'.join(get(c).split('\n')[slice(*seg_range(get(c), par, G))]).split('\n'))):
                        seg_edit(c, lambda sub: (insert_line(sub, marker, G, par if G.par_re.match(sub.split('\n')[0]) else None), True))
                else:
                    for c in b[3]:
                        seg_edit(c, lambda sub: ((strip_cancel(sub, G), True) if any(G.cancel.match(ln) for ln in sub.split('\n')) else (sub, False)))
            rep['applied'].append('cancelled')
    for c, t in new.items():
        overlay[ckey(c)] = t if t else None
    rep['cells'] = sorted({f'{c.parent.title}!{c.coordinate}' for c in touched})
    return rep

# ---------------------------------------------------------------- запись правок прямо в XML листов
_ATTR = re.compile(r'([\w:.-]+)="([^"]*)"')

def _sheet_parts(z):
    """{название листа: путь части в zip} по workbook.xml и его связям."""
    wbx = z.read('xl/workbook.xml').decode('utf-8')
    rels = z.read('xl/_rels/workbook.xml.rels').decode('utf-8')
    target = {}
    for m in re.finditer(r'<Relationship\b[^>]*>', rels):
        a = dict(_ATTR.findall(m.group(0)))
        if 'Id' in a and 'Target' in a: target[a['Id']] = a['Target']
    out = {}
    for m in re.finditer(r'<sheet\b[^>]*>', wbx):
        a = dict(_ATTR.findall(m.group(0)))
        rid = a.get('r:id'); name = _xml_unescape(a.get('name', ''), {'&quot;': '"', '&apos;': "'"})
        if rid in target:
            t = target[rid]
            out[name] = t[1:] if t.startswith('/') else 'xl/' + t
    return out

def _clean_xml_text(t):
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\r]', '', t)

def _rewrite_cell(xml, coord, text):
    """Меняет значение одной ячейки <c r="coord" …> на встроенную строку (или очищает), всё остальное не трогает.
    → (новый xml, None) или (xml, причина)."""
    rx = re.compile(r'<c\s+r="%s"(?P<attrs>[^>]*?)(?:/>|>(?P<body>.*?)</c>)' % re.escape(coord), re.S)
    m = rx.search(xml)
    if not m: return xml, 'ячейка не найдена в XML листа'
    if m.group('body') and re.search(r'<f[\s>/]', m.group('body')): return xml, 'в ячейке формула'
    attrs = ''.join(f' {k}="{v}"' for k, v in _ATTR.findall(m.group('attrs')) if k != 't')   # стиль и прочее сохраняем, тип заменяем
    if text:
        cell = f'<c r="{coord}"{attrs} t="inlineStr"><is><t xml:space="preserve">{_xml_escape(_clean_xml_text(text))}</t></is></c>'
    else:
        cell = f'<c r="{coord}"{attrs}/>'
    return xml[:m.start()] + cell + xml[m.end():], None

def write_patched_xlsx(src_path, out_path, overlay):
    """Копирует xlsx и меняет только ячейки из overlay. → {(лист, адрес): причина} для ячеек, которые записать не удалось."""
    if not overlay:
        shutil.copyfile(src_path, out_path); return {}
    failed, by_part = {}, {}
    with zipfile.ZipFile(src_path) as zin:
        parts = _sheet_parts(zin)
        for (sheet, coord), text in overlay.items():
            if sheet not in parts: failed[(sheet, coord)] = 'лист не найден в файле'
            else: by_part.setdefault(parts[sheet], []).append((sheet, coord, text))
        patched = {}
        for part, edits in by_part.items():
            xml = zin.read(part).decode('utf-8')
            for sheet, coord, text in edits:
                xml, err = _rewrite_cell(xml, coord, text)
                if err: failed[(sheet, coord)] = err
            patched[part] = xml.encode('utf-8')
        with zipfile.ZipFile(out_path, 'w') as zout:
            for info in zin.infolist():
                zout.writestr(info, patched.get(info.filename, zin.read(info.filename)), compress_type=info.compress_type)
    return failed

# ---------------------------------------------------------------- экспорт целиком
def export_corrected(src_path, out_path, source, profile, items, G):
    """items = [(override_row, base_lesson_with_locs)] одного источника. → отчёт (dict)."""
    wb = openpyxl.load_workbook(src_path)                  # только чтение: запись идёт на уровне XML (см. модуль)
    report = {'source': source, 'items': [], 'verified': None}
    overlay = {}
    for ov, les in items:
        try:
            r = patch_item(wb, les, ov['fields'], G, overlay)
        except ValueError as e:
            r = {'applied': [], 'failed': [{'field': '*', 'reason': str(e)}], 'cells': []}
        r['override_id'] = ov['id']; r['lesson'] = f"{les['date']} {_hm(les['start_min'])} {les['subject'][:50]}"
        report['items'].append(r)
    failed = write_patched_xlsx(src_path, out_path, overlay)
    for r in report['items']:
        for cell in r['cells']:
            sheet, coord = cell.rsplit('!', 1)
            if (sheet, coord) in failed:
                r['failed'].append({'field': 'cells', 'reason': f'{cell}: {failed[(sheet, coord)]}'})
    report.update(verify(src_path, out_path, source, profile, items, G))
    return report

def _canon(lessons, source, gap=60):
    """Сравнимое представление: занятия с одинаковым содержимым, идущие впритык (склейка соседних пар), сливаются в один интервал."""
    groups = {}
    for l in lessons:
        k = (str(l['date']), D._n(l['subject']), l['kind'], l['ltype'], tuple(sorted(l['teacher_keys'])), tuple(sorted(l['rooms'])),
             tuple(sorted(l['groups'])), bool(l['cancelled']), bool(l['active']), l['parity'], bool(l['online']), bool(l['hybrid']))
        groups.setdefault(k, []).append((l['start_min'], l['end_min']))
    out = Counter()
    for k, iv in groups.items():
        iv.sort(); cur = list(iv[0])
        for a, b in iv[1:]:
            if a - cur[1] <= gap: cur[1] = max(cur[1], b)
            else: out[(k, tuple(cur))] += 1; cur = [a, b]
        out[(k, tuple(cur))] += 1
    return out

def verify(src_path, out_path, source, profile, items, G):
    """Разбираем исходный и исправленный файлы тем же парсером и сверяем с ожидаемым результатом правок."""
    base = parse_workbook(src_path, profile)['lessons']
    patched = parse_workbook(out_path, profile)['lessons']
    ov_by = {o['base_hash']: o for o, _ in items}
    exp_list, owner = [], {}
    for l in base:
        h = D.lesson_hash(l, source)
        o = ov_by.get(h)
        if o:
            e = E.apply_override(dict(l, id=h), o['fields'], G)
            if e['deleted']: continue
            exp_list.append(e)
            owner[(str(e['date']), D._n(e['subject']), tuple(sorted(e['groups'])))] = o['id']
        else:
            exp_list.append(l)
    exp, got = _canon(exp_list, source), _canon(patched, source)
    missing, extra = exp - got, got - exp
    bad = sorted({owner[(k[0], k[1], k[6])] for (k, _iv) in missing if (k[0], k[1], k[6]) in owner})
    return {'verified': not missing and not extra, 'override_ids_not_reproduced': bad,
            'missing_total': sum(missing.values()), 'unexpected_total': sum(extra.values())}
