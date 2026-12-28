"""Outillage de bascule (scripts/) : backup-current.sh, prepare-imports.sh, old_config.py.

Tout tourne sur une fausse prod construite dans tmp_path, avec un `docker` simulé
en tête du PATH (il journalise ses appels). Aucun fichier de homeOS/docker-compose/
ni de homeOS/configs/ n'est lu ; les secrets sont factices.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

MAJORDOME = Path(__file__).resolve().parents[1]
SCRIPTS = MAJORDOME / "scripts"
HOMEOS_ROOT = MAJORDOME.parents[1]
BACKUP_SH = SCRIPTS / "backup-current.sh"
PREPARE_SH = SCRIPTS / "prepare-imports.sh"

# scripts/ est exclu du dépôt (outils de la bascule, gardés en local) : rien à tester en CI.
if not PREPARE_SH.is_file():
    pytest.skip("outils de bascule absents", allow_module_level=True)

sys.path.insert(0, str(SCRIPTS))
import old_config  # noqa: E402

FAKE_TOKEN = "jeton-factice-0000"

DOCKER_STUB = """\
#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
if args[:2] == ["volume", "ls"]:
    print("infra_mosquitto-data")
elif args[:1] == ["ps"]:
    print("mosquitto\\teclipse-mosquitto:2\\tUp")
elif args[:1] == ["cp"]:
    Path(args[2]).write_text(json.dumps({{"app_title": "Ancien titre", "home_recent_count": 7,
                                         "host": "0.0.0.0", "port": 8050, "debug": False}}))
elif args[:1] == ["run"]:
    out = next(a.split(":")[0] for a in args if a.endswith(":/out"))
    name = next(a for a in args if a.startswith("/out/")).removeprefix("/out/")
    Path(out, name).write_bytes(b"volume factice")
