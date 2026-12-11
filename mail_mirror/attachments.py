"""
mail_mirror/attachments.py - attachment bytes -> private storage bucket
'imx-attachments', and the matching imx_svc_mark_attachment calls.

Path convention (README): {organization_id}/{mailbox_id}/{message_id}/{attachment_id}-{safe_filename}
Raw copy of an app send:  {organization_id}/{mailbox_id}/{message_id}/raw.eml
"""

import hashlib
import logging
import mimetypes
import re
import unicodedata

from . import settings
from .rpc import err_text, rpc

logger = logging.getLogger(__name__)


def storage_safe_name(filename: str | None, fallback: str = 'file') -> str:
    """ASCII-only, path-safe file name for a storage key (the real, display
    file name stays in imx_attachments.filename)."""
    name = unicodedata.normalize('NFKD', filename or '').encode('ascii', 'ignore').decode('ascii')
    name = re.sub(r'[^A-Za-z0-9._-]+', '_', name).strip('._-')
    if not name:
        name = fallback
    if len(name) > 100:
        stem, dot, ext = name.rpartition('.')
        name = (stem[:100 - len(ext) - 1] + '.' + ext) if dot and 0 < len(ext) <= 10 else name[:100]
    return name


def attachment_path(org_id: str, mailbox_id: str, message_id: str, attachment_id: str, filename: str) -> str:
    return f'{org_id}/{mailbox_id}/{message_id}/{attachment_id}-{storage_safe_name(filename)}'


def raw_path(org_id: str, mailbox_id: str, message_id: str) -> str:
    return f'{org_id}/{mailbox_id}/{message_id}/raw.eml'


def upload_bytes(sb, path: str, data: bytes, content_type: str | None) -> None:
    ct = content_type or mimetypes.guess_type(path)[0] or 'application/octet-stream'
    sb.storage.from_(settings.ATTACHMENT_BUCKET).upload(path, data, {'content-type': ct, 'upsert': 'true'})


def store_pending(sb, mailbox: dict, org_settings: dict, results: list[dict], parsed: dict) -> dict:
    """Handle the pending attachments returned by imx_svc_ingest.

    results: the ingest result list [{uid, message_id, attachments:[{id, part_index}]}]
    parsed:  {uid: (message_json, {part_index: bytes})} for the batch

    Never raises: every attachment ends 'stored', 'skipped' or 'failed'.
    Returns counts.
    """
    counts = {'stored': 0, 'skipped': 0, 'failed': 0}
    enabled = bool(org_settings.get('store_attachments', True))
    max_bytes = int(org_settings.get('max_attachment_mb') or 50) * 1024 * 1024
    org_id, mailbox_id = mailbox['organization_id'], mailbox['id']

    for res in results or []:
        pend = res.get('attachments') or []
        if not pend or res.get('error'):
            continue
        entry = parsed.get(res.get('uid'))
        meta = {a['part_index']: a for a in (entry[0].get('attachments') or [])} if entry else {}
        blobs = entry[1] if entry else {}
        for att in pend:
            att_id, idx = att['id'], att['part_index']
            info = meta.get(idx)
            data = blobs.get(idx)
            try:
                if data is None or info is None:
                    # a re-fetched message whose bytes were not kept (or a too-large message)
                    _mark(sb, att_id, 'skipped', error='Attachment bytes were not available.')
                    counts['skipped'] += 1
                elif not enabled:
                    _mark(sb, att_id, 'skipped', error='Attachment storage is switched off for this organization.')
                    counts['skipped'] += 1
                elif len(data) > max_bytes:
                    _mark(sb, att_id, 'skipped', error=f'Larger than the {max_bytes // (1024 * 1024)} MB limit.')
                    counts['skipped'] += 1
                else:
                    path = attachment_path(org_id, mailbox_id, res['message_id'], att_id, info.get('filename') or 'attachment')
                    upload_bytes(sb, path, data, info.get('mime_type'))
                    _mark(sb, att_id, 'stored', path=path, sha=hashlib.sha256(data).hexdigest())
                    counts['stored'] += 1
            except Exception as e:
                logger.warning('[mail_mirror] attachment %s failed: %s', att_id, err_text(e)[:200])
                try:
                    _mark(sb, att_id, 'failed', error=err_text(e)[:250])
                except Exception:
                    pass
                counts['failed'] += 1
    return counts


def _mark(sb, att_id: str, state: str, path: str | None = None, sha: str | None = None, error: str | None = None):
    rpc(sb, 'imx_svc_mark_attachment', {
        'p_id': att_id, 'p_state': state, 'p_storage_path': path, 'p_sha256': sha, 'p_error': error,
    })


def remove_mailbox_prefix(sb, org_id: str, mailbox_id: str, max_folders: int = 20000) -> int:
    """Remove every remaining file under {org}/{mailbox}/ (raw.eml copies of
    app sends are not listed by imx_svc_disconnect). Best effort, bounded."""
    bucket = sb.storage.from_(settings.ATTACHMENT_BUCKET)
    base = f'{org_id}/{mailbox_id}'
    removed = 0
    try:
        # emptied folders disappear from the listing, so always read page 0
        for _ in range(max(1, max_folders // 1000)):
            folders = bucket.list(base, {'limit': 1000, 'offset': 0}) or []
            if not folders:
                break
            round_removed = 0
            for f in folders:
                name = f.get('name')
                if not name:
                    continue
                files = bucket.list(f'{base}/{name}', {'limit': 1000}) or []
                round_removed += remove_paths(sb, [f'{base}/{name}/{x["name"]}' for x in files if x.get('name')])
            removed += round_removed
            if round_removed == 0:
                break
    except Exception as e:
        logger.warning('[mail_mirror] storage prefix sweep stopped: %s', err_text(e)[:200])
    return removed


def remove_paths(sb, paths: list[str], chunk: int = 100) -> int:
    """Delete stored files (disconnect + delete data). Best effort; returns the
    number of paths submitted successfully."""
    paths = [p for p in dict.fromkeys(paths or []) if p]
    done = 0
    for i in range(0, len(paths), chunk):
        part = paths[i:i + chunk]
        try:
            sb.storage.from_(settings.ATTACHMENT_BUCKET).remove(part)
            done += len(part)
        except Exception as e:
            logger.warning('[mail_mirror] storage remove failed for %d files: %s', len(part), err_text(e)[:200])
    return done
