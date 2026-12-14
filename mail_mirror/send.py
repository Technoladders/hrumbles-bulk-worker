"""
mail_mirror/send.py - send a message from a connected mailbox over its own SMTP
server (POST /api/mail-mirror/send).

Order of events (the same safety rules as the edge function's sendSmtp):

  1. validate; build the RFC822 message (Message-ID <uuid@sender-domain>,
     In-Reply-To / References from the parent message)
  2. imx_svc_begin_send  - records the message BEFORE SMTP, idempotent by requestId
  3. attachment bytes -> storage, raw .eml -> storage (used for the Sent copy)
  4. SMTP
       failure before the DATA command   -> 'failed'        (nothing was sent)
       the DATA command is refused (!354) -> 'failed'
       any failure after DATA started /
       unclear drop / non-250 final reply -> 'indeterminate' (NEVER retried)
       250 after the message text         -> 'sent'
  5. imx_svc_finish_send
"""

import copy
import hashlib
import logging
import mimetypes
import re
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from email import policy as email_policy
from email.headerregistry import Address
from email.utils import formatdate

from . import attachments as att
from . import settings
from .mime_parse import html_to_text, sanitize_filename
from .rpc import err_text, rpc
from .validate import ValidationError, clean_email

logger = logging.getLogger(__name__)

SMTP_POLICY = email_policy.SMTP.clone(cte_type='7bit')


class SendError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


# ---------------------------------------------------------------------------
# SMTP plumbing
# ---------------------------------------------------------------------------

class SmtpSession:
    """The few SMTP verbs the sender needs, so tests can fake them and the
    failure-before/after-DATA boundary is explicit."""

    def __init__(self, smtp: smtplib.SMTP):
        self.smtp = smtp

    def login(self, user: str, password: str) -> None:
        self.smtp.login(user, password)

    def mail(self, addr: str) -> int:
        return self.smtp.mail(addr)[0]

    def rcpt(self, addr: str) -> int:
        return self.smtp.rcpt(addr)[0]

    def data_start(self) -> tuple[int, bytes]:
        self.smtp.putcmd('DATA')
        return self.smtp.getreply()

    def data_body(self, raw: bytes) -> tuple[int, bytes]:
        self.smtp.send(dot_stuff(raw))
        return self.smtp.getreply()

    def quit(self) -> None:
        try:
            self.smtp.quit()
        except Exception:
            try:
                self.smtp.close()
            except Exception:
                pass


def dot_stuff(raw: bytes) -> bytes:
    raw = re.sub(rb'\r\n|\r|\n', b'\r\n', raw)
    raw = re.sub(rb'(?m)^\.', b'..', raw)
    if not raw.endswith(b'\r\n'):
        raw += b'\r\n'
    return raw + b'.\r\n'


def default_smtp_factory(host: str, port: int, secure: bool, timeout: float, pin_ip: str | None = None,
                         ehlo_name: str | None = None) -> SmtpSession:
    """Connected, EHLO'd (and TLS-secured) session. Certificates are verified.
    The connection goes to `pin_ip` (already checked to be public) while TLS
    still validates the real host name."""
    ctx = ssl.create_default_context()
    name = ehlo_name or settings.EHLO_NAME

    class _Plain(smtplib.SMTP):
        def _get_socket(self, h, p, t):
            return super()._get_socket(pin_ip or h, p, t)

    class _Ssl(smtplib.SMTP_SSL):
        def _get_socket(self, h, p, t):
            return super()._get_socket(pin_ip or h, p, t)

    if secure:
        smtp = _Ssl(host, port, local_hostname=name, timeout=timeout, context=ctx)
        smtp.ehlo()
    else:
        smtp = _Plain(host, port, local_hostname=name, timeout=timeout)
        smtp.ehlo()
        if not smtp.has_extn('starttls'):
            smtp.close()
            raise smtplib.SMTPNotSupportedError('The server does not offer STARTTLS; refusing to send the password in clear text.')
        smtp.starttls(context=ctx)
        smtp.ehlo()
    return SmtpSession(smtp)


