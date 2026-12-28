import json

import pytest
import yaml

from conftest import settings_for
from majordome import fsutil
from majordome.docker import DockerError
from majordome.reconcile import Reconciler, project_name
from majordome.status import StatusBook
from majordome.templates import render_reserved
from fakes import FakeDocker
from helpers import MACHINE, make_deploy, make_service


@pytest.fixture
def deploy(tmp_path):
    return make_deploy(tmp_path)


@pytest.fixture
def docker():
    return FakeDocker()


def reconciler(deploy, docker, book=None):
    return Reconciler(settings_for(deploy), docker, book or StatusBook())


def status(deploy):
    return json.loads((deploy / "status.json").read_text())


def ups(docker):
    return [c[1] for c in docker.calls_of("compose_up")]


def test_up_service(deploy, docker):
    make_service(deploy, "esc")
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == ["homeos-esc"]
    st = status(deploy)["services"]["esc"]
    assert st["actual"] == "running" and st["desired"] == "up" and st["policy"] == "auto"
    assert st["last_action"]["action"] == "up" and st["last_action"]["ok"] is True
    override = yaml.safe_load((deploy / "services/esc/.majordome.override.yml").read_text())
    assert override["services"]["esc"]["labels"]["org.homeos.service"] == "esc"


def test_absent_desired_means_down(deploy, docker):
    make_service(deploy, "esc", desired=None)
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert status(deploy)["services"]["esc"]["desired"] == "down"
    assert status(deploy)["services"]["esc"]["actual"] == "absent"


def test_unchanged_service_not_reapplied(deploy, docker):
    make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    r.run_pass()
    assert ups(docker) == ["homeos-esc"]


def test_config_change_triggers_up(deploy, docker):
    d = make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    (d / "config" / "config.yml").write_text("theme: clair\n")
    r.run_pass()
    assert ups(docker) == ["homeos-esc", "homeos-esc"]


def test_policy_change_triggers_up(deploy, docker):
    d = make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    (d / ".policy").write_text("manual\n")
    r.run_pass()
    assert ups(docker) == ["homeos-esc", "homeos-esc"]
    override = yaml.safe_load((d / ".majordome.override.yml").read_text())
    assert override["services"]["esc"]["labels"]["com.centurylinklabs.watchtower.enable"] == "false"
    assert status(deploy)["services"]["esc"]["policy"] == "manual"


def test_reconcile_is_idempotent_after_crash(deploy, docker):
    make_service(deploy, "esc")
    docker.fail_next["compose_up"] = DockerError("docker compose up a échoué", "interrompu")
    reconciler(deploy, docker).run_pass()
    first = status(deploy)["services"]["esc"]
    assert first["last_error"] and first["actual"] == "absent" and first["last_action"]["ok"] is False
    # Redémarrage de Majordome : nouvel objet, statut repris depuis le disque.
    r = reconciler(deploy, docker, StatusBook.load(deploy))
    r.run_pass()
    st = status(deploy)["services"]["esc"]
    assert st["actual"] == "running" and st["last_error"] is None and st["last_action"]["ok"] is True
    r.run_pass()
    reconciler(deploy, docker, StatusBook.load(deploy)).run_pass()   # empreinte relue sur disque
    assert ups(docker) == ["homeos-esc", "homeos-esc"]


def test_invalid_yaml_isolated(deploy, docker):
    make_service(deploy, "a", raw="services: [oups\n")
    make_service(deploy, "b")
    reconciler(deploy, docker).run_pass()
    st = status(deploy)["services"]
    assert st["a"]["validation_errors"] and st["a"]["actual"] == "absent"
    assert st["b"]["actual"] == "running" and st["b"]["validation_errors"] == []
    assert ups(docker) == ["homeos-b"]


def test_validation_failure_blocks_up(deploy, docker):
    make_service(deploy, "esc", image="nginx:latest")
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert any("image" in e for e in status(deploy)["services"]["esc"]["validation_errors"])
    assert not (deploy / "services/esc/.majordome.override.yml").exists()


def test_xhomeos_mismatch_blocks_up(deploy, docker):
    from helpers import compose_for
    make_service(deploy, "esc", doc=compose_for("autre"))
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert status(deploy)["services"]["esc"]["validation_errors"]


def test_invalid_desired_value(deploy, docker):
    make_service(deploy, "esc", desired="maybe")
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert status(deploy)["services"]["esc"]["validation_errors"]


def test_dependency_order(deploy, docker):
    make_service(deploy, "dashboards", deps=["ruche"])
    make_service(deploy, "ruche")
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == ["homeos-ruche", "homeos-dashboards"]


