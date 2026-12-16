"""
mail_mirror/sync.py - one mailbox, one tick.

    sync_mailbox(mailbox_id, deps, force=False) -> summary dict

Per tick (all bounded by a message budget and a wall-clock budget, with a small
pause between FETCH batches; one IMAP connection per mailbox):

  1. lease           imx_svc_lease_acquire (released in finally)
  2. connect + login credentials decrypted in memory only
  3. folders         LIST -> imx_svc_upsert_folders
  4. live pass       new UIDs of INBOX/Sent (60 s) and other folders (300 s)
  5. Sent copies     app sends the provider did not save: check / APPEND
  6. backfill        oldest-first up to the UID that existed at first sight
  7. flags/deletions every 10 minutes per folder (UID SEARCH ALL vs our state)
  8. orphan sweep    once, after a UIDVALIDITY reset when every folder is done

The mailbox on the server is never modified (folders are opened with EXAMINE,
bodies fetched with BODY.PEEK); the single exception is APPEND of a Sent copy.
"""

import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import attachments as att
from . import delivery
from . import settings
from .crypto_utils import decrypt as default_decrypt
from .imap_client import ImapAuthError, ImapClient, ImapError
from .mime_parse import parse_message
from .rpc import err_text, rpc
from .send import default_smtp_factory
from .validate import HostNotAllowed, resolve_public

logger = logging.getLogger(__name__)

ROLE_ORDER = {'inbox': 0, 'sent': 1, 'archive': 2, 'other': 3, 'drafts': 4, 'trash': 5, 'junk': 6}
SWEEP_KEY = 'imx_sweep_pending'


class Deps:
    """Everything sync needs from the outside world (replaced by fakes in tests)."""

    def __init__(self, sb, imap_factory=None, decrypt_fn=None, resolve=None, sleep=time.sleep,
                 clock=time.monotonic, wall=time.time, cfg=settings, smtp_factory=None,
                 tokens=None, gmail_factory=None, graph_factory=None):
        self.sb = sb
        self.imap_factory = imap_factory or (lambda host, port, secure, timeout, pin_ip: ImapClient(host, port, secure, timeout, pin_ip))
        self.decrypt = decrypt_fn or (lambda token: default_decrypt(token, cfg.ENCRYPTION_KEY_HEX))
        self.resolve = resolve or resolve_public
        self.smtp_factory = smtp_factory or default_smtp_factory
        self.sleep = sleep
        self.clock = clock
        self.wall = wall
        self.cfg = cfg
        self.sent_copy_attempts: dict[str, int] = {}
        # Gmail / Outlook mailboxes (imx_09): access tokens from the imx-oauth-token edge function
        if tokens is None:
            from .oauth_token import TokenSource
            tokens = TokenSource()
        self.tokens = tokens
        from .providers import GmailApi, GraphApi
        self.gmail_factory = gmail_factory or (lambda tok, mailbox_id: GmailApi(tok, mailbox_id, sleep=sleep))
        self.graph_factory = graph_factory or (lambda tok, mailbox_id: GraphApi(tok, mailbox_id, sleep=sleep))


class Budget:
    def __init__(self, deps: Deps):
        self._clock = deps.clock
        self.deadline = deps.clock() + deps.cfg.SECONDS_PER_TICK
        self.messages = deps.cfg.MESSAGES_PER_TICK

    def exhausted(self) -> bool:
        return self.messages <= 0 or self._clock() >= self.deadline

    def spend(self, n: int) -> None:
        self.messages -= n


class Ctx:
    def __init__(self, deps, mbx, org_settings, client):
        self.deps, self.cfg, self.sb = deps, deps.cfg, deps.sb
        self.mbx, self.org = mbx, org_settings
        self.client = client
        self.budget = Budget(deps)
        self.since = _backfill_since(mbx, deps.wall())
        self.sweep_pending = bool((mbx.get('capabilities') or {}).get(SWEEP_KEY))
        self.caps_extra: dict = {}
        self.more = False
        self.folder_errors = 0
        self.stats = {'ingested': 0, 'attachments_stored': 0, 'deleted': 0, 'flags': 0, 'errors': 0}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _ts(v) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _age(ctx: Ctx, v) -> float:
    t = _ts(v)
    return float('inf') if t is None else ctx.deps.wall() - t


