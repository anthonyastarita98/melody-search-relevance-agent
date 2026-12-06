import asyncio

import pytest

from melody.connections import create_test_repo


def test_refuses_a_repo_name_outside_melody():
    with pytest.raises(ValueError):
        asyncio.run(create_test_repo("", "not-melody"))
