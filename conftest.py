"""Racine conftest.py — rend `majordome` et `tests/fakes.py` importables, fournit les aides communes."""
from __future__ import annotations

import dataclasses
import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))


def settings_for(tmp_path: Path, **overrides):
    """Settings lus depuis l'environnement courant, avec deploy_dir=tmp_path et l'uid du testeur."""
    from majordome.settings import Settings

    env = dict(os.environ)
    env["HOMEOS_DEPLOY_DIR"] = str(tmp_path)
    env["HOMEOS_UID"] = str(os.getuid())
    env["HOMEOS_GID"] = str(os.getgid())
    s = Settings.from_env(env)
    return dataclasses.replace(s, **overrides) if overrides else s