def _backfill_since(mbx: dict, now_ts: float) -> datetime:
    t = _ts(mbx.get('backfill_since'))
    if t is None:
        t = now_ts - int(mbx.get('backfill_days') or 180) * 86400
    # SINCE has day granularity and uses the server's time zone: start a day early
    return datetime.fromtimestamp(t, timezone.utc) - timedelta(days=1)


def _safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        logger.warning('[mail_mirror] %s failed: %s', getattr(fn, '__name__', 'call'), err_text(e)[:200])
        return None


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _patch_folder(ctx: Ctx, f: dict, patch: dict) -> None:
    rpc(ctx.sb, 'imx_svc_update_folder', {'p_mailbox': ctx.mbx['id'], 'p_name': f['name'], 'p_patch': patch})
    f.update({k: v for k, v in patch.items() if not k.startswith('touch_')})
    if patch.get('touch_sync'):
        f['last_sync_at'] = datetime.now(timezone.utc).isoformat()
    if patch.get('touch_flags'):
        f['last_flag_sync_at'] = datetime.now(timezone.utc).isoformat()


def _guard(ctx: Ctx, f: dict, fn, *args) -> None:
    """Run one folder step. An IMAP problem with one folder is recorded on that
    folder and the others carry on; three in a row abort the mailbox tick."""
    try:
        fn(ctx, f, *args)
        ctx.folder_errors = 0
    except ImapAuthError:
        raise
    except ImapError as e:
        ctx.folder_errors += 1
        ctx.stats['errors'] += 1
        logger.warning('[mail_mirror] folder %s: %s', f.get('name'), str(e)[:160])
        _safe(_patch_folder, ctx, f, {'last_error': str(e)[:300]})
        if ctx.folder_errors >= 3:
            raise


def _live_interval(ctx: Ctx, f: dict) -> float:
    return ctx.cfg.LIVE_POLL_SECONDS if f.get('role') in ('inbox', 'sent') else ctx.cfg.OTHER_POLL_SECONDS


# ---------------------------------------------------------------------------
# opening a folder (first sight, UIDVALIDITY reset)
# ---------------------------------------------------------------------------

def _open(ctx: Ctx, f: dict) -> dict | None:
    info = ctx.client.examine(f['name'])
    uv = info.get('uidvalidity')
    if uv is None:
        logger.warning('[mail_mirror] folder without UIDVALIDITY skipped (mailbox %s)', ctx.mbx['id'])
        return None

    if f.get('uidvalidity') is not None and int(f['uidvalidity']) != int(uv):
        # The server renumbered this folder: forget its locations and read it
        # again. Messages stay visible and re-link by Message-ID.
        rpc(ctx.sb, 'imx_svc_reset_folder', {'p_mailbox': ctx.mbx['id'], 'p_name': f['name'], 'p_new_uidvalidity': int(uv)})
        f.update({'uidvalidity': int(uv), 'last_uid': 0, 'backfill_state': 'pending',
                  'backfill_upper_uid': None, 'backfill_cursor_uid': 0, 'synced_count': 0})
        ctx.sweep_pending = True
        # persist the "sweep when done" marker now (survives restarts)
        rpc(ctx.sb, 'imx_svc_record_poll', {'p_id': ctx.mbx['id'], 'p_ok': True, 'p_capabilities': {SWEEP_KEY: True}})

    if f.get('uidvalidity') is None or (f.get('backfill_state') == 'pending' and f.get('backfill_upper_uid') is None):
        uidnext = info.get('uidnext')
        if uidnext:
            top = int(uidnext) - 1
        else:
            allu = ctx.client.search_all()
            top = max(allu) if allu else 0
        _patch_folder(ctx, f, {
            'uidvalidity': int(uv), 'last_uid': top, 'backfill_upper_uid': top, 'backfill_cursor_uid': 0,
            'backfill_state': 'running' if top > 0 else 'done', 'server_total': info.get('exists'),
            'touch_sync': True,
        })
    return info


