import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def open_rooms(monkeypatch):
    # New rooms need an account by default. Most tests are about what happens in a room,
    # so they let anyone start one; the tests about accounts switch it back.
    monkeypatch.setenv("KARAQUEUE_NEW_ROOMS", "anyone")


@pytest.fixture(autouse=True)
def close_downloads(monkeypatch):
    # Every Downloads starts worker threads. Tests build them directly or through the app and
    # mostly never close them, so close whatever a test made once it is over.
    from karaqueue import downloads

    made = []
    init = downloads.Downloads.__init__

    def tracked(self, *args, **kwargs):
        init(self, *args, **kwargs)
        made.append(self)
    monkeypatch.setattr(downloads.Downloads, "__init__", tracked)
    yield
    for item in made:
        item.close()


@pytest.fixture
def page_script():
    """Runs a script against a page's own code in node, on the stand-in browser in pagebox.js. The
    script gets `open`, `settle` and `assert`, and may await."""
    if not shutil.which("node"):
        pytest.skip("needs node")

    def run(script):
        box = Path(__file__).with_name("pagebox.js").as_posix()
        done = subprocess.run(["node", "-e", f"""const {{ open, settle, assert }} = require("{box}");
(async () => {{ {script} }})().then(() => process.exit(0), (e) => {{ console.error(e); process.exit(1); }});"""],
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
    return run
