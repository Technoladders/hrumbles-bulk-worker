"""
mail_mirror - IMAP Mailbox Mirror (imx_*).

Connect an individual IMAP/SMTP mailbox (first target: GoDaddy Professional
Email / Titan) and mirror it - every received and sent message, including mail
sent straight from webmail - into threaded conversations in Supabase, with
attachments stored. Self-contained: own blueprint, own scheduler job, own
Supabase RPCs (imx_svc_*); nothing in mail_intake, the bulk or YOHR pipelines
is touched.

Usage in app.py (same pattern as register_mail_intake):
    from mail_mirror import register_mail_mirror
    register_mail_mirror(app, scheduler)
"""

import logging

logger = logging.getLogger(__name__)


def register_mail_mirror(app, scheduler) -> None:
    from . import settings

    if not settings.ENABLED:
        logger.info('[mail_mirror] disabled (MAIL_MIRROR_ENABLED=false)')
        return

    from .crypto_utils import _key
    try:
        _key(settings.ENCRYPTION_KEY_HEX)
    except ValueError:
        logger.warning('[mail_mirror] MAILMIRROR_ENCRYPTION_KEY is missing or invalid: connecting and syncing mailboxes will fail until it is set')

    from .routes import bp
    app.register_blueprint(bp)

    scheduler.add_job(
        func=_tick,
        trigger='interval', seconds=settings.TICK_SECONDS,
        id='mail_mirror_tick',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=settings.TICK_SECONDS,
        replace_existing=True,
    )
    logger.info(f'[mail_mirror] registered: /api/mail-mirror, tick every {settings.TICK_SECONDS}s, concurrency {settings.CONCURRENCY}')


def _tick() -> None:
    try:
        from .routes import get_deps
        from .worker import tick
        tick(get_deps())
    except Exception as e:  # never let one bad tick kill the scheduler job
        logger.error(f'[mail_mirror] tick failed: {e}', exc_info=True)
