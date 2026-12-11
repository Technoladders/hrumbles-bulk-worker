"""
mail_mirror/imap_client.py - a thin, READ-ONLY wrapper over imaplib.

Rules this module enforces:
  * folders are opened with EXAMINE only - never SELECT, never STORE / EXPUNGE /
    COPY / MOVE / DELETE. The one write is APPEND (Sent copy of an app send).
  * message bodies are fetched with BODY.PEEK[] so \\Seen is never set.
  * TLS certificates are verified (ssl.create_default_context()).
  * folder names are kept RAW (modified UTF-7, exactly as the server sent them)
    for every command; the decoded form is only used for role detection/display.

The pure helpers (parse_list_line, detect_role, decode_mutf7, parse_fetch) are
module level so they can be unit tested without a server.
"""

import imaplib
import re
import socket
import ssl
from datetime import datetime, timedelta, timezone

# imaplib refuses server lines over 10 000 bytes; "UID SEARCH ALL" on a big
# folder is one long line.
imaplib._MAXLINE = 20_000_000

_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
_MONTH_NUM = {m.lower(): i + 1 for i, m in enumerate(_MONTHS)}


class ImapError(Exception):
    """Any IMAP / connection problem (retry next tick)."""


class ImapAuthError(ImapError):
    """The server refused the credentials (ask the user to reconnect)."""


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------

def decode_mutf7(s: str) -> str:
    """IMAP modified UTF-7 (RFC 3501 5.1.3) -> str. Never raises."""
    def repl(m):
        chunk = m.group(1)
        if chunk == '':
            return '&'
        b64 = chunk.replace(',', '/')
        b64 += '=' * (-len(b64) % 4)
        try:
            import base64
            return base64.b64decode(b64).decode('utf-16-be', 'replace')
        except Exception:
            return m.group(0)
    try:
        return re.sub(r'&([^-]*)-', repl, s)
    except Exception:
        return s


def encode_mutf7(s: str) -> str:
    """str -> IMAP modified UTF-7 (used by tests and for completeness)."""
    import base64
    out, buf = [], []

    def flush():
        if buf:
            raw = ''.join(buf).encode('utf-16-be')
            out.append('&' + base64.b64encode(raw).decode().rstrip('=').replace('/', ',') + '-')
            buf.clear()

    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append('&-' if ch == '&' else ch)
        else:
            buf.append(ch)
    flush()
    return ''.join(out)


_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', re.S)

_SPECIAL_USE = {
    '\\sent': 'sent', '\\trash': 'trash', '\\junk': 'junk', '\\drafts': 'drafts',
    '\\archive': 'archive', '\\all': 'archive',
}
_NAME_ROLES = [
    ('inbox', {'inbox'}),
    ('sent', {'sent', 'sent items', 'sent mail', 'sent messages', 'sent-mail', 'sentitems', 'outbox items'}),
    ('drafts', {'drafts', 'draft', 'drafts items'}),
    ('trash', {'trash', 'deleted items', 'deleted messages', 'deleted', 'bin', 'recycle bin'}),
    ('junk', {'junk', 'spam', 'junk email', 'junk e-mail', 'junk mail', 'bulk mail'}),
    ('archive', {'archive', 'archives', 'all mail', 'allmail'}),
]


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return re.sub(r'\\(.)', r'\1', s[1:-1])
    return s


def parse_list_line(line) -> dict | None:
    """One LIST response item -> {name, delimiter, flags[]} or None.
    `line` is bytes, str, or the (header, literal) tuple imaplib returns for
    folder names sent as literals."""
    if isinstance(line, tuple):
        head, lit = line[0], line[1]
        head = head.decode('utf-8', 'replace') if isinstance(head, bytes) else head
        lit = lit.decode('utf-8', 'replace') if isinstance(lit, bytes) else lit
        head = re.sub(r'\{\d+\}\s*$', '', head)
        line = head + '"' + lit.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if isinstance(line, bytes):
        line = line.decode('utf-8', 'replace')
    if not isinstance(line, str):
        return None
    m = _LIST_RE.match(line.strip())
    if not m:
        return None
    delim = m.group('delim')
    return {
        'name': _unquote(m.group('name')),
        'delimiter': None if delim == 'NIL' else _unquote(delim),
        'flags': [f for f in m.group('flags').split() if f],
    }


