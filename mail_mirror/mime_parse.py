"""
mail_mirror/mime_parse.py - raw RFC822 bytes -> the JSON consumed by
imx_svc_ingest (see imx_02_engine.sql), plus the attachment bytes.

    msg, blobs = parse_message(raw, uid=12, flags=['\\Seen'], internal_date='2026-12-01T10:00:00Z')

`msg` is plain JSON-able data. `blobs` is {part_index: bytes}; the bytes are
never put in the RPC JSON - attachments.py uploads them to storage.

Robustness: malformed headers, unknown charsets and broken MIME never raise.
Everything is decoded with errors='replace' and NUL bytes / lone surrogates are
removed (Postgres text and jsonb reject them).
"""

import codecs
import hashlib
import html as html_lib
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

KEPT_HEADERS = ('list-unsubscribe', 'auto-submitted', 'precedence', 'x-auto-response-suppress', 'return-path', 'x-mailer')
MAX_PARTS = 2000
MAX_DEPTH = 40

_BOUNCE_SUBJECT = re.compile(
    r'undeliver|delivery (status )?notification|delivery failure|mail delivery (failed|subsystem)|returned mail|'
    r'failure notice|could not be delivered|not delivered|delivery has failed|message (blocked|rejected)|undelivered mail|'
    r'delivery incomplete|delayed|warning: could not send', re.I)
_BOUNCE_DELAY = re.compile(r'delayed|warning|still trying|\(delay\)|temporar', re.I)
_AUTO_SUBJECT = re.compile(
    r'^\s*(re:\s*)?(automatic reply|auto(matic)?[\s-]*(reply|response|responder)|autoreply|out of (the )?office|'
    r'away from (the )?office|vacation (reply|response)|abwesenheit)', re.I)
_REPORT_PART_TYPES = {'message/delivery-status', 'message/disposition-notification', 'text/rfc822-headers',
                      'message/feedback-report', 'message/global-delivery-status'}


# ---------------------------------------------------------------------------
# string hygiene
# ---------------------------------------------------------------------------

def clean_str(s):
    """Remove NUL and anything that cannot be encoded as UTF-8."""
    if s is None:
        return None
    if not isinstance(s, str):
        s = str(s)
    s = s.replace('\x00', '')
    try:
        s.encode('utf-8')
        return s
    except UnicodeEncodeError:
        return s.encode('utf-8', 'replace').decode('utf-8')


def _clean_obj(o):
    if isinstance(o, str):
        return clean_str(o)
    if isinstance(o, list):
        return [_clean_obj(x) for x in o]
    if isinstance(o, dict):
        return {k: _clean_obj(v) for k, v in o.items()}
    return o


def _bytes_to_str(b: bytes, charset: str | None = None) -> str:
    """Decode with the declared charset when usable, never raising."""
    if not b:
        return ''
    cs = (charset or '').strip().strip('"\'').lower()
    if cs in ('', 'unknown-8bit', 'x-unknown', 'unknown'):
        cs = ''
    if cs and cs not in ('us-ascii', 'ascii'):
        try:
            codecs.lookup(cs)
            return b.decode(cs, 'replace')
        except (LookupError, ValueError):
            pass
    try:
        return b.decode('utf-8')
    except UnicodeDecodeError:
        return b.decode('cp1252', 'replace')


def _raw_to_str(v) -> str:
    """A raw header value (str, maybe with surrogate-escaped 8-bit bytes) -> str."""
    if v is None:
        return ''
    if not isinstance(v, str):
        try:
            v = str(v)
        except Exception:
            return ''
    try:
        v.encode('utf-8')
        return v
    except UnicodeEncodeError:
        pass
    try:
        return _bytes_to_str(v.encode('utf-8', 'surrogateescape'))
    except Exception:
        return v.encode('utf-8', 'replace').decode('utf-8')


def decode_words(v: str) -> str:
    """RFC 2047 decode + unfold + collapse whitespace. Never raises."""
    v = _raw_to_str(v)
    v = re.sub(r'\r?\n[ \t]+', ' ', v)
    try:
        parts = []
        for chunk, cs in decode_header(v):
            parts.append(_bytes_to_str(chunk, cs) if isinstance(chunk, bytes) else chunk)
        v = ''.join(parts)
    except Exception:
        pass
    return re.sub(r'[\r\n\t]+', ' ', v).strip()


