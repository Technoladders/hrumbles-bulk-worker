"""
tests/test_mail_mirror_oauth.py
Gmail / Outlook mailboxes (imx_09): sync through fake Gmail API / Graph clients against the fake Supabase,
sending through them, the token source and the HTTP error handling. No network.

Run:
    python -m unittest tests.test_mail_mirror_oauth -v
"""
import base64
import copy
import email
import unittest
from email import policy

from mail_mirror import providers
from mail_mirror.oauth_token import TokenReauth, TokenSource, TokenUnavailable
from mail_mirror.providers import CursorGone, ProviderAuthError, ProviderError, gmail_uid, graph_uid
from mail_mirror.send import send_message
from mail_mirror.sync import Deps, sync_mailbox
from tests.mail_mirror_fakes import FakeDb, make_cfg, raw_mail


class Tokens:
    def __init__(self, reauth=False):
        self.reauth = reauth
        self.invalidated = []

    def get(self, mailbox_id):
        if self.reauth:
            raise TokenReauth('Reconnect the account in Settings > Email.')
        return 'tok'

    def invalidate(self, mailbox_id):
        self.invalidated.append(mailbox_id)


class OAuthDb(FakeDb):
    def __init__(self, provider):
        super().__init__()
        self.mailbox.update(provider=provider, password_enc=None, sxr_mailbox_id='sxr-1', email='owner@a.test',
                            imap_host='gmail.googleapis.com', smtp_host='gmail.googleapis.com')
        self.rfc_updates = []

    def imx_svc_upsert_folders(self, p_mailbox, p_folders):
        rows = super().imx_svc_upsert_folders(p_mailbox, p_folders)
        for f in self.folders.values():
            f.setdefault('sync_cursor', None)
            f.setdefault('backfill_token', None)
        return copy.deepcopy(list(self.folders.values()))

    def imx_svc_set_rfc_message_id(self, p_message, p_rfc):
        self.rfc_updates.append((p_message, p_rfc))
        return True


class FakeGmail:
    """labels: message id -> set of labels; ids grow with time like real Gmail ids."""

    def __init__(self):
        self.msgs = {}          # id -> {'raw', 'labels', 'ms'}
        self.history_id = 100
        self.history_log = []   # (history id, kind, msg id)
        self.calls = []
        self.gone_history = False
        self.sent = []

    def add(self, mid, raw, labels=('INBOX',), ms=1796119200000, record=True):
        self.msgs[mid] = {'raw': raw, 'labels': set(labels), 'ms': ms}
        if record:
            self.history_id += 1
            self.history_log.append((self.history_id, 'messagesAdded', mid, set(labels)))

    def relabel(self, mid, add=(), remove=()):
        self.msgs[mid]['labels'] |= set(add)
        self.msgs[mid]['labels'] -= set(remove)
        self.history_id += 1
        self.history_log.append((self.history_id, 'labelsAdded' if add else 'labelsRemoved', mid, set(add) | set(remove)))

    def delete(self, mid):
        labels = self.msgs.pop(mid)['labels']
        self.history_id += 1
        self.history_log.append((self.history_id, 'messagesDeleted', mid, labels))

    # API
    def profile(self):
        return {'historyId': str(self.history_id)}

    def list_ids(self, label, after_epoch, page_token, page_size=25):
        self.calls.append(('list', label, page_token))
        ids = sorted([m for m, v in self.msgs.items() if label in v['labels'] and v['ms'] / 1000 >= (after_epoch or 0)],
                     key=lambda m: -int(m, 16))
        start = int(page_token or 0)
        page = ids[start:start + page_size]
        nxt = str(start + page_size) if start + page_size < len(ids) else None
        return page, nxt

    def history(self, start_id, label, page_token=None):
        self.calls.append(('history', start_id))
        if self.gone_history:
            raise CursorGone()
        # like Gmail's labelId filter: records of messages that carry (or just lost) the label
        recs = [{'id': str(h), kind: [{'message': {'id': mid}}]}
                for h, kind, mid, labels in self.history_log
                if h > int(start_id) and (label in labels or label in (self.msgs.get(mid) or {}).get('labels', set()))]
        return {'history': recs, 'historyId': str(self.history_id)}

    def minimal(self, mid):
        m = self.msgs.get(mid)
        return None if m is None else {'id': mid, 'labelIds': sorted(m['labels'])}

    def raw(self, mid):
        self.calls.append(('raw', mid))
        m = self.msgs.get(mid)
        if m is None:
            return None
        return {'raw': m['raw'], 'labelIds': sorted(m['labels']), 'internalDate': str(m['ms']), 'sizeEstimate': len(m['raw'])}

    def send(self, raw):
        self.sent.append(raw)
        return {'id': 'aaa1', 'threadId': 't1'}

    def message_id_header(self, mid):
        return '<CAGmail-real@mail.gmail.com>'


