"""
tests/test_mail_mirror_send.py
Sending: SMTP outcome classification (before DATA = failed, after DATA =
indeterminate, never retried) and the begin_send / finish_send flow.

Run:
    python -m unittest tests.test_mail_mirror_send -v
"""
import email
import smtplib
import unittest
from email import policy

from mail_mirror.send import SendError, deliver, dot_stuff, send_message, test_smtp as run_smtp_test
from tests.mail_mirror_fakes import FakeDb, FakeImap, make_deps


class FakeSmtp:
    """A scripted SMTP server; .factory is what Deps.smtp_factory expects."""

    def __init__(self, events=None, **script):
        self.s = script
        self.events = events if events is not None else []
        self.sessions = 0
        self.quit_called = 0
        self.data_sent = []

    def factory(self, host, port, secure, timeout, pin_ip=None):
        self.events.append('smtp:connect')
        if self.s.get('connect_error'):
            raise self.s['connect_error']
        self.sessions += 1
        return self

    def login(self, user, password):
        self.events.append('smtp:login')
        if self.s.get('login_error'):
            raise self.s['login_error']

    def mail(self, addr):
        self.events.append('smtp:mail')
        return self.s.get('mail_code', 250)

    def rcpt(self, addr):
        self.events.append('smtp:rcpt')
        return self.s.get('rcpt_codes', {}).get(addr, 250)

    def data_start(self):
        self.events.append('smtp:data')
        return self.s.get('data_start', (354, b'go ahead'))

    def data_body(self, raw):
        self.events.append('smtp:body')
        self.data_sent.append(raw)
        if self.s.get('body_error'):
            raise self.s['body_error']
        return self.s.get('final', (250, b'queued'))

    def quit(self):
        self.quit_called += 1


def run_deliver(smtp, recipients=('a@x.com',)):
    return deliver(smtp.factory, host='smtp.test.example', port=465, secure=True, username='u', password='p',
                   sender='me@x.com', recipients=list(recipients), raw=b'raw')


class Classification(unittest.TestCase):
    def test_success(self):
        smtp = FakeSmtp()
        self.assertEqual(run_deliver(smtp), ('sent', None))
        self.assertEqual(smtp.quit_called, 1)

    def test_failures_before_data_are_failed(self):
        cases = {
            'connect': FakeSmtp(connect_error=ConnectionRefusedError('refused')),
            'timeout': FakeSmtp(connect_error=TimeoutError('timed out')),
            'auth': FakeSmtp(login_error=smtplib.SMTPAuthenticationError(535, b'5.7.8 bad credentials')),
            'login disconnect': FakeSmtp(login_error=smtplib.SMTPServerDisconnected('gone')),
            'mail from': FakeSmtp(mail_code=550),
            'rcpt': FakeSmtp(rcpt_codes={'a@x.com': 550}),
            'data refused': FakeSmtp(data_start=(554, b'no')),
        }
        for name, smtp in cases.items():
            status, err = run_deliver(smtp)
            self.assertEqual(status, 'failed', name)
            self.assertTrue(err, name)
            self.assertEqual(smtp.data_sent, [], name)          # the message text never left
            self.assertNotIn('smtp:body', smtp.events, name)
        status, err = run_deliver(cases['auth'])
        self.assertIn('Titan', err)                              # friendly hint

    def test_one_rejected_recipient_means_nothing_is_sent(self):
        smtp = FakeSmtp(rcpt_codes={'bad@x.com': 550})
        status, err = run_deliver(smtp, ['ok@x.com', 'bad@x.com'])
        self.assertEqual(status, 'failed')
        self.assertIn('bad@x.com', err)
        self.assertEqual(smtp.data_sent, [])

    def test_failures_after_data_started_are_indeterminate(self):
        for name, smtp in {
            'drop': FakeSmtp(body_error=smtplib.SMTPServerDisconnected('connection unexpectedly closed')),
            'timeout': FakeSmtp(body_error=TimeoutError('timed out')),
            'reset': FakeSmtp(body_error=ConnectionResetError('reset')),
            'final 451': FakeSmtp(final=(451, b'try later')),
            'final 554': FakeSmtp(final=(554, b'rejected')),
        }.items():
            status, err = run_deliver(smtp)
            self.assertEqual(status, 'indeterminate', name)
            self.assertTrue(err, name)
            self.assertEqual(len(smtp.data_sent), 1, name)
            self.assertEqual(smtp.quit_called, 1, name)

    def test_smtp_test_sends_nothing(self):
        smtp = FakeSmtp()
        self.assertEqual(run_smtp_test(smtp.factory, host='h', port=465, secure=True, username='u', password='p', timeout=5), (True, None))
        self.assertEqual(smtp.events, ['smtp:connect', 'smtp:login'])
        smtp = FakeSmtp(login_error=smtplib.SMTPAuthenticationError(535, b'x'))
        ok, err = run_smtp_test(smtp.factory, host='h', port=465, secure=True, username='u', password='p', timeout=5)
        self.assertFalse(ok)
        self.assertIn('Titan', err)

    def test_dot_stuffing(self):
        self.assertEqual(dot_stuff(b'a\n.b\n..c\n'), b'a\r\n..b\r\n...c\r\n.\r\n')
        self.assertEqual(dot_stuff(b'no newline'), b'no newline\r\n.\r\n')


