"""Web 服务：本地单用户，只绑 127.0.0.1。"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hunter import __version__, httpclient, repo
from hunter.config import PATHS, PROJECT_ROOT, RUNTIME
from hunter.db import init_db
from hunter.goofish.api import GoofishAPI
from hunter.goofish.query import SearchQuery
from hunter.goofish.session import BrowserHub
from hunter.logbus import BUS
from hunter.login import check_login, interactive_login
from hunter.messaging import generate_greeting
from hunter.models import Watch, now_iso
from hunter.notify import send as notify_send
from hunter.pipeline import Pipeline
from hunter.scheduler import Scheduler
from hunter.scoring import llm
from hunter.scoring.market import build_market
from hunter.scoring.rules import attribute_tokens, attributes_hit, search_text
from hunter.web import control
from hunter.web.access import AccessControl, LOCAL

HUB = BrowserHub()
PIPELINE = Pipeline(HUB)
SCHEDULER = Scheduler(PIPELINE)
LOGIN_TASKS: dict[str, asyncio.Task] = {}


def port_is_open(host: str, port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


async def start_scheduler_when_listening(*, timeout: float | None = None) -> None:
    """等 HTTP 真正开始听端口，再启动扫描。pytest 下不等，避免 TestClient 卡住。"""
    wait = 0.0 if "pytest" in sys.modules and timeout is None else (
        8.0 if timeout is None else timeout
    )
    if wait > 0:
        host = RUNTIME.host or "127.0.0.1"
        port = int(RUNTIME.port)
        deadline = time.monotonic() + wait
        opened = False
        while time.monotonic() < deadline:
            if await asyncio.to_thread(port_is_open, host, port):
                opened = True
                break
            await asyncio.sleep(0.05)
        if not opened:
            BUS.emit("warn", f"网页端口 {port} 还没监听，调度器先启动；页面打不开请重启服务")
    await SCHEDULER.start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if RUNTIME.host.lower() not in LOCAL and len(os.getenv("HUNTER_WEB_PASSWORD", "")) < 16:
        raise RuntimeError("远程监听需要至少 16 位 HUNTER_WEB_PASSWORD")
    init_db()
    PATHS.ensure()
    # 提前把共享 SSLContext 建好，避免第一次 AI 复核/下载图片时在事件循环里同步加载证书卡住网页
    await asyncio.to_thread(httpclient.shared_ssl_context)
    interrupted = repo.runs_mark_interrupted()
    # 上次退出时的风控冷却落过库：只恢复还没过期的，过期了不加时
    repo.restore_runtime_cooldowns(HUB.start_cooldown)
    BUS.emit("info", f"闲鱼猎手启动，数据目录 {PATHS.data}")
    if interrupted:
        BUS.emit("warn", f"上次退出时还有 {interrupted} 轮扫描没跑完，已标成中断")
    # uvicorn 0.54 先跑 lifespan 再 bind。调度器若在 yield 前启动，Windows 上
    # Playwright 会和 create_server 抢 Proactor，结果进程活着、3000 却拒绝连接。
    boot = asyncio.create_task(start_scheduler_when_listening(), name="hunter-http-ready")
    yield
    boot.cancel()
    try:
        await boot
    except asyncio.CancelledError:
        pass
    await SCHEDULER.stop()
    await HUB.close()


app = FastAPI(title="闲鱼猎手", version=__version__, lifespan=lifespan)
app.add_middleware(AccessControl)
PRIVATE_URLS = ("wecom_url", "webhook_url", "bark_url", "ntfy_url")


def check_account_name(name: str) -> None:
    if (not name or len(name) > 80 or name.strip(". ") != name
            or not all(c.isalnum() or c in "-_. " for c in name)
            or Path(name).is_reserved()):
        raise HTTPException(400, "账号名称无效")


# --------------------------------------------------------------------------- 入参
class WatchIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    # 商品属性：可以为空；搜索用 name + keyword，本地只判定 keyword
    keyword: str = Field(default="", max_length=120)
    sort: str = "newest"
    pages: int = Field(default=2, ge=1, le=10)
    personal_only: bool = True
    free_shipping: bool = True
    min_price: Optional[float] = None
    max_price: Optional[float] = None
    min_score: int = Field(default=60, ge=0, le=100)
    interval_sec: int = Field(default=300, ge=60, le=86400)
    use_llm: bool = True
    notify: bool = True
    note: str = ""
    ai_criteria: str = Field(default="", max_length=4000)


class WatchPatch(BaseModel):
    name: Optional[str] = None
    keyword: Optional[str] = None
    sort: Optional[str] = None
    pages: Optional[int] = Field(default=None, ge=1, le=10)
    personal_only: Optional[bool] = None
    free_shipping: Optional[bool] = None
    min_price: Optional[float] = None
    max_price: Optional[float] = None
    min_score: Optional[int] = Field(default=None, ge=0, le=100)
    interval_sec: Optional[int] = Field(default=None, ge=60, le=86400)
    enabled: Optional[bool] = None
    use_llm: Optional[bool] = None
    notify: Optional[bool] = None
    note: Optional[str] = None
    ai_criteria: Optional[str] = Field(default=None, max_length=4000)


class FeedbackIn(BaseModel):
    feedback: str = Field(pattern="^(good|bad|deal|)$")
    note: str = ""


class ItemStatusIn(BaseModel):
    sold: bool = True
    reason: str = ""


class ContactIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    request_id: str = Field(default="", max_length=64)
    watch_id: Optional[int] = None


class ChatSuggestIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=80)


class ChatReplyIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=2000)
    suggestion_id: Optional[int] = None
    request_id: str = Field(default="", max_length=64)
    watch_id: Optional[int] = None


class ChatReadIn(BaseModel):
    item_id: str = Field(default="", max_length=80)


class ReviewIn(BaseModel):
    item_ids: list[str] = Field(default_factory=list, max_length=200)
    limit: int = Field(default=8, ge=1, le=12)


class FollowupIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    watch_id: Optional[int] = None


class SettingsIn(BaseModel):
    values: dict[str, Any]


class CriteriaIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    keyword: str = Field(default="", max_length=120)
    note: str = ""


# --------------------------------------------------------------------------- 基础
@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "version": __version__,
        "time": now_iso(),
        "pid": os.getpid(),
        "restarting": control.is_restarting(),
        "data_dir": str(PATHS.data),
        "headless": RUNTIME.headless,
        "browser": RUNTIME.browser_channel,
        "contact": repo.settings_get("contact_enabled", "0") == "1",
        "chat_monitor": repo.settings_get("chat_monitor_enabled", "1") == "1",
        "chat_unseen": repo.chat_unseen_count(),
        "prompt_version": llm.PROMPT_VERSION,
    }


@app.post("/api/system/restart")
async def restart_service(request: Request):
    """关掉当前进程并拉起新的 serve，用来加载刚改过的 Python 代码。"""
    port = (request.scope.get("server") or (None, None))[1] or RUNTIME.port
    if control.mark_restarting():
        BUS.emit("warn", "正在重启服务，大约两秒后回来")
        asyncio.create_task(control.perform_restart(port=int(port)))
    return {"ok": True, "restarting": True}


@app.get("/api/overview")
def overview():
    stats = repo.overview_stats()
    stats["trend"] = repo.price_trend(days=14)
    stats["top"] = repo.items_list(min_score=0, limit=6, order="score")
    return stats


# --------------------------------------------------------------------------- 关注
@app.get("/api/watches")
def list_watches():
    watches = []
    recent = repo.runs_list(50)
    for watch in repo.watch_list():
        data = watch.__dict__.copy()
        data["item_count"] = repo.items_count(watch.id, include_gone=False)
        runs = [run for run in recent if run["watch_id"] == watch.id]
        data["last_run"] = runs[0] if runs else None
        watches.append(data)
    return watches


@app.post("/api/watches/generate-criteria")
async def generate_watch_criteria(payload: CriteriaIn):
    settings = repo.settings_all()
    if not llm.enabled(settings):
        raise HTTPException(400, "AI 未启用：先在设置里填好 API Key 并打开 AI 开关")
    try:
        text = await llm.generate_criteria(
            name=payload.name, keyword=payload.keyword, note=payload.note, settings=settings,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"生成分析标准失败：{exc}") from exc
    if not (text or "").strip():
        raise HTTPException(502, "模型没有返回分析标准")
    return {"criteria": text.strip()}


@app.post("/api/watches", status_code=201)
async def create_watch(payload: WatchIn):
    watch = Watch(**payload.model_dump())
    created = repo.watch_create(watch)
    BUS.emit("info", f"新建关注「{created.name}」：{created.keyword}")
    return created.__dict__


@app.patch("/api/watches/{watch_id}")
async def patch_watch(watch_id: int, payload: WatchPatch):
    before = repo.watch_get(watch_id)
    if before is None:
        raise HTTPException(404, "关注不存在")
    # exclude_unset：没传的字段不动。False / 0 / "" / None 都要写库，
    # 否则关掉开关、清空价格会看起来像「改了没保存」。
    fields = payload.model_dump(exclude_unset=True)
    repo.watch_update(watch_id, fields)
    watch = repo.watch_get(watch_id)
    body = watch.__dict__ if watch else {}
    if watch and (before.keyword or "").strip() != (watch.keyword or "").strip():
        # 关键词变了：把旧商品里不再命中新属性的条目从本关注移除。
        # 清理失败不能回滚已经保存的关键词，只提示并保留旧数据。
        try:
            pruned = repo.watch_items_prune_unmatched(watch_id, watch.keyword)
        except Exception as exc:  # noqa: BLE001
            pruned = {
                "removed": 0, "removed_links": 0,
                "deleted_items": 0, "kept_shared": 0,
            }
            BUS.emit("warn", f"关键词已保存，但清理旧商品失败：{exc}", watch=watch.name)
        body["pruned"] = pruned
        if pruned["removed"]:
            BUS.emit(
                "info",
                f"商品属性已变，已从「{watch.name}」移除 "
                f"{pruned['removed']} 条不再匹配的旧商品",
                items_changed=True,
            )
    return body


@app.delete("/api/watches/{watch_id}", status_code=204)
async def delete_watch(watch_id: int):
    watch = repo.watch_get(watch_id)
    if watch is None:
        raise HTTPException(404, "关注不存在")
    if PIPELINE.is_running() or PIPELINE.is_sweeping():
        raise HTTPException(409, "正在扫描或复核，等这一轮结束再删除关注")
    result = repo.watch_delete(watch_id)
    detail = f"：{result['deleted_items']} 件独占商品已从商品库删除"
    if result["kept_shared"]:
        detail += f"，{result['kept_shared']} 件共享商品只移除本关注记录"
    BUS.emit("warn", f"已删除关注「{watch.name}」{detail}", items_changed=True)
    return Response(status_code=204)


@app.get("/api/watches/{watch_id}/items/summary")
def watch_items_summary(watch_id: int):
    if repo.watch_get(watch_id) is None:
        raise HTTPException(404, "关注不存在")
    return repo.watch_items_summary(watch_id)


@app.delete("/api/watches/{watch_id}/items")
async def clear_watch_items(watch_id: int):
    """清空一个关注下保存的商品；共享商品只移除本关注的关联。"""
    watch = repo.watch_get(watch_id)
    if watch is None:
        raise HTTPException(404, "关注不存在")
    if PIPELINE.is_running() or PIPELINE.is_sweeping():
        raise HTTPException(409, "正在扫描或复核，等这一轮结束再清空")
    result = repo.watch_items_delete(watch_id)
    BUS.emit(
        "warn",
        f"已清空「{watch.name}」{result['deleted_items']} 件独占商品"
        f"（{result['kept_shared']} 件仍属于其他关注，只移除本关注记录）",
        items_changed=True,
    )
    return result


@app.post("/api/watches/{watch_id}/run")
async def run_watch(watch_id: int):
    if repo.watch_get(watch_id) is None:
        raise HTTPException(404, "关注不存在")
    asyncio.create_task(PIPELINE.run_watch(watch_id, trigger="manual"))
    return {"started": True}


# --------------------------------------------------------------------------- 商品
@app.get("/api/items")
def list_items(
    watch_id: Optional[int] = None,
    min_score: int = 0,
    search: str = "",
    limit: int = Query(default=40, le=200),
    offset: int = 0,
    order: str = "score",
    feedback: str = "",
    include_gone: bool = False,
    ai: str = "",
):
    # 「已成交」的商品会被收起，筛它的时候必须把它们放出来，否则永远是空列表
    if feedback == "deal":
        include_gone = True
    items = repo.items_list(
        watch_id=watch_id, min_score=min_score, search=search,
        limit=limit, offset=offset, order=order, feedback=feedback,
        include_gone=include_gone, ai=ai,
    )
    total = repo.items_count(
        watch_id, min_score=min_score, search=search, feedback=feedback,
        include_gone=include_gone, ai=ai,
    )
    hidden = 0
    if not include_gone:
        # 让界面能说清「有几条已售/下架被收起来了」，而不是无声消失
        hidden = repo.items_count(
            watch_id, min_score=min_score, search=search, feedback=feedback,
            include_gone=True, ai=ai,
        ) - total
    return {"items": items, "total": total, "hidden": max(0, hidden)}


@app.post("/api/items/review")
async def review_items(payload: ReviewIn):
    """手动批量 AI 复核：只处理没结论/结论过期的，一批最多 12 条。"""
    result = await PIPELINE.adjudicate_batch(payload.item_ids, limit=payload.limit)
    if result.get("error"):
        raise HTTPException(400, result["error"])
    return result


@app.post("/api/items/recheck")
async def recheck_items(limit: Optional[int] = Query(default=None, ge=1, le=200)):
    """手动复核在售状态：单批与每日都有额度，避免连着点把账号打进风控。"""
    settings = repo.settings_all()
    batch_cap = max(1, int(settings.get("recheck_batch_limit") or 15))
    daily = max(0, int(settings.get("recheck_daily_budget") or 60))
    used = repo.recheck_used_today()
    remaining = max(0, daily - used)
    if remaining <= 0:
        raise HTTPException(429, f"今天的在售复核额度已用完（{daily} 条），明天再试")
    if PIPELINE.is_running():
        raise HTTPException(409, "有一轮扫描正在跑，等它结束再复核，避免同时打网关")
    if PIPELINE.is_sweeping():
        raise HTTPException(409, "上一次复核还没结束，稍等")
    cool_left = PIPELINE.cooldown_left()
    if cool_left > 0:
        raise HTTPException(429, f"风控冷却中，还需约 {int(cool_left // 60) + 1} 分钟")
    batch = min(limit or batch_cap, batch_cap, remaining)
    asyncio.create_task(PIPELINE.recheck_status(limit=batch))
    return {"started": True, "queued": batch, "remaining": remaining - batch}


@app.get("/api/items/{item_id}")
def get_item(item_id: str, watch_id: Optional[int] = None):
    item = repo.item_get(item_id)
    if item is None:
        raise HTTPException(404, "商品不存在")
    scores = []
    with repo.db() as conn:  # 这个商品在所有关注下的评分
        rows = conn.execute("SELECT * FROM scores WHERE item_id = ? ORDER BY score DESC", (item_id,)).fetchall()
    for row in rows:
        entry = dict(row)
        for key in ("breakdown_json", "flags_json", "reasons_json"):
            try:
                entry[key] = json.loads(entry[key] or "null")
            except json.JSONDecodeError:
                entry[key] = None
        if entry.get("llm_json"):
            try:
                entry["llm"] = json.loads(entry["llm_json"])
            except json.JSONDecodeError:
                entry["llm"] = None
        entry["llm_stale"] = bool(entry.get("llm_stale"))
        scores.append(entry)
    seller = repo.seller_get(item.get("seller_id") or "")
    selected = None
    if watch_id is not None:
        selected = next((row for row in scores if row.get("watch_id") == watch_id), None)
    elif scores:
        selected = scores[0]
    market = None
    competitors: list[dict] = []
    followups: list[dict] = []
    if selected:
        market = {
            "count": selected.get("market_count"),
            "median": selected.get("market_median"),
            "p25": selected.get("market_p25"),
            "p75": selected.get("market_p75"),
            "min": selected.get("market_min"),
            "max": selected.get("market_max"),
            "basis": selected.get("market_basis") or "",
        }
        competitors = repo.market_competitors(
            int(selected["watch_id"]),
            spec_key=selected.get("spec_key") or item.get("spec_key") or "",
            exclude_item_id=item_id,
            limit=6,
        )
        followups = repo.followups_for_item(item_id, int(selected["watch_id"]))
    return {
        "item": item,
        "scores": scores,
        "selected_score": selected,
        "snapshots": repo.snapshot_series(item_id),
        "seller": seller,
        "messages": repo.messages_for_item(item_id, limit=5),
        "chat": repo.chat_messages_for_item(item_id, limit=60),
        "market": market,
        "price_track": repo.price_track(item_id),
        "competitors": competitors,
        "followups": followups,
        "prompt_version": llm.PROMPT_VERSION,
    }


@app.post("/api/items/{item_id}/feedback")
async def item_feedback(item_id: str, payload: FeedbackIn):
    if repo.item_get(item_id) is None:
        raise HTTPException(404, "商品不存在")
    repo.item_set_feedback(item_id, payload.feedback, payload.note)
    return {"ok": True}


@app.post("/api/items/{item_id}/status")
async def item_status(item_id: str, payload: ItemStatusIn):
    """人工标记已售 / 恢复在售：平台状态没及时更新时，给用户一个直接手段。"""
    item = repo.item_get(item_id)
    if item is None:
        raise HTTPException(404, "商品不存在")
    if payload.sold:
        repo.item_mark_sold(item_id, payload.reason or "已售出", source="manual")
    else:
        repo.item_mark_active(item_id)
        # 恢复在售 = 之前那句「已成交」也不再成立，顺手清掉，避免列表里带着成交标签乱跑
        if item.get("feedback") == "deal":
            repo.item_set_feedback(item_id, "", item.get("feedback_note") or "")
    return {"ok": True, "sold": payload.sold}


@app.post("/api/items/{item_id}/adjudicate")
async def item_adjudicate(item_id: str, watch_id: Optional[int] = None):
    """手动让 AI 复核这一条（纯手动模式的主入口）。"""
    result = await PIPELINE.adjudicate_item(item_id, watch_id)
    if result.get("error"):
        raise HTTPException(400, result["error"])
    return result


@app.post("/api/items/{item_id}/followup")
async def item_followup(item_id: str, payload: FollowupIn):
    """把卖家回复交给 AI，结合历史与实拍图重新判断；只读分析，不发消息。"""
    result = await PIPELINE.adjudicate_followup(item_id, payload.text, payload.watch_id)
    if result.get("error"):
        raise HTTPException(400, result["error"])
    return result


CONTACT_STATUS = {
    "disabled": 403,
    "invalid": 400,
    "blocked": 409,
    "busy": 409,
    "item_missing": 404,
    "no_seller": 400,
    "empty": 400,
    "too_long": 400,
    "login": 401,
    "risk": 429,
    "no_input": 502,
    "click_failed": 502,
    "timeout": 504,
}


@app.post("/api/items/{item_id}/contact")
async def item_contact(item_id: str, payload: ContactIn):
    """给卖家发一句话（写操作）：一次点击只发一次，失败不自动重试。"""
    result = await PIPELINE.send_message(
        item_id, payload.text, request_id=payload.request_id, watch_id=payload.watch_id
    )
    if result.get("ok"):
        return result
    if result.get("code") == "unconfirmed":
        # 可能已经发出去了：200 + ok:false，让用户去闲鱼确认，别重试
        return result
    raise HTTPException(
        CONTACT_STATUS.get(result.get("code") or "timeout", 502),
        result.get("error") or "发送失败",
    )


# --------------------------------------------------------------------------- 会话（监听 + AI 建议）
@app.get("/api/chat/conversations")
def chat_conversations(limit: int = Query(default=50, ge=1, le=200)):
    rows = repo.chat_conversations(limit=limit)
    return {
        "items": rows,
        "unseen": repo.chat_unseen_count(),
        "monitor_enabled": repo.settings_get("chat_monitor_enabled", "1") == "1",
        "auto_suggest": repo.settings_get("chat_auto_reply_enabled", "1") == "1",
        "contact_enabled": repo.settings_get("contact_enabled", "0") == "1",
        "auto_send_enabled": repo.settings_get("chat_auto_send_enabled", "0") == "1",
    }


@app.get("/api/chat/messages")
def chat_messages(item_id: str = Query(min_length=1), limit: int = Query(default=60, ge=1, le=200)):
    item = repo.item_get(item_id)
    if item is None:
        raise HTTPException(404, "商品不存在")
    return {
        "item": item,
        "messages": repo.chat_messages_for_item(item_id, limit=limit),
        "audit": repo.messages_for_item(item_id, limit=10),
    }


@app.post("/api/chat/mark-read")
async def chat_mark_read(payload: ChatReadIn):
    repo.chat_mark_read(payload.item_id)
    return {"ok": True, "unseen": repo.chat_unseen_count()}


@app.post("/api/chat/suggest")
async def chat_suggest(payload: ChatSuggestIn):
    """给某个会话生成一条 AI 回复建议草稿（只读，不发送）。"""
    item = repo.item_get(payload.item_id)
    if item is None:
        raise HTTPException(404, "商品不存在")
    # 复用批量生成逻辑，但只针对这个 item：临时把 pending 过滤交给循环
    # 这里直接实现单条，避免为了一个 item 把全库 pending 都处理一遍
    from hunter.messaging import generate_reply_suggestion
    settings = repo.settings_all()
    history = repo.chat_messages_for_item(payload.item_id, limit=40)
    conversation = PIPELINE.conversation_context(payload.item_id, limit=40)
    text = await generate_reply_suggestion(item=item, conversation=conversation, settings=settings)
    if not text:
        raise HTTPException(502, "AI 没生成建议：检查 AI 是否已启用/Key 是否配置")
    # 挂到最近一条未处理的卖家消息上；没有就直接挂 0
    target = next((m for m in history if m.get("direction") == "seller"
                   and m.get("role") == "observed"), None)
    sid = repo.chat_message_add(
        item_id=payload.item_id, seller_id=str(item.get("seller_id") or ""),
        seller_nick=str(item.get("seller_nick") or ""), account="",
        direction="me", role="suggestion", text=text, state="draft",
        reply_to=target["id"] if target else None, model=settings.get("llm_model", ""),
    )
    if target:
        repo.chat_mark_state(target["id"], "handled")
    return {"ok": True, "suggestion_id": sid, "text": text}


@app.post("/api/chat/reply")
async def chat_reply(payload: ChatReplyIn):
    """把用户采纳/编辑后的建议真正发给卖家（写操作，仍受 contact_enabled 控制）。"""
    if payload.suggestion_id:
        repo.chat_suggestion_mark(payload.suggestion_id, "accepted")
    result = await PIPELINE.send_message(
        payload.item_id, payload.text, request_id=payload.request_id, watch_id=payload.watch_id
    )
    if result.get("ok"):
        # 成功发送后，把该 item 的新消息标为已读
        repo.chat_mark_read(payload.item_id)
        return result
    if result.get("code") == "unconfirmed":
        return result
    raise HTTPException(
        CONTACT_STATUS.get(result.get("code") or "timeout", 502),
        result.get("error") or "发送失败",
    )


@app.post("/api/chat/monitor/run")
async def chat_monitor_run():
    return await PIPELINE.monitor_replies()


@app.post("/api/chat/auto-send/preview")
async def chat_auto_send_preview(limit: int = Query(default=5, ge=1, le=20)):
    """预览会向哪些商品发开场白，并生成话术；绝不发送。"""
    settings = repo.settings_all()
    min_score = PIPELINE._positive_int(settings.get("chat_auto_send_min_score"), 85)
    candidates = repo.auto_send_candidates(min_score, limit)
    out = []
    for row in candidates:
        text = await generate_greeting(item=row, score=row, settings=settings)
        out.append({**row, "greeting": text})
    return {"items": out, "count": len(out)}


@app.post("/api/chat/auto-send/run")
async def chat_auto_send_run():
    return await PIPELINE.auto_send_greetings()


# --------------------------------------------------------------------------- 卖家 / 运行
@app.get("/api/sellers/{seller_id}")
async def get_seller(seller_id: str):
    seller = repo.seller_get(seller_id)
    if not seller:
        raise HTTPException(404, "卖家缓存中没有这条记录")
    return seller


@app.get("/api/runs")
def list_runs(limit: int = 30):
    return repo.runs_list(limit)


# --------------------------------------------------------------------------- 账号
@app.get("/api/accounts")
async def list_accounts():
    accounts = repo.accounts_list()
    return [
        {
            **account,
            "logged_in": account.get("status") == "ok",
            "has_state": (PATHS.states / f"{account['name']}.json").exists(),
            "risk_strikes": int(account.get("risk_strikes") or 0),
            "cooldown_remaining": repo.account_cooldown_remaining(account["name"]),
        }
        for account in accounts
    ]


@app.post("/api/accounts/{name}/login")
async def start_login(name: str):
    check_account_name(name)
    repo.account_ensure(name)
    old = LOGIN_TASKS.get(name)
    if old and not old.done():
        # 用户关掉窗口后再点一次：取消上一轮空等，重新弹出
        old.cancel()
        try:
            await old
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass

    async def runner():
        # 扫码会重建上下文；等正在跑的那轮扫描结束再换，避免页面被互相关掉
        try:
            async with HUB.session_lock(name):
                result = await interactive_login(HUB, name)
        except asyncio.CancelledError:
            BUS.emit("info", f"已取消上一轮登录等待（{name}）", account=name)
            raise
        account = repo.account_get_by_name(name)
        if account:
            repo.account_set_status(account["id"], "ok" if result.get("ok") else "expired",
                                    result.get("error"))
        return result

    LOGIN_TASKS[name] = asyncio.create_task(runner())
    return {"started": True}


@app.get("/api/accounts/{name}/status")
async def login_status(name: str):
    check_account_name(name)
    task = LOGIN_TASKS.get(name)
    if task and not task.done():
        return {"pending": True, "detail": "等待扫码"}
    state = await check_login(HUB, name)
    return {"pending": False, **state}


@app.post("/api/accounts/{name}/import")
async def import_login(name: str, payload: dict):
    check_account_name(name)
    path = payload.get("path") or ""
    if not Path(path).expanduser().exists():
        raise HTTPException(400, "登录态文件不存在")
    repo.account_ensure(name)
    count = await HUB.import_state(name, str(Path(path).expanduser()))
    awaited = await check_login(HUB, name)
    account = repo.account_get_by_name(name)
    if account:
        repo.account_set_status(account["id"], "ok" if awaited.get("logged_in") else "expired")
    return {"imported": count, **awaited}


# --------------------------------------------------------------------------- 预览 / 设置
@app.post("/api/preview")
async def preview(payload: WatchIn):
    """不落库的试抓：让用户在保存关注前先看看能抓到什么。"""
    accounts = repo.accounts_list()
    account = accounts[0]["name"] if accounts else "default"
    repo.account_ensure(account)
    api = GoofishAPI(HUB, account)
    query = SearchQuery(
        keyword=search_text(payload.name, payload.keyword), sort=payload.sort,
        personal_only=payload.personal_only, free_shipping=payload.free_shipping,
        min_price=payload.min_price, max_price=payload.max_price,
    )
    try:
        await HUB.ensure_login(account, keyword=query.keyword)
        cards = await api.search_page(query, 1)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"试抓失败：{exc}") from exc
    prices = [
        (card.price, "")
        for card in cards
        if card.price and attributes_hit(
            card.title or "", payload.keyword, payload.note, desc=" ".join(card.tags or [])
        )
    ]
    market = build_market(prices, item_spec="", min_samples=1)
    return {
        "count": len(cards),
        "median": market.median,
        "minimum": market.minimum,
        "maximum": market.maximum,
        "items": [card.__dict__ | {"raw": None} for card in cards[:12]],
        "filter": query.search_filter,
        "search_text": query.keyword,
        "attributes": attribute_tokens(payload.keyword),
    }


@app.get("/api/settings")
def get_settings():
    values = repo.settings_all()
    for key in PRIVATE_URLS:
        if values.get(key):
            values[key] = "••••••"
    has_key = bool(values.get("llm_api_key"))
    values.pop("llm_api_key", None)
    has_tg = bool(values.get("telegram_token"))
    values.pop("telegram_token", None)
    has_search = bool(values.get("search_api_key"))
    values.pop("search_api_key", None)
    return {**values, "has_llm_key": has_key, "has_telegram_token": has_tg,
            "has_search_key": has_search}


@app.put("/api/settings")
def put_settings(payload: SettingsIn):
    from hunter.db import DEFAULT_SETTINGS

    values = {k: v for k, v in payload.values.items() if v is not None and k in DEFAULT_SETTINGS}
    if any(not isinstance(v, (str, int, float)) for v in values.values()):
        raise HTTPException(400, "设置值必须是字符串或数字")
    for key in ("llm_api_key", "telegram_token", "search_api_key"):
        if key in values and values[key] in {"", "••••••"}:
            values.pop(key)
    for key in PRIVATE_URLS:
        if values.get(key) == "••••••":
            values.pop(key)
    repo.settings_set(values)
    return {"ok": True}


@app.post("/api/notify/test")
async def notify_test():
    settings = repo.settings_all()
    channels = [chunk.strip() for chunk in (settings.get("notify_channels") or "").split(",")
                if chunk.strip()]
    if not channels:
        raise HTTPException(400, "还没勾选通知渠道：先勾一个并点「保存通知」")
    title = "【试发】闲鱼猎手 · 本机通知"
    body = "如果你在另一个虚拟桌面也能看到这条，渠道就通了。\nhttps://www.goofish.com/"
    results = await notify_send(title, body, settings)
    return {"ok": any(results.values()), "results": results}


# --------------------------------------------------------------------------- 实时日志
@app.get("/api/events")
async def events():
    async def stream():
        yield "retry: 5000\n\n"
        async for event in BUS.subscribe():
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        # 兜底，正常不会到这里

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/logs")
async def logs(limit: int = 200):
    return BUS.recent(limit)


# --------------------------------------------------------------------------- 静态资源
DIST = PROJECT_ROOT / "webui" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def spa(full_path: str):
        if any(c in full_path for c in ("\\", ":", "\x00")) or ".." in full_path.split("/"):
            raise HTTPException(404)
        candidate = (DIST / full_path).resolve()
        if not candidate.is_relative_to(DIST.resolve()):
            raise HTTPException(404)
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(DIST / "index.html")
else:
    @app.get("/")
    async def placeholder():
        return JSONResponse(
            status_code=503,
            content={"error": "前端还没构建，先在 webui/ 里执行 npm install && npm run build"},
        )


def serve() -> None:
    from hunter.web.control import run_server

    init_db()
    run_server(app, host=RUNTIME.host, port=RUNTIME.port)
