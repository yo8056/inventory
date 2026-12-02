import os
import sys
import tempfile
from pathlib import Path

import pytest

_tmp = tempfile.mkdtemp(prefix="moho-test-")
os.environ["VAR_DIR"] = _tmp
os.environ["DB_PATH"] = str(Path(_tmp) / "test.db")
os.environ["LLM_PROVIDER"] = "mock"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(scope="session", autouse=True)
def seeded():
    from app import seed
    seed.reset_all(keep_settings=False)
    yield


@pytest.fixture()
def cat():
    from app.intake.catalog import Catalog
    return Catalog()
