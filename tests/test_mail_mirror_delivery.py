"""
tests/test_mail_mirror_delivery.py
Delivery confirmation (imx_10): a NEW hard-bounce message is reported to imx_svc_note_bounce with the Message-ID /
recipient / status mime_parse found (IMAP and Outlook paths), nothing else is, a database without imx_10 never
breaks the sync, and every tick asks for the Sent-copy check.

Run:
    python -m unittest tests.test_mail_mirror_delivery -v
"""
import unittest

from mail_mirror import delivery, worker
from mail_mirror.sync import sync_mailbox
from tests.mail_mirror_fakes import FakeDb, FakeImap, make_deps, raw_mail
from tests.test_mail_mirror_oauth import FakeGraph, OAuthDb, deps_for


def ndr(original_id='out-1@a.test', recipient='gone@y.com', status='5.1.1', daemon='MicrosoftExchange329e71ec88ae4615bbc36ab6ce41109e@a.test'):
    """An Exchange-style non-delivery report: multipart/report with the delivery status and the original headers."""
    return (f'From: Microsoft Outlook <{daemon}>\r\nTo: owner@a.test\r\nSubject: Undeliverable: Testing\r\nMessage-ID: <ndr-{original_id}>\r\n'
            'Return-Path: <>\r\nMIME-Version: 1.0\r\nDate: Tue, 01 Dec 2026 10:00:00 +0000\r\n'
            'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n\r\n'
            '--B\r\nContent-Type: text/plain\r\n\r\nDelivery has failed to these recipients.\r\n'
            '--B\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.a.test\r\n\r\n'
            f'Final-Recipient: rfc822; {recipient}\r\nAction: failed\r\nStatus: {status}\r\n\r\n'
            '--B\r\nContent-Type: text/rfc822-headers\r\n\r\n'
            f'From: owner@a.test\r\nTo: {recipient}\r\nMessage-ID: <{original_id}>\r\n\r\n'
            '--B--\r\n').encode()


class ImapPath(unittest.TestCase):
    def setUp(self):
        self.db, self.imap = FakeDb(), FakeImap()
        self.imap.add_folder('INBOX', 'inbox')
        self.deps = make_deps(self.db, self.imap)

    def test_a_new_hard_bounce_is_reported_with_what_the_parser_found(self):
        self.imap.add_msg('INBOX', ndr())
        self.imap.add_msg('INBOX', raw_mail('plain@x', subject='Hello'))
        sync_mailbox('mbx-1', self.deps)
        self.assertEqual(self.db.bounce_calls, [{'mailbox': 'mbx-1', 'original': '<out-1@a.test>', 'recipient': 'gone@y.com',
                                                 'status': '5.1.1', 'kind': 'bounce_hard'}])

    def test_a_bounce_that_was_already_stored_is_not_reported_again(self):
        self.imap.add_msg('INBOX', ndr())
        sync_mailbox('mbx-1', self.deps)
        self.assertEqual(len(self.db.bounce_calls), 1)
        self.db.folders['INBOX']['last_uid'] = 0          # force a re-ingest of the same message
        self.db.folders['INBOX']['backfill_state'] = 'pending'
        self.db.folders['INBOX']['backfill_cursor_uid'] = 0
        self.db.folders['INBOX']['backfill_upper_uid'] = None
        sync_mailbox('mbx-1', self.deps, force=True)
        self.assertEqual(len(self.db.bounce_calls), 1)

    def test_a_soft_bounce_is_not_reported(self):
        self.imap.add_msg('INBOX', ndr(status='4.4.7'))
        sync_mailbox('mbx-1', self.deps)
        self.assertEqual(getattr(self.db, 'bounce_calls', []), [])

    def test_a_database_without_imx_10_never_breaks_the_sync(self):
        def boom(**kw):
            raise RuntimeError('function public.imx_svc_note_bounce does not exist')
        self.db.imx_svc_note_bounce = boom
        self.imap.add_msg('INBOX', ndr())
        res = sync_mailbox('mbx-1', self.deps)
        self.assertEqual(res['status'], 'ok')
        self.assertIn('ndr-out-1@a.test', self.db.messages)   # the bounce was stored although the hint call failed


class OutlookPath(unittest.TestCase):
    def test_a_bounce_in_the_outlook_inbox_is_reported(self):
        db, ms = OAuthDb('microsoft'), FakeGraph()
        ms.raws = {'N': ndr(original_id='sent-by-app@a.test', recipient='nobody@dead.example')}
        ms.pages = {'delta:Inbox:filter': ([{'id': 'N', 'isRead': False, 'receivedDateTime': '2026-12-02T10:00:00Z'}], None, 'dl:inbox:1'),
                    'delta:Sent Items:filter': ([], None, 'dl:sent:1')}
        res = sync_mailbox('mbx-1', deps_for(db, ms))
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(db.bounce_calls[0]['original'], '<sent-by-app@a.test>')
        self.assertEqual(db.bounce_calls[0]['recipient'], 'nobody@dead.example')


class Helpers(unittest.TestCase):
    def test_note_bounces_ignores_errors_updates_and_plain_mail(self):
        db = FakeDb()
        parsed = {1: ({'kind': 'bounce_hard', 'bounce': {'original_message_id': '<a@x>', 'recipient': 'r@y.z', 'status': '5.1.1'}}, {}),
                  2: ({'kind': 'message'}, {}), 3: ({'kind': 'bounce_hard', 'bounce': {'recipient': 'q@y.z'}}, {}),
                  4: ({'kind': 'bounce_soft', 'bounce': {}}, {})}
        results = [{'uid': 1, 'inserted': True}, {'uid': 2, 'inserted': True}, {'uid': 3, 'inserted': False},
                   {'uid': 4, 'inserted': True}, {'uid': 9, 'error': 'x'}, {'uid': 5, 'inserted': True}]
        self.assertEqual(delivery.note_bounces(db, 'mbx-1', results, parsed), 1)
        self.assertEqual([c['original'] for c in db.bounce_calls], ['<a@x>'])

    def test_a_bounce_without_a_message_id_still_goes_with_its_recipient(self):
        db = FakeDb()
        parsed = {1: ({'kind': 'bounce_hard', 'bounce': {'recipient': 'q@y.z'}}, {})}
        delivery.note_bounces(db, 'mbx-1', [{'uid': 1, 'inserted': True}], parsed)
        self.assertEqual(db.bounce_calls[0]['original'], None)
        self.assertEqual(db.bounce_calls[0]['recipient'], 'q@y.z')

    def test_check_delivery_never_raises(self):
        db = FakeDb()
        self.assertEqual(delivery.check_delivery(db), {'unconfirmed': 0, 'confirmed': 0})
        db.imx_svc_check_delivery = lambda: (_ for _ in ()).throw(RuntimeError('does not exist'))
        self.assertEqual(delivery.check_delivery(db), {})


class Tick(unittest.TestCase):
    def test_every_tick_asks_for_the_sent_copy_check_even_with_nothing_to_sync(self):
        db, imap = FakeDb(), FakeImap()
        deps = make_deps(db, imap)
        db.imx_svc_reconcile = lambda: 0
        db.imx_svc_list_syncable = lambda p_limit=50: []
        self.assertEqual(worker.tick(deps), 0)
        self.assertEqual(db.delivery_checks, 1)


if __name__ == '__main__':
    unittest.main()