# ---------------------------------------------------------------------------
# ingesting UIDs
# ---------------------------------------------------------------------------

def _size_groups(uids: list[int], meta: dict, limit: int):
    group, total = [], 0
    for u in uids:
        s = (meta.get(u) or {}).get('size') or 0
        if group and total + s > limit:
            yield group
            group, total = [], 0
        group.append(u)
        total += s
    if group:
        yield group


def _payload_chunks(msgs: list[dict], limit: int):
    chunk, total = [], 0
    for m in msgs:
        s = len(m.get('body_html') or '') + len(m.get('body_text') or '') + 4000
        if chunk and total + s > limit:
            yield chunk
            chunk, total = [], 0
        chunk.append(m)
        total += s
    if chunk:
        yield chunk


def _ingest_group(ctx: Ctx, f: dict, uids: list[int], meta: dict) -> int:
    """Fetch, parse, ingest and store the attachments of one size-bounded group."""
    cfg, client = ctx.cfg, ctx.client
    big = [u for u in uids if (meta[u].get('size') or 0) > cfg.MAX_MESSAGE_BYTES]
    small = [u for u in uids if u not in set(big)]
    raws = client.fetch_bodies(small) if small else {}
    parsed: dict[int, tuple] = {}
    for u in small:
        raw = raws.get(u)
        if raw is None:
            continue  # expunged between SEARCH and FETCH
        parsed[u] = parse_message(raw, uid=u, flags=meta[u]['flags'], internal_date=meta[u]['internal_date'],
                                  size=meta[u].get('size'), max_html=cfg.MAX_BODY_HTML_CHARS, max_text=cfg.MAX_BODY_TEXT_CHARS)
    for u in big:
        head = client.fetch_header(u)
        if head is None:
            continue
        parsed[u] = parse_message(head, uid=u, flags=meta[u]['flags'], internal_date=meta[u]['internal_date'],
                                  size=meta[u].get('size'), too_large=True)
    del raws
    if not parsed:
        return 0

    msgs = [parsed[u][0] for u in sorted(parsed)]
    uv = int(f['uidvalidity'])
    results: list[dict] = []
    for chunk in _payload_chunks(msgs, cfg.INGEST_PAYLOAD_BYTES):
        res = rpc(ctx.sb, 'imx_svc_ingest', {
            'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': uv, 'p_messages': chunk}) or []
        failed = [r for r in res if r.get('error')]
        if failed:
            # one more try per failed message (a transient database error), then skip it
            by_uid = {m['uid']: m for m in chunk}
            for r in failed:
                again = rpc(ctx.sb, 'imx_svc_ingest', {
                    'p_mailbox': ctx.mbx['id'], 'p_folder': f['name'], 'p_uidvalidity': uv,
                    'p_messages': [by_uid[r['uid']]]}) or []
                if again and not again[0].get('error'):
                    res = [x for x in res if x.get('uid') != r['uid']] + again
        results.extend(res)

    bad = [r for r in results if r.get('error')]
    if bad:
        ctx.stats['errors'] += len(bad)
        logger.warning('[mail_mirror] %d message(s) could not be stored in %s (first: uid %s: %s)',
                       len(bad), f['name'], bad[0].get('uid'), str(bad[0].get('error'))[:120])
        _safe(_patch_folder, ctx, f, {'last_error': f'{len(bad)} message(s) could not be stored (uid {bad[0].get("uid")}: {str(bad[0].get("error"))[:150]})'})

    counts = att.store_pending(ctx.sb, ctx.mbx, ctx.org, results, parsed)
    ctx.stats['attachments_stored'] += counts['stored']
    ctx.stats['ingested'] += len([r for r in results if not r.get('error')])
    delivery.note_bounces(ctx.sb, ctx.mbx['id'], results, parsed)
    return len(parsed)