class FakeGraph:
    def __init__(self):
        self.pages = {}         # url -> (items, next, delta)
        self.raws = {}
        self.calls = []
        self.sent = []
        self.gone = False
        self.reject_filter = False

    def first_delta_url(self, folder, since_iso, use_filter=True):
        return f'delta:{folder}:{"filter" if use_filter else "all"}'

    def delta(self, url):
        self.calls.append(('delta', url))
        if self.gone:
            raise CursorGone()
        if self.reject_filter and url.endswith(':filter'):
            raise ProviderError(400, 'filter not supported')
        return self.pages.get(url, ([], None, url + ':d'))

    def raw(self, mid):
        self.calls.append(('raw', mid))
        return self.raws.get(mid)

    def send(self, raw):
        self.sent.append(raw)
        return {}


def deps_for(db, api, tokens=None, **cfg):
    return Deps(db, sleep=lambda s: None, cfg=make_cfg(**cfg), tokens=tokens or Tokens(),
                gmail_factory=lambda tok, mid: api, graph_factory=lambda tok, mid: api)


def gid(n):
    return format(0x18c0000000000000 + n, 'x')


class GmailSync(unittest.TestCase):
    def setUp(self):
        self.db = OAuthDb('gmail')
        self.g = FakeGmail()
        for i in range(1, 4):
            self.g.add(gid(i), raw_mail(f'g{i}@x', subject=f'Mail {i}'), labels=('INBOX', 'UNREAD') if i == 3 else ('INBOX',), record=False)
        self.g.add(gid(9), raw_mail('s1@x', frm='owner@a.test', to='c@c.test'), labels=('SENT',), record=False)
        self.deps = deps_for(self.db, self.g)

    def test_first_sync_backfills_inbox_and_sent_read_only(self):
        res = sync_mailbox('mbx-1', self.deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(sorted(self.db.messages), ['g1@x', 'g2@x', 'g3@x', 's1@x'])
        self.assertFalse(self.db.messages['g3@x']['seen'])
        self.assertTrue(self.db.messages['g1@x']['seen'])
        inbox = self.db.folders['INBOX']
        self.assertEqual((inbox['backfill_state'], inbox['sync_cursor'], inbox['uidvalidity']), ('done', '100', 1))
        self.assertIn(('INBOX', 1, gmail_uid(gid(1))), self.db.locations)
        self.assertEqual(self.db.folders['SENT']['backfill_state'], 'done')
        self.assertEqual(self.db.polls[-1][1], {'provider': 'gmail'})
        self.assertFalse(any(c[0] == 'send' for c in self.g.calls))

    def test_live_pass_follows_new_mail_reads_stars_and_removals(self):
        sync_mailbox('mbx-1', self.deps)
        self.g.add(gid(20), raw_mail('new@x', subject='New'), labels=('INBOX', 'UNREAD'))
        self.g.relabel(gid(3), remove=('UNREAD',))
        self.g.relabel(gid(1), add=('STARRED',))
        self.g.relabel(gid(2), remove=('INBOX',))     # archived in Gmail: leaves the Inbox folder
        self.g.delete(gid(9))
        fetched_before = len([c for c in self.g.calls if c[0] == 'raw'])
        res = sync_mailbox('mbx-1', self.deps, force=True)
        self.assertEqual(res['status'], 'ok')
        self.assertIn('new@x', self.db.messages)
        self.assertTrue(self.db.messages['g3@x']['seen'])
        self.assertTrue(self.db.messages['g1@x']['flagged'])
        self.assertNotIn(('INBOX', 1, gmail_uid(gid(2))), self.db.locations)
        self.assertEqual(self.db.folders['INBOX']['sync_cursor'], str(self.g.history_id))
        raws = [c for c in self.g.calls if c[0] == 'raw'][fetched_before:]
        self.assertEqual(raws, [('raw', gid(20))])      # only the new message is downloaded

    def test_lost_history_id_rescans_recent_mail(self):
        sync_mailbox('mbx-1', self.deps)
        self.g.gone_history = True
        import time
        self.g.add(gid(30), raw_mail('late@x'), labels=('INBOX',), ms=int(time.time() * 1000) - 3600_000)
        res = sync_mailbox('mbx-1', self.deps, force=True)
        self.assertEqual(res['status'], 'ok')
        self.assertIn('late@x', self.db.messages)
        self.assertEqual(self.db.folders['INBOX']['sync_cursor'], str(self.g.history_id))

    def test_backfill_resumes_from_page_token(self):
        for i in range(40, 70):
            self.g.add(gid(i), raw_mail(f'b{i}@x'), record=False)
        deps = deps_for(self.db, self.g, MESSAGES_PER_TICK=10, OAUTH_PAGE_SIZE=5)
        res = sync_mailbox('mbx-1', deps)
        self.assertTrue(res['more'])
        inbox = self.db.folders['INBOX']
        self.assertEqual(inbox['backfill_state'], 'running')
        self.assertIsNotNone(inbox['backfill_token'])
        for _ in range(10):
            sync_mailbox('mbx-1', deps)
        self.assertEqual(self.db.folders['INBOX']['backfill_state'], 'done')
        self.assertEqual(len([m for m in self.db.messages if m.startswith('b')]), 30)

    def test_revoked_account_needs_reconnect(self):
        deps = deps_for(self.db, self.g, tokens=Tokens(reauth=True))
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'reauth_required')
        self.assertEqual(self.db.status_calls[-1][0], 'reauth_required')
        self.assertIn('Settings > Email', self.db.status_calls[-1][1])

    def test_missing_permission_is_a_reconnect_not_a_crash(self):
        def boom(*a, **k):
            raise ProviderAuthError(403, 'Request had insufficient authentication scopes.')
        self.g.profile = boom
        res = sync_mailbox('mbx-1', self.deps)
        self.assertEqual(res['status'], 'reauth_required')

    def test_kill_switch(self):
        deps = deps_for(self.db, self.g, OAUTH_ENABLED=False)
        self.assertEqual(sync_mailbox('mbx-1', deps)['reason'], 'oauth_disabled')
        self.assertEqual(self.db.messages, {})

    def test_imap_rows_still_use_imap(self):
        db = FakeDb()                      # provider missing = imap
        deps = deps_for(db, self.g)
        deps.imap_factory = lambda *a: (_ for _ in ()).throw(RuntimeError('imap used'))
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'error')   # it went down the IMAP path, not the Gmail one
        self.assertEqual(self.g.calls, [])


