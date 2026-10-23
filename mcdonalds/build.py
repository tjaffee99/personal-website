#!/usr/bin/env python3
"""Builds mcdonalds/data.json: every McDonald's in the world.

Sources
  All the Places   McDonald's own store locators, scraped by alltheplaces.xyz. This is the base.
  OpenStreetMap    via the QLever SPARQL endpoint. Fills in countries the locators don't cover.
  Natural Earth    country borders (to place OSM points) and population estimates.

In a country the locators cover well, their list is used as is, because OSM there tends to keep
restaurants that have since closed. Elsewhere OSM fills the gaps: an OSM restaurant is added when no
locator restaurant is within MATCH_METERS of it.

    pip install shapely
    python3 mcdonalds/build.py            # downloads are cached in mcdonalds/.cache
    python3 mcdonalds/build.py --refresh  # download everything again
"""

import argparse
import csv
import datetime
import io
import json
import math
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

from shapely.geometry import Point, shape
from shapely.strtree import STRtree

HERE = Path(__file__).resolve().parent
OUT = HERE / 'data.json'

ATP_LATEST = 'https://data.alltheplaces.xyz/runs/latest.json'
QLEVER = 'https://qlever.dev/api/osm-planet'
NATURAL_EARTH = ('https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/'
                 'geojson/ne_10m_admin_0_countries.geojson')

MCDONALDS = 'Q38076'
MATCH_METERS = 250        # an OSM point this close to a locator point is the same restaurant
OSM_SELF_METERS = 60      # OSM often tags both the building and a node inside it
MCCAFE_METERS = 150       # a McCafé this close to a McDonald's is the counter inside it
COVERED_SHARE = 0.9       # locators count as complete when they list this share of OSM's count

# McDonald's has left these; OSM still has some of the old restaurants.
EXITED = {
    'RU': 'left in 2022 (now Vkusno i tochka)',
    'BY': 'left in 2022',
    'KZ': 'left in 2023',
}

OSM_QUERY = f'''
PREFIX osmkey: <https://www.openstreetmap.org/wiki/Key:>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
SELECT ?osm ?c ?name ?amenity ?branch ?city ?street ?hn ?full ?dt ?hours WHERE {{
  ?osm osmkey:brand:wikidata "{MCDONALDS}" .
  ?osm geo:hasGeometry/geo:asWKT ?wkt .
  BIND(geof:centroid(?wkt) AS ?c)
  OPTIONAL {{ ?osm osmkey:name ?name }}
  OPTIONAL {{ ?osm osmkey:amenity ?amenity }}
  OPTIONAL {{ ?osm osmkey:branch ?branch }}
  OPTIONAL {{ ?osm osmkey:addr:city ?city }}
  OPTIONAL {{ ?osm osmkey:addr:street ?street }}
  OPTIONAL {{ ?osm osmkey:addr:housenumber ?hn }}
  OPTIONAL {{ ?osm osmkey:addr:full ?full }}
  OPTIONAL {{ ?osm osmkey:drive_through ?dt }}
  OPTIONAL {{ ?osm osmkey:opening_hours ?hours }}
}}
'''


# ---------------------------------------------------------------- downloads

def fetch(url, cache, refresh, data=None, headers=None):
    path = cache / re.sub(r'[^\w.-]+', '_', urllib.parse.urlsplit(url).path.strip('/'))
    if data:
        path = path.with_name(path.name + '.query')
    if path.exists() and not refresh:
        return path.read_bytes()
    print(f'  downloading {url}', file=sys.stderr)
    request = urllib.request.Request(url, data=data, headers={'User-Agent': 'mcdonalds-atlas', **(headers or {})})
    with urllib.request.urlopen(request, timeout=600) as response:
        body = response.read()
    path.write_bytes(body)
    return body


