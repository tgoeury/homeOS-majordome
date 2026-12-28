import pytest

from majordome.machine import Machine
from majordome.templates import RESERVED, default_mosquitto_conf, render_override, render_reserved
from majordome.validate import validate_compose

M = Machine(role="main", host_label="rpi", public_host="192.168.1.19", mqtt_host="192.168.1.19",
            mqtt_port=1883, portal_url="http://192.168.1.19", update_policy="auto")


@pytest.fixture
def deploy_dir(tmp_path):
    d = tmp_path / "homeos"
    for rid in RESERVED:
        (d / "services" / rid).mkdir(parents=True)
    return d


def test_reserved_order():
    assert RESERVED == ("mosquitto", "portal", "watchtower")


def test_portal_template_mounts_deploy_dir_same_path(deploy_dir):
    doc = render_reserved("portal", M, deploy_dir)
    svc = doc["services"]["portal"]
    assert f"{deploy_dir}:{deploy_dir}" in svc["volumes"]
    assert "./data:/app/data" in svc["volumes"]
    assert svc["image"] == "ghcr.io/tgoeury/homeos-portal:latest"
    assert svc["ports"] == ["80:8000"] and svc["mem_limit"] == "128m"
    env = svc["environment"]
    assert env["HOMEOS_DEPLOY_DIR"] == str(deploy_dir)
    assert (env["HOMEOS_MQTT_HOST"], env["HOMEOS_MQTT_PORT"], env["HOMEOS_HOST_LABEL"]) == ("192.168.1.19", "1883", "rpi")
    assert env["PORTAL_ROLE"] == "main" and "HOMEOS_MAIN_PORTAL_URL" not in env
    assert doc["x-homeos"]["id"] == "portal" and doc["x-homeos"]["depends_on"] == ["mosquitto"]
    # L'exception « racine montée » n'est jamais acceptée de l'extérieur.
    assert validate_compose(doc, deploy_dir / "services" / "portal", deploy_dir)


def test_portal_template_member(deploy_dir):
    m = Machine(role="member", host_label="yoga", public_host="192.168.1.30", mqtt_host="192.168.1.19",
                portal_url="http://192.168.1.30", main_portal_url="http://192.168.1.19")
    doc = render_reserved("portal", m, deploy_dir)
    assert doc["services"]["portal"]["environment"]["HOMEOS_MAIN_PORTAL_URL"] == "http://192.168.1.19"
    assert doc["x-homeos"]["depends_on"] == []


def test_mosquitto_template_is_valid(deploy_dir):
    doc = render_reserved("mosquitto", M, deploy_dir)
    assert validate_compose(doc, deploy_dir / "services" / "mosquitto", deploy_dir) == []
    svc = doc["services"]["mosquitto"]
    assert svc["image"] == "eclipse-mosquitto:2" and svc["ports"] == ["1883:1883"]
    assert "./config:/mosquitto/config:ro" in svc["volumes"]
    assert doc["x-homeos"]["depends_on"] == []


def test_watchtower_template(deploy_dir):
    svc = render_reserved("watchtower", M, deploy_dir)["services"]["watchtower"]
    assert svc["image"] == "nickfedor/watchtower:latest"
    assert "/var/run/docker.sock:/var/run/docker.sock" in svc["volumes"]
    assert svc["command"] == ["--interval", "600", "--cleanup", "--label-enable"]


def test_unknown_reserved_raises(deploy_dir):
    with pytest.raises(KeyError):
        render_reserved("escarcelle", M, deploy_dir)


def test_default_mosquitto_conf():
    conf = default_mosquitto_conf()
    for line in ("listener 1883", "allow_anonymous true", "persistence true",
                 "persistence_location /mosquitto/data/", "log_dest stdout"):
        assert line in conf.splitlines()


def test_override_labels_follow_policy():
    doc = {"services": {"web": {"image": "x"}, "worker": {"image": "y"}}}
    auto = render_override(doc, "esc", "auto")
    assert set(auto["services"]) == {"web", "worker"}
    for svc in auto["services"].values():
        assert svc["labels"] == {"org.homeos.service": "esc", "com.centurylinklabs.watchtower.enable": "true"}
    manual = render_override(doc, "esc", "manual")
    assert manual["services"]["web"]["labels"]["com.centurylinklabs.watchtower.enable"] == "false"