class GraphSync(unittest.TestCase):
    def setUp(self):
        self.db = OAuthDb('microsoft')
        self.ms = FakeGraph()
        self.ms.raws = {'A': raw_mail('a@x', subject='A'), 'B': raw_mail('b@x', subject='B'),
                        'S': raw_mail('s@x', frm='owner@a.test')}
        self.ms.pages = {
            'delta:Inbox:filter': ([{'id': 'A', 'isRead': True, 'receivedDateTime': '2026-12-01T10:00:00Z'}], 'next:inbox:2', None),
            'next:inbox:2': ([{'id': 'B', 'isRead': False, 'flag': {'flagStatus': 'flagged'}, 'receivedDateTime': '2026-12-02T10:00:00Z'}],
                             None, 'dl:inbox:1'),
            'delta:Sent Items:filter': ([{'id': 'S', 'isRead': True, 'receivedDateTime': '2026-12-02T11:00:00Z'}], None, 'dl:sent:1'),
        }
        self.deps = deps_for(self.db, self.ms)

    def test_first_sync_pages_through_delta(self):
        res = sync_mailbox('mbx-1', self.deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(sorted(self.db.messages), ['a@x', 'b@x', 's@x'])
        self.assertTrue(self.db.messages['b@x']['flagged'])
        self.assertFalse(self.db.messages['b@x']['seen'])
        self.assertEqual(self.db.folders['Inbox']['sync_cursor'], 'dl:inbox:1')
        self.assertEqual(self.db.folders['Inbox']['backfill_state'], 'done')
        self.assertIn(('Inbox', 1, graph_uid('A')), self.db.locations)

    def test_delta_changes_reads_and_removals(self):
        sync_mailbox('mbx-1', self.deps)
        self.ms.raws['C'] = raw_mail('c@x')
        self.ms.pages['dl:inbox:1'] = ([
            {'id': 'A', '@removed': {'reason': 'deleted'}},
            {'id': 'B', 'isRead': True, 'flag': {'flagStatus': 'notFlagged'}, 'receivedDateTime': '2026-12-02T10:00:00Z'},
            {'id': 'C', 'isRead': False, 'receivedDateTime': '2026-12-03T10:00:00Z'},
        ], None, 'dl:inbox:2')
        sync_mailbox('mbx-1', self.deps, force=True)
        self.assertTrue(self.db.messages['a@x']['is_deleted'])
        self.assertTrue(self.db.messages['b@x']['seen'])
        self.assertFalse(self.db.messages['b@x']['flagged'])
        self.assertIn('c@x', self.db.messages)
        self.assertEqual(self.db.folders['Inbox']['sync_cursor'], 'dl:inbox:2')
        self.assertEqual([c for c in self.ms.calls if c == ('raw', 'B')], [('raw', 'B')])  # B not downloaded again

    def test_expired_delta_starts_again_without_redownloading(self):
        sync_mailbox('mbx-1', self.deps)
        self.ms.gone = True
        sync_mailbox('mbx-1', self.deps, force=True)
        self.assertIsNone(self.db.folders['Inbox']['sync_cursor'])
        self.ms.gone = False
        before = len([c for c in self.ms.calls if c[0] == 'raw'])
        sync_mailbox('mbx-1', self.deps, force=True)
        self.assertEqual(len([c for c in self.ms.calls if c[0] == 'raw']), before)
        self.assertEqual(self.db.folders['Inbox']['sync_cursor'], 'dl:inbox:1')

    def test_server_without_date_filter_falls_back_and_filters_itself(self):
        self.ms.reject_filter = True
        self.ms.raws['OLD'] = raw_mail('old@x')
        self.ms.pages['delta:Inbox:all'] = ([
            {'id': 'OLD', 'isRead': True, 'receivedDateTime': '2020-01-01T00:00:00Z'},
            {'id': 'A', 'isRead': True, 'receivedDateTime': '2026-12-01T10:00:00Z'}], None, 'dl:all')
        self.ms.pages['delta:Sent Items:all'] = ([], None, 'dl:sent')
        sync_mailbox('mbx-1', self.deps)
        self.assertIn('a@x', self.db.messages)
        self.assertNotIn('old@x', self.db.messages)


class OAuthSend(unittest.TestCase):
    payload = {'requestId': 'req-oauth-123456', 'to': ['c@c.test'], 'cc': [], 'bcc': ['boss@a.test'],
               'subject': 'Hello', 'bodyText': 'Hi there'}

    def test_gmail_send_keeps_bcc_header_and_fixes_message_id(self):
        db, g = OAuthDb('gmail'), FakeGmail()
        r = send_message(deps_for(db, g), db.mailbox, 'emp-1', dict(self.payload), [])
        self.assertEqual(r['send_status'], 'sent')
        msg = email.message_from_bytes(g.sent[0], policy=policy.default)
        self.assertEqual(msg['Bcc'], 'boss@a.test')         # Gmail delivers to it and strips it
        self.assertEqual(db.finished['req-oauth-123456'][0], 'sent')
        self.assertEqual(db.rfc_updates, [('sent-1', 'CAGmail-real@mail.gmail.com')])

    def test_outlook_send(self):
        db, ms = OAuthDb('microsoft'), FakeGraph()
        r = send_message(deps_for(db, ms), db.mailbox, 'emp-1', dict(self.payload), [])
        self.assertEqual(r['send_status'], 'sent')
        self.assertEqual(len(ms.sent), 1)
        self.assertEqual(db.rfc_updates, [])

    def test_send_needing_reconnect_fails_cleanly(self):
        db, g = OAuthDb('gmail'), FakeGmail()

        def boom(raw):
            raise ProviderAuthError(403, 'insufficient scopes')
        g.send = boom
        r = send_message(deps_for(db, g), db.mailbox, 'emp-1', dict(self.payload), [])
        self.assertEqual(r['send_status'], 'failed')
        self.assertIn('Reconnect', r['error'])

    def test_server_error_after_handing_over_is_indeterminate(self):
        db, g = OAuthDb('microsoft'), FakeGraph()

        def boom(raw):
            raise ProviderError(503, 'unavailable')
        g.send = boom
        r = send_message(deps_for(db, g), db.mailbox, 'emp-1', dict(self.payload), [])
        self.assertEqual(r['send_status'], 'indeterminate')


# ---------------------------------------------------------------------------
# HTTP layer and token source
# ---------------------------------------------------------------------------

class Resp:
    def __init__(self, status, body=None, content=None, headers=None):
        self.status_code = status
        self._body = body
        self.content = content if content is not None else (b'{}' if body is not None else b'')
        self.headers = headers or {}

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, **kw):
        self.requests.append((method, url, kw))
        return self.responses.pop(0)

    def post(self, url, **kw):
        self.requests.append(('POST', url, kw))
        return self.responses.pop(0)


