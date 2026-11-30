import logging
import os
from typing import TextIO, cast

import structlog

# Dedicated stream on a duplicate of file descriptor 1. structlog's PrintLogger
# resolves ``sys.stdout`` at call time when it is given the original stdout, so
# a process-global ``redirect_stdout`` (LSEG session opening) could swallow audit
# events, or leave a stale StringIO behind as ``sys.stdout``. A text stream that
# owns its own fd never looks at ``sys.stdout``.
_audit_stream: TextIO | None = None


def _get_audit_stream() -> TextIO:
    """Return the module-global, line-buffered audit stream (created once)."""
    global _audit_stream
    if _audit_stream is None or _audit_stream.closed:
        _audit_stream = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
    return _audit_stream


class _AuditStream:
    """File-like handle that always writes to the module-global audit stream.

    structlog binds (and caches) its logger once; going through this handle keeps
    the target replaceable (tests) without ever consulting ``sys.stdout``.
    """

    def write(self, text: str) -> int:
        return _get_audit_stream().write(text)

    def flush(self) -> None:
        _get_audit_stream().flush()


def setup_structlog() -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.CallsiteParameterAdder(
                {
                    structlog.processors.CallsiteParameter.MODULE,
                    structlog.processors.CallsiteParameter.FUNC_NAME,
                    structlog.processors.CallsiteParameter.LINENO,
                }
            ),
            structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.PrintLoggerFactory(file=cast(TextIO, _AuditStream())),
        cache_logger_on_first_use=True,
    )


audit_log = structlog.get_logger("audit")
