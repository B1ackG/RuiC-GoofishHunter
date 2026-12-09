"""调度器：每 15 秒看一眼有没有到点的关注，最多同时跑 2 个。

同时负责两条独立循环：
- 会话监听（只读，默认开）：周期抓 IM，识别卖家新回复；需要时生成 AI 建议草稿。
- 自动发送开场白（写操作，默认关）：周期筛选高分商品，用 AI 生成并发送。

两条循环都复用 Pipeline 的互斥守卫，不能和扫描/发送/监听抢浏览器。
"""
from __future__ import annotations

import asyncio
import random
from typing import Optional

from hunter import repo
from hunter.logbus import BUS
from hunter.pipeline import Pipeline


class Scheduler:
    def __init__(self, pipeline: Pipeline, tick_seconds: int = 15, max_parallel: int = 2) -> None:
        self.pipeline = pipeline
        self.tick_seconds = tick_seconds
        self._semaphore = asyncio.Semaphore(max_parallel)
        self._task: Optional[asyncio.Task] = None
        self._monitor_task: Optional[asyncio.Task] = None
        self._auto_send_task: Optional[asyncio.Task] = None
        self._running = False
        self._active: set[int] = set()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="hunter-scheduler")
        self._monitor_task = asyncio.create_task(self._monitor_loop(), name="hunter-monitor")
        self._auto_send_task = asyncio.create_task(self._auto_send_loop(), name="hunter-auto-send")
        BUS.emit("info", "调度器已启动")

    async def stop(self) -> None:
        self._running = False
        tasks = [t for t in (self._task, self._monitor_task, self._auto_send_task) if t]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        BUS.emit("info", "调度器已停止")

    async def _loop(self) -> None:
        while self._running:
            try:
                due = [watch for watch in repo.watches_due() if watch.id not in self._active]
                for watch in due:
                    if watch.id is None:
                        continue
                    if self.pipeline.defer_if_cooling(watch):
                        continue
                    asyncio.create_task(self._run_one(watch.id, watch.name))
                await asyncio.sleep(self.tick_seconds + random.uniform(0, 3))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"调度器异常：{exc}")
                await asyncio.sleep(30)

    async def _monitor_loop(self) -> None:
        """只读监听：默认开，但真正抓取前再读一次开关。"""
        # 启动后缓 30 秒，避免和账号初始化/首轮扫描抢会话
        await asyncio.sleep(30)
        while self._running:
            try:
                settings = repo.settings_all()
                if settings.get("chat_monitor_enabled", "1") != "1":
                    await asyncio.sleep(60)
                    continue
                interval = max(60, self._int(settings.get("chat_monitor_interval_sec"), 300))
                result = await self.pipeline.monitor_replies()
                if not result.get("skipped") and result.get("new"):
                    # AI 建议默认关；用户显式开启后才生成
                    if settings.get("chat_auto_reply_enabled", "0") == "1":
                        await self.pipeline.generate_suggestions()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"会话监听循环异常：{exc}")
            # 在周期末尾等，避免 busy/cooldown 时高频重试
            settings = repo.settings_all()
            interval = max(60, self._int(settings.get("chat_monitor_interval_sec"), 300))
            await asyncio.sleep(interval)

    async def _auto_send_loop(self) -> None:
        """写操作：默认关，开启后每次只发到每日额度为止。"""
        await asyncio.sleep(60)
        while self._running:
            try:
                settings = repo.settings_all()
                if settings.get("chat_auto_send_enabled", "0") != "1":
                    await asyncio.sleep(60)
                    continue
                interval = max(60, self._int(settings.get("chat_auto_send_interval_sec"), 300))
                result = await self.pipeline.auto_send_greetings()
                if result.get("sent"):
                    BUS.emit("ok", f"自动发送开场白完成：成功 {result['sent']} 条",
                             contact=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"自动发送循环异常：{exc}")
            settings = repo.settings_all()
            interval = max(60, self._int(settings.get("chat_auto_send_interval_sec"), 300))
            await asyncio.sleep(interval)

    @staticmethod
    def _int(value: object, default: int) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    async def _run_one(self, watch_id: int, name: str) -> None:
        self._active.add(watch_id)
        try:
            async with self._semaphore:
                await self.pipeline.run_watch(watch_id, trigger="schedule")
        except Exception as exc:  # noqa: BLE001
            BUS.emit("error", f"「{name}」调度执行失败：{exc}")
        finally:
            self._active.discard(watch_id)
