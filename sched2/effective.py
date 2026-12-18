"""«Действующее» расписание = снимок xlsx + правки администратора.
Правка привязана к хэшу разобранного занятия (base id). Если занятие в xlsx изменилось — правка устаревшая (orphan):
она показывается в списке и ничего молча не подменяет."""
import sqlite3
from . import db as D, conflicts as cf

def apply_override(l, fields, G):
    e = dict(l); e['edited'] = True; e['edit_fields'] = sorted(fields); e['base_id'] = l['id']
    e['base'] = {k: (list(l[k]) if isinstance(l[k], list) else l[k]) for k in ('subject', 'teachers', 'rooms', 'start_min', 'end_min', 'cancelled')}
    if 'subject' in fields:
        e['subject'] = ' '.join(str(fields['subject']).split())
        e['ltype'], e['type_raw'] = G.lesson_type(e['subject'])
    if 'teachers' in fields:
        keys, disp = [], []
        for t in fields['teachers']:
            if not str(t).strip(): continue
            k, d = G.parse_teacher(str(t))
            if k not in keys: keys.append(k); disp.append(d)
        e['teacher_keys'], e['teachers'] = keys, disp
    if 'rooms' in fields:
        rooms = []
        for r in fields['rooms']:
            if not str(r).strip(): continue
            for x in G.parse_rooms(str(r)):
                if x not in rooms: rooms.append(x)
        e['rooms'] = rooms
    if 'start_min' in fields: e['start_min'] = int(fields['start_min']); e['time_src'] = 'edit'
    if 'end_min' in fields: e['end_min'] = int(fields['end_min']); e['time_src'] = 'edit'
    if e['end_min'] <= e['start_min']: raise ValueError('Время окончания должно быть позже начала')
    if 'cancelled' in fields: e['cancelled'] = bool(fields['cancelled'])
    e['deleted'] = bool(fields.get('deleted'))
    return e

def validate_fields(fields, G):
    """Проверка правки до записи: ValueError с понятным текстом."""
    probe = dict(id='x', subject='', teachers=[], teacher_keys=[], rooms=[], start_min=0, end_min=1, cancelled=False, time_src='slot')
    apply_override(probe, {k: v for k, v in fields.items() if k != 'end_min' and k != 'start_min'}, G)
    if 'start_min' in fields or 'end_min' in fields:
        if int(fields.get('start_min', 0)) < 0 or int(fields.get('end_min', 1)) > 24 * 60: raise ValueError('Некорректное время')

def effective_lessons(conn, G, name_filter=None):
    """→ (lessons, orphans, issues). lessons — все занятия head-снимков (в т.ч. неактивные) с применёнными правками."""
    ovs = {(o['source'], o['base_hash']): o for o in D.overrides_all(conn)}
    out, seen_ov, base_hashes = [], set(), {}
    for r in conn.execute("SELECT source, snapshot_id FROM ref ORDER BY source"):
        src, sid = r['source'], r['snapshot_id']
        by = {}
        for l in D.lessons_of(conn, sid):
            if l['hash'] in by:
                by[l['hash']]['locs'].append((l['sheet'], l['cells'])); continue
            l['source_key'] = src; l['locs'] = [(l['sheet'], l['cells'])]; l['edited'] = False; l['edit_fields'] = []; l['deleted'] = False
            by[l['hash']] = l
        base_hashes[src] = set(by)
        for h, l in by.items():
            if name_filter: name_filter(l)        # справочник: к именам из файла; явная правка администратора фильтром не затрагивается
            o = ovs.get((src, h))
            if o:
                seen_ov.add(o['id'])
                try: l = apply_override(l, o['fields'], G)
                except ValueError: l['override_error'] = True
                l['override_id'] = o['id']
            out.append(l)
    orphans = [o for o in ovs.values() if o['id'] not in seen_ov and o['source'] in base_hashes]
    for o in orphans:   # xlsx уже исправлен (в нём теперь ровно то, что дала правка) → правка выполнила свою роль
        o['resolved'] = bool(o.get('expected_hash')) and o['expected_hash'] in base_hashes[o['source']]
    return out, orphans

def base_lessons(conn, source):
    """Занятия head-снимка источника БЕЗ правок: {hash: lesson с locs}. Нужны для записи правок обратно в xlsx."""
    sid = D.head_of(conn, source)
    by = {}
    for l in D.lessons_of(conn, sid) if sid else []:
        if l['hash'] in by: by[l['hash']]['locs'].append((l['sheet'], l['cells'])); continue
        l['locs'] = [(l['sheet'], l['cells'])]; by[l['hash']] = l
    return by

def snapshot_conflicts(conn, sid, kinds=('teacher', 'room')):
    """Конфликты в снимке «как в xlsx» (без правок администратора) — для сравнения снимков и предпросмотра отката."""
    by = {}
    for l in D.lessons_of(conn, sid):
        if l['hash'] not in by: l['deleted'] = False; by[l['hash']] = l
    return find_conflicts(list(by.values()), kinds)

def find_conflicts(lessons, kinds=('teacher', 'room')):
    """SQL-проверка пересечений по действующим занятиям (во временной БД в памяти)."""
    conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row; conn.executescript(D.SCHEMA)
    try:
        rows = [(l['id'], l) for l in lessons if l['active'] and not l['deleted'] and not l['cancelled'] and l['kind'] == 'lesson']
        D.insert_lessons(conn, 1, rows)
        conn.commit()
        return cf.find(conn, [1], kinds)
    finally:
        conn.close()
