"""
tests/test_mail_mirror_routes.py
/api/mail-mirror: bearer auth (401 / 403), input validation, SSRF refusal,
connect / test / disconnect / resync / send / attachment signing + download.

Run:
    python -m unittest tests.test_mail_mirror_routes -v
"""
import io
import json
import smtplib
import time
import unittest
from unittest import mock

import jwt
from flask import Flask

from mail_mirror import auth, routes, settings, worker
from mail_mirror.crypto_utils import decrypt
from mail_mirror.validate import resolve_public
from tests.mail_mirror_fakes import FakeDb, FakeImap, make_deps, raw_mail
from tests.test_mail_mirror_send import FakeSmtp

SECRET = 's3cret-for-tests-only-0123456789abcdef'
UID = '00000000-0000-4000-8000-0000000000e1'
MBX = '22222222-2222-4222-8222-222222222222'
ATT = '33333333-3333-4333-8333-333333333333'


def token(sub=UID, exp=60):
    return jwt.encode({'sub': sub, 'exp': int(time.time()) + exp}, SECRET, algorithm='HS256')


class RouteDb(FakeDb):
    def __init__(self):
        super().__init__()
        self.access = {'ok': True, 'organization_id': 'org-1', 'is_admin': False}
        self.owner_ok = True
        self.attachment_rows = []
        self.upserts = []
        self.upsert_error = None
        self.disconnect_result = {'paths': ['org-1/x/y/a-file.pdf'], 'deleted': True}
        self.disconnect_error = None

    def imx_svc_employee_access(self, p_employee):
        return self.access

    def imx_svc_authorize(self, p_employee, p_mailbox, p_need):
        return self.owner_ok

    def imx_svc_upsert_mailbox(self, **kw):
        if self.upsert_error:
            raise Exception(self.upsert_error)
        self.upserts.append(kw)
        return {'mailbox_id': MBX, 'created': True}

    def imx_svc_disconnect(self, p_mailbox, p_employee, p_delete_data):
        if self.disconnect_error:
            raise Exception(self.disconnect_error)
        self.disconnect_args = (p_mailbox, p_employee, p_delete_data)
        return self.disconnect_result

    def imx_svc_attachment_access(self, p_employee, p_ids):
        return [r for r in self.attachment_rows if r['id'] in p_ids]


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        auth.clear_caches()
        routes.reset_rate_limits()
        worker._force.clear()
        self.db, self.imap = RouteDb(), FakeImap()
        self.imap.add_folder('INBOX', 'inbox')
        self.imap.add_folder('Sent Items', 'sent')
        self.imap.add_folder('Trash', 'trash')
        self.smtp = FakeSmtp()
        self.deps = make_deps(self.db, self.imap)
        self.deps.smtp_factory = self.smtp.factory
        routes._deps_obj = self.deps
        self.patches = [
            mock.patch.object(settings, 'SUPABASE_JWT_SECRET', SECRET),
            mock.patch.object(auth.settings, 'SUPABASE_JWT_SECRET', SECRET),
            mock.patch.object(settings, 'ENCRYPTION_KEY_HEX', '11' * 32),
            mock.patch.object(auth, 'get_supabase', lambda: self.db),
        ]
        for p in self.patches:
            p.start()
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        self.client = app.test_client()
        self.h = {'Authorization': f'Bearer {token()}'}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        routes._deps_obj = None

    def post(self, path, body=None, headers=None, **kw):
        return self.client.post('/api/mail-mirror' + path, json=body, headers=self.h if headers is None else headers, **kw)

    good = {'email': 'olive@a.test', 'password': 'Sup3r-secret-pw!', 'displayName': 'Olive'}


