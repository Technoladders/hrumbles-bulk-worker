"""
tests/test_mail_mirror_sync.py
sync_mailbox() against a fake IMAP server and a fake Supabase. No network.

Run:
    python -m unittest tests.test_mail_mirror_sync -v
"""
import base64
import unittest

from mail_mirror.sync import sync_mailbox
from tests.mail_mirror_fakes import FakeDb, FakeImap, make_deps, raw_mail


def setup(n_inbox=5, **cfg):
    db, imap = FakeDb(), FakeImap()
    imap.add_folder('INBOX', 'inbox')
    imap.add_folder('Sent', 'sent')
    imap.add_folder('Trash', 'trash')
    for i in range(1, n_inbox + 1):
        imap.add_msg('INBOX', raw_mail(f'm{i}@x', subject=f'Mail {i}'))
    imap.add_msg('Trash', raw_mail('trashed@x'))
    return db, imap, make_deps(db, imap, **cfg)


class FirstSyncAndBackfill(unittest.TestCase):
    def test_first_sync_backfills_everything_in_batches_and_never_touches_excluded_folders(self):
        db, imap, deps = setup(5)
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(sorted(db.messages), [f'm{i}@x' for i in range(1, 6)])
        self.assertNotIn('trashed@x', db.messages)
        self.assertEqual([c[2] for c in db.ingest_calls], [[1, 2], [3, 4], [5]])  # batches of 2, ascending
        inbox = db.folders['INBOX']
        self.assertEqual((inbox['backfill_state'], inbox['backfill_cursor_uid'], inbox['last_uid'], inbox['uidvalidity']), ('done', 5, 5, 1))
        self.assertEqual(db.folders['Trash']['backfill_state'], 'skipped')
        self.assertNotIn(('examine', 'Trash'), imap.log)
        self.assertEqual(db.polls[-1][0], True)
        self.assertTrue(db.polls[-1][1]['idle'])
        self.assertIn(('close',), imap.log)
        self.assertEqual(db.called('imx_svc_lease_release')[0]['p_owner'], db.called('imx_svc_lease_acquire')[0]['p_owner'])

    def test_backfill_resumes_after_a_crash_without_refetching(self):
        db, imap, deps = setup(6)
        db.fail_ingest_call = 2          # the second batch blows up
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'error')
        inbox = db.folders['INBOX']
        self.assertEqual(inbox['backfill_state'], 'running')
        self.assertEqual(inbox['backfill_cursor_uid'], 2)   # only the first batch is acknowledged
        self.assertFalse(db.polls[-1][0])
        self.assertEqual(sorted(db.messages), ['m1@x', 'm2@x'])
        self.assertEqual(len(db.called('imx_svc_lease_release')), 1)  # lease released even on error

        db.fail_ingest_call = None
        imap.bodies_fetched.clear()
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        fetched = [u for call in imap.bodies_fetched for u in call]
        self.assertNotIn(1, fetched)
        self.assertNotIn(2, fetched)
        self.assertEqual(sorted(fetched), [3, 4, 5, 6])
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'done')
        self.assertEqual(len(db.messages), 6)

    def test_message_budget_spreads_backfill_across_ticks(self):
        db, imap, deps = setup(6, MESSAGES_PER_TICK=2)
        res = sync_mailbox('mbx-1', deps)
        self.assertTrue(res['more'])
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'running')
        self.assertEqual(len(db.messages), 2)
        for _ in range(5):
            res = sync_mailbox('mbx-1', deps)
        self.assertEqual(len(db.messages), 6)
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'done')
        self.assertFalse(res['more'])

    def test_backfill_only_goes_up_to_the_uid_seen_at_first_sight(self):
        db, imap, deps = setup(3)
        sync_mailbox('mbx-1', deps)
        imap.add_msg('INBOX', raw_mail('new1@x'))
        # force=True: everything due; the new mail is the LIVE pass's job (last_uid), not backfill's
        sync_mailbox('mbx-1', deps, force=True)
        self.assertIn('new1@x', db.messages)
        self.assertEqual(db.folders['INBOX']['last_uid'], 4)


