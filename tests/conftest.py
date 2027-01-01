import uuid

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


# ---- Postgres-backed fixtures (tests/pg.py) -----------------------------------

@pytest.fixture(scope="session")
def pg():
    from tests.pg import PgServer, pg_bindir

    bindir = pg_bindir()
    if bindir is None:
        pytest.skip("Postgres binaries not installed (initdb not found)")
    server = PgServer(bindir)
    server.start()
    yield server
    server.stop()


@pytest.fixture(scope="session")
def world(pg):
    from tests.world import build_world

    w = build_world()
    pg.create_db("world")
    with pg.connect("world") as c:
        w.lib.load(c)
    return w


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    """Shared by all tests: the synthetic libraries are the same every time, and
    writing thousands of files took most of each test's setup. Read-only."""
    return tmp_path_factory.mktemp("media")


@pytest.fixture
def context(context):
    """The browser tests': ten seconds is plenty, and the default of 30 makes a failure slow to show."""
    context.set_default_timeout(10_000)
    return context
