"""
tests/test_mail_mirror_imap.py
IMAP wrapper: folder-role detection, modified UTF-7, LIST / FETCH / SEARCH
parsing, and the read-only guarantee (EXAMINE, never SELECT or STORE).

Run:
    python -m unittest tests.test_mail_mirror_imap -v
"""
import imaplib
import unittest
from datetime import datetime, timezone

from mail_mirror.imap_client import (ImapAuthError, ImapClient, ImapError, decode_mutf7, detect_role, encode_mutf7,
                                     imap_date, parse_capabilities, parse_fetch, parse_list_line, parse_search, quote)


class RoleDetection(unittest.TestCase):
    def test_special_use_flags_win(self):
        self.assertEqual(detect_role('Gesendet', ['\\HasNoChildren', '\\Sent'], '/'), 'sent')
        self.assertEqual(detect_role('Papierkorb', ['\\Trash'], '/'), 'trash')
        self.assertEqual(detect_role('Spam', ['\\Junk'], '/'), 'junk')
        self.assertEqual(detect_role('Entwuerfe', ['\\Drafts'], '/'), 'drafts')
        self.assertEqual(detect_role('[Gmail]/All Mail', ['\\All'], '/'), 'archive')
        self.assertEqual(detect_role('Old', ['\\Archive'], '/'), 'archive')
        self.assertEqual(detect_role('Sent', ['\\Trash'], '/'), 'trash')  # flag beats name

    def test_name_heuristics(self):
        cases = {'INBOX': 'inbox', 'inbox': 'inbox', 'Sent': 'sent', 'Sent Items': 'sent', 'Sent Mail': 'sent',
                 'Drafts': 'drafts', 'Trash': 'trash', 'Deleted Items': 'trash', 'Bin': 'trash', 'Junk': 'junk',
                 'Spam': 'junk', 'Junk E-mail': 'junk', 'Archive': 'archive', 'All Mail': 'archive',
                 'Clients': 'other', 'INBOX/Clients': 'other'}
        for name, role in cases.items():
            self.assertEqual(detect_role(name, [], '/'), role, name)

    def test_hierarchy_uses_last_component(self):
        self.assertEqual(detect_role('INBOX.Sent', [], '.'), 'sent')
        self.assertEqual(detect_role('INBOX/Trash', [], '/'), 'trash')
        self.assertEqual(detect_role('INBOX', [], '.'), 'inbox')

    def test_modified_utf7_names_are_decoded_for_detection(self):
        ru = '\u041e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u043d\u044b\u0435'
        enc = encode_mutf7(ru)
        self.assertTrue(enc.startswith('&') and enc.isascii())
        self.assertEqual(decode_mutf7(enc), ru)
        self.assertEqual(detect_role(enc, [], '/'), 'other')
        # a localized Sent folder is recognised by its SPECIAL-USE flag even when the name is mUTF-7
        self.assertEqual(detect_role(enc, ['\\Sent'], '/'), 'sent')
        self.assertEqual(detect_role(encode_mutf7('Sent'), [], '/'), 'sent')
        # "Entw&APw-rfe" = Entwürfe
        self.assertEqual(decode_mutf7('Entw&APw-rfe'), 'Entwürfe')
        self.assertEqual(decode_mutf7('A &- B'), 'A & B')
        self.assertEqual(decode_mutf7('&broken'), '&broken')  # never raises

    def test_mutf7_round_trip(self):
        for s in ('Entwürfe', 'A & B', 'Gesendete Elemente', '已发送', 'Café/Über'):
            self.assertEqual(decode_mutf7(encode_mutf7(s)), s)


class ListParsing(unittest.TestCase):
    def test_quoted_names_delimiter_and_flags(self):
        p = parse_list_line(b'(\\HasNoChildren \\Sent) "/" "Sent Items"')
        self.assertEqual(p, {'name': 'Sent Items', 'delimiter': '/', 'flags': ['\\HasNoChildren', '\\Sent']})
        p = parse_list_line(b'() "." INBOX.Clients')
        self.assertEqual((p['name'], p['delimiter'], p['flags']), ('INBOX.Clients', '.', []))
        p = parse_list_line(b'(\\Noselect) NIL "Shared"')
        self.assertEqual((p['name'], p['delimiter']), ('Shared', None))
        p = parse_list_line(b'(\\HasNoChildren) "/" "Quote\\"d \\\\ name"')
        self.assertEqual(p['name'], 'Quote"d \\ name')

    def test_literal_form(self):
        p = parse_list_line((b'(\\HasNoChildren) "/" {11}', b'Weird Name!'))
        self.assertEqual(p['name'], 'Weird Name!')

    def test_garbage_is_ignored(self):
        self.assertIsNone(parse_list_line(b'garbage'))
        self.assertIsNone(parse_list_line(None))


