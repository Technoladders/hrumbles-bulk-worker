"""
mail_mirror/validate.py - input validation shared by the routes and the
connection code: e-mail, host names (with SSRF protection), ports, ids.
"""

import ipaddress
import re
import socket
import uuid

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
HOST_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$')

MAX_PASSWORD = 1024


class ValidationError(ValueError):
    pass


class HostNotAllowed(ValidationError):
    pass


def valid_email(s) -> bool:
    return isinstance(s, str) and len(s) <= 254 and bool(EMAIL_RE.match(s.strip()))


def clean_email(s) -> str:
    if not valid_email(s):
        raise ValidationError('Enter a valid e-mail address.')
    return s.strip().lower()


def clean_port(v, default: int) -> int:
    if v is None or v == '':
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValidationError('Port must be a number between 1 and 65535.')
    if isinstance(v, bool) or not 1 <= n <= 65535:
        raise ValidationError('Port must be a number between 1 and 65535.')
    return n


def clean_host_syntax(v, default: str) -> str:
    if v is None or (isinstance(v, str) and not v.strip()):
        return default
    if not isinstance(v, str):
        raise ValidationError('Invalid server name.')
    h = v.strip().lower().rstrip('.')
    if not HOST_RE.match(h) or '..' in h:
        raise ValidationError('Server names may only contain letters, digits, dots and hyphens.')
    return h


def is_public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split('%')[0])
    except ValueError:
        return False
    if getattr(a, 'ipv4_mapped', None):
        a = a.ipv4_mapped
    return not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
                or a.is_reserved or a.is_unspecified or getattr(a, 'is_site_local', False)
                or (a.version == 4 and a in ipaddress.ip_network('100.64.0.0/10')))


def resolve_public(host: str, port: int = 0, resolver=socket.getaddrinfo) -> str:
    """Resolve `host` and return one public IP. Raises HostNotAllowed when the
    name is, or resolves to, a private / loopback / link-local / reserved
    address, or does not resolve. The caller connects to the returned IP (with
    the host name kept for TLS) so DNS cannot change between check and use."""
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not is_public_ip(host):
            raise HostNotAllowed('That server address is not allowed.')
        return host
    try:
        infos = resolver(host, port or None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        raise HostNotAllowed('Could not find that server. Check the server name.')
    ips = []
    for info in infos:
        ip = info[4][0]
        if not is_public_ip(ip):
            raise HostNotAllowed('That server address is not allowed.')
        ips.append(ip)
    if not ips:
        raise HostNotAllowed('Could not find that server. Check the server name.')
    return ips[0]


def clean_uuid(v) -> str:
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, AttributeError, TypeError):
        raise ValidationError('Invalid id.')


def clean_password(v) -> str:
    if not isinstance(v, str) or not v:
        raise ValidationError('Enter the mailbox password.')
    if len(v) > MAX_PASSWORD:
        raise ValidationError('The password is too long.')
    return v


def clean_connection(body: dict, defaults) -> dict:
    """Validated connection settings from a /mailboxes[/test] body. The password
    is returned under 'password' and must never be logged or echoed."""
    body = body or {}
    email_addr = clean_email(body.get('email'))
    username = body.get('username')
    if username is None or (isinstance(username, str) and not username.strip()):
        username = email_addr
    if not isinstance(username, str) or len(username) > 320 or re.search(r'[\r\n\x00]', username):
        raise ValidationError('Invalid username.')
    imap_port = clean_port(body.get('imapPort'), defaults.DEFAULT_IMAP_PORT)
    smtp_port = clean_port(body.get('smtpPort'), defaults.DEFAULT_SMTP_PORT)
    display = body.get('displayName')
    if display is not None:
        if not isinstance(display, str) or len(display) > 200 or re.search(r'[\r\n\x00]', display):
            raise ValidationError('Invalid display name.')
        display = display.strip() or None
    return {
        'email': email_addr,
        'username': username.strip(),
        'password': clean_password(body.get('password')),
        'display_name': display,
        'imap_host': clean_host_syntax(body.get('imapHost'), defaults.DEFAULT_IMAP_HOST),
        'imap_port': imap_port,
        'imap_secure': imap_port != 143,
        'smtp_host': clean_host_syntax(body.get('smtpHost'), defaults.DEFAULT_SMTP_HOST),
        'smtp_port': smtp_port,
        'smtp_secure': smtp_port != 587 and smtp_port != 25,
    }
