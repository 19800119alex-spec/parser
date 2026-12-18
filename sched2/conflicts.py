"""Конфликты — это SQL-запрос по снимкам: пересечение интервалов в один день."""
BASE = """
WITH L AS (
  SELECT DISTINCT l.hash, l.flow_key, l.tflow, l.date, l.start_min, l.end_min, l.subject, l.online, l.time_src
  FROM snap_lesson sl JOIN lesson l ON l.hash = sl.hash
  WHERE sl.snapshot_id IN ({ids}) AND l.kind='lesson' AND l.active=1 AND l.cancelled=0 {extra})
"""
Q = {
 'teacher': BASE + """
  SELECT 'teacher' kind, t.display entity, a.date, MAX(a.start_min,b.start_min) s, MIN(a.end_min,b.end_min) e, a.hash ha, b.hash hb
  FROM L a JOIN lesson_teacher t ON t.hash=a.hash
  JOIN lesson_teacher t2 ON t2.teacher=t.teacher AND t2.hash<>t.hash
  JOIN L b ON b.hash=t2.hash AND a.hash<b.hash AND a.date=b.date AND a.start_min<b.end_min AND b.start_min<a.end_min
  WHERE a.tflow<>b.tflow""",
 'room': BASE + """
  SELECT 'room' kind, r.room entity, a.date, MAX(a.start_min,b.start_min) s, MIN(a.end_min,b.end_min) e, a.hash ha, b.hash hb
  FROM L a JOIN lesson_room r ON r.hash=a.hash
  JOIN lesson_room r2 ON r2.room=r.room AND r2.hash<>r.hash
  JOIN L b ON b.hash=r2.hash AND a.hash<b.hash AND a.date=b.date AND a.start_min<b.end_min AND b.start_min<a.end_min
  WHERE a.flow_key<>b.flow_key""",
 'group': BASE + """
  SELECT 'group' kind, g.grp entity, a.date, MAX(a.start_min,b.start_min) s, MIN(a.end_min,b.end_min) e, a.hash ha, b.hash hb
  FROM L a JOIN lesson_group g ON g.hash=a.hash
  JOIN lesson_group g2 ON g2.grp=g.grp AND g2.hash<>g.hash
  JOIN L b ON b.hash=g2.hash AND a.hash<b.hash AND a.date=b.date AND a.start_min<b.end_min AND b.start_min<a.end_min
  WHERE a.flow_key<>b.flow_key""",
}
fmt = lambda m: f"{m // 60:02d}:{m % 60:02d}"

def find(conn, snapshot_ids, kinds=('teacher', 'room'), week=None, min_overlap=1):
    ids = ','.join(str(int(i)) for i in snapshot_ids)
    extra = f"AND l.week_start='{week}'" if week else ''
    out = []
    for k in kinds:
        for r in conn.execute(Q[k].format(ids=ids, extra=extra)):
            if r['e'] - r['s'] < min_overlap: continue
            les = []
            for h in (r['ha'], r['hb']):
                x = conn.execute("SELECT l.*, (SELECT group_concat(grp,', ') FROM lesson_group WHERE hash=l.hash) grps,"
                                 " (SELECT group_concat(display,', ') FROM lesson_teacher WHERE hash=l.hash) teachers,"
                                 " (SELECT group_concat(room,', ') FROM lesson_room WHERE hash=l.hash) rooms,"
                                 " (SELECT group_concat(sheet||'!'||cells,' | ') FROM snap_lesson WHERE hash=l.hash AND snapshot_id IN (%s)) loc FROM lesson l WHERE hash=?" % ids, (h,)).fetchone()
                les.append(dict(x))
            soft = any(x['online'] or x['hybrid'] for x in les)   # онлайн/гибрид: проверить, но менее критично
            out.append(dict(kind=k, soft=soft, entity=r['entity'], date=r['date'], start=r['s'], end=r['e'], lessons=les, ids=(r['ha'], r['hb'])))
    return sorted(out, key=lambda c: (c['date'], c['start'], c['kind']))
