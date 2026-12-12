import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("TK_DATA", "/tmp/tunerkit-test-unused")
FIX = Path(__file__).parent / "fixtures"

from tunerkit import config, db  # noqa: E402


@pytest.fixture()
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "tunerkit.db")
    monkeypatch.setattr(config, "AUTH", False)
    db.init()
    return tmp_path


@pytest.fixture()
def guide_file(tmp_path):
    now = int(time.time())
    hour = now - now % 3600

    def t(e):
        return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(e))

    text = (FIX / "guide.xml").read_text()
    text = text.replace("START1", t(hour)).replace("STOP1", t(hour + 3600))
    text = text.replace("START2", t(hour + 3600)).replace("STOP2", t(hour + 7200))
    p = tmp_path / "guide.xml"
    p.write_text(text)
    return p
