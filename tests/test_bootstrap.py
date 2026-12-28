import logging
import threading
from pathlib import Path

import pytest
import yaml

from conftest import settings_for
from majordome import bootstrap, machine, main
from majordome.docker import DockerError
from majordome.status import StatusBook
from fakes import FakeDocker
from helpers import compose_for


@pytest.fixture
def docker():
    d = FakeDocker()
    d.ephemeral_results["python"] = "192.168.1.19\n"
    d.name = "rpi"
    return d


def desired(d: Path, sid: str) -> str | None:
    p = d / "services" / sid / ".desired"
    return p.read_text().strip() if p.exists() else None


def test_detect_host_uses_env_first(tmp_path, docker):
    assert bootstrap.detect_host(docker, settings_for(tmp_path, public_host="10.0.0.5", host_label="yoga")) == ("10.0.0.5", "yoga")
    assert docker.calls_of("run_ephemeral") == [] and docker.calls_of("info_name") == []


def test_detect_host_probes_docker(tmp_path, docker):
    s = settings_for(tmp_path, public_host=None, host_label=None)
    assert bootstrap.detect_host(docker, s) == ("192.168.1.19", "rpi")
    (call,) = docker.calls_of("run_ephemeral")
    assert call[1] == s.own_image and call[4] == "host"


def test_first_run_creates_tree_and_socle(tmp_path, docker, caplog):
    s = settings_for(tmp_path, public_host=None, host_label=None)
    with caplog.at_level(logging.INFO):
        m = bootstrap.first_run(s, docker)
    for sub in ("services", "requests", "backups", "imports"):
        assert (tmp_path / sub).is_dir()
    assert "homeos-net" in docker.networks
    assert machine.load(tmp_path) == m and m.public_host == "192.168.1.19" and m.host_label == "rpi"
    assert [desired(tmp_path, x) for x in ("mosquitto", "portal", "watchtower")] == ["up"] * 3
    assert "Portail : http://192.168.1.19/" in caplog.text


def test_first_run_manual_skips_watchtower(tmp_path, docker):
    bootstrap.first_run(settings_for(tmp_path, update_policy="manual"), docker)
    assert desired(tmp_path, "watchtower") is None and desired(tmp_path, "portal") == "up"


def test_first_run_member_skips_mosquitto(tmp_path, docker):
    s = settings_for(tmp_path, role="member", mqtt_host="192.168.1.19", main_portal_url="http://192.168.1.19",
                     public_host="192.168.1.30")
    m = bootstrap.first_run(s, docker)
    assert m.role == "member" and m.mqtt_host == "192.168.1.19"
    assert desired(tmp_path, "mosquitto") is None and desired(tmp_path, "portal") == "up"


def test_first_run_keeps_existing_desired(tmp_path, docker):
    (tmp_path / "services" / "portal").mkdir(parents=True)
    (tmp_path / "services" / "portal" / ".desired").write_text("down\n")
    bootstrap.first_run(settings_for(tmp_path), docker)
    assert desired(tmp_path, "portal") == "down"


def test_first_run_keeps_existing_machine(tmp_path, docker):
    bootstrap.first_run(settings_for(tmp_path, update_policy="manual"), docker)
    m = bootstrap.first_run(settings_for(tmp_path, update_policy="auto", public_host="10.9.9.9"), docker)
    assert m.update_policy == "manual" and m.public_host == "192.168.1.19"


def test_same_path_ok_removes_probe(tmp_path, docker):
    s = settings_for(tmp_path)
    bootstrap.check_same_path(docker, s)
    (call,) = docker.calls_of("run_ephemeral")
    assert call[2][:2] == ("test", "-f") and call[2][2].startswith(str(tmp_path / ".majordome-probe-"))
    assert call[3] == (f"{tmp_path}:{tmp_path}:ro",)
    assert list(tmp_path.iterdir()) == []


def test_same_path_failure_exits(tmp_path, docker):
    docker.ephemeral_results["test"] = DockerError("docker run a échoué (code 1)", "")
    with pytest.raises(SystemExit) as exc:
        bootstrap.check_same_path(docker, settings_for(tmp_path))
    assert "même chemin" in str(exc.value)
    assert list(tmp_path.iterdir()) == []


def test_cli_validate_exit_codes(tmp_path, capsys):
    svc = tmp_path / "services" / "esc"
    (svc / "data").mkdir(parents=True)
    good = svc / "compose.yml"
    good.write_text(yaml.safe_dump(compose_for("esc")))
    assert main.main(["validate", str(good)]) == 0
    bad_doc = compose_for("esc", image="nginx:latest")
    good.write_text(yaml.safe_dump(bad_doc))
    assert main.main(["validate", str(good)]) == 1
    assert "nginx" in capsys.readouterr().out
    good.write_text("services: [oups\n")
    assert main.main(["validate", str(good)]) == 1
    assert main.main(["validate", str(tmp_path / "absent.yml")]) == 1


def test_watch_filter(tmp_path):
    f = main.make_watch_filter(tmp_path)
    yes = ["machine.yml", "requests/2026-x.json", "services/esc", "services/esc/compose.yml",
           "services/esc/.desired", "services/esc/.policy", "services/esc/config/config.yml"]
    no = ["status.json", ".status.json.tmp-1", "requests/.tmp.json", "backups/esc-1/esc.db",
          "services/esc/data/esc.db", "services/esc/.majordome.override.yml",
          "services/esc/.majordome.applied", "imports/x.db", "services/esc/log/x.log"]
    for rel in yes:
        assert f(None, str(tmp_path / rel)), rel
    for rel in no:
        assert not f(None, str(tmp_path / rel)), rel


def test_tick_runs_requests_then_pass_then_updates(tmp_path, docker, monkeypatch):
    s = settings_for(tmp_path, public_host="192.168.1.19", host_label="rpi")
    bootstrap.first_run(s, docker)
    loop = main.Loop(s, docker, StatusBook())
    checks = []
    monkeypatch.setattr(main.Loop, "_check_updates", lambda self, force=False: checks.append(force))
    loop.tick()
    assert (tmp_path / "status.json").exists()
    assert [c[1] for c in docker.calls_of("compose_up")] == ["homeos-mosquitto", "homeos-portal", "homeos-watchtower"]
    assert checks == [False]


def test_tick_never_raises(tmp_path, docker):
    s = settings_for(tmp_path)          # pas de machine.yml : la passe lève, la boucle non
    main.Loop(s, docker, StatusBook()).tick()


def test_run_stops_on_event(tmp_path, docker, monkeypatch):
    s = settings_for(tmp_path, public_host="192.168.1.19", host_label="rpi", scan_interval=0.2, debounce=0.05)
    stop = threading.Event()
    ticks = []
    monkeypatch.setattr(main.Loop, "tick", lambda self: (ticks.append(1), len(ticks) >= 2 and stop.set()))
    main.run(s, docker=docker, stop_event=stop)
    assert len(ticks) >= 2
