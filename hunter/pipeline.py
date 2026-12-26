"""采集流水线：一次「关注」从搜索到推送的完整路径。

设计要点：
1. 不再每个商品开一个详情页 —— 全部走页面内 mtop 调用；
2. 商品按 item_id 全局去重，同一个商品被多个关注命中只抓一次详情；
3. 先算分再决定要不要问 AI；自动复核放到闲时（没有扫描/评分时）逐条复核在跑关注下所有从未复核的商品（过期结论留手动复核）；
4. 任何一步失败都写进 runs，页面上能看见卡在哪。
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
import traceback
import uuid
from datetime import datetime
from typing import Optional

from hunter import repo
from hunter.db import init_db
from hunter.config import RUNTIME
from hunter.goofish import parsers
from hunter.goofish.api import GoofishAPI
from hunter.goofish.errors import (
    ApiError,
    BudgetExhausted,
    ChatPageUnusable,
    LoginRequired,
    RiskControl,
)


def _is_cooldown_notice(exc: BaseException) -> bool:
    """ensure_login / send_chat 在已冷却时抛的提示，不是一次新的风控命中。"""
    return "风控冷却中" in str(exc)


def _iso_from_ms(ts_ms: object) -> str:
    """IM 消息时间是毫秒时间戳；转成本地 ISO 供会话页展示与排序。无效则返回空串。"""
    try:
        value = int(ts_ms or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    if value > 10_000_000_000:  # 毫秒
        value = value / 1000
    try:
        return datetime.fromtimestamp(value).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _norm_chat_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _iso_to_ms(value: object) -> int:
    try:
        return int(datetime.fromisoformat(str(value or "")).timestamp() * 1000)
    except (TypeError, ValueError):
        return 0
from hunter.goofish.query import SearchQuery
from hunter.goofish.session import BrowserHub
from hunter.logbus import BUS
from hunter.messaging import generate_greeting, generate_reply_suggestion
from hunter.models import ItemDetail, MarketStats, ScoreResult, SellerInfo, Watch
from hunter.notify import digest_text, format_alert, in_quiet_hours, send
from hunter.scoring import llm
from hunter.scoring import images as image_tools
from hunter.scoring import retail, websearch
from hunter.scoring.market import build_market
from hunter.scoring.rules import is_accessory_title, score_item, search_text


class Pipeline:
    def __init__(self, hub: Optional[BrowserHub] = None) -> None:
        self.hub = hub or BrowserHub()
        self._running: set[int] = set()
        self._account_sellers_fetched: dict[int, int] = {}
        self._account_profiles_fetched: dict[int, int] = {}
        self._sweeping = False
        self._adjudicating: set[str] = set()
        self._sending: set[str] = set()
        self._monitoring = False          # 会话监听循环守卫
        self._auto_sending = False        # 自动发送循环守卫
        self._llm_idling = False          # 闲时自动复核守卫
        # 补全会话上下文前的人为停顿（秒），测试里可以调成 0
        self._deep_read_delay = (6.0, 12.0)

    # ------------------------------------------------------------------ 入口
    async def run_watch(self, watch_id: int, trigger: str = "manual") -> dict:
        init_db()
        watch = repo.watch_get(watch_id)
        if watch is None:
            raise ValueError(f"关注 {watch_id} 不存在")
        if watch_id in self._running:
            BUS.emit("warn", f"「{watch.name}」正在运行，跳过本次触发", watch=watch.name)
            return {"skipped": True, "reason": "running"}

        account = self._account_for(watch)
        remaining = self._cooldown_left(account)
        if remaining > 0:
            repo.watches_postpone_account(account, int(remaining))
            BUS.emit(
                "info",
                f"「{watch.name}」风控冷却中，跳过本轮，还需约 {int(remaining // 60) + 1} 分钟",
                watch=watch.name,
            )
            return {"skipped": True, "reason": "cooldown", "cooldown_remaining": int(remaining)}

        self._running.add(watch_id)
        self._account_sellers_fetched[watch_id] = 0
        self._account_profiles_fetched[watch_id] = 0
        run_id = repo.run_start(watch_id)
        stats = {"found": 0, "new": 0, "scored": 0, "alerted": 0, "failed_detail": 0,
                 "status_checked": 0, "gone": 0, "deferred": 0}
        BUS.emit("info", f"开始扫描「{watch.name}」：{search_text(watch.name, watch.keyword)}",
                 watch=watch.name, run=run_id)

        try:
            # 同一个账号的页面只能被一轮扫描使用：否则一轮在导航、另一轮在 evaluate，
            # 页面会被互相关掉（TargetClosedError）或把网关打成超时。
            async with self.hub.session_lock(account):
                await self.hub.ensure_login(account, keyword=search_text(watch.name, watch.keyword))
                api = GoofishAPI(self.hub, account)

                cards = await self._collect(api, watch)
                stats["found"] = len(cards)
                samples, fresh_cards = self._persist(watch, cards)
                stats["new"] = len(fresh_cards)
                BUS.emit(
                    "info",
                    f"本轮 {len(cards)} 条，其中新上/降价 {len(fresh_cards)} 条",
                    watch=watch.name,
                )

                fresh_ids = {card.item_id for card in fresh_cards}
                scored = await self._score_all(api, watch, cards, fresh_ids, samples)
                stats["scored"] = len(scored)
                stats["deferred"] = repo.queue_counts(watch.id).get("pending", 0)

                settings = repo.settings_all()
                checked, gone = await self._sweep_status(api, watch, cards, settings)
                stats["status_checked"] = checked
                stats["gone"] = gone
                if self._defer_scan_notify(watch, settings):
                    alerts = []
                    if watch.notify:
                        for entry in scored:
                            item, score = entry["item"], entry["score"]
                            if not item.get("sold_at") and score["score"] >= watch.min_score:
                                repo.claim_alert(item["item_id"], watch.id, item.get("price"),
                                                 score["score"], defer=True)
                    notify_tail = "，过线的等 AI 复核后再推"
                else:
                    alerts = await self._notify(watch, scored)
                    notify_tail = f"，{len(alerts)} 条推送"
                stats["alerted"] = len(alerts)

                account_row = repo.account_get_by_name(account)
                if account_row:
                    repo.account_set_status(account_row["id"], "ok")
                # 把这一轮刷新过的 token 写回登录态，下次启动优先用新的
                try:
                    await self.hub.save_state(account)
                except Exception:  # noqa: BLE001
                    pass
                repo.run_finish(run_id, status="ok", stats_json=stats, **stats)
                self._risk_clear(account)
                tail = f"，{stats['deferred']} 条排队等下一轮" if stats["deferred"] else ""
                BUS.emit("ok", f"「{watch.name}」完成：{len(scored)} 条已评分{notify_tail}{tail}",
                         watch=watch.name)
                return {"run_id": run_id, "status": "ok", **stats}

        except LoginRequired as exc:
            return self._fail(run_id, watch, "login", f"登录态失效：{exc}", stats)
        except RiskControl as exc:
            if _is_cooldown_notice(exc):
                left = self._cooldown_left(account)
                minutes = max(1, int(left // 60) + 1)
                BUS.emit("info", f"「{watch.name}」风控冷却中，跳过本轮，还需约 {minutes} 分钟",
                         watch=watch.name, run=run_id)
                repo.run_finish(run_id, status="skipped",
                                error=f"风控冷却中，还需约 {minutes} 分钟", **stats)
                return {"run_id": run_id, "skipped": True, "reason": "cooldown",
                        "cooldown_remaining": int(left), **stats}
            seconds, strikes = self._risk_backoff(account, str(exc))
            return self._fail(
                run_id, watch, "risk",
                f"触发风控（第 {strikes} 次）：{exc}，已冷却 {max(1, seconds // 60)} 分钟",
                stats,
            )
        except ApiError as exc:
            return self._fail(run_id, watch, "error", f"接口返回错误：{exc}", stats)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._fail(run_id, watch, "error", f"{type(exc).__name__}: {exc}", stats)
        finally:
            self._running.discard(watch_id)
            repo.watch_touch_run(watch_id)
            left = self._cooldown_left(account)
            if left > 0:
                repo.watches_postpone_account(account, int(left))

    def _fail(self, run_id: int, watch: Watch, status: str, message: str, stats: dict) -> dict:
        BUS.emit("error", message, watch=watch.name, run=run_id)
        repo.run_finish(run_id, status=status, error=message, **stats)
        if status in {"login", "risk"}:
            account = repo.account_get_by_name(self._account_for(watch))
            if account:
                repo.account_set_status(account["id"], status, message)
        return {"run_id": run_id, "status": status, "error": message, **stats}

    # ------------------------------------------------------------------ 步骤
    def _account_for(self, watch: Watch) -> str:
        if watch.account_id:
            account = repo.account_get(watch.account_id)
            if account:
                return account["name"]
        return self._default_account()

    def _default_account(self) -> str:
        accounts = repo.accounts_list()
        if accounts:
            return accounts[0]["name"]
        repo.account_ensure("default")
        return "default"

    def _cooldown_left(self, account: str) -> float:
        """内存冷却和库里截止时间取较大值，避免重启后只看一边。"""
        hub_left = 0.0
        if hasattr(self.hub, "cooldown_remaining"):
            hub_left = float(self.hub.cooldown_remaining(account) or 0)
        return max(hub_left, float(repo.account_cooldown_remaining(account) or 0))

    def cooldown_left(self, account: str | None = None) -> float:
        return self._cooldown_left(account or self._default_account())

    def defer_if_cooling(self, watch: Watch) -> bool:
        """账号还在冷却则推迟该关注，返回 True 表示调度器应跳过。"""
        account = self._account_for(watch)
        remaining = self._cooldown_left(account)
        if remaining <= 0:
            return False
        repo.watches_postpone_account(account, int(remaining))
        return True

    def _risk_backoff(self, account: str, message: str) -> tuple[int, int]:
        """风控连击退避：15m → 1h → 4h → 12h，并把截止时间落库，重启后继续生效。"""
        seconds, strikes = repo.account_risk_bump(account, base_sec=RUNTIME.cooldown_sec)
        if hasattr(self.hub, "start_cooldown"):
            self.hub.start_cooldown(account, seconds)
        row = repo.account_get_by_name(account)
        if row:
            repo.account_set_status(row["id"], "risk", message)
        repo.watches_postpone_account(account, seconds)
        BUS.emit("warn", f"风控第 {strikes} 次，冷却 {max(1, seconds // 60)} 分钟")
        return seconds, strikes

    def _risk_clear(self, account: str) -> None:
        """成功跑完才清零；冷却期内不会走到这里。"""
        repo.account_risk_clear(account)
        if hasattr(self.hub, "clear_cooldown"):
            self.hub.clear_cooldown(account)

    def is_running(self) -> bool:
        return bool(self._running)

    def is_sweeping(self) -> bool:
        return bool(self._sweeping)

    def is_idle(self) -> bool:
        """没有扫描、没有评分/在售复核时才算闲；闲时才跑自动 AI 复核。"""
        return not self._running and not self._sweeping

    async def _collect(self, api: GoofishAPI, watch: Watch) -> list:
        query = SearchQuery(
            # 商品名负责闲鱼模糊召回，属性只做本地判定；搜索时两者一起发
            keyword=search_text(watch.name, watch.keyword),
            sort=watch.sort,
            personal_only=watch.personal_only,
            free_shipping=watch.free_shipping,
            min_price=watch.min_price,
            max_price=watch.max_price,
            page_size=watch.page_size,
        )
        collected, seen = [], set()
        for page in range(1, max(1, watch.pages) + 1):
            try:
                cards = await api.search_page(query, page)
            except BudgetExhausted as exc:
                BUS.emit(
                    "info",
                    f"{exc}；本轮只用已抓到的 {len(collected)} 条继续",
                    watch=watch.name,
                )
                break
            if not cards:
                BUS.emit("info", f"第 {page} 页没有结果，停止翻页", watch=watch.name)
                break
            for card in cards:
                if card.item_id in seen:
                    continue
                seen.add(card.item_id)
                collected.append(card)
            BUS.emit("info", f"第 {page} 页抓到 {len(cards)} 条", watch=watch.name)
            if len(cards) < watch.page_size:
                break
        return collected

    def _persist(self, watch: Watch, cards: list) -> tuple[list[tuple[float, str]], list]:
        fresh: list = []
        for card in cards:
            repo.item_upsert_card(card)
            last_price = repo.snapshot_last_price(card.item_id, watch.id)
            first_time = not repo.snapshot_seen_in_watch(card.item_id, watch.id)
            price_changed = last_price is not None and card.price is not None and abs(last_price - card.price) > 0.01
            if card.price is not None and (first_time or price_changed):
                repo.snapshot_add(card.item_id, watch.id, card.price, card.want_cnt)
            if first_time or price_changed:
                fresh.append(card)
        # 按「存储容量」归桶，12+256 与 16+512 各自和自己的同类比
        samples = [
            (price, parsers.storage_bucket(spec))
            for price, spec in repo.market_prices(watch.id, days=30)
        ]
        return samples, fresh

    async def _score_all(self, api: GoofishAPI, watch: Watch, cards: list,
                         fresh_ids: set[str], samples) -> list[dict]:
        """按「队列 + 单轮额度」消费待评分商品。

        和以前最大的不同：本轮抓多少条详情由 `per_round_details` 决定，不是由积压量决定。
        命中风控或预算用尽时，没做的那部分**留在队列里**，下一轮仍然按同样的额度继续，
        所以不会出现「冷却结束后一次性补抓几十条、然后立刻再被风控」的雪球。
        """
        settings = repo.settings_all()
        min_samples = int(settings.get("min_samples") or 4)
        per_round = max(1, int(settings.get("per_round_details") or 12))
        by_id = {card.item_id: card for card in cards}

        self._enqueue(watch, cards, fresh_ids, samples, min_samples)
        if cards:
            # 本轮一条都没抓到（搜索被预算截断、页面抽风）时不清队列：
            # 那不是「商品下架了」，只是这一轮没看见它们。
            repo.queue_prune(watch.id, by_id)
        picked = [by_id[item_id] for item_id in repo.queue_pick(watch.id, limit=per_round)
                  if item_id in by_id]
        backlog = repo.queue_counts(watch.id).get("pending", 0) - len(picked)
        if backlog > 0:
            BUS.emit(
                "info",
                f"本轮抓 {len(picked)} 条详情（每轮上限 {per_round}），其余 {backlog} 条排队",
                watch=watch.name,
            )

        scored: list[dict] = []
        # 详情必须串行：并发抓详情是之前撞风控的主要放大器。
        # 一旦命中风控/登录失效，立刻放弃剩余条目，别把一次失败放大成几十次。
        for index, card in enumerate(picked):
            try:
                result = await self._score_one(api, watch, card, samples, min_samples, settings)
            except (LoginRequired, RiskControl) as exc:
                left = len(picked) - index - 1
                if left:
                    BUS.emit(
                        "warn",
                        f"命中风控，本轮剩余 {left} 条跳过，进度留在队列里（下轮不会补抓）",
                        watch=watch.name,
                    )
                raise exc
            except BudgetExhausted as exc:
                left = len(picked) - index
                BUS.emit("info", f"{exc}，剩余 {left} 条留到下一天", watch=watch.name)
                break
            except Exception as exc:  # noqa: BLE001
                repo.queue_fail(watch.id, card.item_id, f"{type(exc).__name__}: {exc}")
                BUS.emit("warn", f"评分失败：{exc}", watch=watch.name)
                continue
            if result:
                scored.append(result)
                repo.queue_finish(watch.id, card.item_id, "done")
            else:
                # 已售/已下架/人工标过已售：没有重试的价值
                repo.queue_finish(watch.id, card.item_id, "skipped", "本轮不需要评分")

        # 已有评分的条目用库内缓存按新中位价重算，不抓详情、不打卖家主页。
        # 只认「已经评过分」的：本轮因为额度没轮到的条目仍然没有分数，
        # 不能拿列表卡片上那几个字段硬算一个分出来（那会把没验证过的东西推给人）。
        consumed = {card.item_id for card in picked}
        cached = [card for card in cards if card.item_id not in consumed]
        refreshed = 0
        for card in cached:
            if repo.score_get(card.item_id, watch.id) is None:
                continue
            try:
                result = await self._score_one(
                    api, watch, card, samples, min_samples, settings, allow_network=False,
                )
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"缓存重算失败：{exc}", watch=watch.name)
                continue
            if result:
                scored.append(result)
                refreshed += 1
        if refreshed:
            BUS.emit(
                "info",
                f"按标题命中样本重算了 {refreshed} 条规则分",
                watch=watch.name,
                items_changed=True,
            )

        scored.sort(key=lambda entry: entry["score"]["score"], reverse=True)
        return scored

    def _enqueue(self, watch: Watch, cards: list, fresh_ids: set[str],
                 samples, min_samples: int) -> int:
        """把「没评过分」和「本轮新上/降价」的条目放进队列，并算一个优先级。

        优先级只用卡片字段，不联网：让有限的详情额度先花在「看起来最可能过线」的条目上。
        已经放弃的条目（连续三次失败）不再入队，除非它降价了——降价值得再看一眼。
        """
        known = repo.score_ids(watch.id)
        exhausted = repo.queue_exhausted_ids(watch.id)
        queued = 0
        for card in cards:
            fresh = card.item_id in fresh_ids
            if not fresh and card.item_id in known:
                continue
            if not fresh and card.item_id in exhausted:
                continue
            repo.queue_enqueue(
                watch.id, card.item_id, self._queue_priority(card, samples, min_samples)
            )
            queued += 1
        return queued

    @staticmethod
    def _queue_priority(card, samples, min_samples: int) -> int:
        """0 为基准：明显低于同规格下四分位的、刚挂出来的排前面，明显偏贵的排后面。"""
        priority = 0
        price = getattr(card, "price", None)
        spec = parsers.spec_from_text(getattr(card, "title", "") or "", "")
        market = build_market(
            samples, item_spec=parsers.storage_bucket(spec), min_samples=min_samples
        )
        if price and market.p25:
            ratio = float(price) / float(market.p25)
            if ratio <= 0.85:
                priority += 40
            elif ratio <= 0.95:
                priority += 25
            elif ratio <= 1.0:
                priority += 10
            else:
                priority -= 15
        hours = _hours_since(getattr(card, "publish_at", None))
        if hours <= 6:
            priority += 30
        elif hours <= 24:
            priority += 15
        elif hours <= 72:
            priority += 5
        return priority

    async def _score_one(self, api, watch, card, samples, min_samples, settings,
                         *, allow_network: bool = True) -> Optional[dict]:
        item = repo.item_get(card.item_id)
        if item is None:
            return None
        if item.get("sold_at"):
            # 人工标记过已售，就别再为它评分/推送了
            return None

        detail = self._load_detail(item)
        cached_detail = detail is not None
        if (detail is None and allow_network
                and repo.item_needs_detail(item, RUNTIME.detail_ttl_hours)):
            try:
                detail = await api.detail(card.item_id)
            except (LoginRequired, RiskControl, BudgetExhausted):
                raise
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"详情抓取失败 {card.item_id}：{exc}", watch=watch.name)
                detail = None
            if detail:
                repo.item_apply_detail(detail)
                item = repo.item_get(card.item_id) or item
        if detail is not None and cached_detail:
            # 缓存详情也要回写：补标签、补卖家的数字 ID，但不刷新缓存时间
            repo.item_apply_detail(detail, touch=False)
            item = repo.item_get(card.item_id) or item

        # 详情顺手告诉我它已经卖掉/下架了：直接归档，别浪费分数和推送
        gone = parsers.detail_gone(detail) if detail else ""
        if gone:
            repo.item_status_update(card.item_id, status=detail.status, gone_reason=gone, source="auto")
            BUS.emit("info", f"{gone}，已归档：{item.get('title', '')[:24]}",
                     watch=watch.name, item=card.item_id)
            return None

        labels = detail.labels if detail else (item.get("labels_json") or {})
        desc = detail.desc if detail else (item.get("desc") or "")
        spec = (detail.spec if detail else item.get("spec_key") or "") or parsers.spec_from_text(
            item.get("title", ""), desc
        )
        if spec and not item.get("spec_key"):
            repo.item_set_spec(card.item_id, spec)
            item["spec_key"] = spec
        seller = await self._seller_for(
            api, detail, item, settings, watch, allow_network=allow_network,
        )

        bucket = parsers.storage_bucket(spec)
        market = build_market(samples, item_spec=bucket, min_samples=min_samples)
        existing = repo.score_get(card.item_id, watch.id)
        stale_llm = bool((existing or {}).get("llm_stale"))
        ai_delta, ai_hard = llm.contribution(
            (existing or {}).get("llm"), stale=stale_llm,
        )
        ai_brand = llm.brand_signal((existing or {}).get("llm"), stale=stale_llm)
        result = score_item(
            title=item.get("title", ""),
            price=item.get("price"),
            market=market,
            labels=labels,
            desc=desc,
            seller=seller,
            publish_at=item.get("publish_at"),
            want_cnt=item.get("want_cnt"),
            transport_fee=item.get("transport_fee"),
            keyword=watch.keyword,
            note=watch.note,
            spec=spec,
            ai_delta=ai_delta,
            ai_hard=ai_hard,
            ai_match=llm.attr_override(
                (existing or {}).get("llm"), stale=stale_llm,
            ),
            ai_brand=ai_brand,
        )
        repo.score_upsert(card.item_id, watch.id, result)
        if allow_network:
            BUS.emit(
                "score",
                f"{result.score} 分 · {result.verdict} · {item.get('title', '')[:26]}",
                watch=watch.name,
                item=card.item_id,
                score=result.score,
            )
        return {
            "item": item,
            "score": self._score_dict(result),
            "detail": detail,
            "seller": seller,
            "result": result,
        }

    def _load_detail(self, item: dict) -> Optional[ItemDetail]:
        raw = item.get("detail_json")
        if not raw:
            return None
        try:
            return parsers.parse_detail(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            return None

    async def _seller_for(self, api, detail, item, settings, watch,
                         *, allow_network: bool = True) -> Optional[SellerInfo]:
        seller = detail.seller if detail else None
        seller_id = seller.seller_id if seller else (item.get("seller_id") or "")
        if not seller_id:
            return seller
        cached = repo.seller_get(seller_id)
        if cached:
            merged = _merge_seller(seller, cached)
            if seller:
                repo.seller_upsert(merged)   # 缓存里的老记录会随每次详情补齐；画像 JSON 不会被空值冲掉
            return merged
        if seller:
            repo.seller_upsert(seller)
        if not allow_network:
            return seller
        # 卖家主页只补一次，且限制每轮条数，避免第一轮就把时间花在这上面
        head_budget = int(settings.get("seller_head_budget") or 10)
        run_budget = self._account_sellers_fetched.setdefault(watch.id or 0, 0)
        if run_budget >= head_budget:
            return seller
        try:
            head = await api.seller_head(seller_id)
        except (LoginRequired, RiskControl):
            raise
        except BudgetExhausted:
            # 卖家主页额度用完了：本轮后面的条目不再尝试，规则照样能算（卖家分按缺失处理）
            self._account_sellers_fetched[watch.id or 0] = head_budget
            return seller
        except Exception:  # noqa: BLE001
            return seller
        self._account_sellers_fetched[watch.id or 0] = run_budget + 1
        if head and seller:
            seller.credit_text = head.credit_text or seller.credit_text
            seller.credit_level = head.credit_level or seller.credit_level
            seller.real_name = seller.real_name or head.real_name
            seller.zhima = seller.zhima or head.zhima
            seller.city = seller.city or head.city
            seller.tags = list(dict.fromkeys([*seller.tags, *head.tags]))
        merged = head or seller
        if merged:
            repo.seller_upsert(merged)
        return merged

    async def _enrich_seller_profile(
        self,
        seller: Optional[SellerInfo],
        watch: Optional[Watch],
        settings: dict,
        *,
        force: bool = False,
    ) -> Optional[SellerInfo]:
        """只在 AI 复核前补在售/评价。规则打分阶段不走这条。"""
        if not seller or not seller.seller_id:
            return seller
        ttl_hours = max(1, int(settings.get("seller_profile_ttl_hours") or 24))
        cached = repo.seller_get(seller.seller_id)
        if cached:
            seller = _merge_seller(seller, cached)
            if _hours_since(cached.get("profile_at")) < ttl_hours and (
                seller.profile_summary or seller.listings or seller.ratings
            ):
                return seller
        watch_id = watch.id or 0 if watch else 0
        if not force:
            budget = max(0, int(settings.get("seller_profile_budget") or 8))
            used = self._account_profiles_fetched.setdefault(watch_id, 0)
            if used >= budget:
                return seller
        account = self._account_for(watch) if watch else self._default_account()
        lock = self.hub.session_lock(account)
        acquired = False
        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=3)
                acquired = True
            except asyncio.TimeoutError:
                return seller
            try:
                await self.hub.ensure_login(account)
                api = GoofishAPI(self.hub, account)
                if not hasattr(api, "seller_profile"):
                    return seller
                pages = max(1, min(int(settings.get("seller_profile_pages") or 2), 3))
                profile = await api.seller_profile(seller.seller_id, pages=pages)
            except Exception:  # noqa: BLE001 - 画像失败不能挡复核
                return seller
        finally:
            if acquired:
                lock.release()
        if not force:
            self._account_profiles_fetched[watch_id] = (
                self._account_profiles_fetched.get(watch_id, 0) + 1
            )
        if not profile:
            return seller
        seller.listings = profile.get("listings") or []
        seller.ratings = profile.get("ratings") or []
        seller.seller_rate = profile.get("seller_rate") or ""
        seller.buyer_rate = profile.get("buyer_rate") or ""
        seller.profile_summary = profile.get("summary") or ""
        repo.seller_upsert(seller)
        return seller

    async def _llm_call(self, entry: dict, watch: Optional[Watch], settings: dict, **extra):
        item = entry["item"]
        result = entry["result"]
        seller = await self._enrich_seller_profile(
            entry.get("seller"), watch, settings, force=extra.pop("force_profile", True)
        )
        extras = self._llm_context(item, int(watch.id) if watch and watch.id else 0, settings)
        extras["images"] = await self._llm_images(item, settings)
        extras.update(extra)
        payload = await llm.adjudicate(
            title=item.get("title", ""),
            price=item.get("price"),
            detail=entry.get("detail"),
            seller=seller,
            market=result.market or MarketStats(),
            result=result,
            settings=settings,
            criteria=(watch.ai_criteria if watch else "") or "",
            attributes=(watch.keyword if watch else "") or "",
            **extras,
        )
        return await self._web_price_fallback(payload, item, settings)

    def _commit_llm(self, item_id: str, watch: Optional[Watch], entry: dict,
                    payload: dict) -> None:
        """写下复核结果，并把 ai_delta 并进总分。失败只记错误，不改分。"""
        if not watch or not watch.id:
            return
        repo.score_set_llm(item_id, watch.id, payload)
        if payload.get("error") or payload.get("ai_delta") is None:
            return
        item = entry["item"]
        detail = entry.get("detail")
        labels = detail.labels if detail else (item.get("labels_json") or {})
        desc = (detail.desc if detail else "") or item.get("desc") or ""
        spec = (detail.spec if detail else "") or item.get("spec_key") or ""
        delta, hard = llm.contribution(payload)
        ai_brand = llm.brand_signal(payload)
        result = score_item(
            title=item.get("title", ""),
            price=item.get("price"),
            market=entry["result"].market or MarketStats(),
            labels=labels or {},
            desc=desc,
            seller=entry.get("seller"),
            publish_at=item.get("publish_at"),
            want_cnt=item.get("want_cnt"),
            transport_fee=item.get("transport_fee"),
            keyword=watch.keyword,
            note=watch.note,
            spec=spec,
            ai_delta=delta,
            ai_hard=hard,
            ai_match=llm.attr_override(payload),
            ai_brand=ai_brand,
        )
        repo.score_upsert(item_id, watch.id, result)
        entry["result"] = result
        entry["score"] = self._score_dict(result)
        entry["score"]["llm"] = payload

    async def _web_price_fallback(self, payload: Optional[dict], item: dict,
                                  settings: dict) -> Optional[dict]:
        """AI 没给出一手价时，用型号搜一次公开报价，再让模型提取价格。

        只补价格，不改结论；搜索或提取失败一律保持原 payload。
        """
        if not payload or payload.get("error"):
            return payload
        # 已有高置信度价格就不重复查；低置信度的估价可以用联网结果覆盖
        if payload.get("retail_price") and payload.get("retail_used", True):
            return payload
        if not websearch.enabled(settings):
            return payload
        model_name = str(payload.get("product_model") or "").strip()
        if not model_name:
            return payload
        # 配件/非整机不套整机一手价，避免拿手机价去算保护壳的折扣
        if is_accessory_title(model_name) or is_accessory_title(item.get("title") or ""):
            return payload
        query = websearch.build_query(model_name, item.get("title") or "")
        if not query:
            return payload
        item_id = item.get("item_id") or ""
        try:
            results = await websearch.search(query, settings)
        except Exception as exc:  # noqa: BLE001 - 查价失败不能挡复核
            BUS.emit("warn", f"联网查价失败：{str(exc)[:120]}", item=item_id or None)
            return payload
        if not results:
            BUS.emit("info", f"联网查价没搜到可用结果：{model_name[:30]}", item=item_id or None)
            return payload
        try:
            found = await llm.extract_retail_price(
                model_name=model_name,
                title=item.get("title") or "",
                price=item.get("price"),
                results=results,
                settings=settings,
            )
        except Exception as exc:  # noqa: BLE001
            BUS.emit("warn", f"联网查价提取失败：{str(exc)[:120]}", item=item_id or None)
            return payload
        if not found or not found.get("retail_price"):
            BUS.emit("info", f"联网查价没找到可靠价格：{model_name[:30]}", item=item_id or None)
            return payload

        info = retail.apply_external_price(
            payload,
            found["retail_price"],
            found.get("retail_price_basis") or "",
            found.get("retail_confidence") or 0.0,
            item.get("price"),
        )
        if info.get("retail_price") is None:
            return payload
        payload.update(info)
        payload["retail_price_url"] = found.get("source_url") or ""
        payload.update(llm.apply_retail_delta(payload))
        BUS.emit(
            "ok",
            f"联网查价：{model_name[:30]} → {found['retail_price']:g} 元"
            f"（{found.get('retail_price_basis') or '公开报价'}）",
            item=item_id or None,
        )
        return payload

    def _score_dict(self, result: ScoreResult) -> dict:
        market = result.market or MarketStats()
        return {
            "score": result.score,
            "verdict": result.verdict,
            "reasons": result.reasons,
            "flags": result.flags,
            "breakdown": result.breakdown,
            "discount_pct": result.discount_pct,
            "market_median": market.median,
            "market_p25": market.p25,
            "market_p75": market.p75,
            "market_min": market.minimum,
            "market_max": market.maximum,
            "market_count": market.count,
            "market_basis": market.basis,
            "match_state": result.match_state,
        }

    def _llm_context(self, item: dict, watch_id: int, settings: dict) -> dict:
        """把「竞品 + 价格轨迹 + 商品本身」打包给 prompt；任何一项缺失都不影响复核。"""
        limit = max(1, min(int(settings.get("llm_competitor_n") or 6), 8))
        return {
            "item": item,
            "track": repo.price_track(item.get("item_id") or ""),
            "competitors": repo.market_competitors(
                watch_id,
                spec_key=item.get("spec_key") or "",
                exclude_item_id=item.get("item_id") or "",
                limit=limit,
            ),
        }

    async def _llm_images(self, item: dict, settings: dict) -> list[str]:
        """按设置抓取实拍图；失败就当没有图，不阻断文字复核。"""
        if settings.get("llm_vision_enabled", "1") != "1":
            return []
        try:
            limit = max(0, min(int(settings.get("llm_max_images") or 3), 5))
        except (TypeError, ValueError):
            limit = 3
        if limit <= 0:
            return []
        try:
            return await image_tools.fetch_image_data_urls(item, limit=limit)
        except Exception as exc:  # noqa: BLE001
            BUS.emit("warn", f"实拍图获取失败，本次只用文字复核：{exc}",
                     item=item.get("item_id") or None)
            return []

    # ------------------------------------------------------------------ 在售状态
    async def _sweep_status(self, api: GoofishAPI, watch: Watch, cards: list,
                            settings: dict) -> tuple[int, int]:
        """把「搜索结果里已经消失」的旧商品挑几条回详情确认在售状态。

        卖掉的商品会从搜索结果里消失，但热门关键词下老商品也会被新货挤出窗口，
        所以「消失」只用来挑候选，结论一律由详情接口下 —— 不靠猜。
        """
        budget = max(0, int(settings.get("status_check_budget") or 0))
        if budget <= 0:
            return 0, 0
        ttl = max(1, int(settings.get("status_check_ttl_hours") or 12))
        seen = {card.item_id for card in cards}
        floor = self._window_floor(watch, cards)
        rows = repo.items_status_candidates(
            watch_id=watch.id, ttl_hours=ttl, limit=max(budget * 6, 40)
        )
        candidates: list[tuple[int, dict]] = []
        for row in rows:
            if row["item_id"] in seen:
                continue
            if floor and row.get("publish_at") and row["publish_at"] >= floor:
                priority = 0          # 本该还在窗口里，却没出现：最可疑
            elif _hours_since(row.get("last_seen_at")) <= 24:
                priority = 1          # 今天还见过，这一轮没了
            else:
                priority = 2          # 更早的存量，顺手清理
            candidates.append((priority, row))
        candidates.sort(key=lambda entry: (entry[0], -(entry[1].get("score") or 0)))

        checked = gone = 0
        for _, row in candidates[:budget]:
            try:
                reason = await self._probe_status(api, row["item_id"], row.get("title") or "")
            except BudgetExhausted as exc:
                BUS.emit("info", f"{exc}，在售复核提前收工", watch=watch.name)
                break
            checked += 1
            if reason:
                gone += 1
        if checked:
            BUS.emit("info", f"复核 {checked} 条在售状态：{gone} 条已售/下架，其余仍在售",
                     watch=watch.name, items_changed=gone > 0)
        return checked, gone

    @staticmethod
    def _window_floor(watch: Watch, cards: list) -> Optional[str]:
        """本轮搜索窗口的「最老一条」；最新发布排序下，比它新的商品本该还在结果里。"""
        if watch.sort != "newest":
            return None
        stamps = [card.publish_at for card in cards if card.publish_at]
        return min(stamps) if stamps else None

    async def _probe_status(self, api: GoofishAPI, item_id: str, title: str = "") -> str:
        try:
            detail, ret = await api.detail_probe(item_id)
        except (LoginRequired, RiskControl, BudgetExhausted):
            raise
        except ApiError as exc:
            reason = parsers.ret_gone(str(exc))
            if reason:
                repo.item_status_update(item_id, gone_reason=reason, source="auto")
                BUS.emit("info", f"{reason}：{title[:24] or item_id}", item=item_id)
            else:
                BUS.emit("info", f"在售复核没拿到结果 {item_id}：{str(exc)[:90]}", item=item_id)
            return reason
        except Exception as exc:  # noqa: BLE001
            BUS.emit("warn", f"在售复核失败 {item_id}：{exc}")
            return ""

        if detail is None:
            reason = parsers.ret_gone(ret)
            if reason:
                repo.item_status_update(item_id, gone_reason=reason, source="auto")
                BUS.emit("info", f"{reason}：{title[:24] or item_id}", item=item_id)
                return reason
            BUS.emit("info", f"在售状态暂无法判定 {item_id}：{(ret or '页面没有返回详情')[:90]}",
                     item=item_id)
            return ""

        reason = parsers.detail_gone(detail)
        if reason:
            repo.item_status_update(item_id, status=detail.status, gone_reason=reason, source="auto")
            BUS.emit("info", f"{reason}：{title[:24] or item_id}", item=item_id)
            return reason
        # 还在售：记下复核时间；如果是之前自动误判的，顺手恢复
        repo.item_status_update(item_id, status=detail.status)
        return ""

    async def recheck_status(self, limit: int = 15) -> dict:
        """手动复核：给商品库一个「马上清理已售」的入口，不用等下一轮慢慢跑。"""
        init_db()
        if self._sweeping:
            return {"skipped": True, "reason": "running"}
        if self._running:
            return {"skipped": True, "reason": "scanning",
                    "error": "有一轮扫描正在跑，等它结束再复核，避免同时打网关"}
        account = self._default_account()
        remaining = self._cooldown_left(account)
        if remaining > 0:
            return {
                "skipped": True, "reason": "cooldown",
                "error": f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟",
            }
        settings = repo.settings_all()
        ttl = max(1, int(settings.get("status_check_ttl_hours") or 12))
        rows = repo.items_status_candidates(ttl_hours=ttl, stale_hours=1, limit=max(1, limit))
        self._sweeping = True
        BUS.emit("info", f"开始复核 {len(rows)} 条商品的在售状态")
        checked = gone = 0
        try:
            async with self.hub.session_lock(account):
                await self.hub.ensure_login(account)
                api = GoofishAPI(self.hub, account)
                for row in rows:
                    try:
                        reason = await self._probe_status(
                            api, row["item_id"], row.get("title") or ""
                        )
                    except BudgetExhausted as exc:
                        BUS.emit("info", f"{exc}，复核提前收工，剩下的明天再说")
                        break
                    checked += 1
                    if reason:
                        gone += 1
                try:
                    await self.hub.save_state(account)
                except Exception:  # noqa: BLE001
                    pass
        except LoginRequired as exc:
            BUS.emit("error", f"登录态失效，复核中断：{exc}", items_changed=True)
            return {"checked": checked, "gone": gone, "error": "login"}
        except RiskControl as exc:
            if _is_cooldown_notice(exc):
                left = self._cooldown_left(account)
                return {
                    "checked": checked, "gone": gone, "skipped": True, "reason": "cooldown",
                    "error": f"风控冷却中，还需约 {int(left // 60) + 1} 分钟",
                }
            seconds, strikes = self._risk_backoff(account, str(exc))
            BUS.emit(
                "error",
                f"触发风控（第 {strikes} 次），复核中断：{exc}（已冷却 {max(1, seconds // 60)} 分钟）",
                items_changed=True,
            )
            return {"checked": checked, "gone": gone, "error": "risk"}
        except Exception as exc:  # noqa: BLE001
            BUS.emit("error", f"复核失败：{exc}", items_changed=True)
            return {"checked": checked, "gone": gone, "error": str(exc)}
        finally:
            self._sweeping = False
            repo.recheck_add(account, checked)
        if checked:
            self._risk_clear(account)
        BUS.emit("ok", f"复核完成：{checked} 条中 {gone} 条已售/下架", items_changed=True)
        return {"checked": checked, "gone": gone}

    # ------------------------------------------------------------------ 通知
    @staticmethod
    def _defer_scan_notify(watch: Watch, settings: dict) -> bool:
        """开了自动 AI 时，扫描阶段不推，等复核完再按合成分决定。"""
        return bool(
            watch.use_llm
            and settings.get("llm_auto", "0") == "1"
            and llm.enabled(settings)
        )

    async def _notify_after_llm(self, watch: Optional[Watch], entry: dict,
                                payload: Optional[dict]) -> None:
        if not watch or not payload:
            return
        if payload.get("error") or payload.get("ai_delta") is None:
            return
        await self._notify(watch, [entry])

    async def retry_alerts(self) -> None:
        for row in await asyncio.to_thread(repo.due_alerts):
            watch = repo.watch_get(row["watch_id"])
            score = repo.score_get(row["item_id"], row["watch_id"])
            if not watch or not watch.enabled or not score:
                continue
            entry = self._entry_from_score(score)
            if entry and entry["item"].get("price") == row["price"]:
                reviewed = (not score.get("llm_stale") and not score.get("llm_error")
                            and (score.get("llm") or {}).get("ai_delta") is not None)
                await self._notify(watch, [entry], fallback=row["channel"] == "await_ai" and not reviewed)

    async def _notify(self, watch: Watch, scored: list[dict], *, fallback: bool = False) -> list[dict]:
        if not scored or not watch.notify:
            return []
        settings = repo.settings_all()
        targets = [entry for entry in scored if entry["score"]["score"] >= watch.min_score]
        if not targets:
            return []

        quiet = in_quiet_hours(settings.get("quiet_hours") or "")
        sent: list[dict] = []
        for entry in targets:
            item, score = entry["item"], entry["score"]
            price = item.get("price")
            if item.get("sold_at"):
                continue
            title, body = format_alert(item, score)
            row = repo.claim_alert(item["item_id"], watch.id, price, score["score"])
            if not row:
                continue
            pending_ai = fallback or bool(row["failed_channels"] and
                                          json.loads(row["payload_json"] or "{}").get("pending_ai"))
            if pending_ai:
                title = "【AI 尚未复核】" + title
            payload = {"title": title, "body": body, "quiet": quiet, "pending_ai": pending_ai}
            options = settings
            if row["failed_channels"] and quiet:
                repo.delay_alert(row["id"])
                continue
            if row["failed_channels"]:
                enabled = {v.strip() for v in settings.get("notify_channels", "").split(",")}
                retry = [v for v in row["failed_channels"].split(",") if v in enabled]
                options = {**settings, "notify_channels": ",".join(retry)}
            if quiet:
                results = {"quiet": True}
                BUS.emit("info", "静默时段，已收进站内提醒", watch=watch.name)
            else:
                try:
                    results = await send(title, body, options)
                except Exception as exc:
                    BUS.emit("warn", f"通知服务异常：{type(exc).__name__}", watch=watch.name)
                    results = {c.strip(): False for c in options.get("notify_channels", "").split(",")
                               if c.strip()} or {"console": False}
            attempts = repo.finish_alert(row, results, payload)
            if results and not all(results.values()):
                warning = "已达到重试上限" if attempts >= 4 else "将重试失败渠道"
                BUS.emit("warn", f"通知未全部送达，{warning}", watch=watch.name)
            if not results or any(results.values()):
                sent.append(entry)

        # 一次超过 3 条时再补一条汇总，避免刷屏
        if len([e for e in sent]) > 3 and settings.get("digest_enabled", "1") == "1" and not quiet:
            title, body = digest_text(sent)
            await send(title, body, settings)
        return sent

    async def adjudicate_idle(self) -> dict:
        """闲时自动复核：没有扫描、没有评分时，把在跑关注下所有从未复核的商品逐条复核。

        不再只挑分数过线的头部：低分商品也复核，避免「先规则分压下去 → 永远轮不到 AI 复核」
        的死锁。结论过期（llm_stale=1）的商品不自动重跑，留给用户在详情里手动复核。
        只复核目前在跑（已启用且开了 AI）的关注下的商品；暂停的关注不花钱。
        按分数从高到低排队，每次最多 llm_top_n 条。
        一条一条做，做完一条再看一眼是不是闲着；扫描一旦开始，剩下的让路。
        卖家画像才碰浏览器，LLM 请求本身不占会话锁。
        """
        init_db()
        if not self.is_idle():
            return {"skipped": True, "reason": "busy"}
        if self._llm_idling:
            return {"skipped": True, "reason": "running"}
        settings = repo.settings_all()
        if settings.get("llm_auto", "0") != "1" or not llm.enabled(settings):
            return {"skipped": True, "reason": "disabled"}
        try:
            limit = max(0, int(settings.get("llm_top_n") or 8))
        except (TypeError, ValueError):
            limit = 8
        if limit <= 0:
            return {"skipped": True, "reason": "disabled"}
        active_ids = [
            int(watch.id) for watch in repo.watch_list()
            if watch.id and watch.enabled and watch.use_llm
        ]
        if not active_ids:
            return {"skipped": True, "reason": "empty"}
        pending = repo.scores_pending_llm_all(
            limit=limit, watch_ids=active_ids,
        )
        if not pending:
            return {"skipped": True, "reason": "empty"}

        self._llm_idling = True
        self._account_profiles_fetched.clear()
        ok = fail = deferred = 0
        BUS.emit("info", f"闲时 AI 复核 {len(pending)} 条候选（仅在跑关注，未复核）")
        try:
            for row in pending:
                if not self.is_idle():
                    deferred = len(pending) - ok - fail
                    BUS.emit("info", f"扫描/评分开始，闲时复核让路（已完成 {ok + fail} 条）")
                    break
                item_id = row.get("item_id") or ""
                if not item_id or item_id in self._adjudicating:
                    continue
                watch = repo.watch_get(int(row["watch_id"])) if row.get("watch_id") else None
                entry = self._entry_from_score(row)
                # 中途暂停的关注立刻跳过，只复核目前仍在跑的
                if watch is None or not watch.enabled or not watch.use_llm or entry is None:
                    continue
                self._adjudicating.add(item_id)
                try:
                    payload = await self._llm_call(
                        entry, watch, settings, force_profile=False,
                    )
                    if payload:
                        self._commit_llm(item_id, watch, entry, payload)
                    if payload and not payload.get("error") and payload.get("ai_delta") is not None:
                        ok += 1
                        await self._notify_after_llm(watch, entry, payload)
                    else:
                        fail += 1
                        err = (payload or {}).get("error") or "无返回"
                        BUS.emit("warn", f"闲时 AI 复核失败 {item_id}：{err[:160]}",
                                 item=item_id, watch=watch.name)
                except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
                    fail += 1
                    BUS.emit("warn", f"闲时 AI 复核异常 {item_id}：{exc}",
                             item=item_id, watch=watch.name)
                finally:
                    self._adjudicating.discard(item_id)
        finally:
            self._llm_idling = False
        if ok or fail:
            tail = f"，失败 {fail} 条稍后重试" if fail else ""
            extra = f"，{deferred} 条让路给扫描" if deferred else ""
            BUS.emit(
                "ok" if not fail else "info",
                f"闲时 AI 复核完成 {ok}/{len(pending)}{tail}{extra}",
                items_changed=ok > 0,
            )
        return {"ok": ok, "fail": fail, "deferred": deferred, "queued": len(pending)}

    async def adjudicate_item(self, item_id: str, watch_id: Optional[int] = None) -> dict:
        """手动让 AI 复核单条：只花这一次的钱，不碰其它候选。"""
        init_db()
        if item_id in self._adjudicating:
            return {"error": "这条正在复核，稍等一下"}
        item = repo.item_get(item_id)
        if item is None:
            return {"error": "商品不存在"}
        settings = repo.settings_all()
        if not llm.enabled(settings):
            return {"error": "AI 未启用：先在设置里填好 API Key 并打开 AI 开关"}
        row = repo.score_get(item_id, watch_id) if watch_id else repo.score_best_for_item(item_id)
        if row is None:
            return {"error": "这条还没有规则分，等它跑过一轮扫描再试"}
        entry = self._entry_from_score(row)
        if entry is None:
            return {"error": "这条的详情数据不完整，暂时没法复核"}

        self._adjudicating.add(item_id)
        try:
            watch = repo.watch_get(int(row["watch_id"]))
            payload = await self._llm_call(entry, watch, settings, force_profile=True)
        finally:
            self._adjudicating.discard(item_id)

        if payload is None:
            return {"error": "AI 没有返回结果"}
        self._commit_llm(item_id, watch, entry, payload)
        await self._notify_after_llm(watch, entry, payload)
        delta = payload.get("ai_delta")
        note = payload.get("error") or (f"{delta:+d} 分" if delta is not None else "无加减分")
        BUS.emit("info", f"AI 复核：{entry['item'].get('title', '')[:24]} → {note}", item=item_id,
                 items_changed=True)
        return {"llm": payload, "watch_id": int(row["watch_id"]), "score": entry.get("score")}

    async def adjudicate_followup(self, item_id: str, text: str,
                                  watch_id: Optional[int] = None) -> dict:
        """把卖家的回复交给 AI，结合上一轮结论和实拍图重新判断。"""
        init_db()
        text = (text or "").strip()
        if not text:
            return {"error": "回复内容不能为空"}
        if len(text) > 2000:
            return {"error": "回复太长了，截到 2000 字以内再发"}
        if item_id in self._adjudicating:
            return {"error": "这条正在复核，稍等一下"}

        item = repo.item_get(item_id)
        if item is None:
            return {"error": "商品不存在"}
        settings = repo.settings_all()
        if not llm.enabled(settings):
            return {"error": "AI 未启用：先在设置里填好 API Key 并打开 AI 开关"}
        row = repo.score_get(item_id, watch_id) if watch_id else repo.score_best_for_item(item_id)
        if row is None:
            return {"error": "这条还没有规则分，等它跑过一轮扫描再试"}
        entry = self._entry_from_score(row)
        if entry is None:
            return {"error": "这条的详情数据不完整，暂时没法复核"}

        target_watch = int(row["watch_id"])
        history = repo.followups_for_item(item_id, target_watch, limit=10)
        previous = row.get("llm") or {}
        if previous.get("summary") or previous.get("ask_seller"):
            # 把最初那次复核也带进上下文：卖家回复常常是在回答当时那个问题
            history = [{"role": "ai", "text": previous.get("summary") or "", "payload": previous}, *history]
        repo.followup_add(item_id, target_watch, "seller", text)

        self._adjudicating.add(item_id)
        try:
            watch = repo.watch_get(target_watch)
            payload = await self._llm_call(
                entry, watch, settings, seller_reply=text, history=history, force_profile=True,
            )
        finally:
            self._adjudicating.discard(item_id)

        if payload is None:
            payload = {"error": "AI 没有返回结果", "prompt_version": llm.PROMPT_VERSION}
        # 只有拿到有效加减分才覆盖原评分；失败时保留上一份，对话里仍能看到错误原因
        if payload.get("ai_delta") is not None and not payload.get("error"):
            self._commit_llm(item_id, watch, entry, payload)
        else:
            repo.score_set_llm(item_id, target_watch, payload)
        ai_text = payload.get("summary") or payload.get("error") or "AI 没给出说明"
        repo.followup_add(item_id, target_watch, "ai", ai_text, payload)
        delta = payload.get("ai_delta")
        note = payload.get("error") or (f"{delta:+d} 分" if delta is not None else "无加减分")
        BUS.emit("info", f"AI 结合卖家回复：{entry['item'].get('title', '')[:20]} → {note}",
                 item=item_id, items_changed=True)
        return {
            "llm": payload,
            "watch_id": target_watch,
            "followups": repo.followups_for_item(item_id, target_watch),
        }

    async def adjudicate_batch(self, item_ids: list[str], *, limit: int = 8) -> dict:
        """在商品库点「AI 复核本页」：只挑没结论/结论过期的，一批最多 8 条。"""
        init_db()
        settings = repo.settings_all()
        if not llm.enabled(settings):
            return {"error": "AI 未启用：先在设置里填好 API Key 并打开 AI 开关"}
        limit = max(1, min(int(limit or 8), 12))
        queued: list[str] = []
        seen: set[str] = set()
        for item_id in item_ids:
            if not item_id or item_id in seen or item_id in self._adjudicating:
                continue
            seen.add(item_id)
            item = repo.item_get(item_id)
            if item is None or item.get("sold_at"):
                continue
            row = repo.score_best_for_item(item_id)
            if row is None:
                continue
            llm_payload = row.get("llm") or {}
            if (llm_payload.get("ai_delta") is not None and not row.get("llm_stale")
                    and not llm_payload.get("error")):
                continue
            queued.append(item_id)
            if len(queued) >= limit:
                break
        if not queued:
            return {"started": False, "queued": 0, "reason": "没有需要复核的条目（只处理没结论或结论过期的）"}
        asyncio.create_task(self._run_batch(queued, settings))
        BUS.emit("info", f"AI 批量复核已排队：{len(queued)} 条")
        return {"started": True, "queued": len(queued)}

    async def _run_batch(self, item_ids: list[str], settings: dict) -> None:
        ok = fail = 0
        for item_id in item_ids:
            if item_id in self._adjudicating:
                continue
            self._adjudicating.add(item_id)
            try:
                row = repo.score_best_for_item(item_id)
                entry = self._entry_from_score(row) if row else None
                if entry is None or row is None:
                    fail += 1
                    continue
                watch_id = int(row["watch_id"])
                watch = repo.watch_get(watch_id)
                payload = await self._llm_call(entry, watch, settings, force_profile=True)
                if payload and payload.get("ai_delta") is not None and not payload.get("error"):
                    self._commit_llm(item_id, watch, entry, payload)
                    await self._notify_after_llm(watch, entry, payload)
                    ok += 1
                else:
                    fail += 1
                    if payload:
                        repo.score_set_llm(item_id, watch_id, payload)
                    BUS.emit("warn", f"AI 复核失败 {item_id}：{(payload or {}).get('error', '无加减分')}",
                             item=item_id)
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
                fail += 1
                BUS.emit("warn", f"AI 复核异常 {item_id}：{exc}", item=item_id)
            finally:
                self._adjudicating.discard(item_id)
            await asyncio.sleep(0.4)
        BUS.emit("ok" if not fail else "info",
                 f"AI 批量复核完成：{ok} 条已并进总分" + (f"，{fail} 条失败" if fail else ""),
                 items_changed=ok > 0)

    # ------------------------------------------------------------------ 私信（写操作）
    async def send_message(self, item_id: str, text: str, *, request_id: str = "",
                           watch_id: Optional[int] = None, auto: bool = False) -> dict:
        """把一句话发给卖家。一次调用最多发一条，失败不自动重试。"""
        init_db()
        settings = repo.settings_all()
        if settings.get("contact_enabled", "0") != "1":
            return {"ok": False, "code": "disabled",
                    "error": "发送功能未开启：先去设置里打开「允许给卖家发消息」"}
        body = (text or "").strip()
        max_len = max(1, int(settings.get("contact_max_len") or 500))
        if not body:
            return {"ok": False, "code": "empty", "error": "消息不能为空"}
        if len(body) > max_len:
            return {"ok": False, "code": "too_long", "error": f"消息太长了，最多 {max_len} 个字"}

        rid = (request_id or "").strip()
        if auto and watch_id is None:
            raise ValueError("自动发送必须指定关注")
        if not auto and rid.lower().startswith(("auto:", "legacy:")):
            return {"ok": False, "code": "invalid", "error": "请求编号使用了保留前缀"}
        rid = rid or uuid.uuid4().hex
        if rid:
            previous = repo.message_by_request(rid)
            if previous:
                ok = previous["status"] == "sent"
                return {
                    "ok": ok, "duplicate": True,
                    "code": "" if ok else (previous.get("reason") or "failed"),
                    "error": "" if ok else "这条请求之前已经处理过，没有重复发送",
                    "message": previous,
                }

        if self._sending:
            return {"ok": False, "code": "busy", "error": "上一条消息还在发送中，稍等一下"}
        if self._running:
            return {"ok": False, "code": "busy", "error": "有一轮扫描正在跑，等它结束再发"}

        item = repo.item_get(item_id)
        if item is None:
            return {"ok": False, "code": "item_missing", "error": "商品不存在"}
        seller_id = str(item.get("seller_id") or "").strip()
        if not seller_id.isdigit():
            return {"ok": False, "code": "no_seller",
                    "error": "这条的卖家数字 ID 还没补齐（列表里是加密 ID），先让详情跑一轮再发"}

        account = self._default_account()
        remaining = self._cooldown_left(account)
        if remaining > 0:
            return {"ok": False, "code": "risk",
                    "error": f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟"}

        pace = max(0.5, float(settings.get("contact_pace_sec") or 4))
        fallback = settings.get("contact_desktop_fallback", "0") == "1"
        started = time.monotonic()
        seller_nick = str(item.get("seller_nick") or "")

        def audit(status: str, reason: str = "", result: dict | None = None,
                  error: Optional[BaseException] = None) -> Optional[int]:
            payload = result or {}
            raw = {
                "selectors": payload.get("selectors") or {},
                "url": payload.get("url") or "",
                "final_url": payload.get("final_url") or "",
            }
            if isinstance(error, ChatPageUnusable):
                raw["probe"] = error.probe
            if error is not None:
                raw["error"] = f"{type(error).__name__}: {error}"
            return repo.message_add(
                item_id=item_id, text=body, status=status, account=account,
                seller_id=seller_id, seller_nick=seller_nick, reason=reason,
                chat_url=payload.get("url") or "", mode=payload.get("mode") or "",
                waited_ms=int((time.monotonic() - started) * 1000),
                screenshot=payload.get("screenshot") or "", raw=raw,
                request_id=rid or None,
            )

        def before_send() -> bool:
            return repo.reserve_send(rid, item_id, seller_id, watch_id if auto else None, check_only=True)

        self._sending.add(item_id)
        lock = self.hub.session_lock(account)
        acquired = False
        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=8)
                acquired = True
            except asyncio.TimeoutError:
                return {"ok": False, "code": "busy", "error": "浏览器正被另一个任务占用，稍后再发"}

            if not repo.reserve_send(rid, item_id, seller_id, watch_id if auto else None):
                return {"ok": False, "code": "blocked", "error": "发送条件已变化、额度不足或请求已处理"}
            BUS.emit("info", f"正在把话术发给「{(item.get('title') or '')[:20]}」的卖家…", item=item_id)
            try:
                result = await self.hub.send_chat(
                    account, item_id, seller_id, body, mode="auto", pace_sec=pace, before_send=before_send
                )
            except ChatPageUnusable as exc:
                if fallback and exc.reason == "no_input":
                    BUS.emit("warn", "移动端会话页不可用，改用桌面窗口再试一次", item=item_id)
                    result = await self.hub.send_chat(
                        account, item_id, seller_id, body, mode="desktop", pace_sec=pace, before_send=before_send
                    )
                else:
                    raise

            if result.get("confirmed"):
                message_id = audit("sent", result=result)
                BUS.emit("ok", f"已发送给卖家：{(item.get('title') or '')[:20]}", item=item_id, contact=True)
                return {"ok": True, "message_id": message_id, "mode": result.get("mode")}

            # 输入框清空了但没抓到消息文本：可能已发出，绝不自动重试
            message_id = audit("unconfirmed", "readback_failed", result=result)
            BUS.emit("warn", f"话术可能已发出但没确认到，去闲鱼聊天里看一眼：{item_id}",
                     item=item_id, contact=True)
            return {
                "ok": False, "code": "unconfirmed", "message_id": message_id,
                "error": "消息可能已经发出去了，去闲鱼聊天里确认一下，别重复发",
            }

        except RiskControl as exc:
            if _is_cooldown_notice(exc):
                left = self._cooldown_left(account)
                audit("failed", "risk", error=exc)
                return {"ok": False, "code": "risk",
                        "error": f"风控冷却中，还需约 {int(left // 60) + 1} 分钟"}
            seconds, strikes = self._risk_backoff(account, str(exc))
            audit("failed", "risk", error=exc)
            BUS.emit("error", f"触发风控（第 {strikes} 次），已停止发送：{exc}",
                     item=item_id, contact=True)
            return {"ok": False, "code": "risk",
                    "error": f"触发风控，已停止发送；冷却 {max(1, seconds // 60)} 分钟"}
        except LoginRequired as exc:
            account_row = repo.account_get_by_name(account)
            if account_row:
                repo.account_set_status(account_row["id"], "expired", str(exc))
            audit("failed", "login", error=exc)
            BUS.emit("error", f"登录态失效，没发出去：{exc}", item=item_id, contact=True)
            return {"ok": False, "code": "login", "error": f"登录态失效：{exc}"}
        except ChatPageUnusable as exc:
            audit("failed", exc.reason, error=exc)
            BUS.emit("warn", f"会话页用不了（{exc.reason}）：{exc}", item=item_id, contact=True)
            return {"ok": False, "code": exc.reason, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            audit("unconfirmed", "timeout", error=exc)
            BUS.emit("error", "无法确认发送结果，请检查会话", item=item_id, contact=True)
            return {"ok": False, "code": "unconfirmed", "error": "请先检查会话，避免重复发送"}
        finally:
            if acquired:
                lock.release()
            self._sending.discard(item_id)

    # ------------------------------------------------------------------ 会话监听（只读，默认开）
    async def monitor_replies(self) -> dict:
        """只读抓取闲鱼 IM，把卖家消息落库并去重识别为新回复。

        不发送任何东西。新消息写入 chat_messages(role=observed, state=new)，
        由 generate_suggestions 或用户手动处理。返回本轮统计。
        """
        init_db()
        settings = repo.settings_all()
        if settings.get("chat_monitor_enabled", "1") != "1":
            return {"skipped": True, "reason": "disabled"}
        if self._monitoring:
            return {"skipped": True, "reason": "running"}
        if self._running or self._sending:
            return {"skipped": True, "reason": "busy"}

        account = self._default_account()
        remaining = self._cooldown_left(account)
        if remaining > 0:
            return {"skipped": True, "reason": "cooldown", "cooldown_remaining": int(remaining)}

        self._monitoring = True
        stats = {"inbox": 0, "conversations": 0, "new": 0, "failed": 0, "skipped": 0, "baseline": 0}
        # 基线按「会话」判断：某个会话第一次监听到时，历史消息标 seen，避免一开机刷屏；
        # 之后这个会话再出现的消息才是 new。全局标记只用于文档/兼容。
        baseline_done = settings.get("chat_monitor_baseline_v1", "0") == "1"
        lock = self.hub.session_lock(account)
        acquired = False
        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=8)
                acquired = True
            except asyncio.TimeoutError:
                return {"skipped": True, "reason": "busy"}

            max_conv = self._positive_int(settings.get("chat_monitor_max_conversations"), 10)
            # 1) 抓会话列表（只读：解析页面自身的 IM WebSocket 帧）
            source = "inbox"
            try:
                inbox = await self.hub.read_im_inbox(account)
            except LoginRequired as exc:
                row = repo.account_get_by_name(account)
                if row:
                    repo.account_set_status(row["id"], "expired", str(exc))
                BUS.emit("error", f"监听会话：登录态失效：{exc}", contact=True)
                return {"skipped": True, "reason": "login", "error": str(exc)}
            except RiskControl as exc:
                if not _is_cooldown_notice(exc):
                    self._risk_backoff(account, str(exc))
                BUS.emit("warn", f"监听会话触发风控：{exc}", contact=True)
                return {"skipped": True, "reason": "risk", "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"监听会话列表失败：{exc}", contact=True)
                stats["failed"] += 1
                inbox = []
            else:
                row = repo.account_get_by_name(account)
                if row and row.get("status") in {"expired", "login"}:
                    repo.account_set_status(row["id"], "ok")
            stats["inbox"] = len(inbox)
            if not inbox:
                # 列表拿不到（页面改版/同步失败）时降级到本地「有来往」的会话，别整轮空转
                inbox = repo.chat_monitor_candidates(max_conv)
                source = "local" if inbox else "none"
            if inbox and not baseline_done:
                repo.settings_set({"chat_monitor_baseline_v1": "1"})

            # 2) 从会话列表帧里识别卖家新回复。
            #    列表帧已经带「最后一条消息 + 发送者 + 时间」，够判断有没有新回复；
            #    不再逐个打开会话页——连续打开 3 个会话页就会触发全屏验证码。
            touched: list[dict] = []
            import hashlib
            for conv in inbox[:max_conv]:
                item_id = str(conv.get("item_id") or "").strip()
                seller_id = str(conv.get("seller_id") or "").strip()
                nick = str(conv.get("nick") or "").strip()
                if not item_id or not seller_id.isdigit():
                    # 没有数字 ID 的会话无法稳定去重，也无法关联商品
                    continue
                last_sender = str(conv.get("last_sender") or "").strip()
                conv_ts = self._int_or_zero(conv.get("ts"))
                unread = self._int_or_zero(conv.get("unread"))
                text = _norm_chat_text(conv.get("last_message"))
                if len(text) < 2:
                    stats["skipped"] += 1
                    continue
                if not nick:
                    item_row = repo.item_get(item_id) or {}
                    nick = str(item_row.get("seller_nick") or "").strip()
                msg_id = str(conv.get("last_message_id") or "").strip()

                if last_sender and last_sender != seller_id:
                    # 最后一条是我方消息：不提醒、不生成建议，但照样入库，
                    # 这样会话页能看到自己发的消息，AI 也能拿到完整上下文。
                    key = msg_id or f"me:{text}"
                    fp = hashlib.sha1(
                        f"im|{item_id}|{seller_id}|{key}".encode("utf-8")
                    ).hexdigest()
                    added = repo.chat_message_add(
                        item_id=item_id, seller_id=seller_id, seller_nick=nick,
                        account=account, direction="me", role="observed",
                        text=text, fingerprint=fp, state="seen",
                        raw={
                            "unread": unread,
                            "ts": conv_ts,
                            "message_id": msg_id,
                            "source": source,
                        },
                        created_at=_iso_from_ms(conv_ts),
                    )
                    if added:
                        stats["conversations"] += 1
                    else:
                        stats["skipped"] += 1
                    continue

                last_ts = repo.chat_last_observed_ts(item_id, seller_id)
                if conv_ts and last_ts and conv_ts <= last_ts and not unread:
                    stats["skipped"] += 1
                    continue
                observed_before = repo.chat_observed_exists(item_id, seller_id)
                first_time = not observed_before
                # 首次见到这个会话：只有「我们主动联系过 + 消息很新」才算新回复，
                # 否则当历史基线入库（避免刚开启监听就把几天的旧消息全推一遍）。
                fresh_ms = 6 * 3600 * 1000
                is_recent = bool(conv_ts) and (int(time.time() * 1000) - conv_ts) <= fresh_ms
                notify = observed_before or (repo.item_has_sent_message(item_id) and is_recent)
                fp = hashlib.sha1(
                    f"im|{item_id}|{seller_id}|{msg_id or text}".encode("utf-8")
                ).hexdigest()
                new_id = repo.chat_message_add(
                    item_id=item_id, seller_id=seller_id, seller_nick=nick,
                    account=account, direction="seller", role="observed",
                    text=text, fingerprint=fp,
                    state=("new" if notify else "seen"),
                    raw={
                        "unread": unread,
                        "ts": conv_ts,
                        "message_id": msg_id,
                        "source": source,
                    },
                    created_at=_iso_from_ms(conv_ts),
                )
                stats["conversations"] += 1
                if first_time:
                    stats["baseline"] += 1
                if new_id and notify:
                    stats["new"] += 1
                if new_id and notify:
                    touched.append(conv)

            # 3) 有新回复且开着 AI 建议时，最多补全 1 个会话的上下文（多翻必被风控）
            if touched and stats["new"] and settings.get("chat_auto_reply_enabled", "1") == "1":
                conv = touched[0]
                # 像人一样停一下再打开，降低被判定为脚本的概率
                await asyncio.sleep(random.uniform(*self._deep_read_delay))
                try:
                    messages = await self.hub.read_im_conversation(
                        account, str(conv.get("item_id")), str(conv.get("seller_id"))
                    )
                except RiskControl as exc:
                    BUS.emit("warn", f"补全会话上下文触发风控，本轮停止：{exc}", contact=True)
                    messages = []
                except LoginRequired as exc:
                    BUS.emit("warn", f"补全会话上下文时登录态失效：{exc}", contact=True)
                    messages = []
                except Exception as exc:  # noqa: BLE001
                    stats["failed"] += 1
                    BUS.emit("warn", f"补全会话上下文失败：{exc}", contact=True)
                    messages = []
                # 历史消息只补库、不提醒：提醒已经在第 2 步按「最后一条」发过了。
                # 双方消息都要入库：只存卖家消息会让会话页看不到自己说过的话，
                # 也会让 AI 建议误以为自己还没回复过。
                for msg in messages:
                    direction = str(msg.get("direction") or "seller")
                    if direction not in ("seller", "me"):
                        direction = "seller"
                    text = _norm_chat_text(msg.get("text"))
                    if len(text) < 2:
                        continue
                    msg_id = str(msg.get("message_id") or "").strip()
                    msg_ts = self._int_or_zero(msg.get("ts"))
                    key = msg_id or (text if direction == "seller" else f"me:{text}")
                    fp = hashlib.sha1(
                        f"im|{conv.get('item_id')}|{conv.get('seller_id')}|{key}".encode("utf-8")
                    ).hexdigest()
                    repo.chat_message_add(
                        item_id=str(conv.get("item_id")), seller_id=str(conv.get("seller_id")),
                        seller_nick=str(conv.get("nick") or ""), account=account,
                        direction=direction, role="observed", text=text,
                        fingerprint=fp, state="seen",
                        raw={"ts": msg_ts, "message_id": msg_id, "source": "deep",
                             "direction": direction},
                        created_at=_iso_from_ms(msg_ts),
                    )

            if stats["new"]:
                unseen = repo.chat_unseen_count()
                BUS.emit("ok", f"监听到 {stats['new']} 条卖家新回复（累计未处理 {unseen} 条）",
                         contact=True)
                # 通知：只提醒，不带 AI 内容
                settings = repo.settings_all()
                title = f"闲鱼 · {stats['new']} 条新回复"
                body = f"有 {stats['new']} 条卖家新回复，去「会话」页查看。\n累计未处理 {unseen} 条。"
                try:
                    await send(title, body, settings)
                except Exception:  # noqa: BLE001
                    pass
            elif stats["baseline"]:
                BUS.emit(
                    "info",
                    f"监听会话：首次入库 {stats['baseline']} 个会话的历史消息（不提醒），"
                    f"之后的新回复才会推送",
                    contact=True,
                )
            elif stats["conversations"]:
                BUS.emit(
                    "info",
                    f"监听会话：检查 {stats['conversations']} 个会话，没有卖家新回复"
                    f"（跳过 {stats['skipped']} 个无变化）",
                    contact=True,
                )
            elif source == "none":
                BUS.emit("warn", "监听会话：没拿到会话列表，本地也没有可检查的会话", contact=True)
            return stats
        finally:
            if acquired:
                lock.release()
            self._monitoring = False

    @staticmethod
    def _int_or_zero(value: object) -> int:
        try:
            return max(0, int(value))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0

    def conversation_context(self, item_id: str, limit: int = 40) -> list[dict]:
        """合并监听到的双方消息 + 我方发送审计，按时间正序给 AI 看。"""
        rows: list[tuple[int, int, dict]] = []
        seq = 0
        observed_me_texts: set[str] = set()
        chat_rows = sorted(
            repo.chat_messages_for_item(item_id, limit=limit),
            key=lambda row: row.get("id") or 0,
        )
        for row in chat_rows:
            if row.get("role") not in ("observed", "sent"):
                continue
            if row.get("direction") == "me":
                observed_me_texts.add(_norm_chat_text(row.get("text")))
            raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
            try:
                ts = int(raw.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts <= 0:
                ts = _iso_to_ms(row.get("created_at"))
            rows.append((ts, seq, {
                "direction": row.get("direction"),
                "text": row.get("text"),
                "created_at": row.get("created_at") or "",
            }))
            seq += 1
        audit_rows = sorted(
            repo.messages_for_item(item_id, limit=limit),
            key=lambda row: row.get("id") or 0,
        )
        for row in audit_rows:
            if row.get("status") != "sent":
                continue
            # 通过本程序发出的消息，补全会话上下文时也会作为 direction=me 入库，
            # 按文本去重，避免 AI 看到同一句话两遍。
            if _norm_chat_text(row.get("text")) in observed_me_texts:
                continue
            rows.append((_iso_to_ms(row.get("created_at")), seq, {
                "direction": "me",
                "text": row.get("text"),
                "created_at": row.get("created_at") or "",
            }))
            seq += 1
        rows.sort(key=lambda item: (item[0], item[1]))
        return [entry for _, _, entry in rows[-limit:]]

    async def generate_suggestions(self, limit: int = 8) -> dict:
        """给 state=new 的卖家消息生成 AI 回复建议草稿（不发送）。"""
        init_db()
        settings = repo.settings_all()
        if settings.get("chat_auto_reply_enabled", "1") != "1":
            return {"skipped": True, "reason": "disabled"}
        pending = repo.chat_pending_observed(limit=limit)
        ok = fail = 0
        for row in pending:
            oid = row["id"]
            if repo.chat_has_suggestion_for(oid):
                repo.chat_mark_state(oid, "handled")
                continue
            item = repo.item_get(row["item_id"]) or {"title": row["item_id"], "price": None}
            conversation = self.conversation_context(row["item_id"], limit=40)
            text = await generate_reply_suggestion(
                item=item, conversation=conversation, settings=settings,
            )
            if text:
                repo.chat_message_add(
                    item_id=row["item_id"], seller_id=row["seller_id"],
                    seller_nick=row["seller_nick"], account=row["account"],
                    direction="me", role="suggestion", text=text,
                    state="draft", reply_to=oid, model=settings.get("llm_model", ""),
                )
                repo.chat_mark_state(oid, "handled")
                ok += 1
            else:
                fail += 1
            await asyncio.sleep(0.3)
        return {"generated": ok, "failed": fail}

    @staticmethod
    def _positive_int(value: object, default: int) -> int:
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------------ 自动发送开场白（写，默认关）
    async def auto_send_greetings(self) -> dict:
        """给高分/AI buy 且未联系过的商品生成开场白并发送。默认关。"""
        init_db()
        settings = repo.settings_all()
        if settings.get("chat_auto_send_enabled", "0") != "1":
            return {"skipped": True, "reason": "disabled"}
        if settings.get("contact_enabled") != "1":
            return {"skipped": True, "reason": "disabled"}
        if self._auto_sending:
            return {"skipped": True, "reason": "running"}
        if self._running or self._monitoring or self._sending:
            return {"skipped": True, "reason": "busy"}

        account = self._default_account()
        remaining = self._cooldown_left(account)
        if remaining > 0:
            return {"skipped": True, "reason": "cooldown", "cooldown_remaining": int(remaining)}

        # 每日限额：按今天 00:00 起统计 auto: 前缀的成功发送
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        daily_limit = self._positive_int(settings.get("chat_auto_send_daily_limit"), 10)
        used = repo.auto_send_count_since(today)
        if used >= daily_limit:
            return {"skipped": True, "reason": "daily_limit", "used": used, "limit": daily_limit}

        min_score = self._positive_int(settings.get("chat_auto_send_min_score"), 85)
        # 每轮只发 1 条：真正的发送间隔由调度器的 chat_auto_send_interval_sec 保证，
        # 不在 Pipeline 里 sleep 几分钟，避免阻塞其它任务。
        candidates = repo.auto_send_candidates(min_score, 1)
        if not candidates:
            return {"sent": 0, "candidates": 0}

        self._auto_sending = True
        stats = {"candidates": 1, "sent": 0, "failed": 0, "no_text": 0}
        try:
            row = candidates[0]
            item_id = row["item_id"]
            text = await generate_greeting(item=row, score=row, settings=settings)
            if not text:
                stats["no_text"] = 1
                return stats
            rid = f"auto:{item_id}"
            result = await self.send_message(item_id, text, request_id=rid, watch_id=row["watch_id"], auto=True)
            if result.get("ok"):
                stats["sent"] = 1
                BUS.emit("ok", f"自动开场白已发送：{(row.get('title') or '')[:20]}",
                         item=item_id, contact=True)
            else:
                stats["failed"] = 1
            return stats
        finally:
            self._auto_sending = False

    def _entry_from_score(self, row: dict) -> Optional[dict]:
        item = repo.item_get(row["item_id"])
        if item is None:
            return None
        detail = self._load_detail(item)
        seller = None
        seller_id = item.get("seller_id") or ""
        cached = repo.seller_get(seller_id) if seller_id else None
        if cached:
            seller = _merge_seller(None, cached)
        market = MarketStats(
            count=int(row.get("market_count") or 0),
            median=row.get("market_median"),
            p25=row.get("market_p25"),
            p75=row.get("market_p75"),
            minimum=row.get("market_min"),
            maximum=row.get("market_max"),
            spec_key=row.get("spec_key") or item.get("spec_key") or "",
            basis=row.get("market_basis") or "",
        )
        result = ScoreResult(
            score=int(row["score"]),
            verdict=row.get("verdict") or "",
            reasons=row.get("reasons_json") or [],
            flags=row.get("flags_json") or [],
            breakdown=row.get("breakdown_json") or {},
            market=market,
            spec_key=row.get("spec_key") or item.get("spec_key") or "",
            discount_pct=row.get("discount_pct"),
        )
        return {
            "item": item,
            "score": self._score_dict(result),
            "detail": detail,
            "seller": seller,
            "result": result,
        }


def _hours_since(stamp: Optional[str]) -> float:
    if not stamp:
        return 999.0
    try:
        seen = datetime.fromisoformat(str(stamp))
    except ValueError:
        return 999.0
    return max(0.0, (datetime.now() - seen).total_seconds() / 3600)


def _merge_seller(base: Optional[SellerInfo], cached: dict) -> SellerInfo:
    merged = SellerInfo(
        seller_id=cached["seller_id"],
        nick=cached.get("nick") or "",
        city=cached.get("city") or "",
        reg_days=cached.get("reg_days"),
        item_count=cached.get("item_count"),
        sold_count=cached.get("sold_count"),
        credit_level=cached.get("credit_level"),
        credit_text=cached.get("credit_text") or "",
        zhima=bool(cached.get("zhima")),
        real_name=bool(cached.get("real_name")),
        reply_ratio=cached.get("reply_ratio"),
        good_ratio=cached.get("good_ratio"),
        rate_total=cached.get("rate_total"),
        tags=cached.get("tags") or [],
    )
    profile = cached.get("profile") if isinstance(cached.get("profile"), dict) else {}
    if not profile and cached.get("profile_json"):
        try:
            profile = json.loads(cached["profile_json"])
        except (TypeError, json.JSONDecodeError):
            profile = {}
    if isinstance(profile, dict) and profile:
        merged.listings = profile.get("listings") or []
        merged.ratings = profile.get("ratings") or []
        merged.seller_rate = profile.get("seller_rate") or ""
        merged.buyer_rate = profile.get("buyer_rate") or ""
        merged.profile_summary = profile.get("summary") or ""
    if base:
        merged.nick = merged.nick or base.nick
        merged.city = merged.city or base.city
        merged.reg_days = base.reg_days or merged.reg_days
        merged.sold_count = base.sold_count or merged.sold_count
        merged.item_count = base.item_count or merged.item_count
        merged.reply_ratio = base.reply_ratio or merged.reply_ratio
        merged.good_ratio = base.good_ratio or merged.good_ratio
        merged.credit_level = base.credit_level or merged.credit_level
        merged.zhima = merged.zhima or base.zhima
        merged.real_name = merged.real_name or base.real_name
        merged.city = merged.city or base.city
        merged.tags = list(dict.fromkeys([*merged.tags, *base.tags]))
    return merged
