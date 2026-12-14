"""
mail_mirror/settings.py - IMAP Mailbox Mirror configuration.

Environment (/opt/hrumbles-bulk-worker/.env):

  MAILMIRROR_ENCRYPTION_KEY   64 hex chars (32 bytes). Encrypts mailbox passwords
                              (AES-256-GCM). Separate from SMTP_ENCRYPTION_KEY and
                              INTAKE_ENCRYPTION_KEY. Generate with:
                                python -c "import secrets; print(secrets.token_hex(32))"
  MAIL_MIRROR_ENABLED         "false" registers nothing (kill switch). Default true.
  SUPABASE_JWT_SECRET         optional; verifies HS256 user tokens locally
  MAIL_MIRROR_*               optional tuning, see below

SUPABASE_URL / SUPABASE_SERVICE_KEY are the service's existing ones (config.py).
"""

import os


def _num(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, ''))
        return v if v > 0 else default
    except ValueError:
        return default


ENABLED = os.getenv('MAIL_MIRROR_ENABLED', 'true').strip().lower() not in ('0', 'false', 'no')

SUPABASE_URL = os.getenv('SUPABASE_URL', '').rstrip('/')
SUPABASE_JWT_SECRET = os.getenv('SUPABASE_JWT_SECRET', '')

ENCRYPTION_KEY_HEX = os.getenv('MAILMIRROR_ENCRYPTION_KEY', '')

# Scheduler -------------------------------------------------------------------
TICK_SECONDS = int(_num('MAIL_MIRROR_TICK_SECONDS', 20))
CONCURRENCY = int(_num('MAIL_MIRROR_CONCURRENCY', 3))
LIST_LIMIT = 50

# Per mailbox, per tick budgets. The lease is held for 2x the time budget.
MESSAGES_PER_TICK = int(_num('MAIL_MIRROR_MESSAGES_PER_TICK', 150))
SECONDS_PER_TICK = _num('MAIL_MIRROR_SECONDS_PER_TICK', 90)
BATCH_SIZE = int(_num('MAIL_MIRROR_BATCH_SIZE', 25))
FETCH_GAP_SECONDS = _num('MAIL_MIRROR_FETCH_GAP_SECONDS', 0.25)
# Messages are fetched in groups whose total size stays below this many bytes.
FETCH_GROUP_BYTES = int(_num('MAIL_MIRROR_FETCH_GROUP_BYTES', 40 * 1024 * 1024))
# One ingest RPC carries at most about this much JSON.
INGEST_PAYLOAD_BYTES = int(_num('MAIL_MIRROR_INGEST_PAYLOAD_BYTES', 5 * 1024 * 1024))

# Poll intervals ----------------------------------------------------------------
LIVE_POLL_SECONDS = _num('MAIL_MIRROR_LIVE_POLL_SECONDS', 60)       # INBOX / Sent
OTHER_POLL_SECONDS = _num('MAIL_MIRROR_OTHER_POLL_SECONDS', 300)    # every other folder
FLAG_PASS_SECONDS = _num('MAIL_MIRROR_FLAG_PASS_SECONDS', 600)      # flags + deletions
FLAG_FETCH_CHUNK = 1000
DELETE_CHUNK = 500

# Messages / attachments -------------------------------------------------------------
MAX_MESSAGE_BYTES = int(_num('MAIL_MIRROR_MAX_MESSAGE_BYTES', 100 * 1024 * 1024))
MAX_BODY_HTML_CHARS = 1_500_000
MAX_BODY_TEXT_CHARS = 2_000_000
ATTACHMENT_BUCKET = 'imx-attachments'
SIGNED_URL_SECONDS = 600

# Connection defaults (GoDaddy Professional Email / Titan) ----------------------------------
DEFAULT_IMAP_HOST = 'imap.secureserver.net'
DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_HOST = 'smtpout.secureserver.net'
DEFAULT_SMTP_PORT = 465
IMAP_TIMEOUT = _num('MAIL_MIRROR_IMAP_TIMEOUT', 45)
SMTP_TIMEOUT = 30
TEST_TIMEOUT = 15
EHLO_NAME = os.getenv('MAIL_MIRROR_EHLO_NAME', 'localhost')

# Sending limits ------------------------------------------------------------------------------
MAX_RECIPIENTS = 100
MAX_SEND_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_SEND_BODY_CHARS = 5_000_000
MAX_REQUEST_BYTES = 40 * 1024 * 1024

# Route rate limit: test/connect attempts per user
RATE_LIMIT_ATTEMPTS = 10
RATE_LIMIT_WINDOW_SECONDS = 600

# Gmail / Outlook mailboxes (imx_09) ----------------------------------------------------------
# "false" stops syncing and sending for Gmail / Outlook mailboxes only (IMAP keeps working).
OAUTH_ENABLED = os.getenv('MAIL_MIRROR_OAUTH_ENABLED', 'true').strip().lower() not in ('0', 'false', 'no')
OAUTH_TOKEN_URL = os.getenv('MAIL_MIRROR_OAUTH_TOKEN_URL', '').strip() or (
    f'{SUPABASE_URL}/functions/v1/imx-oauth-token' if SUPABASE_URL else '')
# Messages fetched per API page (Gmail list / Graph delta page size)
OAUTH_PAGE_SIZE = 25
# After a lost Gmail history cursor / Graph delta token, look this many days back for missed mail
OAUTH_RESCAN_DAYS = 7
GMAIL_FOLDERS = (('INBOX', 'inbox'), ('SENT', 'sent'))
GRAPH_FOLDERS = (('Inbox', 'inbox'), ('Sent Items', 'sent'))

AUTH_HINT = ('Check the password. For GoDaddy Professional Email also enable '
             '"Enable Titan on other apps" in webmail settings, and use an app '
             'password if two-factor is on.')
