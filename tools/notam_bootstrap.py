"""Checks the server's NOTAMs against the NMS-API Initial Load file (AIXM, gzipped): writes SQL
that adds what's missing and removes what's gone. Usage: bootstrap.py il.gz out.sql copy.sql
Without copy.sql (the server's own copy) it writes a first load that replaces everything."""
import gzip, json, re, sqlite3, sys, datetime, xml.etree.ElementTree as ET
from collections import defaultdict

NS = {
    'event': 'http://www.aixm.aero/schema/5.1/event',
    'fnse': 'http://www.aixm.aero/schema/5.1/extensions/FAA/FNSE',
    'gml': 'http://www.opengis.net/gml/3.2',
    'msg': 'http://www.aixm.aero/schema/5.1/message',
}
GML_ID = '{http://www.opengis.net/gml/3.2}id'

def iso(stamp):
    """202611071100 -> 2026-11-07T11:00:00Z; PERM and others pass through."""
    if stamp and re.fullmatch(r'\d{12}', stamp):
        return f'{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[8:10]}:{stamp[10:12]}:00Z'
    if stamp and re.fullmatch(r'\d{12}EST', stamp):
        return iso(stamp[:12]) + 'EST'
    return stamp

def text(el, path):
    found = el.find(path, NS)
    return found.text.strip() if found is not None and found.text else None

def normalize(member):
    message = member.find('msg:AIXMBasicMessage', NS)
    notam = member.find('.//event:NOTAM', NS)
    if message is None or notam is None:
        return None
    ext = member.find('.//fnse:EventExtension', NS)
    series, number, year = text(notam, 'event:series'), text(notam, 'event:number'), text(notam, 'event:year')
    translations = []
    for tr in notam.findall('event:translation/event:NOTAMTranslation', NS):
        body = text(tr, 'event:simpleText')
        if body is None:
            div = tr.find('event:formattedText', NS)
            body = ''.join(div.itertext()).strip() if div is not None else None
        if body:
            translations.append({'type': text(tr, 'event:type'), 'text': body})
    # Notam numbers the way the API's GeoJSON writes them: A0753/26, or 11/172 domestic.
    shown = number
    if series and number and year and number.isdigit():
        shown = f'{series}{int(number):04d}/{year[2:]}'
    elif translations and translations[0]['text'].startswith('!'):
        m = re.match(r'!\S+\s+(\d+/\d+)', translations[0]['text'])
        if m: shown = m.group(1)
    n = {
        'id': message.get(GML_ID),
        'number': shown,
        'series': series,
        'year': year,
        'type': text(notam, 'event:type'),
        'issued': text(notam, 'event:issued'),
        'location': text(notam, 'event:location'),
        'icaoLocation': text(ext, 'fnse:icaoLocation') if ext is not None else None,
        'effectiveStart': iso(text(notam, 'event:effectiveStart')),
        'effectiveEnd': iso(text(notam, 'event:effectiveEnd')),
        'text': text(notam, 'event:text'),
        'classification': text(ext, 'fnse:classification') if ext is not None else None,
        'accountId': text(ext, 'fnse:accountId') if ext is not None else None,
        'lastUpdated': text(ext, 'fnse:lastUpdated') if ext is not None else None,
        'selectionCode': text(notam, 'event:selectionCode'),
        'schedule': text(notam, 'event:schedule'),
        'coordinates': text(notam, 'event:coordinates'),
        'radius': text(notam, 'event:radius'),
        'translations': translations,
    }
    return {k: v for k, v in n.items() if v not in (None, '', [])}

LIMIT = 90_000  # D1 rejects SQL statements over 100 KB
SETTLING = datetime.timedelta(minutes=10)  # changes newer than this may not have reached the file yet