def friendly_smtp_error(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return 'The mail server rejected the username or password. ' + settings.AUTH_HINT
    if isinstance(e, ssl.SSLCertVerificationError):
        return 'The mail server certificate could not be verified.'
    if isinstance(e, (TimeoutError,)):
        return 'The mail server did not answer in time.'
    if isinstance(e, smtplib.SMTPServerDisconnected):
        return 'The mail server closed the connection.'
    if isinstance(e, (smtplib.SMTPException, OSError)):
        return f'Could not talk to the mail server: {str(e)[:160]}'
    return 'Could not send the message.'


def deliver(session_factory, *, host, port, secure, username, password, sender, recipients, raw,
            timeout=None, pin_ip=None) -> tuple[str, str | None]:
    """-> ('sent' | 'failed' | 'indeterminate', error). Never raises."""
    timeout = timeout or settings.SMTP_TIMEOUT
    try:
        session = session_factory(host, port, secure, timeout, pin_ip)
    except Exception as e:
        return 'failed', friendly_smtp_error(e)

    try:
        # ---- before DATA: any problem means nothing was sent ----------------
        try:
            session.login(username, password)
            code = session.mail(sender)
            if code != 250:
                return 'failed', f'The mail server did not accept the sender address ({code}).'
            refused = [r for r in recipients if session.rcpt(r) not in (250, 251)]
            if refused:
                return 'failed', 'The mail server rejected these recipients: ' + ', '.join(refused[:5])
            code, _ = session.data_start()
            if code != 354:
                return 'failed', f'The mail server refused to accept the message ({code}).'
        except Exception as e:
            return 'failed', friendly_smtp_error(e)

        # ---- DATA started: from here on we can no longer prove "not sent" ---
        try:
            code, resp = session.data_body(raw)
        except Exception as e:
            return 'indeterminate', 'The connection dropped while the message was being sent; it may or may not have been delivered. ' + friendly_smtp_error(e)
        if code == 250:
            return 'sent', None
        text = resp.decode('utf-8', 'replace')[:120] if isinstance(resp, bytes) else str(resp)[:120]
        return 'indeterminate', f'The mail server answered {code} after receiving the message ({text}).'
    finally:
        session.quit()


def test_smtp(session_factory, *, host, port, secure, username, password, timeout, pin_ip=None) -> tuple[bool, str | None]:
    """EHLO + login + QUIT. No mail is sent."""
    try:
        session = session_factory(host, port, secure, timeout, pin_ip)
    except Exception as e:
        return False, friendly_smtp_error(e)
    try:
        session.login(username, password)
        return True, None
    except Exception as e:
        return False, friendly_smtp_error(e)
    finally:
        session.quit()


# ---------------------------------------------------------------------------
# building the message
# ---------------------------------------------------------------------------

def _addr_list(v, label: str) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise SendError(f'"{label}" must be a list of e-mail addresses.')
    out = []
    for a in v:
        try:
            out.append(clean_email(a))
        except ValidationError:
            raise SendError(f'"{a}" is not a valid e-mail address.' if isinstance(a, str) and len(a) < 100 else 'Invalid e-mail address.')
    return out


def validate_payload(payload: dict, files: list) -> dict:
    if not isinstance(payload, dict):
        raise SendError('Invalid request.')
    request_id = payload.get('requestId')
    if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100 or not re.fullmatch(r'[A-Za-z0-9._:-]+', request_id):
        raise SendError('requestId is required (8-100 characters: letters, digits, . _ : -).')
    to, cc, bcc = (_addr_list(payload.get(k), k) for k in ('to', 'cc', 'bcc'))
    seen = set()
    for lst in (to, cc, bcc):
        lst[:] = [a for a in lst if not (a in seen or seen.add(a))]
    if not to:
        raise SendError('Add at least one recipient.')
    if len(to) + len(cc) + len(bcc) > settings.MAX_RECIPIENTS:
        raise SendError(f'A message can have at most {settings.MAX_RECIPIENTS} recipients.')
    subject = payload.get('subject') or ''
    if not isinstance(subject, str) or len(subject) > 900 or re.search(r'[\r\n\x00]', subject):
        raise SendError('The subject is too long or contains line breaks.')
    html = payload.get('bodyHtml')
    text = payload.get('bodyText')
    for v in (html, text):
        if v is not None and (not isinstance(v, str) or len(v) > settings.MAX_SEND_BODY_CHARS):
            raise SendError('The message body is too large.')
    if not (html or '').strip() and not (text or '').strip():
        raise SendError('The message is empty.')
    if not (text or '').strip():
        text = html_to_text(html)
    total = sum(len(f[2]) for f in files)
    if total > settings.MAX_SEND_ATTACHMENT_BYTES:
        raise SendError(f'Attachments are limited to {settings.MAX_SEND_ATTACHMENT_BYTES // (1024 * 1024)} MB in total.', 413)
    reply_to = payload.get('replyToMessageId')
    if reply_to is not None:
        from .validate import clean_uuid
        try:
            reply_to = clean_uuid(reply_to)
        except ValidationError:
            raise SendError('Invalid replyToMessageId.')
    return {'request_id': request_id, 'to': to, 'cc': cc, 'bcc': bcc, 'subject': subject,
            'html': (html or None) if (html or '').strip() else None, 'text': text, 'reply_to': reply_to}


def _lookup_parent(sb, mailbox_id: str, parent_id: str) -> dict:
    rows = sb.table('imx_messages').select('rfc_message_id,references_ids').eq('id', parent_id) \
        .eq('mailbox_id', mailbox_id).limit(1).execute().data or []
    if not rows:
        raise SendError('The message you are replying to was not found in this mailbox.', 404)
    return rows[0]


def build_message(mailbox: dict, v: dict, files: list, parent: dict | None):
    """-> (EmailMessage to send, raw bytes to send, raw bytes for the Sent copy, info)"""
    email_addr = mailbox['email']
    domain = email_addr.split('@', 1)[1]
    msg_id = f'{uuid.uuid4().hex}@{domain}'

    refs: list[str] = []
    in_reply_to = None
    if parent:
        in_reply_to = parent['rfc_message_id']
        refs = list(parent.get('references_ids') or [])
        if in_reply_to not in refs:
            refs.append(in_reply_to)
        refs = refs[-20:]

    msg = EmailMessage(policy=SMTP_POLICY)
    msg['Message-ID'] = f'<{msg_id}>'
    msg['Date'] = formatdate(usegmt=True)
    name = (mailbox.get('display_name') or '').strip()
    msg['From'] = Address(display_name=name, addr_spec=email_addr) if name else email_addr
    msg['To'] = ', '.join(v['to'])
    if v['cc']:
        msg['Cc'] = ', '.join(v['cc'])
    msg['Subject'] = v['subject']
    if in_reply_to:
        msg['In-Reply-To'] = f'<{in_reply_to}>'
        msg['References'] = ' '.join(f'<{r}>' for r in refs)
    msg.set_content(v['text'])
    if v['html']:
        msg.add_alternative(v['html'], subtype='html')
    for fname, ctype, data in files:
        maintype, _, subtype = (ctype or 'application/octet-stream').partition('/')
        if not maintype or not subtype or not re.fullmatch(r'[\w.+-]+', maintype + subtype):
            maintype, subtype = 'application', 'octet-stream'
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)

    raw = msg.as_bytes()
    copy_msg = copy.deepcopy(msg)
    if v['bcc']:
        copy_msg['Bcc'] = ', '.join(v['bcc'])  # the sender's own Sent copy lists Bcc, the sent message does not
    return raw, copy_msg.as_bytes(), {'message_id': msg_id, 'in_reply_to': in_reply_to, 'references': refs}


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def send_message(deps, mailbox: dict, employee_id: str, payload: dict, files: list) -> dict:
    """files: [(filename, content_type, bytes)]. Returns
    {message_id, thread_id, send_status, error}. Raises SendError for
    problems that happen before anything is recorded."""
    sb, cfg = deps.sb, deps.cfg
    v = validate_payload(payload, files)
    files = [(sanitize_filename(n, 'attachment'), ct or mimetypes.guess_type(n or '')[0] or 'application/octet-stream', d)
             for n, ct, d in files]

    parent = _lookup_parent(sb, mailbox['id'], v['reply_to']) if v['reply_to'] else None
    raw, raw_copy, info = build_message(mailbox, v, files, parent)

    begin_msg = {
        'rfc_message_id': info['message_id'],
        'in_reply_to': info['in_reply_to'],
        'references': info['references'],
        'to': v['to'], 'cc': v['cc'], 'bcc': v['bcc'],
        'subject': v['subject'] or None,
        'snippet': re.sub(r'\s+', ' ', v['text']).strip()[:200],
        'body_text': v['text'], 'body_html': v['html'],
        'source': 'reply' if parent else 'compose',
        'attachments': [{'part_index': i + 1, 'filename': n, 'mime_type': ct, 'size': len(d), 'is_inline': False, 'content_id': None}
                        for i, (n, ct, d) in enumerate(files)],
    }
    try:
        begun = rpc(sb, 'imx_svc_begin_send', {
            'p_mailbox': mailbox['id'], 'p_employee': employee_id, 'p_request_id': v['request_id'], 'p_msg': begin_msg})
    except Exception as e:
        text = err_text(e)
        if 'imx_send_closed' in text:
            raise SendError('Sending from connected mailboxes is not enabled yet.', 403)
        if 'imx_not_owner' in text:
            raise SendError('Only the mailbox owner can send from it.', 403)
        if 'imx_mailbox_not_connected' in text:
            raise SendError('This mailbox is not connected. Reconnect it first.', 409)
        if 'imx_mailbox_not_found' in text:
            raise SendError('Mailbox not found.', 404)
        raise

    if begun.get('existing'):
        # same requestId again: never send twice
        rows = sb.table('imx_messages').select('thread_id,error').eq('id', begun['message_id']).limit(1).execute().data or [{}]
        return {'message_id': begun['message_id'], 'thread_id': rows[0].get('thread_id'),
                'send_status': begun.get('send_status'), 'error': rows[0].get('error'), 'existing': True}

    message_id = begun['message_id']
    org_id, mailbox_id = mailbox['organization_id'], mailbox['id']

    # attachment bytes + raw copy (best effort: a storage problem must not block the send)
    by_index = {i + 1: f for i, f in enumerate(files)}
    for a in begun.get('attachments') or []:
        fname, ctype, data = by_index.get(a['part_index'], (None, None, None))
        if data is None:
            continue
        try:
            path = att.attachment_path(org_id, mailbox_id, message_id, a['id'], fname)
            att.upload_bytes(sb, path, data, ctype)
            rpc(sb, 'imx_svc_mark_attachment', {'p_id': a['id'], 'p_state': 'stored', 'p_storage_path': path,
                                                'p_sha256': hashlib.sha256(data).hexdigest()})
        except Exception as e:
            logger.warning('[mail_mirror] stored copy of an outgoing attachment failed: %s', err_text(e)[:150])
            try:
                rpc(sb, 'imx_svc_mark_attachment', {'p_id': a['id'], 'p_state': 'failed', 'p_error': err_text(e)[:250]})
            except Exception:
                pass
    try:
        att.upload_bytes(sb, att.raw_path(org_id, mailbox_id, message_id), raw_copy, 'message/rfc822')
    except Exception as e:
        logger.warning('[mail_mirror] raw copy of an outgoing message failed: %s', err_text(e)[:150])

    if (mailbox.get('provider') or 'imap') != 'imap':
        # Gmail / Outlook account: send through its API (imx_09); the provider keeps the Sent copy itself
        from .oauth_sync import deliver_oauth
        status, error = deliver_oauth(deps, mailbox, raw_copy, message_id, info['message_id'])
        rpc(sb, 'imx_svc_finish_send', {'p_request_id': v['request_id'], 'p_status': status, 'p_error': error})
        return {'message_id': message_id, 'thread_id': begun.get('thread_id'), 'send_status': status, 'error': error, 'existing': False}

    # SMTP
    try:
        password = deps.decrypt(mailbox['password_enc'])
    except Exception:
        password = None
        status, error = 'failed', 'The saved mailbox credentials could not be used. Reconnect the mailbox.'
    try:
        pin = deps.resolve(mailbox['smtp_host']) if password is not None else None
    except Exception:
        password = None
        status, error = 'failed', 'The SMTP server address is not allowed.'
    if password is not None:
        status, error = deliver(
            deps.smtp_factory, host=mailbox['smtp_host'], port=int(mailbox['smtp_port']), secure=bool(mailbox['smtp_secure']),
            username=mailbox.get('username') or mailbox['email'], password=password, sender=mailbox['email'],
            recipients=v['to'] + v['cc'] + v['bcc'], raw=raw, timeout=cfg.SMTP_TIMEOUT, pin_ip=pin)
        del password

    rpc(sb, 'imx_svc_finish_send', {'p_request_id': v['request_id'], 'p_status': status, 'p_error': error})
    return {'message_id': message_id, 'thread_id': begun.get('thread_id'), 'send_status': status, 'error': error, 'existing': False}
