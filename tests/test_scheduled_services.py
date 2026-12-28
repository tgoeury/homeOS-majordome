"""Réconciliation selon l'horaire, boucle lente, machine membre."""
import dataclasses
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from conftest import settings_for
from majordome import bootstrap, machine, main
from majordome.docker import DockerError
from majordome.machine import Machine
from majordome.reconcile import Reconciler
from majordome.status import StatusBook
from fakes import FakeDocker
from helpers import MACHINE, make_deploy, make_service

DAY = {"days": [1, 2, 3, 4, 5, 6, 7], "start": "08:00", "end": "23:00"}
MEMBER = Machine(role="member", host_label="bureau", public_host="192.168.1.30", mqtt_host="192.168.1.19",
                 portal_url="http://192.168.1.30", main_portal_url="http://192.168.1.19", update_policy="auto")


class Clock:
    def __init__(self, text="2026-12-28T06:59"):            # 07:59 à Paris
        self.set(text)

    def set(self, text):
        self.now = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def deploy(tmp_path):
    return make_deploy(tmp_path)


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def clock():
    return Clock()


def put(d, name, doc):
    (d / name).write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc))


def rec(deploy, docker, clock, book=None):
    return Reconciler(settings_for(deploy), docker, book or StatusBook(), clock=clock)


def names(docker, call):
    return [c[1] for c in docker.calls_of(call)]


def test_schedule_starts_then_stops(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)
    r = rec(deploy, docker, clock)
    r.run_pass()
    st = r.book.services["a"]
    assert names(docker, "compose_up") == [] and st["effective"] == "down" and st["desired"] == "up"
    assert st["next_change"] == "2026-12-28T07:00:00+00:00" and st["reason"] == "schedule"
    assert st["schedule"] == DAY and r.busy is False
    clock.set("2026-12-28T07:00")
    r.run_pass()
    assert names(docker, "compose_up") == ["homeos-a"] and r.busy is True
    clock.set("2026-12-28T22:00")
    r.run_pass()
    assert names(docker, "compose_stop") == ["homeos-a"] and r.busy is False


def test_manual_wins_over_schedule(deploy, docker, clock):
    d = make_service(deploy, "a")
    put(d, ".schedule", DAY)
    put(d, ".manual", {"state": "up", "at": "2026-12-28T06:00:00+00:00", "until": None})
    r = rec(deploy, docker, clock)
    r.run_pass()
    assert names(docker, "compose_up") == ["homeos-a"] and r.book.services["a"]["reason"] == "manual"


def test_container_restarted_by_docker_outside_window_is_stopped(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)
    docker.projects["homeos-a"] = [{"Name": "a", "State": "running", "Image": "x"}]
    rec(deploy, docker, clock).run_pass()
    assert names(docker, "compose_stop") == ["homeos-a"]


@pytest.mark.parametrize("name, text, word", [
    (".schedule", "days: [9]\nstart: '02:00'\nend: '06:00'\n", "horaire"), (".schedule", "[", "horaire"),
    (".schedule", "", "horaire"), (".manual", "state: peut-être\n", "commande manuelle")])
def test_bad_file_is_reported_and_isolated(deploy, docker, clock, name, text, word):
    put(make_service(deploy, "a"), name, text)
    make_service(deploy, "b")
    r = rec(deploy, docker, clock)
    r.run_pass()
    assert word in r.book.services["a"]["validation_errors"][0]
    assert names(docker, "compose_up") == ["homeos-b"]


def test_dependency_off_by_schedule(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)
    make_service(deploy, "b", deps=["a"])
    r = rec(deploy, docker, clock)
    r.run_pass()
    assert r.book.services["b"]["last_error"] == "dépendance a non démarrée"


def test_schedule_ignored_for_socle(deploy, docker, clock):
    put(make_service(deploy, "watchtower"), ".schedule", DAY)
    rec(deploy, docker, clock).run_pass()
    assert names(docker, "compose_up") == ["homeos-watchtower"]


def test_manual_stop_without_schedule(deploy, docker, clock):
    put(make_service(deploy, "a"), ".manual", {"state": "down", "at": "2026-12-28T06:00:00+00:00"})
    docker.projects["homeos-a"] = [{"Name": "a", "State": "running", "Image": "x"}]
    rec(deploy, docker, clock).run_pass()
    assert names(docker, "compose_stop") == ["homeos-a"]