def load_atp(cache, refresh):
    latest = json.loads(fetch(ATP_LATEST, cache, refresh))
    base = latest['output_url'].rsplit('/', 1)[0]
    stats = json.loads(fetch(latest['stats_url'], cache, refresh))['results']
    spiders = sorted(s['spider'] for s in stats if s['spider'].startswith('mcdonalds') and s.get('features'))
    features = []
    for spider in spiders:
        features += json.loads(fetch(f'{base}/output/{spider}.geojson', cache, refresh))['features']
    return latest['run_id'], features


def load_osm(cache, refresh):
    body = fetch(QLEVER, cache, refresh,
                 data=urllib.parse.urlencode({'query': OSM_QUERY, 'send': 200000}).encode(),
                 headers={'Accept': 'text/tab-separated-values'})
    rows = list(csv.reader(io.StringIO(body.decode()), delimiter='\t', quoting=csv.QUOTE_NONE))
    header = [h.lstrip('?') for h in rows[0]]
    return [dict(zip(header, (unquote(v) for v in row))) for row in rows[1:]]


def unquote(value):
    # QLever TSV: "literal", "literal"@lang, "literal"^^<type>, <iri>, or bare values.
    match = re.fullmatch(r'"(.*)"(?:@[\w-]+|\^\^<[^>]*>)?', value)
    if match:
        return match.group(1).replace('\\t', '\t').replace('\\n', ' ').replace('\\"', '"').replace('\\\\', '\\')
    return value.strip('<>')


# ---------------------------------------------------------------- geometry