"""


def _sqlite(path: Path, rows: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(f"ligne {i}",) for i in range(rows)])
    conn.commit()
    conn.close()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


@pytest.fixture
def old_prod(tmp_path: Path) -> Path:
    """Fausse /home/pi/homeos-deploy, même forme que la prod actuelle."""
    src = tmp_path / "homeos-deploy"
    _write(src / "dashboard/docker-compose.yml", """\
        services:
          data_broker:
            image: ghcr.io/tgoeury/homeos-databroker:latest
            volumes: ["./config_dashboard.py:/app/config.py:ro", "./dashboard_data/:/app/data"]
          datasette:
            image: homeos-datasette:0.65.5
            command: >-
              datasette serve /data/cache.db --host 0.0.0.0 --port 8001
              --metadata /config/metadata.json --setting sql_time_limit_ms 3000
              --setting max_returned_rows 500
            environment:
              TZ: Europe/Paris
              DATASETTE_TOKEN: ${DATASETTE_TOKEN:?jeton manquant}
            volumes: ["./dashboard_data/:/data", "./datasette/metadata.json:/config/metadata.json:ro"]
        """)
    _write(src / "dashboard/.env", f"DATASETTE_TOKEN={FAKE_TOKEN}\n")
    _write(src / "dashboard/datasette/metadata.json", json.dumps({"title": "Ancien titre"}))
    _write(src / "dashboard/config_dashboard.py", 'MQTT_BROKER_HOST = "192.0.2.1"\nHOME_NAME = "Maison"\n')
    _write(src / "dashboard/config_filetransfer.py", f"""\
        NAS_HOST = "192.0.2.20"
        NAS_USER = "compte-factice"
        NAS_PASS = "{FAKE_TOKEN}"
        TRANSPORT = "smb"
        SYNC_JOBS = [{{"name": "base", "local": "/app/dashboard.db", "remote": "/Partage/ancien/data_broker"}}]
        """)
    _sqlite(src / "dashboard/dashboard_data/cache.db", rows=5)
    (src / "dashboard/dashboard_data/cache.db-wal").write_bytes(b"journal perime")
    _write(src / "dashboard/dashboard_data/downloads/releve.csv", "a,b\n1,2\n")
    (src / "dashboard/home_model").mkdir(parents=True)
    (src / "dashboard/home_model/limited.onnx").write_bytes(b"onnx factice")
    _write(src / "dashboard/home_model/notes.txt", "pas un modèle\n")
    _write(src / "services/docker-compose.yml", """\
        name: homeos-services
        services:
          escarcelle:
            image: ghcr.io/tgoeury/homeos-escarcelle-server:latest
            environment:
              - TZ=Europe/Paris
              - ESCARCELLE_TIMEZONE=Europe/Paris
              - ESCARCELLE_PUBLIC_URL=http://192.0.2.1:8100
              - ESCARCELLE_BACKUP_HOUR=4
              - ESCARCELLE_DASHBOARD_PIN=0123
            volumes: ["./escarcelle_data:/app/data"]
        """)
    _sqlite(src / "services/escarcelle_data/escarcelle.db")
    _sqlite(src / "services/escarcelle_data/backups/escarcelle-20261201.db")
    _sqlite(src / "services/jobsmith/data/assistant.db")
    _sqlite(src / "services/vigie/data/vigie.db")
    _write(src / "services/vigie.env", "VIGIE_TZ=Europe/Paris\nVIGIE_LOG_LEVEL=debug\nVIGIE_PORT=8090\n")
    _write(src / "infra/docker-compose.yml", """\
        services:
          zigbee2mqtt:
            image: koenkk/zigbee2mqtt:latest
            devices: ["/dev/ttyUSB0:/dev/ttyUSB0"]
            volumes: ["./z2m-data:/app/data"]
        volumes: {mosquitto-data: {}}
        """)
    _write(src / "infra/z2m-data/database.db", '{"id":1,"type":"Coordinator"}\n')
    _write(src / "infra/z2m-data/configuration.yaml", "homeassistant: false\n")
    return src


@pytest.fixture
def env(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text(DOCKER_STUB.format(python=sys.executable))
    stub.chmod(0o755)
    e = dict(os.environ)
    e["PATH"] = f"{bindir}{os.pathsep}{e['PATH']}"
    e["DOCKER_LOG"] = str(tmp_path / "docker.log")
    e.pop("SUDO_UID", None)
    return e


def run(cmd: list, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], env=env, capture_output=True, text=True, timeout=120)


@pytest.fixture
def backup(tmp_path: Path, old_prod: Path, env: dict) -> Path:
    dest = tmp_path / "sauvegardes"
    dest.mkdir()
    res = run([BACKUP_SH, "--source", old_prod, "--dest", dest], env)
    assert res.returncode == 0, res.stdout + res.stderr
    (out,) = dest.iterdir()
    return out


# ── Syntaxe ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("script", [BACKUP_SH, PREPARE_SH])
def test_scripts_syntax(script: Path):
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    assert os.access(script, os.X_OK)
    if shutil.which("shellcheck"):
        res = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, res.stdout


# ── backup-current.sh ─────────────────────────────────────────────────────────

def test_backup_dry_run_changes_nothing(tmp_path, old_prod, env):
    dest = tmp_path / "sauvegardes"
    dest.mkdir()
    res = run([BACKUP_SH, "--dry-run", "--source", old_prod, "--dest", dest], env)
    assert res.returncode == 0, res.stderr
    assert list(dest.iterdir()) == []
    log = Path(env["DOCKER_LOG"]).read_text()
    assert "compose" not in log and "cp " not in log and "run " not in log
    assert "dashboard/dashboard_data/cache.db" in res.stdout
    assert "infra_mosquitto-data" in res.stdout
    # database.db de zigbee2mqtt est du JSON : pas une base SQLite.
    assert "z2m-data/database.db" not in res.stdout


def test_backup_full(backup, old_prod, env):
    log = Path(env["DOCKER_LOG"]).read_text().splitlines()
    assert log.count("compose stop") == 3          # dashboard, infra, services
    assert "compose start" not in log               # restent arrêtées sans --restart
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    tarball = backup / "homeos-deploy.tar.gz"
    assert stat.S_IMODE(tarball.stat().st_mode) == 0o600
    for rel in ("dashboard/dashboard_data/cache.db", "services/escarcelle_data/escarcelle.db",
                "services/escarcelle_data/backups/escarcelle-20261201.db",
                "services/jobsmith/data/assistant.db", "services/vigie/data/vigie.db"):
        conn = sqlite3.connect(backup / "db" / rel)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        conn.close()
    assert not (backup / "db/infra/z2m-data/database.db").exists()
    assert (backup / "volumes/infra_mosquitto-data.tar.gz").is_file()
    assert json.loads((backup / "jobsmith-config.json").read_text())["app_title"] == "Ancien titre"
    res = subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=backup)
    assert res.returncode == 0


def test_backup_restart_option(tmp_path, old_prod, env):
    dest = tmp_path / "s"
    dest.mkdir()
    res = run([BACKUP_SH, "--restart", "--source", old_prod, "--dest", dest], env)
    assert res.returncode == 0, res.stderr
    assert Path(env["DOCKER_LOG"]).read_text().splitlines().count("compose start") == 3
    # L'ancien Watchtower suit toutes les images : relancé avec sa stack, il remplacerait
    # l'ancienne prod par les nouvelles versions publiées.
    assert Path(env["DOCKER_LOG"]).read_text().splitlines()[-1] == "stop watchtower"


def test_backup_refuses_dest_inside_source(old_prod, env):
    res = run([BACKUP_SH, "--source", old_prod, "--dest", old_prod / "dashboard"], env)
    assert res.returncode != 0
    assert "--dest" in res.stderr
    assert not Path(env["DOCKER_LOG"]).exists()


# ── prepare-imports.sh : données ──────────────────────────────────────────────

def test_prepare_dry_run_writes_nothing(tmp_path, backup, env):
    home = tmp_path / "homeos"
    home.mkdir()
    res = run([PREPARE_SH, "--dry-run", backup, home], env)
    assert res.returncode == 0, res.stderr
    assert list(home.iterdir()) == []
    assert "ruche ← dashboard/dashboard_data" in res.stdout


def test_prepare_data_layout(tmp_path, backup, env):
    home = tmp_path / "homeos"
    home.mkdir()
    res = run([PREPARE_SH, "--no-convert", backup, home], env)
    assert res.returncode == 0, res.stdout + res.stderr
    imports = home / "imports"
    assert sorted(p.name for p in imports.iterdir()) == [
        "belvedere", "escarcelle", "jobsmith", "ruche", "vigie", "zigbee2mqtt"]
    # Copie vérifiée de db/, sans journal WAL brut.
    assert (imports / "ruche/cache.db").read_bytes() == \
        (backup / "db/dashboard/dashboard_data/cache.db").read_bytes()
    assert not list(imports.rglob("*-wal")) and not list(imports.rglob("*-shm"))
    assert (imports / "ruche/downloads/releve.csv").is_file()
    assert sorted(p.name for p in (imports / "belvedere").iterdir()) == ["limited.onnx"]
    assert (imports / "escarcelle/backups/escarcelle-20261201.db").is_file()
    assert (imports / "zigbee2mqtt/database.db").read_text().startswith('{"id"')
    assert not (imports / ".configs").exists()


def test_prepare_keeps_existing_without_force(tmp_path, backup, env):
    home = tmp_path / "homeos"
    (home / "imports/vigie").mkdir(parents=True)
    (home / "imports/vigie/garde.txt").write_text("déjà là")
    res = run([PREPARE_SH, "--no-convert", backup, home], env)
    assert res.returncode == 0, res.stderr
    assert "imports/vigie existe déjà" in res.stdout
    assert (home / "imports/vigie/garde.txt").is_file()
    res = run([PREPARE_SH, "--no-convert", "--force", backup, home], env)
    assert res.returncode == 0, res.stderr
    assert not (home / "imports/vigie/garde.txt").exists()
    assert (home / "imports/vigie/vigie.db").is_file()
    assert not [p for p in (home / "imports").iterdir() if p.name.startswith(".extraction")]


def test_prepare_warns_about_old_names(tmp_path, backup, env):
    """Une préparation d'avant le renommage est signalée, jamais supprimée ni reprise."""
    home = tmp_path / "homeos"
    (home / "imports/data_broker").mkdir(parents=True)
    res = run([PREPARE_SH, "--no-convert", backup, home], env)
    assert res.returncode == 0, res.stderr
    assert "imports/data_broker porte un ancien nom (devenu ruche)" in res.stderr
    assert (home / "imports/data_broker").is_dir() and (home / "imports/ruche/cache.db").is_file()


