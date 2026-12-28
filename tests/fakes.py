"""FakeDocker : même interface que majordome.docker.Docker, sans Docker."""
from __future__ import annotations

import copy
from pathlib import Path

import yaml

from majordome.docker import DockerError


class FakeDocker:
    def __init__(self):
        self.calls: list[tuple] = []
        self.projects: dict[str, list[dict]] = {}
        self.fail_next: dict[str, DockerError] = {}
        self.networks: set[str] = set()
        self.repo_digests: dict[str, list[str]] = {}
        self.containers: dict[str, dict] = {}      # inspect_container
        self.run_specs: list[dict] = []            # run_container
        self.ephemeral_results: dict[str, str] = {}  # args[0] → stdout ; DockerError possible
        self.name = "fakehost"

    def _call(self, name: str, *args) -> None:
        self.calls.append((name, *args))
        if name in self.fail_next:
            raise self.fail_next.pop(name)

    def calls_of(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]

    @staticmethod
    def _services(files: list[Path]) -> dict:
        services: dict = {}
        for f in files:
            doc = yaml.safe_load(Path(f).read_text()) or {}
            for name, svc in (doc.get("services") or {}).items():
                services.setdefault(name, {}).update(svc or {})
        return services

    def _set_state(self, project: str, state: str) -> None:
        for c in self.projects.get(project, []):
            c["State"] = state

    # ── compose ─────────────────────────────────────────────────────────────
    def compose_up(self, project, files, cwd):
        self._call("compose_up", project)
        self.projects[project] = [
            {"Name": f"{project}-{name}-1", "Service": name, "State": "running", "Health": "",
             "Image": svc.get("image", "")}
            for name, svc in self._services(files).items()
        ]

    def compose_stop(self, project, files, cwd):
        self._call("compose_stop", project)
        self._set_state(project, "exited")

    def compose_down(self, project, files, cwd):
        self._call("compose_down", project)
        self.projects.pop(project, None)

    def compose_restart(self, project, files, cwd):
        self._call("compose_restart", project)
        self._set_state(project, "running")

    def compose_pull(self, project, files, cwd):
        self._call("compose_pull", project)

    def compose_ps(self, project):
        self._call("compose_ps", project)
        return copy.deepcopy(self.projects.get(project, []))

    def ps_all(self):
        self._call("ps_all")
        return copy.deepcopy(self.projects)

    # ── images, réseau, hôte ────────────────────────────────────────────────
    def image_repo_digests(self, image):
        self._call("image_repo_digests", image)
        if image not in self.repo_digests:
            raise DockerError("no such image", f"Error: No such image: {image}")
        return list(self.repo_digests[image])

    def pull_image(self, image):
        self._call("pull_image", image)

    def network_ensure(self, name):
        self._call("network_ensure", name)
        self.networks.add(name)

    def info_name(self):
        self._call("info_name")
        return self.name

    def run_ephemeral(self, image, args, binds=(), network=None, detach=False, name=None):
        self._call("run_ephemeral", image, tuple(args), tuple(binds), network, detach)
        result = self.ephemeral_results.get(args[0], "")
        if isinstance(result, DockerError):
            raise result
        return result

    def inspect_container(self, name):
        self._call("inspect_container", name)
        return copy.deepcopy(self.containers.get(name))

    def remove_container(self, name):
        self._call("remove_container", name)
        self.containers.pop(name, None)

    def run_container(self, spec):
        self._call("run_container", spec["image"])
        self.run_specs.append(copy.deepcopy(spec))