def meters(a, b):
    lat1, lat2 = math.radians(a[1]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, math.radians(b[0] - a[0])
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 12742000 * math.asin(math.sqrt(h))


class Grid:
    """Finds points within a few hundred meters of another, fast."""
    CELL = 0.01  # degrees

    def __init__(self, points=()):
        self.cells = defaultdict(list)
        for point in points:
            self.add(point)

    def key(self, lon, lat):
        return int(math.floor(lon / self.CELL)), int(math.floor(lat / self.CELL))

    def add(self, point):
        self.cells[self.key(*point['lonlat'])].append(point)

    def near(self, lonlat, radius):
        x, y = self.key(*lonlat)
        span = 1 + int(radius / (self.CELL * 111000 * max(math.cos(math.radians(lonlat[1])), 0.05)))
        for i in range(x - span, x + span + 1):
            for j in range(y - 1, y + 2):
                for point in self.cells.get((i, j), ()):
                    if meters(lonlat, point['lonlat']) <= radius:
                        yield point


class Countries:
    def __init__(self, geojson):
        self.shapes, self.codes, self.info = [], [], {}
        for feature in geojson['features']:
            p = feature['properties']
            code = p['ISO_A2_EH'] if p['ISO_A2_EH'] != '-99' else p['ISO_A2']
            if code == '-99':
                continue
            self.shapes.append(shape(feature['geometry']))
            self.codes.append(code)
            # Some codes cover several shapes (France and Clipperton Island): name the country after the biggest.
            population = int(p['POP_EST'] or 0)
            if population >= self.info.get(code, {}).get('population', -1):
                self.info[code] = {'name': p['NAME_LONG'], 'population': population}
        self.tree = STRtree(self.shapes)

    def code(self, lon, lat):
        point = Point(lon, lat)
        for index in self.tree.query(point, predicate='intersects'):
            return self.codes[index]
        index = self.tree.nearest(point)  # on a pier or a coast the 1:10m borders miss
        return self.codes[index] if self.shapes[index].distance(point) < 0.1 else None


# ---------------------------------------------------------------- records

def is_24h(hours):
    return bool(hours) and bool(re.fullmatch(r'\s*(24/7|Mo-Su 00:00-(24:00|23:59))\s*', hours))


def flag(value):
    return {'yes': 1, 'no': 0}.get((value or '').lower())


def clean(value):
    return re.sub(r'\s+', ' ', value or '').strip()


def is_kiosk(p):
    # Arcos Dorados lists its dessert and ice cream kiosks ("Centro de Postres") alongside its restaurants.
    return bool(re.search(r'-(DC|CK)-\d+$', p.get('ref') or '')
                or re.search(r'^(quiosque|kiosko?)\b|cold kiosk|centro de postres|^CDP\b', p.get('name') or '', re.I))


def atp_records(features):
    records, by_spider_ref, kiosks = [], {}, 0
    for feature in features:
        p, geometry = feature['properties'], feature.get('geometry')
        if not geometry or p.get('end_date'):
            continue
        if is_kiosk(p):
            kiosks += 1
            continue
        lon, lat = geometry['coordinates'][:2]
        address = p.get('addr:street_address') or ' '.join(
            filter(None, [p.get('addr:housenumber'), p.get('addr:street')])) or p.get('addr:full')
        record = {
            'lonlat': (round(lon, 5), round(lat, 5)),
            'cc': p.get('addr:country'),
            'name': clean(p.get('name')),
            'branch': clean(p.get('branch')),
            'city': clean(p.get('addr:city')),
            'address': clean(address),
            'dt': flag(p.get('drive_through')),
            'h24': is_24h(p.get('opening_hours')),
            'mccafe': p.get('brand:wikidata') == 'Q3114287',
            'source': 'atp',
            'id': p.get('ref') or '',
            'spider': p.get('@spider'),
        }
        records.append(record)
        by_spider_ref[(record['spider'], record['id'])] = record

    # McCafé counters inside a McDonald's are listed twice by some locators: once on their own.
    restaurants = Grid(r for r in records if not r['mccafe'])
    kept, dropped = [], 0
    for record in records:
        if record['mccafe']:
            twin = by_spider_ref.get((record['spider'], re.sub(r'[-_]?mccafe$', '', record['id'], flags=re.I)))
            if (twin and not twin['mccafe']) or next(restaurants.near(record['lonlat'], MCCAFE_METERS), None):
                dropped += 1
                continue
        kept.append(record)

    # The same restaurant listed twice (two spiders, or one spider twice).
    grid, unique, duplicates = Grid(), [], 0
    for record in kept:
        if any(other['lonlat'] == record['lonlat'] for other in grid.near(record['lonlat'], 1)):
            duplicates += 1
            continue
        grid.add(record)
        unique.append(record)
    print(f'locators: {len(records) + kiosks} listed; dropped {kiosks} dessert kiosks, {dropped} McCafé counters, '
          f'{duplicates} duplicates', file=sys.stderr)
    return unique


def osm_records(rows, countries):
    records = []
    for row in rows:
        match = re.match(r'POINT\(([-\d.e]+) ([-\d.e]+)\)', row.get('c', ''))
        if not match:
            continue
        lon, lat = float(match.group(1)), float(match.group(2))
        kind, number = row['osm'].rsplit('/', 2)[-2:]
        address = ' '.join(filter(None, [row.get('hn'), row.get('street')])) or row.get('full')
        records.append({
            'lonlat': (round(lon, 5), round(lat, 5)),
            'cc': countries.code(lon, lat),
            'name': clean(row.get('name')),
            'branch': clean(row.get('branch')),
            'city': clean(row.get('city')),
            'address': clean(address),
            'dt': flag(row.get('dt')),
            'h24': is_24h(row.get('hours')),
            'source': 'osm',
            'id': kind[0] + number,
            'tags': sum(bool(row.get(k)) for k in ('name', 'branch', 'city', 'street', 'hn', 'dt', 'hours')),
        })

    # A building and a node inside it, or a restaurant drawn twice: keep the better-tagged one.
    records.sort(key=lambda r: (-r['tags'], r['id']))
    grid, unique = Grid(), []
    for record in records:
        if next(grid.near(record['lonlat'], OSM_SELF_METERS), None):
            continue
        grid.add(record)
        unique.append(record)
    print(f'OSM: {len(records)} elements, {len(unique)} after merging duplicates', file=sys.stderr)
    return unique


# ---------------------------------------------------------------- merge

def merge(atp, osm):
    atp_count, osm_count = Counter(r['cc'] for r in atp), Counter(r['cc'] for r in osm)
    covered = {cc for cc, n in atp_count.items() if n >= COVERED_SHARE * osm_count.get(cc, 0)}
    atp_grid = Grid(atp)
    merged, report = list(atp), []
    for cc in sorted(set(atp_count) | set(osm_count), key=lambda c: c or ''):
        if cc in EXITED or cc is None:
            report.append((cc, atp_count[cc], osm_count[cc], 0, 'skipped'))
            continue
        if cc in covered:
            report.append((cc, atp_count[cc], osm_count[cc], 0, 'locators'))
            continue
        added = [r for r in osm if r['cc'] == cc and not next(atp_grid.near(r['lonlat'], MATCH_METERS), None)]
        merged += added
        report.append((cc, atp_count[cc], osm_count[cc], len(added), 'locators + OSM' if atp_count[cc] else 'OSM'))
    merged = [r for r in merged if r['cc'] not in EXITED and r['cc']]
    return merged, report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--refresh', action='store_true', help='download everything again')
    parser.add_argument('--cache', type=Path, default=HERE / '.cache')
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)

    countries = Countries(json.loads(fetch(NATURAL_EARTH, args.cache, args.refresh)))
    run_id, features = load_atp(args.cache, args.refresh)
    atp = atp_records(features)
    osm = osm_records(load_osm(args.cache, args.refresh), countries)
    merged, report = merge(atp, osm)

    print(f'\n{"":4}{"locators":>9}{"OSM":>7}{"added":>7}  used', file=sys.stderr)
    for cc, a, o, added, used in sorted(report, key=lambda r: -(r[1] + r[3])):
        print(f'{cc or "??":4}{a:9}{o:7}{added:7}  {used}', file=sys.stderr)

    # Rows sorted west to east so the file compresses and diffs well.
    merged.sort(key=lambda r: (r['cc'], r['lonlat']))
    country_codes = sorted({r['cc'] for r in merged})
    names = {cc: countries.info.get(cc, {}).get('name', cc) for cc in country_codes}
    names.update({'US': 'United States', 'KR': 'South Korea', 'BN': 'Brunei', 'MF': 'Saint Martin',
                  'CZ': 'Czechia', 'GP': 'Guadeloupe', 'MQ': 'Martinique', 'GF': 'French Guiana', 'RE': 'Réunion',
                  'YT': 'Mayotte', 'NC': 'New Caledonia', 'PF': 'French Polynesia', 'HK': 'Hong Kong',
                  'MO': 'Macau', 'PR': 'Puerto Rico', 'GU': 'Guam', 'VI': 'U.S. Virgin Islands'})
    plain = {"McDonald's", 'McCafé', ''}
    data = {
        'built': datetime.date.today().isoformat(),
        'sources': {
            'atp_run': run_id,
            'from_locators': sum(r['source'] == 'atp' for r in merged),
            'from_osm': sum(r['source'] == 'osm' for r in merged),
        },
        'countries': {cc: {'name': names[cc], 'population': countries.info.get(cc, {}).get('population')}
                      for cc in country_codes},
        'exited': EXITED,
        'fields': ['lon', 'lat', 'country', 'city', 'branch', 'address', 'name', 'drive_through', 'open_24h', 'osm'],
        'rows': [[
            r['lonlat'][0], r['lonlat'][1], country_codes.index(r['cc']), r['city'], r['branch'],
            r['address'], '' if r['name'] in plain else r['name'],
            r['dt'], 1 if r['h24'] else 0, r['id'] if r['source'] == 'osm' else '',
        ] for r in merged],
        'country_index': country_codes,
    }
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    print(f'\nwrote {OUT} with {len(merged)} restaurants in {len(country_codes)} countries and territories',
          file=sys.stderr)


if __name__ == '__main__':
    main()
