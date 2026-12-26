"""Best-effort, local-only cleanup of the PM-NAUTILUS base build's private cache."""

import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timedelta


SOCKET = "/var/run/docker.sock"
HOST = "unix://" + SOCKET
ID = re.compile(r"[a-z0-9]{25}")
STEPS = (
    "[base  6/12] COPY src ./src",
    "[base  7/12] COPY config/strategy-profile.json ./config/strategy-profile.json",
    "[base  8/12] COPY scripts/apply_preferences.py scripts/compact_metadata.py ./scripts/",
    "[base  9/12] COPY LICENSES ./LICENSES",
    "[base 10/12] COPY NOTICE.md ./NOTICE.md",
    "mount / from exec /bin/sh -c chmod -R a+rX src config scripts LICENSES NOTICE.md"
    " && uv sync --frozen --no-dev && useradd --uid 10001 --create-home pm && mkdir ",
    'mount / from exec /bin/sh -c .venv/bin/python -c "import pm_nautilus.app"',
)
WINDOW = timedelta(seconds=60)


def _time(value):
    # Docker emits RFC3339Nano. Older host Python versions accept only 3/6 places.
    value = re.sub(r"\.(\d{1,9})(?=Z|[+-])", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("missing time zone")
    return stamp


def _unused(row, cutoff):
    if row.get("Shared") is not False or row.get("InUse") is not False:
        return False
    try:
        return _time(row["CreatedAt"]) <= _time(row["LastUsedAt"]) < cutoff
    except (KeyError, ValueError, AttributeError, TypeError):
        return False


def _candidates(rows):
    # There are no parent links in the daemon's inventory. An unrelated regular
    # record interleaved with a build breaks the chain, even if its name differs.
    if not isinstance(rows, list) or len({r["ID"] for r in rows}) != len(rows):
        raise ValueError("ambiguous cache inventory")
    ordered = sorted(
        (r for r in rows if r["Type"] == "regular"), key=lambda r: _time(r["CreatedAt"])
    )
    times = [_time(r["CreatedAt"]) for r in ordered]
    builds, repeats = [], []
    for i, row in enumerate(ordered):
        if row.get("Description") != STEPS[-1]:
            continue
        if i + 1 < len(times) and times[i + 1] == times[i]:
            continue
        start = i + 1 - len(STEPS)
        if i == 0 or times[i] - times[i - 1] > WINDOW:
            # Accept an isolated revision-only rebuild only after the first
            # verified project chain. The import alone can't establish ownership.
            if builds:
                repeats.append([row])
            continue
        if start < 0 or times[i] - times[start] > WINDOW:
            continue
        if any(times[j] == times[j - 1] for j in range(max(1, start), i + 1)):
            continue
        group = ordered[start : i + 1]
        names = [r.get("Description", "") for r in group]
        if names[:5] == list(STEPS[:5]) and names[5].startswith(STEPS[5]):
            builds.append(group)

    # Keep at least two full chains even if recent deployments hit the cache.
    # A layer reused by a retained build protects its entire older chain.
    ids = []
    for groups in (builds, repeats):
        if len(groups) <= 2:
            continue
        cutoff = _time(groups[-2][0]["CreatedAt"])
        for group in groups[:-2]:
            if all(ID.fullmatch(r["ID"]) and _unused(r, cutoff) for r in group):
                ids.extend(r["ID"] for r in group)
    return ids


def _run(*args, env=None):
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=20, env=env
    ).stdout


def _socket():
    info = os.lstat(SOCKET)
    if not stat.S_ISSOCK(info.st_mode):
        raise ValueError("not a local socket")
    return info.st_dev, info.st_ino


def _inventory():
    raw = _run(
        "curl",
        "-q",
        "-fsS",
        "--noproxy",
        "*",
        "--unix-socket",
        SOCKET,
        "http://localhost/system/df?type=build-cache",
    )
    return _candidates(json.loads(raw)["BuildCache"])


def clean_cache():
    """Never turn a cache inspection or cleanup error into a failed deployment."""
    try:
        if (
            os.getenv("DOCKER_HOST", HOST) != HOST
            or os.getenv("DOCKER_CONTEXT", "default") != "default"
            or os.getenv("BUILDX_BUILDER", "default") != "default"
            or os.getenv("BUILDKIT_HOST")
            or _run("docker", "context", "show").strip() != "default"
        ):
            print("警告：Docker 不是默认本机环境，跳过构建缓存清理。", file=sys.stderr)
            return
        identity = _socket()
        ids = _inventory()
        if not ids:
            return
        if ids != _inventory() or identity != _socket():
            raise ValueError("cache inventory changed")
        _run(
            "docker",
            "builder",
            "prune",
            "--force",
            "--filter",
            "id=^(" + "|".join(ids) + ")$",
            env={"PATH": os.environ["PATH"], "DOCKER_HOST": HOST, "BUILDX_BUILDER": "default"},
        )
        print(f"已按精确 ID 请求清理 {len(ids)} 条旧构建缓存。")
    except Exception as exc:
        print(f"警告：未能确认构建缓存清理结果（{type(exc).__name__}）。", file=sys.stderr)