def _ingest_uids(ctx: Ctx, f: dict, uids: list[int], cursor_field: str) -> bool:
    """Ingest ascending UIDs in batches, advancing `cursor_field` ('last_uid' or
    'backfill_cursor_uid') only after a batch was stored. True when all done."""
    cfg = ctx.cfg
    for batch in _chunks(uids, cfg.BATCH_SIZE):
        if ctx.budget.exhausted():
            ctx.more = True
            return False
        meta = ctx.client.fetch_meta(batch)
        present = [u for u in batch if u in meta]
        for group in _size_groups(present, meta, cfg.FETCH_GROUP_BYTES):
            _ingest_group(ctx, f, group, meta)
        _patch_folder(ctx, f, {cursor_field: max(batch)})
        ctx.budget.spend(len(batch))
        ctx.deps.sleep(cfg.FETCH_GAP_SECONDS)
    return True


# ---------------------------------------------------------------------------
# passes
# ---------------------------------------------------------------------------

def _live_pass(ctx: Ctx, f: dict) -> None:
    info = _open(ctx, f)
    if info is None:
        return
    last = int(f.get('last_uid') or 0)
    uidnext = info.get('uidnext')
    if uidnext and int(uidnext) - 1 <= last:
        uids = []
    else:
        # `N:*` always returns the last message even when N is above the highest UID
        uids = [u for u in ctx.client.search_uid_range(last + 1) if u > last]
    errors_before = ctx.stats['errors']
    done = _ingest_uids(ctx, f, uids, 'last_uid') if uids else True
    if done:
        patch = {'touch_sync': True}
        if ctx.stats['errors'] == errors_before:
            patch['last_error'] = None
        _patch_folder(ctx, f, patch)


def _backfill(ctx: Ctx, f: dict) -> None:
    if f.get('backfill_state') not in ('pending', 'running'):
        return
    info = _open(ctx, f)
    if info is None or f.get('backfill_state') not in ('pending', 'running'):
        return
    upper = int(f.get('backfill_upper_uid') or 0)
    cursor = int(f.get('backfill_cursor_uid') or 0)
    found = ctx.client.search_since(ctx.since)
    todo = sorted(u for u in found if cursor < u <= upper)
    if not todo or _ingest_uids(ctx, f, todo, 'backfill_cursor_uid'):
        _patch_folder(ctx, f, {'backfill_state': 'done', 'backfill_cursor_uid': max(cursor, upper)})


def _flag_pass(ctx: Ctx, f: dict) -> None:
    info = _open(ctx, f)
    if info is None or f.get('backfill_state') != 'done':
        return
    cfg, uv, name = ctx.cfg, int(f['uidvalidity']), f['name']
    known = rpc(ctx.sb, 'imx_svc_known_state', {'p_mailbox': ctx.mbx['id'], 'p_folder': name, 'p_uidvalidity': uv}) or []
    if not known:
        _patch_folder(ctx, f, {'touch_flags': True})
        return
    server = ctx.client.search_all()
    if not server and (info.get('exists') or 0) > 0:
        return  # inconsistent answer; try again later rather than deleting everything
    sset = set(server)

    gone = [int(k['uid']) for k in known if int(k['uid']) not in sset]
    for chunk in _chunks(gone, cfg.DELETE_CHUNK):
        rpc(ctx.sb, 'imx_svc_mark_deleted', {'p_mailbox': ctx.mbx['id'], 'p_folder': name, 'p_uidvalidity': uv, 'p_uids': chunk})
    ctx.stats['deleted'] += len(gone)

    present = [k for k in known if int(k['uid']) in sset]
    changed = []
    for chunk in _chunks(present, cfg.FLAG_FETCH_CHUNK):
        if ctx.budget.exhausted():
            ctx.more = True
            return
        flags = ctx.client.fetch_flags([int(k['uid']) for k in chunk])
        for k in chunk:
            nf = flags.get(int(k['uid']))
            if nf and (nf['seen'] != bool(k.get('seen')) or nf['flagged'] != bool(k.get('flagged'))):
                changed.append({'uid': int(k['uid']), 'seen': nf['seen'], 'flagged': nf['flagged']})
    for chunk in _chunks(changed, cfg.DELETE_CHUNK):
        rpc(ctx.sb, 'imx_svc_update_flags', {'p_mailbox': ctx.mbx['id'], 'p_folder': name, 'p_uidvalidity': uv, 'p_flags': chunk})
    ctx.stats['flags'] += len(changed)
    _patch_folder(ctx, f, {'touch_flags': True})