class CountingTokens(Tokens):
    def __init__(self):
        super().__init__()
        self.n = 0

    def get(self, mailbox_id):
        self.n += 1
        return f'tok{self.n}'


class Http(unittest.TestCase):
    def test_401_gets_a_fresh_token_once(self):
        tok = CountingTokens()
        s = Session([Resp(401, {'error': {'message': 'expired'}}), Resp(200, {'historyId': '5'})])
        api = providers.GmailApi(tok, 'm1', session=s, sleep=lambda x: None)
        self.assertEqual(api.profile(), {'historyId': '5'})
        self.assertEqual(tok.invalidated, ['m1'])
        self.assertEqual(s.requests[1][2]['headers']['Authorization'], 'Bearer tok2')

    def test_401_twice_means_reconnect(self):
        s = Session([Resp(401, {'error': {'message': 'revoked'}}), Resp(401, {'error': {'message': 'revoked'}})])
        api = providers.GmailApi(CountingTokens(), 'm1', session=s, sleep=lambda x: None)
        with self.assertRaises(ProviderAuthError):
            api.profile()

    def test_missing_scope_means_reconnect(self):
        s = Session([Resp(403, {'error': {'message': 'Request had insufficient authentication scopes.',
                                          'errors': [{'reason': 'insufficientPermissions'}]}})])
        with self.assertRaises(ProviderAuthError):
            providers.GmailApi(Tokens(), 'm1', session=s, sleep=lambda x: None).profile()

    def test_rate_limit_is_retried(self):
        s = Session([Resp(429, {'error': {'message': 'slow down'}}, headers={'Retry-After': '1'}), Resp(200, {'historyId': '7'})])
        self.assertEqual(providers.GmailApi(Tokens(), 'm1', session=s, sleep=lambda x: None).profile()['historyId'], '7')

    def test_gmail_history_404_is_cursor_gone(self):
        s = Session([Resp(404, {'error': {'message': 'Requested entity was not found.'}})])
        with self.assertRaises(CursorGone):
            providers.GmailApi(Tokens(), 'm1', session=s, sleep=lambda x: None).history('1', 'INBOX')

    def test_gmail_raw_decodes_and_only_reads(self):
        raw = raw_mail('r@x')
        body = {'raw': base64.urlsafe_b64encode(raw).decode().rstrip('='), 'labelIds': ['INBOX'], 'internalDate': '1'}
        s = Session([Resp(200, body)])
        d = providers.GmailApi(Tokens(), 'm1', session=s, sleep=lambda x: None).raw('abc')
        self.assertEqual(d['raw'], raw)
        self.assertEqual(s.requests[0][0], 'GET')

    def test_graph_delta_gone(self):
        s = Session([Resp(410, {'error': {'code': 'SyncStateNotFound', 'message': 'gone'}})])
        with self.assertRaises(CursorGone):
            providers.GraphApi(Tokens(), 'm1', session=s, sleep=lambda x: None).delta('https://x')

    def test_graph_uses_immutable_ids(self):
        s = Session([Resp(200, {'value': [], '@odata.deltaLink': 'dl'})])
        api = providers.GraphApi(Tokens(), 'm1', session=s, sleep=lambda x: None)
        api.delta(api.first_delta_url('Inbox', '2026-06-01T00:00:00Z'))
        self.assertIn('ImmutableId', s.requests[0][2]['headers']['Prefer'])
        self.assertIn('mailFolders/inbox/messages/delta', s.requests[0][1])

    def test_uids_fit_bigint_and_are_stable(self):
        self.assertLess(gmail_uid('ffffffffffffffff'), 2 ** 63)
        self.assertEqual(graph_uid('AAMkAD=='), graph_uid('AAMkAD=='))
        self.assertLess(graph_uid('x' * 300), 2 ** 63)