class Auth(RouteTestCase):
    ROUTES = [('POST', '/mailboxes/test'), ('POST', '/mailboxes'), ('DELETE', f'/mailboxes/{MBX}'),
              ('POST', f'/mailboxes/{MBX}/resync'), ('POST', '/send'), ('POST', '/attachments/sign'),
              ('GET', f'/attachments/{ATT}/download')]

    def call(self, method, path, headers):
        return self.client.open('/api/mail-mirror' + path, method=method, headers=headers, json={})

    def test_no_or_bad_token_is_401_on_every_route(self):
        bad = [{}, {'Authorization': 'Basic abc'}, {'Authorization': 'Bearer '}, {'Authorization': 'Bearer garbage'},
               {'Authorization': f'Bearer {token(exp=-10)}'},
               {'Authorization': 'Bearer ' + jwt.encode({'sub': UID, 'exp': int(time.time()) + 60}, 'other-secret-0123456789abcdefghijkl', algorithm='HS256')}]
        for method, path in self.ROUTES:
            for h in bad:
                r = self.call(method, path, h)
                self.assertEqual(r.status_code, 401, (method, path, h))
                self.assertFalse(r.get_json()['success'])

    def test_signed_in_but_not_allowed_is_403_on_every_route(self):
        self.db.access = {'ok': False, 'reason': 'org_disabled'}
        for method, path in self.ROUTES:
            r = self.call(method, path, self.h)
            self.assertEqual(r.status_code, 403, (method, path))
            self.assertEqual(r.get_json(), {'success': False, 'error': 'no_access'})
        auth.clear_caches()
        self.db.access = {'ok': False, 'reason': 'no_employee'}
        self.assertEqual(self.call('POST', '/mailboxes/test', self.h).status_code, 403)

    def test_access_is_cached_for_a_minute(self):
        self.post('/mailboxes/test', {})
        self.post('/mailboxes/test', {})
        self.assertEqual(len(self.db.called('imx_svc_employee_access')), 1)
        self.assertEqual(self.db.called('imx_svc_employee_access')[0], {'p_employee': UID})