def _raw_headers(part, name: str) -> list[str]:
    lname = name.lower()
    out = []
    try:
        for k, v in part.raw_items():
            if k.lower() == lname:
                out.append(_raw_to_str(v))
    except Exception:
        pass
    return out


def _hdr(part, name: str) -> str | None:
    vals = _raw_headers(part, name)
    return vals[0] if vals else None


def _addresses(part, name: str) -> list[tuple[str, str]]:
    values = [re.sub(r'\r?\n[ \t]+', ' ', v) for v in _raw_headers(part, name)]
    if not values:
        return []
    try:
        pairs = getaddresses(values, strict=False)
    except TypeError:
        pairs = getaddresses(values)
    except Exception:
        return []
    out = []
    for display, addr in pairs:
        addr = (addr or '').strip().strip('<>').lower()
        if '@' not in addr or re.search(r'\s', addr):
            continue
        out.append((decode_words(display or '').strip('"\' '), addr))
    return out


def _dedupe(seq):
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def normalize_message_id(v: str | None) -> str | None:
    if not v:
        return None
    m = re.search(r'<([^<>]+)>', v)
    s = m.group(1) if m else v
    s = re.sub(r'\s+', '', s).strip('<>')
    return s[:998] or None


def _id_list(v: str | None) -> list[str]:
    if not v:
        return []
    ids = re.findall(r'<([^<>\s]+)>', v)
    if not ids:
        ids = [t.strip('<>') for t in v.split() if t.strip('<>')]
    return _dedupe([i[:998] for i in ids if i])


def sanitize_filename(name: str | None, fallback: str = 'attachment') -> str:
    n = clean_str(name or '') or ''
    n = re.sub(r'[\x00-\x1f\x7f]', '', n)
    n = re.sub(r'[\\/:*?"<>|]+', '_', n).strip().strip('.')
    n = n.lstrip('. ')
    if not n:
        return fallback
    if len(n) > 150:
        stem, dot, ext = n.rpartition('.')
        if dot and 0 < len(ext) <= 12:
            n = stem[:150 - len(ext) - 1] + '.' + ext
        else:
            n = n[:150]
    return n


# ---------------------------------------------------------------------------
# html -> text
# ---------------------------------------------------------------------------

class _Text(HTMLParser):
    _BLOCK = {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'ul', 'ol', 'blockquote', 'hr', 'pre'}
    _SKIP = {'script', 'style', 'head', 'title'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag == 'br':
            self.out.append('\n')
        elif tag in self._BLOCK:
            self._nl()

    def _nl(self):
        if self.out and not self.out[-1].endswith('\n'):
            self.out.append('\n')

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self._nl()

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(h: str) -> str:
    try:
        p = _Text()
        p.feed(h)
        p.close()
        t = ''.join(p.out)
    except Exception:
        t = re.sub(r'<[^>]+>', ' ', h)
        t = html_lib.unescape(t)
    t = t.replace('\xa0', ' ')
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r' ?\n ?', '\n', t)
    t = re.sub(r'\n{3,}', '\n\n', t)
    return t.strip()


# ---------------------------------------------------------------------------
# MIME walking
# ---------------------------------------------------------------------------

def _walk(root):
    """Yield (part_index, part). DFS, stable for a given message. Does not
    descend into message/rfc822 (an attached e-mail is one attachment)."""
    counter = [0]

    def rec(part, depth):
        if counter[0] >= MAX_PARTS or depth > MAX_DEPTH:
            return
        counter[0] += 1
        yield counter[0], part
        try:
            ctype = part.get_content_type()
            kids = part.get_payload() if part.is_multipart() else None
        except Exception:
            return
        if kids and ctype != 'message/rfc822' and ctype != 'message/global' and isinstance(kids, list):
            for sub in kids:
                yield from rec(sub, depth + 1)

    yield from rec(root, 0)


def _part_payload(part) -> bytes:
    try:
        if part.get_content_type() in ('message/rfc822', 'message/global'):
            inner = part.get_payload()
            if isinstance(inner, list) and inner:
                return inner[0].as_bytes()
        data = part.get_payload(decode=True)
        if data is not None:
            return data
        pl = part.get_payload()
        if isinstance(pl, str):
            return pl.encode('utf-8', 'surrogateescape')
    except Exception:
        pass
    return b''


