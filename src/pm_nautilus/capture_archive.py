"""Verify and move sealed TEST segments to bounded, local cold storage."""

import argparse
import asyncio
import hashlib
import json
import os
import stat
import time
import zlib
from pathlib import Path
from tempfile import NamedTemporaryFile

from .capture import ARCHIVE_NAME, GIB, MAX_TIME_MS, MIB, Archive, CaptureRecorder

COLD_DIR = "archive"
MAX_COMPRESSED = 64 * MIB
MAX_EXPANDED = 2 * GIB
VERIFY_SECONDS = 90


def _cold_dir(root, create=False):
    cold = root / COLD_DIR
    if create:
        cold.mkdir(mode=0o700, exist_ok=True)
    try:
        info = cold.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_dev != root.stat().st_dev:
        raise ValueError("归档目录必须位于录制目录所在卷且不能是符号链接")
    return cold


def catalog(root):
    """A crash between link and unlink may leave two names for the same segment."""
    result = {}
    for folder in (root, _cold_dir(root)):
        if folder is None:
            continue
        for path in folder.iterdir():
            match = ARCHIVE_NAME.fullmatch(path.name)
            if not match:
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            first, last = int(match["start"]), int(match["end"])
            if not 0 < first <= last <= MAX_TIME_MS:
                continue
            if path.name in result:
                if not path.samefile(root / path.name):
                    raise ValueError("录制和归档文件重名且内容来源不同")
                # It still counts against the hot quota until the move finishes.
                continue
            result[path.name] = Archive(path.name, info.st_size, first, last, folder != root)
    return tuple(sorted(result.values(), key=lambda row: row.id))


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify(root, item, cancelled):
    """Validate gzip CRC, stream structure, time bounds and seal before moving anything."""
    from .capture_replay import _inspect

    path = root / item.id
    if not 0 < item.bytes <= MAX_COMPRESSED:
        raise ValueError("录制分段大小超出归档校验上限")
    deadline = time.monotonic() + VERIFY_SECONDS
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != item.bytes:
            raise ValueError("录制分段属性不符")
        seal = _inspect(
            source,
            max_expanded=MAX_EXPANDED,
            interrupted=lambda: cancelled() or time.monotonic() > deadline,
        )
        if seal.id != item.id:
            raise ValueError("录制封存编号与文件名不符")
        source.seek(0)
        checksum = hashlib.file_digest(source, "sha256").hexdigest()
        return _identity(info), checksum


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _receipt(path, checksum):
    expected = (checksum + "  " + path.name + "\n").encode("ascii")
    receipt = path.with_name(path.name + ".sha256")
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".receipt-") as stream:
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(stream.name, receipt)
    except FileExistsError:
        fd = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or stream.read(len(expected) + 1) != expected:
                raise ValueError("现有归档校验记录冲突")


def publish(root, item, verified):
    """Publish without replacement. The source remains linked until the target is durable."""
    identity, checksum = verified
    source = root / item.id
    cold = _cold_dir(root, create=True)
    _sync_dir(root)
    target = cold / item.id
    if _identity(source.lstat()) != identity:
        raise ValueError("录制分段校验后发生变化")
    if os.path.lexists(target) and _identity(target.lstat()) != identity:
        raise ValueError("目标归档已经存在")
    _receipt(target, checksum)
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        pass
    _sync_dir(cold)
    # Creating a hard link changes ctime but neither the bytes nor mtime.
    if any(_identity(file.lstat())[:4] != identity[:4] for file in (source, target)):
        raise ValueError("归档分段关联失败")
    source.unlink()


def storage_path(root, item):
    if not item.archived:
        return root / item.id
    cold = _cold_dir(root)
    if cold is None:
        raise FileNotFoundError("归档目录不存在")
    return cold / item.id


async def offline(root, *, apply=False, limit=1, reserve=12 * GIB):
    """Only an offline, exclusive writer can change the directory from this CLI."""
    recorder = CaptureRecorder(root, min_free_bytes=max(12 * GIB, reserve))
    try:
        recorder._prepare(offline=True)
        recorder._refresh_view()
        moved = 0
        if apply:
            for _ in range(limit):
                if not await recorder._archive_one():
                    break
                moved += 1
        return {"apply": apply, "moved": moved, **recorder.status()}
    finally:
        recorder._finish()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=os.getenv("PM_TEST_CAPTURE_DIR"))
    parser.add_argument("--apply", action="store_true", help="校验并迁移最早的已封存分段")
    parser.add_argument("--limit", type=int, choices=range(1, 5), default=1)
    args = parser.parse_args(argv)
    if not args.directory:
        parser.error("请指定 --directory 或 PM_TEST_CAPTURE_DIR")
    try:
        result = asyncio.run(
            offline(
                args.directory,
                apply=args.apply,
                limit=args.limit,
                reserve=int(os.getenv("PM_TEST_CAPTURE_RESERVE_GIB", "12")) * GIB,
            )
        )
    except BlockingIOError:
        parser.exit(2, "目录正由录制程序使用。在线归档由录制程序自行执行。\n")
    except (OSError, ValueError, EOFError, zlib.error) as exc:
        parser.exit(2, f"归档中止，保留已有数据。{exc}\n")
    print(json.dumps(result, ensure_ascii=False))
    if result["archiveStatus"] in {"disk_low", "full", "error"}:
        parser.exit(2)


if __name__ == "__main__":
    main()
