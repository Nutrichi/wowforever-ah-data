"""Small client for the Blizzard API, standard library only.

Credentials come from the environment (BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET); in GitHub Actions they are
repository secrets. They are never written to disk or to the output.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = 'wowforever-ah-data/1.0 (+https://github.com/Nutrichi/wowforever-ah-data)'
REGIONS = ('eu', 'us')


class Blizzard:
    def __init__(self) -> None:
        self.client_id = os.environ['BLIZZARD_CLIENT_ID']
        self.client_secret = os.environ['BLIZZARD_CLIENT_SECRET']
        self._token: str | None = None
        self._token_until = 0.0
        self.requests = 0

    def token(self) -> str:
        if self._token and time.time() < self._token_until - 60:
            return self._token
        auth = base64.b64encode(f'{self.client_id}:{self.client_secret}'.encode()).decode()
        req = urllib.request.Request(
            'https://oauth.battle.net/token',
            data=b'grant_type=client_credentials',
            headers={'Authorization': f'Basic {auth}', 'User-Agent': USER_AGENT,
                     'Content-Type': 'application/x-www-form-urlencoded'},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        self._token = data['access_token']
        self._token_until = time.time() + int(data.get('expires_in', 3600))
        return self._token

    def get(self, region: str, path: str, namespace: str, since: str | None = None,
            retries: int = 3) -> tuple[int, dict | None, str | None]:
        """GET a path. Returns (status, json or None, Last-Modified). 304 when nothing changed since `since`."""
        url = f'https://{region}.api.blizzard.com{path}'
        headers = {
            'Authorization': f'Bearer {self.token()}',
            'Battlenet-Namespace': namespace,
            'Accept-Encoding': 'gzip',
            'User-Agent': USER_AGENT,
        }
        if since:
            headers['If-Modified-Since'] = since
        for attempt in range(retries):
            self.requests += 1
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as r:
                    raw = r.read()
                    if r.headers.get('Content-Encoding') == 'gzip':
                        raw = gzip.decompress(raw)
                    return r.status, json.loads(raw), r.headers.get('Last-Modified')
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return 304, None, since
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2 ** attempt * 3)
                    continue
                if e.code == 401 and attempt < retries - 1:
                    self._token = None
                    headers['Authorization'] = f'Bearer {self.token()}'
                    continue
                return e.code, None, None
            except (urllib.error.URLError, TimeoutError):
                if attempt < retries - 1:
                    time.sleep(2 ** attempt * 3)
                    continue
                raise
        return 0, None, None