class TokenSourceTests(unittest.TestCase):
    def test_caches_until_close_to_expiry(self):
        now = [1000.0]
        s = Session([Resp(200, {'access_token': 'a1', 'expires_at': '1970-01-01T01:00:00Z', 'provider': 'gmail'}),
                     Resp(200, {'access_token': 'a2', 'expires_at': '1970-01-01T02:00:00Z', 'provider': 'gmail'})])
        ts = TokenSource(url='https://fn', key_fn=lambda: 'svc', session=s, clock=lambda: now[0])
        self.assertEqual(ts.get('m'), 'a1')
        self.assertEqual(ts.get('m'), 'a1')
        self.assertEqual(len(s.requests), 1)
        self.assertEqual(s.requests[0][2]['headers']['Authorization'], 'Bearer svc')
        now[0] = 3600 - 60                     # inside the 2 minute margin
        self.assertEqual(ts.get('m'), 'a2')

    def test_reauth_and_unavailable(self):
        ts = TokenSource(url='https://fn', key_fn=lambda: 'svc', session=Session([Resp(410, {'reauth': True, 'error': 'x'})]))
        with self.assertRaises(TokenReauth):
            ts.get('m')
        ts = TokenSource(url='https://fn', key_fn=lambda: 'svc', session=Session([Resp(503, {'error': 'busy'})]))
        with self.assertRaises(TokenUnavailable):
            ts.get('m')


if __name__ == '__main__':
    unittest.main()
