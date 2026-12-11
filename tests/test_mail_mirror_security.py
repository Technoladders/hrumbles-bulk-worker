"""
tests/test_mail_mirror_security.py
Password encryption, SSRF / input validation, local JWT verification.

Run:
    python -m unittest tests.test_mail_mirror_security -v
"""
import socket
import time
import unittest

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from mail_mirror import settings
from mail_mirror.auth import verify_token_locally
from mail_mirror.crypto_utils import decrypt, encrypt
from mail_mirror.validate import (HostNotAllowed, ValidationError, clean_connection, clean_host_syntax, clean_port,
                                  is_public_ip, resolve_public, valid_email)

KEY = '11' * 32


class CryptoTests(unittest.TestCase):
    def test_round_trip_unique_nonce_and_wrong_key(self):
        a, b = encrypt('p@ss word!', KEY), encrypt('p@ss word!', KEY)
        self.assertNotEqual(a, b)
        self.assertNotIn('word', a)
        self.assertTrue(a.startswith('v1.'))
        self.assertEqual(decrypt(a, KEY), 'p@ss word!')
        self.assertEqual(decrypt(encrypt('pässwörd ✓', KEY), KEY), 'pässwörd ✓')
        with self.assertRaises(Exception):
            decrypt(a, '22' * 32)

    def test_tamper_and_bad_inputs(self):
        enc = encrypt('secret', KEY)
        v, nonce, ct = enc.split('.')
        with self.assertRaises(Exception):
            decrypt(f'{v}.{nonce}.{ct[:-4]}AAAA', KEY)
        with self.assertRaises(ValueError):
            decrypt('v2.a.b', KEY)
        with self.assertRaises(ValueError):
            encrypt('x', 'short')
        with self.assertRaises(ValueError):
            encrypt('x', '')


class Validation(unittest.TestCase):
    def test_email(self):
        self.assertTrue(valid_email('a.b+c@Example.com'))
        for bad in ('', 'a@b', 'a b@c.com', 'a@@c.com', '@c.com', 'a@c..com', None, 5, 'a@c.com\nBcc: x@y.com'):
            self.assertFalse(valid_email(bad), bad)

    def test_host_syntax(self):
        self.assertEqual(clean_host_syntax('IMAP.Example.com.', 'd'), 'imap.example.com')
        self.assertEqual(clean_host_syntax('', 'default.example'), 'default.example')
        self.assertEqual(clean_host_syntax(None, 'default.example'), 'default.example')
        for bad in ('a b.com', 'host/path', 'host:993', 'http://x.com', 'x.com;rm', 'a..b', '-x.com', 'x\n.com', 5):
            with self.assertRaises(ValidationError, msg=str(bad)):
                clean_host_syntax(bad, 'd')

    def test_ports(self):
        self.assertEqual(clean_port(None, 993), 993)
        self.assertEqual(clean_port('465', 1), 465)
        for bad in (0, 65536, -1, 'abc', True):
            with self.assertRaises(ValidationError, msg=str(bad)):
                clean_port(bad, 993)

    def test_connection_body(self):
        c = clean_connection({'email': ' Olive@A.test ', 'password': 'pw'}, settings)
        self.assertEqual((c['email'], c['username'], c['imap_host'], c['imap_port'], c['smtp_host'], c['smtp_port']),
                         ('olive@a.test', 'olive@a.test', 'imap.secureserver.net', 993, 'smtpout.secureserver.net', 465))
        self.assertTrue(c['imap_secure'] and c['smtp_secure'])
        c = clean_connection({'email': 'a@b.co', 'password': 'pw', 'imapPort': 143, 'smtpPort': 587}, settings)
        self.assertFalse(c['imap_secure'] or c['smtp_secure'])
        for body in ({'email': 'a@b.co'}, {'email': 'a@b.co', 'password': 'x' * 1025}, {'email': 'bad', 'password': 'p'},
                     {'email': 'a@b.co', 'password': 'p', 'imapHost': '10.0.0.1 evil'}, {'email': 'a@b.co', 'password': 'p', 'imapPort': 99999},
                     {'email': 'a@b.co', 'password': 'p', 'username': 'u\r\nx'}):
            with self.assertRaises(ValidationError, msg=str(body)):
                clean_connection(body, settings)
        self.assertEqual(clean_connection({'email': 'a@b.co', 'password': 'x' * 1024}, settings)['password'], 'x' * 1024)


