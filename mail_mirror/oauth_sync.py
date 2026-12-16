"""
mail_mirror/oauth_sync.py - one Gmail / Outlook mailbox, one tick (imx_09), and sending through them.

Same store, same budgets and the same lease as IMAP (sync.sync_mailbox takes the lease and calls run_oauth);
only the reading differs:

  Gmail   folders = labels INBOX and SENT
          history   messages.list (labelIds, after:<window start>), newest first, page token kept in
                    imx_folders.backfill_token, until no next page
          live      history.list from the history id kept in imx_folders.sync_cursor (added / deleted / label
                    changes), so read state, stars and removals follow too; a lost history id -> rescan the last
                    OAUTH_RESCAN_DAYS days and continue from the current id
  Outlook folders = Inbox and Sent Items
          history + live: one delta query per folder; the next / delta link is kept in imx_folders.sync_cursor;
                    an expired delta token -> start the delta again (known messages are not downloaded again)

Each new message is downloaded as raw MIME and goes through the same parse_message / imx_svc_ingest /
attachments path as IMAP mail. Location uid = 63-bit Gmail id or a 60-bit hash of the immutable Graph id,
uidvalidity = 1. Read-only: only GET calls (see providers.py); the account is never changed.
"""

import logging
from datetime import datetime, timedelta, timezone

import requests

from . import attachments as att
from . import delivery
from .mime_parse import normalize_message_id, parse_message
from .oauth_token import TokenReauth, TokenUnavailable
from .providers import CursorGone, GmailApi, GraphApi, ProviderAuthError, ProviderError, gmail_uid, graph_uid
from .rpc import err_text, rpc

logger = logging.getLogger(__name__)

PROVIDERS = ('gmail', 'microsoft')
ROLE_ORDER = {'inbox': 0, 'sent': 1}


def _sync_helpers():
    # imported lazily: sync.py imports this module
    from . import sync
    return sync


class OCtx:
    """Shaped like sync.Ctx so its folder helpers (_patch_folder, _age, _live_interval) work unchanged."""

    def __init__(self, deps, mbx, org_settings, api):
        s = _sync_helpers()
        self.deps, self.cfg, self.sb = deps, deps.cfg, deps.sb
        self.mbx, self.org = mbx, org_settings
        self.api = api
        self.budget = s.Budget(deps)
        self.since = s._backfill_since(mbx, deps.wall())
        self.more = False
        self.folder_errors = 0
        self.stats = {'ingested': 0, 'attachments_stored': 0, 'deleted': 0, 'flags': 0, 'errors': 0}


def make_api(deps, mbx):
    factory = deps.gmail_factory if mbx['provider'] == 'gmail' else deps.graph_factory
    return factory(deps.tokens, mbx['id'])


# ---------------------------------------------------------------------------
# storing
# ---------------------------------------------------------------------------

