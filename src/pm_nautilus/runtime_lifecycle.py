"""Ownership and ordered teardown of per-account application components."""

import asyncio
from contextlib import ExitStack, suppress
import sqlite3

from fastapi import HTTPException

from .test_account_view import ColdTestView
from .test_construction import close_test_runtime, release_test_runtime


async def _cancel_tasks(tasks):
    pending = [task for task in tasks if task is not None]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class RuntimeLifecycle:
    """Own partially constructed components before any asynchronous work starts."""

    def __init__(self, control, *, new_test_runtime, new_service, on_resolution, new_sampler):
        self.control = control
        self.accounts = control.accounts
        self.new_test_runtime = new_test_runtime
        self.new_service = new_service
        self.on_resolution = on_resolution
        self.new_sampler = new_sampler
        self.hub = None
        self.services = {}
        self.samplers = {}
        self._cold_views = {}
        self._cold_stores = ExitStack()

    def _items(self, primary, by_account, include_failed):
        # Keep the original TEST/LIVE projections for the API. The compatibility
        # manager may also own separate TEST ledgers, each with its own health.
        def visible(number):
            return include_failed or (
                not self.control.state["testSuspended"] and not self.accounts.contexts[number].error
            )

        return tuple(
            (mode, resource) for mode, resource in primary.items() if mode != "TEST" or visible(1)
        ) + tuple(
            (self.accounts.key(number), resource)
            for number, resource in by_account.items()
            if number != 1 and visible(number)
        )

    def runtime_items(self, *, include_failed=False):
        return self._items(self.control.runtimes, self.accounts.runtimes, include_failed)

    def service_items(self, *, include_failed=False):
        return self._items(self.services, self.accounts.services, include_failed)

    def cold_view(self, context):
        number = context.account_id
        if number not in self._cold_views:
            try:
                with ExitStack() as opening:
                    store = opening.enter_context(self.accounts.open_cold(number))
                    reader = ColdTestView(store, number)
                    self._cold_stores.enter_context(opening.pop_all())
                    self._cold_views[number] = reader
            except (OSError, ValueError, sqlite3.Error) as exc:
                context.error = type(exc).__name__
                raise HTTPException(503, "该TEST账户的只读账本无法打开") from None
        return self._cold_views[number]

    def close_cold_views(self):
        self._cold_stores.close()
        self._cold_views.clear()

    async def open_test(self, number):
        try:
            path = self.accounts.runtime_path(number, self.control.selected, self.cold_view)
            if path is not None:
                self.attach("TEST", self.new_test_runtime(path), account_id=number)
        except Exception as error:
            await self.quarantine(self.accounts.contexts[number], error)

    def attach(self, mode, runtime, wallet=None, *, account_id=1):
        """Register owners in construction order so a failed attach is drainable."""
        context = self.accounts.attach_runtime(account_id, runtime) if mode == "TEST" else None
        if context is None or account_id == 1:
            self.control.runtimes[mode] = runtime
        self.control.bind_start_guard(runtime, mode, account_id)
        service = self.new_service(runtime, self.hub, account_id)
        if context is not None:
            context.service = service
            self.accounts.services[account_id] = service
        if context is None or account_id == 1:
            self.services[mode] = service
        service.on_resolution = self.on_resolution(runtime, service, wallet)
        background_enabled = mode != "TEST" or not self.control.state["testSuspended"]
        if self.hub is not None and background_enabled:
            service.loop_task = asyncio.create_task(service.run())
        if not background_enabled:
            getattr(self.hub, "services", set()).discard(service)
        sampler = self.new_sampler(runtime)
        if context is not None:
            context.sampler = sampler
            self.accounts.samplers[account_id] = sampler
        if context is None or account_id == 1:
            self.samplers[mode] = sampler
        if background_enabled:
            sampler.task = asyncio.create_task(sampler.run())

    async def reset_test(self, context):
        self.control.require_test_execution()
        runtime = context.runtime
        if runtime.status != "PAUSED":
            raise ValueError("先暂停该TEST账户再重置")
        context.resetting = True
        try:
            await _cancel_tasks([context.sampler.task])
            await context.service.close()
            runtime.store.reset()
            runtime.close()
            self.attach("TEST", self.new_test_runtime(context.path), account_id=context.account_id)
        except BaseException as exc:
            # Never leave a consumer running on a failed or replaced ledger.
            await self.quarantine(context, exc)
            raise
        finally:
            context.resetting = False

    async def _stop_consumers(self, services, samplers):
        # Remove every consumer before the first await, including concurrent
        # discovery and resolution tasks. A regular PAUSE keeps these running.
        pending = [sampler.task for sampler in samplers if sampler is not None]
        for service in services:
            service.closed = True
            getattr(self.hub, "services", set()).discard(service)
            pending.extend(getattr(service, "tasks", {}).values())
            for name in ("loop_task", "scan_task", "resolution_task"):
                pending.append(getattr(service, name, None))
        await _cancel_tasks(pending)

    async def suspend_test_background(self):
        self.control.state["testSuspended"] = True
        contexts = self.accounts.contexts.values()
        await self._stop_consumers(
            [ctx.service for ctx in contexts if ctx.service is not None],
            [ctx.sampler for ctx in contexts],
        )
        for context in contexts:
            if context.service is not None:
                await context.service.close()
            if context.runtime is not None and not context.error:
                context.runtime.disconnect(tuple(context.runtime.books))

    async def restore_paused_test_background(self):
        # Only called after any private client has drained. Never resume BUY.
        if "LIVE" in self.control.runtimes or self.control.activating:
            raise ValueError("LIVE尚未退出，不能恢复TEST后台")
        self.control.state["testSuspended"] = False
        for number, context in self.accounts.contexts.items():
            if context.error or context.runtime is None:
                continue
            try:
                self.attach("TEST", context.runtime, account_id=number)
            except Exception as error:
                await self.quarantine(context, error)

    async def quarantine(self, context, exc):
        context.error = type(exc).__name__
        runtime = context.runtime
        # A constructor can register with the hub before it returns a service.
        consumers = {
            service
            for service in getattr(self.hub, "services", ())
            if runtime is not None and service.runtime is runtime
        }
        if context.service is not None:
            consumers.add(context.service)
        await self._stop_consumers(consumers, [context.sampler])
        for service in consumers:
            with suppress(Exception):
                await service.close()
        if runtime is not None and not getattr(runtime.store, "_closed", False):
            with suppress(Exception):
                close_test_runtime(runtime)
        elif runtime is not None:
            release_test_runtime(runtime)

    async def _drain_live(self, runtime, service, sampler, failures):
        """Stop public jobs, then private callbacks, and only then close SQLite."""
        if sampler is not None:
            await _cancel_tasks([sampler.task])
        if service is not None:
            try:
                await service.close()
            except Exception as exc:
                failures.append(exc)
        if runtime is not None:
            try:
                await runtime.client.shutdown()
            except Exception as exc:
                failures.append(exc)
            finally:
                runtime.store.close()

    async def discard_failed_live(self, runtime):
        self.control.runtimes.pop("LIVE", None)
        self.control.activating.pop("LIVE", None)
        service = self.services.pop("LIVE", None)
        sampler = self.samplers.pop("LIVE", None)
        failures = []
        await self._drain_live(runtime, service, sampler, failures)
        return not failures

    def _pause_owners(self, failures, paused):
        owners = self.control.activating | dict(self.runtime_items(include_failed=True))
        for runtime in sorted(owners.values(), key=lambda owner: owner.mode != "LIVE"):
            if getattr(runtime.store, "_closed", False) or id(runtime) in paused:
                continue
            try:
                runtime.pause()
                paused.add(id(runtime))
            except Exception as exc:
                failures.append(exc)
        return owners

    async def shutdown(self, *, backtests, retention_task, cold):
        """Caller retains the wallet lock through both stages of shutdown."""
        failures = []
        paused = set()
        # A TEST reader can be long-running. Stop LIVE before awaiting that lock.
        live = self._pause_owners(failures, paused).get("LIVE")
        live_service = self.services.get("LIVE")
        if live is not None and not getattr(live.store, "_closed", False):
            await self._drain_live(live, live_service, self.samplers.get("LIVE"), failures)
        try:
            await backtests.close()
        except Exception as exc:
            failures.append(exc)

        async with self.accounts.quiesce():
            await _cancel_tasks([retention_task])
            await _cancel_tasks(sampler.task for sampler in self.accounts.samplers.values())
            # A RESET that was already in flight may have installed a new owner.
            owners = self._pause_owners(failures, paused)
            for _, service in self.service_items(include_failed=True):
                if service is live_service:
                    continue
                try:
                    await service.close()
                except Exception as exc:
                    failures.append(exc)
            if self.hub is not None:
                try:
                    await self.hub.close()
                except Exception as exc:
                    failures.append(exc)
            for runtime in owners.values():
                if getattr(runtime.store, "_closed", False):
                    continue
                try:
                    if runtime.mode == "LIVE":
                        await runtime.client.shutdown()
                    else:
                        close_test_runtime(runtime)
                except Exception as exc:
                    failures.append(exc)
                finally:
                    if not getattr(runtime.store, "_closed", False):
                        runtime.store.close()
            for store in cold.values():
                store.close()
        if failures:
            kinds = ",".join(sorted({type(error).__name__ for error in failures}))
            raise RuntimeError(f"组件关闭失败 ({kinds})") from None
