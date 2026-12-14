"""
mail_mirror/routes.py - /api/mail-mirror blueprint (bearer = Supabase user JWT).

All responses are {success: boolean, error?: string, ...}. The caller must be
an active employee of an organization where imx_svc_employee_access().ok is
true. Passwords are validated, tested, encrypted and forgotten: they are never
logged, stored in plaintext or echoed back.

CORS: the app's existing CORS(app, resources={'/api/*': ...}) covers these paths.
"""

import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import quote as url_quote

from flask import Blueprint, Response, g, jsonify, request, stream_with_context

from . import attachments as att
from . import settings
from .auth import require_mirror_user
from .crypto_utils import encrypt
from .imap_client import ImapAuthError, ImapError
from .rpc import err_text, get_supabase, rpc
from .send import SendError, send_message, test_smtp
from .sync import Deps
from .validate import HostNotAllowed, ValidationError, clean_connection, clean_uuid, resolve_public

logger = logging.getLogger(__name__)
bp = Blueprint('mail_mirror', __name__, url_prefix='/api/mail-mirror')

_deps_obj: Deps | None = None
_deps_lock = threading.Lock()
_attempts: dict[str, deque] = defaultdict(deque)
_attempts_lock = threading.Lock()


def get_deps() -> Deps:
    global _deps_obj
    with _deps_lock:
        if _deps_obj is None:
            _deps_obj = Deps(get_supabase())
        return _deps_obj


def _bad(status: int, error: str, **extra):
    return jsonify({'success': False, 'error': error, **extra}), status


def _server_error(e: Exception, what: str):
    logger.error('[mail_mirror] %s failed: %s', what, err_text(e)[:300])
    return _bad(500, 'Something went wrong. Please try again.')


def _rate_limited(user_id: str) -> bool:
    """True when this user has used up their test/connect attempts."""
    now = time.time()
    with _attempts_lock:
        q = _attempts[user_id]
        while q and q[0] <= now - settings.RATE_LIMIT_WINDOW_SECONDS:
            q.popleft()
        if len(q) >= settings.RATE_LIMIT_ATTEMPTS:
            return True
        q.append(now)
        return False


def reset_rate_limits() -> None:
    with _attempts_lock:
        _attempts.clear()


def _json_body() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# connection test (IMAP login + LIST, SMTP login)
# ---------------------------------------------------------------------------

def run_connection_test(deps: Deps, c: dict) -> dict:
    """-> {'imap': {ok, error?, capabilities, folders[{name, role}]}, 'smtp': {ok, error?}, '_raw_folders': [...]}"""
    cfg = deps.cfg
    imap = {'ok': False, 'capabilities': {}, 'folders': []}
    raw_folders = []
    client = None
    try:
        pin = deps.resolve(c['imap_host'])
        client = deps.imap_factory(c['imap_host'], c['imap_port'], c['imap_secure'], cfg.TEST_TIMEOUT, pin)
        client.connect()
        client.login(c['username'], c['password'])
        folders = client.list_folders()
        raw_folders = [{'name': f['name'], 'role': f['role']} for f in folders]
        imap.update(ok=True, capabilities=client.capabilities(),
                    folders=[{'name': f.get('display') or f['name'], 'role': f['role']} for f in folders])
    except ImapAuthError:
        imap['error'] = 'The mail server rejected the username or password. ' + cfg.AUTH_HINT
    except HostNotAllowed as e:
        imap['error'] = str(e)
    except ImapError as e:
        imap['error'] = str(e)[:300]
    except Exception as e:
        logger.warning('[mail_mirror] imap test failed: %s', type(e).__name__)
        imap['error'] = 'Could not reach the mail server.'
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    smtp = {'ok': False}
    try:
        pin = deps.resolve(c['smtp_host'])
        ok, error = test_smtp(deps.smtp_factory, host=c['smtp_host'], port=c['smtp_port'], secure=c['smtp_secure'],
                              username=c['username'], password=c['password'], timeout=cfg.TEST_TIMEOUT, pin_ip=pin)
        smtp['ok'] = ok
        if error:
            smtp['error'] = error
    except HostNotAllowed as e:
        smtp['error'] = str(e)
    except Exception:
        smtp['error'] = 'Could not reach the outgoing mail server.'
    return {'imap': imap, 'smtp': smtp, '_raw_folders': raw_folders}


def _public(result: dict) -> dict:
    return {'imap': result['imap'], 'smtp': result['smtp']}


@bp.post('/mailboxes/test')
@require_mirror_user
def test_mailbox():
    if _rate_limited(g.mirror_user['id']):
        return _bad(429, 'Too many connection attempts. Wait a few minutes and try again.')
    try:
        c = clean_connection(_json_body(), settings)
    except ValidationError as e:
        return _bad(400, str(e))
    result = run_connection_test(get_deps(), c)
    del c
    ok = result['imap']['ok'] and result['smtp']['ok']
    return jsonify({'success': True, 'ok': ok, **_public(result)})


