"""App-local execution guards and ownership. All LIVE work uses local fakes."""

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_nautilus.app import create_app
from pm_nautilus.execution_mode import ExecutionModeStore
from test_live_wallet_api import _payload, _settings
from test_wallet_cancellation import configure, endpoint, request


def test_lifespan_checks_mode_again_under_process_lock(tmp_path, monkeypatch):
    configure(monkeypatch)
    app = create_app(tmp_path, public_data=False)
    # The previous owner switches mode after construction but before we hold the lock.
    ExecutionModeStore(tmp_path).save("LIVE")
    with TestClient(app) as client:
        assert "LIVE" not in app.state.runtimes
        assert client.get("/api/health").json()["activeExecutionMode"] == "STOPPED"
        assert app.state.test_samplers[1].task is None
        assert client.portal.call(lambda: app.state.test_runtimes[1].status) == "PAUSED"


def test_cancelled_enable_retains_mode_until_preflight_worker_stops(tmp_path, monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr("pm_nautilus.live_web_setup.build_live_settings", _settings)
    monkeypatch.setattr(
        "pm_nautilus.live.live_factory",
        lambda *_: pytest.fail("cancelled preflight reached activation"),
    )
    release = Event()

    async def run():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def preflight():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

        monkeypatch.setattr(
            "pm_nautilus.redemption.PolygonWallet",
            lambda _: SimpleNamespace(preflight=preflight),
        )
        app = create_app(tmp_path, public_data=False)
        async with app.router.lifespan_context(app):
            await endpoint(app, "/api/live/wallet/import")(request(_payload()))
            enable = endpoint(app, "/api/live/wallet/enable")
            task = asyncio.create_task(enable(request({"confirmation": "ENABLE LIVE"})))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                for _ in range(30):
                    await asyncio.sleep(0)
                assert not task.done()
                assert app.state.execution_state["transitioning"]
                assert app.state.execution_state["testSuspended"]
                assert ExecutionModeStore(tmp_path).read() == "LIVE"
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
            assert not app.state.execution_state["transitioning"]
            assert not app.state.execution_state["testSuspended"]
            assert ExecutionModeStore(tmp_path).read() == "TEST"
            assert app.state.runtimes["TEST"].status == "PAUSED"

    asyncio.run(run())


def test_direct_start_guard_survives_restore_and_rejects_retired_runtime(tmp_path, monkeypatch):
    configure(monkeypatch)
    ExecutionModeStore(tmp_path).save("LIVE")
    app = create_app(tmp_path, public_data=False)
    with TestClient(app) as client:
        owner = app.state.test_runtimes[1]
        readiness = type(owner)._check_start_readiness
        assert owner._check_start_readiness.__func__ is readiness
        for start in (owner.start, owner.start_async):
            with pytest.raises(ValueError, match="TEST后台已停止"):
                client.portal.call(start)
        headers = {"x-pm-csrf": client.get("/api/dashboard").headers["x-pm-csrf"]}
        restored = client.post(
            "/api/TEST/restore-background",
            headers=headers,
            json={"confirmation": "RESTORE TEST"},
        )
        assert restored.status_code == 200
        assert app.state.test_runtimes[1] is owner
        assert owner._check_start_readiness.__func__ is readiness
        client.portal.call(owner.start)
        assert client.post("/api/TEST/pause", headers=headers).status_code == 200
        reset = client.post(
            "/api/TEST/reset",
            headers=headers,
            json={"confirmation": "RESET TEST", "finalConfirmation": "RESET TEST AGAIN"},
        )
        assert reset.status_code == 200
        assert owner is not app.state.test_runtimes[1]
        with pytest.raises(ValueError, match="状态已更改"):
            client.portal.call(owner.start)
        assert client.portal.call(lambda: app.state.test_runtimes[1].status) == "PAUSED"


def test_cancelled_mode_change_releases_only_acquired_account_locks(tmp_path):
    from pm_nautilus.execution_control import ExecutionControl
    from pm_nautilus.test_accounts import TestAccounts

    accounts = TestAccounts(tmp_path)
    control = ExecutionControl(
        ExecutionModeStore(tmp_path), accounts, selected=None, legacy_live_enabled=False
    )

    async def switch():
        async with control.switching():
            pytest.fail("transition crossed an active reader")

    async def run():
        async with accounts.contexts[2].lock:
            task = asyncio.create_task(switch())
            await asyncio.sleep(0)
            assert control.state["transitioning"]
            assert accounts.contexts[1].lock.locked()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not control.state["transitioning"]
            assert not accounts.contexts[1].lock.locked()
            assert accounts.contexts[2].lock.locked()
            assert control.active_mode() == "TEST"
            control.require_test_execution()

    asyncio.run(run())


def test_primary_checks_archives_without_constructing_legacy_owners(tmp_path, monkeypatch):
    from pm_nautilus.test_accounts import TestAccounts

    configure(monkeypatch)
    archive = tmp_path / "TEST" / "accounts" / "10" / "state.sqlite"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"invalid archive")
    monkeypatch.setattr(TestAccounts, "__init__", lambda *_: pytest.fail("legacy owner created"))
    with pytest.raises(ValueError, match="旧 TEST 10"):
        with TestClient(create_app(tmp_path, public_data=False)):
            pytest.fail("invalid archive allowed startup")
    assert archive.read_bytes() == b"invalid archive"
    assert not (tmp_path / "TEST" / "state.sqlite").exists()