class LivePass(unittest.TestCase):
    def test_n_star_quirk_does_not_reingest_the_last_message(self):
        db, imap, deps = setup(3)
        sync_mailbox('mbx-1', deps)
        db.ingest_calls.clear()
        imap.log.clear()
        # nothing new; a real server answers "UID 4:*" with the last message (uid 3)
        db.folders['INBOX']['last_sync_at'] = None
        sync_mailbox('mbx-1', deps)
        self.assertEqual(db.ingest_calls, [])
        self.assertEqual(deps.cfg.BATCH_SIZE, 2)

    def test_quirk_is_filtered_when_the_server_returns_it(self):
        db, imap, deps = setup(3)
        sync_mailbox('mbx-1', deps)
        db.ingest_calls.clear()
        # make the cheap UIDNEXT shortcut unavailable so the search really runs
        original = imap.examine
        imap.examine = lambda name: {**original(name), 'uidnext': None}
        db.folders['INBOX']['last_sync_at'] = None
        sync_mailbox('mbx-1', deps)
        self.assertIn(('search_uid_range', 4), imap.log)
        self.assertEqual(db.ingest_calls, [])
        imap.add_msg('INBOX', raw_mail('late@x'))
        db.folders['INBOX']['last_sync_at'] = None
        sync_mailbox('mbx-1', deps)
        self.assertEqual([c[2] for c in db.ingest_calls], [[4]])
        self.assertEqual(db.folders['INBOX']['last_uid'], 4)

    def test_live_poll_respects_the_interval(self):
        db, imap, deps = setup(2)
        sync_mailbox('mbx-1', deps)
        imap.add_msg('INBOX', raw_mail('fresh@x'))
        sync_mailbox('mbx-1', deps)               # INBOX was polled seconds ago: not due yet
        self.assertNotIn('fresh@x', db.messages)
        sync_mailbox('mbx-1', deps, force=True)   # resync button: everything due
        self.assertIn('fresh@x', db.messages)
        # an old last_sync_at makes the folder due without force
        imap.add_msg('INBOX', raw_mail('fresher@x'))
        db.folders['INBOX']['last_sync_at'] = '2020-01-01T00:00:00+00:00'
        sync_mailbox('mbx-1', deps)
        self.assertIn('fresher@x', db.messages)


class UidValidityReset(unittest.TestCase):
    def test_reset_rereads_the_folder_and_sweeps_orphans_once(self):
        db, imap, deps = setup(3)
        sync_mailbox('mbx-1', deps)
        self.assertEqual(db.sweep_calls, 0)
        # the server renumbers INBOX: new UIDVALIDITY, m2 is gone, m1/m3 get new UIDs, a new mail appears
        f = imap.folders['INBOX']
        old = f['msgs']
        f['uidvalidity'] = 2
        f['msgs'] = {}
        f['uidnext'] = 100
        imap.add_msg('INBOX', old[1][0], uid=100)
        imap.add_msg('INBOX', old[3][0], uid=101)
        imap.add_msg('INBOX', raw_mail('after@x'), uid=102)
        db.ingest_calls.clear()

        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(len(db.called('imx_svc_reset_folder')), 1)
        self.assertEqual(db.called('imx_svc_reset_folder')[0]['p_new_uidvalidity'], 2)
        self.assertTrue(any(p[1] and p[1].get('imx_sweep_pending') is True for p in db.polls))  # persisted marker
        self.assertEqual(db.sweep_calls, 1)
        self.assertTrue(db.messages['m1@x']['is_deleted'] is False and db.messages['m3@x']['is_deleted'] is False)
        self.assertTrue(db.messages['m2@x']['is_deleted'])            # never came back -> soft-deleted by the sweep
        self.assertFalse(db.messages['after@x']['is_deleted'])
        self.assertIs(db.mailbox['capabilities'].get('imx_sweep_pending'), False)
        self.assertEqual({k[1] for k in db.locations if k[0] == 'INBOX'}, {2})
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.sweep_calls, 1)                            # only once

    def test_sweep_waits_until_every_folder_is_done(self):
        db, imap, deps = setup(6, MESSAGES_PER_TICK=2)
        for _ in range(6):
            sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'done')
        imap.folders['INBOX']['uidvalidity'] = 9
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.sweep_calls, 0)                            # re-read not finished yet
        for _ in range(8):
            sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'done')
        self.assertEqual(db.sweep_calls, 1)