def _part_text(part) -> str:
    return clean_str(_bytes_to_str(_part_payload(part), part.get_content_charset()))


def _disposition(part) -> str | None:
    v = _hdr(part, 'Content-Disposition')
    if not v:
        return None
    d = v.split(';', 1)[0].strip().lower()
    return d or None


def _filename(part) -> str | None:
    try:
        fn = part.get_filename()
    except Exception:
        fn = None
    if fn is None:
        return None
    if not isinstance(fn, str):
        fn = _raw_to_str(fn)
    fn = decode_words(fn)
    return fn or None


def _fallback_name(index: int, ctype: str, part) -> str:
    if ctype in ('message/rfc822', 'message/global'):
        try:
            inner = part.get_payload()
            subj = decode_words(_hdr(inner[0], 'Subject') or '') if isinstance(inner, list) and inner else ''
        except Exception:
            subj = ''
        return sanitize_filename(subj, 'message') + '.eml'
    ext = mimetypes.guess_extension(ctype) or ''
    if ctype == 'text/calendar':
        ext = '.ics'
    return f'attachment-{index}{ext}'


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------

def _delivery_status_codes(root) -> tuple[list[str], list[str]]:
    statuses, actions = [], []
    for _, part in _walk(root):
        if part.get_content_type() not in ('message/delivery-status', 'message/global-delivery-status'):
            continue
        try:
            payload = part.get_payload()
        except Exception:
            continue
        blocks = payload if isinstance(payload, list) else [payload]
        for b in blocks:
            if isinstance(b, str):
                statuses += re.findall(r'(?im)^status:\s*(\d\.\d{1,3}\.\d{1,3})', b)
                actions += re.findall(r'(?im)^action:\s*([a-z-]+)', b)
            else:
                s = _hdr(b, 'Status')
                a = _hdr(b, 'Action')
                if s:
                    statuses.append(s.strip())
                if a:
                    actions.append(a.strip().lower())
    return statuses, actions


def classify(root, headers: dict, from_email: str | None, subject: str, text: str) -> str:
    """message | auto_reply | bounce_hard | bounce_soft"""
    local = (from_email or '').split('@')[0]
    rp = headers.get('return-path')
    null_return = rp is not None and rp.strip() in ('<>', '')
    try:
        ctype = root.get_content_type()
        rtype = (root.get_param('report-type') or '').lower() if ctype == 'multipart/report' else ''
    except Exception:
        ctype, rtype = '', ''

    if ctype == 'multipart/report' and rtype == 'delivery-status':
        statuses, actions = _delivery_status_codes(root)
        for s in statuses:
            if s.startswith('5'):
                return 'bounce_hard'
        if any(a == 'failed' for a in actions) and not any(s.startswith(('4', '2')) for s in statuses):
            return 'bounce_hard'
        return 'bounce_soft'

    sender_is_daemon = local in ('mailer-daemon', 'postmaster', 'mail-daemon')
    if sender_is_daemon or (null_return and _BOUNCE_SUBJECT.search(subject or '')):
        blob = f'{subject}\n{text[:4000]}'
        if re.search(r'\b5\.\d{1,3}\.\d{1,3}\b', blob):
            return 'bounce_hard'
        if re.search(r'\b4\.\d{1,3}\.\d{1,3}\b', blob) or _BOUNCE_DELAY.search(subject or ''):
            return 'bounce_soft'
        if _BOUNCE_SUBJECT.search(subject or ''):
            return 'bounce_hard'
        return 'bounce_soft'

    auto = (headers.get('auto-submitted') or '').strip().lower()
    prec = (headers.get('precedence') or '').strip().lower()
    if (auto and auto != 'no') or prec in ('bulk', 'junk', 'auto_reply') \
            or _hdr(root, 'X-Autoreply') is not None or _hdr(root, 'X-Autorespond') is not None \
            or _AUTO_SUBJECT.search(subject or ''):
        return 'auto_reply'
    return 'message'


_ADDR_RE = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')
_DAEMON_LOCALS = ('mailer-daemon', 'postmaster', 'mail-daemon', 'no-reply', 'noreply')


def _first_addr(value: str | None) -> str | None:
    m = _ADDR_RE.search(value or '')
    return m.group(0).lower() if m else None


