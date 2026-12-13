"""Isolate project creation from the deployment's Agent database."""

from uuid import UUID

import pytest


@pytest.fixture(autouse=True)
def production_positions(monkeypatch):
    from production import services
    from studio import positions

    bindings = {role: str(UUID(int=index)) for index, role in enumerate(positions.REQUIRED, 1)}
    monkeypatch.setattr(services, "production_agents", lambda: bindings.copy(), raising=False)
    return bindings
