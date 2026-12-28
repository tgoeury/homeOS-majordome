"""homeos-majordome — installateur de base de homeOS, seul composant à parler à Docker."""
from pathlib import Path


def _read_version() -> str:
    for candidate in (Path(__file__).resolve().parent.parent / "VERSION", Path("/app/VERSION")):
        try:
            return candidate.read_text().strip()
        except OSError:
            continue
    return "0.0.0"


__version__ = _read_version()