def _iso_ms(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _known(ctx: OCtx, f: dict) -> dict:
    rows = rpc(ctx.sb, 'imx_svc_known_state', {'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': 1}) or []
    return {int(r['uid']): (bool(r.get('seen')), bool(r.get('flagged'))) for r in rows}


def _ingest_items(ctx: OCtx, f: dict, items: list[dict], known: dict) -> None:
    """items: [{uid, raw, seen, flagged, internal_date, size}]"""
    if not items:
        return
    s, cfg = _sync_helpers(), ctx.cfg
    parsed = {}
    for it in items:
        flags = (['\\Seen'] if it['seen'] else []) + (['\\Flagged'] if it['flagged'] else [])
        too_large = (it.get('size') or 0) > cfg.MAX_MESSAGE_BYTES
        parsed[it['uid']] = parse_message(it['raw'], uid=it['uid'], flags=flags, internal_date=it.get('internal_date'),
                                          size=it.get('size') or len(it['raw']), too_large=too_large,
                                          max_html=cfg.MAX_BODY_HTML_CHARS, max_text=cfg.MAX_BODY_TEXT_CHARS)
    msgs = [parsed[u][0] for u in parsed]
    results = []
    for chunk in s._payload_chunks(msgs, cfg.INGEST_PAYLOAD_BYTES):
        res = rpc(ctx.sb, 'imx_svc_ingest', {'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': 1,
                                             'p_messages': chunk}) or []
        for r in [r for r in res if r.get('error')]:
            again = rpc(ctx.sb, 'imx_svc_ingest', {'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': 1,
                                                   'p_messages': [m for m in chunk if m['uid'] == r['uid']]}) or []
            if again and not again[0].get('error'):
                res = [x for x in res if x.get('uid') != r['uid']] + again
        results.extend(res)
    bad = [r for r in results if r.get('error')]
    if bad:
        ctx.stats['errors'] += len(bad)
        logger.warning('[mail_mirror] %d message(s) could not be stored in %s (first: %s)', len(bad), f['name'],
                       str(bad[0].get('error'))[:120])
    counts = att.store_pending(ctx.sb, ctx.mbx, ctx.org, results, parsed)
    ctx.stats['attachments_stored'] += counts['stored']
    delivery.note_bounces(ctx.sb, ctx.mbx['id'], results, parsed)
    ok = [r for r in results if not r.get('error')]
    ctx.stats['ingested'] += len(ok)
    for r in ok:
        it = next(i for i in items if i['uid'] == int(r['uid']))
        known[it['uid']] = (it['seen'], it['flagged'])


def _apply_changes(ctx: OCtx, f: dict, known: dict, gone: list[int], flags: list[dict]) -> None:
    if gone:
        rpc(ctx.sb, 'imx_svc_mark_deleted', {'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': 1, 'p_uids': gone})
        ctx.stats['deleted'] += len(gone)
        for u in gone:
            known.pop(u, None)
    if flags:
        rpc(ctx.sb, 'imx_svc_update_flags', {'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': 1, 'p_flags': flags})
        ctx.stats['flags'] += len(flags)
        for x in flags:
            known[x['uid']] = (x['seen'], x['flagged'])


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------

def _gmail_item(mid: str, d: dict) -> dict:
    labels = d.get('labelIds') or []
    return {'uid': gmail_uid(mid), 'raw': d['raw'], 'seen': 'UNREAD' not in labels, 'flagged': 'STARRED' in labels,
            'internal_date': _iso_ms(d.get('internalDate')), 'size': int(d.get('sizeEstimate') or 0)}


def _gmail_fetch_new(ctx: OCtx, label: str, ids, known: dict) -> list[dict]:
    out = []
    for mid in ids:
        if gmail_uid(mid) in known:
            continue
        d = ctx.api.raw(mid)
        ctx.budget.spend(1)
        if d is None or label not in (d.get('labelIds') or []):
            continue
        out.append(_gmail_item(mid, d))
    return out


def _gmail_apply(ctx: OCtx, f: dict, known: dict, ids: list[str], deleted: set) -> None:
    label = f['name']
    gone, flags, new_ids = [], [], []
    for mid in ids:
        uid = gmail_uid(mid)
        if uid in known:
            m = None if mid in deleted else ctx.api.minimal(mid)
            if m is None or label not in (m.get('labelIds') or []):
                gone.append(uid)
                continue
            labels = m.get('labelIds') or []
            seen, flagged = 'UNREAD' not in labels, 'STARRED' in labels
            if (seen, flagged) != known[uid]:
                flags.append({'uid': uid, 'seen': seen, 'flagged': flagged})
        elif mid not in deleted:
            new_ids.append(mid)
    _ingest_items(ctx, f, _gmail_fetch_new(ctx, label, new_ids, known), known)
    _apply_changes(ctx, f, known, gone, flags)


def _gmail_rescan(ctx: OCtx, f: dict, known: dict) -> None:
    after = int((datetime.now(timezone.utc) - timedelta(days=ctx.cfg.OAUTH_RESCAN_DAYS)).timestamp())
    after = max(after, int(ctx.since.timestamp()))
    token = None
    for _ in range(40):
        ids, token = ctx.api.list_ids(f['name'], after, token, ctx.cfg.OAUTH_PAGE_SIZE)
        _ingest_items(ctx, f, _gmail_fetch_new(ctx, f['name'], ids, known), known)
        if not token:
            return


def _gmail_live(ctx: OCtx, f: dict, known: dict) -> None:
    s = _sync_helpers()
    start = str(f['sync_cursor'])
    page, latest = None, None
    try:
        while True:
            if ctx.budget.exhausted():
                ctx.more = True
                return
            d = ctx.api.history(start, f['name'], page)
            recs = d.get('history') or []
            order, deleted = [], set()
            for h in recs:
                for key in ('messagesAdded', 'messagesDeleted', 'labelsAdded', 'labelsRemoved'):
                    for x in h.get(key) or []:
                        mid = (x.get('message') or {}).get('id')
                        if not mid:
                            continue
                        if key == 'messagesDeleted':
                            deleted.add(mid)
                        if mid not in order:
                            order.append(mid)
            _gmail_apply(ctx, f, known, order, deleted)
            latest = d.get('historyId') or latest
            page = d.get('nextPageToken')
            if not page:
                s._patch_folder(ctx, f, {'sync_cursor': str(latest or start), 'touch_sync': True, 'last_error': None})
                return
            if recs:
                # resume point if the tick ends before the last page
                s._patch_folder(ctx, f, {'sync_cursor': str(recs[-1].get('id') or start)})
    except CursorGone:
        logger.info('[mail_mirror] %s: Gmail history id expired, rescanning recent mail', ctx.mbx['id'])
        hid = ctx.api.profile().get('historyId')
        _gmail_rescan(ctx, f, known)
        s._patch_folder(ctx, f, {'sync_cursor': str(hid), 'touch_sync': True})


def _gmail_backfill(ctx: OCtx, f: dict, known: dict) -> None:
    s = _sync_helpers()
    after = int(ctx.since.timestamp())
    token = f.get('backfill_token')
    while not ctx.budget.exhausted():
        ids, nxt = ctx.api.list_ids(f['name'], after, token, ctx.cfg.OAUTH_PAGE_SIZE)
        _ingest_items(ctx, f, _gmail_fetch_new(ctx, f['name'], ids, known), known)
        ctx.budget.spend(1)
        if not nxt:
            s._patch_folder(ctx, f, {'backfill_state': 'done', 'backfill_token': None, 'touch_sync': True})
            return
        token = nxt
        s._patch_folder(ctx, f, {'backfill_token': nxt})
        ctx.deps.sleep(ctx.cfg.FETCH_GAP_SECONDS)
    ctx.more = True


def _gmail_folder(ctx: OCtx, f: dict, force: bool) -> None:
    s = _sync_helpers()
    if f.get('uidvalidity') is None or not f.get('sync_cursor'):
        hid = ctx.api.profile().get('historyId')
        s._patch_folder(ctx, f, {
            'uidvalidity': 1, 'sync_cursor': str(hid), 'touch_sync': True,
            'backfill_state': 'done' if f.get('backfill_state') == 'done' else 'running'})
    known = _known(ctx, f)
    if force or s._age(ctx, f.get('last_sync_at')) >= s._live_interval(ctx, f):
        _gmail_live(ctx, f, known)
    if f.get('backfill_state') in ('pending', 'running'):
        _gmail_backfill(ctx, f, known)


# ---------------------------------------------------------------------------
# Microsoft Graph
# ---------------------------------------------------------------------------

def _graph_ts(v) -> float | None:
    try:
        return datetime.fromisoformat(str(v).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return None


def _graph_apply(ctx: OCtx, f: dict, known: dict, items: list[dict]) -> None:
    gone, flags, new = [], [], []
    since_ts = ctx.since.timestamp()
    for it in items:
        mid = it.get('id')
        if not mid:
            continue
        uid = graph_uid(mid)
        if '@removed' in it:
            if uid in known:
                gone.append(uid)
            continue
        seen = bool(it.get('isRead'))
        flagged = ((it.get('flag') or {}).get('flagStatus') or '').lower() == 'flagged'
        if uid in known:
            if (seen, flagged) != known[uid]:
                flags.append({'uid': uid, 'seen': seen, 'flagged': flagged})
            continue
        received = _graph_ts(it.get('receivedDateTime'))
        if received is not None and received < since_ts:
            continue  # older than the history window (when the server ignored the date filter)
        raw = ctx.api.raw(mid)
        ctx.budget.spend(1)
        if raw is None:
            continue
        new.append({'uid': uid, 'raw': raw, 'seen': seen, 'flagged': flagged,
                    'internal_date': it.get('receivedDateTime'), 'size': len(raw)})
    _ingest_items(ctx, f, new, known)
    _apply_changes(ctx, f, known, gone, flags)


def _graph_folder(ctx: OCtx, f: dict, force: bool) -> None:
    s = _sync_helpers()
    if f.get('uidvalidity') is None:
        s._patch_folder(ctx, f, {'uidvalidity': 1, 'backfill_state': 'running'})
    running = f.get('backfill_state') in ('pending', 'running')
    if not running and not force and s._age(ctx, f.get('last_sync_at')) < s._live_interval(ctx, f):
        return
    since_iso = ctx.since.strftime('%Y-%m-%dT%H:%M:%SZ')
    url = f.get('sync_cursor') or ctx.api.first_delta_url(f['name'], since_iso)
    first = not f.get('sync_cursor')
    known = _known(ctx, f)
    while True:
        if ctx.budget.exhausted():
            ctx.more = True
            return
        try:
            items, nxt, dl = ctx.api.delta(url)
        except CursorGone:
            logger.info('[mail_mirror] %s: Graph delta token expired, starting the folder again', ctx.mbx['id'])
            s._patch_folder(ctx, f, {'sync_cursor': None})
            ctx.more = True
            return
        except ProviderError as e:
            if first and e.status == 400 and 'filter' in url:
                url = ctx.api.first_delta_url(f['name'], since_iso, use_filter=False)  # filter client-side instead
                first = False
                continue
            raise
        first = False
        _graph_apply(ctx, f, known, items)
        if nxt:
            url = nxt
            s._patch_folder(ctx, f, {'sync_cursor': nxt})
            ctx.deps.sleep(ctx.cfg.FETCH_GAP_SECONDS)
            continue
        s._patch_folder(ctx, f, {'sync_cursor': dl, 'backfill_state': 'done', 'touch_sync': True, 'last_error': None})
        return


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------

def _guard(ctx: OCtx, f: dict, fn, force: bool) -> None:
    s = _sync_helpers()
    try:
        fn(ctx, f, force)
        ctx.folder_errors = 0
    except (ProviderAuthError, TokenReauth, TokenUnavailable):
        raise
    except (ProviderError, requests.RequestException) as e:
        ctx.folder_errors += 1
        ctx.stats['errors'] += 1
        logger.warning('[mail_mirror] folder %s: %s', f.get('name'), err_text(e)[:160])
        s._safe(s._patch_folder, ctx, f, {'last_error': err_text(e)[:300]})
        if ctx.folder_errors >= 2:
            raise


def run_oauth(mailbox_id: str, mbx: dict, org: dict, deps, force: bool) -> dict:
    s = _sync_helpers()
    sb, cfg = deps.sb, deps.cfg
    if not cfg.OAUTH_ENABLED:
        return {'status': 'skipped', 'reason': 'oauth_disabled'}
    provider = mbx.get('provider')
    if provider not in PROVIDERS:
        return {'status': 'skipped', 'reason': 'provider'}
    ctx = OCtx(deps, mbx, org, make_api(deps, mbx))
    try:
        deps.tokens.get(mailbox_id)  # fails fast (reconnect needed) before any folder work
        defs = cfg.GMAIL_FOLDERS if provider == 'gmail' else cfg.GRAPH_FOLDERS
        rows = rpc(sb, 'imx_svc_upsert_folders', {'p_mailbox': mailbox_id,
                                                  'p_folders': [{'name': n, 'role': r} for n, r in defs]}) or []
        names = {n for n, _ in defs}
        included = sorted([f for f in rows if f.get('include') and f['name'] in names],
                          key=lambda f: (ROLE_ORDER.get(f.get('role'), 9), f['name']))
        fn = _gmail_folder if provider == 'gmail' else _graph_folder
        for f in included:
            if ctx.budget.exhausted():
                ctx.more = True
                break
            _guard(ctx, f, fn, force)
        rpc(sb, 'imx_svc_record_poll', {'p_id': mailbox_id, 'p_ok': True, 'p_capabilities': {'provider': provider}})
        return {'status': 'ok', 'more': ctx.more, **ctx.stats}
    except (TokenReauth, ProviderAuthError) as e:
        msg = str(e) if isinstance(e, TokenReauth) else (
            'Access to this account was revoked or a mail permission is missing. Reconnect it in Settings > Email.')
        s._safe(rpc, sb, 'imx_svc_set_status', {'p_id': mailbox_id, 'p_status': 'reauth_required', 'p_error': msg[:300]})
        deps.tokens.invalidate(mailbox_id)
        return {'status': 'reauth_required'}
    except TokenUnavailable as e:
        s._fail(sb, mailbox_id, f'Could not get access to the account right now ({str(e)[:120]}). It will retry.')
        return {'status': 'error', 'more': ctx.more}
    except Exception as e:
        logger.warning('[mail_mirror] mailbox %s (%s) sync error: %s', mailbox_id, provider, err_text(e)[:200])
        s._fail(sb, mailbox_id, err_text(e))
        return {'status': 'error', 'more': ctx.more}


def deliver_oauth(deps, mailbox: dict, raw_with_bcc: bytes, message_row_id: str, rfc_message_id: str) -> tuple[str, str | None]:
    """Send through the Gmail API / Microsoft Graph. raw_with_bcc keeps the Bcc header: both services deliver to
    it and remove it from what recipients see. -> (send_status, error)"""
    if not deps.cfg.OAUTH_ENABLED:
        return 'failed', 'Sending from Gmail / Outlook mailboxes is switched off right now.'
    api = make_api(deps, mailbox)
    try:
        res = api.send(raw_with_bcc)
    except (TokenReauth, ProviderAuthError):
        return 'failed', 'The account must be reconnected (or its send permission was removed). Reconnect it in Settings > Email.'
    except TokenUnavailable:
        return 'failed', 'Could not reach the account right now. Please try again.'
    except requests.Timeout:
        return 'indeterminate', 'The mail service did not answer in time. Check Sent before sending again.'
    except ProviderError as e:
        if e.status >= 500:
            return 'indeterminate', 'The mail service had a problem. Check Sent before sending again.'
        return 'failed', f'The mail service refused the message: {e.message[:200]}'
    except requests.RequestException:
        return 'indeterminate', 'The connection to the mail service failed. Check Sent before sending again.'

    if mailbox['provider'] == 'gmail' and isinstance(res, dict) and res.get('id'):
        try:
            real = normalize_message_id(api.message_id_header(res['id']))
            if real and real != rfc_message_id:
                rpc(deps.sb, 'imx_svc_set_rfc_message_id', {'p_message': message_row_id, 'p_rfc': real})
        except Exception as e:  # best effort: worst case the Sent copy shows as a second message
            logger.info('[mail_mirror] Gmail Message-ID check skipped: %s', err_text(e)[:120])
    return 'sent', None
