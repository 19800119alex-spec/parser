"""SQLite как «git для расписаний»: xlsx — источник истины, каждая разобранная версия — неизменяемый снимок.
 lesson     — содержимое-адресуемые занятия (хэш содержимого + источник; позиция в файле в хэш не входит)
 snapshot   — «коммит»: ссылки на занятия + недели + группы + проблемы разбора + родитель
 ref        — HEAD каждого источника (последний удачный снимок)
 override   — правки администратора поверх снимка. Привязаны к хэшу разобранного занятия: если занятие в xlsx
              изменилось, правка становится «устаревшей» (stale) и не применяется молча к другому занятию."""
import datetime as dt, hashlib, json, re, sqlite3, threading
from .engine import ENGINE_VERSION

SCHEMA_VERSION = 4
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, file_sha TEXT, profile TEXT, profile_sha TEXT, engine TEXT,
  created TEXT, parent_id INTEGER, tree_hash TEXT, n_lessons INT, n_issues INT, note TEXT,
  label TEXT, pinned INT DEFAULT 0, d_added INT, d_removed INT, d_changed INT);
CREATE TABLE IF NOT EXISTS rollback(source TEXT PRIMARY KEY, bad_sha TEXT, snapshot_id INTEGER, created TEXT);
CREATE TABLE IF NOT EXISTS ref(source TEXT PRIMARY KEY, snapshot_id INTEGER);
CREATE TABLE IF NOT EXISTS lesson(
  hash TEXT PRIMARY KEY, flow_key TEXT, tflow TEXT, date TEXT, week_start TEXT, start_min INT, end_min INT, kind TEXT, subject TEXT,
  ltype TEXT, type_raw TEXT, slot_from INT, slot_to INT, online INT, hybrid INT, cancelled INT, active INT, inactive_reason TEXT,
  parity TEXT, time_src TEXT, notes TEXT, links TEXT, places TEXT, raw TEXT, source TEXT, fill_color TEXT);
CREATE TABLE IF NOT EXISTS lesson_group(hash TEXT, grp TEXT, PRIMARY KEY(hash, grp));
CREATE TABLE IF NOT EXISTS lesson_teacher(hash TEXT, teacher TEXT, display TEXT, PRIMARY KEY(hash, teacher));
CREATE TABLE IF NOT EXISTS lesson_room(hash TEXT, room TEXT, PRIMARY KEY(hash, room));
CREATE TABLE IF NOT EXISTS snap_lesson(snapshot_id INT, hash TEXT, sheet TEXT, cells TEXT, PRIMARY KEY(snapshot_id, hash, sheet, cells));
CREATE TABLE IF NOT EXISTS snap_week(snapshot_id INT, start TEXT, number INT, parity TEXT, year TEXT, approx INT, notices TEXT, sheets TEXT,
  PRIMARY KEY(snapshot_id, start));