def bounce_info(root, text: str, own_email: str | None = None) -> dict:
    """For a bounce (kind bounce_*): which message failed and for whom. Sequences match a bounce by the original
    Message-ID (exact) or by the failed recipient. Returns only what was found:
      {'original_message_id': '<...>' (with brackets, as it was sent), 'recipient': 'x@y', 'status': '5.1.1'}"""
    recipient = status = original = None
    for _, part in _walk(root):
        try:
            ctype = part.get_content_type()
        except Exception:
            continue
        if ctype in ('message/delivery-status', 'message/global-delivery-status'):
            try:
                payload = part.get_payload()
            except Exception:
                continue
            for b in (payload if isinstance(payload, list) else [payload]):
                if isinstance(b, str):
                    m = re.search(r'(?im)^(?:final|original)-recipient:\s*(?:rfc822;)?\s*(.+)$', b)
                    recipient = recipient or _first_addr(m.group(1) if m else None)
                    m = re.search(r'(?im)^status:\s*(\d\.\d{1,3}\.\d{1,3})', b)
                    status = status or (m.group(1) if m else None)
                else:
                    recipient = recipient or _first_addr(_hdr(b, 'Final-Recipient') or _hdr(b, 'Original-Recipient'))
                    st = _hdr(b, 'Status')
                    status = status or (st.strip() if st else None)
        elif ctype in ('message/rfc822', 'message/global'):
            try:
                inner = part.get_payload()
                mid = _hdr(inner[0], 'Message-ID') if isinstance(inner, list) and inner else None
            except Exception:
                mid = None
            original = original or (mid.strip() if mid else None)
        elif ctype == 'text/rfc822-headers':
            try:
                payload = part.get_payload()
                blob = payload if isinstance(payload, str) else ''
            except Exception:
                blob = ''
            m = re.search(r'(?im)^message-id:\s*(<[^>\s]+>)', blob)
            original = original or (m.group(1) if m else None)

    if original is None:
        m = re.search(r'(?im)^message-id:\s*(<[^>\s]+>)', text or '')
        original = m.group(1) if m else None
    if recipient is None:
        own = (own_email or '').lower()
        for a in _ADDR_RE.findall(text or ''):
            a = a.lower()
            if a == own or a.split('@')[0] in _DAEMON_LOCALS:
                continue
            recipient = a
            break
    if status is None:
        m = re.search(r'\b([45]\.\d{1,3}\.\d{1,3})\b', text or '')
        status = m.group(1) if m else None
    out = {}
    if original:
        out['original_message_id'] = original if original.startswith('<') else f'<{original}>'
    if recipient:
        out['recipient'] = recipient
    if status:
        out['status'] = status
    return out


# ---------------------------------------------------------------------------
# main entry
# ---------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_date(v: str | None, fallback: str | None) -> str | None:
    if v:
        try:
            dt = parsedate_to_datetime(re.sub(r'\s+', ' ', v).strip())
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                if datetime(1990, 1, 1, tzinfo=timezone.utc) <= dt <= now + timedelta(days=2):
                    return _iso(dt)
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
    return fallback


def parse_message(raw: bytes, *, uid: int | None = None, flags=(), internal_date: str | None = None,
                  size: int | None = None, too_large: bool = False,
                  max_html: int = 1_500_000, max_text: int = 2_000_000):
    """-> (message_json, {part_index: attachment_bytes}). Never raises."""
    raw = raw or b''
    try:
        return _parse(raw, uid, flags, internal_date, size, too_large, max_html, max_text)
    except Exception as e:  # last resort: keep the message findable
        digest = hashlib.sha1(raw[:4096]).hexdigest()
        msg = {
            'uid': uid, 'rfc_message_id': f'noid-{digest}@imx.local', 'in_reply_to': None, 'references': [],
            'from_email': None, 'from_name': None, 'to': [], 'cc': [], 'bcc': [], 'reply_to': None,
            'subject': '(unreadable message)', 'snippet': '', 'body_text': f'This message could not be read ({type(e).__name__}).',
            'body_html': None, 'headers': {}, 'date': internal_date, 'internal_date': internal_date,
            'seen': _flag(flags, '\\seen'), 'flagged': _flag(flags, '\\flagged'),
            'size': size if size is not None else len(raw), 'has_attachments': False, 'kind': 'message', 'attachments': [],
        }
        return msg, {}


def _flag(flags, name: str) -> bool:
    return any(str(f).lower() == name for f in (flags or ()))