def detect_role(raw_name: str, flags, delimiter: str | None) -> str:
    """inbox | sent | drafts | trash | junk | archive | other.
    SPECIAL-USE flags win; then the (decoded) folder name."""
    for f in flags or []:
        role = _SPECIAL_USE.get(f.lower())
        if role:
            return role
    name = decode_mutf7(raw_name).strip()
    if name.upper() == 'INBOX':
        return 'inbox'
    last = name
    if delimiter and delimiter in name:
        last = name.rsplit(delimiter, 1)[-1]
    elif '/' in name:
        last = name.rsplit('/', 1)[-1]
    low = re.sub(r'\s+', ' ', last.strip().lower())
    # "INBOX.Sent" style: the last component decides, but INBOX itself stays inbox
    for role, names in _NAME_ROLES:
        if low in names:
            return role
    return 'other'


def imap_date(d: datetime) -> str:
    """01-Dec-2026 (English month names whatever the locale)."""
    return f'{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}'


def _parse_internaldate(s: str | None) -> str | None:
    if not s:
        return None
    m = re.match(r'\s*(\d{1,2})-([A-Za-z]{3})-(\d{4})\s+(\d{2}):(\d{2}):(\d{2})\s*([+-]\d{4})?', s)
    if not m:
        return None
    try:
        day, mon, year, hh, mm, ss, tz = m.groups()
        off = 0
        if tz:
            off = (int(tz[1:3]) * 60 + int(tz[3:5])) * (1 if tz[0] == '+' else -1)
        dt = datetime(int(year), _MONTH_NUM[mon.lower()], int(day), int(hh), int(mm), int(ss),
                      tzinfo=timezone(timedelta(minutes=off)))
        return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except (KeyError, ValueError, OverflowError):
        return None


def _meta(text: str) -> dict:
    uid = re.search(r'\bUID (\d+)', text)
    flags = re.search(r'FLAGS \(([^)]*)\)', text)
    idate = re.search(r'INTERNALDATE "([^"]*)"', text)
    size = re.search(r'RFC822\.SIZE (\d+)', text)
    return {
        'uid': int(uid.group(1)) if uid else None,
        'flags': flags.group(1).split() if flags else None,
        'internal_date': _parse_internaldate(idate.group(1)) if idate else None,
        'size': int(size.group(1)) if size else None,
    }


def parse_fetch(data) -> list[dict]:
    """imaplib UID FETCH response -> [{uid, flags, internal_date, size, raw}].
    `raw` is the message/header literal when one was requested, else None.
    The UID may arrive before or after the literal, so metadata is read from
    the line that precedes it and from the trailer that follows it."""
    out: list[dict] = []
    after_tuple = False
    for item in data or []:
        if isinstance(item, tuple):
            head = item[0].decode('utf-8', 'replace') if isinstance(item[0], bytes) else str(item[0])
            rec = {'raw': item[1], '_head': head, '_trail': ''}
            out.append(rec)
            after_tuple = True
            continue
        if isinstance(item, bytes):
            text = item.decode('utf-8', 'replace')
            if after_tuple and out:
                out[-1]['_trail'] = text
                after_tuple = False
                continue
            after_tuple = False
            if text.strip() in ('', ')'):
                continue
            out.append({'raw': None, '_head': text, '_trail': ''})
    res = []
    for rec in out:
        meta = _meta(rec['_head'] + ' ' + rec['_trail'])
        if meta['uid'] is None:
            continue
        meta['raw'] = rec['raw']
        res.append(meta)
    return res


def parse_search(data) -> list[int]:
    uids: list[int] = []
    for item in data or []:
        if isinstance(item, bytes):
            uids.extend(int(x) for x in item.split() if x.isdigit())
    return sorted(set(uids))


