"""
tests/test_mail_mirror_mime.py
RFC822 bytes -> the imx_svc_ingest message JSON.

Run:
    python -m unittest tests.test_mail_mirror_mime -v
"""
import base64
import json
import unittest

from mail_mirror.mime_parse import html_to_text, normalize_message_id, parse_message, sanitize_filename

INTERNAL = '2026-12-01T05:00:01Z'


def parse(raw: bytes, **kw):
    return parse_message(raw, uid=7, flags=kw.pop('flags', ['\\Seen']), internal_date=INTERNAL, **kw)


class ThreadingAndHeaders(unittest.TestCase):
    def test_threading_headers_and_addresses(self):
        raw = (b'From: =?utf-8?q?Jos=C3=A9_Garc=C3=ADa?= <Jose@Example.COM>\r\n'
               b'To: "A, B" <a@x.com>, b@y.com\r\nCc: c@z.com\r\nBcc: hidden@q.com\r\nReply-To: Boss <boss@x.com>\r\n'
               b'Subject: Re: Java role\r\nMessage-ID: <  abc@x.com >\r\nIn-Reply-To: <parent@x.com>\r\n'
               b'References: <r1@x.com>\r\n\t<parent@x.com>\r\n'
               b'Date: Tue, 01 Dec 2026 10:00:00 +0530\r\nList-Unsubscribe: <mailto:u@x.com>\r\nX-Mailer: Foo 1.0\r\n'
               b'Content-Type: text/plain; charset=utf-8\r\n\r\nHello there\r\n')
        m, blobs = parse(raw)
        self.assertEqual(m['rfc_message_id'], 'abc@x.com')
        self.assertEqual(m['in_reply_to'], 'parent@x.com')
        self.assertEqual(m['references'], ['r1@x.com', 'parent@x.com'])
        self.assertEqual((m['from_email'], m['from_name']), ('jose@example.com', 'José García'))
        self.assertEqual(m['to'], ['a@x.com', 'b@y.com'])
        self.assertEqual((m['cc'], m['bcc'], m['reply_to']), (['c@z.com'], ['hidden@q.com'], 'boss@x.com'))
        self.assertEqual(m['date'], '2026-12-01T04:30:00Z')
        self.assertEqual(m['internal_date'], INTERNAL)
        self.assertTrue(m['seen'])
        self.assertFalse(m['flagged'])
        self.assertEqual(m['headers'], {'list-unsubscribe': '<mailto:u@x.com>', 'x-mailer': 'Foo 1.0'})
        self.assertEqual(m['body_text'], 'Hello there')
        self.assertEqual(m['snippet'], 'Hello there')
        self.assertEqual(m['kind'], 'message')
        self.assertEqual(blobs, {})
        json.dumps(m)  # JSON-able

    def test_folded_and_encoded_subject(self):
        raw = (b'From: a@x.com\r\nSubject: =?utf-8?B?SGVsbG8g?=\r\n =?utf-8?Q?W=C3=B6rld?= and\r\n more text\r\n'
               b'Message-ID: <s@x>\r\n\r\nbody')
        m, _ = parse(raw)
        self.assertEqual(m['subject'], 'Hello Wörld and more text')

    def test_missing_message_id_is_synthesized_and_stable(self):
        raw = b'From: a@x.com\r\nTo: b@x.com\r\nSubject: No id\r\nDate: Tue, 01 Dec 2026 10:00:00 +0000\r\n\r\nbody'
        m1, _ = parse(raw)
        m2, _ = parse(raw)
        self.assertRegex(m1['rfc_message_id'], r'^noid-[0-9a-f]{40}@imx\.local$')
        self.assertEqual(m1['rfc_message_id'], m2['rfc_message_id'])
        other, _ = parse(raw.replace(b'No id', b'Another'))
        self.assertNotEqual(m1['rfc_message_id'], other['rfc_message_id'])

    def test_normalize_message_id(self):
        self.assertEqual(normalize_message_id(' <a@b> '), 'a@b')
        self.assertEqual(normalize_message_id('a@b'), 'a@b')
        self.assertIsNone(normalize_message_id('  '))

    def test_bad_date_falls_back_to_internal_date(self):
        m, _ = parse(b'From: a@x.com\r\nDate: not a date\r\nMessage-ID: <d@x>\r\n\r\nx')
        self.assertEqual(m['date'], INTERNAL)
        m, _ = parse(b'From: a@x.com\r\nDate: Mon, 01 Jan 1900 00:00:00 +0000\r\nMessage-ID: <d2@x>\r\n\r\nx')
        self.assertEqual(m['date'], INTERNAL)


