"""Консольная утилита: разбор файла, снимки, история, конфликты, проблемы.  python -m sched2 --help"""
import argparse, hashlib, os, sys
import openpyxl
from . import db as D, conflicts as cf
from .engine import parse_workbook, txt
from .profile import detect_profile, load_all

def sha(p): return hashlib.sha256(open(p, 'rb').read()).hexdigest()

def pick_profile(P, path, forced=None):
    if forced: return P[forced]
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    head = ' '.join(txt(v) for ws in wb.worksheets[:2] for row in ws.iter_rows(min_row=1, max_row=3, max_col=16, values_only=True) for v in row)
    p = detect_profile(P, head)
    if not p: sys.exit('Профиль не определён: добавьте profiles/<имя>.yaml с detect.text_regex')
    return p

def main():
    ap = argparse.ArgumentParser(prog='sched2')
    ap.add_argument('--profiles', default=os.path.join(os.path.dirname(__file__), '..', 'profiles'))
    ap.add_argument('--db', default='schedule.db')
    ap.add_argument('--semester-start', help='понедельник 1-й недели (ГГГГ-ММ-ДД) — как calendar.semester_start в config.yaml')
    ap.add_argument('--session-weeks', default='', help='сессионные недели, например 17,18,19-21')
    sp = ap.add_subparsers(dest='cmd', required=True)
    c = sp.add_parser('commit', help='разобрать xlsx и записать снимок'); c.add_argument('file'); c.add_argument('--profile'); c.add_argument('--source')
    c = sp.add_parser('conflicts', help='конфликты по текущим снимкам'); c.add_argument('--kinds', default='teacher,room'); c.add_argument('--week')
    sp.add_parser('log', help='история снимков')
    c = sp.add_parser('diff', help='что изменилось между снимками'); c.add_argument('a', type=int); c.add_argument('b', type=int)
    c = sp.add_parser('issues', help='проблемы разбора (адреса ячеек)'); c.add_argument('--severity', default='warn,error')
    a = ap.parse_args()
    P = load_all(a.profiles); conn = D.connect(a.db)
    if a.cmd == 'commit':
        prof = pick_profile(P, a.file, a.profile)
        from .semester import Calendar
        cal = Calendar.from_raw({'semester_start': a.semester_start, 'session_weeks': [x for x in a.session_weeks.split(',') if x]})
        res = parse_workbook(a.file, prof, calendar=cal)
        if res['stats'].get('sheets_ok', 0) == 0: sys.exit('Файл не разобран ни одним листом — HEAD не изменён')
        sid = D.commit(conn, a.source or prof['id'], res, sha(a.file), prof)
        print(f"snapshot #{sid}" if sid else 'без изменений (nothing to commit)', f"| lessons={len(res['lessons'])} issues={len(res['issues'])}")
    elif a.cmd == 'log':
        for r in D.log(conn):
            print(f"#{r['id']:<3}{'*' if r['head'] else ' '} {r['created']} {r['source']:<18} lessons={r['n_lessons']:<5} issues={r['n_issues']:<4} parent={r['parent_id']}")
    elif a.cmd == 'diff':
        d = D.diff(conn, a.a, a.b)
        print(f"+{len(d['added'])} -{len(d['removed'])} ~{len(d['changed'])}")
        for x in d['changed'][:20]: print('  ~', x['date'], x['groups'], x['subject'][:40], x['changes'])
        for x in d['added'][:10]: print('  +', x['date'], x['groups'], x['subject'][:50])
        for x in d['removed'][:10]: print('  -', x['date'], x['groups'], x['subject'][:50])
    elif a.cmd == 'conflicts':
        for x in cf.find(conn, D.head_ids(conn), a.kinds.split(','), a.week):
            print(f"{x['date']} {cf.fmt(x['start'])}–{cf.fmt(x['end'])} {x['kind']:<7} {x['entity']}{'  (онлайн/гибрид)' if x['soft'] else ''}")
            for l in x['lessons']: print(f"     • {cf.fmt(l['start_min'])}–{cf.fmt(l['end_min'])} {l['subject'][:48]} | {l['teachers']} | {l['rooms']} | {l['grps']} | {l['loc']}")
    elif a.cmd == 'issues':
        sev = a.severity.split(',')
        for sid in D.head_ids(conn):
            for r in D.issues_of(conn, sid):
                if r['severity'] in sev: print(f"[{r['severity']}] {r['code']:<20} {r['sheet']}!{r['cell']:<14} {r['message'][:110]}")

if __name__ == '__main__': main()