def parse_capabilities(caps) -> dict:
    up = {str(c).upper() for c in caps or ()}
    return {
        'idle': 'IDLE' in up,
        'condstore': 'CONDSTORE' in up,
        'qresync': 'QRESYNC' in up,
        'uidplus': 'UIDPLUS' in up,
        'special_use': 'SPECIAL-USE' in up,
        'move': 'MOVE' in up,
    }


def quote(name: str) -> str:
    """Quote a raw (already mUTF-7 / ASCII) mailbox name or string argument."""
    if re.search(r'[\r\n\x00]', name):
        raise ImapError('Invalid folder name.')
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


# ---------------------------------------------------------------------------
# connection
# ---------------------------------------------------------------------------

def _pinned_ssl_class(pin_ip: str | None):
    class _Imap4SSL(imaplib.IMAP4_SSL):
        def _create_socket(self, timeout):
            sock = socket.create_connection((pin_ip or self.host, self.port), timeout)
            return self.ssl_context.wrap_socket(sock, server_hostname=self.host)
    return _Imap4SSL


def _pinned_plain_class(pin_ip: str | None):
    class _Imap4(imaplib.IMAP4):
        def _create_socket(self, timeout):
            return socket.create_connection((pin_ip or self.host, self.port), timeout)
    return _Imap4


