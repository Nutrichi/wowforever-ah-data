"""Monthly check of the WoW Forever API (Nutri, 1 December 2026: the API may change with a new patch).

Checks that the rulesets, the auction house index, the house ids, the fields of both exports and the item endpoint
still look the way the pipeline expects. Exits 1 with a report when something differs; the workflow then opens an issue.
"""
from __future__ import annotations

import json
import sys

from blizzard import REGIONS, Blizzard
from run import HOUSES, INDEX_RULESET

EXPECTED_RULESETS = {1, 2, 3, 15}
SAMPLE_HOUSE = 111
SAMPLE_ITEM = 12360  # Arcanite Bar


def main() -> int:
    api = Blizzard()
    problems, notes = [], []
    for region in REGIONS:
        dyn, static = f'dynamic-forever-{region}', f'static-forever-{region}'
        status, data, _ = api.get(region, '/data/wow/ruleset/index', dyn)
        ids = {r['id'] for r in (data or {}).get('rulesets', [])}
        if status != 200 or ids != EXPECTED_RULESETS:
            problems.append(f'{region}: ruleset index HTTP {status}, ids {sorted(ids)} (expected {sorted(EXPECTED_RULESETS)})')
        status, data, _ = api.get(region, f'/data/wow/ruleset/{INDEX_RULESET}/auctions/', dyn)
        houses = {a['id'] for a in (data or {}).get('auctions', [])}
        if status != 200 or houses != set(HOUSES):
            problems.append(f'{region}: auction index HTTP {status}, houses {sorted(houses)} (expected {sorted(HOUSES)})')
        base = f'/data/wow/ruleset/{INDEX_RULESET}/auctions/{SAMPLE_HOUSE}'
        status, data, modified = api.get(region, base, dyn)
        rows = (data or {}).get('auctions', [])
        if status != 200 or not rows or not {'id', 'item', 'quantity', 'time_left'} <= set(rows[0]):
            problems.append(f'{region}: house {SAMPLE_HOUSE} HTTP {status}, fields {sorted(rows[0]) if rows else None}')
        elif not any('buyout' in r for r in rows[:500]):
            problems.append(f'{region}: house {SAMPLE_HOUSE} has no buyout field')
        if not modified:
            problems.append(f'{region}: house {SAMPLE_HOUSE} sends no Last-Modified')
        status, data, _ = api.get(region, base + '/commodities', dyn)
        rows = (data or {}).get('auctions', [])
        if status != 200 or not rows or not {'item', 'quantity', 'unit_price'} <= set(rows[0]):
            problems.append(f'{region}: commodities {SAMPLE_HOUSE} HTTP {status}, fields {sorted(rows[0]) if rows else None}')
        status, data, _ = api.get(region, f'/data/wow/item/{SAMPLE_ITEM}', static)
        if status != 200:
            problems.append(f'{region}: item {SAMPLE_ITEM} HTTP {status}')
        else:
            notes.append(f"{region}: item {SAMPLE_ITEM} = {data.get('name', {}).get('en_US') if isinstance(data.get('name'), dict) else data.get('name')}")
    print(json.dumps({'problems': problems, 'notes': notes, 'requests': api.requests}, indent=1))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