class BodiesAndAttachments(unittest.TestCase):
    def test_html_only_gets_text_version(self):
        raw = (b'From: a@x.com\r\nMessage-ID: <h@x>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n'
               b'<html><head><style>p{}</style></head><body><p>Hello&nbsp;<b>World</b></p><script>x()</script><p>Bye</p></body></html>')
        m, _ = parse(raw)
        self.assertEqual(m['body_text'], 'Hello World\nBye')
        self.assertIn('<b>World</b>', m['body_html'])

    def test_alternative_prefers_both(self):
        raw = (b'From: a@x.com\r\nMessage-ID: <alt@x>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary="X"\r\n\r\n'
               b'--X\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nplain version\r\n'
               b'--X\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>html version</p>\r\n--X--\r\n')
        m, _ = parse(raw)
        self.assertEqual(m['body_text'], 'plain version')
        self.assertEqual(m['body_html'], '<p>html version</p>')

    def test_attachments_inline_cid_and_stable_part_index(self):
        pdf = b'%PDF-1.4 fake pdf bytes'
        png = b'\x89PNG fake'
        raw = (b'From: a@x.com\r\nMessage-ID: <att@x>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="M"\r\n\r\n'
               b'--M\r\nContent-Type: multipart/related; boundary="R"\r\n\r\n'
               b'--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>see <img src="cid:logo@x"></p>\r\n'
               b'--R\r\nContent-Type: image/png\r\nContent-ID: <logo@x>\r\nContent-Disposition: inline; filename="logo.png"\r\n'
               b'Content-Transfer-Encoding: base64\r\n\r\n' + base64.b64encode(png) + b'\r\n--R--\r\n'
               b'--M\r\nContent-Type: application/pdf; name="=?utf-8?Q?r=C3=A9sum=C3=A9.pdf?="\r\n'
               b'Content-Disposition: attachment; filename="../evil/r\xc3\xa9sum\xc3\xa9?.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
               + base64.b64encode(pdf) + b'\r\n--M--\r\n')
        m, blobs = parse(raw)
        again, blobs2 = parse(raw)
        self.assertEqual([a['part_index'] for a in m['attachments']], [a['part_index'] for a in again['attachments']])
        self.assertEqual(len(m['attachments']), 2)
        logo, doc = m['attachments']
        self.assertTrue(logo['is_inline'])
        self.assertEqual(logo['content_id'], 'logo@x')
        self.assertEqual(logo['mime_type'], 'image/png')
        self.assertFalse(doc['is_inline'])
        self.assertNotIn('/', doc['filename'])
        self.assertNotIn('?', doc['filename'])
        self.assertTrue(doc['filename'].endswith('.pdf'))
        self.assertEqual(doc['size'], len(pdf))
        self.assertEqual(blobs[doc['part_index']], pdf)
        self.assertEqual(blobs[logo['part_index']], png)
        self.assertTrue(m['has_attachments'])  # the pdf
        self.assertIn('see', m['body_text'])

    def test_attached_email_is_one_attachment_not_the_body(self):
        raw = (b'From: a@x.com\r\nMessage-ID: <fw@x>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="M"\r\n\r\n'
               b'--M\r\nContent-Type: text/plain\r\n\r\nSee attached.\r\n'
               b'--M\r\nContent-Type: message/rfc822\r\n\r\nFrom: z@z.com\r\nSubject: Inner mail\r\n\r\ninner body text\r\n--M--\r\n')
        m, blobs = parse(raw)
        self.assertEqual(m['body_text'], 'See attached.')
        self.assertEqual(len(m['attachments']), 1)
        self.assertEqual(m['attachments'][0]['filename'], 'Inner mail.eml')
        self.assertIn(b'inner body text', list(blobs.values())[0])

    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename('a/b\\c:d.txt'), 'a_b_c_d.txt')
        self.assertEqual(sanitize_filename(''), 'attachment')
        self.assertLessEqual(len(sanitize_filename('x' * 400 + '.pdf')), 150)
        self.assertTrue(sanitize_filename('x' * 400 + '.pdf').endswith('.pdf'))

    def test_html_to_text(self):
        self.assertEqual(html_to_text('<div>a</div><div>b &amp; c</div>'), 'a\nb & c')


