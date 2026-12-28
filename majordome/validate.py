"""
homeos-majordome — majordome/validate.py
La garde de sécurité : tout compose écrit par le portail passe ici avant
d'atteindre Docker. Un portail compromis ne doit pas pouvoir lancer n'importe
quelle image, monter l'hôte ou obtenir des privilèges.

validate_compose() renvoie une liste de messages en français (vide = valide).
Les composes des ids réservés (portal, mosquitto, watchtower) ne passent pas
ici : ils sont régénérés depuis les modèles internes (templates.py).
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

ALLOWED_THIRD_PARTY = frozenset({"eclipse-mosquitto", "koenkk/zigbee2mqtt", "nickfedor/watchtower"})
OWN_PREFIX = "ghcr.io/tgoeury/"
ZIGBEE_IMAGE = "koenkk/zigbee2mqtt"
SHARED_NETWORK = "homeos-net"
LOCALTIME = "/etc/localtime"

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_OWN_IMAGE_RE = re.compile(rf"^ghcr\.io/tgoeury/{_COMPONENT}(?:/{_COMPONENT})*$")
_DEVICE_RE = re.compile(r"^/dev/(?:ttyUSB\d+|ttyACM\d+|serial/by-id/[A-Za-z0-9_.:+-]+)$")
# `$` seul déclenche l'interpolation de compose (variables de Majordome, fichier .env) ;
# `$$` est l'échappement d'un dollar littéral.
_INTERPOLATION_RE = re.compile(r"\$(?!\$)")

# Clés de service refusées (privilèges, accès à l'hôte, contenus non validés).
FORBIDDEN_SERVICE_KEYS = (
    "build", "privileged", "cap_add", "pid", "ipc", "network_mode", "security_opt",
    "userns_mode", "cgroup_parent",
    # Durcissement en plus du plan : ces clés contournent les règles ci-dessus.
    "volumes_from", "extends", "cgroup", "uts", "device_cgroup_rules", "runtime",
)
# Clés de premier niveau acceptées ; `x-…` en plus. `volumes`, `include`, `configs`,
# `secrets` sont refusées (volumes nommés, fichiers hors du dossier).
ALLOWED_TOP_LEVEL = frozenset({"services", "networks", "version", "name"})


def image_name(ref: str) -> str:
    """Nom d'image sans tag ni digest, registre Docker Hub implicite retiré."""
    name = ref.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name = name[: len(name) - len(last)] + last.split(":", 1)[0]
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    if name.startswith("library/"):
        name = name[len("library/"):]
    return name


def image_allowed(ref: str) -> bool:
    name = image_name(ref)
    if name.startswith(OWN_PREFIX):
        return bool(_OWN_IMAGE_RE.match(name))
    return name in ALLOWED_THIRD_PARTY


def _truthy(value) -> bool:
    return value not in (None, False, "", [], {})