def mailbox_row():
    return FakeDb().mailbox


def setup_send(**smtp_script):
    db, imap = FakeDb(), FakeImap()
    events = []
    orig_rpc = db.rpc
    db.rpc = lambda name, params=None: (events.append(f'rpc:{name}'), orig_rpc(name, params))[1]
    smtp = FakeSmtp(events, **smtp_script)
    deps = make_deps(db, imap)
    deps.smtp_factory = smtp.factory
    db.tables['imx_messages'] = [
        {'id': 'parent-1', 'mailbox_id': 'mbx-1', 'rfc_message_id': 'p@x', 'references_ids': ['r0@x']},
        {'id': 'other-mbx', 'mailbox_id': 'mbx-2', 'rfc_message_id': 'q@x', 'references_ids': []},
        {'id': 'sent-1', 'mailbox_id': 'mbx-1', 'thread_id': 'thr-1', 'error': None},
    ]
    return db, deps, smtp, events


PARENT = '11111111-1111-4111-8111-111111111111'


def payload(**kw):
    p = {'mailboxId': 'mbx-1', 'requestId': 'req-aaaa-0001', 'to': ['Cand@C.test'], 'cc': [], 'bcc': [],
         'subject': 'Re: Java role', 'bodyHtml': '<p>Great, <b>thanks</b></p>'}
    p.update(kw)
    return p


class SendFlow(unittest.TestCase):
    def test_happy_path_records_before_sending_and_builds_threading_headers(self):
        db, deps, smtp, events = setup_send()
        db.tables['imx_messages'][0]['id'] = PARENT
        p = payload(replyToMessageId=PARENT, bcc=['boss@a.test'], cc=['cc@c.test'])
        r = send_message(deps, db.mailbox, 'emp-1', p, [('cv.pdf', 'application/pdf', b'%PDF fake')])
        self.assertEqual((r['send_status'], r['message_id'], r['thread_id']), ('sent', 'sent-1', 'thr-1'))
        # order: recorded first, SMTP second, finished last
        self.assertLess(events.index('rpc:imx_svc_begin_send'), events.index('smtp:connect'))
        self.assertLess(events.index('smtp:body'), events.index('rpc:imx_svc_finish_send'))
        self.assertEqual(db.finished['req-aaaa-0001'], ('sent', None))

        begun = db.sent_rows['req-aaaa-0001']['msg']
        self.assertEqual(begun['to'], ['cand@c.test'])
        self.assertEqual(begun['in_reply_to'], 'p@x')
        self.assertEqual(begun['references'], ['r0@x', 'p@x'])
        self.assertEqual(begun['source'], 'reply')
        self.assertRegex(begun['rfc_message_id'], r'^[0-9a-f]{32}@a\.test$')
        self.assertEqual(begun['attachments'][0]['part_index'], 1)
        self.assertEqual(begun['body_text'], 'Great, thanks')

        sent = email.message_from_bytes(smtp.data_sent[0], policy=policy.default)
        self.assertEqual(sent['Message-ID'], f'<{begun["rfc_message_id"]}>')
        self.assertEqual(sent['In-Reply-To'], '<p@x>')
        self.assertEqual(sent['References'], '<r0@x> <p@x>')
        self.assertEqual(sent['From'], 'Olive Owner <owner@a.test>')
        self.assertIsNotNone(sent['Date'])
        self.assertIsNone(sent['Bcc'])                       # never in the transmitted message
        self.assertEqual([part.get_filename() for part in sent.iter_attachments()], ['cv.pdf'])
        self.assertTrue(smtp.data_sent[0].isascii())          # 7bit-safe

        # storage: attachment bytes + raw copy (with Bcc) for the Sent-folder copy
        files = deps.sb.storage.files
        att_path = next(k for k in files if '/att-' in k)
        self.assertEqual(files[att_path][0], b'%PDF fake')
        raw_copy = files['org-1/mbx-1/sent-1/raw.eml'][0]
        self.assertIn(b'boss@a.test', raw_copy)
        self.assertEqual(next(iter(db.attachments.values()))['state'], 'stored')

    def test_envelope_includes_bcc_and_unicode_is_encoded(self):
        db, deps, smtp, events = setup_send()
        rcpts = []
        orig = smtp.rcpt
        smtp.rcpt = lambda a: (rcpts.append(a), orig(a))[1]
        send_message(deps, db.mailbox, 'emp-1', payload(bcc=['hidden@a.test'], subject='Café ✓', bodyHtml='<p>Über</p>'), [])
        self.assertEqual(rcpts, ['cand@c.test', 'hidden@a.test'])
        sent = email.message_from_bytes(smtp.data_sent[0], policy=policy.default)
        self.assertEqual(sent['Subject'], 'Café ✓')
        self.assertIn('Über', sent.get_body(('html',)).get_content())

    def test_same_request_id_never_sends_twice(self):
        db, deps, smtp, events = setup_send()
        r1 = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        r2 = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(smtp.sessions, 1)
        self.assertEqual(len(smtp.data_sent), 1)
        self.assertTrue(r2['existing'])
        self.assertEqual((r2['message_id'], r2['send_status']), (r1['message_id'], 'sent'))
        self.assertEqual(len(db.sent_rows), 1)

    def test_indeterminate_is_recorded_and_not_retried_with_the_same_request_id(self):
        db, deps, smtp, events = setup_send(body_error=smtplib.SMTPServerDisconnected('dropped'))
        r1 = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(r1['send_status'], 'indeterminate')
        self.assertEqual(db.finished['req-aaaa-0001'][0], 'indeterminate')
        r2 = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(r2['send_status'], 'indeterminate')
        self.assertEqual(len(smtp.data_sent), 1)                # no automatic second attempt

    def test_failure_before_data_is_recorded_as_failed(self):
        db, deps, smtp, events = setup_send(login_error=smtplib.SMTPAuthenticationError(535, b'x'))
        r = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(r['send_status'], 'failed')
        self.assertEqual(db.finished['req-aaaa-0001'][0], 'failed')
        self.assertEqual(smtp.data_sent, [])

    def test_undecryptable_password_fails_without_contacting_smtp(self):
        db, deps, smtp, events = setup_send()
        deps.decrypt = lambda t: (_ for _ in ()).throw(ValueError('bad key'))
        r = send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(r['send_status'], 'failed')
        self.assertNotIn('smtp:connect', events)

    def test_reply_to_a_message_of_another_mailbox_is_refused(self):
        db, deps, smtp, events = setup_send()
        db.tables['imx_messages'][1]['id'] = PARENT
        with self.assertRaises(SendError) as cm:
            send_message(deps, db.mailbox, 'emp-1', payload(replyToMessageId=PARENT), [])
        self.assertEqual(cm.exception.status, 404)
        self.assertNotIn('rpc:imx_svc_begin_send', events)

    def test_closed_gate_and_non_owner_are_reported(self):
        db, deps, smtp, events = setup_send()

        def closed(**kw):
            raise Exception('imx_send_closed')
        db.imx_svc_begin_send = closed
        with self.assertRaises(SendError) as cm:
            send_message(deps, db.mailbox, 'emp-1', payload(), [])
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(smtp.sessions, 0)


