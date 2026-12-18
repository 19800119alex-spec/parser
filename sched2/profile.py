import copy, hashlib, os, re, yaml

def _merge(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out

def load_profile(path: str) -> dict:
    d = os.path.dirname(os.path.abspath(path))
    base = yaml.safe_load(open(os.path.join(d, '_defaults.yaml'), encoding='utf-8'))
    prof = _merge(base, yaml.safe_load(open(path, encoding='utf-8')))
    prof['_sha'] = hashlib.sha1(open(path, 'rb').read() + open(os.path.join(d, '_defaults.yaml'), 'rb').read()).hexdigest()[:12]
    return prof

def load_all(dirpath: str) -> dict:
    return {p['id']: p for p in (load_profile(os.path.join(dirpath, f)) for f in sorted(os.listdir(dirpath))
            if f.endswith('.yaml') and not f.startswith('_'))}

def variants(prof: dict) -> list:
    """Раскладки листов профиля. Профиль без `variants` — одна раскладка (layout/week/sheets верхнего уровня).
    С `variants` — несколько (например, обычные недели, сессия «по парам», сессия «по дням»): для каждого листа берётся первая,
    чья маска имени (sheets.include) подходит И чья раскладка опознана по содержимому — название листа не важно."""
    vs = prof.get('variants') or [{'name': 'main', 'sheets': prof.get('sheets'), 'layout': prof.get('layout'), 'week': prof.get('week')}]
    out = []
    for v in vs:
        m = {k: val for k, val in prof.items() if k != 'variants'}
        m.update({k: val for k, val in v.items() if k != 'name' and val is not None})
        m.setdefault('sheets', {'include': '.*'})
        m['_variant'] = v.get('name', 'main')
        out.append(m)
    return out

def detect_profile(profiles: dict, ws_texts: str):
    """Подобрать профиль по тексту первых ячеек (detect.text_regex)."""
    for p in profiles.values():
        rx = (p.get('detect') or {}).get('text_regex')
        if rx and re.search(rx, ws_texts):
            return p
    return None