class FlagsAndDeletions(unittest.TestCase):
    def test_diff_marks_deleted_and_updates_flags(self):
        db, imap, deps = setup(4)
        sync_mailbox('mbx-1', deps)
        f = imap.folders['INBOX']['msgs']
        del f[2]                                 # deleted on the server
        f[3][1] = ['\\Flagged']                  # unread + flagged now (was seen)
        f[4][1] = []                             # seen flag removed
        db.folders['INBOX']['last_flag_sync_at'] = None
        sync_mailbox('mbx-1', deps)              # the flag pass is due (never ran)
        dels = db.called('imx_svc_mark_deleted')
        self.assertEqual([(c['p_folder'], c['p_uids']) for c in dels], [('INBOX', [2])])
        self.assertTrue(db.messages['m2@x']['is_deleted'])
        flags = db.called('imx_svc_update_flags')[0]['p_flags']
        self.assertEqual(sorted((x['uid'], x['seen'], x['flagged']) for x in flags), [(3, False, True), (4, False, False)])
        self.assertFalse(db.messages['m1@x']['is_deleted'])
        self.assertIsNotNone(db.folders['INBOX']['last_flag_sync_at'])

    def test_flag_pass_runs_only_every_ten_minutes(self):
        db, imap, deps = setup(2)
        sync_mailbox('mbx-1', deps, force=True)
        sync_mailbox('mbx-1', deps, force=True)   # force=True runs the pass...
        n = len([e for e in imap.log if e == ('search_all',)])
        imap.log.clear()
        sync_mailbox('mbx-1', deps)               # ...but a normal tick right after does not
        self.assertNotIn(('search_all',), imap.log)
        self.assertGreaterEqual(n, 1)

    def test_empty_server_answer_does_not_delete_everything(self):
        db, imap, deps = setup(3)
        sync_mailbox('mbx-1', deps)
        imap.search_all_empty = True              # glitch: EXISTS says 3 but SEARCH ALL answers nothing
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.called('imx_svc_mark_deleted'), [])
        self.assertFalse(any(m['is_deleted'] for m in db.messages.values()))


