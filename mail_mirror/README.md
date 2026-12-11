# mail_mirror - IMAP Mailbox Mirror (`imx_*`)

VPS half of the IMAP Mailbox Mirror. Connects an individual IMAP/SMTP mailbox
(first target: GoDaddy Professional Email / Titan) and mirrors the complete
mailbox into threaded conversations in Supabase. The contract (HTTP API, RPCs,
decisions) lives in
`Hrumbles-Front-End_UI/supabase/pending-approval/imap_mailbox/README.md`;
threading, de-duplication by Message-ID and deletion rules are in the SQL
(`imx_02_engine.sql`), not here.

Self-contained: nothing outside this package is modified except two lines in
`app.py` (`from mail_mirror import register_mail_mirror`,
`register_mail_mirror(app, scheduler)`).

## Setup

1. Generate a key (separate from `SMTP_ENCRYPTION_KEY` / `INTAKE_ENCRYPTION_KEY`):

       python -c "import secrets; print(secrets.token_hex(32))"

2. `/opt/hrumbles-bulk-worker/.env`:

       MAILMIRROR_ENCRYPTION_KEY=<64 hex>
       # optional
       MAIL_MIRROR_ENABLED=true          # "false" = kill switch: registers no route and no job
       SUPABASE_JWT_SECRET=...           # verifies HS256 user tokens locally (else JWKS / Supabase Auth)
       MAIL_MIRROR_TICK_SECONDS=20  MAIL_MIRROR_CONCURRENCY=3
       MAIL_MIRROR_MESSAGES_PER_TICK=150  MAIL_MIRROR_SECONDS_PER_TICK=90  MAIL_MIRROR_BATCH_SIZE=25
       MAIL_MIRROR_LIVE_POLL_SECONDS=60  MAIL_MIRROR_OTHER_POLL_SECONDS=300  MAIL_MIRROR_FLAG_PASS_SECONDS=600
       MAIL_MIRROR_MAX_MESSAGE_BYTES=104857600

   It uses the service's existing `SUPABASE_URL` / `SUPABASE_SERVICE_KEY`.
3. Apply `imx_01` - `imx_03` SQL first (owner), deploy the worker, then open the
   gate with `imx_04_activation_TEMPLATE.sql`. Closing `imx_engine_gate` stops
   syncing at the next tick; nothing is lost.

Tests (no network): `python -m unittest discover -s tests -p "test_mail_mirror_*.py"`

## How it plugs in

- Routes: blueprint `/api/mail-mirror` (`routes.py`), bearer Supabase JWT checked by
  `auth.py` (`imx_svc_employee_access`, cached 60 s). The app's existing
  `CORS(app, resources={'/api/*': ...})` covers it.
- Scheduler: job `mail_mirror_tick` (`max_instances=1`, `coalesce`). Each tick runs
  `imx_svc_reconcile()`, `imx_svc_list_syncable(50)`, keeps mailboxes that are due and
  syncs them in a bounded thread pool. Every mailbox has a lease
  (`imx_svc_lease_acquire`, 2x the time budget), a message budget and a wall-clock budget.
- Per mailbox (`sync.py`): one IMAP connection; LIST -> `imx_svc_upsert_folders`;
  live pass (new UIDs) -> Sent copies of app sends -> backfill (oldest first, up to the
  UID seen at first sight, cursor advanced only after a batch is stored) -> flag /
  deletion diff every 10 minutes -> one orphan sweep after a UIDVALIDITY reset.
- Attachments: bytes go to the private bucket `imx-attachments` at
  `{org}/{mailbox}/{message}/{attachment_id}-{safe_name}`, never through the RPC JSON.
- Sending: `send.py` records the message first (`imx_svc_begin_send`, idempotent by
  `requestId`), then SMTP. A failure before the DATA command is `failed`; any failure
  after DATA started, an unclear drop or a non-250 final reply is `indeterminate`
  and is never retried automatically.

## Safety properties

- Passwords: AES-256-GCM (`v1.<nonce>.<ct>`), decrypted only in memory for one
  connection, never logged, never returned by any route.
- TLS certificates are always verified; plain IMAP/SMTP is refused unless STARTTLS is offered.
- SSRF: host names are letters/digits/dots/hyphens only; the name is resolved and
  refused if any address is private, loopback, link-local, CGNAT, multicast or reserved;
  the connection then goes to the checked IP (TLS still validates the host name), so DNS
  cannot change between check and use. The check is repeated at every sync.
- `/mailboxes/test` and `POST /mailboxes` are limited to 10 attempts per user per 10 minutes.

## What it does NOT do

- It never modifies the mailbox on the server: folders are opened with `EXAMINE`,
  bodies fetched with `BODY.PEEK[]` (nothing is marked read), no STORE / EXPUNGE /
  COPY / MOVE / DELETE. The single write is `APPEND` of the app-sent message to the
  Sent folder when the provider did not save a copy (checked by Message-ID, only for
  sends younger than 3 hours, marked via `imx_svc_mark_sent_copy`).
- It does not use IDLE (polling only), CONDSTORE / QRESYNC (flags are diffed), or
  Gmail/Graph APIs.
- Messages larger than 100 MB are stored headers-only; HTML bodies over 1.5 MB keep
  only the text version.
- It does not touch `sxr_*`, `gmb_*`, `invite_mail_*`, `hr_org_smtp_configs`, outreach or SES.

## Files

`settings.py` env + tuning, `crypto_utils.py` AES-GCM, `auth.py` bearer check,
`validate.py` input + SSRF, `rpc.py` Supabase RPC helper, `imap_client.py` read-only
IMAP wrapper, `mime_parse.py` RFC822 -> ingest JSON, `sync.py` per-mailbox sync,
`attachments.py` storage, `send.py` SMTP, `routes.py` HTTP API, `worker.py` tick.
