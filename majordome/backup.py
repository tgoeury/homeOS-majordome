"""
homeos-majordome — majordome/backup.py
Copies cohérentes des bases d'un service, à chaud : l'API backup de SQLite lit
un instantané cohérent même si le service écrit pendant la copie (WAL compris).
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

SQLITE_MAGIC = b"SQLite format 3\x00"


def is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def sqlite_copy(src: Path, dst: Path) -> None:
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
        # La copie est un fichier autonome (pas de -wal/-shm à côté).
        target.execute("PRAGMA journal_mode=DELETE")
        result = target.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        target.close()
        source.close()
    if result != "ok":
        dst.unlink(missing_ok=True)
        raise ValueError(f"copie de {Path(src).name} corrompue : {result}")


def resolve_inside(service_dir: Path, rel: str) -> Path:
    """Chemin relatif au dossier du service, qui doit y rester une fois résolu (liens compris)."""
    if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
        raise ValueError(f"chemin de base invalide : {rel!r} (relatif au dossier du service)")
    root = Path(service_dir).resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError(f"chemin de base {rel!r} hors du dossier du service") from None
    if path == root:
        raise ValueError("sauvegarder le dossier entier du service n'est pas prévu ici")
    return path


def backup_service(service_dir: Path, databases: list[str], out_dir: Path) -> list[Path]:
    """Copie chaque base dans out_dir ; tout est vérifié AVANT la première copie."""
    if not isinstance(databases, list) or not databases:
        raise ValueError("aucune base à sauvegarder")
    sources = [resolve_inside(service_dir, rel) for rel in databases]
    for src in sources:
        if not src.exists():
            raise ValueError(f"base absente : {src.relative_to(Path(service_dir).resolve())}")
    names = [src.name for src in sources]
    if len(set(names)) != len(names):
        raise ValueError("deux bases portent le même nom de fichier")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for src in sources:
            dst = out_dir / src.name
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            elif is_sqlite(src):
                sqlite_copy(src, dst)
            else:
                shutil.copy2(src, dst)
            written.append(dst)
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    return written
