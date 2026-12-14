"""
mail_mirror/providers.py - the few Gmail API and Microsoft Graph calls the mirror needs for Gmail / Outlook
mailboxes (imx_09). Plain `requests`, no Google / Microsoft client library.

Read-only by design: every call here is a GET except the two "send" calls used when the owner sends from
the Email workspace. Nothing modifies, moves, labels or deletes mail in the account.

Access tokens come from a TokenSource (oauth_token.py); a 401 asks it for a fresh token once.
"""

import base64
import hashlib
import random
import time
from urllib.parse import quote, urlencode

import requests

TIMEOUT = 45
GMAIL_API = 'https://gmail.googleapis.com/gmail/v1/users/me'
GRAPH_API = 'https://graph.microsoft.com/v1.0/me'
UID_MASK = (1 << 63) - 1


class ProviderError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f'{status}: {message}')
        self.status = status
        self.message = message


class ProviderAuthError(ProviderError):
    """The account's access was revoked or a permission is missing: the owner must reconnect it."""


class CursorGone(Exception):
    """Gmail history id too old / Graph delta token expired: start the folder's cursor again."""


def gmail_uid(msg_id: str) -> int:
    """Gmail ids are 64-bit hex numbers that grow over time; keep 63 bits (bigint)."""
    return int(msg_id, 16) & UID_MASK


def graph_uid(msg_id: str) -> int:
    """Graph ids are opaque strings: a stable 60-bit number derived from the (immutable) id."""
    return int(hashlib.sha256(msg_id.encode()).hexdigest()[:15], 16)


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


class _Http:
    def __init__(self, tokens, mailbox_id: str, session=None, sleep=time.sleep):
        self._tokens = tokens
        self._mailbox_id = mailbox_id
        self._http = session or requests.Session()
        self._sleep = sleep

    def _headers(self, extra=None) -> dict:
        h = {'Authorization': f'Bearer {self._tokens.get(self._mailbox_id)}'}
        if extra:
            h.update(extra)
        return h

    def _request(self, method: str, url: str, *, params=None, json_body=None, data=None, headers=None,
                 raw: bool = False, attempt: int = 0, auth_retry: bool = True):
        res = self._http.request(method, url, params=params, json=json_body, data=data,
                                 headers=self._headers(headers), timeout=TIMEOUT)
        if res.ok:
            if raw:
                return res.content
            if res.status_code in (202, 204) or not res.content:
                return {}
            return res.json()
        message, reason = _error_text(res)
        if res.status_code == 401 and auth_retry:
            self._tokens.invalidate(self._mailbox_id)
            return self._request(method, url, params=params, json_body=json_body, data=data, headers=headers,
                                 raw=raw, attempt=attempt, auth_retry=False)
        if res.status_code == 401:
            raise ProviderAuthError(401, message or 'access was revoked')
        if res.status_code == 403 and ('insufficient' in (message + reason).lower() or 'scope' in (message + reason).lower()
                                       or 'accessdenied' in reason.lower().replace('_', '')):
            raise ProviderAuthError(403, message or 'a permission is missing')
        retryable = res.status_code in (429, 500, 502, 503, 504) or (res.status_code == 403 and 'ratelimit' in reason.lower())
        if retryable and attempt < 4:
            wait = res.headers.get('Retry-After')
            try:
                delay = min(30.0, float(wait)) if wait else 2 ** attempt + random.random() / 2
            except ValueError:
                delay = 2 ** attempt
            self._sleep(delay)
            return self._request(method, url, params=params, json_body=json_body, data=data, headers=headers,
                                 raw=raw, attempt=attempt + 1, auth_retry=auth_retry)
        raise ProviderError(res.status_code, message or reason or 'request failed')


def _error_text(res) -> tuple[str, str]:
    try:
        err = res.json().get('error', {})
    except ValueError:
        return '', ''
    if isinstance(err, str):
        return err, err
    reason = ((err.get('errors') or [{}])[0].get('reason') or err.get('status') or err.get('code') or '')
    return str(err.get('message') or ''), str(reason)


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------

