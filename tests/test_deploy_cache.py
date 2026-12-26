"""Deployment cache tests never access Docker or a real socket."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest

script = Path(__file__).resolve().parents[1] / "scripts" / "deploy_cache.py"
spec = spec_from_file_location("deploy_cache", script)
cache = module_from_spec(spec)
spec.loader.exec_module(cache)


def build(n):
    start = datetime(2026, 12, 26, 3, tzinfo=timezone.utc) + timedelta(minutes=n * 10)
    rows = []
    for i, delay in enumerate((0, 0.05, 0.1, 0.15, 0.2, 3, 16)):
        when = start + timedelta(seconds=delay)
        rows.append(
            dict(
                ID=f"{n:024d}{i}",
                Type="regular",
                Description=cache.STEPS[i] + ("-p /data && chown pm:pm /data" if i == 5 else ""),
                InUse=False,
                Shared=False,
                CreatedAt=when.isoformat().replace("+00:00", "123Z" if when.microsecond else "Z"),
                LastUsedAt=(start + timedelta(seconds=20)).isoformat(),
            )
        )
    return rows


def test_exact_chain_and_repeated_imports_keep_recent_generations():
    first, second, third = map(build, range(3))
    repeated = [build(n)[-1] for n in range(3, 6)]
    rows = first + second + third + repeated
    assert set(cache._candidates(rows[::-1])) == {r["ID"] for r in first + repeated[:1]}
    assert cache._candidates(second + third + repeated[:2]) == []
    assert cache._candidates(repeated) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"Type": "source.local"},
        {"InUse": True},
        {"InUse": 0},
        {"Shared": True},
        {"Shared": None},
        {"LastUsedAt": None},
        {"LastUsedAt": "2026-12-26T04:00:00Z"},
        {"LastUsedAt": "2026-12-26T03:10:00"},
        {"ID": ".*"},
        {"Description": "[base  7/12] COPY config/other.json ./config/other.json"},
    ],
)
def test_one_unsafe_member_protects_whole_build(changes):
    first = build(0)
    first[1].update(changes)
    assert not cache._candidates(first + build(1) + build(2))


def test_ambiguous_or_mixed_steps_are_not_project_builds():
    first = build(0)
    recent = build(1) + build(2)
    stray = first[1] | {"ID": "z" * 25, "Description": "foreign"}
    assert not cache._candidates(first + [stray] + recent)
    assert not cache._candidates(first[:-1] + [build(3)[-1]] + recent)
    assert not cache._candidates(first[:-1] + recent)
    first[-1]["Description"] += " && unrelated"
    assert not cache._candidates(first + recent)


def test_colliding_clock_precision_cannot_prove_copy_order():
    first = build(0)
    first[0]["CreatedAt"] = "2026-12-26T03:00:00.000000001Z"
    first[1]["CreatedAt"] = "2026-12-26T03:00:00.000000002Z"
    assert not cache._candidates(first + build(1) + build(2))


def test_missing_socket_or_regular_file_not_accepted(tmp_path, monkeypatch):
    path = tmp_path / "docker.sock"
    monkeypatch.setattr(cache, "SOCKET", str(path))
    with pytest.raises(FileNotFoundError):
        cache._socket()
    path.touch()
    with pytest.raises(ValueError):
        cache._socket()


@pytest.fixture
def daemon(monkeypatch):
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "BUILDX_BUILDER", "BUILDKIT_HOST"):
        monkeypatch.delenv(name, raising=False)
    state = SimpleNamespace(
        rows=build(0) + build(1) + build(2), calls=[], context="default", snapshots=0
    )
    monkeypatch.setattr(cache, "_socket", lambda: (1, 2))

    def run(*args, env=None):
        state.calls.append((args, env))
        if args == ("docker", "context", "show"):
            return state.context
        if args[0] == "curl":
            state.snapshots += 1
            if state.snapshots == 2 and getattr(state, "race", False):
                state.rows[0]["InUse"] = True
            return json.dumps({"BuildCache": state.rows})
        if getattr(state, "timeout", False):
            raise subprocess.TimeoutExpired(args, 20)
        return ""

    monkeypatch.setattr(cache, "_run", run)
    return state


def test_pinned_daemon_and_anchored_filter_only(daemon):
    cache.clean_cache()
    assert len(daemon.calls) == 4 and daemon.snapshots == 2
    assert daemon.calls[1][0][-3:] == (
        "--unix-socket",
        "/var/run/docker.sock",
        "http://localhost/system/df?type=build-cache",
    )
    args, env = daemon.calls[-1]
    assert env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert env["BUILDX_BUILDER"] == "default"
    pattern = "id=^(" + "|".join(row["ID"] for row in build(0)) + ")$"
    assert args == ("docker", "builder", "prune", "--force", "--filter", pattern)


@pytest.mark.parametrize(
    "key", ["DOCKER_HOST", "DOCKER_CONTEXT", "BUILDX_BUILDER", "BUILDKIT_HOST"]
)
def test_refuse_nonstandard_daemon(daemon, monkeypatch, key):
    monkeypatch.setenv(key, "remote")
    cache.clean_cache()
    assert not daemon.calls


def test_changed_inventory_missing_data_and_other_context_do_not_prune(daemon, capsys):
    daemon.context = "remote"
    cache.clean_cache()
    assert not daemon.snapshots
    daemon.context = "default"
    daemon.race = True
    cache.clean_cache()
    daemon.rows.append(daemon.rows[0])
    cache.clean_cache()
    daemon.rows = []
    cache.clean_cache()
    assert all("prune" not in args for args, _ in daemon.calls)
    assert "警告" in capsys.readouterr().err


def test_cleanup_timeout_never_retries_unfiltered(daemon, capsys):
    daemon.timeout = True
    cache.clean_cache()
    assert [args[4] for args, _ in daemon.calls if "prune" in args] == ["--filter"]
    assert "警告" in capsys.readouterr().err


def test_socket_replaced_during_inspection(daemon, monkeypatch, capsys):
    sockets = iter([(1, 2), (1, 3)])
    monkeypatch.setattr(cache, "_socket", lambda: next(sockets))
    cache.clean_cache()
    assert not any("prune" in args for args, _ in daemon.calls)
    assert "警告" in capsys.readouterr().err
