"""
homeos-majordome — majordome/docker.py
Enveloppe du CLI `docker` : c'est le SEUL module qui lance des sous-processus
docker. Les tests la remplacent par tests/fakes.py:FakeDocker.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

log = logging.getLogger(__name__)

LONG_TIMEOUT = 600   # up, pull : téléchargement d'images sur le RPi
SHORT_TIMEOUT = 60

# Une ligne JSON par conteneur, avec les champs que renvoie aussi `docker compose ps`.
_PS_FORMAT = ('{"ID":{{json .ID}},"Name":{{json .Names}},"State":{{json .State}},'
              '"Status":{{json .Status}},"Image":{{json .Image}},'
              '"Project":{{json (.Label "com.docker.compose.project")}},'
              '"Oneoff":{{json (.Label "com.docker.compose.oneoff")}}}')
_HEALTH_RE = re.compile(r"\((?:health: )?(healthy|unhealthy|starting)\)")


class DockerError(Exception):
    def __init__(self, message: str, stderr: str = ""):
        super().__init__(message)
        self.stderr = stderr or ""

    def __str__(self) -> str:
        detail = self.stderr.strip()
        if detail:
            # Les dernières lignes portent l'erreur utile ; on borne la taille pour status.json.
            return f"{self.args[0]} : {detail[-800:]}"
        return str(self.args[0])


def _parse_json_lines(text: str) -> list[dict]:
    """`docker compose ps --format json` : tableau JSON (anciennes versions) ou une ligne par conteneur."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return [d for d in data if isinstance(d, dict)]
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class Docker:
    def __init__(self, binary: str = "docker"):
        self.binary = binary

    # ── bas niveau ──────────────────────────────────────────────────────────
    def _run(self, args: list[str], timeout: float = SHORT_TIMEOUT, cwd: Path | None = None) -> str:
        argv = [self.binary, *args]
        log.debug("docker %s", " ".join(args))
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"docker {args[0]} : délai dépassé ({timeout:.0f} s)",
                              (exc.stderr or "") if isinstance(exc.stderr, str) else "") from exc
        except OSError as exc:
            raise DockerError(f"docker introuvable ou inutilisable : {exc}") from exc
        if proc.returncode != 0:
            raise DockerError(f"docker {' '.join(args[:4])} a échoué (code {proc.returncode})",
                              proc.stderr or proc.stdout)
        return proc.stdout

    def _compose(self, project: str, files: list[Path], cwd: Path, *cmd: str,
                 timeout: float = SHORT_TIMEOUT) -> str:
        args = ["compose", "-p", project]
        for f in files:
            args += ["-f", str(f)]
        return self._run([*args, *cmd], timeout=timeout, cwd=cwd)

    # ── compose ─────────────────────────────────────────────────────────────
    def compose_up(self, project: str, files: list[Path], cwd: Path) -> None:
        self._compose(project, files, cwd, "up", "-d", "--remove-orphans", timeout=LONG_TIMEOUT)

    def compose_stop(self, project: str, files: list[Path], cwd: Path) -> None:
        self._compose(project, files, cwd, "stop", timeout=LONG_TIMEOUT)

    def compose_down(self, project: str, files: list[Path], cwd: Path) -> None:
        self._compose(project, files, cwd, "down", "--remove-orphans", timeout=LONG_TIMEOUT)

    def compose_restart(self, project: str, files: list[Path], cwd: Path) -> None:
        self._compose(project, files, cwd, "restart", timeout=LONG_TIMEOUT)

    def compose_pull(self, project: str, files: list[Path], cwd: Path) -> None:
        self._compose(project, files, cwd, "pull", timeout=LONG_TIMEOUT)

    def compose_ps(self, project: str) -> list[dict]:
        # Sans -f : compose retrouve les conteneurs du projet par leurs étiquettes.
        try:
            return _parse_json_lines(self._run(["compose", "-p", project, "ps", "-a", "--format", "json"]))
        except json.JSONDecodeError as exc:
            raise DockerError(f"docker compose ps : sortie illisible ({exc})") from exc

    def ps_all(self) -> dict[str, list[dict]]:
        """Conteneurs de tous les projets compose, par projet, en UN seul processus :
        même contenu que compose_ps(), qu'il faudrait lancer une fois par service."""
        out = self._run(["ps", "-a", "--no-trunc", "--filter", "label=com.docker.compose.project",
                         "--format", _PS_FORMAT])
        try:
            rows = _parse_json_lines(out)
        except json.JSONDecodeError as exc:
            raise DockerError(f"docker ps : sortie illisible ({exc})") from exc
        projects: dict[str, list[dict]] = {}
        for c in sorted(rows, key=lambda c: c.get("Name") or ""):
            if c.pop("Oneoff", "") == "True":      # `compose run` : ignoré, comme compose ps
                continue
            health = _HEALTH_RE.search(c.pop("Status", None) or "")
            c["Health"] = health.group(1) if health else ""
            projects.setdefault(c.pop("Project"), []).append(c)
        return projects

    # ── images, réseau, hôte ────────────────────────────────────────────────
    def image_repo_digests(self, image: str) -> list[str]:
        out = self._run(["image", "inspect", "--format", "{{json .RepoDigests}}", image])
        data = json.loads(out.strip() or "[]")
        return [d for d in (data or []) if isinstance(d, str)]

    def pull_image(self, image: str) -> None:
        self._run(["pull", image], timeout=LONG_TIMEOUT)

    def network_ensure(self, name: str) -> None:
        try:
            self._run(["network", "inspect", name])
        except DockerError:
            self._run(["network", "create", name])
            log.info("réseau Docker %s créé", name)

    def info_name(self) -> str:
        return self._run(["info", "--format", "{{.Name}}"]).strip()

    # ── conteneurs isolés (sondes, self-update) ─────────────────────────────
    def run_ephemeral(self, image: str, args: list[str], binds: Sequence[str] = (),
                      network: str | None = None, detach: bool = False,
                      name: str | None = None) -> str:
        argv = ["run", "--rm"]
        if detach:
            argv.append("-d")
        if name:
            argv += ["--name", name]
        if network:
            argv += ["--network", network]
        for b in binds:
            argv += ["-v", b]
        argv += [image, *args]
        return self._run(argv, timeout=LONG_TIMEOUT if not detach else SHORT_TIMEOUT).strip()

    def inspect_container(self, name: str) -> dict | None:
        try:
            out = self._run(["container", "inspect", name])
        except DockerError as exc:
            if "no such" in exc.stderr.lower():
                return None
            raise
        data = json.loads(out or "[]")
        return data[0] if data else None

    def remove_container(self, name: str) -> None:
        self._run(["rm", "-f", name])

    def run_container(self, spec: dict) -> None:
        argv = ["run", "-d", "--name", spec["name"]]
        if spec.get("restart"):
            argv += ["--restart", spec["restart"]]
        for e in spec.get("env") or []:
            argv += ["-e", e]
        for b in spec.get("binds") or []:
            argv += ["-v", b]
        for k, v in (spec.get("labels") or {}).items():
            argv += ["--label", f"{k}={v}"]
        if spec.get("network"):
            argv += ["--network", spec["network"]]
        argv.append(spec["image"])
        self._run(argv, timeout=LONG_TIMEOUT)
