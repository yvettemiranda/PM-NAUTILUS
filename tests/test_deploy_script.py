"""deploy/deploy.sh against stub docker/git/curl: order, backups, restore, refusals."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

# The script targets the Linux server (GNU find/sed/chown); BSD tools differ.
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="deploy.sh targets Linux")

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "deploy.sh"
OLD, NEW = "a" * 40, "c" * 40
STALE, RECENT, IN_USE = "b" * 40, "d" * 40, "e" * 40
PASSWORD = 'pa"ss\\word-123456789'

FAKE = r"""
import json, os, sys
from pathlib import Path
STATE = Path(__file__).parent.parent / "state.json"
s = json.load(open(STATE))
tool, args = sys.argv[1], sys.argv[2:]
s["log"].append([tool] + args)
json.dump(s, open(STATE, "w"))
def save():
    json.dump(s, open(STATE, "w"))
if tool == "id":
    print(0); sys.exit(0)
if tool == "docker":
    def image_id(revision):
        return "sha256:" + revision[0] * 64

    cid = ("1" if s["rev"] == "a" * 40 else "2") * 64
    containers = {cid: image_id(s["rev"])}
    if s.get("in_use"):
        containers["3" * 64] = image_id(s["in_use"])
    images = {image_id(rev): rev for rev in s["images"]}
    if args[:1] != ["compose"]:
        if args == ["container", "inspect", "--format", "{{.Image}} {{.Config.Image}}", cid]:
            print(containers[cid], "pm-nautilus:" + s["rev"])
        elif args[:3] == ["image", "inspect", "--format"] and args[3] == "{{.Id}}":
            tag = args[4].removeprefix("pm-nautilus:")
            assert tag in s["images"]
            print(image_id(tag) if tag != s.get("mistag") else "sha256:" + "f" * 64)
        elif args == ["image", "ls", "--no-trunc", "--quiet", "pm-nautilus"]:
            print(*images, sep="\n")
        elif args[:3] == ["image", "inspect", "--format"] and "{{json .RepoTags}}" in args[3]:
            for key in args[4:]:
                rev = images[key]
                # Unused builds postdate both real deployments, even on rollback.
                day = "acbde".index(rev[0]) + 1
                print(json.dumps({"id": key, "tags": ["pm-nautilus:" + rev],
                                  "created": f"2021-01-{day:02d}T00:00:00Z"}))
        elif args == ["container", "ls", "-aq", "--no-trunc"]:
            print(*containers, sep="\n")
        elif args[:4] == ["container", "inspect", "--format", "{{.Image}}"]:
            print(*(containers[c] for c in args[4:]), sep="\n")
        elif args[:3] == ["image", "rm", "--no-prune"] and len(args) == 4:
            assert args[3] not in containers.values()
            s["images"].remove(images[args[3]])
            save()
            print("Deleted:", args[3])
        else:
            raise AssertionError(args)
        sys.exit(0)
    if args[-3:] == ["ps", "-q", "app"]:
        if s["up"]:
            print(cid)
        sys.exit(0)
    if "build" in args:
        rev = os.environ["PM_GIT_REVISION"]
        if rev not in s["images"]:
            s["images"].append(rev)
    if "run" in args:
        sys.exit(1 if s.get("archive_check_fail") else 0)
    if "stop" in args:
        s["up"] = False
        # A graceful SQLite shutdown checkpoints and deletes its WAL files.
        for wal in Path("runtime/server").rglob("*-wal"):
            wal.unlink()
    if "up" in args:
        backups = STATE.parent / "backups"
        s["before_up"] = sorted(p.name for p in backups.iterdir())
        s["complete_before_up"] = sorted(p.parent.name for p in backups.glob("*/.complete"))
        env = dict(l.strip().split("=", 1) for l in open(".env") if "=" in l)
        s["up"], s["rev"] = True, env["PM_GIT_REVISION"]
        n = 1 if s.get("narrow") and s["rev"] == "c" * 40 else len(s["status"])
        if s.get("rollback") and s["rev"] == "a" * 40:
            n = 10
        s["status"] = {str(k): "PAUSED" for k in range(1, n + 1)}
    save(); sys.exit(0)
