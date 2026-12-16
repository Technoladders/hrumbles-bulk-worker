"""
tests/mail_mirror_fakes.py - in-memory stand-ins for Supabase (the imx_svc_*
RPCs the worker calls, plus storage) and for an IMAP server. No network.
"""
import copy
import types
from datetime import datetime, timezone

from mail_mirror import settings
from mail_mirror.imap_client import ImapAuthError, ImapError
from mail_mirror.sync import Deps


def make_cfg(**overrides):
    base = {k: getattr(settings, k) for k in dir(settings) if k.isupper()}
    base.update(SECONDS_PER_TICK=60, FETCH_GAP_SECONDS=0, BATCH_SIZE=2, MESSAGES_PER_TICK=500,
                ENCRYPTION_KEY_HEX='11' * 32)
    base.update(overrides)
    return types.SimpleNamespace(**base)


def raw_mail(msg_id, subject='Hello', frm='cand@c.test', to='owner@a.test', date='Tue, 01 Dec 2026 10:00:00 +0000',
             body='hi there', extra_headers='', attach=None):
    head = (f'From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\nDate: {date}\r\n'
            + (f'Message-ID: <{msg_id}>\r\n' if msg_id else '') + extra_headers)
    if not attach:
        return (head + f'Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n').encode()
    name, data_b64 = attach
    return (head + 'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
            '--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n' + body + '\r\n'
            f'--B\r\nContent-Type: application/pdf; name="{name}"\r\nContent-Disposition: attachment; filename="{name}"\r\n'
            f'Content-Transfer-Encoding: base64\r\n\r\n{data_b64}\r\n--B--\r\n').encode()


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return _Result(self._fn())


class FakeBucket:
    def __init__(self, store):
        self.store = store

    def upload(self, path, data, opts=None):
        self.store.files[path] = (bytes(data), opts)

    def download(self, path):
        if path not in self.store.files:
            raise FileNotFoundError(path)
        return self.store.files[path][0]

    def remove(self, paths):
        for p in paths:
            self.store.files.pop(p, None)

    def create_signed_url(self, path, seconds):
        return {'signedURL': f'https://storage.test/sign/{path}?t=1&e={seconds}'}

    def list(self, path, opts=None):
        return []


class FakeStorage:
    def __init__(self):
        self.files = {}

    def from_(self, bucket):
        return FakeBucket(self)


class FakeSb:
    """Routes sb.rpc(name, params).execute() to FakeSb.<name>(**params)."""

    def __init__(self):
        self.calls = []
        self.storage = FakeStorage()
        self.tables = {}

    def rpc(self, name, params=None):
        self.calls.append((name, copy.deepcopy(params or {})))
        fn = getattr(self, name, None)
        if fn is None:
            raise AssertionError(f'unexpected RPC {name}')
        return _Query(lambda: fn(**(params or {})))

    def called(self, name):
        return [p for n, p in self.calls if n == name]

    def table(self, name):
        sb = self

        class T:
            def __init__(self):
                self.rows = list(sb.tables.get(name, []))

            def select(self, *_):
                return self

            def update(self, *_):
                return self

            def eq(self, k, v):
                self.rows = [r for r in self.rows if r.get(k) == v]
                return self

            def limit(self, *_):
                return self

            def execute(self):
                return _Result(self.rows)

        return T()