def _sent_copies(ctx: Ctx, folders: list[dict], server_names: set) -> None:
    sent = next((f for f in folders if f.get('role') == 'sent' and f['name'] in server_names and f.get('include')), None) \
        or next((f for f in folders if f.get('role') == 'sent' and f['name'] in server_names), None)
    if not sent:
        return
    cands = rpc(ctx.sb, 'imx_svc_sent_copy_candidates', {'p_mailbox': ctx.mbx['id'], 'p_limit': 10}) or []
    if not cands:
        return
    ctx.client.examine(sent['name'])
    attempts = ctx.deps.sent_copy_attempts
    for c in cands:
        if ctx.budget.exhausted():
            ctx.more = True
            return
        cid, mid = c['id'], c['rfc_message_id']
        if not mid or not mid.isascii() or any(ch in mid for ch in '"\\\r\n'):
            rpc(ctx.sb, 'imx_svc_mark_sent_copy', {'p_id': cid, 'p_state': 'failed'})
            continue
        if ctx.client.search_message_id(mid):
            rpc(ctx.sb, 'imx_svc_mark_sent_copy', {'p_id': cid, 'p_state': 'checked'})
            continue
        try:
            raw = ctx.sb.storage.from_(ctx.cfg.ATTACHMENT_BUCKET).download(att.raw_path(ctx.mbx['organization_id'], ctx.mbx['id'], cid))
            if not raw:
                raise ValueError('empty raw copy')
            ctx.client.append(sent['name'], raw, '\\Seen')
        except ImapAuthError:
            raise
        except Exception as e:
            attempts[cid] = attempts.get(cid, 0) + 1
            logger.warning('[mail_mirror] Sent copy for %s not appended (try %d): %s', cid, attempts[cid], err_text(e)[:150])
            if attempts[cid] >= 3 and not isinstance(e, ImapError):
                rpc(ctx.sb, 'imx_svc_mark_sent_copy', {'p_id': cid, 'p_state': 'failed'})  # no raw copy to append, stop trying
            continue
        rpc(ctx.sb, 'imx_svc_mark_sent_copy', {'p_id': cid, 'p_state': 'appended'})
        attempts.pop(cid, None)


def _maybe_sweep(ctx: Ctx, included: list[dict]) -> None:
    if not ctx.sweep_pending or not included:
        return
    if any(f.get('backfill_state') != 'done' for f in included):
        return
    n = rpc(ctx.sb, 'imx_svc_sweep_orphans', {'p_mailbox': ctx.mbx['id']})
    ctx.sweep_pending = False
    ctx.caps_extra[SWEEP_KEY] = False
    logger.info('[mail_mirror] mailbox %s: swept %s orphaned message(s) after a UIDVALIDITY reset', ctx.mbx['id'], n)