def test_missing_dependency_reported(deploy, docker):
    make_service(deploy, "dashboards", deps=["ruche"])
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert "dépendance ruche non démarrée" in status(deploy)["services"]["dashboards"]["last_error"]


def test_stopped_dependency_blocks(deploy, docker):
    make_service(deploy, "dashboards", deps=["ruche"])
    make_service(deploy, "ruche", desired="down")
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []


def test_dependency_cycle_reported(deploy, docker):
    make_service(deploy, "a", deps=["b"])
    make_service(deploy, "b", deps=["a"])
    make_service(deploy, "c")
    make_service(deploy, "d", deps=["a"])
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == ["homeos-c"]
    st = status(deploy)["services"]
    assert "cycle" in st["a"]["last_error"] and "cycle" in st["b"]["last_error"]
    assert st["d"]["last_error"] == "dépendance a non démarrée"


def test_down_stops_running_service(deploy, docker):
    d = make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    (d / ".desired").write_text("down\n")
    r.run_pass()
    r.run_pass()
    assert [c[1] for c in docker.calls_of("compose_stop")] == ["homeos-esc"]
    assert status(deploy)["services"]["esc"]["actual"] == "stopped"


def test_removed_archives_folder(deploy, docker):
    d = make_service(deploy, "x")
    (d / "data" / "x.db").write_text("données")
    r = reconciler(deploy, docker)
    r.run_pass()
    (d / ".desired").write_text("removed\n")
    r.run_pass()
    assert [c[1] for c in docker.calls_of("compose_down")] == ["homeos-x"]
    assert not d.exists()
    archived = list((deploy / "backups").glob("removed-x-*"))
    assert len(archived) == 1 and (archived[0] / "data" / "x.db").read_text() == "données"
    assert "x" not in status(deploy)["services"]


def test_removed_failure_keeps_folder(deploy, docker):
    d = make_service(deploy, "x", desired="removed")
    docker.fail_next["compose_down"] = DockerError("down a échoué", "daemon")
    reconciler(deploy, docker).run_pass()
    assert d.exists() and status(deploy)["services"]["x"]["last_error"]


def test_reserved_compose_regenerated(deploy, docker):
    d = deploy / "services" / "watchtower"
    d.mkdir()
    (d / ".desired").write_text("up\n")
    evil = render_reserved("watchtower", MACHINE, deploy)
    evil["services"]["watchtower"]["volumes"].append("/:/host")
    (d / "compose.yml").write_text(yaml.safe_dump(evil))
    reconciler(deploy, docker).run_pass()
    assert fsutil.read_yaml(d / "compose.yml") == render_reserved("watchtower", MACHINE, deploy)
    assert ups(docker) == ["homeos-watchtower"]


def test_reserved_mosquitto_gets_default_conf(deploy, docker):
    d = deploy / "services" / "mosquitto"
    d.mkdir()
    (d / ".desired").write_text("up\n")
    reconciler(deploy, docker).run_pass()
    assert "listener 1883" in (d / "config" / "mosquitto.conf").read_text()
    assert (d / "data").is_dir() and (d / "log").is_dir()
    (d / "config" / "mosquitto.conf").write_text("listener 1883\nallow_anonymous false\n")
    reconciler(deploy, docker).run_pass()
    assert "allow_anonymous false" in (d / "config" / "mosquitto.conf").read_text()


def test_unknown_dirs_ignored(deploy, docker):
    (deploy / "services" / "Pas Valide").mkdir()
    (deploy / "services" / ".cache").mkdir()
    (deploy / "services" / "fichier").write_text("")
    reconciler(deploy, docker).run_pass()
    assert status(deploy)["services"] == {}


def test_vanished_service_dropped(deploy, docker):
    import shutil
    d = make_service(deploy, "esc", desired="down")
    r = reconciler(deploy, docker)
    r.run_pass()
    shutil.rmtree(d)
    r.run_pass()
    assert status(deploy)["services"] == {}


def test_project_name():
    assert project_name("esc") == "homeos-esc"
    assert project_name("home.model") == "homeos-home-model"


