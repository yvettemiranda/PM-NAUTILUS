import asyncio
import gzip
import hashlib
import io
import os
import tarfile
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pm_nautilus import capture, capture_archive
from pm_nautilus.capture import CaptureRecorder
from pm_nautilus.capture_replay import inspect_capture, recordings_in
from pm_nautilus.capture_web import archive_day, capture_router


BASE = 1_800_000_000_000


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.005)


async def open_recorder(root, **kwargs):
    writer = CaptureRecorder(root, min_free_bytes=0, min_free_percent=0, **kwargs)
    writer.start()
    await until(lambda: writer.accepting)
    return writer


async def segment(writer, at):
    assert writer.submit({"type": "control", "atMs": at, "status": "RUNNING"})
    return await writer.seal()


async def seed(root, count=1):
    writer = await open_recorder(root)
    try:
        return [await segment(writer, BASE + i) for i in range(count)]
    finally:
        await writer.close()


def test_full_hot_directory_resumes_keeps_chain_and_checksums(tmp_path):
    async def run():
        first, second = await seed(tmp_path, count=2)
        hot = tmp_path / first["id"]
        inode = hot.stat().st_ino
        payload = hot.read_bytes()
        checksum = hashlib.sha256(payload).hexdigest()
        total = first["bytes"] + second["bytes"]
        writer = await open_recorder(tmp_path, max_bytes=total, auto_archive=True)
        try:
            await until(lambda: writer.status()["archiveStatus"] == "ok")
            status = writer.status()
            assert status["archiveEnabled"] and status["archiveLastRunMs"]
            assert status["archiveCount"] == 1 and status["sealedCount"] == 2
            assert status["archiveBytes"] == first["bytes"] == status["remainingBytes"]
            assert status["bytes"] == second["bytes"]
            assert not status["quotaWarning"] and not status["archiveWarning"]
            archived = writer.archive(first["id"])
            assert archived.parent == tmp_path / "archive"
            assert not hot.exists() and archived.stat().st_ino == inode
            assert archived.read_bytes() == payload
            assert archived.with_name(archived.name + ".sha256").read_text().split() == [
                checksum,
                first["id"],
            ]
            assert recordings_in(tmp_path) == [archived, writer.archive(second["id"])]
        finally:
            await writer.close()
        restarted = await open_recorder(tmp_path)
        try:
            assert restarted.archives() == (first, second)
            assert restarted.status()["archiveCount"] == 1
            third = await segment(restarted, BASE + 2)
            assert inspect_capture(restarted.archive(third["id"]))["previous"] == second["id"]
            with pytest.raises(ValueError, match="不符"):
                await restarted.release(first["id"], "0" * 64)
            assert archived.exists()
            await restarted.release(first["id"], checksum)
            assert not archived.exists() and restarted.status()["archiveBytes"] == 0
            assert restarted.status()["bytes"] == second["bytes"] + third["bytes"]
            assert not list((tmp_path / "archive").iterdir())
        finally:
            await restarted.close()

    asyncio.run(run())


def test_offline_preview_has_no_effect_and_cannot_race_writer(tmp_path, monkeypatch):
    async def run():
        first, second = await seed(tmp_path, 2)
        partial = tmp_path / ".capture-00abcdef1234.part"
        partial.write_bytes(b"unsealed")
        preview = await capture_archive.offline(tmp_path)
        assert not preview["apply"] and not (tmp_path / "archive").exists()
        assert preview["sealedCount"] == 2
        monkeypatch.setattr(CaptureRecorder, "_disk_available", lambda self, needed: True)
        result = await capture_archive.offline(tmp_path, apply=True)
        assert result["moved"] == 1
        assert (tmp_path / "archive" / first["id"]).exists()
        assert (tmp_path / second["id"]).exists()
        assert partial.read_bytes() == b"unsealed"
        writer = await open_recorder(tmp_path)
        try:
            with pytest.raises(BlockingIOError):
                await capture_archive.offline(tmp_path, apply=True)
            assert await segment(writer, BASE + 2)
        finally:
            await writer.close()

    asyncio.run(run())


@pytest.mark.parametrize("corruption", ["gzip", "footer", "id"])
def test_corrupt_segment_warns_retains_original_and_blocks_rollover(tmp_path, corruption):
    async def run():
        first, second = await seed(tmp_path, 2)
        hot = tmp_path / first["id"]
        if corruption == "gzip":
            hot.write_bytes(hot.read_bytes()[:-2])
        else:
            raw = gzip.decompress(hot.read_bytes())
            if corruption == "footer":
                raw = b"\n".join(raw.splitlines()[:-1]) + b"\n"
            else:
                raw = raw.replace(first["id"].encode(), second["id"].encode())
            hot.write_bytes(gzip.compress(raw))
        original = hot.read_bytes()
        writer = await open_recorder(
            tmp_path, max_bytes=len(original) + second["bytes"] + 1, auto_archive=True
        )
        try:
            await until(lambda: writer.status()["archiveStatus"] == "error")
            assert writer.status()["archiveWarning"] and writer.status()["quotaWarning"]
            assert hot.read_bytes() == original
            assert (tmp_path / second["id"]).exists()
            assert not (tmp_path / "archive").exists()
            assert writer.accepting
        finally:
            await writer.close()

    asyncio.run(run())