def _walk_strings(node, path=""):
    """Toutes les chaînes du document (clés comprises), avec leur chemin."""
    if isinstance(node, dict):
        for k, v in node.items():
            sub = f"{path}.{k}" if path else str(k)
            if isinstance(k, str):
                yield sub, k
            yield from _walk_strings(v, sub)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk_strings(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def _is_path(source: str) -> bool:
    return source.startswith(("/", "./", "../")) or source in (".", "..")


def _resolve(source: str, service_dir: Path) -> Path:
    p = Path(source)
    if not p.is_absolute():
        p = service_dir / p
    return p.resolve()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _check_bind(svc: str, source: str, read_only: bool, service_dir: Path, deploy_dir: Path) -> list[str]:
    where = f"service {svc} : montage {source!r}"
    if source.startswith("~"):
        return [f"{where} refusé (chemin relatif au dossier personnel)"]
    if not _is_path(source):
        return [f"{where} refusé : volume nommé interdit, utiliser un chemin ./…"]
    if source == LOCALTIME:
        return [] if read_only else [f"{where} : /etc/localtime doit être monté en lecture seule (:ro)"]
    # Seuls les dossiers de services sont montables : le sien, ou celui d'un autre service
    # (ex. ../ruche/data). La racine homeOS (machine.yml, requests/, backups/) est
    # réservée au portail, monté par le modèle interne.
    services_root = deploy_dir.resolve() / "services"
    resolved = _resolve(source, service_dir)
    if not _inside(resolved, services_root) or resolved == services_root:
        return [f"{where} refusé : hors des dossiers de services ({services_root}/<id>/…)"]
    return []


def _check_volumes(svc: str, volumes, service_dir: Path, deploy_dir: Path) -> list[str]:
    errs: list[str] = []
    if not isinstance(volumes, list):
        return [f"service {svc} : volumes doit être une liste"]
    for vol in volumes:
        if isinstance(vol, str):
            parts = vol.split(":")
            if len(parts) < 2:
                errs.append(f"service {svc} : volume anonyme {vol!r} interdit, utiliser ./data:…")
                continue
            source = parts[0]
            options = parts[2].split(",") if len(parts) > 2 else []
            errs += _check_bind(svc, source, "ro" in options, service_dir, deploy_dir)
        elif isinstance(vol, dict):
            vtype = vol.get("type", "volume")
            if vtype == "tmpfs":
                continue
            if vtype != "bind":
                errs.append(f"service {svc} : montage de type {vtype!r} interdit (bind ou tmpfs seulement)")
                continue
            source = vol.get("source")
            if not isinstance(source, str) or not source:
                errs.append(f"service {svc} : montage bind sans source")
                continue
            errs += _check_bind(svc, source, vol.get("read_only") is True, service_dir, deploy_dir)
        else:
            errs.append(f"service {svc} : entrée de volumes illisible")
    return errs


def _check_devices(svc: str, image: str, devices) -> list[str]:
    if not isinstance(devices, list):
        return [f"service {svc} : devices doit être une liste"]
    if image_name(image) != ZIGBEE_IMAGE:
        return [f"service {svc} : devices réservé à l'image {ZIGBEE_IMAGE} (clé Zigbee)"]
    errs = []
    for dev in devices:
        source = dev.get("source") if isinstance(dev, dict) else dev.split(":")[0] if isinstance(dev, str) else None
        if not isinstance(source, str) or not _DEVICE_RE.match(source) or ".." in PurePosixPath(source).parts:
            errs.append(f"service {svc} : périphérique {dev!r} refusé "
                        "(/dev/ttyUSB*, /dev/ttyACM*, /dev/serial/by-id/* seulement)")
    return errs


def _check_env_file(svc: str, env_file, service_dir: Path) -> list[str]:
    entries = env_file if isinstance(env_file, list) else [env_file]
    errs = []
    root = service_dir.resolve()
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(path, str) or not path:
            errs.append(f"service {svc} : env_file illisible")
            continue
        if not _inside(_resolve(path, service_dir), root):
            errs.append(f"service {svc} : env_file {path!r} hors du dossier du service")
    return errs


def _service_networks(svc: str, networks) -> list[str]:
    names = list(networks) if isinstance(networks, (list, dict)) else None
    if names is None:
        return [f"service {svc} : networks illisible"]
    return [f"service {svc} : réseau {n!r} interdit (default ou {SHARED_NETWORK})"
            for n in names if n not in ("default", SHARED_NETWORK)]


def _top_networks(networks) -> list[str]:
    if networks is None:
        return []
    if not isinstance(networks, dict):
        return ["networks doit être un dictionnaire"]
    errs = []
    for name, conf in networks.items():
        if name == SHARED_NETWORK:
            if not (isinstance(conf, dict) and conf.get("external") is True):
                errs.append(f"réseau {SHARED_NETWORK} : doit être déclaré external: true")
        elif name != "default":
            errs.append(f"réseau {name!r} interdit (default ou {SHARED_NETWORK} seulement)")
    return errs


def validate_compose(doc: dict, service_dir: Path, deploy_dir: Path) -> list[str]:
    service_dir, deploy_dir = Path(service_dir), Path(deploy_dir)
    errs: list[str] = []
    if not isinstance(doc, dict):
        return ["le compose doit être un dictionnaire"]

    for key in doc:
        if not isinstance(key, str) or (key not in ALLOWED_TOP_LEVEL and not key.startswith("x-")):
            hint = " (volumes nommés interdits)" if key == "volumes" else ""
            errs.append(f"clé de premier niveau {key!r} interdite{hint}")

    for where, text in _walk_strings(doc):
        if "docker.sock" in text:
            errs.append(f"{where} : toute mention de docker.sock est interdite")
        if _INTERPOLATION_RE.search(text.replace("$$", "")):
            errs.append(f"{where} : interpolation de variable ($…) interdite, écrire $$ pour un dollar")

    if (service_dir / ".env").exists():
        errs.append("fichier .env interdit dans le dossier du service (interpolation de compose)")

    errs += _top_networks(doc.get("networks"))

    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        errs.append("aucun service déclaré (clé services)")
        return errs

    for svc, conf in services.items():
        if not isinstance(conf, dict):
            errs.append(f"service {svc} : définition illisible")
            continue
        for key in FORBIDDEN_SERVICE_KEYS:
            if key in conf and _truthy(conf[key]):
                errs.append(f"service {svc} : {key} interdit")
        image = conf.get("image")
        if not isinstance(image, str) or not image:
            errs.append(f"service {svc} : image obligatoire (rien ne se construit sur la machine)")
            image = ""
        elif not image_allowed(image):
            errs.append(f"service {svc} : image {image!r} hors de ghcr.io/tgoeury/ "
                        f"et de la liste autorisée ({', '.join(sorted(ALLOWED_THIRD_PARTY))})")
        if "volumes" in conf:
            errs += _check_volumes(svc, conf["volumes"], service_dir, deploy_dir)
        if _truthy(conf.get("devices")):
            errs += _check_devices(svc, image, conf["devices"])
        if "env_file" in conf:
            errs += _check_env_file(svc, conf["env_file"], service_dir)
        if "networks" in conf:
            errs += _service_networks(svc, conf["networks"])

    # Dédoublonne en gardant l'ordre (une même chaîne peut être vue deux fois).
    return list(dict.fromkeys(errs))


def check_xhomeos(doc: dict, service_id: str) -> list[str]:
    x = doc.get("x-homeos") if isinstance(doc, dict) else None
    if not isinstance(x, dict):
        return ["extension x-homeos absente"]
    errs = []
    if service_id == "majordome":
        errs.append("identifiant « majordome » réservé à Majordome lui-même")
    if x.get("id") != service_id:
        errs.append(f"x-homeos.id {x.get('id')!r} différent du dossier {service_id!r}")
    deps = x.get("depends_on", [])
    if not isinstance(deps, list) or not all(isinstance(d, str) and ID_RE.match(d) for d in deps):
        errs.append("x-homeos.depends_on doit être une liste d'identifiants de services")
    dbs = x.get("databases", [])
    if not isinstance(dbs, list) or not all(isinstance(d, str) for d in dbs):
        errs.append("x-homeos.databases doit être une liste de chemins")
    return errs
