"""Разбор текста одной ячейки (набора строк) в «элементы»: занятие, самоподготовка, календарь, заметка.
Все регулярные выражения берутся из профиля (grammar:), код ничего не знает о конкретных файлах."""
import re, datetime as dt

MON = {m: i + 1 for i, m in enumerate(['января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря'])}

def _d(s):
    d, m, y = (int(x) for x in s.split('.'))
    y += 2000 if y < 100 else 0
    try: return dt.date(y, m, d)
    except ValueError: return None

def _norm_key(sur: str, i1: str, i2: str) -> str:
    return f"{sur.lower().replace('ё', 'е')} {i1.lower()}.{i2.lower()}."

def _display(sur: str, i1: str, i2: str) -> str:
    s = sur if not sur.isupper() else sur.capitalize()
    return f"{s} {i1}.{i2}."

class Grammar:
    def __init__(self, g: dict):
        self.g = g
        c = lambda k, fl=0: re.compile(g[k], fl)
        self.odd, self.even = c('parity_odd', re.I), c('parity_even', re.I)
        self.cancel = c('cancel', re.I)
        self.rng, self.rng_w = c('time_range'), c('time_range_words')
        self.t_colon, self.t_dot = c('time_single_colon'), c('time_single_dot')
        self.teacher, self.room, self.bare_room = c('teacher'), c('room'), c('bare_room')
        self.url = c('url', re.I)
        self.service, self.hybrid = c('service_line', re.I), c('hybrid', re.I)
        self.place, self.flow = c('place_line', re.I), c('flow_line', re.I)
        self.note, self.selfstudy = c('note_line', re.I), c('selfstudy_markers', re.I)
        self.cal_line, self.cal_head = c('calendar_line', re.I), c('calendar_head', re.I)
        self.d_moved, self.d_from, self.d_until = c('date_moved', re.I), c('date_from', re.I), c('date_until', re.I)
        self.d_list, self.d_plain = c('date_list', re.I), c('date_plain')
        self.par_re = re.compile(r'^(?P<pre>[\d:.,;\s-]*?)\s*(?P<p>нечетн\w*|четн\w*)\s+недел\w*\s*[:.\-–]?\s*(?P<rest>.*)$', re.I)
        self.d_range, self.role = c('date_range'), c('role_line', re.I)
        self.types = g['lesson_types']
        self._type_keys = sorted(self.types, key=len, reverse=True)       # «курс» раньше «к…», «лаб» раньше «л»
        self.type_re = re.compile(r'\(\s*(' + '|'.join(re.escape(k) for k in self._type_keys) + r')[^)]*\)', re.I)
        self.t_start_line = re.compile(r'^\s*(?P<h>\d{1,2})[:.](?P<m>\d{2})(?![\d:]|\.\d)\s*(?P<rest>.*)$')

    def _type_of(self, prefix):
        p = prefix.lower()
        return next(self.types[k] for k in self._type_keys if p.startswith(k))

    def lesson_type(self, subject):
        m = self.type_re.search(subject or '')
        if not m: return None, None
        return self._type_of(m.group(1)), m.group(0)

    # --- нормализация значений, введённых вручную (правки в интерфейсе) ---
    def parse_teacher(self, text):
        """'Иванов И. И.' -> ('иванов и.и.', 'Иванов И.И.'); ValueError, если это не «Фамилия И.О.»."""
        orig = text.strip()
        text = re.sub(r'(^|[\s.\-])([а-яё])', lambda x: x[1] + x[2].upper(), orig)   # ввод строчными
        m = self.teacher.search(text + ' ')
        if not m: raise ValueError(f'Не похоже на «Фамилия И.О.»: {orig!r}')
        return _norm_key(m['sur'], m['i1'], m['i2']), _display(m['sur'], m['i1'], m['i2'])

    def parse_rooms(self, text):
        """'216', 'ауд.216', 'ауд. 316, 318' -> ['ауд. 216'], ...; ValueError без номера."""
        text = text.strip()
        m = self.room.search(text)
        nums = re.split(r'\s*(?:,|и|/|;)\s*', m['rooms']) if m else (re.split(r'\s*(?:,|;|/)\s*', text) if re.fullmatch(r'\d{1,4}[а-яА-Яa-zA-Z]?(?:\s*[,;/]\s*\d{1,4}[а-яА-Яa-zA-Z]?)*', text) else [])
        if not nums: raise ValueError(f'Укажите номер аудитории, например «216»: {text!r}')
        return [f'ауд. {n.strip()}' for n in nums]

    # --- разбивка по чётности ---
    def split_parity(self, lines):
        segs, cur, par = [], [], None
        for ln in lines:
            m = self.par_re.match(ln)
            if m:
                if cur: segs.append((par, cur))
                par = 'odd' if m['p'].lower().startswith('не') else 'even'
                head = ' '.join(x for x in (m['pre'].strip(' ;,'), m['rest'].strip()) if x)
                cur = [head] if head else []
            else:
                cur.append(ln)
        if cur: segs.append((par, cur))
        return segs

    def analyze(self, lines, parity=None):
        raw = "\n".join(lines)
        it = dict(parity=parity, subject='', ltype=None, teachers=[], teacher_keys=[], rooms=[], links=[],
                  online=False, hybrid=False, cancelled=False, cancel_date=None, t_range=None, t_start=None,
                  places=[], notes=[], kind='lesson', raw=raw, d_from=None, d_until=None, d_moved=None, d_only=[], d_range=None, has_staff=False)
        # календарь дат (пн 09 23 ...) — не занятие
        n_cal = sum(1 for l in lines if self.cal_line.match(l))
        if n_cal >= 2 and any(self.cal_head.match(l) for l in lines):
            it['kind'] = 'calendar'; return it
        subj, closed = [], False
        for ln in lines:
            s = ln
            note_src = ln                      # примечания выводим как написано (без вырезанных дат/времени)
            m = self.cancel.match(s)
            if m:
                it['cancelled'] = True; it['cancel_date'] = m.group('date'); s = s[m.end():]; note_src = note_src[m.end():]
            m = self.d_range.search(s)
            if m:                                   # «18.01-22.01.2027» — срок, а не дата и не время занятия
                it['d_range'] = (m['d1'], m['d2']); s = s[:m.start()] + ' ' + s[m.end():]
            for rx in (self.rng, self.rng_w):
                m = rx.search(s)
                if m and not it['t_range']:
                    a, b = int(m['h1']) * 60 + int(m['m1']), int(m['h2']) * 60 + int(m['m2'])
                    if a < b: it['t_range'] = (a, b); s = s[:m.start()] + ' ' + s[m.end():]
            m = self.d_moved.search(s)
            if m: it['d_moved'] = _d(m['d']); s = s[:m.start()] + ' ' + s[m.end():]
            m = self.d_from.search(s)
            if m: it['d_from'] = _d(m['d']); s = s[:m.start()] + ' ' + s[m.end():]
            m = self.d_until.search(s)
            if m: it['d_until'] = _d(m['d']); s = s[:m.start()] + ' ' + s[m.end():]
            for m in list(self.d_list.finditer(s)):
                for dd in re.split(r'\s*,\s*', m['days']): it['d_only'].append((int(dd), MON[m['mon'].lower()]))
            s = self.d_list.sub(' ', s)
            for m in self.d_plain.finditer(s):
                d_ = _d(m['d'])
                if d_: it['d_only'].append(d_)
            s = self.d_plain.sub(' ', s)
            for u in self.url.findall(s): it['links'].append(u.rstrip(').,;'))
            s = self.url.sub(' ', s)
            found = False
            for m in self.teacher.finditer(s):
                k = _norm_key(m['sur'], m['i1'], m['i2'])
                if k not in it['teacher_keys']:
                    it['teacher_keys'].append(k); it['teachers'].append(_display(m['sur'], m['i1'], m['i2']))
                found = True
            s = self.teacher.sub(' ', s)
            for m in self.room.finditer(s):
                for r in re.split(r'\s*(?:,|и|/|;)\s*', m['rooms']):
                    r = f"ауд. {r.strip()}"
                    if r not in it['rooms']: it['rooms'].append(r)
                found = True
            s = self.room.sub(' ', s)
            if not it['rooms'] and not found:
                m = self.bare_room.search(s)
                if m: it['rooms'].append(f"ауд. {m['room']}"); s = s[:m.start()]; found = True
            if not it['t_start'] and not it['t_range']:
                m = self.t_colon.search(s) or self.t_dot.search(s)
                if m and int(m['h']) < 24 and int(m['m']) < 60:
                    it['t_start'] = int(m['h']) * 60 + int(m['m']); s = s[:m.start()] + ' ' + s[m.end():]
            else:                                   # время уже известно: у второго потока «10:15 поток "В" …» убираем его из строки
                m = self.t_start_line.match(s)
                if m and m['rest'].strip(): s = m['rest']
            s = re.sub(r'\s+', ' ', s).strip(' ,;.-–—')
            if self.hybrid.search(s): it['hybrid'] = True
            if not s:
                closed = closed or found; continue
            if self.role.match(s):                  # «Комиссия» вместо преподавателя
                it['has_staff'] = True; it['notes'].append(s); closed = True; continue
            if self.service.match(s):
                it['online'] = True; it['places'].append(s); closed = closed or found; continue
            if self.place.match(s) or self.flow.match(s):
                it['places'].append(s); closed = closed or found; continue
            if self.note.match(s) or (closed and not found):
                it['notes'].append(re.sub(r'\s+', ' ', note_src).strip(' ,;')); closed = closed or found; continue
            subj.append(s); closed = closed or found
        it['subject'] = re.sub(r'\s+', ' ', ' '.join(subj)).strip()
        m = self.type_re.search(it['subject'])
        it['type_raw'] = None
        if m:
            it['ltype'] = self._type_of(m.group(1)); it['type_raw'] = m.group(0)
        if any(re.search(r'moodle|bbb|teams|zoom|онлайн', p, re.I) for p in it['places'] + it['links']):
            it['online'] = True
        notes_txt = ' '.join(it['notes'])
        if self.selfstudy.search(notes_txt) or (not it['teachers'] and not it['rooms'] and it['notes'] and it['subject']):
            it['kind'] = 'selfstudy'
        elif not it['subject'] and not it['teachers'] and not it['rooms']:
            it['kind'] = 'note'
        elif not it['teachers'] and not it['rooms'] and not it['ltype']:
            it['kind'] = 'event'          # собрание, тестирование, объявление: не занятие в аудитории
        return it

    # --- ячейка с несколькими занятиями (сессия): «17:40 Название 1» / «19:15 Название 2» / общие преподаватель и аудитория ---
    def _is_new_title(self, ln, cur):
        m = self.t_start_line.match(ln)
        # делим, только если предыдущее название — самостоятельное занятие: начинается со времени или имеет тип «(зачет)», «(экзамен)»…
        if not m or not any(self._is_title_line(x) and (self.t_start_line.match(x) or self.type_re.search(x)) for x in cur): return False
        r = m['rest'].strip()
        return bool(r) and bool(re.match(r'[«"“А-ЯЁA-Z0-9]', r)) and not (
            self.teacher.search(r) or self.room.search(r) or self.flow.match(r) or self.place.match(r)
            or self.note.match(r) or self.service.match(r) or self.role.match(r) or self.cancel.match(r)
            or re.match(r'[-–—]\s*\d', r))

    def _is_title_line(self, ln):
        r = (self.t_start_line.match(ln)['rest'] if self.t_start_line.match(ln) else ln).strip()
        return bool(r) and not (self.teacher.search(r) or self.room.search(r) or self.flow.match(r) or self.place.match(r)
                                or self.note.match(r) or self.service.match(r) or self.role.match(r) or self.cancel.match(r))

    def split_lessons(self, lines):
        groups = [[]]
        for ln in lines:
            if groups[-1] and self._is_new_title(ln, groups[-1]): groups.append([ln])
            else: groups[-1].append(ln)
        return groups

    def analyze_cell(self, lines, parity=None):
        """Строки ячейки → список занятий. Занятия без своих преподавателя/аудитории получают общие из последнего."""
        items = [self.analyze(part, parity) for part in self.split_lessons(lines)]
        if len(items) > 1:
            last = items[-1]
            for it in items[:-1]:
                if it['kind'] == 'lesson' and not it['teachers'] and not it['rooms'] and not it['places']:
                    for k in ('teachers', 'teacher_keys', 'rooms', 'links'): it[k] = list(last[k])
                    it['has_staff'] = it['has_staff'] or last['has_staff']
                    it['online'] = it['online'] or last['online']
        return items

def norm_text(lines):
    return re.sub(r'\s+', ' ', ' '.join(lines)).strip().lower()
