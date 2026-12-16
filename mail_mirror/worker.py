"""
mail_mirror/worker.py - the APScheduler tick (every MAIL_MIRROR_TICK_SECONDS,
max_instances=1, same pattern as mail_intake).

Each tick:
  1. imx_svc_reconcile()          a send that never reported back becomes 'indeterminate'
     imx_svc_check_delivery()     a Gmail / Outlook send whose copy never reached Sent becomes "Not confirmed"
  2. imx_svc_list_syncable(50)   connected mailboxes whose org is enabled, gate open, lease free
  3. keep the ones that are due   (>= live poll interval since the last poll, or a manual
                                   resync, or a mailbox that still has work queued)
  4. sync them in a bounded thread pool; each mailbox has its own wall-clock budget and
     lease, so one slow mailbox cannot starve the others
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime

from . import delivery, settings
from .rpc import err_text, rpc
from .sync import Deps, sync_mailbox

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_force: set[str] = set()   # manual "sync now"
_busy: set[str] = set()    # last run stopped on its budget: continue next tick


def request_resync(mailbox_id: str) -> None:
    with _lock:
        _force.add(mailbox_id)


def _is_due(row: dict, deps: Deps) -> bool:
    mid = row['id']
    with _lock:
        if mid in _force or mid in _busy:
            return True
    last = row.get('last_poll_at')
    if not last:
        return True
    try:
        t = datetime.fromisoformat(str(last).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return True
    return deps.wall() - t >= max(5.0, deps.cfg.LIVE_POLL_SECONDS - 5)


def _one(mailbox_id: str, deps: Deps) -> None:
    with _lock:
        force = mailbox_id in _force
        _force.discard(mailbox_id)
    try:
        res = sync_mailbox(mailbox_id, deps, force=force)
    except Exception as e:  # one mailbox must never break the tick
        logger.error('[mail_mirror] mailbox %s failed: %s', mailbox_id, err_text(e)[:300])
        res = {}
    with _lock:
        if res.get('more'):
            _busy.add(mailbox_id)
        else:
            _busy.discard(mailbox_id)
    if res.get('status') == 'ok' and (res.get('ingested') or res.get('deleted') or res.get('flags')):
        logger.info('[mail_mirror] %s: ingested=%s attachments=%s deleted=%s flags=%s%s', mailbox_id, res.get('ingested'),
                    res.get('attachments_stored'), res.get('deleted'), res.get('flags'), ' (more queued)' if res.get('more') else '')


def tick(deps: Deps) -> int:
    """Run one scheduler tick. Returns the number of mailboxes started."""
    cfg = deps.cfg
    sb = deps.sb
    try:
        rpc(sb, 'imx_svc_reconcile', {})
    except Exception as e:
        logger.warning('[mail_mirror] reconcile failed: %s', err_text(e)[:200])
    # Gmail / Outlook sends whose copy never reached Sent become "Not confirmed" (imx_10; a no-op until it is applied)
    delivery.check_delivery(sb)
    try:
        # Gmail / Outlook mailboxes whose account was reconnected in Settings > Email resume (imx_09)
        if getattr(cfg, 'OAUTH_ENABLED', False):
            rpc(sb, 'imx_svc_revive_oauth', {})
    except Exception as e:
        logger.debug('[mail_mirror] revive skipped: %s', err_text(e)[:200])
    rows = rpc(sb, 'imx_svc_list_syncable', {'p_limit': cfg.LIST_LIMIT}) or []
    due = [r for r in rows if _is_due(r, deps)]
    if not due:
        return 0
    pool = ThreadPoolExecutor(max_workers=max(1, cfg.CONCURRENCY), thread_name_prefix='mail-mirror')
    try:
        futures = [pool.submit(_one, r['id'], deps) for r in due]
        # a mailbox that blocks past its budget keeps its lease; we just stop waiting for it
        wait(futures, timeout=cfg.SECONDS_PER_TICK + 45)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return len(due)