def test_removed_wins(deploy, docker, clock):
    d = make_service(deploy, "a", desired="removed")
    put(d, ".manual", {"state": "up", "at": "2026-12-28T06:00:00+00:00"})
    rec(deploy, docker, clock).run_pass()
    assert not d.exists() and names(docker, "compose_up") == []


def test_unscheduled_service_unchanged(deploy, docker, clock):
    make_service(deploy, "a")
    r = rec(deploy, docker, clock)
    r.run_pass()
    st = r.book.services["a"]
    assert (st["effective"], st["reason"], st["next_change"], st["schedule"]) == ("up", "desired", None, None)
    assert names(docker, "compose_pull") == []


def test_watch_filter_sees_schedule_and_manual(tmp_path):
    f = main.make_watch_filter(tmp_path)
    assert f(None, str(tmp_path / "services/a/.schedule")) and f(None, str(tmp_path / "services/a/.manual"))


# ── image à jour avant un démarrage programmé ───────────────────────────────

def test_pull_before_scheduled_start_once_a_day(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", {**DAY, "end": "09:00"})
    r = rec(deploy, docker, clock)
    clock.set("2026-12-28T07:00")
    r.run_pass()
    calls = [c[0] for c in docker.calls if c[0] in ("compose_pull", "compose_up")]
    assert calls == ["compose_pull", "compose_up"]
    clock.set("2026-12-28T08:00")
    r.run_pass()
    put(deploy / "services/a", ".manual", {"state": "up", "at": "2026-12-28T10:00:00+00:00"})
    clock.set("2026-12-28T10:00")
    r.run_pass()
    assert len(names(docker, "compose_up")) == 2 and len(names(docker, "compose_pull")) == 1


def test_failed_pull_does_not_block_start(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)
    docker.fail_next["compose_pull"] = DockerError("pull", "hors ligne")
    clock.set("2026-12-28T07:00")
    r = rec(deploy, docker, clock)
    r.run_pass()
    st = r.book.services["a"]
    assert st["actual"] == "running" and st["last_error"] is None and st["last_pull"] is None


def test_manual_policy_never_pulls(deploy, docker, clock):
    d = make_service(deploy, "a")
    put(d, ".schedule", DAY)
    put(d, ".policy", "manual\n")
    clock.set("2026-12-28T07:00")
    rec(deploy, docker, clock).run_pass()
    assert names(docker, "compose_pull") == [] and names(docker, "compose_up") == ["homeos-a"]


def test_update_of_a_sleeping_service_does_not_start_it(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    loop.processor.update_service("a")
    assert names(docker, "compose_pull") == ["homeos-a"] and names(docker, "compose_up") == []


# ── boucle lente ─────────────────────────────────────────────────────────────

def make_loop(deploy, docker, clock, monkeypatch=None):
    loop = main.Loop(settings_for(deploy), docker, StatusBook(), clock=clock)
    loop._check_updates = lambda force=False: None
    return loop


def after(clock, **kw):
    return clock.now + timedelta(**kw)


def test_idle_pass_every_15_min(deploy, docker, clock):
    make_service(deploy, "a", desired="down")
    loop = make_loop(deploy, docker, clock)
    assert loop.due(clock.now) is True                      # aucune passe encore
    loop.tick()
    assert loop.due(after(clock, minutes=14)) is False and loop.due(after(clock, minutes=15)) is True
    st = json.loads((deploy / "status.json").read_text())
    assert datetime.fromisoformat(st["next_pass_at"]) == after(clock, minutes=15)


def test_busy_pass_every_minute(deploy, docker, clock):
    make_service(deploy, "a")
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    assert loop.due(after(clock, seconds=59)) is False and loop.due(after(clock, seconds=60)) is True


def test_service_that_fails_to_start_is_retried_every_minute(deploy, docker, clock):
    make_service(deploy, "a")
    docker.fail_next["compose_up"] = DockerError("up", "port déjà pris")
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    assert loop.due(after(clock, seconds=60)) is True


def test_due_at_next_change(deploy, docker, clock):
    put(make_service(deploy, "a"), ".schedule", DAY)        # il est 07:59, début à 08:00
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    assert loop.due(after(clock, seconds=59)) is False and loop.due(after(clock, seconds=60)) is True


def test_wall_clock_jumps(deploy, docker, clock):
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    assert loop.due(after(clock, hours=3)) is True          # sortie de veille
    assert loop.due(after(clock, hours=-1)) is True         # horloge reculée


def test_glance_does_not_call_docker(deploy, docker, clock):
    loop = make_loop(deploy, docker, clock)
    loop.tick()
    docker.calls.clear()
    loop.glance()
    assert docker.calls == [] and loop.settings.alive_file.exists()


# ── machine membre ───────────────────────────────────────────────────────────

def test_member_socle_is_portal_only():
    for policy in ("auto", "manual"):
        assert bootstrap.socle_for(Machine(role="member", update_policy=policy)) == ["portal"]


@pytest.mark.parametrize("missing, name", [("mqtt_host", "HOMEOS_MQTT_HOST"),
                                           ("main_portal_url", "HOMEOS_MAIN_PORTAL")])
def test_member_first_run_requires_main_addresses(tmp_path, docker, missing, name):
    kw = {"mqtt_host": "10.0.0.2", "main_portal_url": "http://10.0.0.2", missing: None}
    s = settings_for(tmp_path, role="member", public_host="10.0.0.3", host_label="bureau", **kw)
    with pytest.raises(SystemExit, match=name):
        bootstrap.first_run(s, docker)
    assert not (tmp_path / "machine.yml").exists()


def test_machine_file_checks(tmp_path):
    machine.save(tmp_path, dataclasses.replace(MEMBER, mqtt_host=None), os.getuid(), os.getgid())
    with pytest.raises(ValueError, match="mqtt_host"):
        machine.load(tmp_path)
    machine.save(tmp_path, dataclasses.replace(MACHINE, timezone="Mars/Base"), os.getuid(), os.getgid())
    with pytest.raises(ValueError, match="timezone"):
        machine.load(tmp_path)


def test_timezone_from_env(tmp_path, docker):
    s = settings_for(tmp_path, public_host="10.0.0.3", host_label="x", timezone="America/Montreal")
    assert bootstrap.first_run(s, docker).timezone == "America/Montreal"


def updates_book(loop, *rows):
    for sid, policy, actual in rows:
        loop.book.set_service(sid, desired="up", effective="up", policy=policy, actual=actual, update_available=True)


def test_member_applies_updates_of_running_auto_services(deploy, docker, clock):
    for sid in ("a", "b", "c", "portal"):
        make_service(deploy, sid)
    loop = make_loop(deploy, docker, clock)
    updates_book(loop, ("portal", "auto", "running"), ("a", "auto", "running"),
                 ("b", "manual", "running"), ("c", "auto", "stopped"))
    loop._apply_auto_updates(MEMBER)
    assert names(docker, "compose_pull") == ["homeos-a", "homeos-portal"]       # le portail en dernier
    assert loop.book.services["a"]["update_available"] is False


def test_main_leaves_updates_to_watchtower(deploy, docker, clock):
    make_service(deploy, "a")
    loop = make_loop(deploy, docker, clock)
    updates_book(loop, ("a", "auto", "running"))
    loop._apply_auto_updates(MACHINE)
    assert names(docker, "compose_pull") == []


def test_failed_update_does_not_stop_the_others(deploy, docker, clock):
    make_service(deploy, "a")
    make_service(deploy, "d")
    loop = make_loop(deploy, docker, clock)
    updates_book(loop, ("a", "auto", "running"), ("d", "auto", "running"))
    docker.fail_next["compose_pull"] = DockerError("pull", "réseau")
    loop._apply_auto_updates(MEMBER)
    assert loop.book.services["d"]["update_available"] is False


def test_member_pulls_before_any_start(deploy, docker, clock):
    d = make_service(deploy, "a", desired="down")
    put(d, ".manual", {"state": "up", "at": clock().isoformat()})
    doc = yaml.safe_load((deploy / "machine.yml").read_text())
    (deploy / "machine.yml").write_text(yaml.safe_dump(
        {**doc, "role": "member", "mqtt_host": "10.0.0.2", "main_portal_url": "http://10.0.0.2"}))
    rec(deploy, docker, clock).run_pass()
    assert "homeos-a" in names(docker, "compose_pull") and "homeos-a" in names(docker, "compose_up")


def test_status_rewritten_after_auto_updates(deploy, docker, clock, monkeypatch):
    make_service(deploy, "a")
    loop = main.Loop(settings_for(deploy), docker, StatusBook(), clock=clock)
    updates_book(loop, ("a", "auto", "running"))
    loop.reconciler.machine = MEMBER
    monkeypatch.setattr(main.updates, "check_all", lambda *a, **k: True)
    monkeypatch.setattr(main.updates, "maybe_self_update", lambda *a: False)
    loop._check_updates(force=True)
    import json
    assert json.loads((deploy / "status.json").read_text())["services"]["a"]["update_available"] is False