class Failures(unittest.TestCase):
    def test_auth_failure_flags_reauth_required_and_never_leaks_the_password(self):
        db, imap, deps = setup(2)
        imap.login_error = True
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'reauth_required')
        self.assertEqual(db.status_calls[0][0], 'reauth_required')
        self.assertEqual(db.polls, [])
        self.assertEqual(db.ingest_calls, [])
        self.assertIn(('close',), imap.log)
        self.assertEqual(len(db.called('imx_svc_lease_release')), 1)
        self.assertNotIn('secret-pass-123', repr(db.calls))

    def test_connection_error_records_a_failed_poll_but_keeps_status(self):
        db, imap, deps = setup(2)
        imap.connect_error = 'Could not connect to imap.test.example:993: timed out'
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'error')
        self.assertEqual(db.status_calls, [])                  # status untouched
        ok, caps, err = db.polls[-1]
        self.assertFalse(ok)
        self.assertIn('timed out', err)

    def test_lease_not_acquired_skips_everything(self):
        db, imap, deps = setup(2)
        db.lease_free = False
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual((res['status'], res['reason']), ('skipped', 'lease'))
        self.assertEqual(imap.log, [])
        self.assertEqual(db.called('imx_svc_get_mailbox'), [])
        self.assertEqual(db.called('imx_svc_lease_release'), [])

    def test_paused_or_disconnected_mailbox_is_skipped(self):
        db, imap, deps = setup(2)
        db.mailbox['status'] = 'paused'
        self.assertEqual(sync_mailbox('mbx-1', deps)['status'], 'skipped')
        db.mailbox.update(status='connected', password_enc=None)
        self.assertEqual(sync_mailbox('mbx-1', deps)['status'], 'skipped')
        self.assertEqual(imap.log, [])

    def test_private_host_is_refused_at_sync_time(self):
        from mail_mirror.validate import HostNotAllowed
        db, imap, deps = setup(2)

        def deny(host):
            raise HostNotAllowed('That server address is not allowed.')
        deps.resolve = deny
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'error')
        self.assertEqual(imap.log, [])

    def test_a_failing_folder_does_not_stop_the_others(self):
        db, imap, deps = setup(2)
        imap.add_folder('Broken', 'other')
        original = imap.examine

        def examine(name):
            if name == 'Broken':
                from mail_mirror.imap_client import ImapError
                raise ImapError('NO permission denied')
            return original(name)
        imap.examine = examine
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(len(db.messages), 2)
        self.assertIn('permission denied', db.folders['Broken']['last_error'])

    def test_poison_message_is_skipped_after_a_retry(self):
        db, imap, deps = setup(2)
        real = db.imx_svc_ingest

        def flaky(p_mailbox, p_folder, p_uidvalidity, p_messages):
            out = real(p_mailbox, p_folder, p_uidvalidity, [m for m in p_messages if m['uid'] != 2])
            if any(m['uid'] == 2 for m in p_messages):
                out.append({'uid': 2, 'error': 'check constraint violated'})
            return out
        db.imx_svc_ingest = flaky
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(db.folders['INBOX']['backfill_state'], 'done')       # not stuck on the poison message
        self.assertEqual(db.folders['INBOX']['backfill_cursor_uid'], 2)
        self.assertIn('could not be stored', db.folders['INBOX']['last_error'])


class LargeMessagesAndAttachments(unittest.TestCase):
    def test_oversized_message_stores_headers_only(self):
        db, imap, deps = setup(0, MAX_MESSAGE_BYTES=200)
        imap.add_msg('INBOX', raw_mail('big@x', subject='Huge', body='y' * 500))
        imap.add_msg('INBOX', raw_mail('small@x', body='ok'))
        sync_mailbox('mbx-1', deps)
        big = db.messages['big@x']['uid_data']
        self.assertEqual(big['subject'], 'Huge')
        self.assertIn('too large', big['body_text'])
        self.assertEqual(big['attachments'], [])
        self.assertEqual(db.messages['small@x']['uid_data']['body_text'], 'ok')

    def test_attachments_are_uploaded_and_marked(self):
        db, imap, deps = setup(0)
        data = b'%PDF-1.4 resume bytes'
        imap.add_msg('INBOX', raw_mail('att@x', attach=('Résumé final.pdf'.encode('ascii', 'replace').decode(), base64.b64encode(data).decode())))
        sync_mailbox('mbx-1', deps)
        self.assertEqual(len(db.attachments), 1)
        a = next(iter(db.attachments.values()))
        self.assertEqual(a['state'], 'stored')
        self.assertRegex(a['storage_path'], r'^org-1/mbx-1/msg-att@x/att-1-R_sum_final\.pdf$|^org-1/mbx-1/msg-att@x/att-1-.+\.pdf$')
        self.assertEqual(deps.sb.storage.files[a['storage_path']][0], data)
        self.assertEqual(deps.sb.storage.files[a['storage_path']][1]['upsert'], 'true')
        self.assertEqual(len(a['sha256']), 64)
        self.assertNotIn('bytes', repr(db.called('imx_svc_ingest')))  # no bytes in the RPC JSON

    def test_attachments_skipped_when_disabled_or_too_big(self):
        db, imap, deps = setup(0)
        db.org['store_attachments'] = False
        imap.add_msg('INBOX', raw_mail('a1@x', attach=('a.pdf', base64.b64encode(b'x' * 100).decode())))
        sync_mailbox('mbx-1', deps)
        self.assertEqual([a['state'] for a in db.attachments.values()], ['skipped'])
        self.assertEqual(deps.sb.storage.files, {})

        db, imap, deps = setup(0)
        db.org['max_attachment_mb'] = 1
        imap.add_msg('INBOX', raw_mail('a2@x', attach=('big.bin', base64.b64encode(b'x' * (1024 * 1024 + 10)).decode())))
        sync_mailbox('mbx-1', deps)
        self.assertEqual([a['state'] for a in db.attachments.values()], ['skipped'])

    def test_upload_failure_marks_failed_without_losing_the_message(self):
        db, imap, deps = setup(0)
        imap.add_msg('INBOX', raw_mail('a3@x', attach=('a.pdf', base64.b64encode(b'x' * 100).decode())))

        class Boom:
            def upload(self, *a, **k):
                raise RuntimeError('storage down')
        deps.sb.storage.from_ = lambda bucket: Boom()
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual([a['state'] for a in db.attachments.values()], ['failed'])
        self.assertIn('a3@x', db.messages)


