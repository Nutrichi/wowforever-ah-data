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

# Push texts per language (Nutri, 26 December 2026), in the words of the app (translations/ui.txt in the app repo).
# The alert carries the language of the app; anything else gets English. Item names stay English, as in the game.
TEXTS = {
    'en': {'down': 'Down to {price} on {house} (your line: {line}).',
           'up': 'Up to {price} on {house} (your line: {line}).',
           'enough': 'At least {n} listed at or below {line} on {house}.',
           'few': 'Fewer than {n} left below {line} on {house}.'},
    'nl': {'down': 'Gezakt naar {price} op {house} (jouw grens: {line}).',
           'up': 'Gestegen naar {price} op {house} (jouw grens: {line}).',
           'enough': 'Minstens {n} aangeboden voor {line} of minder op {house}.',
           'few': 'Nog minder dan {n} onder {line} op {house}.'},
    'de': {'down': 'Auf {price} gesunken, {house} (deine Grenze: {line}).',
           'up': 'Auf {price} gestiegen, {house} (deine Grenze: {line}).',
           'enough': 'Mindestens {n} für {line} oder weniger angeboten, {house}.',
           'few': 'Weniger als {n} unter {line} übrig, {house}.'},
    'fr': {'down': 'Descendu à {price} sur {house} (votre seuil : {line}).',
           'up': 'Monté à {price} sur {house} (votre seuil : {line}).',
           'enough': 'Au moins {n} en vente à {line} ou moins sur {house}.',
           'few': 'Il en reste moins de {n} sous {line} sur {house}.'},
    'es': {'down': 'Ha bajado a {price} en {house} (tu límite: {line}).',
           'up': 'Ha subido a {price} en {house} (tu límite: {line}).',
           'enough': 'Al menos {n} en venta a {line} o menos en {house}.',
           'few': 'Quedan menos de {n} por debajo de {line} en {house}.'},
    'it': {'down': 'Sceso a {price} su {house} (la tua soglia: {line}).',
           'up': 'Salito a {price} su {house} (la tua soglia: {line}).',
           'enough': 'Almeno {n} in vendita a {line} o meno su {house}.',
           'few': 'Ne restano meno di {n} sotto {line} su {house}.'},
}
NAMES_IN = {'de': {'alliance': 'Allianz'}, 'es': {'alliance': 'Alianza', 'horde': 'Horda'},
            'it': {'normal': 'Normale', 'alliance': 'Alleanza', 'horde': 'Orda'}}
# Between thousands; a narrow no-break space in French.
THOUSANDS = {'nl': '.', 'de': '.', 'es': '.', 'it': '.', 'fr': '\u202f'}


def money(copper: int, lang: str = 'en') -> str:
    """The same notation as Coins.text in the app: "1g 20s", "3g 54s 10c", "12,000g"."""
    g, s, c = copper // 10000, (copper // 100) % 100, copper % 100
    parts = [f'{g:,}g'.replace(',', THOUSANDS.get(lang, ','))] if g else []
    if s and g < 10000:
        parts.append(f'{s}s')
    if (c and g < 100) or not copper:
        parts.append(f'{c}c')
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


def push_text(language, region: str, ruleset, faction, price: int, line: int, below: bool, n: int) -> str:
    lang = str(language or 'en').lower().replace('_', '-').split('-')[0]
    if lang not in TEXTS:
        lang = 'en'
    names = NAMES | NAMES_IN.get(lang, {})
    house = ' '.join(x for x in (region.upper(), names.get(ruleset), names.get(faction)) if x)
    kind = ('down' if below else 'up') if n == 1 else ('enough' if below else 'few')
    return TEXTS[lang][kind].format(price=money(price, lang), line=money(line, lang), house=house, n=n)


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
                user = field(alert, 'user') or {}
                hits.append({'recordType': 'Hit', 'recordName': f'hit-{name}-{now}', 'fields': {
                    'user': {'recordName': user.get('recordName'), 'action': 'NONE'},
                    'alert': name, 'itemKey': item, 'itemName': item_name,
                    'region': key.split('-')[0], 'house': int(key.split('-')[1]), 'price': price, 'ts': now,
                    'title': item_name,
                    'text': push_text(field(alert, 'language'), key.split('-')[0], field(alert, 'ruleset'),
                                      field(alert, 'faction'), price, line, below, n),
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