if tool == "git":
    if "merge-base" in args and s.get("non_main"):
        sys.exit(1)
    if "status" in args:
        print(s.get("dirty", ""), end="")
    if "checkout" in args:
        s["head"] = args[-1]; save()
    if "rev-parse" in args:
        print(s.get("head", "b" * 40))
    if "show" in args and args[-1].endswith(":config/test-account-count"):
        if s.get("narrow") and args[-1].startswith("c" * 40):
            print(1)
        else:
            sys.exit(1)
    if "show" in args and args[-1].endswith(":src/pm_nautilus/test_accounts.py"):
        if s.get("rollback"):
            print("    count = 10")
        else:
            sys.exit(1)
    sys.exit(0)
if "-K" in args:
    s["auth"] = sys.stdin.read(); save()
url = [a for a in args if a.startswith("http")][0]
if url.startswith("https://api.github.com/"):
    assert "/commits/" + s.get("head", "x") not in url  # Queried before checkout.
    if s.get("ci") == "offline":
        sys.exit(6)
    runs = {
        "pass": [("verify (ubuntu-24.04)", "success"), ("verify (ubuntu-24.04-arm)", "success")],
        "fail": [("verify (ubuntu-24.04)", "success"), ("verify (ubuntu-24.04-arm)", "failure")],
        "pending": [("verify (ubuntu-24.04)", None), ("verify (ubuntu-24.04-arm)", "success")],
        "one": [("verify (ubuntu-24.04)", "success")],
    }[s.get("ci", "pass")]
    print(json.dumps({"check_runs": [
        {"name": n, "status": "completed" if c else "in_progress", "conclusion": c}
        for n, c in runs
    ]}))
    sys.exit(0)
if not s["up"]:
    sys.exit(7)
if "-D" in args:
    print("HTTP/1.1 200 OK\r\nx-pm-csrf: tok\r\n\r"); sys.exit(0)
if url.endswith("/api/health"):
    built = any(e[0] == "docker" and "build" in e for e in s["log"])
    if s.get("switch_after_accounts"):
        # Flip once the pre-stop account queries have run (after the build).
        queried = [e for e in s["log"] if e[0] == "curl" and any("account_id=4" in a for a in e)]
        built = len(queried) >= 2
    live = s["live"] or (built and s.get("live_after_build", False))
    wallet = s.get("wallet_after_build") if built and s.get("wallet_after_build") else s["wallet"]
    health = {
        "status": "ok", "revision": s["rev"], "testAccountCount": len(s["status"]),
        "strategyStatus": s["status"]["1"], "accountErrors": {},
        "testExecutionSuspended": False, "modeSwitchInProgress": False,
        "availableTestAccountCount": len(s["status"]), "liveExecutionEnabled": live,
        "liveWalletStatus": wallet,
        "activeExecutionMode": "TEST", "backgroundErrors": {},
        "marketData": {"TEST": {"status": "ok", "readyGroupCount": 5, "groupCount": 5,
                                "readyBookCount": 9, "tokenCount": 9}},
    }
    if "before_up" in s and s["status"]["1"] == "RUNNING":
        health.update(s.get("after_health", {}))
        health["marketData"]["TEST"].update(s.get("after_market", {}))
        if s.pop("recover_next", False):
            del s["after_market"]
            save()
    print(json.dumps(health))
    sys.exit(0)
account = url.split("account_id=")[1]
if "/start" in url:
    assert "x-pm-csrf: tok" in args
    if not s.get("ignore_start"):
        s["status"][account] = "RUNNING"; save()
print(json.dumps({"strategy": {"status": s["status"][account]},
                  "positionCount": s.get("positions", {"1": 26, "3": 46}).get(account, 0),
                  "error": None}))
