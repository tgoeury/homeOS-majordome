from datetime import datetime, timedelta

import httpx

from conftest import settings_for
from majordome import selfupdate, updates
from majordome.docker import DockerError
from majordome.machine import Machine
from majordome.status import StatusBook
from fakes import FakeDocker

PORTAL = "ghcr.io/tgoeury/homeos-portal:latest"
MOSQ = "eclipse-mosquitto:2"
OWN = "ghcr.io/tgoeury/homeos-majordome:latest"


class Registry:
    """Faux registres ghcr.io et Docker Hub (jeton anonyme puis HEAD du manifeste)."""

    def __init__(self, digests: dict[tuple[str, str, str], str]):
        self.digests = digests            # (hôte, dépôt, tag) → digest
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if path == "/token":
            scope = request.url.params["scope"]
            if host == "auth.docker.io":
                assert request.url.params["service"] == "registry.docker.io"
            return httpx.Response(200, json={"token": f"jeton:{scope}"})
        assert request.method == "HEAD"
        assert "application/vnd.oci.image.index.v1+json" in request.headers["accept"]
        assert "application/vnd.docker.distribution.manifest.list.v2+json" in request.headers["accept"]
        repo, _, tag = path.removeprefix("/v2/").partition("/manifests/")
        assert request.headers["authorization"] == f"Bearer jeton:repository:{repo}:pull"
        digest = self.digests.get((host, repo, tag))
        if digest is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"Docker-Content-Digest": digest})


def client_for(registry):
    return httpx.Client(transport=httpx.MockTransport(registry))


def test_parse_ref():
    assert updates.parse_ref(PORTAL) == ("ghcr.io", "tgoeury/homeos-portal", "latest")
    assert updates.parse_ref(MOSQ) == ("docker.io", "library/eclipse-mosquitto", "2")
    assert updates.parse_ref("koenkk/zigbee2mqtt") == ("docker.io", "koenkk/zigbee2mqtt", "latest")
    assert updates.parse_ref("docker.io/library/eclipse-mosquitto:2") == ("docker.io", "library/eclipse-mosquitto", "2")


def test_remote_digest_ghcr():
    reg = Registry({("ghcr.io", "tgoeury/homeos-portal", "latest"): "sha256:new"})
    assert updates.remote_digest(PORTAL, client_for(reg)) == "sha256:new"
    assert reg.calls[0].url.host == "ghcr.io" and reg.calls[0].url.path == "/token"


def test_remote_digest_dockerhub_library():
    reg = Registry({("registry-1.docker.io", "library/eclipse-mosquitto", "2"): "sha256:mosq"})
    assert updates.remote_digest(MOSQ, client_for(reg)) == "sha256:mosq"
    assert reg.calls[0].url.host == "auth.docker.io"


def test_remote_digest_errors_are_none():
    def boom(request):
        raise httpx.ConnectError("hors ligne", request=request)
    assert updates.remote_digest(PORTAL, httpx.Client(transport=httpx.MockTransport(boom))) is None
    assert updates.remote_digest(PORTAL, client_for(Registry({}))) is None          # 404
    assert updates.remote_digest("quay.io/x/y:1", client_for(Registry({}))) is None  # registre non géré


def book_with_services():
    book = StatusBook()
    for sid, image in (("portal", PORTAL), ("mosquitto", MOSQ)):
        book.set_service(sid, desired="up", actual="running",
                         containers=[{"name": sid, "state": "running", "health": None,
                                      "image": image, "image_digest": None}])
    book.set_service("arrete", desired="down", containers=[])
    return book


def fake_docker():
    docker = FakeDocker()
    docker.repo_digests = {PORTAL: ["ghcr.io/tgoeury/homeos-portal@sha256:old"],
                           MOSQ: ["eclipse-mosquitto@sha256:mosq"],
                           OWN: ["ghcr.io/tgoeury/homeos-majordome@sha256:dep"]}
    return docker


REMOTE = {("ghcr.io", "tgoeury/homeos-portal", "latest"): "sha256:new",
          ("registry-1.docker.io", "library/eclipse-mosquitto", "2"): "sha256:mosq",
          ("ghcr.io", "tgoeury/homeos-majordome", "latest"): "sha256:dep2"}


def test_update_available_flag(tmp_path):
    book = book_with_services()
    ran = updates.check_all(tmp_path, fake_docker(), book, client_for(Registry(REMOTE)), own_image=OWN)
    assert ran is True
    assert book.services["portal"]["update_available"] is True
    assert book.services["mosquitto"]["update_available"] is False
    assert book.services["portal"]["last_update_check"]
    assert book.services["arrete"]["update_available"] is False      # pas vérifié (pas up)
    assert book.majordome["update_available"] is True and book.majordome["image"] == OWN


def test_unknown_remote_is_none(tmp_path):
    book = book_with_services()
    updates.check_all(tmp_path, fake_docker(), book, client_for(Registry({})))
    assert book.services["portal"]["update_available"] is None


