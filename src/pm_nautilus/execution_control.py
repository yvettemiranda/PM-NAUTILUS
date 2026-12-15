"""Application ownership of START, PAUSE and exclusive TEST/LIVE mode changes."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from weakref import ref

from fastapi import HTTPException


async def finish_before_cancel(operation, *, cleanup_cancelled_result=None):
    """Keep lifecycle ownership until work finishes, including repeated cancellation."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Shielding alone leaves the caller's lock as soon as it is cancelled.
        # A to_thread worker cannot be stopped by cancelling its task.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            error = task.exception()
            if error is None and cleanup_cancelled_result is not None:
                cleanup_cancelled_result(task.result())
        raise


@dataclass(frozen=True)
class StartRequest:
    """Capture before queueing. A subsequent PAUSE or RESET supersedes START."""

    runtime: object
    generation: str
    epoch: int

    @classmethod
    def capture(cls, runtime):
        return cls(runtime, runtime.store.generation, runtime._start_epoch)

    def require_current(self, runtime):
        if (
            runtime is not self.runtime
            or runtime.store._closed
            or runtime.store.generation != self.generation
            or runtime._start_epoch != self.epoch
        ):
            raise ValueError("启动排队期间状态已更改，请重新点击 START")


class ExecutionControl:
    """One app's execution gate. Holds no wallet credentials or private clients of its own."""

    def __init__(self, mode_store, accounts, *, selected, legacy_live_enabled):
        self.mode_store = mode_store
        self.accounts = accounts
        self.selected = selected
        self.legacy_live_enabled = legacy_live_enabled
        self.shutting_down = False
        self.runtimes = {}
        self.activating = {}
        self.state = {
            "testSuspended": True,
            "transitioning": False,
            "cleanupUnconfirmed": False,
            "persistenceUnconfirmed": False,
        }
        self.read_intent()

    def read_intent(self):
        # Validate at app construction, then re-read under the process lock
        # before opening an account. Another instance may have changed mode.
        mode = self.mode_store.read()
        self.state["testSuspended"] = self.legacy_live_enabled or mode == "LIVE"

    def persist(self, mode):
        try:
            self.mode_store.save(mode)
        except Exception:
            self.state["persistenceUnconfirmed"] = True
            raise
        if mode == "TEST":
            self.state["persistenceUnconfirmed"] = False

    def active_mode(self):
        if "LIVE" in self.runtimes:
            return "LIVE"
        return "STOPPED" if self.state["testSuspended"] else "TEST"

    def test_restore_allowed(self):
        return (
            not self.shutting_down
            and not self.legacy_live_enabled
            and not self.state["transitioning"]
            and not self.state["cleanupUnconfirmed"]
            and not self.activating
            and "LIVE" not in self.runtimes
        )

    def can_restore_test_background(self):
        return self.state["testSuspended"] and self.test_restore_allowed()

    def require_test_execution(self):
        if self.state["testSuspended"] or self.state["transitioning"] or "LIVE" in self.runtimes:
            raise ValueError("LIVE启用或切换期间TEST后台已停止；不能同时运行TEST和LIVE")

    def read_only(self, number):
        return self.selected is not None and number != self.selected

    def require_selected(self, number):
        if self.read_only(number):
            raise HTTPException(409, f"单账户模式仅允许操作 TEST {self.selected}；此账户只读")

    def require_tests_paused(self):
        running = [
            str(number)
            for number, context in self.accounts.contexts.items()
            if not context.error
            and context.runtime is not None
            and context.runtime.status != "PAUSED"
        ]
        if running:
            raise ValueError("启用LIVE前请先暂停TEST账户 " + "、".join(running))

    @asynccontextmanager
    async def switching(self):
        """Called under the wallet lock. Block new STARTs before waiting on readers."""
        if self.shutting_down:
            raise HTTPException(503, "服务正在关闭")
        if self.state["transitioning"]:
            raise ValueError("运行模式正在切换，请完成后再明确恢复TEST")
        self.state["transitioning"] = True
        try:
            async with self.accounts.quiesce():
                if self.shutting_down:
                    raise HTTPException(503, "服务正在关闭")
                self.require_tests_paused()
                yield
        finally:
            self.state["transitioning"] = False

    def test_context(self, account_id, *, allow_cold=False):
        context = self.accounts.contexts[self.accounts.account_id(account_id)]
        if self.shutting_down:
            raise HTTPException(503, "服务正在关闭")
        if context.error:
            raise HTTPException(503, "该TEST账户需重新启动程序后恢复")
        if context.resetting:
            raise HTTPException(503, "该TEST账户正在重置，请稍后重试")
        if allow_cold and context.cold:
            return context
        if context.runtime is None or getattr(context.runtime.store, "_closed", False):
            raise HTTPException(503, "该TEST账户暂不可用")
        return context

    async def test_operation(self, account_id, operation, *, read_only=False):
        # The lock survives RESET. Resolve the runtime again after acquisition.
        context = self.accounts.contexts[self.accounts.account_id(account_id)]
        async with context.lock:
            if not read_only:
                self.require_selected(context.account_id)
            self.test_context(context.account_id, allow_cold=read_only)
            return await finish_before_cancel(operation(context))

    def bind_start_guard(self, runtime, mode, account_id):
        # Runtime invokes the same policy before and after async validation.
        # A reattachment replaces one callback without wrapping runtime methods.
        runtime.application_start_guard = partial(self._check_start, ref(runtime), mode, account_id)

    def _check_start(self, owner, mode, account_id):
        if self.shutting_down:
            raise ValueError("服务正在关闭，不能启动交易")
        if mode == "TEST":
            self.require_test_execution()
            self.require_selected(account_id)
            current = self.test_context(account_id).runtime
        else:
            current = self.runtimes.get("LIVE")
        if current is None or current is not owner() or current.store._closed:
            raise ValueError("启动排队期间状态已更改，请重新点击 START")

    async def start_test(self, number, render):
        self.require_test_execution()
        self.require_selected(number)
        request = StartRequest.capture(self.test_context(number).runtime)

        async def start(context):
            self.require_test_execution()
            request.require_current(context.runtime)
            await context.service.start_async()
            # Render inside the account lock so a queued RESET cannot intervene.
            return render()

        return await self.test_operation(number, start)

    async def start_live(self, services, wallet_lock, refresh_readiness):
        if "LIVE" not in self.runtimes:
            raise ValueError("LIVE 钱包尚未启用；请先完成网页钱包检查")
        request = StartRequest.capture(self.runtimes["LIVE"])

        def check():
            if self.shutting_down:
                raise HTTPException(503, "服务正在关闭")
            request.require_current(self.runtimes.get("LIVE"))

        check()
        if refresh_readiness is None:  # Legacy environment-managed wallet.
            await services["LIVE"].start_async()
            return
        async with wallet_lock:
            check()
            readiness = await refresh_readiness()
            check()
            if not readiness["ready"]:
                raise ValueError("实盘账户检查未通过，不能开始交易")
            await services["LIVE"].start_async()

    def pause(self, mode, number):
        # Never queue PAUSE behind a validation reader. Its epoch change
        # invalidates both a queued request and an in-flight validation.
        if mode == "TEST":
            self.require_selected(number)
            context = self.test_context(number)
            if not self.state["testSuspended"]:
                context.runtime.pause()
        elif mode in self.runtimes:
            self.runtimes[mode].pause()
