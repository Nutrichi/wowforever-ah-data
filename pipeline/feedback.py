"""Feedback from the app to GitHub issues (Nutri, 2 December 2026, design §6).

Once an hour: read the Feedback records in the public CloudKit database and open an issue in the private app repository
for every record we have not handled yet, so the owner gets an e-mail from GitHub. Needs the repository secret
FEEDBACK_ISSUES_TOKEN (fine-grained token, Issues read and write on that one repository).

This repository and its run logs are public: never print or store the content of a feedback (text, e-mail). Only counts
go into the report; state.json keeps the CloudKit record names (random ids) that were turned into an issue.
The pipeline cannot change a user's Feedback record (only its creator may write), hence the list in state.json.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from cloudkit import CloudKit

REPO = 'Nutrichi/wow-forever-auction-house'
EVERY = 3300  # seconds; the cron runs every 15 minutes, so this is once an hour
KINDS = {'idea': 'Idea', 'bug': 'Bug', 'data': 'Wrong price or item', 'other': 'Other'}


def _value(record: dict, name: str, default=''):
    return (record.get('fields', {}).get(name) or {}).get('value', default)


def _safe(text: str) -> str:
    """No @mentions (they would notify strangers) and no closing of our quote block."""
    return text.replace('@', '@​')


def _issue(token: str, record: dict) -> int:
    message = str(_value(record, 'message')).strip()
    kind = KINDS.get(str(_value(record, 'kind')), 'Other')
    first = ' '.join(message.split())[:60] or '(empty)'
    created = (record.get('created') or {}).get('timestamp', 0)
    when = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(created / 1000)) if created else 'unknown'
    email = str(_value(record, 'email')).strip()
    body = '\n'.join([
        '\n'.join('> ' + _safe(line) for line in (message or '(empty)').splitlines()),
        '',
        '| | |', '|---|---|',
        f'| Kind | {kind} |',
        f"| E-mail | `{email.replace('`', '')}` |" if email else '| E-mail | (none) |',
        f"| App version | {_value(record, 'appVersion') or '?'} |",
        f"| Device | {_value(record, 'platform') or '?'} |",
        f"| Language | {_value(record, 'language') or '?'} |",
        f'| Sent | {when} |',
        f"| CloudKit record | `{record['recordName']}` |",
        '',
        '_Sent from the feedback form in the app._',
    ])
    req = urllib.request.Request(
        f'https://api.github.com/repos/{REPO}/issues',
        json.dumps({'title': f'[{kind}] {_safe(first)}', 'body': body}).encode(),
        {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
         'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json',
         'User-Agent': 'wowforever-ah-data'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)['number']


def feedback_to_issues(ck: CloudKit, state: dict) -> dict:
    token = os.environ.get('FEEDBACK_ISSUES_TOKEN', '').strip()
    if not token:
        return {'skipped': 'no token'}
    memory = state.setdefault('feedback', {'done': [], 'last': 0})
    now = int(time.time())
    if now - memory.get('last', 0) < EVERY:
        return {'skipped': 'checked less than an hour ago'}
    records = ck.query('Feedback')
    done = set(memory['done'])
    new = sorted((r for r in records if r['recordName'] not in done),
                 key=lambda r: (r.get('created') or {}).get('timestamp', 0))
    report = {'records': len(records), 'new': len(new), 'issues': 0, 'failed': 0}
    for record in new:
        try:
            _issue(token, record)
        except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
            report['failed'] += 1
            report['error'] = f'HTTP {e.code}' if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            break  # try again next hour, in the same order
        memory['done'].append(record['recordName'])
        report['issues'] += 1
    memory['last'] = now
    return report