class FakeDb(FakeSb):
    """The slice of imx_* behaviour that sync / send rely on."""

    def __init__(self):
        super().__init__()
        self.mailbox = {
            'id': 'mbx-1', 'organization_id': 'org-1', 'owner_employee_id': 'emp-1', 'email': 'owner@a.test',
            'display_name': 'Olive Owner', 'imap_host': 'imap.test.example', 'imap_port': 993, 'imap_secure': True,
            'smtp_host': 'smtp.test.example', 'smtp_port': 465, 'smtp_secure': True, 'username': 'owner@a.test',
            'password_enc': 'v1.enc', 'status': 'connected', 'capabilities': {}, 'backfill_days': 180,
            'backfill_since': '2026-06-01T00:00:00+00:00',
        }
        self.org = {'enabled': True, 'store_attachments': True, 'max_attachment_mb': 50, 'backfill_days': 180}
        self.folders = {}            # name -> row
        self.messages = {}           # rfc_message_id -> row
        self.locations = {}          # (folder, uv, uid) -> rfc_message_id
        self.attachments = {}        # id -> row
        self.lease_free = True
        self.ingest_calls = []
        self.fail_ingest_call = None  # 1-based call number that raises
        self.sweep_calls = 0
        self.sent_candidates = []
        self.sent_marks = {}
        self.finished = {}
        self.sent_rows = {}          # request_id -> row
        self.polls = []
        self.status_calls = []
        self._att_seq = 0

    # lease / mailbox -----------------------------------------------------
    def imx_svc_lease_acquire(self, p_id, p_owner, p_seconds=300):
        return self.lease_free

    def imx_svc_lease_release(self, p_id, p_owner):
        return None

    def imx_svc_get_mailbox(self, p_id):
        return copy.deepcopy(self.mailbox)

    def imx_svc_org_settings(self, p_org):
        return dict(self.org)

    def imx_svc_record_poll(self, p_id, p_ok, p_capabilities=None, p_error=None):
        self.polls.append((p_ok, p_capabilities, p_error))
        if p_capabilities:
            self.mailbox['capabilities'] = {**self.mailbox['capabilities'], **p_capabilities}

    def imx_svc_set_status(self, p_id, p_status, p_error=None):
        self.status_calls.append((p_status, p_error))
        self.mailbox['status'] = p_status

    # folders -----------------------------------------------------------------
    def imx_svc_upsert_folders(self, p_mailbox, p_folders):
        for f in p_folders:
            if f['name'] not in self.folders:
                inc = f['role'] not in ('drafts', 'trash', 'junk')
                self.folders[f['name']] = {
                    'name': f['name'], 'role': f['role'], 'include': inc, 'uidvalidity': None, 'last_uid': 0,
                    'backfill_state': 'pending' if inc else 'skipped', 'backfill_upper_uid': None,
                    'backfill_cursor_uid': 0, 'server_total': None, 'synced_count': 0, 'last_sync_at': None,
                    'last_flag_sync_at': None, 'last_error': None}
        return copy.deepcopy(list(self.folders.values()))

    def imx_svc_update_folder(self, p_mailbox, p_name, p_patch):
        f = self.folders[p_name]
        for k, v in p_patch.items():
            if k == 'touch_sync':
                f['last_sync_at'] = datetime.now(timezone.utc).isoformat()
            elif k == 'touch_flags':
                f['last_flag_sync_at'] = datetime.now(timezone.utc).isoformat()
            else:
                f[k] = v

    def imx_svc_reset_folder(self, p_mailbox, p_name, p_new_uidvalidity):
        self.locations = {k: v for k, v in self.locations.items() if k[0] != p_name}
        f = self.folders[p_name]
        f.update(uidvalidity=p_new_uidvalidity, last_uid=0, backfill_state='pending', backfill_upper_uid=None,
                 backfill_cursor_uid=0, synced_count=0, last_error=None)

    def imx_svc_sweep_orphans(self, p_mailbox):
        self.sweep_calls += 1
        located = set(self.locations.values())
        n = 0
        for rid, m in self.messages.items():
            if rid not in located and not m['is_deleted'] and m.get('source', 'sync') == 'sync':
                m['is_deleted'] = True
                n += 1
        return n

    # messages ----------------------------------------------------------------------
    def imx_svc_ingest(self, p_mailbox, p_folder, p_uidvalidity, p_messages):
        self.ingest_calls.append((p_folder, p_uidvalidity, [m['uid'] for m in p_messages]))
        if self.fail_ingest_call == len(self.ingest_calls):
            raise RuntimeError('simulated crash')
        out = []
        for m in p_messages:
            rid = m['rfc_message_id']
            row = self.messages.get(rid)
            inserted = row is None
            if inserted:
                row = self.messages[rid] = {'is_deleted': False, 'seen': m['seen'], 'flagged': m['flagged'],
                                            'kind': m['kind'], 'subject': m['subject'], 'source': 'sync', 'uid_data': m}
            row.update(seen=m['seen'], flagged=m['flagged'], is_deleted=False)
            self.locations[(p_folder, p_uidvalidity, m['uid'])] = rid
            pend = []
            for a in m.get('attachments') or []:
                key = (rid, a['part_index'])
                existing = next((i for i, x in self.attachments.items() if (x['rid'], x['part_index']) == key), None)
                if existing is None:
                    self._att_seq += 1
                    existing = f'att-{self._att_seq}'
                    self.attachments[existing] = {'rid': rid, 'part_index': a['part_index'], 'state': 'pending', **a}
                if self.attachments[existing]['state'] == 'pending':
                    pend.append({'id': existing, 'part_index': a['part_index']})
            out.append({'uid': m['uid'], 'message_id': f'msg-{rid}', 'inserted': inserted, 'attachments': pend})
        return out

    # delivery hints (imx_10) ---------------------------------------------------
    def imx_svc_note_bounce(self, p_mailbox, p_original, p_recipient, p_status=None, p_kind='bounce_hard'):
        self.bounce_calls = getattr(self, 'bounce_calls', [])
        self.bounce_calls.append({'mailbox': p_mailbox, 'original': p_original, 'recipient': p_recipient,
                                  'status': p_status, 'kind': p_kind})
        return {'matched': 1}

    def imx_svc_check_delivery(self):
        self.delivery_checks = getattr(self, 'delivery_checks', 0) + 1
        return {'unconfirmed': 0, 'confirmed': 0}

    def imx_svc_mark_attachment(self, p_id, p_state, p_storage_path=None, p_sha256=None, p_error=None):
        a = self.attachments[p_id]
        a.update(state=p_state, storage_path=p_storage_path, sha256=p_sha256, error=p_error)

    def imx_svc_known_state(self, p_mailbox, p_folder, p_uidvalidity):
        return [{'uid': k[2], 'seen': self.messages[rid]['seen'], 'flagged': self.messages[rid]['flagged']}
                for k, rid in self.locations.items() if k[0] == p_folder and k[1] == p_uidvalidity]

    def imx_svc_mark_deleted(self, p_mailbox, p_folder, p_uidvalidity, p_uids):
        gone = 0
        for uid in p_uids:
            rid = self.locations.pop((p_folder, p_uidvalidity, uid), None)
            if rid and rid not in self.locations.values():
                self.messages[rid]['is_deleted'] = True
                gone += 1
        return gone

    def imx_svc_update_flags(self, p_mailbox, p_folder, p_uidvalidity, p_flags):
        for f in p_flags:
            rid = self.locations.get((p_folder, p_uidvalidity, f['uid']))
            if rid:
                self.messages[rid].update(seen=f['seen'], flagged=f['flagged'])
        return len(p_flags)

    # sent copies ------------------------------------------------------------------
    def imx_svc_sent_copy_candidates(self, p_mailbox, p_limit=10):
        return [c for c in self.sent_candidates if c['id'] not in self.sent_marks]

    def imx_svc_mark_sent_copy(self, p_id, p_state):
        self.sent_marks[p_id] = p_state

    # sending ------------------------------------------------------------------------
    def imx_svc_begin_send(self, p_mailbox, p_employee, p_request_id, p_msg):
        if p_request_id in self.sent_rows:
            r = self.sent_rows[p_request_id]
            return {'message_id': r['id'], 'existing': True, 'send_status': r['status']}
        mid = f'sent-{len(self.sent_rows) + 1}'
        atts = []
        for a in p_msg.get('attachments') or []:
            self._att_seq += 1
            aid = f'att-{self._att_seq}'
            self.attachments[aid] = {'rid': mid, 'state': 'pending', **a}
            atts.append({'id': aid, 'part_index': a['part_index']})
        self.sent_rows[p_request_id] = {'id': mid, 'status': 'sending', 'msg': p_msg}
        return {'message_id': mid, 'thread_id': 'thr-1', 'existing': False, 'send_status': 'sending', 'attachments': atts}

    def imx_svc_finish_send(self, p_request_id, p_status, p_error=None):
        self.finished[p_request_id] = (p_status, p_error)
        self.sent_rows[p_request_id]['status'] = p_status