@bp.post('/mailboxes')
@require_mirror_user
def connect_mailbox():
    user = g.mirror_user
    if _rate_limited(user['id']):
        return _bad(429, 'Too many connection attempts. Wait a few minutes and try again.')
    try:
        c = clean_connection(_json_body(), settings)
    except ValidationError as e:
        return _bad(400, str(e))

    deps = get_deps()
    result = run_connection_test(deps, c)
    if not (result['imap']['ok'] and result['smtp']['ok']):
        first = result['imap'].get('error') or result['smtp'].get('error') or 'The connection test failed.'
        if not result['imap']['ok']:
            first = 'Incoming mail (IMAP): ' + first
        else:
            first = 'Outgoing mail (SMTP): ' + first
        return _bad(400, first, **_public(result))

    try:
        enc = encrypt(c['password'], settings.ENCRYPTION_KEY_HEX)
    except ValueError:
        logger.error('[mail_mirror] MAILMIRROR_ENCRYPTION_KEY is missing or invalid')
        return _bad(503, 'Mailbox connection is not configured on the server yet.')
    try:
        res = rpc(deps.sb, 'imx_svc_upsert_mailbox', {
            'p_employee': user['id'], 'p_email': c['email'], 'p_display_name': c['display_name'],
            'p_imap_host': c['imap_host'], 'p_imap_port': c['imap_port'], 'p_imap_secure': c['imap_secure'],
            'p_smtp_host': c['smtp_host'], 'p_smtp_port': c['smtp_port'], 'p_smtp_secure': c['smtp_secure'],
            'p_username': c['username'], 'p_password_enc': enc, 'p_capabilities': result['imap']['capabilities'],
        })
        rpc(deps.sb, 'imx_svc_upsert_folders', {'p_mailbox': res['mailbox_id'], 'p_folders': result['_raw_folders']})
    except Exception as e:
        text = err_text(e)
        if 'imx_mailbox_owned_by_another_user' in text:
            return _bad(409, 'This mailbox is already connected by another user in your organization.')
        if 'imx_not_enabled' in text or 'imx_no_employee' in text:
            return _bad(403, 'Mailbox mirror is not enabled for your organization.')
        return _server_error(e, 'connect mailbox')
    return jsonify({'success': True, 'mailboxId': res['mailbox_id'], 'created': bool(res.get('created'))})


# ---------------------------------------------------------------------------
# disconnect / resync
# ---------------------------------------------------------------------------

@bp.delete('/mailboxes/<mailbox_id>')
@require_mirror_user
def disconnect_mailbox(mailbox_id):
    try:
        mid = clean_uuid(mailbox_id)
    except ValidationError:
        return _bad(400, 'Invalid mailbox id.')
    delete_data = request.args.get('deleteData', 'false').strip().lower() in ('1', 'true', 'yes')
    sb = get_deps().sb
    org_id = g.mirror_user['organization_id']
    try:
        res = rpc(sb, 'imx_svc_disconnect', {'p_mailbox': mid, 'p_employee': g.mirror_user['id'], 'p_delete_data': delete_data})
    except Exception as e:
        text = err_text(e)
        if 'imx_not_owner' in text:
            return _bad(403, 'Only the mailbox owner can disconnect it.')
        if 'imx_mailbox_not_found' in text:
            return _bad(404, 'Mailbox not found.')
        return _server_error(e, 'disconnect mailbox')
    removed = 0
    if delete_data:
        removed = att.remove_paths(sb, (res or {}).get('paths') or [])
        removed += att.remove_mailbox_prefix(sb, org_id, mid)
    return jsonify({'success': True, 'deleted': bool(delete_data), 'removedFiles': removed})


@bp.post('/mailboxes/<mailbox_id>/resync')
@require_mirror_user
def resync_mailbox(mailbox_id):
    try:
        mid = clean_uuid(mailbox_id)
    except ValidationError:
        return _bad(400, 'Invalid mailbox id.')
    sb = get_deps().sb
    try:
        if not rpc(sb, 'imx_svc_authorize', {'p_employee': g.mirror_user['id'], 'p_mailbox': mid, 'p_need': 'owner'}):
            return _bad(403, 'Only the mailbox owner can do that.')
        from .worker import request_resync
        request_resync(mid)
        try:  # also lets other workers see it as due
            sb.table('imx_mailboxes').update({'last_poll_at': None}).eq('id', mid).execute()
        except Exception:
            pass
    except Exception as e:
        return _server_error(e, 'resync')
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------