def _parse(raw, uid, flags, internal_date, size, too_large, max_html, max_text):
    root = message_from_bytes(raw)

    subject = decode_words(_hdr(root, 'Subject') or '')
    from_pairs = _addresses(root, 'From')
    from_email = from_pairs[0][1] if from_pairs else None
    from_name = (from_pairs[0][0] or None) if from_pairs else None
    to = _dedupe(a for _, a in _addresses(root, 'To'))
    cc = _dedupe(a for _, a in _addresses(root, 'Cc'))
    bcc = _dedupe(a for _, a in _addresses(root, 'Bcc'))
    rt = _addresses(root, 'Reply-To')
    reply_to = rt[0][1] if rt else None

    date = _parse_date(_hdr(root, 'Date'), internal_date)
    if date is None:
        date = _iso(datetime.now(timezone.utc))
    total = size if size is not None else len(raw)

    msg_id = normalize_message_id(_hdr(root, 'Message-ID'))
    if not msg_id:
        key = '|'.join([from_email or '', date or '', subject, str(total)])
        msg_id = 'noid-' + hashlib.sha1(key.encode('utf-8', 'replace')).hexdigest() + '@imx.local'
    irt_ids = _id_list(_hdr(root, 'In-Reply-To'))
    refs = _id_list(' '.join(_raw_headers(root, 'References')))

    headers = {}
    for name in KEPT_HEADERS:
        v = _hdr(root, name)
        if v is not None:
            headers[name] = decode_words(v)[:300]

    texts, htmls, attachments, blobs = [], [], [], {}
    if not too_large:
        for idx, part in _walk(root):
            try:
                ctype = part.get_content_type()
            except Exception:
                continue
            if ctype.startswith('multipart/'):
                continue
            disp = _disposition(part)
            filename = _filename(part)
            cid = normalize_message_id(_hdr(part, 'Content-ID'))
            if ctype in _REPORT_PART_TYPES and not filename:
                continue
            is_body = ctype in ('text/plain', 'text/html') and disp != 'attachment' and not filename
            if is_body:
                t = _part_text(part)
                if ctype == 'text/html':
                    htmls.append(t)
                else:
                    texts.append(t)
                continue
            data = _part_payload(part)
            if not data and not filename:
                continue
            name = sanitize_filename(filename, _fallback_name(idx, ctype, part))
            attachments.append({
                'part_index': idx,
                'filename': name,
                'mime_type': ctype,
                'size': len(data),
                'is_inline': bool(disp == 'inline' or (cid and disp != 'attachment')),
                'content_id': cid,
            })
            blobs[idx] = data

    body_text = '\n\n'.join(t for t in texts if t.strip()).strip() or None
    body_html = '\n'.join(h for h in htmls if h.strip()).strip() or None
    if body_text is None and body_html:
        body_text = html_to_text(body_html) or None
    if too_large:
        body_text = f'This message is too large to store ({total} bytes). Only its headers were saved.'
        body_html = None
    if body_text and len(body_text) > max_text:
        body_text = body_text[:max_text]
    if body_html and len(body_html) > max_html:
        # a cut-off HTML document would render badly; the text version is kept
        body_html = None
    snippet = re.sub(r'\s+', ' ', body_text or '').strip()[:200]

    kind = classify(root, headers, from_email, subject, body_text or '')

    msg = {
        'uid': uid,
        'rfc_message_id': msg_id,
        'in_reply_to': irt_ids[0] if irt_ids else None,
        'references': refs,
        'from_email': from_email,
        'from_name': from_name,
        'to': to, 'cc': cc, 'bcc': bcc,
        'reply_to': reply_to,
        'subject': subject or None,
        'snippet': snippet,
        'body_text': body_text,
        'body_html': body_html,
        'headers': headers,
        'date': date,
        'internal_date': internal_date or date,
        'seen': _flag(flags, '\\seen'),
        'flagged': _flag(flags, '\\flagged'),
        'size': total,
        'has_attachments': any(not a['is_inline'] for a in attachments),
        'kind': kind,
        'attachments': attachments,
    }
    if kind in ('bounce_hard', 'bounce_soft'):
        info = bounce_info(root, body_text or '', to[0] if to else None)  # a bounce is addressed to the mailbox owner
        if info:
            msg['bounce'] = info
    return _clean_obj(msg), blobs