class Ssrf(unittest.TestCase):
    def test_ip_classification(self):
        for ip in ('127.0.0.1', '10.1.2.3', '172.16.0.5', '192.168.1.1', '169.254.169.254', '0.0.0.0', '::1', 'fe80::1',
                   'fc00::1', '100.64.0.1', '::ffff:127.0.0.1', '224.0.0.1', '240.0.0.1'):
            self.assertFalse(is_public_ip(ip), ip)
        for ip in ('8.8.8.8', '93.184.216.34', '2606:4700:4700::1111'):
            self.assertTrue(is_public_ip(ip), ip)

    def test_literal_ips(self):
        for host in ('127.0.0.1', '10.0.0.8', '192.168.0.1', '169.254.169.254', '::1', '[::1]'.strip('[]')):
            with self.assertRaises(HostNotAllowed, msg=host):
                resolve_public(host)
        self.assertEqual(resolve_public('93.184.216.34'), '93.184.216.34')

    def test_names_resolving_to_private_addresses_are_rejected(self):
        def private(host, port, **kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', 993))]

        def mixed(host, port, **kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 993)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 993))]

        def public(host, port, **kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 993))]

        def nxdomain(host, port, **kw):
            raise socket.gaierror('nope')

        with self.assertRaises(HostNotAllowed):
            resolve_public('internal.example.com', resolver=private)
        with self.assertRaises(HostNotAllowed):
            resolve_public('rebind.example.com', resolver=mixed)
        with self.assertRaises(HostNotAllowed):
            resolve_public('localhost', resolver=lambda h, p, **kw: [(socket.AF_INET, 1, 6, '', ('127.0.0.1', 0))])
        with self.assertRaises(HostNotAllowed):
            resolve_public('missing.example.com', resolver=nxdomain)
        self.assertEqual(resolve_public('imap.example.com', resolver=public), '93.184.216.34')


class _FakeJwks:
    def __init__(self, public_key):
        self.key = public_key

    def get_signing_key_from_jwt(self, _token):
        return self


class JwtTests(unittest.TestCase):
    def test_hs256(self):
        secret = 's3cret-for-tests-only-0123456789abcdef'
        good = jwt.encode({'sub': 'u1', 'exp': int(time.time()) + 60}, secret, algorithm='HS256')
        self.assertEqual(verify_token_locally(good, secret)['sub'], 'u1')
        self.assertIsNone(verify_token_locally(good, 'other-secret-0123456789abcdefghijkl'))
        expired = jwt.encode({'sub': 'u1', 'exp': int(time.time()) - 5}, secret, algorithm='HS256')
        self.assertIsNone(verify_token_locally(expired, secret))
        with self.assertRaises(LookupError):
            verify_token_locally(good, '')
        self.assertIsNone(verify_token_locally('not-a-jwt', secret))

    def test_es256_via_jwks(self):
        priv = ec.generate_private_key(ec.SECP256R1())
        tok = jwt.encode({'sub': 'u2', 'exp': int(time.time()) + 60}, priv, algorithm='ES256')
        self.assertEqual(verify_token_locally(tok, '', _FakeJwks(priv.public_key()))['sub'], 'u2')
        other = ec.generate_private_key(ec.SECP256R1())
        self.assertIsNone(verify_token_locally(tok, '', _FakeJwks(other.public_key())))


if __name__ == '__main__':
    unittest.main()
