"""
mail_mirror/oauth_token.py - access tokens for Gmail / Outlook mailboxes (imx_09).

The worker never sees a refresh token or the key that encrypts it. It asks the Supabase edge function
imx-oauth-token (authenticated with the service key the worker already uses for its RPCs) for a short-lived
access token of one opted-in mailbox, and keeps it in memory until shortly before it expires.
"""

import threading
import time
from datetime import datetime

import requests

from . import settings

TIMEOUT = 30


class TokenReauth(Exception):
    """The account must be reconnected in Settings > Email."""


class TokenUnavailable(Exception):
    """Temporary problem (busy refresh, network, 5xx): try again on a later tick."""


def _service_key() -> str:
    import os
    key = os.getenv('SUPABASE_SERVICE_KEY', '')
    if not key:
        from config import SUPABASE_SERVICE_KEY  # the service's existing setting
        key = SUPABASE_SERVICE_KEY
    return key


class TokenSource:
    def __init__(self, url: str | None = None, key_fn=_service_key, session=None, clock=time.time):
        self._url = url or settings.OAUTH_TOKEN_URL
        self._key_fn = key_fn
        self._http = session or requests.Session()
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, float, str, list]] = {}

    def invalidate(self, mailbox_id: str) -> None:
        with self._lock:
            self._cache.pop(mailbox_id, None)

    def info(self, mailbox_id: str) -> dict:
        self.get(mailbox_id)
        with self._lock:
            tok, exp, provider, scopes = self._cache[mailbox_id]
        return {'provider': provider, 'scopes': scopes, 'expires': exp}

    def get(self, mailbox_id: str) -> str:
        with self._lock:
            hit = self._cache.get(mailbox_id)
            if hit and hit[1] - 120 > self._clock():
                return hit[0]
        try:
            res = self._http.post(self._url, json={'mailbox_id': mailbox_id}, timeout=TIMEOUT,
                                  headers={'Authorization': f'Bearer {self._key_fn()}', 'Content-Type': 'application/json'})
        except requests.RequestException as e:
            raise TokenUnavailable(f'token service unreachable: {type(e).__name__}') from e
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code == 410 or body.get('reauth'):
            raise TokenReauth(body.get('error') or 'Reconnect the account in Settings > Email.')
        if res.status_code == 409 or res.status_code == 404:
            raise TokenReauth(body.get('error') or 'This mailbox is not set up for sync any more.')
        if not res.ok or not body.get('access_token'):
            raise TokenUnavailable(f'token service answered {res.status_code}: {str(body.get("error") or "")[:120]}')
        exp = self._clock() + 50 * 60
        if body.get('expires_at'):
            try:
                exp = datetime.fromisoformat(str(body['expires_at']).replace('Z', '+00:00')).timestamp()
            except ValueError:
                pass
        with self._lock:
            self._cache[mailbox_id] = (body['access_token'], exp, body.get('provider') or '', list(body.get('scopes') or []))
        return body['access_token']