class TestAndConnect(RouteTestCase):
    def test_test_endpoint_reports_imap_and_smtp_without_saving_or_echoing_the_password(self):
        r = self.post('/mailboxes/test', self.good)
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertTrue(j['success'] and j['ok'])
        self.assertTrue(j['imap']['ok'] and j['smtp']['ok'])
        self.assertEqual(j['imap']['folders'], [{'name': 'INBOX', 'role': 'inbox'}, {'name': 'Sent Items', 'role': 'sent'}, {'name': 'Trash', 'role': 'trash'}])
        self.assertTrue(j['imap']['capabilities']['idle'])
        self.assertNotIn('Sup3r-secret-pw', r.get_data(as_text=True))
        self.assertEqual(self.db.upserts, [])
        self.assertEqual(self.smtp.data_sent, [])                  # login only, no mail
        self.assertIn(('factory', 'imap.secureserver.net', '203.0.113.7'), self.imap.log)  # GoDaddy default, pinned IP
        self.assertNotIn('Sup3r-secret-pw', repr(self.db.calls))

    def test_wrong_password_gives_the_friendly_hint(self):
        self.imap.login_error = True
        self.smtp.s['login_error'] = smtplib.SMTPAuthenticationError(535, b'no')
        j = self.post('/mailboxes/test', self.good).get_json()
        self.assertFalse(j['ok'])
        self.assertIn('Enable Titan on other apps', j['imap']['error'])
        self.assertFalse(j['smtp']['ok'])
        self.assertNotIn('Sup3r', json.dumps(j))

    def test_validation_errors_are_400(self):
        for body in ({}, {'email': 'nope', 'password': 'x'}, {'email': 'a@b.co'}, {'email': 'a@b.co', 'password': 'x' * 1025},
                     {'email': 'a@b.co', 'password': 'x', 'imapPort': 70000}, {'email': 'a@b.co', 'password': 'x', 'imapHost': 'bad host'},
                     {'email': 'a@b.co', 'password': 'x', 'smtpHost': 'a/b'}):
            r = self.post('/mailboxes/test', body)
            self.assertEqual(r.status_code, 400, body)
            self.assertFalse(r.get_json()['success'])
        self.assertEqual(self.imap.log, [])

    def test_private_and_loopback_hosts_are_refused_before_any_connection(self):
        self.deps.resolve = resolve_public  # the real check, not the test double
        for host in ('127.0.0.1', '10.0.0.5', '192.168.1.10', '169.254.169.254', '172.16.0.1', '100.64.0.1'):
            j = self.post('/mailboxes/test', {**self.good, 'imapHost': host, 'smtpHost': host}).get_json()
            self.assertFalse(j['imap']['ok'], host)
            self.assertFalse(j['smtp']['ok'], host)
            self.assertIn('not allowed', j['imap']['error'])
        self.assertEqual(self.post('/mailboxes/test', {**self.good, 'imapHost': '::1'}).status_code, 400)  # not even a valid host name
        self.assertEqual(self.imap.log, [])
        self.assertEqual(self.smtp.events, [])
        r = self.post('/mailboxes', {**self.good, 'imapHost': '127.0.0.1'})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.upserts, [])

    def test_connect_encrypts_the_password_and_registers_folders(self):
        r = self.post('/mailboxes', self.good)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json(), {'success': True, 'mailboxId': MBX, 'created': True})
        up = self.db.upserts[0]
        self.assertEqual((up['p_employee'], up['p_email'], up['p_username'], up['p_display_name']), (UID, 'olive@a.test', 'olive@a.test', 'Olive'))
        self.assertEqual((up['p_imap_host'], up['p_imap_port'], up['p_imap_secure'], up['p_smtp_host'], up['p_smtp_port'], up['p_smtp_secure']),
                         ('imap.secureserver.net', 993, True, 'smtpout.secureserver.net', 465, True))
        self.assertTrue(up['p_password_enc'].startswith('v1.'))
        self.assertNotIn('Sup3r', up['p_password_enc'])
        self.assertEqual(decrypt(up['p_password_enc'], '11' * 32), 'Sup3r-secret-pw!')
        self.assertNotIn('Sup3r', repr(self.db.calls).replace(up['p_password_enc'], ''))
        folders = self.db.called('imx_svc_upsert_folders')[0]
        self.assertEqual(folders['p_mailbox'], MBX)
        self.assertEqual([f['role'] for f in folders['p_folders']], ['inbox', 'sent', 'trash'])

    def test_connect_with_bad_credentials_saves_nothing(self):
        self.imap.login_error = True
        r = self.post('/mailboxes', self.good)
        self.assertEqual(r.status_code, 400)
        self.assertIn('Titan', r.get_json()['error'])
        self.assertEqual(self.db.upserts, [])
        self.assertNotIn('Sup3r', r.get_data(as_text=True))

    def test_connect_conflict_and_disabled(self):
        self.db.upsert_error = 'imx_mailbox_owned_by_another_user'
        self.assertEqual(self.post('/mailboxes', self.good).status_code, 409)
        self.db.upsert_error = 'imx_not_enabled'
        self.assertEqual(self.post('/mailboxes', self.good).status_code, 403)

    def test_missing_encryption_key_is_a_503_not_a_leak(self):
        with mock.patch.object(settings, 'ENCRYPTION_KEY_HEX', ''):
            r = self.post('/mailboxes', self.good)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(self.db.upserts, [])

    def test_rate_limit_is_ten_attempts_per_user(self):
        for i in range(10):
            self.assertEqual(self.post('/mailboxes/test', self.good).status_code, 200, i)
        r = self.post('/mailboxes/test', self.good)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.post('/mailboxes', self.good).status_code, 429)       # shared budget
        other = {'Authorization': f'Bearer {token(sub="00000000-0000-4000-8000-0000000000e9")}'}
        self.assertEqual(self.post('/mailboxes/test', self.good, headers=other).status_code, 200)


class DisconnectAndResync(RouteTestCase):
    def test_disconnect_with_data_removes_files(self):
        self.db.storage.files['org-1/x/y/a-file.pdf'] = (b'x', {})
        r = self.client.delete(f'/api/mail-mirror/mailboxes/{MBX}?deleteData=true', headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.disconnect_args, (MBX, UID, True))
        self.assertNotIn('org-1/x/y/a-file.pdf', self.db.storage.files)
        self.assertTrue(r.get_json()['deleted'])

    def test_disconnect_keeps_data_by_default(self):
        self.db.storage.files['org-1/x/y/a-file.pdf'] = (b'x', {})
        self.db.disconnect_result = {'paths': ['org-1/x/y/a-file.pdf'], 'deleted': False}
        r = self.client.delete(f'/api/mail-mirror/mailboxes/{MBX}', headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.disconnect_args, (MBX, UID, False))
        self.assertIn('org-1/x/y/a-file.pdf', self.db.storage.files)

    def test_disconnect_errors(self):
        self.db.disconnect_error = 'imx_not_owner'
        self.assertEqual(self.client.delete(f'/api/mail-mirror/mailboxes/{MBX}', headers=self.h).status_code, 403)
        self.db.disconnect_error = 'imx_mailbox_not_found'
        self.assertEqual(self.client.delete(f'/api/mail-mirror/mailboxes/{MBX}', headers=self.h).status_code, 404)
        self.assertEqual(self.client.delete('/api/mail-mirror/mailboxes/not-a-uuid', headers=self.h).status_code, 400)

    def test_resync_owner_only(self):
        self.db.owner_ok = False
        self.assertEqual(self.post(f'/mailboxes/{MBX}/resync', {}).status_code, 403)
        self.assertNotIn(MBX, worker._force)
        self.db.owner_ok = True
        self.assertEqual(self.post(f'/mailboxes/{MBX}/resync', {}).status_code, 200)
        self.assertIn(MBX, worker._force)
        self.assertEqual(self.post('/mailboxes/xyz/resync', {}).status_code, 400)