class Classification(unittest.TestCase):
    def test_auto_reply_by_header_and_subject(self):
        m, _ = parse(b'From: a@x.com\r\nSubject: hi\r\nAuto-Submitted: auto-replied\r\nMessage-ID: <1@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'auto_reply')
        m, _ = parse(b'From: a@x.com\r\nSubject: hi\r\nAuto-Submitted: no\r\nMessage-ID: <2@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'message')
        m, _ = parse(b'From: a@x.com\r\nSubject: hi\r\nPrecedence: bulk\r\nMessage-ID: <3@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'auto_reply')
        m, _ = parse(b'From: a@x.com\r\nSubject: Automatic reply: Java role\r\nMessage-ID: <4@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'auto_reply')
        m, _ = parse(b'From: a@x.com\r\nSubject: Out of Office until Monday\r\nMessage-ID: <5@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'auto_reply')
        m, _ = parse(b'From: a@x.com\r\nX-Autoreply: yes\r\nSubject: hello\r\nMessage-ID: <6@x>\r\n\r\nx')
        self.assertEqual(m['kind'], 'auto_reply')

    def _report(self, status, action='failed'):
        return (b'From: MAILER-DAEMON@mx.x.com\r\nTo: owner@a.test\r\nSubject: Undelivered Mail Returned to Sender\r\nMessage-ID: <b@x>\r\n'
                b'Auto-Submitted: auto-replied\r\nReturn-Path: <>\r\nMIME-Version: 1.0\r\n'
                b'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n\r\n'
                b'--B\r\nContent-Type: text/plain\r\n\r\nThis is the mail system.\r\n'
                b'--B\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.x.com\r\n\r\n'
                b'Final-Recipient: rfc822; gone@y.com\r\nAction: ' + action.encode() + b'\r\nStatus: ' + status.encode() + b'\r\n\r\n'
                b'--B--\r\n')

    def test_hard_bounce(self):
        m, _ = parse(self._report('5.1.1'))
        self.assertEqual(m['kind'], 'bounce_hard')
        self.assertEqual(m['attachments'], [])  # the report part is not a file

    def test_soft_bounce(self):
        m, _ = parse(self._report('4.2.2', action='delayed'))
        self.assertEqual(m['kind'], 'bounce_soft')

    def test_mailer_daemon_without_report_structure(self):
        m, _ = parse(b'From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\nSubject: Delivery Status Notification (Failure)\r\n'
                     b'Message-ID: <m1@x>\r\n\r\nThe response was: 550 5.1.1 user unknown')
        self.assertEqual(m['kind'], 'bounce_hard')
        m, _ = parse(b'From: postmaster@x.com\r\nSubject: Delayed Mail (still being retried)\r\nMessage-ID: <m2@x>\r\n\r\nWill retry. 4.4.1 timeout')
        self.assertEqual(m['kind'], 'bounce_soft')


class BounceInfo(unittest.TestCase):
    """What sequences need from a bounce: the original Message-ID (exact match), the failed recipient, the status."""

    def _dsn(self, original_part: bytes):
        return (b'From: MAILER-DAEMON@mx.x.com\r\nTo: owner@a.test\r\nSubject: Undelivered Mail Returned to Sender\r\nMessage-ID: <b@x>\r\n'
                b'Return-Path: <>\r\nMIME-Version: 1.0\r\n'
                b'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n\r\n'
                b'--B\r\nContent-Type: text/plain\r\n\r\nThis is the mail system.\r\n'
                b'--B\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.x.com\r\n\r\n'
                b'Final-Recipient: rfc822; Gone@Y.com\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n'
                + original_part + b'--B--\r\n')

    def test_dsn_with_attached_original(self):
        m, _ = parse(self._dsn(b'--B\r\nContent-Type: message/rfc822\r\n\r\nFrom: owner@a.test\r\nTo: gone@y.com\r\n'
                               b'Message-ID: <sxr.abc123@a.test>\r\nSubject: Hi\r\n\r\nbody\r\n'))
        self.assertEqual(m['kind'], 'bounce_hard')
        self.assertEqual(m['bounce'], {'original_message_id': '<sxr.abc123@a.test>', 'recipient': 'gone@y.com', 'status': '5.1.1'})

    def test_dsn_with_headers_only_original(self):
        m, _ = parse(self._dsn(b'--B\r\nContent-Type: text/rfc822-headers\r\n\r\nFrom: owner@a.test\r\nMessage-ID: <sxr.h1@a.test>\r\n\r\n'))
        self.assertEqual(m['bounce']['original_message_id'], '<sxr.h1@a.test>')

    def test_plain_mailer_daemon_text_falls_back_to_body(self):
        m, _ = parse(b'From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\nTo: owner@a.test\r\nSubject: Delivery Status Notification (Failure)\r\n'
                     b'Message-ID: <m1@x>\r\n\r\nYour message to nobody@dead.com failed.\r\nThe response was: 550 5.1.1 user unknown\r\n')
        self.assertEqual(m['kind'], 'bounce_hard')
        self.assertEqual(m['bounce']['recipient'], 'nobody@dead.com')  # not the owner, not the daemon
        self.assertEqual(m['bounce']['status'], '5.1.1')
        self.assertNotIn('original_message_id', m['bounce'])

    def test_ordinary_mail_has_no_bounce_block(self):
        m, _ = parse(b'From: a@x.com\r\nTo: b@y.com\r\nSubject: hi\r\nMessage-ID: <9@x>\r\n\r\nhello')
        self.assertNotIn('bounce', m)


class Robustness(unittest.TestCase):
    def test_malformed_charset_and_bytes_never_raise(self):
        raw = (b'From: =?x-unknown-charset?q?Bad_Name?= <a@x.com>\r\nSubject: =?bogus-8?B?!!notbase64!!?=\r\nMessage-ID: <bad@x>\r\n'
               b'Content-Type: text/plain; charset=totally-fake-charset\r\nContent-Transfer-Encoding: 8bit\r\n\r\n'
               b'caf\xe9 \xff\xfe broken \x00 nul')
        m, _ = parse(raw)
        self.assertEqual(m['from_email'], 'a@x.com')
        self.assertIn('caf', m['body_text'])
        self.assertNotIn('\x00', m['body_text'])
        json.dumps(m, ensure_ascii=False).encode('utf-8')  # valid UTF-8, no lone surrogates

    def test_raw_8bit_header_does_not_raise(self):
        m, _ = parse(b'From: a@x.com\r\nSubject: caf\xc3\xa9 \xff\r\nMessage-ID: <e@x>\r\n\r\nx')
        self.assertTrue(m['subject'].startswith('caf'))

    def test_garbage_input(self):
        for raw in (b'', b'\x00\x01\x02', b'not an email at all', b'From: \r\n\r\n', b'Content-Type: multipart/mixed\r\n\r\n--x\r\n'):
            m, blobs = parse(raw)
            self.assertIn('rfc_message_id', m)
            self.assertIsInstance(blobs, dict)
            json.dumps(m)

    def test_too_large_is_headers_only(self):
        raw = b'From: a@x.com\r\nSubject: Big\r\nMessage-ID: <big@x>\r\n\r\n'
        m, blobs = parse(raw, size=200 * 1024 * 1024, too_large=True)
        self.assertEqual(m['subject'], 'Big')
        self.assertIn('too large', m['body_text'])
        self.assertEqual((m['attachments'], blobs), ([], {}))
        self.assertEqual(m['size'], 200 * 1024 * 1024)

    def test_huge_html_dropped_but_text_kept(self):
        raw = (b'From: a@x.com\r\nMessage-ID: <hh@x>\r\nContent-Type: text/html\r\n\r\n<p>' + b'x' * 5000 + b'</p>')
        m, _ = parse(raw, max_html=1000)
        self.assertIsNone(m['body_html'])
        self.assertTrue(m['body_text'].startswith('xxx'))


if __name__ == '__main__':
    unittest.main()
