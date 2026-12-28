"""
homeos-majordome — majordome/main.py
Point d'entrée.

  python -m majordome.main run                          boucle principale (défaut)
  python -m majordome.main self-update --container NOM  recrée Majordome (conteneur jetable)
  python -m majordome.main validate CHEMIN/compose.yml  vérifie un compose (code 1 si refusé)
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import __version__, bootstrap, fsutil, machine, selfupdate, updates
from .docker import Docker, DockerError
from .machine import Machine
from .reconcile import Reconciler, utcnow
from .requests import RequestError, RequestProcessor
from .settings import Settings
from .status import StatusBook
from .validate import check_xhomeos, validate_compose

log = logging.getLogger("majordome")

_WATCHED_SERVICE_FILES = ("compose.yml", ".desired", ".policy", ".schedule", ".manual")
GLANCE = 60.0        # s : coup d'œil à l'horloge, sans appeler Docker


def make_watch_filter(deploy_dir: Path):
    """Ne se réveiller que pour ce qui change l'état voulu : les bases des services
    écrivent sans arrêt dans data/, cela ne doit pas déclencher de passe."""
    root = Path(deploy_dir)

    def keep(_change, path: str) -> bool:
        try:
            parts = Path(path).relative_to(root).parts
        except ValueError:
            return False
        if parts == ("machine.yml",):
            return True
        if len(parts) == 2 and parts[0] == "requests":
            return parts[1].endswith(".json") and not parts[1].startswith(".")
        if parts and parts[0] == "services":
            if len(parts) == 2:
                return not parts[1].startswith(".")
            if len(parts) == 3:
                return parts[2] in _WATCHED_SERVICE_FILES
            return len(parts) > 3 and parts[2] == "config"
        return False

    return keep


class Loop:
    """Une itération = requêtes, passe de réconciliation, vérification des mises à jour."""

    def __init__(self, settings: Settings, docker: Docker, book: StatusBook,
                 clock: Callable[[], datetime] = utcnow):
        self.settings = settings
        self.clock = clock
        self.last_pass: datetime | None = None
        self.docker = docker
        self.book = book
        self.reconciler = Reconciler(settings, docker, book, clock)
        self.processor = RequestProcessor(
            settings, docker, book,
            check_updates=lambda: self._check_updates(force=True),
            self_update=lambda: selfupdate.launch_helper(docker, settings))
        # Une mise à jour était annoncée avant le redémarrage : peut-être vient-elle d'être
        # appliquée, on revérifie tout de suite plutôt que d'attendre 24 h.
        self._force_next_check = book.majordome.get("update_available") is True

    def due(self, now: datetime) -> bool:
        """Une passe complète est-elle due ? Sur l'heure réelle, et non sur un minuteur : après
        une veille de la machine, la passe a lieu au premier coup d'œil."""
        last = self.last_pass
        return last is None or now < last or now >= self.reconciler.next_pass(last)

    def glance(self) -> None:
        """Signe de vie lu par le HEALTHCHECK ; ne coûte qu'un `touch`."""
        try:
            self.settings.alive_file.touch()
        except OSError as exc:
            log.debug("signe de vie non écrit : %s", exc)

    def tick(self) -> None:
        self.last_pass = self.clock()
        for step in (self.processor.process_all, self.reconciler.run_pass, self._scheduled_check):
            try:
                step()
            except Exception:
                log.exception("étape %s en échec (la boucle continue)", getattr(step, "__name__", step))

    def _scheduled_check(self) -> None:
        force, self._force_next_check = self._force_next_check, False
        self._check_updates(force=force)

    def _check_updates(self, force: bool = False) -> None:
        if not force and not updates.is_due(self.book):
            return
        import httpx   # à la demande : pas de mémoire occupée entre deux vérifications

        with httpx.Client(timeout=15, headers={"User-Agent": f"homeos-majordome/{__version__}"}) as client:
            updates.check_all(self.settings.deploy_dir, self.docker, self.book, client,
                              own_image=self.settings.own_image, force=True)
        m = self.reconciler.machine
        if m is None:                # requête traitée avant la première passe
            try:
                m = machine.load(self.settings.deploy_dir)
            except ValueError:
                m = None
        self.book.write(self.settings.deploy_dir, self.settings.uid, self.settings.gid, m)
        if self._apply_auto_updates(m):
            self.book.write(self.settings.deploy_dir, self.settings.uid, self.settings.gid, m)
        updates.maybe_self_update(self.docker, self.settings, self.book, m)


    def _apply_auto_updates(self, m: Machine | None) -> bool:
        """Machine membre : pas de Watchtower, Majordome applique lui-même les mises à jour
        des services qui tournent. Le portail passe en dernier : il coupe l'interface.
        True si une mise à jour a été appliquée."""
        if m is None or m.role != "member":
            return False
        done = False
        for sid in sorted(self.book.services, key=lambda s: (s == "portal", s)):
            st = self.book.services[sid]
            if st["policy"] != "auto" or st["actual"] != "running" or st["update_available"] is not True:
                continue
            try:
                self.processor.update_service(sid)
            except (DockerError, RequestError) as exc:
                log.warning("mise à jour de %s impossible : %s", sid, exc)
            else:
                done = True
                log.info("%s : mis à jour", sid)
        return done


