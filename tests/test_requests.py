import json
import sqlite3
import uuid

import pytest

from conftest import settings_for
from majordome import backup
from majordome.requests import RequestProcessor
from majordome.status import StatusBook
from fakes import FakeDocker
from helpers import make_deploy, make_service


@pytest.fixture
def deploy(tmp_path):
    return make_deploy(tmp_path)


@pytest.fixture
def docker():
    return FakeDocker()


def submit(deploy, service, action, args=None, name=None, req_id=None):
    req_id = req_id or str(uuid.uuid4())
    body = {"id": req_id, "service": service, "action": action,
            "created_at": "2026-12-18T21:00:00+01:00", "args": args or {}}
    (deploy / "requests" / (name or f"20261218-210000-{req_id}.json")).write_text(json.dumps(body))
    return req_id


def processor(deploy, docker, book=None, **kw):
    book = book or StatusBook()
    return RequestProcessor(settings_for(deploy), docker, book, **kw), book


def make_db(path, rows=3, wal=False):
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (v INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    return conn


def test_backup_consistent_copy_with_wal(tmp_path):
    src = tmp_path / "src.db"
    writer = make_db(src, rows=5, wal=True)          # connexion d'écriture laissée ouverte
    writer.execute("INSERT INTO t VALUES (99)")
    writer.commit()
    assert (tmp_path / "src.db-wal").exists()        # les lignes validées sont encore dans le WAL
    dst = tmp_path / "out" / "copy.db"
    backup.sqlite_copy(src, dst)
    conn = sqlite3.connect(dst)
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 6
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    writer.close()


def test_backup_service_copies_sqlite_json_and_dirs(tmp_path):
    svc = tmp_path / "svc"
    (svc / "data" / "models").mkdir(parents=True)
    make_db(svc / "data" / "a.db").close()
    (svc / "data" / "state.json").write_text('{"a": 1}')
    (svc / "data" / "models" / "m.onnx").write_bytes(b"\x00\x01")
    out = tmp_path / "out"
    files = backup.backup_service(svc, ["data/a.db", "data/state.json", "data/models"], out)
    assert sorted(p.name for p in files) == ["a.db", "models", "state.json"]
    assert (out / "state.json").read_text() == '{"a": 1}'
    assert (out / "models" / "m.onnx").read_bytes() == b"\x00\x01"


def test_backup_rejects_escape(tmp_path):
    svc = tmp_path / "services" / "esc"
    (svc / "data").mkdir(parents=True)
    other = tmp_path / "services" / "other" / "data"
    other.mkdir(parents=True)
    make_db(other / "x.db").close()
    make_db(svc / "data" / "esc.db").close()
    out = tmp_path / "out"
    for bad in (["data/esc.db", "../other/data/x.db"], ["/etc/passwd"]):
        with pytest.raises(ValueError):
            backup.backup_service(svc, bad, out)
        assert not out.exists() or list(out.iterdir()) == []


def test_backup_rejects_corrupt_sqlite(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\xff" * 2000)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        backup.sqlite_copy(bad, tmp_path / "copy.db")


def test_backup_request(deploy, docker):
    svc = make_service(deploy, "esc")
    make_db(svc / "data" / "esc.db").close()
    rid = submit(deploy, "esc", "backup", {"databases": ["data/esc.db"]})
    p, book = processor(deploy, docker)
    p.process_all()
    rec = book.requests[rid]
    assert rec["state"] == "done"
    (rel,) = rec["result"]["files"]
    assert rel.startswith("backups/esc-") and rel.endswith("/esc.db")
    assert (deploy / rel).exists()
    assert oct((deploy / rel).stat().st_mode & 0o777) == "0o600"
    assert oct((deploy / rel).parent.stat().st_mode & 0o777) == "0o700"


def test_backup_request_escape_is_error(deploy, docker):
    make_service(deploy, "esc")
    rid = submit(deploy, "esc", "backup", {"databases": ["../other/data/x.db"]})
    p, book = processor(deploy, docker)
    p.process_all()
    assert book.requests[rid]["state"] == "error"
    assert list((deploy / "backups").iterdir()) == []


def test_restart_request(deploy, docker):
    make_service(deploy, "esc")
    rid = submit(deploy, "esc", "restart")
    p, book = processor(deploy, docker)
    p.process_all()
    assert [c[1] for c in docker.calls_of("compose_restart")] == ["homeos-esc"]
    assert book.requests[rid]["state"] == "done"
    assert book.services["esc"]["last_action"]["action"] == "restart"


def test_update_request(deploy, docker):
    make_service(deploy, "esc")
    book = StatusBook()
    book.set_service("esc", update_available=True)
    rid = submit(deploy, "esc", "update")
    p, _ = processor(deploy, docker, book)
    p.process_all()
    assert [c[0] for c in docker.calls if c[0].startswith("compose_")] == ["compose_pull", "compose_up"]
    assert book.requests[rid]["state"] == "done"
    assert book.services["esc"]["update_available"] is False


def test_update_request_refuses_invalid_compose(deploy, docker):
    make_service(deploy, "esc", image="nginx:latest")
    rid = submit(deploy, "esc", "update")
    p, book = processor(deploy, docker)
    p.process_all()
    assert book.requests[rid]["state"] == "error"
    assert docker.calls_of("compose_up") == []


def test_unknown_service_is_error(deploy, docker):
    rid = submit(deploy, "absent", "restart")
    p, book = processor(deploy, docker)
    p.process_all()
    assert book.requests[rid]["state"] == "error"


def test_unknown_action_recorded_as_error(deploy, docker):
    make_service(deploy, "esc")
    rid = submit(deploy, "esc", "rm-rf")
    p, book = processor(deploy, docker)
    p.process_all()
    assert book.requests[rid]["state"] == "error"
    assert list((deploy / "requests").iterdir()) == []


def test_unreadable_request_is_error(deploy, docker):
    (deploy / "requests" / "20261218-210000-abc.json").write_text("{pas du json")
    p, book = processor(deploy, docker)
    p.process_all()
    assert book.requests["20261218-210000-abc"]["state"] == "error"
    assert list((deploy / "requests").iterdir()) == []


def test_request_file_removed_after_processing(deploy, docker):
    make_service(deploy, "esc")
    submit(deploy, "esc", "restart")
    (deploy / "requests" / ".tmp-en-cours.json").write_text("{}")   # écriture du portail en cours
    p, _ = processor(deploy, docker)
    p.process_all()
    assert [f.name for f in (deploy / "requests").iterdir()] == [".tmp-en-cours.json"]


def test_requests_processed_in_name_order(deploy, docker):
    make_service(deploy, "a")
    make_service(deploy, "b")
    submit(deploy, "b", "restart", name="20261218-210001-x.json")
    submit(deploy, "a", "restart", name="20261218-210000-y.json")
    p, _ = processor(deploy, docker)
    p.process_all()
    assert [c[1] for c in docker.calls_of("compose_restart")] == ["homeos-a", "homeos-b"]


def test_requests_history_capped_at_50(deploy, docker):
    make_service(deploy, "esc")
    ids = [submit(deploy, "esc", "restart", name=f"20261218-21{i:04d}-r.json") for i in range(55)]
    p, book = processor(deploy, docker)
    p.process_all()
    assert len(book.requests) == 50
    assert list(book.requests) == ids[5:]


def test_check_updates_and_self_update_dispatch(deploy, docker):
    seen = []
    p, book = processor(deploy, docker,
                        check_updates=lambda: seen.append("check"),
                        self_update=lambda: seen.append("self"))
    a = submit(deploy, "majordome", "check-updates")
    b = submit(deploy, "majordome", "self-update")
    p.process_all()
    assert sorted(seen) == ["check", "self"]
    assert book.requests[a]["state"] == book.requests[b]["state"] == "done"
