"""One run of the WoW Forever auction house pipeline.

For every auction house in EU and US: ask Blizzard whether there is a new export (If-Modified-Since), and only when
there is, download both exports (items and commodities), write a compact summary per house and update the price
history. Every run writes runs/last-run-dd-mm-yyyy-hh-mm.txt (Brussels time) and keeps the 5 newest, so the repository
has activity and GitHub does not disable the schedule (Nutri, 1 December 2026).

Usage: BLIZZARD_CLIENT_ID=... BLIZZARD_CLIENT_SECRET=... python3 pipeline/run.py [--out DIR] [--force]
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import statistics
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from blizzard import REGIONS, Blizzard
from alerts import check_alerts
from feedback import feedback_to_issues
from cloudkit import CloudKit, CloudKitError
from items import fetch_icons, fetch_items, lookup_icons, lookup_missing, static_version
from bonus import fetch_bonus_names
from site_prices import write_site_prices

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / 'state' / 'state.json'
ITEM_FALLBACK = ROOT / 'state' / 'item-fallback.json'  # names of items the Forever namespace does not know
ICON_FALLBACK = ROOT / 'state' / 'icon-fallback.json'  # icons of the items above, from the classic namespaces
BONUS_NAMES = ROOT / 'state' / 'bonus-names.json'  # suffix per bonus list ("of the Bear"), see bonus.py
RUNS = ROOT / 'runs'
KEEP_RUNS = 5
SHARDS = 32
HOURLY_DAYS = 7
DAILY_DAYS = 90
MARKET_SHARE = 0.15  # first guess for the market price: weighted average of the cheapest 15% of the units
# The market price (Nutri, 16 December 2026): the median of the hourly lowest price over the last 3 days, this hour
# included. The cheapest 15% was the lowest price for 629 of 824 busy items, so it told nothing new.
MARKET_DAYS = 3

# Ruleset and faction per house id (Blizzard forum, November 2026; confirmed by the index on 1 December 2026).
HOUSES = {
    110: ('pvp', 'alliance'), 113: ('pvp', 'horde'), 116: ('pvp', 'blackwater'),
    111: ('normal', 'alliance'), 114: ('normal', 'horde'), 117: ('normal', 'blackwater'),
    112: ('hardcore', 'alliance'), 115: ('hardcore', 'horde'), 118: ('hardcore', 'blackwater'),
    119: ('rp', 'alliance'), 120: ('rp', 'horde'), 121: ('rp', 'blackwater'),
    123: ('rppvp', 'alliance'), 124: ('rppvp', 'horde'), 125: ('rppvp', 'blackwater'),
}
INDEX_RULESET = 2  # every ruleset lists all houses; the data per house id is the same
# Remote configuration for the app, in the Meta record. 'enabled': False shows a maintenance message (kill switch).
CONFIG = {'enabled': True, 'message': None, 'minAppVersion': '1.0'}


def write_gz(path: Path, data) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, separators=(',', ':')).encode()
    path.write_bytes(gzip.compress(raw, mtime=0))
    return path.stat().st_size


def read_gz(path: Path, default):
    try:
        return json.loads(gzip.decompress(path.read_bytes()))
    except (FileNotFoundError, OSError, ValueError):
        return default


def item_key(item: dict) -> str:
    """Item id, plus the bonus lists for variants ("of the Bear"): '12345' or '12345:1001.1002'."""
    bonus = item.get('bonus_lists')
    return f"{item['id']}:{'.'.join(map(str, sorted(bonus)))}" if bonus else str(item['id'])


# Per house key, per item id (all variants together): the cheapest listings as [unit price, quantity], cheapest first.
# Only for this run, for alerts with a quantity (Nutri, 4 December 2026): "at least 20 at or below 1g".
LADDERS: dict[str, dict[str, list]] = {}
LADDER_ROWS = 100


def ladder_of(units: dict[str, list[tuple[int, int]]]) -> dict[str, list]:
    by_id: dict[str, list] = {}
    for key, rows in units.items():
        by_id.setdefault(key.split(':')[0], []).extend(rows)
    return {i: sorted(rows)[:LADDER_ROWS] for i, rows in by_id.items()}


def summarize(auctions: list, commodities: list) -> dict[str, list]:
    """Per item key: [min unit price, market price, median unit price, units, listings], prices in copper."""
    units: dict[str, list[tuple[int, int]]] = {}
    for a in auctions:
        buyout, qty = a.get('buyout'), a.get('quantity') or 1
        if not buyout:
            continue
        units.setdefault(item_key(a['item']), []).append((buyout // qty, qty))
    for c in commodities:
        units.setdefault(item_key(c['item']), []).append((c['unit_price'], c['quantity']))
    out = {}
    for key, rows in units.items():
        rows.sort()
        total = sum(q for _, q in rows)
        # market: cheapest 15% of the units (at least one listing), weighted
        cap, acc, value = max(1, int(total * MARKET_SHARE)), 0, 0
        for price, qty in rows:
            take = min(qty, cap - acc)
            value += price * take
            acc += take
            if acc >= cap:
                break
        # weighted median
        half, run, median = total / 2, 0, rows[-1][0]
        for price, qty in rows:
            run += qty
            if run >= half:
                median = price
                break
        out[key] = [rows[0][0], value // acc, median, total, len(rows)]
    summarize.last_units = units
    return out


def shard_of(key: str) -> int:
    return int(key.split(':')[0]) % SHARDS


def median_low(values: list[int]) -> int:
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def update_history(base: Path, summary: dict, ts: int) -> None:
    """Hourly points for 7 days and one point per day for 90 days, split in shards by item id.
    Also sets the market price of every row in the summary (index 1) to the median of the hourly lowest price over the
    last MARKET_DAYS days, this hour included, so call it before the summary is written."""
    market_cut = ts - MARKET_DAYS * 86400
    hour_cut = ts - HOURLY_DAYS * 86400
    day = ts - ts % 86400
    day_cut = day - DAILY_DAYS * 86400
    by_shard: dict[int, dict] = {}
    for key, row in summary.items():
        by_shard.setdefault(shard_of(key), {})[key] = row
    for shard in range(SHARDS):
        rows = by_shard.get(shard, {})
        hourly = read_gz(base / 'hourly' / f'{shard}.json.gz', {})
        for key, row in rows.items():
            pts = hourly.setdefault(key, [])
            lows = [p[1] for p in pts if market_cut < p[0] < ts and p[1] > 0] + [row[0]]
            row[1] = median_low(lows)
            pts[:] = [p for p in pts if p[0] != ts]  # a second run in the same hour replaces its point
            pts.append([ts, row[0], row[1], row[3]])
        hourly = {k: [p for p in v if p[0] > hour_cut] for k, v in hourly.items()}
        write_gz(base / 'hourly' / f'{shard}.json.gz', {k: v for k, v in hourly.items() if v})
        # daily: [day, lowest min price, average market price, last units, scans]
        daily = read_gz(base / 'daily' / f'{shard}.json.gz', {})
        for key, row in rows.items():
            pts = daily.setdefault(key, [])
            if pts and pts[-1][0] == day:
                d = pts[-1]
                d[1] = min(d[1], row[0])
                d[2] = (d[2] * d[4] + row[1]) // (d[4] + 1)
                d[3] = row[3]
                d[4] += 1
            else:
                pts.append([day, row[0], row[1], row[3], 1])
        daily = {k: [p for p in v if p[0] > day_cut] for k, v in daily.items()}
        write_gz(base / 'daily' / f'{shard}.json.gz', {k: v for k, v in daily.items() if v})


def merged(base: Path, kind: str) -> bytes:
    """All shards of one history kind of a house in one gzip file (one CloudKit asset per house)."""
    data = {}
    for shard in range(SHARDS):
        data.update(read_gz(base / kind / f'{shard}.json.gz', {}))
    return gzip.compress(json.dumps(data, separators=(',', ':')).encode(), mtime=0)


def update_items(api: Blizzard, out: Path, state: dict, now: dt.datetime, report: dict) -> None:
    """Item list for the app (out/items.json.gz). Once a day: is there a new static build? Then fetch the whole list
    again (about 18 requests). Every run: names for item ids on the auction house that the list does not know yet."""
    info = state.setdefault('items', {})
    path = out / 'items.json.gz'
    data = read_gz(path, None)
    changed = False
    cache = json.loads(ITEM_FALLBACK.read_text()) if ITEM_FALLBACK.exists() else {}
    today = now.strftime('%Y-%m-%d')
    if data is None or info.get('checked') != today:
        version = static_version(api)
        info['checked'] = today
        if data is None or (version and version != data.get('version')):
            data = fetch_items(api)
            changed = True
            if data['version'] != info.get('version'):
                cache = {k: v for k, v in cache.items() if v}  # unknown items get another chance after a patch
            info['version'] = data['version']
    ids = set()
    bonus_ids = set()
    for summary in out.glob('*/*/summary.json.gz'):
        for k in read_gz(summary, {}).get('items', {}):
            item_id, _, bonus = k.partition(':')
            ids.add(item_id)
            if bonus:
                bonus_ids.update(bonus.split('.'))
    missing = sorted(i for i in ids if i not in data['items'])
    looked = lookup_missing(api, missing, cache)
    for i in missing:
        if cache.get(i):
            data['items'][i] = cache[i]
            changed = True
    if looked:
        ITEM_FALLBACK.write_text(json.dumps(cache, sort_keys=True, separators=(',', ':')) + '\n')
    # official icons (Nutri, 6 December 2026): {item id: file data id}, the whole list again with a new static build
    icon_info = {'lookups': 0}
    if changed and info.get('icons_version') != data['version'] or 'icon' not in data:
        try:
            forever = fetch_icons(api)
            data['icon'] = {i: forever[i] for i in data['items'] if i in forever}
            info['icons_version'] = data['version']
            changed = True
        except RuntimeError as e:
            report['errors'].append(f'icons: {e}')
    if 'icon' in data:
        icon_cache = json.loads(ICON_FALLBACK.read_text()) if ICON_FALLBACK.exists() else {}
        without = sorted(i for i in data['items'] if i not in data['icon'] and i in cache)
        icon_info['lookups'] = lookup_icons(api, without, icon_cache, limit=1500)
        if icon_info['lookups']:
            ICON_FALLBACK.write_text(json.dumps(icon_cache, sort_keys=True, separators=(',', ':')) + '\n')
        for i in without:
            if icon_cache.get(i):
                data['icon'][i] = icon_cache[i]
                changed = True
        icon_info['count'] = len(data['icon'])
    # variant names: refresh from the game data when an unknown bonus list shows up, at most once a day
    bonus = json.loads(BONUS_NAMES.read_text()) if BONUS_NAMES.exists() else {'build': None, 'names': {}}
    unknown = sorted(b for b in bonus_ids if b not in bonus['names'])
    if unknown and info.get('bonus_checked') != today:
        info['bonus_checked'] = today
        try:
            build, names = fetch_bonus_names()
            bonus = {'build': build, 'names': names}
            BONUS_NAMES.write_text(json.dumps(bonus, indent=0, sort_keys=True) + '\n')
            unknown = sorted(b for b in bonus_ids if b not in names)
        except (OSError, ValueError, KeyError) as e:
            report['errors'].append(f'bonus names: {e}')
    used = {b: bonus['names'][b] for b in sorted(bonus_ids) if b in bonus['names']}
    if data.get('bonus') != used:
        data['bonus'] = used
        changed = True
    if changed:
        write_gz(path, data)
        info['rev'] = info.get('rev', 0) + 1
    report['items'] = {'count': len(data['items']), 'version': data['version'], 'lookups': looked,
                       'unknown': sum(1 for i in missing if not cache.get(i)),
                       'bonus': len(used), 'bonus_unknown': len(unknown), 'icons': icon_info}


def publish_cloudkit(out: Path, state: dict, report: dict) -> None:
    """Upload to every CloudKit environment that has a key (Nutri, 3 December 2026): Development for debug builds,
    Production for builds on a phone and the App Store. Both use the same private key; Production has its own key id."""
    if not os.environ.get('CLOUDKIT_KEY_ID'):
        report['cloudkit'] = 'skipped (no key)'
        return
    report['cloudkit'] = {}
    publish_env(out, state, report, 'development', os.environ['CLOUDKIT_KEY_ID'], state)
    if os.environ.get('CLOUDKIT_PROD_KEY_ID'):
        publish_env(out, state, report, 'production', os.environ['CLOUDKIT_PROD_KEY_ID'], state.setdefault('prod', {}))


def publish_env(out: Path, state: dict, report: dict, env: str, key_id: str, mem: dict) -> None:
    """Upload every house whose newest data is not yet in this environment, plus the meta record (Nutri, 1 December 2026).

    The revision that CloudKit has: state['houses'][key]['ck_rev'] for Development, mem['houses'][key] for Production
    (rev goes up with every update); a failed upload is retried on the next run. Alerts and feedback keep their memory in
    `mem` (the top level of state for Development), so the two environments never mix.
    """
    dev = env == 'development'
    have = {k: (st.get('ck_rev') if dev else mem.setdefault('houses', {}).get(k)) for k, st in state['houses'].items()}
    changed = [k for k, st in sorted(state['houses'].items()) if st.get('rev') and have[k] != st['rev']]
    try:
        with CloudKit(env, key_id) as ck:
            records = []
            for key in changed:
                region, hid = key.split('-')
                base = out / region / hid
                st = state['houses'][key]
                ruleset, faction = HOUSES.get(int(hid), ('unknown', 'unknown'))
                fields = {'region': region, 'house': int(hid), 'ruleset': ruleset, 'faction': faction,
                          'ts': st['ts'], 'published': st.get('auctions') or '', 'items': st['items'],
                          'listings': st['listings']}
                fields['summary'] = ck.upload_asset('House', key, 'summary', (base / 'summary.json.gz').read_bytes())
                fields['hourly'] = ck.upload_asset('House', key, 'hourly', merged(base, 'hourly'))
                fields['daily'] = ck.upload_asset('House', key, 'daily', merged(base, 'daily'))
                records.append({'recordType': 'House', 'recordName': key, 'fields': fields})
            if records:
                meta = {'updated': int(time.time()), 'config': json.dumps(CONFIG),
                        'houses': ck.upload_asset('Meta', 'meta', 'houses', (out / 'meta.json.gz').read_bytes())}
                records.append({'recordType': 'Meta', 'recordName': 'meta', 'fields': meta})
                ck.save(records)
                for key in changed:
                    if dev:
                        state['houses'][key]['ck_rev'] = state['houses'][key]['rev']
                    else:
                        mem['houses'][key] = state['houses'][key]['rev']
            items = state.get('items', {})
            items_have = items.get('ck_rev') if dev else mem.get('items_rev')
            if items.get('rev') and items_have != items['rev']:
                ck.save([{'recordType': 'Meta', 'recordName': 'items', 'fields': {
                    'updated': int(time.time()), 'itemsRev': items['rev'], 'itemsVersion': items.get('version') or '',
                    'items': ck.upload_asset('Meta', 'items', 'items', (out / 'items.json.gz').read_bytes())}}])
                if dev:
                    items['ck_rev'] = items['rev']
                else:
                    mem['items_rev'] = items['rev']
            alerts = check_alerts(ck, out, mem, changed, lambda p: read_gz(p, {}), LADDERS)
            try:
                feedback = feedback_to_issues(ck, mem)
            except CloudKitError as e:  # feedback never fails the price run
                feedback = {'error': str(e)[:200]}
            if dev:
                report['alerts'], report['feedback'] = alerts, feedback
            else:
                report['alerts_prod'], report['feedback_prod'] = alerts, feedback
            report['cloudkit'][env] = {'records': len(records), 'requests': ck.requests}
    except (CloudKitError, OSError, KeyError) as e:
        report['errors'].append(f'cloudkit {env}: {e}')


def write_run_marker(now: dt.datetime, report: dict) -> None:
    RUNS.mkdir(exist_ok=True)
    name = f"last-run-{now:%d-%m-%Y-%H-%M}.txt"
    (RUNS / name).write_text(json.dumps(report, indent=1) + '\n')
    markers = sorted(RUNS.glob('last-run-*.txt'), key=lambda p: p.stat().st_mtime)
    for old in markers[:-KEEP_RUNS]:
        old.unlink()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=str(ROOT / 'out'))
    ap.add_argument('--force', action='store_true', help='ignore Last-Modified and process every house')
    args = ap.parse_args()
    out = Path(args.out)
    started = time.time()
    now = dt.datetime.now(ZoneInfo('Europe/Brussels'))
    state = json.loads(STATE.read_text()) if STATE.exists() else {'houses': {}}
    api = Blizzard()
    report = {'started': now.isoformat(timespec='seconds'), 'houses': {}, 'errors': []}

    for region in REGIONS:
        ns = f'dynamic-forever-{region}'
        status, index, _ = api.get(region, f'/data/wow/ruleset/{INDEX_RULESET}/auctions/', ns)
        if status != 200:
            report['errors'].append(f'{region} index HTTP {status}')
            continue
        ids = [a['id'] for a in index.get('auctions', [])]
        unknown = [i for i in ids if i not in HOUSES]
        if unknown:
            report['errors'].append(f'{region} unknown house ids {unknown}')
        for hid in ids:
            key = f'{region}-{hid}'
            st = state['houses'].setdefault(key, {})
            base_path = f'/data/wow/ruleset/{INDEX_RULESET}/auctions/{hid}'
            got = {}
            changed = False
            for part, path in (('auctions', base_path), ('commodities', base_path + '/commodities')):
                status, data, modified = api.get(region, path, ns, None if args.force else st.get(part))
                got[part] = (status, data, modified)
                changed |= status == 200
            if not changed:
                report['houses'][key] = 'unchanged'
                continue
            for part, path in (('auctions', base_path), ('commodities', base_path + '/commodities')):
                if got[part][0] == 304:  # the other half changed: we need both halves
                    got[part] = api.get(region, path, ns)
            if any(got[p][0] != 200 for p in got):
                report['errors'].append(f"{key} HTTP {[got[p][0] for p in got]}")
                continue
            auctions = got['auctions'][1].get('auctions', [])
            commodities = got['commodities'][1].get('auctions', [])
            summary = summarize(auctions, commodities)
            LADDERS[key] = ladder_of(summarize.last_units)
            ts = int(time.time())
            ts -= ts % 3600  # one point per hour
            ruleset, faction = HOUSES.get(hid, ('unknown', 'unknown'))
            house_dir = out / region / str(hid)
            update_history(house_dir, summary, ts)  # first: it sets the market price in the summary
            size = write_gz(house_dir / 'summary.json.gz', {
                'region': region, 'house': hid, 'ruleset': ruleset, 'faction': faction,
                'published': got['auctions'][2], 'ts': ts,
                'fields': ['minp', 'mkt', 'med', 'qty', 'n'], 'items': summary,
            })
            st.update(auctions=got['auctions'][2], commodities=got['commodities'][2])
            st.update(listings=len(auctions) + len(commodities), items=len(summary), ts=ts, rev=st.get('rev', 0) + 1)
            report['houses'][key] = {'listings': st['listings'], 'items': len(summary), 'summary_bytes': size}

    try:
        update_items(api, out, state, now, report)
    except (RuntimeError, OSError, ValueError, KeyError) as e:
        report['errors'].append(f'items: {e}')

    try:  # the Taldramir tool on wowforever.be; whatever goes wrong here never touches the run of the app
        report['site_prices'] = write_site_prices(LADDERS, {k: st.get('auctions') for k, st in state['houses'].items()})
    except Exception as e:  # noqa: BLE001
        report['site_prices'] = f'error: {e}'[:200]

    # meta: every house with its ruleset, faction and last update, for the app
    meta = {'updated': int(time.time()), 'houses': []}
    for key, st in sorted(state['houses'].items()):
        region, hid = key.split('-')
        ruleset, faction = HOUSES.get(int(hid), ('unknown', 'unknown'))
        meta['houses'].append({'region': region, 'house': int(hid), 'ruleset': ruleset, 'faction': faction,
                               'published': st.get('auctions'), 'items': st.get('items', 0),
                               'listings': st.get('listings', 0)})
    write_gz(out / 'meta.json.gz', meta)
    publish_cloudkit(out, state, report)

    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + '\n')
    report.update(requests=api.requests, seconds=round(time.time() - started, 1))
    write_run_marker(now, report)
    print(json.dumps({k: v for k, v in report.items() if k != 'houses'}))
    print(sum(1 for v in report['houses'].values() if v != 'unchanged'), 'houses updated,',
          sum(1 for v in report['houses'].values() if v == 'unchanged'), 'unchanged')
    failed = any(e.startswith('cloudkit') for e in report['errors'])
    return 1 if failed or (report['errors'] and not any(v != 'unchanged' for v in report['houses'].values())) else 0


if __name__ == '__main__':
    sys.exit(main())
