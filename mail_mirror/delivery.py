"""
mail_mirror/delivery.py - delivery confirmation helpers (imx_10).

  note_bounces(...)   after a batch was stored: for every NEW hard-bounce message, tell the database which of our
                      sent messages bounced (imx_svc_note_bounce). The bounce itself was already parsed by
                      mime_parse (bounce_info: original Message-ID, failed recipient, status code).
  check_delivery(sb)  once per tick: imx_svc_check_delivery() flags Gmail / Outlook sends whose copy never showed
                      up in Sent.

Both are best effort and never raise: delivery hints must not break mail sync. When the SQL has not been applied
yet the calls fail once, are logged at debug level and the feature simply stays off.
"""

import logging

from .rpc import err_text, rpc

logger = logging.getLogger(__name__)


def note_bounces(sb, mailbox_id: str, results: list[dict], parsed: dict) -> int:
    """results: imx_svc_ingest results [{uid, message_id, inserted, error?}]; parsed: {uid: (message_json, blobs)}.
    Returns how many sent messages were marked."""
    marked = 0
    for r in results or []:
        try:
            if r.get('error') or not r.get('inserted'):
                continue
            entry = parsed.get(int(r['uid']))
            msg = entry[0] if entry else None
            if not msg or msg.get('kind') != 'bounce_hard':
                continue
            b = msg.get('bounce') or {}
            res = rpc(sb, 'imx_svc_note_bounce', {
                'p_mailbox': mailbox_id,
                'p_original': b.get('original_message_id'),
                'p_recipient': b.get('recipient'),
                'p_status': b.get('status'),
                'p_kind': 'bounce_hard',
            }) or {}
            marked += int(res.get('matched') or 0)
        except Exception as e:
            logger.debug('[mail_mirror] bounce note skipped: %s', err_text(e)[:160])
    return marked


def check_delivery(sb) -> dict:
    try:
        return rpc(sb, 'imx_svc_check_delivery', {}) or {}
    except Exception as e:
        logger.debug('[mail_mirror] delivery check skipped: %s', err_text(e)[:160])
        return {}
