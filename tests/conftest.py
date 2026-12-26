import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from alpaca_fake import Paper  # noqa: E402
from exec_fixtures import PROTOCOLS, build_world  # noqa: E402


@pytest.fixture
def paper(tmp_path, monkeypatch) -> Paper:
    """A gateway on a synthetic Alpaca paper account."""
    return Paper(tmp_path, monkeypatch)


@pytest.fixture
def world(tmp_path):
    """A gateway on a simulated broker."""
    return build_world(tmp_path)


@pytest.fixture(params=list(PROTOCOLS))
def mode(request):
    """Each generation of the protocol: the server asks, or returns the question."""
    return request.param
