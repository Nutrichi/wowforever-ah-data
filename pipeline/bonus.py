"""Names of item variants: the suffix of a bonus list ("of the Bear") from the game data of WoW Forever.

The Blizzard API gives auctions with bonus_lists but no names for them. The client tables ItemBonus (type 5 points to
an ItemNameDescription) and ItemNameDescription hold the suffix; wago.tools serves them as CSV per build (product
`wowf`). On 3 December 2026 all 112 bonus lists on the 30 houses had a suffix.

state/bonus-names.json keeps {bonus list id: suffix}. It is fetched again only when the auction houses show a bonus list
it does not know, at most once a day.
"""
from __future__ import annotations

import csv
import io
import json
import urllib.request

WAGO = 'https://wago.tools'
HEADERS = {'User-Agent': 'wowforever-ah-data pipeline (github.com/Nutrichi/wowforever-ah-data)'}


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode('utf-8')


def latest_build() -> str:
    builds = json.loads(_get(f'{WAGO}/api/builds'))
    return builds['wowf'][0]['version']


def fetch_bonus_names(build: str | None = None) -> tuple[str, dict[str, str]]:
    build = build or latest_build()
    rows = csv.DictReader(io.StringIO(_get(f'{WAGO}/db2/ItemNameDescription/csv?build={build}')))
    desc = {r['ID']: r['Description_lang'] for r in rows}
    names: dict[str, str] = {}
    for r in csv.DictReader(io.StringIO(_get(f'{WAGO}/db2/ItemBonus/csv?build={build}'))):
        if r['Type'] == '5' and desc.get(r['Value_0']):
            names.setdefault(r['ParentItemBonusListID'], desc[r['Value_0']])
    return build, names
