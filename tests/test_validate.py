import copy
import os

import pytest

from majordome.validate import ALLOWED_THIRD_PARTY, check_xhomeos, image_name, validate_compose

OK = {"x-homeos": {"id": "esc"},
      "services": {"esc": {"image": "ghcr.io/tgoeury/homeos-escarcelle-server:latest",
                           "volumes": ["./data:/app/data", "./config:/app/config:ro",
                                       "/etc/localtime:/etc/localtime:ro"],
                           "networks": ["homeos-net"]}},
      "networks": {"homeos-net": {"external": True}}}


@pytest.fixture
def deploy_dir(tmp_path):
    d = tmp_path / "homeos"
    (d / "services").mkdir(parents=True)
    return d


@pytest.fixture
def svc_dir(deploy_dir):
    d = deploy_dir / "services" / "esc"
    (d / "data").mkdir(parents=True)
    (d / "config").mkdir()
    return d


def doc_with(**svc_changes):
    doc = copy.deepcopy(OK)
    doc["services"]["esc"].update(svc_changes)
    return doc


def errors(doc, svc_dir, deploy_dir):
    return validate_compose(doc, svc_dir, deploy_dir)


def test_valid_compose(svc_dir, deploy_dir):
    assert validate_compose(OK, svc_dir, deploy_dir) == []


def test_image_name_normalisation():
    assert image_name("docker.io/library/eclipse-mosquitto:2") == "eclipse-mosquitto"
    assert image_name("library/eclipse-mosquitto") == "eclipse-mosquitto"
    assert image_name("koenkk/zigbee2mqtt@sha256:abc") == "koenkk/zigbee2mqtt"
    assert image_name("ghcr.io/tgoeury/homeos-portal:latest") == "ghcr.io/tgoeury/homeos-portal"
    assert image_name("localhost:5000/x:1") == "localhost:5000/x"
    assert "nickfedor/watchtower" in ALLOWED_THIRD_PARTY


def test_foreign_image_refused(svc_dir, deploy_dir):
    errs = errors(doc_with(image="nginx:latest"), svc_dir, deploy_dir)
    assert len(errs) == 1 and "image" in errs[0]


def test_missing_image_refused(svc_dir, deploy_dir):
    doc = doc_with()
    del doc["services"]["esc"]["image"]
    assert any("image" in e for e in errors(doc, svc_dir, deploy_dir))


def test_lookalike_prefix_refused(svc_dir, deploy_dir):
    assert errors(doc_with(image="ghcr.io/tgoeury-evil/x:latest"), svc_dir, deploy_dir)
    assert errors(doc_with(image="ghcr.io/tgoeury/../evil/x"), svc_dir, deploy_dir)


def test_third_party_allowed(svc_dir, deploy_dir):
    for ref in ("eclipse-mosquitto:2", "docker.io/eclipse-mosquitto:2", "docker.io/library/eclipse-mosquitto:2"):
        assert errors(doc_with(image=ref), svc_dir, deploy_dir) == []


@pytest.mark.parametrize("key,value", [
    ("privileged", True), ("cap_add", ["NET_ADMIN"]), ("pid", "host"), ("ipc", "host"),
    ("network_mode", "host"), ("security_opt", ["apparmor:unconfined"]), ("userns_mode", "host"),
    ("cgroup_parent", "/x"), ("volumes_from", ["other"]), ("extends", {"file": "../x.yml"}),
])
def test_privileged_and_caps_refused(svc_dir, deploy_dir, key, value):
    errs = errors(doc_with(**{key: value}), svc_dir, deploy_dir)
    assert len(errs) == 1 and key in errs[0]


def test_privileged_false_is_harmless(svc_dir, deploy_dir):
    assert errors(doc_with(privileged=False), svc_dir, deploy_dir) == []


def test_build_refused(svc_dir, deploy_dir):
    errs = errors(doc_with(build="."), svc_dir, deploy_dir)
    assert errs and any("build" in e for e in errs)


def test_docker_sock_refused(svc_dir, deploy_dir):
    errs = errors(doc_with(volumes=["/var/run/docker.sock:/var/run/docker.sock"]), svc_dir, deploy_dir)
    assert any("docker.sock" in e for e in errs)
    errs = errors(doc_with(environment={"DOCKER_HOST": "unix:///run/docker.sock"}), svc_dir, deploy_dir)
    assert any("docker.sock" in e for e in errs)


def test_localtime_must_be_ro(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["/etc/localtime:/etc/localtime"]), svc_dir, deploy_dir)
    long_ro = {"type": "bind", "source": "/etc/localtime", "target": "/etc/localtime", "read_only": True}
    assert errors(doc_with(volumes=[long_ro]), svc_dir, deploy_dir) == []


def test_mount_escape_via_dotdot_and_symlink(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["../../etc:/x"]), svc_dir, deploy_dir)
    assert errors(doc_with(volumes=["../../../../../../etc:/x"]), svc_dir, deploy_dir)
    assert errors(doc_with(volumes=["/etc:/x"]), svc_dir, deploy_dir)
    os.symlink("/etc", svc_dir / "data" / "evil")
    assert errors(doc_with(volumes=["./data/evil:/x"]), svc_dir, deploy_dir)
    long = {"type": "bind", "source": "./data/evil", "target": "/x"}
    assert errors(doc_with(volumes=[long]), svc_dir, deploy_dir)