def _sync_connected(ctx: Ctx, force: bool) -> None:
    client, cfg = ctx.client, ctx.cfg
    server_folders = client.list_folders()
    server_names = {f['name'] for f in server_folders}
    rows = rpc(ctx.sb, 'imx_svc_upsert_folders', {
        'p_mailbox': ctx.mbx['id'],
        'p_folders': [{'name': f['name'], 'role': f['role']} for f in server_folders]}) or []
    included = [f for f in rows if f.get('include') and f['name'] in server_names]
    included.sort(key=lambda f: (ROLE_ORDER.get(f.get('role'), 3), f['name']))

    # 1. live: new mail first, always
    for f in included:
        if ctx.budget.exhausted():
            ctx.more = True
            break
        never_synced = f.get('uidvalidity') is None or f.get('backfill_state') == 'pending'
        if force or never_synced or _age(ctx, f.get('last_sync_at')) >= _live_interval(ctx, f):
            _guard(ctx, f, _live_pass)

    # 2. Sent copies of app sends
    try:
        _sent_copies(ctx, rows, server_names)
    except ImapAuthError:
        raise
    except ImapError as e:
        logger.warning('[mail_mirror] Sent copy step failed: %s', str(e)[:160])

    # 3. history
    for f in included:
        if ctx.budget.exhausted():
            if f.get('backfill_state') in ('pending', 'running'):
                ctx.more = True
            continue
        _guard(ctx, f, _backfill)

    # 4. flags and deletions
    for f in included:
        if ctx.budget.exhausted():
            break
        if f.get('backfill_state') == 'done' and (force or _age(ctx, f.get('last_flag_sync_at')) >= cfg.FLAG_PASS_SECONDS):
            _guard(ctx, f, _flag_pass)

    _maybe_sweep(ctx, included)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def sync_mailbox(mailbox_id: str, deps: Deps, force: bool = False) -> dict:
    sb, cfg = deps.sb, deps.cfg
    owner = f'mm-{os.getpid()}-{uuid.uuid4().hex[:10]}'
    ttl = int(cfg.SECONDS_PER_TICK * 2) + 30
    if not rpc(sb, 'imx_svc_lease_acquire', {'p_id': mailbox_id, 'p_owner': owner, 'p_seconds': ttl}):
        return {'status': 'skipped', 'reason': 'lease'}
    try:
        return _run(mailbox_id, deps, force)
    finally:
        _safe(rpc, sb, 'imx_svc_lease_release', {'p_id': mailbox_id, 'p_owner': owner})


def _fail(sb, mailbox_id: str, msg: str) -> None:
    _safe(rpc, sb, 'imx_svc_record_poll', {'p_id': mailbox_id, 'p_ok': False, 'p_error': msg[:400]})


def _run(mailbox_id: str, deps: Deps, force: bool) -> dict:
    sb, cfg = deps.sb, deps.cfg
    mbx = rpc(sb, 'imx_svc_get_mailbox', {'p_id': mailbox_id})
    if not mbx or mbx.get('status') != 'connected':
        return {'status': 'skipped', 'reason': 'not_connected'}
    if (mbx.get('provider') or 'imap') != 'imap':
        # Gmail / Outlook account read through its API (imx_09)
        from .oauth_sync import run_oauth
        org = rpc(sb, 'imx_svc_org_settings', {'p_org': mbx['organization_id']}) or {}
        return run_oauth(mailbox_id, mbx, org, deps, force)
    if not mbx.get('password_enc'):
        return {'status': 'skipped', 'reason': 'not_connected'}
    org = rpc(sb, 'imx_svc_org_settings', {'p_org': mbx['organization_id']}) or {}

    try:
        password = deps.decrypt(mbx['password_enc'])
    except Exception:
        _fail(sb, mailbox_id, 'The stored password could not be decrypted (check MAILMIRROR_ENCRYPTION_KEY).')
        return {'status': 'error', 'reason': 'decrypt'}

    try:
        pin = deps.resolve(mbx['imap_host'])
    except HostNotAllowed as e:
        _fail(sb, mailbox_id, f'The IMAP server address is not allowed: {e}')
        return {'status': 'error', 'reason': 'host'}

    client = deps.imap_factory(mbx['imap_host'], int(mbx['imap_port']), bool(mbx['imap_secure']), cfg.IMAP_TIMEOUT, pin)
    ctx = None
    try:
        client.connect()
        client.login(mbx.get('username') or mbx['email'], password)
        ctx = Ctx(deps, mbx, org, client)
        _sync_connected(ctx, force)
        caps = {**client.capabilities(), **ctx.caps_extra}
        rpc(sb, 'imx_svc_record_poll', {'p_id': mailbox_id, 'p_ok': True, 'p_capabilities': caps})
        return {'status': 'ok', 'more': ctx.more, **ctx.stats}
    except ImapAuthError as e:
        _safe(rpc, sb, 'imx_svc_set_status', {'p_id': mailbox_id, 'p_status': 'reauth_required', 'p_error': str(e)[:300]})
        return {'status': 'reauth_required'}
    except Exception as e:
        logger.warning('[mail_mirror] mailbox %s sync error: %s', mailbox_id, err_text(e)[:200])
        _fail(sb, mailbox_id, err_text(e))
        return {'status': 'error', 'more': bool(ctx and ctx.more)}
    finally:
        _safe(client.close)
