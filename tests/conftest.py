import uuid
from dataclasses import replace

import pytest

from tagger import config, state
from tagger.immich_api import ImmichAPI
from tagger.writes import Writer
from tests.mock_immich import MockImmich


@pytest.fixture
def cfg(tmp_path):
    c = config.load({"IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path), "DRY_RUN": "false",
                     "IMMICH_URL": "http://immich", "IMMICH_MEDIA_PATH": str(tmp_path / "media")})
    return c


@pytest.fixture
def mock():
    return MockImmich()


@pytest.fixture
def api(mock, cfg):
    return ImmichAPI(cfg.immich_url, cfg.immich_api_key, client=mock.client(), writes_per_second=1000, backoff_base=0)


@pytest.fixture
def sessions():
    return state.session_factory(state.make_engine(":memory:"))


class Owners:
    """Fake owner lookup standing in for ImmichDB.owners()."""

    def __init__(self):
        self.map: dict[str, str] = {}

    def __call__(self, ids):
        return {a: self.map[a] for a in ids if a in self.map}


@pytest.fixture
def owners():
    return Owners()


@pytest.fixture
def writer(cfg, api, owners):
    return Writer(cfg, api, owners)


def new_id() -> str:
    return str(uuid.uuid4())