class ImapClient:
    """One IMAP session. All folder names are RAW server names."""

    def __init__(self, host: str, port: int = 993, secure: bool = True, timeout: float = 45, pin_ip: str | None = None):
        self.host, self.port, self.secure, self.timeout, self.pin_ip = host, port, secure, timeout, pin_ip
        self.conn: imaplib.IMAP4 | None = None
        self._caps: dict = {}

    # connection -------------------------------------------------------------
    def connect(self) -> None:
        ctx = ssl.create_default_context()
        try:
            if self.secure:
                self.conn = _pinned_ssl_class(self.pin_ip)(self.host, self.port, ssl_context=ctx, timeout=self.timeout)
            else:
                self.conn = _pinned_plain_class(self.pin_ip)(self.host, self.port, timeout=self.timeout)
                if 'STARTTLS' not in {str(c).upper() for c in self.conn.capabilities}:
                    raise ImapError('The server does not offer STARTTLS; refusing to send the password in clear text.')
                self.conn.starttls(ssl_context=ctx)
        except ImapError:
            raise
        except ssl.SSLCertVerificationError as e:
            raise ImapError(f'The server certificate could not be verified: {getattr(e, "verify_message", e)}')
        except (OSError, imaplib.IMAP4.error, EOFError) as e:
            raise ImapError(f'Could not connect to {self.host}:{self.port}: {e}')

    def login(self, username: str, password: str) -> None:
        try:
            self.conn.login(username, password)
        except imaplib.IMAP4.abort as e:
            raise ImapError(f'Connection lost during login: {e}')
        except imaplib.IMAP4.error as e:
            text = str(e)
            # a plain "NO" from LOGIN means bad credentials; throttling / outages are retried
            if re.search(r'UNAVAILABLE|TOOMANY|LIMIT|temporar|try again|throttl|busy|maintenance', text, re.I):
                raise ImapError(f'The mail server is temporarily unavailable: {text[:200]}')
            raise ImapAuthError('The server rejected the username or password.')
        except (OSError, EOFError) as e:
            raise ImapError(f'Connection lost during login: {e}')
        try:
            typ, data = self.conn.capability()
            if typ == 'OK':
                self._caps = parse_capabilities(self.conn.capabilities)
        except Exception:
            self._caps = parse_capabilities(getattr(self.conn, 'capabilities', ()))

    def capabilities(self) -> dict:
        return dict(self._caps)

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is None:
            return
        try:
            conn.logout()
        except Exception:
            try:
                conn.shutdown()
            except Exception:
                pass

    # folders ----------------------------------------------------------------
    def list_folders(self) -> list[dict]:
        typ, data = self._cmd(self.conn.list)
        folders = []
        for item in data or []:
            parsed = parse_list_line(item)
            if not parsed:
                continue
            if any(f.lower() in ('\\noselect', '\\nonexistent') for f in parsed['flags']):
                continue
            parsed['display'] = decode_mutf7(parsed['name'])
            parsed['role'] = detect_role(parsed['name'], parsed['flags'], parsed['delimiter'])
            folders.append(parsed)
        return folders

    def examine(self, name: str) -> dict:
        """Open read-only. Returns uidvalidity / uidnext / exists / highestmodseq."""
        typ, data = self._cmd(self.conn.select, quote(name), True)  # readonly=True -> EXAMINE
        u = self.conn.untagged_responses

        def first(key):
            v = u.get(key)
            if not v:
                return None
            m = re.search(rb'\d+', v[0] if isinstance(v[0], bytes) else str(v[0]).encode())
            return int(m.group(0)) if m else None

        return {
            'uidvalidity': first('UIDVALIDITY'),
            'uidnext': first('UIDNEXT'),
            'exists': first('EXISTS') or 0,
            'highestmodseq': first('HIGHESTMODSEQ'),
        }

    # search -------------------------------------------------------------------
    def _search(self, *criteria: str) -> list[int]:
        typ, data = self._cmd(self.conn.uid, 'SEARCH', *criteria)
        return parse_search(data)

    def search_all(self) -> list[int]:
        return self._search('ALL')

    def search_since(self, since: datetime) -> list[int]:
        return self._search('SINCE', imap_date(since))

    def search_uid_range(self, low: int, high: str = '*') -> list[int]:
        """UIDs in low:high. NOTE: `N:*` always matches the last message even
        when N is above the highest UID, so callers must filter."""
        return self._search('UID', f'{int(low)}:{high}')

    def search_message_id(self, message_id: str) -> list[int]:
        return self._search('HEADER', 'Message-ID', quote(f'<{message_id}>'))

    # fetch ----------------------------------------------------------------------
    def _fetch(self, uids, items: str) -> list[dict]:
        if not uids:
            return []
        typ, data = self._cmd(self.conn.uid, 'FETCH', ','.join(str(int(u)) for u in uids), items)
        return parse_fetch(data)

    def fetch_meta(self, uids) -> dict:
        """{uid: {flags, internal_date, size}} (no bodies)."""
        return {r['uid']: {'flags': r['flags'] or [], 'internal_date': r['internal_date'], 'size': r['size']}
                for r in self._fetch(uids, '(UID FLAGS INTERNALDATE RFC822.SIZE)')}

    def fetch_bodies(self, uids) -> dict:
        """{uid: raw RFC822 bytes}; BODY.PEEK so nothing is marked read."""
        return {r['uid']: r['raw'] for r in self._fetch(uids, '(UID BODY.PEEK[])') if r['raw'] is not None}

    def fetch_header(self, uid: int) -> bytes | None:
        recs = self._fetch([uid], '(UID BODY.PEEK[HEADER])')
        return recs[0]['raw'] if recs else None

    def fetch_flags(self, uids) -> dict:
        """{uid: {'seen': bool, 'flagged': bool}}"""
        out = {}
        for r in self._fetch(uids, '(UID FLAGS)'):
            low = {f.lower() for f in (r['flags'] or [])}
            out[r['uid']] = {'seen': '\\seen' in low, 'flagged': '\\flagged' in low}
        return out

    # write (the only one) ---------------------------------------------------------
    def append(self, name: str, raw: bytes, flags: str = '\\Seen') -> None:
        typ, data = self._cmd(self.conn.append, quote(name), f'({flags})' if flags else None, None, raw)

    # plumbing ----------------------------------------------------------------------
    def _cmd(self, fn, *args):
        try:
            typ, data = fn(*args)
        except imaplib.IMAP4.abort as e:
            raise ImapError(f'Connection to the mail server was lost: {e}')
        except imaplib.IMAP4.error as e:
            raise ImapError(f'The mail server refused a command: {e}')
        except (OSError, EOFError) as e:
            raise ImapError(f'Connection to the mail server failed: {e}')
        if typ != 'OK':
            raise ImapError(f'The mail server answered {typ}: {data}')
        return typ, data