CREATE TABLE IF NOT EXISTS snap_group(snapshot_id INT, code TEXT, spec TEXT, PRIMARY KEY(snapshot_id, code));
CREATE TABLE IF NOT EXISTS issue(snapshot_id INT, severity TEXT, code TEXT, sheet TEXT, cell TEXT, message TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS override(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, base_hash TEXT NOT NULL, fields TEXT NOT NULL, note TEXT,
  author TEXT, created TEXT, updated TEXT, expected_hash TEXT, UNIQUE(source, base_hash));
CREATE TABLE IF NOT EXISTS directory(
  kind TEXT NOT NULL, key TEXT NOT NULL, display TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'file',
  status TEXT NOT NULL DEFAULT 'active', created TEXT, updated TEXT, PRIMARY KEY(kind, key));
CREATE TABLE IF NOT EXISTS directory_meta(kind TEXT PRIMARY KEY, seeded INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_lesson_date ON lesson(date, start_min, end_min);
CREATE INDEX IF NOT EXISTS ix_lt ON lesson_teacher(teacher);
CREATE INDEX IF NOT EXISTS ix_lr ON lesson_room(room);
CREATE INDEX IF NOT EXISTS ix_sl ON snap_lesson(snapshot_id);
"""
DERIVED = ['snapshot', 'ref', 'lesson', 'lesson_group', 'lesson_teacher', 'lesson_room', 'snap_lesson', 'snap_week', 'snap_group', 'issue']

class DB:
    """Потокобезопасная обёртка: одно соединение + блокировка (FastAPI гоняет синхронные эндпоинты в пуле потоков)."""
    def __init__(self, path):
        self.conn = connect(path)
        self.lock = threading.RLock()

def connect(path):
    c = sqlite3.connect(path, check_same_thread=False); c.row_factory = sqlite3.Row
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if ver in (2, 3):    # v2/v3 → v4: только добавляемые nullable-колонки, история сохраняется
        if ver == 2:
            have = {r[1] for r in c.execute("PRAGMA table_info(snapshot)")}
            for col, ddl in (('label', 'TEXT'), ('pinned', 'INT DEFAULT 0'), ('d_added', 'INT'), ('d_removed', 'INT'), ('d_changed', 'INT')):
                if col not in have: c.execute(f"ALTER TABLE snapshot ADD COLUMN {col} {ddl}")
        have_lesson = {r[1] for r in c.execute("PRAGMA table_info(lesson)")}
        if 'fill_color' not in have_lesson: c.execute("ALTER TABLE lesson ADD COLUMN fill_color TEXT")
    elif ver != SCHEMA_VERSION:
        # неизвестная/старая схема: производные таблицы восстанавливаются из xlsx; правки (override) переносим, если они уже были
        for t in DERIVED: c.execute(f"DROP TABLE IF EXISTS {t}")
    c.executescript(SCHEMA); c.execute(f"PRAGMA user_version={SCHEMA_VERSION}"); c.commit()
    return c

def _h(*parts): return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]
def _n(s): return re.sub(r'[\W_]+', '', (s or '').lower())   # «геометрия(л)» == «геометрия (л)»

def lesson_hash(l, source=''):
    return _h(source, str(l['date']), l['start_min'], l['end_min'], l['kind'], _n(l['subject']), l['ltype'], sorted(l['teacher_keys']),
              sorted(l['rooms']), sorted(l['groups']), bool(l['cancelled']), bool(l['active']), l['parity'], bool(l['online']), bool(l['hybrid']))

def flow_key(l):    # то же занятие (поток): совпадают дата, время, предмет, преподаватели, аудитории
    return _h(str(l['date']), l['start_min'], l['end_min'], _n(l['subject']), sorted(l['teacher_keys']), sorted(l['rooms']))

def tflow_key(l):   # то же занятие для преподавателя: без аудиторий (поток, указанный в двух файлах по-разному)
    return _h(str(l['date']), l['start_min'], l['end_min'], _n(l['subject']), sorted(l['teacher_keys']))

def insert_lessons(conn, sid, rows, source=''):
    """rows = [(hash, lesson)] → lesson*, snap_lesson (идемпотентно)."""
    for h, l in rows:
        conn.execute("INSERT INTO lesson VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                     # личность занятия (хэш) не меняется; подписи, ссылки, примечания и т.п. обновляются
                     "ON CONFLICT(hash) DO UPDATE SET notes=excluded.notes, links=excluded.links, places=excluded.places, raw=excluded.raw, "
                     "type_raw=excluded.type_raw, slot_from=excluded.slot_from, slot_to=excluded.slot_to, inactive_reason=excluded.inactive_reason, fill_color=excluded.fill_color",
                     (h, flow_key(l), tflow_key(l), str(l['date']), str(l['week_start']), l['start_min'], l['end_min'], l['kind'], l['subject'],
                      l['ltype'], l.get('type_raw'), l.get('slot_from'), l.get('slot_to'), int(l['online']), int(l['hybrid']),
                      int(l['cancelled']), int(l['active']), l.get('inactive_reason'), l['parity'], l['time_src'],
                      json.dumps(l['notes'], ensure_ascii=False), json.dumps(l['links'], ensure_ascii=False),
                      json.dumps(l['places'], ensure_ascii=False), l.get('raw', ''), source, l.get('fill_color')))
        for g in l['groups']: conn.execute("INSERT OR IGNORE INTO lesson_group VALUES(?,?)", (h, g))
        for k, d in zip(l['teacher_keys'], l['teachers']): conn.execute("INSERT OR IGNORE INTO lesson_teacher VALUES(?,?,?)", (h, k, d))
        for r in l['rooms']: conn.execute("INSERT OR IGNORE INTO lesson_room VALUES(?,?)", (h, r))
        conn.execute("INSERT OR IGNORE INTO snap_lesson VALUES(?,?,?,?)", (sid, h, l.get('sheet', ''), l.get('cells', '')))

def commit(conn, source, result, file_sha, profile, note=''):
    """Новый снимок. Возвращает id или None, если содержательно ничего не изменилось (nothing to commit)."""
    rows = [(lesson_hash(l, source), l) for l in result['lessons']]
    isig = sorted(f"{i['severity']}|{i['code']}|{i['sheet']}|{i['cell']}|{i['message']}" for i in result['issues'])
    wsig = [(str(w['start']), w['number'], w['year'], w.get('approx'), w['notices'], sorted(w['groups']),
             sorted((w.get('group_info') or {}).items(), key=str)) for w in result['weeks']]
    tree = _h(ENGINE_VERSION, sorted((h, l['links'], l['notes'], l['places'], l.get('fill_color')) for h, l in rows), isig, wsig)   # новая версия движка → новый снимок
    head = conn.execute("SELECT s.* FROM ref r JOIN snapshot s ON s.id=r.snapshot_id WHERE r.source=?", (source,)).fetchone()
    if head and head['tree_hash'] == tree:
        conn.execute("UPDATE snapshot SET file_sha=? WHERE id=?", (file_sha, head['id'])); conn.commit()
        return None
    with conn:
        cur = conn.execute("INSERT INTO snapshot(source,file_sha,profile,profile_sha,engine,created,parent_id,tree_hash,n_lessons,n_issues,note)"
                           " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (source, file_sha, profile['id'], profile['_sha'], ENGINE_VERSION, dt.datetime.now().isoformat(timespec='seconds'),
                            head['id'] if head else None, tree, len(rows), len(result['issues']), note))
        sid = cur.lastrowid
        insert_lessons(conn, sid, rows, source)
        specs = {}
        for w in result['weeks']:
            conn.execute("INSERT OR REPLACE INTO snap_week VALUES(?,?,?,?,?,?,?,?)",
                         (sid, str(w['start']), w['number'], w['display_parity'], w['year'], int(w['approx']),
                          json.dumps(w['notices'], ensure_ascii=False), json.dumps(w['sheets'], ensure_ascii=False)))
            for c, sp in (w.get('group_info') or {}).items():
                if c not in specs or (not specs[c] and sp): specs[c] = sp
            for c in w['groups']: specs.setdefault(c, None)
        for c, sp in specs.items(): conn.execute("INSERT INTO snap_group VALUES(?,?,?)", (sid, c, sp))
        for i in result['issues']:
            conn.execute("INSERT INTO issue VALUES(?,?,?,?,?,?,?)", (sid, i['severity'], i['code'], i['sheet'], i['cell'], i['message'], i.get('raw', '')))
        conn.execute("INSERT INTO ref VALUES(?,?) ON CONFLICT(source) DO UPDATE SET snapshot_id=excluded.snapshot_id", (source, sid))
        if head:                                # сколько занятий добавлено / удалено / изменено относительно прежнего снимка
            d = diff(conn, head['id'], sid)
            conn.execute("UPDATE snapshot SET d_added=?, d_removed=?, d_changed=? WHERE id=?", (len(d['added']), len(d['removed']), len(d['changed']), sid))
    return sid

def head_ids(conn): return [r['snapshot_id'] for r in conn.execute("SELECT snapshot_id FROM ref")]
def head_of(conn, source):
    r = conn.execute("SELECT snapshot_id FROM ref WHERE source=?", (source,)).fetchone()
    return r['snapshot_id'] if r else None

def lessons_of(conn, sid):
    """Все занятия снимка (по одному на (hash, место в файле)) в виде словарей."""
    out = []
    for r in conn.execute("SELECT l.*, sl.sheet, sl.cells FROM snap_lesson sl JOIN lesson l ON l.hash=sl.hash WHERE sl.snapshot_id=? ORDER BY l.date, l.start_min", (sid,)):
        d = dict(r)
        d['groups'] = [x['grp'] for x in conn.execute("SELECT grp FROM lesson_group WHERE hash=? ORDER BY grp", (r['hash'],))]
        t = conn.execute("SELECT teacher, display FROM lesson_teacher WHERE hash=?", (r['hash'],)).fetchall()
        d['teacher_keys'] = [x['teacher'] for x in t]; d['teachers'] = [x['display'] for x in t]
        d['rooms'] = [x['room'] for x in conn.execute("SELECT room FROM lesson_room WHERE hash=? ORDER BY room", (r['hash'],))]
        for k in ('notes', 'links', 'places'): d[k] = json.loads(d[k] or '[]')
        for k in ('online', 'hybrid', 'cancelled', 'active'): d[k] = bool(d[k])
        d['date'] = dt.date.fromisoformat(d['date']); d['week_start'] = dt.date.fromisoformat(d['week_start'])
        d['id'] = d['hash']
        out.append(d)
    return out

def weeks_of(conn, sid):
    return [dict(r, notices=json.loads(r['notices'] or '[]'), sheets=json.loads(r['sheets'] or '[]'), approx=bool(r['approx']))
            for r in conn.execute("SELECT * FROM snap_week WHERE snapshot_id=? ORDER BY start", (sid,))]

def groups_of(conn, sid): return {r['code']: r['spec'] for r in conn.execute("SELECT code, spec FROM snap_group WHERE snapshot_id=?", (sid,))}
def issues_of(conn, sid): return [dict(r) for r in conn.execute("SELECT * FROM issue WHERE snapshot_id=? ORDER BY severity, code, sheet", (sid,))]

# ----------------------------------------------------------------------------- журнал и diff
def log(conn):
    return [dict(r) for r in conn.execute(
        "SELECT s.*, (r.snapshot_id=s.id) head, (b.snapshot_id=s.id) rolled_back FROM snapshot s "
        "LEFT JOIN ref r ON r.snapshot_id=s.id LEFT JOIN rollback b ON b.snapshot_id=s.id ORDER BY id DESC")]

DIFF_FIELDS = ('subject', 'teachers', 'rooms', 'start_min', 'end_min', 'cancelled', 'active', 'ltype')

def diff(conn, a, b):
    """Что изменилось между снимками a → b. Занятия сопоставляются в два прохода: по (дата, группы, начало), затем по
    (дата, группы, название) — так перенос времени виден как «изменено», а не как «удалено + добавлено»."""
    A = {l['hash']: l for l in lessons_of(conn, a)}; B = {l['hash']: l for l in lessons_of(conn, b)}
    rem = {h: A[h] for h in A.keys() - B.keys()}; add = {h: B[h] for h in B.keys() - A.keys()}
    keys = (lambda l: (str(l['date']), tuple(l['groups']), l['start_min'], l['kind']),
            lambda l: (str(l['date']), tuple(l['groups']), _n(l['subject']), l['kind']))
    changed = []
    for key in keys:
        idx = {}
        for h, l in rem.items(): idx.setdefault(key(l), []).append(h)
        for h in list(add):
            lst = idx.get(key(add[h]))
            if not lst: continue
            old, new = rem.pop(lst.pop(0)), add.pop(h)
            fields = {f: (old[f], new[f]) for f in DIFF_FIELDS if old[f] != new[f]}
            changed.append(dict(date=str(new['date']), groups=new['groups'], subject=new['subject'], kind=new['kind'],
                                start_min=new['start_min'], end_min=new['end_min'], changes=fields))
    changed.sort(key=lambda c: (c['date'], c['start_min']))
    return dict(added=sorted(add.values(), key=lambda l: (str(l['date']), l['start_min'])),
                removed=sorted(rem.values(), key=lambda l: (str(l['date']), l['start_min'])), changed=changed)

def issues_delta(conn, a, b):
    """Проблемы разбора, появившиеся/исчезнувшие между снимками (без справочных)."""
    sig = lambda i: (i['severity'], i['code'], i['sheet'], i['cell'], i['message'])
    A = {sig(i): i for i in issues_of(conn, a) if i['severity'] != 'info'}
    B = {sig(i): i for i in issues_of(conn, b) if i['severity'] != 'info'}
    pick = lambda d: [dict(severity=i['severity'], code=i['code'], sheet=i['sheet'], cell=i['cell'], message=i['message']) for i in d.values()]
    return dict(new=pick({k: v for k, v in B.items() if k not in A}), gone=pick({k: v for k, v in A.items() if k not in B}))

# ----------------------------------------------------------------------------- снимки: метки, откат, очистка
def snapshot_row(conn, sid):
    r = conn.execute("SELECT * FROM snapshot WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None

def set_label(conn, sid, label=None, pinned=None):
    with conn:
        if label is not None: conn.execute("UPDATE snapshot SET label=? WHERE id=?", (label.strip()[:200] or None, sid))
        if pinned is not None: conn.execute("UPDATE snapshot SET pinned=? WHERE id=?", (1 if pinned else 0, sid))

def summary_for(conn, sid):
    """Сводка изменений относительно родителя; для старых снимков считается один раз и запоминается."""
    r = snapshot_row(conn, sid)
    if r['d_added'] is not None or not r['parent_id']: return r
    d = diff(conn, r['parent_id'], sid)
    with conn:
        conn.execute("UPDATE snapshot SET d_added=?, d_removed=?, d_changed=? WHERE id=?", (len(d['added']), len(d['removed']), len(d['changed']), sid))
    return snapshot_row(conn, sid)

def pin_get(conn, source):
    r = conn.execute("SELECT * FROM rollback WHERE source=?", (source,)).fetchone()
    return dict(r) if r else None

def pin_clear(conn, source):
    with conn: conn.execute("DELETE FROM rollback WHERE source=?", (source,))

def checkout(conn, sid, disk_sha):
    """Сделать снимок текущим (HEAD), как git checkout. xlsx на диске остаётся источником истины:
    если файл на диске отличается от файла снимка, фиксируем «откат» — пока файл не изменится, повторный разбор
    (в т. ч. после перезапуска) HEAD не переписывает. Изменился файл → откат снимается сам, берётся новая версия."""
    snap = snapshot_row(conn, sid)
    if not snap: raise KeyError(sid)
    pinned = bool(disk_sha) and snap['file_sha'] != disk_sha
    with conn:
        conn.execute("INSERT INTO ref VALUES(?,?) ON CONFLICT(source) DO UPDATE SET snapshot_id=excluded.snapshot_id", (snap['source'], sid))
        if pinned:
            conn.execute("INSERT INTO rollback VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE SET bad_sha=excluded.bad_sha, "
                         "snapshot_id=excluded.snapshot_id, created=excluded.created",
                         (snap['source'], disk_sha, sid, dt.datetime.now().isoformat(timespec='seconds')))
        else:
            conn.execute("DELETE FROM rollback WHERE source=?", (snap['source'],))
    return dict(source=snap['source'], pinned=pinned)

def protected_ids(conn):
    """Снимки, которые очистка не трогает: текущие (HEAD), выбранные откатом, закреплённые администратором."""
    ids = {r['snapshot_id'] for r in conn.execute("SELECT snapshot_id FROM ref")}
    ids |= {r['snapshot_id'] for r in conn.execute("SELECT snapshot_id FROM rollback")}
    ids |= {r['id'] for r in conn.execute("SELECT id FROM snapshot WHERE pinned=1")}
    return ids

def plan_cleanup(conn, keep_last=100, older_than_days=180, source=None, now=None):
    """Что будет удалено: по каждому файлу оставляем keep_last последних снимков; из остальных удаляем те, что старше
    older_than_days. Защищённые снимки (HEAD, откат, закреплённые) не удаляются никогда."""
    now = now or dt.datetime.now()
    limit = (now - dt.timedelta(days=older_than_days)).isoformat(timespec='seconds')
    prot = protected_ids(conn)
    out, ids = [], []
    for src in [r['source'] for r in conn.execute("SELECT DISTINCT source FROM snapshot ORDER BY source")]:
        if source and src != source: continue
        rows = conn.execute("SELECT id, created FROM snapshot WHERE source=? ORDER BY id DESC", (src,)).fetchall()
        tail = rows[max(0, keep_last):]
        cand = [r for r in tail if r['id'] not in prot and (r['created'] or '') <= limit]
        out.append(dict(source=src, total=len(rows), delete=len(cand), kept=len(rows) - len(cand),
                        protected=sum(1 for r in rows if r['id'] in prot),
                        oldest=cand[-1]['created'] if cand else None, newest=cand[0]['created'] if cand else None))
        ids += [r['id'] for r in cand]
    return dict(per_source=out, ids=sorted(ids), total=len(ids))

def cleanup(conn, ids):
    """Удаляет снимки; цепочку родителей перешивает; занятия, на которые больше никто не ссылается, удаляет. Правки не трогаем."""
    ids = sorted(set(ids)) ; prot = protected_ids(conn)
    ids = [i for i in ids if i not in prot]
    before = conn.execute("SELECT COUNT(*) FROM lesson").fetchone()[0]
    with conn:
        for sid in ids:                                    # от старых к новым: цепочка схлопывается корректно
            r = conn.execute("SELECT parent_id FROM snapshot WHERE id=?", (sid,)).fetchone()
            if not r: continue
            conn.execute("UPDATE snapshot SET parent_id=? WHERE parent_id=?", (r['parent_id'], sid))
            for t in ('snap_lesson', 'snap_week', 'snap_group', 'issue'):
                conn.execute(f"DELETE FROM {t} WHERE snapshot_id=?", (sid,))
            conn.execute("DELETE FROM snapshot WHERE id=?", (sid,))
        conn.execute("DELETE FROM lesson WHERE hash NOT IN (SELECT hash FROM snap_lesson)")
        for t in ('lesson_group', 'lesson_teacher', 'lesson_room'):
            conn.execute(f"DELETE FROM {t} WHERE hash NOT IN (SELECT hash FROM lesson)")
    after = conn.execute("SELECT COUNT(*) FROM lesson").fetchone()[0]
    return dict(snapshots=len(ids), lessons=before - after)

def db_size(conn):
    return conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]

def vacuum(conn):
    conn.commit(); conn.execute("VACUUM")

def apply_retention(conn, source, keep_last, keep_days):
    plan = plan_cleanup(conn, keep_last, keep_days, source=source)
    return cleanup(conn, plan['ids']) if plan['ids'] else dict(snapshots=0, lessons=0)

# ----------------------------------------------------------------------------- правки (override)
ALLOWED = {'subject', 'teachers', 'rooms', 'start_min', 'end_min', 'cancelled', 'deleted'}

def override_set(conn, source, base_hash, fields, note='', author='', expected_hash=''):
    fields = {k: v for k, v in fields.items() if k in ALLOWED}
    if not fields: raise ValueError('Нет изменений')
    now = dt.datetime.now().isoformat(timespec='seconds')
    with conn:
        conn.execute("INSERT INTO override(source,base_hash,fields,note,author,created,updated,expected_hash) VALUES(?,?,?,?,?,?,?,?) "
                     "ON CONFLICT(source,base_hash) DO UPDATE SET fields=excluded.fields, note=excluded.note, author=excluded.author, "
                     "updated=excluded.updated, expected_hash=excluded.expected_hash",
                     (source, base_hash, json.dumps(fields, ensure_ascii=False), note, author, now, now, expected_hash))
    return conn.execute("SELECT id FROM override WHERE source=? AND base_hash=?", (source, base_hash)).fetchone()['id']

def override_delete(conn, oid):
    with conn: return conn.execute("DELETE FROM override WHERE id=?", (oid,)).rowcount

def overrides_all(conn):
    return [dict(r, fields=json.loads(r['fields'])) for r in conn.execute("SELECT * FROM override ORDER BY updated DESC")]

def override_version(conn, source=None):
    q, a = "SELECT COUNT(*) n, COALESCE(MAX(updated),'') u, COALESCE(MAX(id),0) m FROM override", ()
    if source: q += " WHERE source=?"; a = (source,)
    r = conn.execute(q, a).fetchone()
    return f"{r['n']}.{r['m']}.{r['u']}" if r['n'] else ''


# ----------------------------------------------------------------------------- справочники преподавателей и аудиторий
# Справочник — список одобренных имён. status: active — показываем; blocked — «удалено»: имя убирается из занятий и списков, и
# автодобавление его не возвращает. Имя, которого в справочнике нет вовсе, — «неизвестное»: попадает в расписание только если
# включено автодобавление (config.yaml → directory.auto_add_*).
KINDS = ('teacher', 'room')

def room_key(room): return ' '.join(str(room).lower().split())

def _bump(conn):
    conn.execute("INSERT INTO directory_meta(kind, seeded) VALUES('_v', 1) ON CONFLICT(kind) DO UPDATE SET seeded=seeded+1")

def dir_version(conn):
    r = conn.execute("SELECT seeded FROM directory_meta WHERE kind='_v'").fetchone()
    return str(r['seeded']) if r else '0'

def dir_all(conn, kind=None):
    q, a = "SELECT * FROM directory", ()
    if kind: q += " WHERE kind=?"; a = (kind,)
    return [dict(r) for r in conn.execute(q + " ORDER BY display", a)]

def dir_status_map(conn):
    return {(r['kind'], r['key']): r['status'] for r in conn.execute("SELECT kind, key, status FROM directory")}

def dir_add(conn, kind, key, display, origin='manual'):
    """Добавить вручную. → 'added' | 'restored' (было удалено) | 'exists'."""
    now = dt.datetime.now().isoformat(timespec='seconds')
    r = conn.execute("SELECT status FROM directory WHERE kind=? AND key=?", (kind, key)).fetchone()
    with conn:
        if r is None:
            conn.execute("INSERT INTO directory VALUES(?,?,?,?,?,?,?)", (kind, key, display, origin, 'active', now, now)); res = 'added'
        elif r['status'] == 'blocked':
            conn.execute("UPDATE directory SET status='active', updated=? WHERE kind=? AND key=?", (now, kind, key)); res = 'restored'
        else:
            return 'exists'
        _bump(conn)
    return res

def dir_block(conn, kind, key, display=None):
    """Удалить: имя убирается из занятий и списков, автодобавление его не вернёт."""
    now = dt.datetime.now().isoformat(timespec='seconds')
    with conn:
        n = conn.execute("UPDATE directory SET status='blocked', updated=? WHERE kind=? AND key=?", (now, kind, key)).rowcount
        if not n and display:
            conn.execute("INSERT INTO directory VALUES(?,?,?,?,?,?,?)", (kind, key, display, 'file', 'blocked', now, now)); n = 1
        if n: _bump(conn)
    return n

def dir_register(conn, kind, items, origin='file'):
    """Автодобавление найденного в файлах. Уже известные (в т. ч. удалённые) не трогаем. → сколько добавлено."""
    now = dt.datetime.now().isoformat(timespec='seconds'); n = 0
    with conn:
        for key, display in items:
            n += conn.execute("INSERT OR IGNORE INTO directory VALUES(?,?,?,?,?,?,?)", (kind, key, display, origin, 'active', now, now)).rowcount
        if n: _bump(conn)
    return n

def dir_names_in_snapshot(conn, kind, sid):
    """Имена в снимке: [(ключ, самое частое написание)]."""
    if kind == 'teacher':
        rows = conn.execute("SELECT t.teacher k, t.display d, COUNT(*) n FROM snap_lesson sl JOIN lesson_teacher t ON t.hash=sl.hash "
                            "WHERE sl.snapshot_id=? GROUP BY t.teacher, t.display", (sid,)).fetchall()
        pairs = [(r['k'], r['d'], r['n']) for r in rows]
    else:
        rows = conn.execute("SELECT r.room d, COUNT(*) n FROM snap_lesson sl JOIN lesson_room r ON r.hash=sl.hash WHERE sl.snapshot_id=? GROUP BY r.room", (sid,)).fetchall()
        pairs = [(room_key(r['d']), r['d'], r['n']) for r in rows]
    best = {}
    for k, d, n in pairs:
        if k not in best or n > best[k][1]: best[k] = (d, n)
    return [(k, v[0]) for k, v in best.items()]

def dir_seeded(conn, kind):
    r = conn.execute("SELECT seeded FROM directory_meta WHERE kind=?", (kind,)).fetchone()
    return bool(r and r['seeded'])

def dir_set_seeded(conn, kind):
    with conn: conn.execute("INSERT INTO directory_meta(kind, seeded) VALUES(?,1) ON CONFLICT(kind) DO UPDATE SET seeded=1", (kind,))