class Send(RouteTestCase):
    def send(self, payload, files=()):
        data = {'payload': json.dumps(payload)}
        if files:
            data['files'] = [(io.BytesIO(b), n) for n, b in files]
        return self.client.post('/api/mail-mirror/send', data=data, headers=self.h, content_type='multipart/form-data')

    def body(self, **kw):
        p = {'mailboxId': MBX, 'requestId': 'req-route-0001', 'to': ['cand@c.test'], 'subject': 'Hello', 'bodyHtml': '<p>Hi</p>'}
        p.update(kw)
        return p

    def setUp(self):
        super().setUp()
        self.db.mailbox['id'] = MBX

    def test_send_multipart_with_files(self):
        self.db.tables['imx_messages'] = [{'id': 'sent-1', 'thread_id': 'thr-1', 'error': None}]
        r = self.send(self.body(), files=[('cv.pdf', b'%PDF')])
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json(), {'success': True, 'messageId': 'sent-1', 'threadId': 'thr-1', 'sendStatus': 'sent'})
        self.assertEqual(len(self.smtp.data_sent), 1)
        self.assertEqual(self.db.called('imx_svc_authorize')[0]['p_need'], 'owner')

    def test_non_owner_cannot_send(self):
        self.db.owner_ok = False
        r = self.send(self.body())
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.smtp.data_sent, [])

    def test_failed_and_indeterminate_are_reported_not_hidden(self):
        self.smtp.s['body_error'] = TimeoutError('slow')
        j = self.send(self.body()).get_json()
        self.assertFalse(j['success'])
        self.assertEqual(j['sendStatus'], 'indeterminate')
        self.assertTrue(j['messageId'])
        self.assertIn('may or may not', j['error'])

    def test_bad_requests(self):
        self.assertEqual(self.client.post('/api/mail-mirror/send', data={}, headers=self.h, content_type='multipart/form-data').status_code, 400)
        self.assertEqual(self.client.post('/api/mail-mirror/send', data={'payload': 'not json'}, headers=self.h, content_type='multipart/form-data').status_code, 400)
        self.assertEqual(self.send(self.body(to=[])).status_code, 400)
        self.assertEqual(self.send(self.body(mailboxId='nope')).status_code, 400)

    def test_disconnected_mailbox_is_409(self):
        self.db.mailbox['status'] = 'reauth_required'
        self.assertEqual(self.send(self.body()).status_code, 409)