class SentCopies(unittest.TestCase):
    def test_missing_sent_copy_is_appended_once_present_copy_is_only_checked(self):
        db, imap, deps = setup(0)
        sync_mailbox('mbx-1', deps)
        # two app sends: the provider kept a copy of the first, not of the second
        imap.add_msg('Sent', raw_mail('kept@app.test', frm='owner@a.test'))
        db.sent_candidates = [{'id': 'row-kept', 'rfc_message_id': 'kept@app.test'},
                              {'id': 'row-lost', 'rfc_message_id': 'lost@app.test'}]
        deps.sb.storage.files['org-1/mbx-1/row-lost/raw.eml'] = (b'From: owner@a.test\r\nMessage-ID: <lost@app.test>\r\n\r\nbody', {})
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.sent_marks, {'row-kept': 'checked', 'row-lost': 'appended'})
        self.assertEqual(len(imap.appended), 1)
        name, raw, flags = imap.appended[0]
        self.assertEqual((name, flags), ('Sent', '\\Seen'))
        self.assertIn(b'lost@app.test', raw)
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(len(imap.appended), 1)           # marked rows are not candidates any more

    def test_append_failure_marks_nothing_so_it_retries(self):
        from mail_mirror.imap_client import ImapError
        db, imap, deps = setup(0)
        sync_mailbox('mbx-1', deps)
        db.sent_candidates = [{'id': 'row-x', 'rfc_message_id': 'x@app.test'}]
        deps.sb.storage.files['org-1/mbx-1/row-x/raw.eml'] = (b'raw', {})

        def boom(*a, **k):
            raise ImapError('APPEND refused')
        imap.append = boom
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.sent_marks, {})
        imap.append = lambda name, raw, flags='\\Seen': imap.appended.append((name, raw, flags))
        sync_mailbox('mbx-1', deps, force=True)
        self.assertEqual(db.sent_marks, {'row-x': 'appended'})

    def test_no_sent_folder_means_nothing_happens(self):
        db, imap, deps = setup(0)
        del imap.folders['Sent']
        db.sent_candidates = [{'id': 'r', 'rfc_message_id': 'x@app.test'}]
        res = sync_mailbox('mbx-1', deps)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(db.called('imx_svc_sent_copy_candidates'), [])
        self.assertEqual(imap.appended, [])


if __name__ == '__main__':
    unittest.main()