def test_prepare_refuses_tampered_backup(tmp_path, backup, env):
    (backup / "jobsmith-config.json").write_text("{}")
    home = tmp_path / "homeos"
    home.mkdir()
    res = run([PREPARE_SH, "--no-convert", backup, home], env)
    assert res.returncode != 0
    assert "SHA256SUMS" in res.stderr
    assert list(home.iterdir()) == []


# ── prepare-imports.sh : configurations ───────────────────────────────────────

def test_prepare_converts_configs(tmp_path, backup, env):
    home = tmp_path / "homeos"
    home.mkdir()
    res = run([PREPARE_SH, "--homeos", HOMEOS_ROOT, backup, home], env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert FAKE_TOKEN not in res.stdout + res.stderr       # jamais affiché
    configs = home / "imports/.configs"
    assert stat.S_IMODE(configs.stat().st_mode) == 0o700
    for f in configs.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f.name

    esc = yaml.safe_load((configs / "escarcelle.yml").read_text())
    assert esc["timezone"] == "Europe/Paris" and esc["backup_hour"] == 4
    assert esc["dashboard_pin"] == "0123"                   # chaîne, pas l'entier 123
    assert "public_url" not in esc                          # vient de la fiche

    ds_text = (configs / "lucarne.yml").read_text()
    ds = yaml.safe_load(ds_text)
    assert ds["token"] == FAKE_TOKEN
    assert ds["sql_time_limit_ms"] == 3000 and ds["max_returned_rows"] == 500
    assert ds["metadata"] == {"title": "Ancien titre"}
    assert ds_text.startswith("# homeos-lucarne")         # commentaires de l'exemple gardés

    assert yaml.safe_load((configs / "zigbee2mqtt.yml").read_text()) == {"adapter_path": "/dev/ttyUSB0"}
    job = yaml.safe_load((configs / "jobsmith.yml").read_text())
    assert job == {"app_title": "Ancien titre", "home_recent_count": 7}

    # Convertisseurs des services eux-mêmes (tools/), lancés avec leur venv.
    assert yaml.safe_load((configs / "vigie.yml").read_text())["log_level"] == "debug"
    ft = yaml.safe_load((configs / "estafette.yml").read_text())
    assert ft["nas"]["host"] == "192.0.2.20"
    (folder,) = ft["folders"]
    assert (folder["service"], folder["path"]) == ("ruche", "cache.db")
    assert folder["remote"] == "/Partage/ancien/data_broker"   # dossier du NAS inchangé
    for svc in ("ruche", "belvedere", "almanach"):
        assert (configs / f"{svc}.yml").is_file(), svc


def test_prepare_survives_failed_converter(tmp_path, backup, env):
    """Un convertisseur introuvable : avertissement, les autres continuent."""
    fake_root = tmp_path / "depot"
    (fake_root / "prod").mkdir(parents=True)
    (fake_root / "prod/majordome").symlink_to(MAJORDOME)
    home = tmp_path / "homeos"
    home.mkdir()
    res = run([PREPARE_SH, "--homeos", fake_root, backup, home], env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ruche : conversion impossible" in res.stderr
    assert (home / "imports/.configs/zigbee2mqtt.yml").is_file()
    assert (home / "imports/ruche/cache.db").is_file()


# ── old_config.py ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, variables, expected, missing", [
    ("${A}", {"A": "x"}, "x", []),
    ("$A-$B", {"A": "x", "B": "y"}, "x-y", []),
    ("$$A", {"A": "x"}, "$A", []),
    ("${A:-def}", {}, "def", []),
    ("${A:-def}", {"A": ""}, "def", []),
    ("${A-def}", {"A": ""}, "", []),
    ("${A:?manque}", {}, "", ["A"]),
    ("${A}", {}, "", ["A"]),
])
def test_interpolate(value, variables, expected, missing):
    assert old_config.interpolate(value, variables) == (expected, missing)


def test_set_top_block_keeps_following_comments():
    example = "a: 1\n# bloc\nmeta:\n  x: 1\n  y: 2\n\n# commentaire de b\nb: 2\n"
    out = old_config.set_top_block(example, "meta", {"z": 3})
    assert out == "a: 1\n# bloc\nmeta:\n  z: 3\n\n# commentaire de b\nb: 2\n"


def test_write_private_never_overwrites(tmp_path):
    target = tmp_path / "c.yml"
    target.write_text("ancien")
    with pytest.raises(old_config.OldConfigError):
        old_config.write_private(target, "a: 1\n")
    assert target.read_text() == "ancien"


def test_unresolved_token_reported(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  datasette:\n    environment: {DATASETTE_TOKEN: '${T:?x}'}\n")
    text, taken, ignored = old_config.lucarne(compose, 'token: ""\n')
    assert "token" not in taken and ignored == ["${T} introuvable"]
    assert yaml.safe_load(text)["token"] == ""
