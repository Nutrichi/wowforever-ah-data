"""Price alerts (Nutri, 1 December 2026, design §6).

Every run, for the houses that got new prices: read the active, not expired Alert records from CloudKit, compare with
the lowest price of the item, and write a Hit record when an alert fires. The app of that user holds a
CKQuerySubscription on Hit records for itself, so Apple sends the push; the push text is the Hit's title and text.

An alert fires when its condition becomes true (it was false at the previous check), at most once per hour. The
previous state per alert lives in state/state.json under "alerts". Hits older than 7 days are deleted once a day.
"""
from __future__ import annotations

import time
from pathlib import Path

from cloudkit import CloudKit

MIN_GAP = 3600
HIT_DAYS = 7
NAMES = {'normal': 'Normal', 'pvp': 'PvP', 'rp': 'RP', 'rppvp': 'RP-PvP', 'hardcore': 'Hardcore',
         'alliance': 'Alliance', 'horde': 'Horde', 'blackwater': 'Blackwater'}


def money(copper: int) -> str:
    g, s, c = copper // 10000, (copper // 100) % 100, copper % 100
    parts = ([f'{g:,}g'] if g else []) + ([f'{s}s'] if g or s else []) + ([f'{c}c'] if g < 100 else [])
    return ' '.join(parts)


def lowest(summary: dict, item_id: str) -> int | None:
    prices = [row[0] for key, row in summary.get('items', {}).items() if key.split(':')[0] == item_id]
    return min(prices) if prices else None


def nth_price(ladder: list, n: int) -> int | None:
    """Unit price of the n-th cheapest unit, or None when fewer than n are listed (in the kept rows)."""
    seen = 0
    for price, qty in ladder:
        seen += qty
        if seen >= n:
            return price
    return None


def field(record: dict, name: str, default=None):
    return (record.get('fields', {}).get(name) or {}).get('value', default)


def check_alerts(ck: CloudKit, out: Path, state: dict, houses: list[str], read_summary, ladders=None) -> dict:
    """An alert with quantity n (default 1) looks at the n-th cheapest unit: "below" fires when at least n units are
    listed at or below the line, "above" when fewer than n units are below it. Quantity needs this run's listings
    (ladders); a house without them (not downloaded this run) is skipped for those alerts."""
    now = int(time.time())
    memory = state.setdefault('alerts', {})
    report = {'checked': 0, 'hits': 0}
    if houses:
        alerts = ck.query('Alert', [
            {'fieldName': 'active', 'comparator': 'EQUALS', 'fieldValue': {'value': 1}},
            {'fieldName': 'expires', 'comparator': 'GREATER_THAN', 'fieldValue': {'value': now}},
        ])
        report['active'] = len(alerts)
        summaries: dict[str, dict] = {}
        hits = []
        for alert in alerts:
            key = f"{field(alert, 'region')}-{field(alert, 'house')}"
            if key not in houses:
                continue
            if key not in summaries:
                region, hid = key.split('-')
                summaries[key] = read_summary(out / region / hid / 'summary.json.gz')
            item = str(field(alert, 'itemKey', ''))
            n = max(1, int(field(alert, 'quantity', 1) or 1))
            if n > 1:
                ladder = (ladders or {}).get(key)
                if ladder is None:
                    continue
                price = nth_price(ladder.get(item, []), n)
            else:
                price = lowest(summaries[key], item)
            line = int(field(alert, 'price', 0) or 0)
            below = field(alert, 'direction', 'below') != 'above'
            report['checked'] += 1
            on = price is not None and (price <= line if below else price >= line)
            name = alert['recordName']
            before = memory.get(name, {})
            if on and not before.get('on') and now - before.get('last', 0) >= MIN_GAP:
                item_name = field(alert, 'itemName') or f'Item {item}'
                house = f"{key.split('-')[0].upper()} {NAMES.get(field(alert, 'ruleset'), '')} " \
                        f"{NAMES.get(field(alert, 'faction'), '')}".strip()
                user = field(alert, 'user') or {}
                hits.append({'recordType': 'Hit', 'recordName': f'hit-{name}-{now}', 'fields': {
                    'user': {'recordName': user.get('recordName'), 'action': 'NONE'},
                    'alert': name, 'itemKey': item, 'itemName': item_name,
                    'region': key.split('-')[0], 'house': int(key.split('-')[1]), 'price': price, 'ts': now,
                    'title': item_name,
                    'text': (f"{'Down to' if below else 'Up to'} {money(price)} on {house} "
                             f"(your line: {money(line)})." if n == 1 else
                             f"{n} {'at or below' if below else 'no longer below'} {money(line)} on {house} "
                             f"(the {n}th cheapest: {money(price)})."),
                }})
                memory[name] = {'on': True, 'last': now}
            else:
                memory[name] = {'on': on, 'last': before.get('last', 0)}
        for i in range(0, len(hits), 200):
            ck.save(hits[i:i + 200])
        report['hits'] = len(hits)
        # forget alerts that no longer exist (deleted or expired)
        alive = {a['recordName'] for a in alerts}
        for name in [n for n in memory if n not in alive]:
            del memory[name]
    # once a day: delete old hits
    day = now // 86400
    if state.get('hits_cleaned') != day:
        old = ck.query('Hit', [{'fieldName': 'ts', 'comparator': 'LESS_THAN',
                                'fieldValue': {'value': now - HIT_DAYS * 86400}}])
        for i in range(0, len(old), 200):
            ck.call('records/modify', {'operations': [
                {'operationType': 'forceDelete', 'record': {'recordName': r['recordName']}} for r in old[i:i + 200]]})
        state['hits_cleaned'] = day
        report['deleted_hits'] = len(old)
    return report
