"""Item list for the app: every item of the Forever static namespace with its English name (Nutri, 1 December 2026:
item names stay English in all six languages of the app).

The search endpoint returns at most 1000 results per query, so it walks the item ids in blocks: each request asks for
the ids above the last one it saw, ordered by id. About 60 requests per region.

Output (gzip JSON): {"version": "1.60.1_70399", "fields": [...], "items": {id: [name, quality, class, subclass,
level, required level, stackable]}}.
"""
from __future__ import annotations

import re

from blizzard import Blizzard

QUALITY = {'POOR': 0, 'COMMON': 1, 'UNCOMMON': 2, 'RARE': 3, 'EPIC': 4, 'LEGENDARY': 5, 'ARTIFACT': 6, 'HEIRLOOM': 7}
FIELDS = ['name', 'quality', 'class', 'subclass', 'level', 'reqLevel', 'stackable']


def static_version(api: Blizzard, region: str = 'eu') -> str | None:
    """Build of the static namespace, read from the href of one search result (one request)."""
    status, data, _ = api.get(region, '/data/wow/search/item?orderby=id&_pageSize=1&id=[1,999999]',
                              f'static-forever-{region}')
    if status != 200 or not data or not data.get('results'):
        return None
    m = re.search(r'namespace=static-([\d._]+)-forever', data['results'][0]['key']['href'])
    return m.group(1) if m else None


def fetch_items(api: Blizzard, region: str = 'eu') -> dict:
    items: dict[str, list] = {}
    last = 0
    version = None
    while True:
        status, data, _ = api.get(region, f'/data/wow/search/item?orderby=id&_pageSize=1000&id=[{last + 1},9999999]',
                                  f'static-forever-{region}')
        if status != 200 or data is None:
            raise RuntimeError(f'item search HTTP {status} after id {last}')
        results = data.get('results', [])
        if not results:
            break
        for r in results:
            d = r['data']
            name = d.get('name') or {}
            items[str(d['id'])] = [
                name.get('en_US') or name.get('en_GB') or '',
                QUALITY.get((d.get('quality') or {}).get('type'), 1),
                (d.get('item_class') or {}).get('id'),
                (d.get('item_subclass') or {}).get('id'),
                d.get('level'),
                d.get('required_level'),
                1 if d.get('is_stackable') else 0,
            ]
            last = max(last, d['id'])
        if version is None:
            m = re.search(r'namespace=static-([\d._]+)-forever', results[0]['key']['href'])
            version = m.group(1) if m else None
        if len(results) < 1000:
            break
    return {'version': version, 'fields': FIELDS, 'items': items}


FALLBACK_NAMESPACES = ('static-classic1x-{r}', 'static-classic-{r}', 'static-{r}')


def lookup_missing(api: Blizzard, ids: list[str], cache: dict, region: str = 'eu', limit: int = 4000) -> int:
    """Items the Forever namespace does not know (about 3,200 on 1 December 2026, mostly classic gear and some
    Forever items). Look them up one by one in Classic Era, then Classic, then retail; remember the answer in `cache`
    (None when nobody knows the item, retried after a new static version). Returns the number of lookups."""
    from concurrent.futures import ThreadPoolExecutor

    todo = [i for i in ids if i not in cache][:limit]

    def one(item_id: str):
        for ns in FALLBACK_NAMESPACES:
            status, d, _ = api.get(region, f'/data/wow/item/{item_id}', ns.format(r=region))
            if status == 200 and d:
                name = d.get('name') or {}
                if isinstance(name, dict):
                    name = name.get('en_US') or name.get('en_GB') or ''
                return item_id, [name, QUALITY.get((d.get('quality') or {}).get('type'), 1),
                                 (d.get('item_class') or {}).get('id'), (d.get('item_subclass') or {}).get('id'),
                                 d.get('level'), d.get('required_level'), 1 if d.get('is_stackable') else 0]
        return item_id, None

    with ThreadPoolExecutor(8) as pool:
        for item_id, row in pool.map(one, todo):
            cache[item_id] = row
    return len(todo)


if __name__ == '__main__':
    import json
    import sys
    api = Blizzard()
    data = fetch_items(api)
    print(json.dumps({'version': data['version'], 'items': len(data['items']), 'requests': api.requests}))
    if len(sys.argv) > 1:
        import gzip
        open(sys.argv[1], 'wb').write(gzip.compress(json.dumps(data, separators=(',', ':')).encode(), mtime=0))
