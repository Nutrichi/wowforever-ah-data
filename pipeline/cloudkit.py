"""Small client for CloudKit Web Services (public database), standard library plus the openssl command.

Authentication with a server-to-server key (Nutri, 1 December 2026): env CLOUDKIT_KEY_ID and CLOUDKIT_PRIVATE_KEY (PEM,
EC P-256). Every request is signed: base64(ECDSA-SHA256("date:base64(sha256(body)):subpath")).
CLOUDKIT_ENV is 'development' (default) or 'production'. A server-to-server key belongs to one environment: the same
key pair is registered twice, so Production has its own key id (CLOUDKIT_PROD_KEY_ID, Nutri, 3 December 2026).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

CONTAINER = 'iCloud.be.lvit.wowforever.auctionhouse'
HOST = 'https://api.apple-cloudkit.com'


# A dropped or refused connection, a timeout or a half answer: worth another try (27 December 2026, Errno 104).
DROPPED = (OSError, http.client.HTTPException)


class CloudKitError(RuntimeError):
    pass


class CloudKit:
    def __init__(self, env: str | None = None, key_id: str | None = None) -> None:
        self.key_id = (key_id or os.environ['CLOUDKIT_KEY_ID']).strip()
        pem = os.environ['CLOUDKIT_PRIVATE_KEY'].strip().replace('\\n', '\n')
        self.env = env or os.environ.get('CLOUDKIT_ENV', 'development')
        fd, self._key_path = tempfile.mkstemp(suffix='.pem')
        with os.fdopen(fd, 'w') as f:
            f.write(pem + '\n')
        os.chmod(self._key_path, 0o600)
        self.requests = 0

    def close(self) -> None:
        try:
            os.unlink(self._key_path)
        except FileNotFoundError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _sign(self, message: bytes) -> str:
        out = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', self._key_path],
                             input=message, capture_output=True, check=True).stdout
        return base64.b64encode(out).decode()

    def call(self, op: str, body: dict, retries: int = 4) -> dict:
        """POST to /database/1/<container>/<env>/public/<op>, signed."""
        subpath = f'/database/1/{CONTAINER}/{self.env}/public/{op}'
        raw = json.dumps(body, separators=(',', ':')).encode()
        for attempt in range(retries):
            date = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            digest = base64.b64encode(hashlib.sha256(raw).digest()).decode()
            headers = {
                'Content-Type': 'application/json',
                'X-Apple-CloudKit-Request-KeyID': self.key_id,
                'X-Apple-CloudKit-Request-ISO8601Date': date,
                'X-Apple-CloudKit-Request-SignatureV1': self._sign(f'{date}:{digest}:{subpath}'.encode()),
            }
            self.requests += 1
            try:
                with urllib.request.urlopen(urllib.request.Request(HOST + subpath, raw, headers), timeout=60) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors='replace')
                if e.code in (429, 500, 503) and attempt < retries - 1:
                    try:
                        wait = float(json.loads(text).get('retryAfter', 0))
                    except ValueError:
                        wait = 0
                    time.sleep(max(wait, 2 ** attempt * 3))
                    continue
                raise CloudKitError(f'{op} HTTP {e.code}: {text[:500]}') from None
            except DROPPED as e:
                if attempt == retries - 1:
                    raise CloudKitError(f'{op}: {e}') from None
                time.sleep(2 ** attempt * 3)
        raise CloudKitError(f'{op}: no answer')

    def upload_asset(self, record_type: str, record_name: str, field: str, data: bytes, retries: int = 4) -> dict:
        """Upload one file; returns the asset value for a records/modify call. Every try asks for a new upload url."""
        for attempt in range(retries):
            res = self.call('assets/upload', {
                'zoneID': {'zoneName': '_defaultZone'},
                'tokens': [{'recordType': record_type, 'recordName': record_name, 'fieldName': field}],
            })
            url = res['tokens'][0]['url']
            req = urllib.request.Request(url, data, {'Content-Type': 'application/octet-stream'})
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.load(r)['singleFile']
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                    raise CloudKitError(f'upload {record_name}.{field} HTTP {e.code}') from None
            except DROPPED as e:
                if attempt == retries - 1:
                    raise CloudKitError(f'upload {record_name}.{field}: {e}') from None
            time.sleep(2 ** attempt * 3)
        raise CloudKitError(f'upload {record_name}.{field}: no answer')

    def save(self, records: list[dict]) -> list[dict]:
        """forceReplace a list of {'recordType', 'recordName', 'fields': {name: value}} records (max 200)."""
        ops = [{'operationType': 'forceReplace', 'record': {
            'recordType': r['recordType'], 'recordName': r['recordName'],
            'fields': {k: {'value': v} for k, v in r['fields'].items()}}} for r in records]
        res = self.call('records/modify', {'operations': ops, 'atomic': False})
        bad = [r for r in res.get('records', []) if 'serverErrorCode' in r]
        if bad:
            raise CloudKitError(f'records/modify: {bad[:3]}')
        return res.get('records', [])

    def lookup(self, names: list[str]) -> list[dict]:
        res = self.call('records/lookup', {'records': [{'recordName': n} for n in names]})
        return res.get('records', [])

    def query(self, record_type: str, filters: list | None = None, limit: int = 200) -> list[dict]:
        """All records of a type (follows continuation markers)."""
        out, marker = [], None
        while True:
            body = {'query': {'recordType': record_type, 'filterBy': filters or []}, 'resultsLimit': limit}
            if marker:
                body['continuationMarker'] = marker
            res = self.call('records/query', body)
            out += res.get('records', [])
            marker = res.get('continuationMarker')
            if not marker:
                return out
