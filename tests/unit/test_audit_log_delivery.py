# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Audit events must reach fd 1 regardless of stdout redirection in the process."""

import contextlib
import io
import sys
import threading

import pytest
import structlog

from app.observability import audit


@pytest.fixture
def configure_audit(monkeypatch):
    """Return a callable configuring structlog against the *current* fd 1.

    Must be called inside the test body: pytest suspends ``capfd`` between the
    setup and call phases, so a stream duplicated in a fixture would point at the
    wrong file.
    """
    saved = structlog.get_config()
    monkeypatch.setattr(audit, "_audit_stream", None)

    def configure() -> structlog.typing.FilteringBoundLogger:
        audit.setup_structlog()
        return structlog.get_logger("audit")

    yield configure
    stream = audit._audit_stream
    structlog.configure(**saved)
    if stream is not None:
        stream.close()


def test_audit_event_survives_concurrent_redirect_stdout(configure_audit, capfd):
    logger = configure_audit()
    ready = threading.Event()
    release = threading.Event()
    captured = io.StringIO()

    def hold_redirect() -> None:
        with contextlib.redirect_stdout(captured):
            ready.set()
            release.wait(timeout=5)

    worker = threading.Thread(target=hold_redirect)
    worker.start()
    assert ready.wait(timeout=5)
    try:
        logger.info("request_completed", route="prices:history")
    finally:
        release.set()
        worker.join()

    out = capfd.readouterr().out
    assert '"event": "request_completed"' in out
    assert "request_completed" not in captured.getvalue()


def test_audit_event_survives_permanently_replaced_stdout(
    configure_audit, capfd, monkeypatch
):
    logger = configure_audit()
    stale = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stale)

    logger.info("request_completed", route="options:chain")

    assert '"event": "request_completed"' in capfd.readouterr().out
    assert stale.getvalue() == ""


def test_audit_stream_is_created_once():
    first = audit._get_audit_stream()
    assert audit._get_audit_stream() is first