def test_archive_byte_limit_and_disk_reserve_preserve_history(tmp_path, monkeypatch):
    async def run():
        (first,) = await seed(tmp_path)
        writer = await open_recorder(tmp_path)
        try:
            writer.archive_max_bytes = first["bytes"] - 1
            assert not await writer._archive_one()
            assert writer.status()["archiveStatus"] == "full"
            writer.archive_max_bytes = first["bytes"]
            monkeypatch.setattr(writer, "_disk_available", lambda needed: False)
            assert not await writer._archive_one()
            assert writer.status()["archiveStatus"] == "disk_low"
            assert (tmp_path / first["id"]).exists()
            assert not (tmp_path / "archive").exists()

            def forbidden(*args):
                raise AssertionError("status() should be memory-only")

            monkeypatch.setattr(capture.os, "statvfs", forbidden)
            assert writer.status()["archiveWarning"]
        finally:
            await writer.close()

    asyncio.run(run())


def test_verification_does_not_hold_io_lock_or_race_active_exports(tmp_path, monkeypatch):
    entered = threading.Event()
    resume = threading.Event()
    original = capture_archive.verify

    def slow(*args):
        result = original(*args)
        entered.set()
        assert resume.wait(4)
        return result

    monkeypatch.setattr(capture_archive, "verify", slow)

    async def run():
        writer = await open_recorder(tmp_path)
        try:
            first = await segment(writer, BASE)
            pending = asyncio.create_task(writer._archive_one())
            await until(entered.is_set)
            second = await asyncio.wait_for(segment(writer, BASE + 1), timeout=2)
            assert second
            writer.exports = 1
            resume.set()
            assert not await pending
            with pytest.raises(ValueError, match="下载"):
                await writer.release(first["id"], "0" * 64)
            assert (tmp_path / first["id"]).exists()
            writer.exports = 0
            assert await writer._archive_one()
        finally:
            resume.set()
            await writer.close()

    asyncio.run(run())


def test_interrupted_link_retries_without_replacing_existing_history(tmp_path):
    async def run():
        (first,) = await seed(tmp_path)
        cold = tmp_path / "archive"
        cold.mkdir()
        source = tmp_path / first["id"]
        target = cold / first["id"]
        os.link(source, target)
        assert recordings_in(tmp_path) == [source]
        writer = await open_recorder(tmp_path)
        try:
            assert await writer._archive_one()
            assert recordings_in(tmp_path) == [target]
            assert not source.exists()
            assert writer.status()["archiveCount"] == 1
        finally:
            await writer.close()

    asyncio.run(run())


def test_refuse_replaced_or_redirected_segment(tmp_path):
    async def run():
        (first,) = await seed(tmp_path)
        item = capture_archive.catalog(tmp_path)[0]
        verified = capture_archive.verify(tmp_path, item, lambda: False)
        path = tmp_path / first["id"]
        old = tmp_path / "saved"
        path.rename(old)
        path.write_bytes(old.read_bytes())
        with pytest.raises(ValueError, match="变化"):
            capture_archive.publish(tmp_path, item, verified)
        cold = tmp_path / "archive"
        cold.rmdir()
        cold.symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(ValueError, match="符号链接"):
            capture_archive.catalog(tmp_path)
        assert old.read_bytes() == path.read_bytes()

    asyncio.run(run())


def test_daily_download_includes_archived_and_hot_segments(tmp_path):
    first, second = asyncio.run(seed(tmp_path, 2))
    payloads = {row["id"]: (tmp_path / row["id"]).read_bytes() for row in (first, second)}
    writer = CaptureRecorder(tmp_path, min_free_bytes=0, min_free_percent=0)
    app = FastAPI()
    app.include_router(capture_router(writer))
    base = "/api/backtest/capture"

    async def ready():
        writer.start()
        await until(lambda: writer.accepting)
        assert await writer._archive_one()

    with TestClient(app) as client:
        client.portal.call(ready)
        try:
            state = client.get(base).json()
            assert state["archiveCount"] == 1 and state["days"][0]["segments"] == 2
            response = client.get(base + "/days/" + archive_day(first))
            with tarfile.open(fileobj=io.BytesIO(response.content)) as bundle:
                assert {
                    name: bundle.extractfile(name).read() for name in bundle.getnames()
                } == payloads
            for name, payload in payloads.items():
                assert client.get(base + "/archives/" + name).content == payload
            assert writer.exports == 0
            # An unavailable segment must not produce a successful but incomplete tar.
            writer.archive(first["id"]).rename(tmp_path / "temporarily-unavailable")
            assert client.get(base + "/days/" + archive_day(first)).status_code == 409
            assert writer.exports == 0
        finally:
            client.portal.call(writer.close)