@bp.post('/send')
@require_mirror_user
def send():
    if request.content_length and request.content_length > settings.MAX_REQUEST_BYTES:
        return _bad(413, 'The request is too large.')
    try:
        payload = json.loads(request.form.get('payload') or '')
        if not isinstance(payload, dict):
            raise ValueError
        mailbox_id = clean_uuid(payload.get('mailboxId'))
    except (ValueError, ValidationError):
        return _bad(400, 'Invalid request.')

    uploads = request.files.getlist('files')
    if len(uploads) > 25:
        return _bad(400, 'Too many attachments.')
    files = [(f.filename or 'attachment', f.mimetype, f.read()) for f in uploads]

    deps = get_deps()
    user = g.mirror_user
    try:
        if not rpc(deps.sb, 'imx_svc_authorize', {'p_employee': user['id'], 'p_mailbox': mailbox_id, 'p_need': 'owner'}):
            return _bad(403, 'Only the mailbox owner can send from it.')
        mailbox = rpc(deps.sb, 'imx_svc_get_mailbox', {'p_id': mailbox_id})
        if not mailbox or mailbox.get('status') != 'connected' or \
                ((mailbox.get('provider') or 'imap') == 'imap' and not mailbox.get('password_enc')):
            return _bad(409, 'This mailbox is not connected. Reconnect it first.')
        r = send_message(deps, mailbox, user['id'], payload, files)
    except SendError as e:
        return _bad(e.status, e.message)
    except Exception as e:
        return _server_error(e, 'send')
    finally:
        files = None

    body = {'success': r['send_status'] == 'sent', 'messageId': r['message_id'], 'threadId': r['thread_id'],
            'sendStatus': r['send_status']}
    if r['send_status'] != 'sent':
        body['error'] = r.get('error') or ('The message is still being sent.' if r['send_status'] == 'sending' else 'The message was not sent.')
    return jsonify(body)


# ---------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------

def _signed_url(sb, path: str, seconds: int) -> str | None:
    try:
        res = sb.storage.from_(settings.ATTACHMENT_BUCKET).create_signed_url(path, seconds)
    except Exception as e:
        logger.warning('[mail_mirror] signing failed: %s', err_text(e)[:150])
        return None
    url = (res or {}).get('signedURL') or (res or {}).get('signedUrl')
    if url and url.startswith('/'):
        url = f'{settings.SUPABASE_URL}/storage/v1{url}'
    return url


@bp.post('/attachments/sign')
@require_mirror_user
def sign_attachments():
    ids = _json_body().get('ids')
    if not isinstance(ids, list) or not ids or len(ids) > 200:
        return _bad(400, 'ids must be a list of 1-200 attachment ids.')
    try:
        ids = [clean_uuid(i) for i in ids]
    except ValidationError:
        return _bad(400, 'Invalid attachment id.')
    sb = get_deps().sb
    try:
        rows = rpc(sb, 'imx_svc_attachment_access', {'p_employee': g.mirror_user['id'], 'p_ids': ids}) or []
        items = []
        for r in rows:
            if r.get('state') != 'stored' or not r.get('storage_path'):
                continue
            url = _signed_url(sb, r['storage_path'], settings.SIGNED_URL_SECONDS)
            if url:
                items.append({'id': r['id'], 'url': url, 'filename': r.get('filename'), 'mimeType': r.get('mime_type'),
                              'contentId': r.get('content_id'), 'isInline': bool(r.get('is_inline'))})
    except Exception as e:
        return _server_error(e, 'sign attachments')
    return jsonify({'success': True, 'items': items})


def _open_stream(sb, path: str):
    """-> (chunk iterator, content length or None) for a stored file."""
    import requests
    url = _signed_url(sb, path, 120)
    if not url:
        raise FileNotFoundError(path)
    up = requests.get(url, stream=True, timeout=(10, 60))
    if up.status_code != 200:
        up.close()
        raise FileNotFoundError(path)
    return up.iter_content(64 * 1024), up.headers.get('Content-Length')


def _content_disposition(filename: str) -> str:
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]+', '_', filename or 'attachment')[:120] or 'attachment'
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{url_quote(filename or "attachment", safe="")}'


@bp.get('/attachments/<attachment_id>/download')
@require_mirror_user
def download_attachment(attachment_id):
    try:
        aid = clean_uuid(attachment_id)
    except ValidationError:
        return _bad(400, 'Invalid attachment id.')
    sb = get_deps().sb
    try:
        rows = rpc(sb, 'imx_svc_attachment_access', {'p_employee': g.mirror_user['id'], 'p_ids': [aid]}) or []
        if not rows:
            return _bad(404, 'Attachment not found.')
        r = rows[0]
        if r.get('state') != 'stored' or not r.get('storage_path'):
            return _bad(404, 'This attachment was not saved.')
        chunks, length = _open_stream(sb, r['storage_path'])
    except FileNotFoundError:
        return _bad(404, 'The attachment file is not available.')
    except Exception as e:
        return _server_error(e, 'download attachment')
    mime = r.get('mime_type') or ''
    if not re.fullmatch(r'[\w.+-]+/[\w.+-]+', mime):
        mime = 'application/octet-stream'
    headers = {
        'Content-Disposition': _content_disposition(r.get('filename') or 'attachment'),
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'private, no-store',
    }
    if length:
        headers['Content-Length'] = str(length)
    return Response(stream_with_context(chunks), mimetype=mime, headers=headers)
