"""Календарь: семестры, номера недель и сессионные недели. Номер недели — главный ключ для всех файлов.

Каждая неделя нумеруется от начала СЕМЕСТРА, в который попадает её дата; нумерация продолжается (17, 18, … 22, 23) до начала
следующего семестра, а там начинается с 1. Номера сессионных недель задаются для каждого семестра отдельно.
Листы «1», «2», … очного файла знают только номер — их даты считаются по «текущему» семестру (по умолчанию — тому, что уже начался
на сегодня; можно указать явно). Недели, у которых дата известна (заочное, ШКИЗ, листы сессии), определяются по самой дате."""
import datetime as dt
import re

def monday(d): return d - dt.timedelta(days=d.weekday())

def parse_date(v):
    if isinstance(v, dt.datetime): return v.date()
    if isinstance(v, dt.date): return v
    s = str(v).strip()
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d.%m.%y'):
        try: return dt.datetime.strptime(s, fmt).date()
        except ValueError: pass
    raise ValueError(f'Неверная дата семестра: {v!r} (ожидается ГГГГ-ММ-ДД или ДД.ММ.ГГГГ)')

def parse_weeks(spec):
    """[17, '18', '19-21'] → [17, 18, 19, 20, 21]."""
    out = set()
    for item in (spec or []):
        if isinstance(item, int): out.add(item); continue
        s = str(item).strip()
        m = re.fullmatch(r'(\d+)\s*[-–—]\s*(\d+)', s)
        if m: a, b = int(m[1]), int(m[2]); out.update(range(min(a, b), max(a, b) + 1))
        elif re.fullmatch(r'\d+', s): out.add(int(s))
        else: raise ValueError(f'Неверный номер недели сессии: {item!r} (число или диапазон, например 19-21)')
    return sorted(out)

class Semester:
    def __init__(self, start, session_weeks=(), name=None):
        self.start = monday(start)
        self.session_weeks = frozenset(session_weeks or ())
        self.name = name or f'семестр с {self.start:%d.%m.%Y}'

    def number(self, d): return (monday(d) - self.start).days // 7 + 1
    def monday_of(self, n): return self.start + dt.timedelta(weeks=n - 1)

class Calendar:
    def __init__(self, semester_start=None, session_weeks=(), semesters=None, current='auto', today=None):
        """Один семестр — Calendar(начало, сессионные недели); несколько — Calendar(semesters=[Semester, …])."""
        if semesters is None:
            semesters = [Semester(semester_start, session_weeks)] if semester_start else []
        self.semesters = sorted(semesters, key=lambda s: s.start)
        self.current_spec = current if current not in (None, '') else 'auto'
        self._today = today

    @classmethod
    def from_raw(cls, raw):
        raw = raw or {}
        sems = []
        if raw.get('semesters'):
            for i, r in enumerate(raw['semesters'], 1):
                if not isinstance(r, dict) or not (r.get('start') or r.get('semester_start')):
                    raise ValueError(f'calendar.semesters[{i}]: укажите start — понедельник первой недели семестра')
                sems.append(Semester(parse_date(r.get('start') or r.get('semester_start')), parse_weeks(r.get('session_weeks')),
                                     str(r['name']) if r.get('name') else None))
            if len({s.start for s in sems}) != len(sems): raise ValueError('calendar.semesters: у двух семестров одинаковая дата начала')
        elif raw.get('semester_start'):                                   # короткая запись для одного семестра
            sems = [Semester(parse_date(raw['semester_start']), parse_weeks(raw.get('session_weeks')))]
        cal = cls(semesters=sems, current=raw.get('current', 'auto'))
        if cal.current_spec != 'auto' and cal.semesters and cal._by_spec(cal.current_spec) is None:
            raise ValueError(f"calendar.current: нет семестра «{cal.current_spec}» (доступны: {', '.join(s.name for s in cal.semesters)} или auto)")
        return cal

    # ---- выбор семестра ----
    @property
    def configured(self): return bool(self.semesters)
    @property
    def start(self): return self.semesters[0].start if self.semesters else None   # для обратной совместимости
    @property
    def multi(self): return len(self.semesters) > 1

    def today(self): return self._today or dt.date.today()

    def semester_of(self, d):
        """Семестр, в период которого попадает дата (последний начавшийся к этой дате); до первого семестра — None."""
        m = monday(d)
        found = None
        for s in self.semesters:
            if s.start <= m: found = s
        return found

    def _by_spec(self, spec):
        for i, s in enumerate(self.semesters, 1):
            if str(spec) in (s.name, str(i)): return s
        return None

    def current(self):
        """Семестр, по которому датируются листы с номером недели без даты: явный (calendar.current) или начавшийся к сегодняшнему дню."""
        if not self.semesters: return None
        if self.current_spec != 'auto': return self._by_spec(self.current_spec)
        return self.semester_of(self.today()) or self.semesters[0]

    # ---- номера и даты ----
    def number(self, d):
        s = self.semester_of(d)
        return s.number(d) if s else None
    def monday_of(self, n):
        return self.current().monday_of(n)
    def is_session(self, x):
        """x — дата (сессия ли неделя этого дня) или номер недели в текущем семестре."""
        if isinstance(x, dt.date):
            s = self.semester_of(x)
            return bool(s and s.number(x) in s.session_weeks)
        c = self.current()
        return bool(c and x in c.session_weeks)
    def semester_name(self, d):
        s = self.semester_of(d)
        return s.name if s else None