def test_check_runs_once_per_day(tmp_path):
    reg = Registry(REMOTE)
    book = book_with_services()
    docker = fake_docker()
    t0 = datetime(2026, 12, 18, 21, 0).astimezone()
    assert updates.check_all(tmp_path, docker, book, client_for(reg), now=t0) is True
    n = len(reg.calls)
    assert updates.check_all(tmp_path, docker, book, client_for(reg), now=t0 + timedelta(hours=23)) is False
    assert len(reg.calls) == n
    assert updates.check_all(tmp_path, docker, book, client_for(reg), now=t0 + timedelta(hours=1), force=True)
    assert updates.check_all(tmp_path, docker, book, client_for(reg), now=t0 + timedelta(hours=26)) is True


def test_due_survives_restart(tmp_path):
    book = book_with_services()
    updates.check_all(tmp_path, fake_docker(), book, client_for(Registry(REMOTE)))
    book.write(tmp_path, *(__import__("os").getuid(), __import__("os").getgid()), None)
    assert updates.is_due(StatusBook.load(tmp_path)) is False


def test_auto_policy_triggers_self_update(tmp_path):
    docker = fake_docker()
    book = StatusBook()
    book.majordome["update_available"] = True
    s = settings_for(tmp_path)
    assert updates.maybe_self_update(docker, s, book, Machine(update_policy="manual")) is False
    assert docker.calls_of("run_ephemeral") == []
    assert updates.maybe_self_update(docker, s, book, Machine(update_policy="auto")) is True
    (call,) = docker.calls_of("run_ephemeral")
    _, image, args, binds, network, detach = call
    assert image == s.own_image and detach is True
    assert args == ("python", "-m", "majordome.main", "self-update", "--container", "homeos-majordome")
    assert binds == ("/var/run/docker.sock:/var/run/docker.sock",)


INSPECT = {
    "Name": "/homeos-majordome",
    "Image": "sha256:ancienne",
    "Config": {
        "Image": OWN,
        "Env": ["HOMEOS_DEPLOY_DIR=/home/pi/homeos", "HOMEOS_PUBLIC_HOST=192.168.1.19",
                "PATH=/usr/local/bin:/usr/bin", "PYTHON_VERSION=3.12.8", "TZ=Europe/Paris",
                "MAJORDOME_SCAN_INTERVAL=30"],
        "Labels": {"org.opencontainers.image.version": "0.1.0", "maison": "oui"},
    },
    "HostConfig": {
        "Binds": ["/var/run/docker.sock:/var/run/docker.sock", "/home/pi/homeos:/home/pi/homeos"],
        "RestartPolicy": {"Name": "unless-stopped"},
        "NetworkMode": "bridge",
    },
}


def test_recreate_preserves_binds_env_labels():
    docker = FakeDocker()
    docker.containers["homeos-majordome"] = INSPECT
    assert selfupdate.recreate(docker, "homeos-majordome", OWN) == 0
    assert [c[0] for c in docker.calls] == ["inspect_container", "pull_image", "remove_container", "run_container"]
    (spec,) = docker.run_specs
    assert spec["name"] == "homeos-majordome" and spec["image"] == OWN
    assert spec["binds"] == INSPECT["HostConfig"]["Binds"]
    assert spec["env"] == ["HOMEOS_DEPLOY_DIR=/home/pi/homeos", "HOMEOS_PUBLIC_HOST=192.168.1.19",
                           "TZ=Europe/Paris", "MAJORDOME_SCAN_INTERVAL=30"]
    assert spec["labels"] == {"maison": "oui"}
    assert spec["restart"] == "unless-stopped" and spec["network"] == "bridge"


def test_recreate_rolls_back_on_failure():
    docker = FakeDocker()
    docker.containers["homeos-majordome"] = INSPECT
    docker.fail_next["run_container"] = DockerError("run a échoué", "port déjà pris")
    assert selfupdate.recreate(docker, "homeos-majordome", OWN) == 1
    assert [s["image"] for s in docker.run_specs] == ["sha256:ancienne"]
    assert [c[1] for c in docker.calls_of("run_container")] == [OWN, "sha256:ancienne"]


def test_recreate_pull_failure_touches_nothing():
    docker = FakeDocker()
    docker.containers["homeos-majordome"] = INSPECT
    docker.fail_next["pull_image"] = DockerError("pull a échoué", "réseau")
    assert selfupdate.recreate(docker, "homeos-majordome", OWN) == 1
    assert docker.calls_of("remove_container") == []


def test_recreate_absent_container():
    assert selfupdate.recreate(FakeDocker(), "homeos-majordome", OWN) == 1


def test_service_started_by_hand_is_checked(tmp_path):
    book = StatusBook()
    for sid, effective in (("lance", "up"), ("coupe", "down")):
        book.set_service(sid, desired="down", effective=effective, containers=[{"name": sid, "image": OWN}])
    updates.check_all(tmp_path, fake_docker(), book, client_for(Registry(REMOTE)))
    assert book.services["lance"]["last_update_check"] and not book.services["coupe"].get("last_update_check")
