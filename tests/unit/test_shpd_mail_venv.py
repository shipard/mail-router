"""bin/shpd-mail — venv state after an OS upgrade of Python (#208 U42–U44).

The bash functions run from the sourced script against a fake venv
directory and a fake `python3` in PATH: no root, no real venv.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SHPD_MAIL = Path(__file__).resolve().parents[2] / "bin" / "shpd-mail"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def write_exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def make_venv(root: Path, cfg: str | None = "version = 3.14.0\n", imports: bool = True,
              admin: bool = True, python: bool = True) -> Path:
    venv = root / "venv"
    venv.mkdir()
    if cfg is not None:
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n" + cfg)
    if python:
        write_exe(venv / "bin" / "python", "exit 0" if imports else "exit 1")
    if admin:
        write_exe(venv / "bin" / "shipard-mail-router-admin", "exit 0")
    return venv


def run(tmp_path: Path, script: str, *args: str, system: str = "3.14.2") -> str:
    """Source shpd-mail and run `script`; python3 in PATH reports `system`."""
    fakebin = tmp_path / "fakebin"
    write_exe(fakebin / "python3", f'echo "Python {system}"')
    env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}")
    out = subprocess.run(
        # $0 must differ from the sourced path, or the guard runs main.
        ["bash", "-c", f'source "{SHPD_MAIL}"; {script}', "test", *args],
        env=env, capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


def state(tmp_path: Path, venv: Path, system: str = "3.14.2") -> str:
    return run(tmp_path, 'venv_state "$1"; echo "$VENV_STATE $VENV_PY $SYS_PY"',
               str(venv), system=system)


def test_ok(tmp_path):
    assert state(tmp_path, make_venv(tmp_path)) == "ok 3.14 3.14"


def test_missing_directory(tmp_path):
    assert state(tmp_path, tmp_path / "nope").split()[0] == "missing"


def test_missing_python(tmp_path):
    assert state(tmp_path, make_venv(tmp_path, python=False)).split()[0] == "missing"


def test_stale_after_os_upgrade(tmp_path):
    # Ubuntu 24.04 → 26.04: the venv was made for 3.12, python3 is now 3.14.
    venv = make_venv(tmp_path, cfg="version = 3.12.3\n")
    assert state(tmp_path, venv) == "stale 3.12 3.14"


def test_stale_wins_over_import(tmp_path):
    # bin/python is a symlink to /usr/bin/python3 and imports nothing — the
    # state is still stale (recreate), not broken (reinstall).
    venv = make_venv(tmp_path, cfg="version = 3.12.3\n", imports=False)
    assert state(tmp_path, venv).split()[0] == "stale"


def test_bugfix_release_is_not_stale(tmp_path):
    venv = make_venv(tmp_path, cfg="version = 3.14.0\n")
    assert state(tmp_path, venv, system="3.14.2") == "ok 3.14 3.14"


def test_minor_with_two_digits(tmp_path):
    venv = make_venv(tmp_path, cfg="version = 3.1.4\n")
    assert state(tmp_path, venv, system="3.14.2").split()[0] == "stale"


def test_version_info_key(tmp_path):
    venv = make_venv(tmp_path, cfg="version_info = 3.12.3.final.0\n")
    assert state(tmp_path, venv) == "stale 3.12 3.14"


def test_version_preferred_over_version_info(tmp_path):
    venv = make_venv(tmp_path, cfg="version_info = 3.12.3.final.0\nversion = 3.14.0\n")
    assert state(tmp_path, venv) == "ok 3.14 3.14"


def test_spacing_around_equals(tmp_path):
    venv = make_venv(tmp_path, cfg="version=3.12.3\n")
    assert state(tmp_path, venv).split()[0] == "stale"


def test_broken_import(tmp_path):
    venv = make_venv(tmp_path, imports=False)
    assert state(tmp_path, venv) == "broken 3.14 3.14"


def test_broken_without_admin_entry_point(tmp_path):
    venv = make_venv(tmp_path, admin=False)
    assert state(tmp_path, venv).split()[0] == "broken"


@pytest.mark.parametrize("cfg", [None, "home = /usr/bin\n"])
def test_unknown_venv_version_is_never_stale(tmp_path, cfg):
    # Delete only on a sure mismatch: without a version the import decides.
    assert state(tmp_path, make_venv(tmp_path, cfg=cfg)).split()[0] == "ok"
    other = tmp_path / "b"
    other.mkdir()
    assert state(other, make_venv(other, cfg=cfg, imports=False)).split()[0] == "broken"


def test_unknown_system_version_is_never_stale(tmp_path):
    venv = make_venv(tmp_path, cfg="version = 3.12.3\n")
    assert state(tmp_path, venv, system="unknown").split()[0] == "ok"


# --- upgrade plan (U44) ---------------------------------------------------

PLAN = """
venv_state "$1"
VENV_STATE_DIR="$VENV_DIR"   # pretend it was the installed venv
git_src() { :; }             # empty diff: no incoming commits
upgrade_plan HEAD HEAD 0
echo "venv=$UP_VENV recreate=$UP_VENV_RECREATE deps=$UP_DEPS code=$UP_CODE restart=$UP_RESTART"
upgrade_print_plan 0
"""


def test_plan_stale_venv_without_commits(tmp_path):
    out = run(tmp_path, PLAN, str(make_venv(tmp_path, cfg="version = 3.12.3\n")))
    assert out.splitlines()[0] == "venv=1 recreate=1 deps=1 code=0 restart=1"
    assert "[run]  recreate venv (Python 3.12 → 3.14)" in out
    assert "[run]  pip install with dependencies (venv repair)" in out
    assert "[run]  migrate queue.db / journal.db schema" in out
    assert "[run]  systemctl restart" in out
    assert "git pull" not in out


def test_plan_broken_venv_is_not_recreated(tmp_path):
    out = run(tmp_path, PLAN, str(make_venv(tmp_path, imports=False)))
    assert out.splitlines()[0] == "venv=1 recreate=0 deps=1 code=0 restart=1"
    assert "recreate venv" not in out
    assert "[run]  pip install with dependencies (venv repair)" in out


def test_plan_ok_venv_needs_nothing(tmp_path):
    out = run(tmp_path, PLAN, str(make_venv(tmp_path)))
    assert out.splitlines()[0] == "venv=0 recreate=0 deps=0 code=0 restart=0"
    assert "[run]  pip" not in out


def test_executed_script_still_runs_main():
    out = subprocess.run(["bash", str(SHPD_MAIL), "--help"], capture_output=True,
                         text=True, check=True).stdout
    assert out.startswith("Usage: sudo shpd-mail")
