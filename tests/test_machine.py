import os

import pytest

from conftest import settings_for
from majordome import fsutil, machine


def test_defaults_main(tmp_path):
    s = settings_for(tmp_path)
    m = machine.defaults(s, "192.168.1.19", "rpi")
    assert (m.role, m.mqtt_host, m.portal_url, m.update_policy) == (
        "main", "192.168.1.19", "http://192.168.1.19", "auto")
    assert m.host_label == "rpi" and m.mqtt_port == 1883 and m.main_portal_url is None


def test_env_overrides_detection(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMEOS_PUBLIC_HOST", "10.0.0.5")
    assert machine.defaults(settings_for(tmp_path), "192.168.1.19", "rpi").public_host == "10.0.0.5"


def test_roundtrip(tmp_path):
    m = machine.defaults(settings_for(tmp_path), "192.168.1.19", "rpi")
    machine.save(tmp_path, m, os.getuid(), os.getgid())
    assert machine.load(tmp_path) == m


def test_load_absent_is_none(tmp_path):
    assert machine.load(tmp_path) is None


def test_load_rejects_bad_role(tmp_path):
    (tmp_path / "machine.yml").write_text("version: 1\nrole: chef\n")
    with pytest.raises(ValueError):
        machine.load(tmp_path)


def test_read_yaml_rejects_non_mapping(tmp_path):
    (tmp_path / "x.yml").write_text("- a\n- b\n")
    with pytest.raises(ValueError):
        fsutil.read_yaml(tmp_path / "x.yml")


def test_read_yaml_invalid_raises_valueerror(tmp_path):
    (tmp_path / "x.yml").write_text("a: [1, 2\n")
    with pytest.raises(ValueError):
        fsutil.read_yaml(tmp_path / "x.yml")


def test_read_yaml_absent_is_none(tmp_path):
    assert fsutil.read_yaml(tmp_path / "absent.yml") is None


def test_write_atomic_leaves_no_tmp(tmp_path):
    fsutil.write_atomic(tmp_path / "a.json", "{}", os.getuid(), os.getgid())
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]
    assert (tmp_path / "a.json").read_text() == "{}"
