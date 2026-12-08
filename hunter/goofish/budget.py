"""页面访问预算：给「打开一个页面」这件事装上水表。

风控真正看的是「单位时间内打开了多少页面」。间隔只决定节奏（多快），
预算决定总量（一天一共多少）——后者才决定「量一大就炸」能不能被挡住。

三条口径：

1. **分类独立**：`search` / `detail` / `seller` 各有一本账。详情页最贵（整页导航），
   卖家主页最便宜但也最容易被当成爬取，所以分开限。
2. **预扣制**：导航之前先扣，失败了也不退。宁可少做一次，不要因为异常漏算——
   漏算的那次仍然打了网关，只是账本没记，这比少做危险得多。
3. **落库**：按账号 + 本地自然日计数，进程重启不清零，CLI 和服务共用同一本账。

预算用完不是错误：抛 `BudgetExhausted`，调用方优雅收尾，把剩下的留到下一天。
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from hunter.config import RUNTIME
from hunter.db import db
from hunter.goofish.errors import BudgetExhausted

KINDS = ("search", "detail", "seller")

_LIMIT_ATTR = {
    "search": "daily_search_budget",
    "detail": "daily_detail_budget",
    "seller": "daily_seller_budget",
}


def today() -> str:
    """本地自然日，不用 SQLite 的 UTC 日期——北京时间凌晨会被算成前一天。"""
    return date.today().isoformat()


def daily_limit(kind: str, override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    return max(1, int(getattr(RUNTIME, _LIMIT_ATTR.get(kind, ""), 1) or 1))


def used_today(kind: str, account: str = "") -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT count FROM page_access WHERE day = ? AND account = ? AND kind = ?",
            (today(), account, kind),
        ).fetchone()
    return int(row["count"]) if row else 0


def remaining(kind: str, account: str = "", *, limit: int | None = None) -> int:
    return max(0, daily_limit(kind, limit) - used_today(kind, account))


def reserve(kind: str, account: str = "", *, limit: int | None = None) -> None:
    """导航前先记账。配额用尽抛 BudgetExhausted。

    记账本身坏掉（表还没建、库被锁）时放行而不是拦死：预算是保护措施，
    不该成为新的故障点。真正的兜底是 api 层的调用间隔和风控退避。
    """
    cap = daily_limit(kind, limit)
    day = today()
    try:
        with db() as conn:
            cursor = conn.execute(
                """INSERT INTO page_access(day, account, kind, count) VALUES (?, ?, ?, 1)
                   ON CONFLICT(day, account, kind) DO UPDATE SET count = count + 1
                   WHERE count < ?""",
                (day, account, kind, cap),
            )
            if int(cursor.rowcount or 0) == 0:
                used = used_today(kind, account)
                raise BudgetExhausted(kind, used, cap)
    except BudgetExhausted:
        raise
    except sqlite3.Error:
        return


def snapshot(account: str = "") -> dict[str, dict]:
    """给界面用的今日用量：每个分类的已用 / 上限。"""
    return {
        kind: {"used": used_today(kind, account), "limit": daily_limit(kind)}
        for kind in KINDS
    }


def reset_today(kind: str, account: str = "") -> None:
    """只给测试和「我就是要重来一次」的场景用，正常流程不会调。"""
    with db() as conn:
        conn.execute(
            "DELETE FROM page_access WHERE day = ? AND account = ? AND kind = ?",
            (today(), account, kind),
        )


def prune(days: int = 14) -> int:
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with db() as conn:
        cursor = conn.execute("DELETE FROM page_access WHERE day < ?", (cutoff,))
        return int(cursor.rowcount or 0)
