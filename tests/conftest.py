import shutil
from dataclasses import replace

import pytest

from order_agent.config import Settings
from order_agent.db import connect_readonly
from order_agent.seed import seed_database


@pytest.fixture(scope="session")
def seeded_db(tmp_path_factory):
    return seed_database(tmp_path_factory.mktemp("seed") / "shop.db")


@pytest.fixture
def settings(seeded_db, tmp_path):
    shop = tmp_path / "shop.db"
    shutil.copy(seeded_db, shop)
    s = Settings(shop_db=shop, drafts_db=tmp_path / "drafts.db")
    return replace(s, price_input_per_m=None, price_output_per_m=None)


@pytest.fixture
def ro(settings):
    conn = connect_readonly(settings.shop_db)
    yield conn
    conn.close()