"""


@pytest.fixture
def server(tmp_path):
    bin_dir, app = tmp_path / "bin", tmp_path / "app"
    bin_dir.mkdir()
    (app / "runtime" / "server").mkdir(parents=True)
    (app / "runtime" / "server" / "state.sqlite").write_bytes(os.urandom(4096))
    # Larger than the ledger: the data directory shrinks a lot when it is stopped.
    (app / "runtime" / "server" / "state.sqlite-wal").write_bytes(os.urandom(1 << 20))
    (app / "compose.yaml").write_text("services: {}\n")
    env = app / ".env"
    env.write_text(
        f"PM_UI_PASSWORD={PASSWORD}\nPM_ALLOWED_HOSTS=localhost\nPM_GIT_REVISION={OLD}\n"
    )
    env.chmod(0o600)
    (bin_dir / "fake.py").write_text(FAKE)
    for tool in ("docker", "git", "curl", "id"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake.py"}" {tool} "$@"\n')
        stub.chmod(0o755)
    state = tmp_path / "state.json"
    status = {"1": "RUNNING", "2": "PAUSED", "3": "RUNNING", "4": "PAUSED"}
    state.write_text(
        json.dumps(
            {
                "up": True,
                "rev": OLD,
                "live": False,
                "wallet": "LOCKED",
                "status": status,
                "images": [OLD],
                "log": [],
            }
        )
    )

    def run(*args, live=False, keep_backups=None, **sim):
        data = json.loads(state.read_text())
        data["live"] = live
        data.update(sim)
        state.write_text(json.dumps(data))
        environ = os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DOCKER_HOST": "unix:///nonexistent",
            "PM_APP_DIR": str(app),
            "PM_BACKUP_ROOT": str(tmp_path / "backups"),
            "PM_HEALTH_TIMEOUT": "6",
            "PM_MARKET_TIMEOUT": "0" if "after_market" in sim else "6",
            "PM_DEPLOY_LOCK": str(tmp_path / "deploy.lock"),
        }
        environ.pop("PM_KEEP_BACKUPS", None)
        if keep_backups is not None:
            environ["PM_KEEP_BACKUPS"] = keep_backups
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], env=environ, capture_output=True, text=True, timeout=60
        )
        return result, json.loads(state.read_text())

    return app, tmp_path / "backups", run


def test_deploy_backs_up_switches_and_restores_only_running_accounts(server):
    app, backups, run = server
    result, state = run(NEW, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert docker_steps(state) == ["build", "stop", "up"]
    assert state["rev"] == NEW and f"PM_GIT_REVISION={NEW}" in (app / ".env").read_text()
    assert oct((app / ".env").stat().st_mode & 0o777) == "0o600"
    assert state["status"] == {"1": "RUNNING", "2": "PAUSED", "3": "RUNNING", "4": "PAUSED"}
    starts = [e for e in state["log"] if e[0] == "curl" and any("/start" in a for a in e)]
    assert sorted(a.split("=")[-1] for e in starts for a in e if "/start" in a) == ["1", "3"]
    # The password only ever reaches curl on stdin, never through argv.
    assert not any("word-1234" in arg for entry in state["log"] for arg in entry)
    assert 'pa\\"ss\\\\word' in state["auth"]
    (backup,) = backups.iterdir()
    assert re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-" + NEW[:7], backup.name)
    assert backup.name in state["complete_before_up"]
    assert (backup / ".complete").is_file() and not (backup / ".complete").is_symlink()
    assert f"PM_GIT_REVISION={OLD}" in (backup / "env.before").read_text()
    assert (backup / "previous-revision").read_text().strip() == OLD
    assert (backup / "runtime-server" / "state.sqlite").read_bytes() == (
        app / "runtime" / "server" / "state.sqlite"
    ).read_bytes()
    assert (backup / "accounts-before").read_text().splitlines()[0] == "1 RUNNING 26"


def test_deploy_refuses_while_live_is_enabled_without_touching_anything(server):
    app, backups, run = server
    result, state = run(NEW, "--yes", live=True)
    assert result.returncode == 1 and "LIVE 已启用" in result.stderr
    assert not any(entry[0] == "docker" for entry in state["log"])
    assert f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text() and not backups.exists()


@pytest.mark.parametrize("args", [(), ("abc",), ("C" * 40,), (NEW, NEW)])
def test_deploy_rejects_missing_or_malformed_targets(server, args):
    _, _, run = server
    result, state = run(*args)
    assert result.returncode == 1
    assert not any(entry[0] in {"docker", "git"} for entry in state["log"])


def test_deploy_refuses_obsolete_backup_override_before_switching(server):
    app, backups, run = server
    result, state = run(NEW, "--yes", keep_backups="5")
    assert result.returncode == 1 and "PM_KEEP_BACKUPS" in result.stderr
    assert not any(e[0] in {"git", "docker"} for e in state["log"])
    assert f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text() and not backups.exists()


def test_deploy_requires_explicit_confirmation(server):
    _, _, run = server
    result, state = run(NEW)  # stdin is empty: no "yes"
    assert result.returncode == 1 and "已取消" in result.stderr
    assert not any(entry[0] == "docker" for entry in state["log"])


def compose_actions(state):
    return [
        entry for entry in state["log"] if entry[:2] == ["docker", "compose"] and "ps" not in entry
    ]


def docker_steps(state):
    return [e[-1] if e[-1] != "-d" else "up" for e in compose_actions(state)]


def test_deploy_shrinks_to_account_one_and_preserves_legacy_ledger(server):
    app, backups, run = server
    legacy = app / "runtime" / "server" / "TEST" / "accounts" / "3" / "state.sqlite"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old account bytes")
    result, state = run(
        NEW,
        "--yes",
        narrow=True,
        positions={"1": 26},
        status={"1": "RUNNING", "2": "PAUSED", "3": "PAUSED", "4": "PAUSED"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    docker = compose_actions(state)
    assert len(docker) == 4 and "run" in docker[2]
    assert "pm_nautilus.test_accounts" in docker[2]
    assert state["status"] == {"1": "RUNNING"}
    (backup,) = backups.iterdir()
    assert (
        (backup / "runtime-server" / "TEST" / "accounts" / "3" / "state.sqlite").read_bytes()
        == legacy.read_bytes()
        == b"old account bytes"
    )
    assert (backup / "accounts-before").read_text().splitlines()[-1] == "4 PAUSED 0"
    assert (backup / "accounts-after").read_text() == "1 RUNNING 26\n"

    result, state = run(OLD, "--yes", narrow=True, rollback=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert state["status"] == {"1": "RUNNING"} | {str(n): "PAUSED" for n in range(2, 11)}
    assert legacy.read_bytes() == b"old account bytes"


@pytest.mark.parametrize(
    "status, positions",
    [
        ({"1": "RUNNING", "2": "PAUSED", "3": "RUNNING", "4": "PAUSED"}, {}),
        ({"1": "RUNNING", "2": "PAUSED", "3": "PAUSED", "4": "PAUSED"}, {"3": 46}),
    ],
)
def test_deploy_refuses_to_retire_account_with_runtime_exposure(server, status, positions):
    _, backups, run = server
    result, state = run(NEW, "--yes", narrow=True, status=status, positions=positions)
    assert result.returncode == 1 and "旧 TEST 3 须暂停且没有持仓" in result.stderr
    assert not docker_steps(state) and not backups.exists()


def test_failed_archive_preflight_restores_previous_image_and_keeps_backup(server):
    app, backups, run = server
    result, state = run(
        NEW,
        "--yes",
        narrow=True,
        positions={},
        status={"1": "RUNNING", "2": "PAUSED", "3": "PAUSED", "4": "PAUSED"},
        archive_check_fail=True,
    )
    assert result.returncode == 1 and "已重新启动旧版" in result.stderr
    assert state["up"] and state["rev"] == OLD
    assert state["status"]["1"] == "RUNNING"
    assert f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()
    assert len(list(backups.glob("*/.complete"))) == 1


@pytest.mark.parametrize(
    "sim,message",
    [
        ({"live_after_build": True}, "LIVE 已启用"),
        ({"wallet_after_build": "READY"}, "LIVE 钱包当前状态为 READY"),
    ],
)
def test_deploy_rechecks_live_and_wallet_after_build_before_stopping(server, sim, message):
    app, backups, run = server
    result, state = run(NEW, "--yes", **sim)
    assert result.returncode == 1 and message in result.stderr
    assert docker_steps(state) == ["build"]  # Never stopped; old version keeps serving.
    assert state["up"] and f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()


@pytest.mark.parametrize("wallet", ["READY", "BLOCKED", "PAUSED", "ERROR", None])
def test_deploy_refuses_unlocked_or_unknown_wallet_up_front(server, wallet):
    _, _, run = server
    result, state = run(NEW, "--yes", wallet=wallet)
    assert result.returncode == 1 and "LIVE 钱包当前状态" in result.stderr
    assert not docker_steps(state)


@pytest.mark.parametrize(
    "sim", [{"non_main": True}, {"ci": "fail"}, {"ci": "pending"}, {"ci": "one"}, {"ci": "offline"}]
)
def test_deploy_refuses_unverified_commit_unless_explicitly_allowed(server, sim):
    app, _, run = server
    result, state = run(NEW, "--yes", **sim)
    assert result.returncode == 1 and "--allow-unverified" in result.stderr
    assert not docker_steps(state) and f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()
    assert not any(e[0] == "git" and "checkout" in e for e in state["log"])
    result, state = run(NEW, "--yes", "--allow-unverified", **sim)
    assert result.returncode == 0, result.stdout + result.stderr
    assert docker_steps(state) == ["build", "stop", "up"]
    assert not any(e[:3] == ["docker", "image", "ls"] for e in state["log"])


def test_deploy_refuses_dirty_checkout_before_building(server):
    app, _, run = server
    result, state = run(NEW, "--yes", dirty=" M src/pm_nautilus/live.py\n?? scratch.py\n")
    assert result.returncode == 1 and "未提交或未跟踪" in result.stderr
    assert not docker_steps(state) and f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()


@pytest.mark.parametrize("sim", [{"live_after_build": True}, {"wallet_after_build": "READY"}])
def test_final_safety_check_runs_after_the_last_account_query(server, sim):
    _, backups, run = server
    result, state = run(NEW, "--yes", switch_after_accounts=True, **sim)
    assert result.returncode == 1, result.stdout
    assert docker_steps(state) == ["build"] and state["up"]
    assert not backups.exists() or not any(backups.iterdir())


def test_deploy_refuses_to_stop_if_previous_image_tag_no_longer_matches_container(server):
    app, backups, run = server
    result, state = run(NEW, "--yes", mistag=OLD)
    assert result.returncode == 1 and "当前容器与版本镜像不一致" in result.stderr
    assert docker_steps(state) == ["build"] and state["up"]
    assert f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()
    assert not backups.exists() or not any(backups.iterdir())


def old_backup(root, name):
    backup = root / name
    (backup / "runtime-server").mkdir(parents=True)
    (backup / "runtime-server/state.sqlite").write_bytes(b"account history")
    (backup / "env.before").write_text(f"PM_GIT_REVISION={STALE}\n")
    (backup / "previous-revision").write_text(STALE + "\n")
    (backup / "accounts-before").write_text("1 RUNNING 26\n")
    (backup / ".complete").touch()
    return backup


def backup_history(root):
    return [old_backup(root, f"2020010{day}T000000Z-abcdef{day}") for day in (1, 2, 3)]


def removed_images(state):
    commands = [e for e in state["log"] if e[:3] == ["docker", "image", "rm"]]
    assert all(len(e) == 5 and e[3] == "--no-prune" for e in commands)
    return [e[-1] for e in commands]


def test_retention_runs_after_backup_restart_and_account_and_market_checks(server):
    _, backups, run = server
    first, second, last = backup_history(backups)
    # Newer incomplete trees do not count. Older unowned paths are never removed.
    partial = old_backup(backups, "20200104T000000Z-abcde04")
    (partial / ".complete").unlink()
    other = old_backup(backups, "20200101T000000Z-unrelated")
    bad_sha = old_backup(backups, "20200101T010000Z-abcde05")
    (bad_sha / "previous-revision").write_text("invalid\n")
    incomplete = []
    for index, missing in enumerate(("accounts-before", "env.before", "runtime-server")):
        item = old_backup(backups, f"20200101T02{index:02d}00Z-abcde1{index}")
        if missing == "runtime-server":
            (item / missing).rename(item / "unrelated-data")
        else:
            (item / missing).unlink()
        incomplete.append(item)
    external = old_backup(backups.parent, "external")
    linked = backups / "20200101T030000Z-abcde07"
    linked.symlink_to(external, target_is_directory=True)
    marker = old_backup(backups, "20200101T040000Z-abcde08")
    (marker / ".complete").unlink()
    (marker / ".complete").symlink_to(external / ".complete")
    before = {p.name for p in backups.iterdir()}

    result, state = run(NEW, "--yes", status={"1": "RUNNING"}, images=[OLD, STALE, RECENT])
    assert result.returncode == 0, result.stdout + result.stderr
    (new,) = set(state["before_up"]) - before
    assert new.endswith("-" + NEW[:7]) and new in state["complete_before_up"]
    assert set(state["before_up"]) == before | {new}
    assert {p.name for p in backups.iterdir()} == (before - {first.name, second.name}) | {new}
    assert (backups / new / "accounts-after").read_text() == "1 RUNNING 26\n"
    assert all(p.is_dir() for p in incomplete)
    for item in (last, partial, other, bad_sha, external, marker):
        assert (item / "runtime-server/state.sqlite").read_bytes() == b"account history"
    assert linked.is_symlink() and (marker / ".complete").is_symlink()

    assert set(state["images"]) == {OLD, NEW}
    assert sorted(removed_images(state)) == ["sha256:" + x * 64 for x in ("b", "d")]
    log = state["log"]
    start = next(i for i, e in enumerate(log) if e[0] == "curl" and "/start?" in e[-1])
    remove = next(i for i, e in enumerate(log) if e[:3] == ["docker", "image", "rm"])
    checks = [e[-1] for e in log[start + 1 : remove] if e[0] == "curl"]
    assert any("/api/dashboard?" in url for url in checks)
    assert any(url.endswith("/api/health") for url in checks)


def test_rollback_keeps_actual_prior_deployment_and_images_referenced_by_containers(server):
    _, backups, run = server
    result, _ = run(NEW, "--yes", status={"1": "RUNNING"})
    assert result.returncode == 0, result.stdout + result.stderr
    result, state = run(
        OLD,
        "--yes",
        images=[OLD, NEW, STALE, RECENT, IN_USE],
        in_use=IN_USE,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert state["rev"] == OLD and state["status"] == {"1": "RUNNING"}
    assert set(state["images"]) == {OLD, NEW, IN_USE}
    assert sorted(removed_images(state)) == ["sha256:" + x * 64 for x in ("b", "d")]
    (rollback,) = backups.glob("*-" + OLD[:7])
    assert (rollback / "previous-revision").read_text().strip() == NEW
    assert len(list(backups.glob("*/.complete"))) == 2


@pytest.mark.parametrize(
    "sim",
    [
        {"after_market": {"status": "recovering", "readyGroupCount": 4}},
        {"after_market": {"status": "recovering"}, "recover_next": True},
        {"after_market": {"readyBookCount": 8}},
        {"after_health": {"status": "attention"}},
        {"after_health": {"backgroundErrors": {"TEST": "market_stopped"}}},
        {"after_health": {"accountErrors": {"TEST": "account_diagnostic_error"}}},
        {"after_health": {"availableTestAccountCount": 0}},
        {"mistag": NEW},
        {"ignore_start": True},
    ],
    ids=[
        "market-timeout",
        "late-recovery",
        "missing-book",
        "health-attention",
        "background-error",
        "account-error",
        "account-offline",
        "wrong-target-image",
        "account-not-restored",
    ],
)
def test_incomplete_recovery_keeps_all_backups_and_images(server, sim):
    _, backups, run = server
    old = backup_history(backups)
    result, state = run(
        NEW,
        "--yes",
        status={"1": "RUNNING"},
        images=[OLD, STALE, RECENT],
        **sim,
    )
    if sim.get("ignore_start"):
        assert result.returncode == 1 and "账户运行状态与停机前不一致" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "跳过自动清理" in result.stdout
    assert state["rev"] == NEW and state["up"]
    assert all((p / ".complete").is_file() for p in old)
    assert len(list(backups.glob("*/.complete"))) == 4
    assert set(state["images"]) == {OLD, NEW, STALE, RECENT}
    assert not removed_images(state)


def test_a_second_concurrent_deploy_is_refused(server, tmp_path):
    app, _, run = server
    holder = subprocess.Popen(["flock", str(tmp_path / "deploy.lock"), "sleep", "30"])
    try:
        for _ in range(50):  # Wait until the holder owns the lock.
            if subprocess.run(["flock", "-n", str(tmp_path / "deploy.lock"), "true"]).returncode:
                break
            __import__("time").sleep(0.1)
        result, state = run(NEW, "--yes")
    finally:
        holder.kill()
        holder.wait()
    assert result.returncode == 1 and "另一个部署正在进行" in result.stderr
    assert not any(entry[0] in {"docker", "git"} for entry in state["log"])
    assert f"PM_GIT_REVISION={OLD}" in (app / ".env").read_text()