class GmailApi(_Http):
    """Folders are labels: INBOX and SENT."""

    def profile(self) -> dict:
        return self._request('GET', f'{GMAIL_API}/profile')

    def list_ids(self, label: str, after_epoch: int | None, page_token: str | None, page_size: int = 25):
        params = {'labelIds': label, 'maxResults': page_size}
        if after_epoch:
            params['q'] = f'after:{int(after_epoch)}'
        if page_token:
            params['pageToken'] = page_token
        d = self._request('GET', f'{GMAIL_API}/messages', params=params)
        return [m['id'] for m in d.get('messages') or []], d.get('nextPageToken')

    def history(self, start_id: str, label: str, page_token: str | None = None) -> dict:
        params = [('startHistoryId', str(start_id)), ('labelId', label), ('maxResults', '100'),
                  ('historyTypes', 'messageAdded'), ('historyTypes', 'messageDeleted'),
                  ('historyTypes', 'labelAdded'), ('historyTypes', 'labelRemoved')]
        if page_token:
            params.append(('pageToken', page_token))
        try:
            return self._request('GET', f'{GMAIL_API}/history', params=params)
        except ProviderError as e:
            if e.status == 404:
                raise CursorGone() from e
            raise

    def minimal(self, msg_id: str) -> dict | None:
        try:
            return self._request('GET', f'{GMAIL_API}/messages/{quote(msg_id)}', params={'format': 'minimal'})
        except ProviderError as e:
            if e.status == 404:
                return None
            raise

    def raw(self, msg_id: str) -> dict | None:
        """-> {raw: bytes, labelIds, internalDate (ms), sizeEstimate} or None when gone."""
        try:
            d = self._request('GET', f'{GMAIL_API}/messages/{quote(msg_id)}', params={'format': 'raw'})
        except ProviderError as e:
            if e.status == 404:
                return None
            raise
        d['raw'] = _b64url_decode(d.get('raw') or '')
        return d

    def message_id_header(self, msg_id: str) -> str | None:
        d = self._request('GET', f'{GMAIL_API}/messages/{quote(msg_id)}',
                          params={'format': 'metadata', 'metadataHeaders': 'Message-ID'})
        for h in (d.get('payload') or {}).get('headers') or []:
            if str(h.get('name', '')).lower() == 'message-id':
                return h.get('value')
        return None

    def send(self, raw: bytes) -> dict:
        body = {'raw': base64.urlsafe_b64encode(raw).decode().rstrip('=')}
        return self._request('POST', f'{GMAIL_API}/messages/send', json_body=body)


# ---------------------------------------------------------------------------
# Microsoft Graph
# ---------------------------------------------------------------------------

GRAPH_FOLDERS = {'Inbox': 'inbox', 'Sent Items': 'sentitems'}
_GRAPH_PREFER = 'IdType="ImmutableId", odata.maxpagesize=25'


class GraphApi(_Http):
    """Folders: Inbox and Sent Items (well-known names), read with delta queries."""

    def first_delta_url(self, folder: str, since_iso: str | None, use_filter: bool = True) -> str:
        params = {'$select': 'id,isRead,flag,receivedDateTime'}
        if since_iso and use_filter:
            params['$filter'] = f'receivedDateTime ge {since_iso}'
        return f'{GRAPH_API}/mailFolders/{GRAPH_FOLDERS[folder]}/messages/delta?{urlencode(params)}'

    def delta(self, url: str) -> tuple[list[dict], str | None, str | None]:
        """-> (items, nextLink, deltaLink). Raises CursorGone when the delta token expired."""
        try:
            d = self._request('GET', url, headers={'Prefer': _GRAPH_PREFER})
        except ProviderError as e:
            text = (e.message or '').lower()
            if e.status == 410 or 'syncstatenotfound' in text.replace(' ', '') or 'resyncrequired' in text.replace(' ', ''):
                raise CursorGone() from e
            raise
        return d.get('value') or [], d.get('@odata.nextLink'), d.get('@odata.deltaLink')

    def raw(self, msg_id: str) -> bytes | None:
        try:
            return self._request('GET', f'{GRAPH_API}/messages/{quote(msg_id, safe="")}/$value',
                                 headers={'Prefer': 'IdType="ImmutableId"'}, raw=True)
        except ProviderError as e:
            if e.status == 404:
                return None
            raise

    def send(self, raw: bytes) -> dict:
        """MIME send: the message is saved to Sent Items by Exchange."""
        return self._request('POST', f'{GRAPH_API}/sendMail', data=base64.b64encode(raw),
                             headers={'Content-Type': 'text/plain'})
