"""Keep the test suite away from the real workspace in data/.

Every test writes to a throwaway data folder. Tests that need a specific path still monkeypatch it.
"""

import os

import pytest

os.environ["MELODY_NO_WARM"] = "1"
# No embedding model load and no LLM rewrite calls in tests; tests that need them fake them.
os.environ["MELODY_NO_VECTORS"] = "1"
os.environ["MELODY_NO_REWRITE"] = "1"


@pytest.fixture(scope="session", autouse=True)
def throwaway_data_dir(tmp_path_factory):
    folder = tmp_path_factory.mktemp("melody-data")
    previous = os.environ.get("MELODY_DATA_DIR")
    os.environ["MELODY_DATA_DIR"] = str(folder)
    yield folder
    if previous is None:
        os.environ.pop("MELODY_DATA_DIR", None)
    else:
        os.environ["MELODY_DATA_DIR"] = previous