def test_deploy_root_mount_refused(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["../..:/x"]), svc_dir, deploy_dir)
    assert errors(doc_with(volumes=["..:/x"]), svc_dir, deploy_dir)
    assert errors(doc_with(volumes=[f"{deploy_dir}:{deploy_dir}"]), svc_dir, deploy_dir)


def test_sibling_service_mount_allowed(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["../ruche/data:/app/broker:ro"]), svc_dir, deploy_dir) == []


def test_named_volume_refused(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["pgdata:/var/lib"]), svc_dir, deploy_dir)
    doc = doc_with(volumes=["./data:/app/data"])
    doc["volumes"] = {"pgdata": {}}
    assert errors(doc, svc_dir, deploy_dir)
    assert errors(doc_with(volumes=[{"type": "volume", "source": "x", "target": "/x"}]), svc_dir, deploy_dir)
    assert errors(doc_with(volumes=["/just/a/target"]), svc_dir, deploy_dir)


def test_tmpfs_allowed(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=[{"type": "tmpfs", "target": "/tmp"}]), svc_dir, deploy_dir) == []


def test_devices_only_for_zigbee(svc_dir, deploy_dir):
    assert errors(doc_with(devices=["/dev/ttyUSB0:/dev/ttyUSB0"]), svc_dir, deploy_dir)
    z = dict(image="koenkk/zigbee2mqtt:latest")
    for dev in ("/dev/ttyACM0:/dev/ttyACM0", "/dev/ttyUSB0", "/dev/serial/by-id/usb-ITead_Sonoff-if00:/dev/ttyACM0"):
        assert errors(doc_with(devices=[dev], **z), svc_dir, deploy_dir) == []
    for dev in ("/dev/sda:/dev/sda", "/dev/serial/by-id/../../sda:/dev/x", "/dev/mem"):
        assert errors(doc_with(devices=[dev], **z), svc_dir, deploy_dir)


def test_network_mode_host_refused(svc_dir, deploy_dir):
    errs = errors(doc_with(network_mode="host"), svc_dir, deploy_dir)
    assert errs and "network_mode" in errs[0]


def test_foreign_network_refused(svc_dir, deploy_dir):
    doc = doc_with(networks=["other"])
    doc["networks"] = {"other": {"external": True}}
    errs = errors(doc, svc_dir, deploy_dir)
    assert errs and all("other" in e for e in errs)
    doc = doc_with()
    doc["networks"] = {"homeos-net": {}}          # non externe
    assert errors(doc, svc_dir, deploy_dir)


def test_env_file_outside_refused(svc_dir, deploy_dir):
    assert errors(doc_with(env_file="../../secrets.env"), svc_dir, deploy_dir)
    assert errors(doc_with(env_file="../other/config/x.env"), svc_dir, deploy_dir)
    assert errors(doc_with(env_file=["./config/x.env"]), svc_dir, deploy_dir) == []
    assert errors(doc_with(env_file=[{"path": "./config/x.env", "required": False}]), svc_dir, deploy_dir) == []


def test_interpolation_refused(svc_dir, deploy_dir):
    assert errors(doc_with(volumes=["${HOME}:/x"]), svc_dir, deploy_dir)
    assert errors(doc_with(environment={"A": "$HOME"}), svc_dir, deploy_dir)
    assert errors(doc_with(environment={"A": "prix en $$"}), svc_dir, deploy_dir) == []


def test_dotenv_file_refused(svc_dir, deploy_dir):
    (svc_dir / ".env").write_text("X=1\n")
    assert any(".env" in e for e in errors(OK, svc_dir, deploy_dir))


def test_include_and_unknown_top_level_refused(svc_dir, deploy_dir):
    doc = copy.deepcopy(OK)
    doc["include"] = ["../../x.yml"]
    assert errors(doc, svc_dir, deploy_dir)
    doc = copy.deepcopy(OK)
    doc["secrets"] = {"s": {"file": "/etc/shadow"}}
    assert errors(doc, svc_dir, deploy_dir)


def test_no_services_refused(svc_dir, deploy_dir):
    assert errors({"x-homeos": {"id": "esc"}}, svc_dir, deploy_dir)


def test_xhomeos_id_mismatch():
    doc = copy.deepcopy(OK)
    doc["x-homeos"]["id"] = "autre"
    assert len(check_xhomeos(doc, "esc")) == 1
    assert check_xhomeos(OK, "esc") == []
    assert check_xhomeos({"services": {}}, "esc")


def test_majordome_id_is_reserved():
    """« majordome » désigne Majordome lui-même dans les demandes du portail."""
    doc = {**OK, "x-homeos": {**OK["x-homeos"], "id": "majordome"}}
    assert any("réservé" in e for e in check_xhomeos(doc, "majordome"))
    bad_deps = copy.deepcopy(OK)
    bad_deps["x-homeos"]["depends_on"] = "mosquitto"
    assert check_xhomeos(bad_deps, "esc")