class FakeImap:
    """A scripted IMAP server. folders: name -> {'role', 'uidvalidity', 'msgs': {uid: [raw, flags, idate]}, 'uidnext'}"""

    def __init__(self):
        self.folders = {}
        self.login_error = None
        self.connect_error = None
        self.log = []                 # every command, for assertions
        self.bodies_fetched = []      # uids per fetch_bodies call
        self.appended = []
        self.current = None
        self.search_all_empty = False

    # building ------------------------------------------------------------
    def add_folder(self, name, role='other', uidvalidity=1):
        self.folders[name] = {'role': role, 'uidvalidity': uidvalidity, 'msgs': {}, 'uidnext': 1}
        return self.folders[name]

    def add_msg(self, folder, raw, flags=('\\Seen',), idate='2026-11-30T10:00:00Z', uid=None):
        f = self.folders[folder]
        uid = uid or f['uidnext']
        f['msgs'][uid] = [raw, list(flags), idate]
        f['uidnext'] = max(f['uidnext'], uid + 1)
        return uid

    # interface used by mail_mirror.sync -------------------------------------------
    def __call__(self, host, port, secure, timeout, pin_ip):
        self.log.append(('factory', host, pin_ip))
        return self

    def connect(self):
        self.log.append(('connect',))
        if self.connect_error:
            raise ImapError(self.connect_error)

    def login(self, user, password):
        self.log.append(('login', user))
        if self.login_error:
            raise ImapAuthError('The server rejected the username or password.')

    def capabilities(self):
        return {'idle': True, 'uidplus': True}

    def close(self):
        self.log.append(('close',))

    def list_folders(self):
        return [{'name': n, 'display': n, 'role': f['role'], 'delimiter': '/', 'flags': []} for n, f in self.folders.items()]

    def examine(self, name):
        self.log.append(('examine', name))
        self.current = name
        f = self.folders[name]
        return {'uidvalidity': f['uidvalidity'], 'uidnext': f['uidnext'], 'exists': len(f['msgs']), 'highestmodseq': None}

    def _f(self):
        return self.folders[self.current]

    def search_all(self):
        self.log.append(('search_all',))
        return [] if self.search_all_empty else sorted(self._f()['msgs'])

    def search_since(self, since):
        self.log.append(('search_since',))
        return sorted(u for u, m in self._f()['msgs'].items() if m[2] >= since.strftime('%Y-%m-%d'))

    def search_uid_range(self, low, high='*'):
        self.log.append(('search_uid_range', low))
        uids = sorted(self._f()['msgs'])
        hit = [u for u in uids if u >= low]
        if not hit and uids:
            hit = [uids[-1]]  # the real-server quirk of "N:*"
        return hit

    def search_message_id(self, mid):
        self.log.append(('search_message_id', mid))
        needle = f'<{mid}>'.encode()
        return [u for u, m in self._f()['msgs'].items() if needle in m[0]]

    def fetch_meta(self, uids):
        f = self._f()
        return {u: {'flags': list(f['msgs'][u][1]), 'internal_date': f['msgs'][u][2], 'size': len(f['msgs'][u][0])}
                for u in uids if u in f['msgs']}

    def fetch_bodies(self, uids):
        self.bodies_fetched.append(list(uids))
        f = self._f()
        return {u: f['msgs'][u][0] for u in uids if u in f['msgs']}

    def fetch_header(self, uid):
        raw = self._f()['msgs'][uid][0]
        return raw.split(b'\r\n\r\n', 1)[0] + b'\r\n\r\n'

    def fetch_flags(self, uids):
        f = self._f()
        out = {}
        for u in uids:
            if u in f['msgs']:
                low = {x.lower() for x in f['msgs'][u][1]}
                out[u] = {'seen': '\\seen' in low, 'flagged': '\\flagged' in low}
        return out

    def append(self, name, raw, flags='\\Seen'):
        self.log.append(('append', name))
        self.appended.append((name, raw, flags))


def make_deps(db: FakeDb, imap: FakeImap, **cfg_overrides) -> Deps:
    return Deps(db, imap_factory=imap, decrypt_fn=lambda t: 'secret-pass-123', resolve=lambda h: '203.0.113.7',
                sleep=lambda s: None, cfg=make_cfg(**cfg_overrides))