def run(settings: Settings, docker: Docker | None = None, stop_event: threading.Event | None = None) -> None:
    from watchfiles import watch

    if stop_event is None:
        stop_event = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
        signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    docker = docker or Docker()
    log.info("homeos-majordome %s — dossier %s", __version__, settings.deploy_dir)

    bootstrap.check_same_path(docker, settings)
    bootstrap.first_run(settings, docker)
    loop = Loop(settings, docker, StatusBook.load(settings.deploy_dir))
    loop.glance()
    loop.tick()
    glance_ms = int(min(GLANCE, settings.scan_interval) * 1000)

    while not stop_event.is_set():
        try:
            for changes in watch(settings.deploy_dir,
                                  watch_filter=make_watch_filter(settings.deploy_dir),
                                  debounce=int(settings.debounce * 1000),
                                  rust_timeout=glance_ms,
                                  yield_on_timeout=True, stop_event=stop_event,
                                  raise_interrupt=False):
                if stop_event.is_set():
                    break
                loop.glance()
                if changes or loop.due(loop.clock()):
                    loop.tick()
        except Exception:
            log.exception("surveillance du dossier interrompue, reprise dans 5 s")
            stop_event.wait(5)
    log.info("arrêt demandé : fin propre")


def cmd_validate(path: Path) -> int:
    try:
        doc = fsutil.read_yaml(path)
    except ValueError as exc:
        print(f"✗ {exc}")
        return 1
    if doc is None:
        print(f"✗ {path} introuvable")
        return 1
    service_dir = path.resolve().parent
    deploy_dir = Path(os.environ.get("HOMEOS_DEPLOY_DIR") or service_dir.parent.parent)
    errors = validate_compose(doc, service_dir, deploy_dir) + check_xhomeos(doc, service_dir.name)
    for e in errors:
        print(f"✗ {e}")
    if errors:
        return 1
    print(f"✓ {path} : compose valide")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m majordome.main",
                                     description="homeos-majordome — installateur de base de homeOS")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("run", help="boucle principale (défaut)")
    su = sub.add_parser("self-update", help="recrée le conteneur de Majordome avec la nouvelle image")
    su.add_argument("--container", default="homeos-majordome")
    su.add_argument("--image", default=None, help="image à utiliser (défaut : celle du conteneur)")
    va = sub.add_parser("validate", help="vérifie un compose.yml avec la garde de sécurité")
    va.add_argument("path", type=Path)
    args = parser.parse_args(argv)

    logging.basicConfig(level=os.environ.get("MAJORDOME_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    if args.cmd == "validate":
        return cmd_validate(args.path)
    if args.cmd == "self-update":
        return selfupdate.recreate(Docker(), args.container, args.image)
    run(Settings.from_env())
    return 0


if __name__ == "__main__":
    sys.exit(main())