class Validation(unittest.TestCase):
    def check(self, status, **kw):
        files = kw.pop('files', [])
        db, deps, smtp, events = setup_send()
        with self.assertRaises(SendError) as cm:
            send_message(deps, db.mailbox, 'emp-1', payload(**kw), files)
        self.assertEqual(cm.exception.status, status, str(kw)[:60])
        self.assertEqual(smtp.sessions, 0)
        self.assertNotIn('rpc:imx_svc_begin_send', events)

    def test_rejections(self):
        self.check(400, to=[])
        self.check(400, to=['not-an-email'])
        self.check(400, to=['a@b.co\nBcc: x@y.co'])
        self.check(400, to='a@b.co')
        self.check(400, subject='line\r\nbreak')
        self.check(400, bodyHtml='', bodyText='')
        self.check(400, requestId='short')
        self.check(400, requestId='bad id with spaces!')
        self.check(400, replyToMessageId='not-a-uuid')

    def test_recipient_limit(self):
        self.check(400, to=[f'u{i}@x.com' for i in range(101)])
        db, deps, smtp, events = setup_send()
        ok = send_message(deps, db.mailbox, 'emp-1', payload(to=[f'u{i}@x.com' for i in range(60)], cc=[f'c{i}@x.com' for i in range(40)]), [])
        self.assertEqual(ok['send_status'], 'sent')                 # exactly 100
        self.check(400, to=[f'u{i}@x.com' for i in range(60)], bcc=[f'b{i}@x.com' for i in range(41)])

    def test_attachment_size_limit(self):
        self.check(413, files=[('a.bin', 'application/octet-stream', b'x' * (13 * 1024 * 1024)),
                               ('b.bin', 'application/octet-stream', b'x' * (13 * 1024 * 1024))])
        db, deps, smtp, events = setup_send()
        r = send_message(deps, db.mailbox, 'emp-1', payload(), [('a.bin', 'application/octet-stream', b'x' * (24 * 1024 * 1024))])
        self.assertEqual(r['send_status'], 'sent')

    def test_duplicate_recipients_are_collapsed(self):
        db, deps, smtp, events = setup_send()
        send_message(deps, db.mailbox, 'emp-1', payload(to=['a@x.com', 'A@x.com'], cc=['a@x.com']), [])
        self.assertEqual(db.sent_rows['req-aaaa-0001']['msg']['to'], ['a@x.com'])
        self.assertEqual(db.sent_rows['req-aaaa-0001']['msg']['cc'], [])


if __name__ == '__main__':
    unittest.main()
