"""Prices for the Taldramir tool on wowforever.be (Nutri, 23 December 2026).

Writes state/site-prices.json: per auction house the cheapest listings of the materials of the staff, just enough to buy
what the tool asks. The page reads it from raw.githubusercontent.com (which allows any site), and the workflow already
commits everything in state/. One line per house keeps the git deltas small.

The list below must match tst/src/data/taldramir.ts of the site; a new material goes in both.
"""
from __future__ import annotations

import json
from pathlib import Path

FILE = Path(__file__).resolve().parents[1] / 'state' / 'site-prices.json'

# item id: how many units the tool can ask for
NEED = {
    13468: 12, 13463: 32, 9187: 2, 5996: 3, 13444: 5,                                  # Alchemy
    12360: 12, 11371: 28, 16206: 1, 12644: 10, 7945: 1,                                # Blacksmithing
    20725: 12, 16203: 8, 12655: 8, 12810: 8, 16204: 4,                                 # Enchanting
    16006: 12, 16000: 9, 7191: 8, 15846: 1, 18641: 5, 15992: 6, 11184: 1, 11186: 1, 11188: 1,  # Engineering
    15407: 13, 8170: 48, 15564: 4, 8197: 1,                                            # Leatherworking
    14342: 12, 14048: 42, 13856: 1, 10041: 1,                                          # Tailoring
    266144: 1, 266145: 1, 266146: 1, 266147: 1, 266149: 1, 266150: 1,                  # the finished vessels
    268605: 1, 268606: 1, 268607: 1, 268608: 1, 268609: 1, 268610: 1,                  # the letters of recommendation
}


def cheapest(rows: list, need: int) -> list[list[int]]:
    """[[unit price in copper, units], ...], cheapest first, equal prices together, until `need` units are covered."""
    out: list[list[int]] = []
    left = need
    for price, qty in rows:
        take = min(qty, left)
        if out and out[-1][0] == price:
            out[-1][1] += take
        else:
            out.append([price, take])
        left -= take
        if left <= 0:
            break
    return out


def write_site_prices(ladders: dict[str, dict[str, list]], published: dict[str, str | None], file: Path = FILE) -> int:
    """Replace the houses of this run, keep the others. Returns the number of houses written."""
    if not ladders:
        return 0
    try:
        houses = json.loads(file.read_text())['houses']
    except (FileNotFoundError, ValueError, KeyError):
        houses = {}
    for key, ladder in ladders.items():
        items = {str(i): cheapest(ladder[str(i)], n) for i, n in NEED.items() if ladder.get(str(i))}
        houses[key] = {'published': published.get(key), 'items': items}
    lines = [f'{json.dumps(k)}:{json.dumps(houses[k], separators=(",", ":"))}' for k in sorted(houses)]
    file.write_text('{"houses":{\n' + ',\n'.join(lines) + '\n}}\n')
    return len(ladders)
