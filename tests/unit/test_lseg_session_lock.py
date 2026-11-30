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

"""Concurrent LSEG session creation is serialised."""

import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.providers.lseg import LSEGProvider


def test_concurrent_get_session_creates_exactly_one_session():
    provider = LSEGProvider()
    created: list[object] = []
    start = threading.Barrier(3)

    def fake_create() -> None:
        time.sleep(0.05)  # widen the race window
        session = SimpleNamespace(opened=True)
        created.append(session)
        provider._session = session
        provider._session_created_at = datetime.now(UTC)

    results: list[object] = []

    def call() -> None:
        start.wait(timeout=5)
        results.append(provider._get_session())

    with patch("app.providers.lseg.rd.session") as rd_session:
        rd_session.get_default.side_effect = lambda: provider._session
        provider._create_session = fake_create  # type: ignore[method-assign]
        threads = [threading.Thread(target=call) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

    assert len(created) == 1
    assert len(results) == 3
    assert all(r is created[0] for r in results)
