"""
homeos-majordome — majordome/updates.py
Vérification quotidienne des mises à jour : empreinte de l'image sur le
registre (API v2, jeton anonyme) comparée aux empreintes locales. Le résultat
va dans status.json ; en politique « auto », Watchtower applique les mises à
jour des services et Majordome se met à jour lui-même (self-update).

httpx est importé à la demande : il ne coûte de la mémoire qu'une fois par jour.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from . import selfupdate
from .docker import Docker, DockerError
from .machine import Machine
from .settings import Settings
from .status import StatusBook

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(hours=24)
MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
_DOCKER_HUB = ("docker.io", "index.docker.io", "registry-1.docker.io")


def parse_ref(image: str) -> tuple[str, str, str]:
    """(registre, dépôt, tag) ; Docker Hub implicite, `library/` pour les images officielles."""
    name = image.split("@", 1)[0]
    tag = "latest"
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        tag = last.split(":", 1)[1]
        name = name[: -(len(tag) + 1)]
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        registry, repo = name.split("/", 1)
    else:
        registry, repo = "docker.io", name
    if registry in _DOCKER_HUB:
        registry = "docker.io"
        if "/" not in repo:
            repo = f"library/{repo}"
    return registry, repo, tag


def remote_digest(image: str, client: "httpx.Client") -> str | None:
    import httpx

    if "@" in image:                      # image figée par empreinte : rien à comparer
        return image.split("@", 1)[1]
    registry, repo, tag = parse_ref(image)
    if registry == "ghcr.io":
        token_url = f"https://ghcr.io/token?scope=repository:{repo}:pull&service=ghcr.io"
        manifest_url = f"https://ghcr.io/v2/{repo}/manifests/{tag}"
    elif registry == "docker.io":
        token_url = ("https://auth.docker.io/token?service=registry.docker.io"
                     f"&scope=repository:{repo}:pull")
        manifest_url = f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}"
    else:
        return None
    try:
        token = client.get(token_url, timeout=15).raise_for_status().json().get("token")
        resp = client.head(manifest_url, timeout=15, headers={
            "Accept": MANIFEST_ACCEPT, "Authorization": f"Bearer {token}"})
        if resp.status_code != 200:
            log.info("registre : %s → HTTP %s", image, resp.status_code)
            return None
        return resp.headers.get("Docker-Content-Digest")
    except (httpx.HTTPError, ValueError) as exc:
        log.info("registre injoignable pour %s : %s", image, exc)
        return None


def _local_digests(docker: Docker, image: str) -> set[str] | None:
    try:
        return {d.split("@", 1)[-1] for d in docker.image_repo_digests(image)}
    except DockerError:
        return None


def image_has_update(docker: Docker, image: str, client: "httpx.Client") -> bool | None:
    remote = remote_digest(image, client)
    local = _local_digests(docker, image)
    if remote is None or local is None:
        return None
    return remote not in local


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def is_due(book: StatusBook, now: datetime | None = None) -> bool:
    now = now or datetime.now().astimezone()
    last = _parse(book.majordome.get("last_update_check"))
    return last is None or now - last >= CHECK_EVERY


def check_all(deploy_dir: Path, docker: Docker, book: StatusBook, client: "httpx.Client", *,
              own_image: str | None = None, force: bool = False, now: datetime | None = None) -> bool:
    """Au plus une fois par 24 h (sauf force) ; renvoie True si la vérification a eu lieu."""
    now = now or datetime.now().astimezone()
    if not force and not is_due(book, now):
        return False
    stamp = now.isoformat(timespec="seconds")
    cache: dict[str, bool | None] = {}
    for sid, entry in book.services.items():
        if entry.get("desired") != "up" and entry.get("effective") != "up":
            continue
        images = sorted({c.get("image") for c in entry.get("containers") or [] if c.get("image")})
        results = []
        for image in images:
            if image not in cache:
                cache[image] = image_has_update(docker, image, client)
            results.append(cache[image])
        known = [r for r in results if r is not None]
        flag = any(known) if known else None
        book.set_service(sid, update_available=flag, last_update_check=stamp)
        if flag:
            log.info("%s : mise à jour disponible", sid)
    if own_image:
        book.majordome["image"] = own_image
        book.majordome["update_available"] = image_has_update(docker, own_image, client)
    book.majordome["last_update_check"] = stamp
    return True


def maybe_self_update(docker: Docker, settings: Settings, book: StatusBook, m: Machine | None) -> bool:
    """Politique machine « auto » : Majordome lance lui-même sa mise à jour."""
    if m is None or m.update_policy != "auto" or book.majordome.get("update_available") is not True:
        return False
    log.info("nouvelle image de Majordome disponible : lancement du self-update")
    selfupdate.launch_helper(docker, settings)
    return True
