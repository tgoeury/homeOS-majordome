"""
homeos-majordome — majordome/fsutil.py
Écritures atomiques (fichier temporaire + os.replace), propriétaire uid/gid du
portail, lecture YAML sûre.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

import yaml


def chown(path: Path, uid: int, gid: int) -> None:
    """chown silencieux : sans effet hors root (tests en utilisateur normal)."""
    if os.geteuid() != 0:
        return
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except OSError:
        pass


def chown_tree(path: Path, uid: int, gid: int) -> None:
    chown(path, uid, gid)
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                chown(Path(root) / name, uid, gid)


def restrict_tree(path: Path) -> None:
    """Copies de bases (secrets possibles) : lisibles par leur seul propriétaire."""
    for root, _dirs, files in os.walk(path):
        os.chmod(root, 0o700)
        for name in files:
            os.chmod(Path(root) / name, 0o600)


def ensure_dir(path: Path, uid: int, gid: int) -> Path:
    """Crée le dossier (et ses parents) ; le rend au propriétaire homeOS s'il appartient à root."""
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    path.mkdir(parents=True, exist_ok=True)
    for created in missing:
        chown(created, uid, gid)
    try:
        if path.stat().st_uid == 0:
            chown(path, uid, gid)
    except OSError:
        pass
    return path


def write_atomic(path: Path, data: str | bytes, uid: int, gid: int) -> None:
    """Écrit `data` dans `path` sans jamais exposer un fichier à moitié écrit."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    raw = data.encode() if isinstance(data, str) else data
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        chown(tmp, uid, gid)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_if_changed(path: Path, data: str, uid: int, gid: int) -> bool:
    """Comme write_atomic, mais n'écrit rien si le contenu est déjà identique
    (évite de réveiller la surveillance de fichiers pour rien)."""
    try:
        if Path(path).read_text() == data:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    write_atomic(path, data, uid, gid)
    return True


def read_yaml(path: Path) -> dict | None:
    """None si absent ; ValueError si YAML invalide ou racine non-mapping."""
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise ValueError(f"{Path(path).name} : encodage invalide ({exc})") from exc
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{Path(path).name} : YAML invalide ({exc})") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"{Path(path).name} : la racine doit être un dictionnaire")
    return doc


def dump_yaml(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False)


def read_text(path: Path) -> str | None:
    try:
        return Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