class FetchParsing(unittest.TestCase):
    def test_body_fetch_with_uid_before_literal(self):
        data = [(b'1 (UID 5 FLAGS (\\Seen \\Flagged) INTERNALDATE "01-Dec-2026 10:00:00 +0530" BODY[] {12}', b'raw message!'), b')']
        r = parse_fetch(data)
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['uid'], r[0]['raw'], r[0]['flags']), (5, b'raw message!', ['\\Seen', '\\Flagged']))
        self.assertEqual(r[0]['internal_date'], '2026-12-01T04:30:00Z')

    def test_uid_after_literal_in_trailer(self):
        data = [(b'1 (BODY[] {5}', b'hello'), b' UID 9 FLAGS (\\Seen))', (b'2 (BODY[] {3}', b'abc'), b' UID 10 FLAGS ())']
        r = parse_fetch(data)
        self.assertEqual([(x['uid'], x['raw'], x['flags']) for x in r], [(9, b'hello', ['\\Seen']), (10, b'abc', [])])

    def test_meta_only_and_flags_only(self):
        data = [b'1 (UID 3 FLAGS () INTERNALDATE "02-Dec-2026 00:00:00 +0000" RFC822.SIZE 1234)', b'2 (UID 4 FLAGS (\\Seen))']
        r = parse_fetch(data)
        self.assertEqual((r[0]['uid'], r[0]['size'], r[0]['flags'], r[0]['raw']), (3, 1234, [], None))
        self.assertEqual(r[1]['flags'], ['\\Seen'])

    def test_search_and_misc(self):
        self.assertEqual(parse_search([b'3 1 2 2']), [1, 2, 3])
        self.assertEqual(parse_search([b'']), [])
        self.assertEqual(parse_search([None]), [])
        self.assertEqual(imap_date(datetime(2026, 12, 1, tzinfo=timezone.utc)), '01-Dec-2026')
        self.assertEqual(parse_capabilities(['IMAP4REV1', 'idle', 'UIDPLUS', 'SPECIAL-USE'])['idle'], True)
        self.assertEqual(quote('A "b" \\c'), '"A \\"b\\" \\\\c"')
        with self.assertRaises(ImapError):
            quote('bad\r\nname')


class FakeConn:
    """Stands in for imaplib.IMAP4_SSL."""
    def __init__(self):
        self.calls = []
        self.untagged_responses = {}
        self.capabilities = ('IMAP4REV1', 'IDLE')
        self.login_exc = None

    def select(self, mailbox='INBOX', readonly=False):
        self.calls.append(('select', mailbox, readonly))
        self.untagged_responses = {'UIDVALIDITY': [b'77'], 'UIDNEXT': [b'101'], 'EXISTS': [b'100'], 'HIGHESTMODSEQ': [b'5']}
        return 'OK', [b'100']

    def uid(self, command, *args):
        self.calls.append(('uid', command, *args))
        if command == 'SEARCH':
            return 'OK', [b'4 5 6']
        return 'OK', [b'1 (UID 4 FLAGS (\\Seen))']

    def login(self, u, p):
        self.calls.append(('login', u))
        if self.login_exc:
            raise self.login_exc
        return 'OK', [b'ok']

    def capability(self):
        return 'OK', [b'IMAP4REV1 IDLE']

    def logout(self):
        self.calls.append(('logout',))


class ReadOnlyWrapper(unittest.TestCase):
    def client(self):
        c = ImapClient('imap.test.example')
        c.conn = FakeConn()
        return c

    def test_examine_is_readonly_and_raw_name_is_quoted(self):
        c = self.client()
        info = c.examine('INBOX.Entw&APw-rfe')
        self.assertEqual(c.conn.calls[0], ('select', '"INBOX.Entw&APw-rfe"', True))  # readonly=True -> EXAMINE
        self.assertEqual(info, {'uidvalidity': 77, 'uidnext': 101, 'exists': 100, 'highestmodseq': 5})

    def test_only_search_and_peek_fetch_commands_are_issued(self):
        c = self.client()
        c.examine('INBOX')
        c.search_all()
        c.search_since(datetime(2026, 12, 1, tzinfo=timezone.utc))
        c.search_uid_range(10)
        c.search_message_id('abc@x')
        c.fetch_bodies([4])
        c.fetch_header(4)
        c.fetch_flags([4])
        c.fetch_meta([4])
        issued = {call[1] for call in c.conn.calls if call[0] == 'uid'}
        self.assertEqual(issued, {'SEARCH', 'FETCH'})
        fetches = [call for call in c.conn.calls if call[0] == 'uid' and call[1] == 'FETCH']
        for f in fetches:
            self.assertNotIn('STORE', f)
            self.assertNotIn('BODY[]', f[3])  # always PEEK
        self.assertIn('(UID BODY.PEEK[])', [f[3] for f in fetches])
        self.assertTrue(all(call[0] in ('select', 'uid') for call in c.conn.calls))
        self.assertIn(('uid', 'SEARCH', 'HEADER', 'Message-ID', '"<abc@x>"'), c.conn.calls)
        self.assertIn(('uid', 'SEARCH', 'UID', '10:*'), c.conn.calls)
        self.assertIn(('uid', 'SEARCH', 'SINCE', '01-Dec-2026'), c.conn.calls)

    def test_source_never_mentions_write_commands(self):
        import inspect
        import mail_mirror.imap_client as mod
        src = inspect.getsource(mod)
        for forbidden in ('.store(', "'STORE'", '.expunge(', '.copy(', '.delete(', '.create(', '.rename(', '.move('):
            self.assertNotIn(forbidden, src)

    def test_login_failure_is_auth_error_unless_throttled(self):
        c = self.client()
        c.conn.login_exc = imaplib.IMAP4.error('[AUTHENTICATIONFAILED] Invalid credentials')
        with self.assertRaises(ImapAuthError):
            c.login('u', 'p')
        c.conn.login_exc = imaplib.IMAP4.error('[UNAVAILABLE] too busy, try again later')
        with self.assertRaises(ImapError) as cm:
            c.login('u', 'p')
        self.assertNotIsInstance(cm.exception, ImapAuthError)
        c.conn.login_exc = imaplib.IMAP4.abort('socket error')
        with self.assertRaises(ImapError):
            c.login('u', 'p')


if __name__ == '__main__':
    unittest.main()
