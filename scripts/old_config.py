#!/usr/bin/env python3
"""
homeOS — scripts/old_config.py
══════════════════════════════════════════════════════════════
Bascule : config.yml des services dont l'ancien réglage n'était pas un
config.py, mais l'environnement ou les montages d'un docker-compose.yml.
Appelé par prepare-imports.sh ; utilisable seul :

    python3 old_config.py escarcelle   <exemple.yml> <services/docker-compose.yml> <sortie.yml>
    python3 old_config.py datasette    <exemple.yml> <dashboard/docker-compose.yml> <sortie.yml>
    python3 old_config.py zigbee2mqtt  <infra/docker-compose.yml> <sortie.yml>
    python3 old_config.py jobsmith     <config.json> <sortie.yml>

- escarcelle : variables ESCARCELLE_<CLÉ> du service `escarcelle` → <clé> de
  config.yml, pour les seules clés de l'exemple. Le reste (adresse publique,
  MQTT…) vient de la fiche du catalogue.
- datasette : jeton (DATASETTE_TOKEN), réglages `--setting` de la commande,
  et metadata.json monté (lu à côté du compose) → token, sql_time_limit_ms,
  max_returned_rows, metadata.
  Les interpolations `${NOM}` de l'environnement sont résolues avec le `.env`
  posé à côté du compose (comme le faisait docker compose).
- zigbee2mqtt : périphérique de la clé (`devices`, côté hôte) → adapter_path.
- jobsmith : config.json de l'ancienne image (copié par backup-current.sh),
  sans host / port / debug (réglages de déploiement).

Le texte de l'exemple (commentaires compris) sert de base. Les valeurs ne sont
jamais affichées ; le fichier produit (secrets possibles) est créé en 0600 et
n'écrase jamais un fichier existant. Dépendance : pyyaml.
══════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

import yaml


class OldConfigError(Exception):
    """Ancien fichier illisible ou incomplet (message en français)."""


# ── Lecture des anciens composes ──────────────────────────────────────────────

def compose_service(compose_path: Path, name: str) -> dict:
    try:
        doc = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise OldConfigError(f"{compose_path} illisible : {exc}") from None
    service = (doc.get("services") or {}).get(name)
    if not isinstance(service, dict):
        raise OldConfigError(f"{compose_path} : pas de service « {name} »")
    return service


def read_dotenv(path: Path) -> dict[str, str]:
    """`.env` de compose (NOM=valeur) ; absent → vide."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name.strip()] = value
    return values


INTERPOLATION = re.compile(
    r"\$(?:(?P<escaped>\$)|\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)(?P<op>:?[-?])?(?P<arg>[^}]*)\}"
    r"|(?P<named>[A-Za-z_][A-Za-z0-9_]*))")


def interpolate(value: str, variables: dict[str, str]) -> tuple[str, list[str]]:
    """Interpolation à la compose ($$, $NOM, ${NOM}, ${NOM:-déf}, ${NOM:?msg}).
    Renvoie la valeur et la liste des variables introuvables."""
    missing: list[str] = []

    def repl(m: re.Match) -> str:
        if m["escaped"]:
            return "$"
        name = m["braced"] or m["named"]
        current = variables.get(name)
        op = m["op"] or ""
        unset = current is None or (op.startswith(":") and current == "")
        if not unset:
            return current
        if op.endswith("-"):
            return m["arg"]
        missing.append(name)
        return ""

    return INTERPOLATION.sub(repl, value), missing


def service_env(service: dict, variables: dict[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """`environment` d'un service compose, en dict (forme liste ou dict), interpolé avec
    `variables` (le .env du compose). Renvoie aussi les variables introuvables."""
    env = service.get("environment") or {}
    if isinstance(env, list):
        pairs = []
        for item in env:
            name, sep, value = str(item).partition("=")
            if sep:
                pairs.append((name, value))
    else:
        pairs = [(str(k), "" if v is None else str(v)) for k, v in env.items()]
    out, missing = {}, []
    for name, value in pairs:
        out[name], lost = interpolate(value, variables or {})
        missing += lost
    return out, missing


def compose_env(compose_path: Path, name: str) -> tuple[dict, dict[str, str], list[str]]:
    service = compose_service(compose_path, name)
    env, missing = service_env(service, read_dotenv(compose_path.parent / ".env"))
    return service, env, missing


# ── Écriture sur la base de l'exemple ─────────────────────────────────────────

TOP_KEY = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*):(?P<rest>.*)$")


def _scalar(value) -> str:
    return yaml.safe_dump(value, default_flow_style=True, allow_unicode=True,
                          width=10_000).strip().removesuffix("...").strip()


def set_top_values(example: str, values: dict) -> str:
    """Remplace la valeur des lignes `clé: …` de premier niveau (scalaires)."""
    lines = example.splitlines()
    for i, line in enumerate(lines):
        m = TOP_KEY.match(line)
        if m and m["key"] in values:
            lines[i] = f"{m['key']}: {_scalar(values[m['key']])}"
    return "\n".join(lines) + "\n"


def set_top_block(example: str, key: str, value: dict) -> str:
    """Remplace le bloc `clé:` de premier niveau (jusqu'à la clé suivante) par `value`."""
    lines = example.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if (m := TOP_KEY.match(line)) and m["key"] == key), None)
    body = yaml.safe_dump({key: value}, allow_unicode=True, sort_keys=False).rstrip("\n")
    if start is None:
        return "\n".join(lines + [body]) + "\n"
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#"):
        end += 1
    # Les commentaires et lignes vides qui précèdent la clé suivante lui appartiennent.
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return "\n".join(lines[:start] + [body] + lines[end:]) + "\n"


