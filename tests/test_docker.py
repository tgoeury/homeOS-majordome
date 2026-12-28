import json
import subprocess
from pathlib import Path

import pytest

from majordome.docker import Docker, DockerError
from fakes import FakeDocker


class Recorder:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.calls = []
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def test_compose_up_command_line(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(subprocess, "run", rec)
    Docker().compose_up("homeos-x", [Path("/d/services/x/compose.yml"),
                                     Path("/d/services/x/.majordome.override.yml")], Path("/d/services/x"))
    argv, kw = rec.calls[0]
    assert argv == ["docker", "compose", "-p", "homeos-x", "-f", "/d/services/x/compose.yml", "-f",
                    "/d/services/x/.majordome.override.yml", "up", "-d", "--remove-orphans"]
    assert kw["timeout"] == 600 and kw["cwd"] == Path("/d/services/x")


def test_ps_parses_both_formats(monkeypatch):
    a = {"Name": "homeos-x-web-1", "State": "running", "Health": "", "Image": "ghcr.io/tgoeury/x:latest"}
    b = {"Name": "homeos-x-db-1", "State": "exited", "Health": "", "Image": "ghcr.io/tgoeury/y:latest"}
    monkeypatch.setattr(subprocess, "run", Recorder(json.dumps(a) + "\n" + json.dumps(b) + "\n"))
    assert Docker().compose_ps("homeos-x") == [a, b]
    monkeypatch.setattr(subprocess, "run", Recorder(json.dumps([a, b])))
    assert Docker().compose_ps("homeos-x") == [a, b]
    monkeypatch.setattr(subprocess, "run", Recorder(""))
    assert Docker().compose_ps("homeos-x") == []


def test_nonzero_exit_raises_with_stderr(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Recorder(returncode=1, stderr="no such image"))
    with pytest.raises(DockerError) as exc:
        Docker().compose_pull("homeos-x", [Path("/d/compose.yml")], Path("/d"))
    assert "no such image" in exc.value.stderr


def test_missing_binary_raises_docker_error(monkeypatch):
    def boom(argv, **kw):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(DockerError):
        Docker().info_name()


def test_inspect_absent_container_is_none(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Recorder(returncode=1, stderr="Error: No such container: x"))
    assert Docker().inspect_container("x") is None


def test_run_container_command_line(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(subprocess, "run", rec)
    Docker().run_container({"name": "homeos-majordome", "image": "img:1", "env": ["A=1"],
                            "binds": ["/a:/a"], "restart": "unless-stopped",
                            "labels": {"k": "v"}, "network": None})
    argv = rec.calls[0][0]
    assert argv == ["docker", "run", "-d", "--name", "homeos-majordome", "--restart", "unless-stopped",
                    "-e", "A=1", "-v", "/a:/a", "--label", "k=v", "img:1"]


def test_fake_docker_tracks_projects(tmp_path):
    compose = tmp_path / "compose.yml"
    compose.write_text("services:\n  web:\n    image: ghcr.io/tgoeury/x:latest\n")
    fake = FakeDocker()
    fake.compose_up("homeos-x", [compose], tmp_path)
    assert [c["State"] for c in fake.compose_ps("homeos-x")] == ["running"]
    fake.compose_stop("homeos-x", [compose], tmp_path)
    assert [c["State"] for c in fake.compose_ps("homeos-x")] == ["exited"]
    fake.compose_down("homeos-x", [compose], tmp_path)
    assert fake.compose_ps("homeos-x") == []
    fake.fail_next["compose_up"] = DockerError("boom", "pull access denied")
    with pytest.raises(DockerError):
        fake.compose_up("homeos-x", [compose], tmp_path)
    fake.compose_up("homeos-x", [compose], tmp_path)


def test_ps_all_one_process_same_fields_as_compose_ps(monkeypatch):
    def line(name, status, project="homeos-x", oneoff="False"):
        return json.dumps({"ID": name, "Name": name, "State": "running", "Status": status,
                           "Image": "img", "Project": project, "Oneoff": oneoff})
    rec = Recorder("\n".join([line("b", "Up 2 hours (healthy)"), line("a", "Up 1 second (health: starting)"),
                              line("c", "Up 3 days (unhealthy)", "homeos-y"), line("d", "Up 3 days", "homeos-z"),
                              line("run", "Up", oneoff="True")]))
    monkeypatch.setattr(subprocess, "run", rec)
    seen = Docker().ps_all()
    assert len(rec.calls) == 1
    assert [(c["Name"], c["Health"]) for c in seen["homeos-x"]] == [("a", "starting"), ("b", "healthy")]
    assert seen["homeos-y"][0]["Health"] == "unhealthy" and seen["homeos-z"][0]["Health"] == ""
    assert set(seen["homeos-x"][0]) == {"ID", "Name", "State", "Image", "Health"}
