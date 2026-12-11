"""
mail_mirror/rpc.py - the only place that talks to Supabase RPCs (imx_svc_*).

`config` (which needs the service's env vars) is imported lazily so the package
can be imported, and unit tested, without it.
"""

import logging
import time

logger = logging.getLogger(__name__)

_TRANSIENT_HINTS = ('protocol', 'timeout', 'connect', 'disconnect', 'readerror', 'writeerror', 'pool')


def get_supabase():
    from config import supabase  # the service's existing client
    return supabase


def err_text(e: Exception) -> str:
    """Readable message from a postgrest APIError or any exception."""
    msg = getattr(e, 'message', None)
    if isinstance(msg, str) and msg:
        return msg
    if e.args and isinstance(e.args[0], dict):
        return str(e.args[0].get('message') or e.args[0])
    return str(e)


def _is_transient(e: Exception) -> bool:
    if getattr(e, 'code', None) or getattr(e, 'details', None):
        return False  # a database error, not a network blip
    name = type(e).__name__.lower()
    return any(h in name for h in _TRANSIENT_HINTS)


def rpc(sb, name: str, params: dict | None = None, retries: int = 2):
    """Call an RPC and return its data. Retries only network-level blips."""
    attempt = 0
    while True:
        try:
            return sb.rpc(name, params or {}).execute().data
        except Exception as e:
            if attempt < retries and _is_transient(e):
                attempt += 1
                time.sleep(0.4 * attempt)
                continue
            raise