def write_private(path: Path, text: str) -> None:
    """Crée `path` en 0600 ; refuse d'écraser un fichier existant."""
    yaml.safe_load(text)  # garde-fou : le résultat doit rester du YAML valide
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise OldConfigError(f"{path} existe déjà : rien n'est écrasé") from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


# ── Un convertisseur par service ──────────────────────────────────────────────

def _typed_like(raw: str, reference):
    """Valeur d'environnement convertie au type de la valeur de l'exemple."""
    if isinstance(reference, str) or reference is None:
        return raw  # chaîne : jamais réinterprétée (un code PIN « 0123 » le reste)
    try:
        value = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    return value if isinstance(value, type(reference)) else raw


def escarcelle(compose_path: Path, example: str) -> tuple[str, list[str], list[str]]:
    _, env, missing = compose_env(compose_path, "escarcelle")
    defaults = yaml.safe_load(example) or {}
    values, ignored = {}, [f"${{{n}}} introuvable" for n in missing]
    for name, raw in env.items():
        if not name.startswith("ESCARCELLE_"):
            continue
        key = name.removeprefix("ESCARCELLE_").lower()
        if key not in defaults:
            ignored.append(name)
            continue
        values[key] = _typed_like(raw, defaults[key])
    return set_top_values(example, values), sorted(values), ignored


def _settings_from_command(command) -> dict[str, int]:
    if isinstance(command, str):
        args = shlex.split(command)
    else:
        args = [str(a) for a in command or []]
    out = {}
    for i, arg in enumerate(args[:-2]):
        if arg == "--setting" and args[i + 1] in ("sql_time_limit_ms", "max_returned_rows"):
            try:
                out[args[i + 1]] = int(args[i + 2])
            except ValueError:
                pass
    return out


def datasette(compose_path: Path, example: str) -> tuple[str, list[str], list[str]]:
    service, env, missing = compose_env(compose_path, "datasette")
    values = _settings_from_command(service.get("command"))
    if env.get("DATASETTE_TOKEN"):
        values["token"] = env["DATASETTE_TOKEN"]
    text = set_top_values(example, values)
    taken, ignored = sorted(values), [f"${{{n}}} introuvable" for n in missing]
    for volume in service.get("volumes") or []:
        host, _, target = str(volume).partition(":")
        if target.split(":")[0].endswith("metadata.json"):
            meta_path = (compose_path.parent / host).resolve()
            try:
                metadata = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                ignored.append(f"metadata.json ({exc.__class__.__name__})")
                break
            text = set_top_block(text, "metadata", metadata)
            taken.append("metadata")
            break
    return text, taken, ignored


def zigbee2mqtt(compose_path: Path) -> tuple[str, list[str], list[str]]:
    devices = compose_service(compose_path, "zigbee2mqtt").get("devices") or []
    if not devices:
        raise OldConfigError(f"{compose_path} : zigbee2mqtt sans `devices` (clé Zigbee)")
    adapter = str(devices[0]).split(":")[0]
    text = ("# Zigbee2MQTT — réglages de déploiement (config.yml), repris de l'ancienne\n"
            "# installation. La configuration propre à Zigbee2MQTT reste dans\n"
            "# data/configuration.yaml (reprise avec les données).\n"
            f"adapter_path: {_scalar(adapter)}\n")
    return text, ["adapter_path"], []


JOBSMITH_DEPLOYMENT = ("host", "port", "debug")


def jobsmith(json_path: Path) -> tuple[str, list[str], list[str]]:
    try:
        cfg = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OldConfigError(f"{json_path} illisible : {exc}") from None
    if not isinstance(cfg, dict):
        raise OldConfigError(f"{json_path} : objet JSON attendu")
    ignored = [k for k in JOBSMITH_DEPLOYMENT if k in cfg]
    kept = {k: v for k, v in cfg.items() if k not in JOBSMITH_DEPLOYMENT}
    text = ("# jobsmith — config.yml repris de l'ancien config.json (bascule homeOS).\n"
            "# host / port / debug ne s'y trouvent plus : ils viennent de la fiche.\n"
            + yaml.safe_dump(kept, allow_unicode=True, sort_keys=False))
    return text, sorted(kept), ignored


# ── Ligne de commande ─────────────────────────────────────────────────────────

USAGE = __doc__.split("Appelé par prepare-imports.sh ; utilisable seul :")[1].split("- escarcelle")[0]


def main(argv: list[str]) -> int:
    if not argv:
        print("usage :" + USAGE.rstrip(), file=sys.stderr)
        return 2
    kind, args = argv[0], [Path(a) for a in argv[1:]]
    arity = {"escarcelle": 3, "datasette": 3, "zigbee2mqtt": 2, "jobsmith": 2}
    if kind not in arity or len(args) != arity[kind]:
        print("usage :" + USAGE.rstrip(), file=sys.stderr)
        return 2
    out = args[-1]
    try:
        if kind in ("escarcelle", "datasette"):
            example = args[0].read_text(encoding="utf-8")
            text, taken, ignored = (escarcelle if kind == "escarcelle" else datasette)(args[1], example)
        elif kind == "zigbee2mqtt":
            text, taken, ignored = zigbee2mqtt(args[0])
        else:
            text, taken, ignored = jobsmith(args[0])
        write_private(out, text)
    except (OldConfigError, OSError) as exc:
        print(f"{kind} : {exc}", file=sys.stderr)
        return 1
    print(f"{kind} : {out} écrit (0600) ; repris : {', '.join(taken) or 'aucun réglage'}")
    if ignored:
        print(f"{kind} : ignorés (fournis par la fiche ou inconnus) : {', '.join(ignored)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