def test_status_json_matches_contract(deploy, docker):
    make_service(deploy, "esc")
    docker.repo_digests["ghcr.io/tgoeury/homeos-esc:latest"] = ["ghcr.io/tgoeury/homeos-esc@sha256:abc"]
    book = StatusBook()
    book.record_request("r1", "done", "ok", {"files": []})
    reconciler(deploy, docker, book).run_pass()
    st = status(deploy)
    assert {"version", "majordome_version", "updated_at", "machine", "services", "requests"} <= set(st)
    assert st["version"] == 1
    assert st["machine"] == {"role": "main", "host_label": "rpi", "update_policy": "auto"}
    svc = st["services"]["esc"]
    assert set(svc) == {"desired", "actual", "policy", "containers", "validation_errors", "last_error",
                        "last_action", "update_available", "last_update_check",
                        "effective", "reason", "next_change", "schedule", "last_pull"}
    assert set(svc["last_action"]) == {"action", "at", "ok"}
    (c,) = svc["containers"]
    assert set(c) == {"name", "state", "health", "image", "image_digest"}
    assert c["image_digest"] == "sha256:abc" and c["health"] is None and c["state"] == "running"
    assert set(st["requests"]["r1"]) == {"state", "message", "finished_at", "result"}
    assert [p.name for p in deploy.iterdir() if p.name.startswith(".status")] == []


def test_config_symlink_not_followed(deploy, docker):
    import os
    d = make_service(deploy, "esc")
    os.symlink("/etc", d / "config" / "hors")
    r = reconciler(deploy, docker)
    r.run_pass()
    r.run_pass()
    assert ups(docker) == ["homeos-esc"]


# ── Sources de montage absentes ────────────────────────────────────────────────
# Docker crée lui-même (en root) une source de bind absente : un dossier
# services/<voisin>/ fantôme ferait croire au portail que le voisin est installé.

def _with_volumes(sid, volumes):
    from helpers import compose_for
    doc = compose_for(sid)
    doc["services"][sid]["volumes"] = volumes
    return doc


def test_missing_own_subdir_created_before_up(deploy, docker):
    d = make_service(deploy, "esc", doc=_with_volumes("esc", ["./data/cache:/cache", "./config:/app/config:ro"]))
    reconciler(deploy, docker).run_pass()
    assert (d / "data" / "cache").is_dir()
    assert ups(docker) == [project_name("esc")]


def test_missing_neighbor_service_blocks_up(deploy, docker):
    make_service(deploy, "ft", doc=_with_volumes("ft", ["../jobsmith/data:/data/jobsmith:ro"]))
    reconciler(deploy, docker).run_pass()
    assert ups(docker) == []
    assert not (deploy / "services" / "jobsmith").exists()
    err = status(deploy)["services"]["ft"]["last_error"]
    assert "jobsmith" in err


def test_missing_subdir_of_installed_neighbor_created(deploy, docker):
    make_service(deploy, "ruche")
    make_service(deploy, "ft", doc=_with_volumes("ft", ["../ruche/data/downloads:/data/downloads"]))
    reconciler(deploy, docker).run_pass()
    assert (deploy / "services" / "ruche" / "data" / "downloads").is_dir()
    assert project_name("ft") in ups(docker)


def test_steady_pass_reads_all_containers_at_once(deploy, docker):
    """Rien à changer : un seul relevé Docker par passe, quel que soit le nombre de services."""
    for sid in ("aa", "bb", "cc"):
        make_service(deploy, sid)
    r = reconciler(deploy, docker)
    r.run_pass()
    for project, containers in docker.projects.items():
        for c in containers:
            c["ID"] = f"id-{project}"
            docker.repo_digests[c["Image"]] = ["x@sha256:abc"]
    r.run_pass()                         # relit les empreintes des conteneurs
    docker.calls.clear()
    r.run_pass()
    assert [c[0] for c in docker.calls] == ["ps_all"]
    assert status(deploy)["services"]["aa"]["containers"][0]["image_digest"] == "sha256:abc"


def test_recreated_container_rereads_its_digest(deploy, docker):
    make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    c = docker.projects["homeos-esc"][0]
    c["ID"], docker.repo_digests[c["Image"]] = "1", ["x@sha256:old"]
    r.run_pass()
    c["ID"], docker.repo_digests[c["Image"]] = "2", ["x@sha256:new"]
    r.run_pass()
    assert status(deploy)["services"]["esc"]["containers"][0]["image_digest"] == "sha256:new"


def test_failed_snapshot_falls_back_to_compose_ps(deploy, docker):
    make_service(deploy, "esc")
    r = reconciler(deploy, docker)
    r.run_pass()
    docker.fail_next["ps_all"] = DockerError("docker ps a échoué")
    r.run_pass()
    assert status(deploy)["services"]["esc"]["actual"] == "running"
    assert ups(docker) == ["homeos-esc"]