class Attachments(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.db.attachment_rows = [
            {'id': ATT, 'mailbox_id': MBX, 'storage_path': 'org-1/m/msg/att-résumé.pdf', 'filename': 'Résumé.pdf', 'mime_type': 'application/pdf',
             'state': 'stored', 'is_inline': False, 'content_id': None, 'size_bytes': 4},
            {'id': '44444444-4444-4444-8444-444444444444', 'mailbox_id': MBX, 'storage_path': None, 'filename': 'x.png', 'mime_type': 'image/png',
             'state': 'skipped', 'is_inline': True, 'content_id': 'c1', 'size_bytes': 4},
        ]

    def test_sign_returns_short_lived_urls_only_for_stored_files(self):
        r = self.post('/attachments/sign', {'ids': [ATT, '44444444-4444-4444-8444-444444444444', '55555555-5555-4555-8555-555555555555']})
        j = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(j['items']), 1)
        item = j['items'][0]
        self.assertEqual((item['id'], item['filename'], item['mimeType'], item['isInline'], item['contentId']), (ATT, 'Résumé.pdf', 'application/pdf', False, None))
        self.assertIn('e=600', item['url'])
        self.assertEqual(self.db.called('imx_svc_attachment_access')[0]['p_employee'], UID)

    def test_sign_validation(self):
        for body in ({}, {'ids': []}, {'ids': 'x'}, {'ids': ['nope']}, {'ids': [ATT] * 201}):
            self.assertEqual(self.post('/attachments/sign', body).status_code, 400, body)

    def test_sign_hides_attachments_the_caller_may_not_read(self):
        self.db.attachment_rows = []
        self.assertEqual(self.post('/attachments/sign', {'ids': [ATT]}).get_json()['items'], [])

    def test_download_streams_as_attachment(self):
        with mock.patch.object(routes, '_open_stream', lambda sb, path: (iter([b'%PD', b'F-1']), '6')):
            r = self.client.get(f'/api/mail-mirror/attachments/{ATT}/download', headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b'%PDF-1')
        self.assertTrue(r.headers['Content-Disposition'].startswith('attachment; filename="R_sum_.pdf"'))
        self.assertIn("filename*=UTF-8''R%C3%A9sum%C3%A9.pdf", r.headers['Content-Disposition'])
        self.assertEqual(r.headers['Content-Type'], 'application/pdf')
        self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(r.headers['Content-Length'], '6')

    def test_download_404_when_not_visible_or_not_stored(self):
        self.assertEqual(self.client.get('/api/mail-mirror/attachments/44444444-4444-4444-8444-444444444444/download', headers=self.h).status_code, 404)
        self.assertEqual(self.client.get('/api/mail-mirror/attachments/55555555-5555-4555-8555-555555555555/download', headers=self.h).status_code, 404)
        self.assertEqual(self.client.get('/api/mail-mirror/attachments/xyz/download', headers=self.h).status_code, 400)


class TickWorker(unittest.TestCase):
    def test_tick_reconciles_and_syncs_only_due_mailboxes_and_never_raises(self):
        db, imap = FakeDb(), FakeImap()
        imap.add_folder('INBOX', 'inbox')
        imap.add_msg('INBOX', raw_mail('t1@x'))
        deps = make_deps(db, imap)
        reconciled = []
        db.imx_svc_reconcile = lambda: reconciled.append(1) or 0
        db.imx_svc_list_syncable = lambda p_limit=50: [{'id': 'mbx-1', 'last_poll_at': None}]
        self.assertEqual(worker.tick(deps), 1)
        self.assertEqual(reconciled, [1])
        self.assertIn('t1@x', db.messages)
        # just polled -> not due
        db.imx_svc_list_syncable = lambda p_limit=50: [{'id': 'mbx-1', 'last_poll_at': '2999-01-01T00:00:00+00:00'}]
        self.assertEqual(worker.tick(deps), 0)
        # one broken mailbox does not stop the tick
        db.imx_svc_list_syncable = lambda p_limit=50: [{'id': 'mbx-1', 'last_poll_at': None}, {'id': 'mbx-2', 'last_poll_at': None}]
        db.imx_svc_lease_acquire = lambda p_id, p_owner, p_seconds=300: (_ for _ in ()).throw(RuntimeError('db down')) if p_id == 'mbx-2' else True
        self.assertEqual(worker.tick(deps), 2)

    def test_registration_respects_the_kill_switch(self):
        import mail_mirror
        app, sched = mock.Mock(), mock.Mock()
        with mock.patch.object(settings, 'ENABLED', False):
            mail_mirror.register_mail_mirror(app, sched)
        app.register_blueprint.assert_not_called()
        sched.add_job.assert_not_called()
        with mock.patch.object(settings, 'ENABLED', True):
            mail_mirror.register_mail_mirror(app, sched)
        app.register_blueprint.assert_called_once()
        kw = sched.add_job.call_args.kwargs
        self.assertEqual((kw['id'], kw['max_instances'], kw['coalesce']), ('mail_mirror_tick', 1, True))


if __name__ == '__main__':
    unittest.main()
