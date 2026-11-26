import pytest
from fastapi.testclient import TestClient

from app import db


@pytest.fixture()
def client(tmp_path):
    db_file = tmp_path / "ledger-test.db"
    db.configure(str(db_file))
    db.init_db()
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "ledger-service.db"
    db.configure(str(path))
    db.init_db()
    return str(path)