def chunks(items):
    """Splits a location's NOTAMs into JSON arrays that each stay under the limit."""
    out, current, size = [], [], 2
    for item in items:
        piece = json.dumps(item, separators=(',', ':'), ensure_ascii=False)
        if len(piece) > LIMIT - 10:
            piece = json.dumps({**item, 'translations': [], 'text': item.get('text', '')[:LIMIT // 2]}, separators=(',', ':'), ensure_ascii=False)
        if current and size + len(piece) + 1 > LIMIT:
            out.append('[' + ','.join(current) + ']'); current, size = [], 2
        current.append(piece); size += len(piece) + 1
    if current: out.append('[' + ','.join(current) + ']')
    return out

def sql(s): return "'" + s.replace("'", "''") + "'"

def moment(stamp):
    """A NOTAM's time as a datetime; None for PERM, missing or unreadable ones."""
    try: return datetime.datetime.fromisoformat(re.sub(r'EST$', '', stamp or '').replace('Z', '+00:00'))
    except ValueError: return None

def in_force(n, now):
    """What the server would show (isActive in src/index.js)."""
    end = moment(n.get('effectiveEnd'))
    if end is None or end > now: return True
    return n['effectiveEnd'].endswith('EST') and len(n['location']) == 4 and end > now - datetime.timedelta(days=90)

def read_copy(path):
    """The server's own copy, from `wrangler d1 export ... --table loc_notams --no-schema`."""
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE loc_notams (loc TEXT, part INTEGER, data TEXT, updated TEXT)')
    with open(path, encoding='utf-8') as f: db.executescript(f.read())
    copy = defaultdict(list)
    for loc, data in db.execute('SELECT loc, data FROM loc_notams ORDER BY loc, part'): copy[loc].extend(json.loads(data))
    return copy

def repair(ours, theirs, stamp, now):
    """Compares the server's copy with the FAA's file. Returns the locations to rewrite, and the counts.

    A NOTAM in both keeps the server's version: the file leaves out details the change feed has,
    such as the Q-code on thousands of overseas NOTAMs.
    """
    settled = moment(stamp) - SETTLING
    updated = lambda n: moment(n.get('lastUpdated')) or settled
    counts = dict.fromkeys(('same', 'missing', 'gone', 'outdated'), 0)
    changed, differences = {}, []
    for loc in ours.keys() | theirs.keys():
        mine, faa = ({n['id']: n for n in side.get(loc, [])} for side in (ours, theirs))
        keep, touched = {}, False
        for id, n in mine.items():
            twin = faa.get(id)
            kind = 'same'
            if twin is None and in_force(n, now) and updated(n) < settled: kind = 'gone'
            elif twin and updated(twin) > updated(n) + datetime.timedelta(minutes=1): kind = 'outdated'
            if kind != 'gone': keep[id] = twin if kind == 'outdated' else n
            if twin or kind != 'same': counts[kind] += 1
            if kind != 'same': touched = True; differences.append((kind, n))
        for id, n in faa.items():
            if id not in mine and in_force(n, now):
                keep[id] = n; touched = True; counts['missing'] += 1; differences.append(('missing', n))
        if touched: changed[loc] = list(keep.values())
    return changed, counts, differences

def main(src, out, copy=None):
    by_loc = defaultdict(list)
    stamp = None
    with gzip.open(src, 'rb') as f:
        for event, el in ET.iterparse(f, events=('start', 'end')):
            if event == 'start':
                if stamp is None and el.tag.endswith('FeatureCollection'):
                    stamp = el.get('timeStamp')
                continue
            if el.tag == '{http://www.opengis.net/wfs/2.0}member':
                n = normalize(el)
                el.clear()
                if n and n.get('type') != 'C' and n.get('location'):
                    by_loc[n['location']].append(n)
    clock = datetime.datetime.now(datetime.timezone.utc)
    now = clock.strftime('%Y-%m-%dT%H:%M:%SZ')
    total = sum(map(len, by_loc.values()))
    report = {'notams': total, 'locations': len(by_loc), 'fileTimeStamp': stamp}
    differences = []
    rows = by_loc
    if copy:
        ours = read_copy(copy)
        have = sum(in_force(n, clock) for items in ours.values() for n in items)
        if total < 0.8 * have:
            sys.exit(f'The file has {total} NOTAMs and the server {have}: it looks incomplete, so nothing was changed.')
        rows, counts, differences = repair(ours, by_loc, stamp, clock)
        report.update(counts, locationsToRewrite=len(rows))
    with open(out, 'w', encoding='utf-8') as o:
        if not copy: o.write('DELETE FROM loc_notams;\n')
        for loc, items in rows.items():
            if copy: o.write(f'DELETE FROM loc_notams WHERE loc = {sql(loc)};\n')
            for part, blob in enumerate(chunks(items)):
                o.write(f'INSERT INTO loc_notams (loc, part, data, updated) VALUES ({sql(loc)}, {part}, {sql(blob)}, {sql(now)});\n')
        # The next sync asks again for everything since a little before the file was made.
        since = ((moment(stamp) or clock) - SETTLING).strftime('%Y-%m-%dT%H:%M:%SZ')
        o.write(f"INSERT OR REPLACE INTO meta (k, v) VALUES ('last_sync', {sql(since)});\n")
        o.write(f"INSERT OR REPLACE INTO meta (k, v) VALUES ('last_full_load', {sql(now)});\n")
    print(json.dumps(report))
    return report, differences

if __name__ == '__main__':
    main(*sys.argv[1:4])
