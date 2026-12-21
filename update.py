"""Assalil catalogue. Python 3.11+, no packages. Run from the repository root."""
import argparse
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
from html import unescape
import json
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

ROOT = 'https://my.radioalgerie.dz'
FEED = ROOT + '/ar/podcasts/22/feed.rss'
ARCHIVE = ROOT + '/ar/node/22'
OUT = Path('public')
MONTHS = 'جانفي فيفري مارس أفريل ماي جوان جويلية أوت سبتمبر أكتوبر نوفمبر ديسمبر'.split()
MONTH = {m: i for i, m in enumerate(MONTHS, 1)}
MONTH.update({'يناير':1,'فبراير':2,'أبريل':4,'ابريل':4,'مايو':5,'يونيو':6,
              'يوليو':7,'أغسطس':8,'اغسطس':8,'اوت':8,'أكتوبر':10,'اكتوبر':10})

def date_iso(raw):
    m = re.search(r'(\d{1,2})\s+(\S+)\s+(\d{4})', raw)
    if m and m[2] in MONTH:
        return datetime(int(m[3]), MONTH[m[2]], int(m[1])).date().isoformat()
    return parsedate_to_datetime(raw).date().isoformat()

def request(url, probe=False):
    headers = {'User-Agent':'AssalilCatalogue/1.0'}
    if probe:
        headers['Range'] = 'bytes=0-1023'
        headers['Accept-Encoding'] = 'identity'
    return urlopen(Request(url, headers=headers), timeout=25)

def fetch(url):
    for attempt in range(3):
        try:
            with request(url) as res:
                data = res.read(2_000_001)
                if len(data) > 2_000_000:
                    raise ValueError('Unexpectedly large metadata response')
                return data.decode('utf-8-sig')
        except OSError:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))

def probe(url):
    # Read only the first kilobyte. A transient network error is not a deletion.
    try:
        with request(url, True) as res:
            if res.status in (200, 206) and res.headers.get_content_type() in (
                'audio/mpeg', 'audio/mp3', 'application/octet-stream'):
                b = res.read(1024)
                if b.startswith(b'ID3') or re.search(b'\xff[\xe0-\xff]', b):
                    return 'available'
    except HTTPError as err:
        if err.code in (404, 410):
            return 'missing'
    except OSError:
        pass
    return 'unknown'

def episode(page, title, day, src):
    m = re.fullmatch(r'/ar/node/(\d+)', urlsplit(page).path)
    audio = urljoin(ROOT, unescape(src.strip()))
    u = urlsplit(audio)
    if (not m or m[1] == '22' or u.scheme != 'https' or
        u.netloc not in ('my.radioalgerie.dz', 'podcast.radioalgerie.dz') or
        not u.path.lower().endswith('.mp3')):
        raise ValueError('Unexpected episode ID or audio host')
    return dict(id=int(m[1]), title=' '.join(title.split()) or 'السليل',
                published=day, page_url=ROOT + m[0], audio_url=audio)

def rss(xml):
    items = []
    for item in ET.fromstring(xml).findall('./channel/item'):
        enc = item.find('enclosure')
        if enc is None:
            continue
        items.append(episode(item.findtext('guid','').strip(), item.findtext('title',''),
                             date_iso(item.findtext('pubDate','')), enc.attrib['url']))
    if not items:
        raise ValueError('Empty RSS. Keeping previous data.')
    return items

def archive_page(doc):
    rows = re.split(r'<div\b[^>]*class="[^"]*\bepisode-row\b[^"]*"', doc)[1:]
    if not rows:
        raise ValueError('Archive layout changed or page empty')
    out = []
    for row in rows:
        row = row.split('class="js-pager__items')[0]
        a = re.search(r'<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', row, re.S)
        day = re.search(r'\b(\d{2}/\d{2}/\d{4})\b', row)
        src = re.search(r'<(?:source|audio)\b[^>]*\bsrc="([^"]+)"', row)
        if not (a and day):
            raise ValueError('Unexpected archive row')
        if not src:
            print('No audio enclosure for', a[1])
            continue
        out.append(episode(a[1], unescape(re.sub('<[^>]+>', '', a[2])),
                           datetime.strptime(day[1], '%d/%m/%Y').date().isoformat(), src[1]))
    return out, bool(re.search(r'rel="next"', doc))

def history():
    seen = set()
    for i in range(200):
        rows, more = archive_page(fetch(ARCHIVE + (f'?page={i}' if i else '')))
        if rows and all(e['id'] in seen for e in rows):
            raise ValueError('Archive repeated a page')
        for e in rows:
            seen.add(e['id'])
            yield e
        if not more:
            return
        time.sleep(0.8)
    raise ValueError('Archive page limit reached')

def combine(old, recent, archive, check, recheck=False):
    db = {e['id']:e.copy() for e in old}
    candidates = {e['id']:e for e in archive}
    candidates.update({e['id']:e for e in recent})
    for key, e in candidates.items():
        prev = db.get(key, {})
        same = prev.get('audio_url') == e['audio_url']
        status = prev.get('status') if same else None
        if recheck or status != 'available':
            result = check(e['audio_url'])
            if result != 'unknown' or not status:
                status = result
        db[key] = dict(e, status=status)
    return sorted(db.values(), key=lambda x:(x['published'], x['id']), reverse=True)

def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + '\n'

def publish(rows):
    active = [e for e in rows if e['status'] == 'available']
    if not active:
        raise ValueError('No confirmed playable episodes. Preserving previous data.')
    data = encoded(rows)
    version = hashlib.sha256(data.encode()).hexdigest()
    latest = dict(active[0], catalogue_version=version)
    files = {'episodes.json':data, 'latest.json':encoded(latest)}
    config = OUT / 'config.json'
    if not config.exists() or json.loads(config.read_text('utf-8')) == {}:
        files['config.json'] = encoded(dict(schema_version=1, show='السليل', language='ar',
                                            source=ARCHIVE, feed=FEED, timezone='Africa/Algiers'))
    OUT.mkdir(exist_ok=True)
    for name, content in files.items():
        path = OUT / name
        if not path.exists() or path.read_text('utf-8') != content:
            path.write_text(content, encoding='utf-8')
    print(len(rows), 'records;', len(active), 'available; latest:', latest['published'], latest['id'])

def main():
    args = argparse.ArgumentParser()
    args.add_argument('--archive', action='store_true', help='Reload archive and verify all audio links')
    opts = args.parse_args()
    file = OUT / 'episodes.json'
    old = json.loads(file.read_text('utf-8')) if file.exists() else []
    if not isinstance(old, list):
        raise ValueError('Expected an array in episodes.json')
    recent = rss(fetch(FEED))
    full = opts.archive or not old
    archive = list(history()) if full else []
    def check(url):
        time.sleep(0.65)
        return probe(url)
    rows = combine(old, recent, archive, check, full)
    if full and not old and len(rows) < 100:
        raise ValueError('Initial archive appears incomplete. Check source before publishing.')
    publish(rows)

if __name__ == '__main__':
    main()
