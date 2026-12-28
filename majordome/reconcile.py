"""
homeos-majordome — majordome/reconcile.py
Passe de réconciliation : rend l'état réel de Docker conforme à l'état voulu
écrit dans services/<id>/ (contrat §C3). Idempotente : la relancer après un
crash termine le travail sans doublon.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import fsutil, machine as machine_mod
from .docker import Docker, DockerError
from .machine import Machine
from .schedule import decide, parse_manual, parse_schedule
from .settings import Settings
from .status import StatusBook, now_iso
from .templates import RESERVED, default_mosquitto_conf, render_override, render_reserved
from .validate import ID_RE, check_xhomeos, validate_compose

log = logging.getLogger(__name__)

COMPOSE = "compose.yml"
OVERRIDE = ".majordome.override.yml"
APPLIED = ".majordome.applied"
DESIRED_STATES = ("up", "down", "removed")
POLICIES = ("auto", "manual")
SCHEDULE = ".schedule"
MANUAL = ".manual"
PULL_EVERY = timedelta(hours=24)     # image tirée avant un démarrage programmé


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def project_name(service_id: str) -> str:
    # Les noms de projet compose n'acceptent pas le point.
    return "homeos-" + service_id.replace(".", "-")


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def unique_dir(parent: Path, name: str) -> Path:
    target = parent / name
    n = 2
    while target.exists():
        target = parent / f"{name}-{n}"
        n += 1
    return target


def service_files(service_dir: Path) -> list[Path]:
    return [service_dir / COMPOSE, service_dir / OVERRIDE]


def service_policy(service_dir: Path, m: Machine | None) -> str:
    """.policy du service, sinon celle de la machine (contrat §C3)."""
    policy = fsutil.read_text(service_dir / ".policy")
    if policy in POLICIES:
        return policy
    return m.update_policy if m else "auto"


def write_override(service_dir: Path, service_id: str, doc: dict, policy: str, uid: int, gid: int) -> bool:
    text = fsutil.dump_yaml(render_override(doc, service_id, policy))
    return fsutil.write_if_changed(service_dir / OVERRIDE, text, uid, gid)


def fingerprint(service_dir: Path) -> str:
    """Empreinte de ce qui, en changeant, impose de recréer : compose, override, config/."""
    h = hashlib.sha256()
    for name in (COMPOSE, OVERRIDE):
        p = service_dir / name
        h.update(name.encode() + b"\0")
        h.update(p.read_bytes() if p.is_file() else b"<absent>")
    config = service_dir / "config"
    if config.is_symlink():
        h.update(b"config->" + os.readlink(config).encode())
    elif config.is_dir():
        # Les liens symboliques ne sont pas suivis : seule leur cible (texte) compte.
        for root, dirs, files in os.walk(config, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                p = Path(root) / name
                h.update(str(p.relative_to(config)).encode() + b"\0")
                if p.is_symlink():
                    h.update(b"->" + os.readlink(p).encode())
                elif p.is_file():
                    h.update(p.read_bytes())
    return h.hexdigest()


def summarize_actual(containers: list[dict]) -> str:
    if not containers:
        return "absent"
    running = sum(1 for c in containers if c.get("state") == "running")
    if running == len(containers):
        return "running"
    return "partial" if running else "stopped"


@dataclass
class Entry:
    id: str
    dir: Path
    desired: str = "down"
    policy: str = "auto"
    doc: dict | None = None
    errors: list[str] = field(default_factory=list)
    deps: list[str] = field(default_factory=list)
    # État à appliquer maintenant : .desired, corrigé par l'horaire et la commande manuelle.
    effective: str = "down"
    reason: str = "desired"
    next_change: datetime | None = None
    schedule: dict | None = None

    @property
    def valid(self) -> bool:
        return self.doc is not None and not self.errors


class Reconciler:
    def __init__(self, settings: Settings, docker: Docker, book: StatusBook,
                 clock: Callable[[], datetime] = utcnow):
        self.settings = settings
        self.clock = clock
        self.next_change: datetime | None = None     # le plus proche, tous services confondus
        self.docker = docker
        self.book = book
        self.applied: dict[str, str] = {}
        self.machine: Machine | None = None
        # Conteneurs relevés en début de passe (docker ps_all). None : pas de relevé à
        # jour, chaque service est interrogé seul.
        self._seen: dict[str, list[dict]] | None = None
        # Empreinte d'image par conteneur : elle ne change pas tant qu'il n'est pas recréé.
        self._digests: dict[tuple[str, str], str] = {}

    @property
    def deploy_dir(self) -> Path:
        return self.settings.deploy_dir

    @property
    def services_dir(self) -> Path:
        return self.deploy_dir / "services"

    def _write(self, path: Path, text: str) -> bool:
        return fsutil.write_if_changed(path, text, self.settings.uid, self.settings.gid)

    # ── passe complète ──────────────────────────────────────────────────────
    def run_pass(self) -> None:
        m = machine_mod.load(self.deploy_dir)
        if m is None:
            raise RuntimeError("machine.yml absent : le premier démarrage n'a pas eu lieu")
        self.machine = m
        self._render_reserved(m)
        entries = self._scan(m)
        order, cycle = self._order(entries)
        self._take_snapshot()
        for sid in order:
            try:
                self._apply(entries[sid], entries, in_cycle=sid in cycle)
            except Exception as exc:   # un service ne doit jamais bloquer les autres
                log.exception("service %s : erreur inattendue", sid)
                self.book.set_service(sid, actual="error", last_error=f"erreur interne : {exc}")
        self.book.drop_missing({sid for sid in entries if (self.services_dir / sid).is_dir()})
        self.next_change = min((e.next_change for e in entries.values() if e.next_change), default=None)
        self.book.next_pass_at = self.next_pass(self.clock()).isoformat(timespec="seconds")
        self.book.write(self.deploy_dir, self.settings.uid, self.settings.gid, m)

    @property
    def busy(self) -> bool:
        """Un service tourne, ou devrait tourner : on surveille de près. Le socle, lui,
        ne compte que s'il n'est pas dans l'état voulu."""
        for sid, st in self.book.services.items():
            running = st["actual"] in ("running", "partial")
            if sid in RESERVED:
                if st["effective"] == "up" and st["actual"] != "running":
                    return True
            elif running or st["effective"] == "up":
                return True
        return False

    def next_pass(self, last: datetime) -> datetime:
        """Prochaine passe complète après celle de `last`."""
        interval = self.settings.scan_interval if self.busy else self.settings.idle_interval
        regular = last + timedelta(seconds=interval)
        return min(regular, self.next_change) if self.next_change and self.next_change > last else regular

    # ── socle (ids réservés, contrat §C6) ───────────────────────────────────
    def _render_reserved(self, m: Machine) -> None:
        uid, gid = self.settings.uid, self.settings.gid
        for rid in RESERVED:
            d = self.services_dir / rid
            if not d.is_dir():
                continue
            doc = render_reserved(rid, m, self.deploy_dir)
            if self._write(d / COMPOSE, fsutil.dump_yaml(doc)):
                log.info("%s : compose régénéré depuis le modèle interne", rid)
            subdirs = {"mosquitto": ("config", "data", "log"), "portal": ("data",)}.get(rid, ())
            for sub in subdirs:
                fsutil.ensure_dir(d / sub, uid, gid)
            conf = d / "config" / "mosquitto.conf"
            if rid == "mosquitto" and not conf.exists():
                fsutil.write_atomic(conf, default_mosquitto_conf(), uid, gid)

    # ── lecture de l'état voulu ─────────────────────────────────────────────
    def _scan(self, m: Machine) -> dict[str, Entry]:
        entries: dict[str, Entry] = {}
        if not self.services_dir.is_dir():
            return entries
        for d in sorted(self.services_dir.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            if not ID_RE.match(d.name):
                log.warning("dossier ignoré (identifiant invalide) : %s", d.name)
                continue
            e = Entry(id=d.name, dir=d)
            desired = fsutil.read_text(d / ".desired") or "down"
            if desired in DESIRED_STATES:
                e.desired = desired
            else:
                e.errors.append(f".desired invalide : {desired!r} (up | down | removed)")
            e.policy = service_policy(d, m)
            try:
                e.doc = fsutil.read_yaml(d / COMPOSE)
            except ValueError as exc:
                e.errors.append(str(exc))
            else:
                if e.doc is None:
                    e.errors.append("compose.yml absent")
                elif d.name not in RESERVED:   # le socle vient des modèles internes
                    e.errors += validate_compose(e.doc, d, self.deploy_dir)
                    e.errors += check_xhomeos(e.doc, d.name)
            if e.valid:
                deps = (e.doc.get("x-homeos") or {}).get("depends_on") or []
                e.deps = [x for x in deps if x != e.id]
                write_override(d, e.id, e.doc, e.policy, self.settings.uid, self.settings.gid)
            self._decide(e, m)
            entries[e.id] = e
        return entries

    def _decide(self, e: Entry, m: Machine) -> None:
        e.effective = "up" if e.desired == "up" else "down"
        if e.id in RESERVED or e.desired == "removed":
            return
        sched = manual = None
        try:
            if (e.dir / SCHEDULE).exists():
                sched = parse_schedule(self._read(e.dir / SCHEDULE, "horaire"))
                e.schedule = {"days": list(sched.days), "start": f"{sched.start:%H:%M}", "end": f"{sched.end:%H:%M}"}
            if (e.dir / MANUAL).exists():
                manual = parse_manual(self._read(e.dir / MANUAL, "commande manuelle"))
        except ValueError as exc:
            e.errors.append(str(exc))        # service laissé tel quel, erreur dans status.json
            return
        d = decide(e.desired, sched, manual, self.clock(), m.tz)
        e.effective, e.reason, e.next_change = d.state, d.reason, d.next_change

    @staticmethod
    def _read(path: Path, what: str) -> dict | None:
        try:
            return fsutil.read_yaml(path)
        except ValueError as exc:
            raise ValueError(f"{what} illisible : {exc}") from exc

    @staticmethod
    def _order(entries: dict[str, Entry]) -> tuple[list[str], set[str]]:
        """Tri topologique (Kahn) ; à égalité, le socle dans l'ordre d'installation, puis
        l'ordre alphabétique. Renvoie aussi les ids pris dans un cycle."""
        def key(sid: str) -> tuple[int, str]:
            return (RESERVED.index(sid) if sid in RESERVED else len(RESERVED), sid)

        remaining = {sid: {d for d in e.deps if d in entries} for sid, e in entries.items()}
        order: list[str] = []
        while True:
            ready = [sid for sid, ds in remaining.items() if ds <= set(order)]
            if not ready:
                break
            nxt = min(ready, key=key)
            order.append(nxt)
            del remaining[nxt]
        # Restants = pris dans un cycle, ou dépendant d'un cycle (ceux-là verront
        # « dépendance … non démarrée »). On ne marque « cycle » que les premiers.
        def reaches_itself(start: str) -> bool:
            seen, stack = set(), list(remaining[start])
            while stack:
                cur = stack.pop()
                if cur == start:
                    return True
                if cur not in seen and cur in remaining:
                    seen.add(cur)
                    stack.extend(remaining[cur])
            return False

        cycle = {sid for sid in remaining if reaches_itself(sid)}
        return order + sorted(remaining, key=key), cycle

    # ── application ─────────────────────────────────────────────────────────
    def _take_snapshot(self) -> None:
        try:
            self._seen = self.docker.ps_all()
        except DockerError as exc:
            log.warning("relevé des conteneurs impossible, interrogation service par service : %s", exc)
            self._seen = None
            return
        alive = {c.get("ID") for containers in self._seen.values() for c in containers}
        self._digests = {k: v for k, v in self._digests.items() if k[0] in alive}

    def _containers(self, sid: str) -> tuple[list[dict], str]:
        if self._seen is not None:
            raw = self._seen.get(project_name(sid), [])
        else:
            try:
                raw = self.docker.compose_ps(project_name(sid))
            except DockerError as exc:
                log.warning("%s : compose ps : %s", sid, exc)
                return [], "error"
        containers = []
        for c in raw:
            image = c.get("Image") or ""
            containers.append({"name": c.get("Name"), "state": c.get("State"),
                               "health": c.get("Health") or None, "image": image,
                               "image_digest": self._image_digest(image, c.get("ID"))})
        return containers, summarize_actual(containers)

    def _image_digest(self, image: str, container_id: str | None) -> str | None:
        if not image:
            return None
        key = (container_id or "", image)
        if key not in self._digests:
            digest = self._read_digest(image)
            if digest is None or not container_id:
                return digest
            self._digests[key] = digest
        return self._digests[key]

    def _read_digest(self, image: str) -> str | None:
        try:
            repo_digests = self.docker.image_repo_digests(image)
        except DockerError:
            return None
        return repo_digests[0].split("@", 1)[-1] if repo_digests else None

    def _load_applied(self, e: Entry) -> str | None:
        if e.id not in self.applied:
            stored = fsutil.read_text(e.dir / APPLIED)
            if stored:
                self.applied[e.id] = stored
        return self.applied.get(e.id)

    def _action(self, sid: str, action: str, ok: bool, error: str | None = None) -> None:
        self._seen = None      # des conteneurs ont pu changer : le relevé de la passe ne vaut plus
        self.book.set_service(sid, last_action={"action": action, "at": now_iso(), "ok": ok},
                              last_error=error)

    def _apply(self, e: Entry, entries: dict[str, Entry], in_cycle: bool = False) -> None:
        project = project_name(e.id)
        self.book.set_service(e.id, desired=e.desired, policy=e.policy, validation_errors=list(e.errors),
                              effective=e.effective, reason=e.reason, schedule=e.schedule,
                              next_change=e.next_change.isoformat() if e.next_change else None)
        # Formes « par projet » quand le compose est invalide : arrêter reste possible.
        files, cwd = (service_files(e.dir), e.dir) if e.valid else ([], self.deploy_dir)

        if e.desired == "removed":
            self._remove(e, project, files, cwd)
            return

        containers, actual = self._containers(e.id)

        if e.effective == "down":
            if actual in ("running", "partial"):
                try:
                    self.docker.compose_stop(project, files, cwd)
                    self._action(e.id, "stop", True)
                    log.info("%s : arrêté", e.id)
                except DockerError as exc:
                    self._action(e.id, "stop", False, str(exc))
                containers, actual = self._containers(e.id)
            self.book.set_service(e.id, containers=containers, actual=actual)
            return

        # effective == "up"
        if not e.valid:
            self.book.set_service(e.id, containers=containers, actual=actual)
            return
        if in_cycle:
            cyc = ", ".join(sorted(x for x in e.deps if x in entries))
            self.book.set_service(e.id, containers=containers, actual=actual,
                                  last_error=f"cycle de dépendances ({e.id} ↔ {cyc}) : service non lancé")
            return
        fp = fingerprint(e.dir)
        if actual == "running" and fp == self._load_applied(e):
            self.book.set_service(e.id, containers=containers, actual=actual)
            return
        for dep in e.deps:
            dep_entry = entries.get(dep)
            dep_actual = self.book.services.get(dep, {}).get("actual")
            if dep_entry is None or dep_entry.effective != "up" or dep_actual != "running":
                self.book.set_service(e.id, containers=containers, actual=actual,
                                      last_error=f"dépendance {dep} non démarrée")
                return
        missing = self._prepare_binds(e)
        if missing:
            self.book.set_service(e.id, containers=containers, actual=actual, last_error=missing)
            return
        member = self.machine is not None and self.machine.role == "member"
        if (e.schedule or member) and e.id not in RESERVED and e.policy == "auto" and actual != "running":
            self._pull_if_old(e, project, files, cwd)
        try:
            self.docker.compose_up(project, files, cwd)
        except DockerError as exc:
            log.error("%s : up a échoué : %s", e.id, exc)
            self._action(e.id, "up", False, str(exc))
        else:
            self.applied[e.id] = fp
            fsutil.write_atomic(e.dir / APPLIED, fp, self.settings.uid, self.settings.gid)
            self._action(e.id, "up", True)
            log.info("%s : démarré (docker compose up)", e.id)
        containers, actual = self._containers(e.id)
        self.book.set_service(e.id, containers=containers, actual=actual)

    def _pull_if_old(self, e: Entry, project: str, files: list[Path], cwd: Path) -> None:
        """Watchtower ignore les conteneurs arrêtés, et une machine membre n'en a pas : le
        service tire son image avant de démarrer, au plus une fois par jour. Hors ligne, il démarre quand même."""
        now, last = self.clock(), self.book.services[e.id].get("last_pull")
        if last and timedelta(0) <= now - datetime.fromisoformat(last) < PULL_EVERY:
            return
        try:
            self.docker.compose_pull(project, files, cwd)
        except DockerError as exc:
            log.warning("%s : image non mise à jour avant le démarrage : %s", e.id, exc)
        else:
            self.book.set_service(e.id, last_pull=now.isoformat(timespec="seconds"), update_available=False)

    def _prepare_binds(self, e: Entry) -> str | None:
        """Crée, au nom de l'utilisateur homeOS, les sources de montage absentes.

        Sans cela, Docker les crée lui-même en root ; et un dossier services/<voisin>/
        fantôme ferait croire au portail que le voisin est installé. Règle : le dossier
        du service visé (services/<x>/) doit exister, ce qui est en dessous est créé.
        Renvoie un message d'erreur si un service voisin monté n'est pas installé."""
        services_root = self.services_dir.resolve()
        for conf in (e.doc or {}).get("services", {}).values():
            for vol in (conf or {}).get("volumes") or []:
                if isinstance(vol, str):
                    source = vol.split(":", 1)[0]
                elif isinstance(vol, dict) and vol.get("type") == "bind":
                    source = vol.get("source") or ""
                else:
                    continue
                if not source.startswith(("./", "../")) and source not in (".", ".."):
                    continue  # /etc/localtime ; la garde a déjà refusé le reste
                path = (e.dir / source).resolve()
                try:
                    owner = path.relative_to(services_root).parts[0]
                except (ValueError, IndexError):
                    continue
                if path.exists():
                    continue
                if not (services_root / owner).is_dir():
                    return (f"montage {source!r} : le service {owner} n'est pas installé "
                            "(dossier absent) — service non lancé")
                fsutil.ensure_dir(path, self.settings.uid, self.settings.gid)
        return None

    def _remove(self, e: Entry, project: str, files: list[Path], cwd: Path) -> None:
        try:
            self.docker.compose_down(project, files, cwd)
        except DockerError as exc:
            self._action(e.id, "remove", False, str(exc))
            containers, actual = self._containers(e.id)
            self.book.set_service(e.id, containers=containers, actual=actual)
            return
        backups = fsutil.ensure_dir(self.deploy_dir / "backups", self.settings.uid, self.settings.gid)
        target = unique_dir(backups, f"removed-{e.id}-{timestamp()}")
        shutil.move(str(e.dir), str(target))
        self._seen = None
        self.applied.pop(e.id, None)
        log.info("%s : désinstallé, dossier archivé dans %s", e.id, target.relative_to(self.deploy_dir))
