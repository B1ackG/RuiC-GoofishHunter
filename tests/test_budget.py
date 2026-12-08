"""页面预算：给「打开一个页面」这件事装上水表。

风控看的是「一天打开了多少页」，不是「每条间隔多久」。这些用例锁住三件事：
配额到了就停、三类页面各记各的账、第二天自动归零。
"""
from datetime import date, timedelta

import pytest

from hunter.db import db
from hunter.goofish import budget
from hunter.goofish.errors import BudgetExhausted


def test_reserve_stops_at_daily_limit(fresh_db):
    for _ in range(3):
        budget.reserve("detail", "default", limit=3)
    assert budget.used_today("detail", "default") == 3
    assert budget.remaining("detail", "default", limit=3) == 0

    with pytest.raises(BudgetExhausted) as info:
        budget.reserve("detail", "default", limit=3)
    assert info.value.kind == "detail"
    assert "详情页" in str(info.value)
    # 用尽之后不能再记账，否则「明天」会凭空少掉额度
    assert budget.used_today("detail", "default") == 3


def test_kinds_are_budgeted_separately(fresh_db):
    budget.reserve("search", "default", limit=1)
    with pytest.raises(BudgetExhausted):
        budget.reserve("search", "default", limit=1)

    # 搜索用完了不该影响详情：两类页面的风险权重不一样
    budget.reserve("detail", "default", limit=1)
    assert budget.used_today("search", "default") == 1
    assert budget.used_today("detail", "default") == 1


def test_accounts_are_budgeted_separately(fresh_db):
    budget.reserve("detail", "acc-a", limit=1)
    budget.reserve("detail", "acc-b", limit=1)
    assert budget.used_today("detail", "acc-a") == 1
    assert budget.used_today("detail", "acc-b") == 1


def test_budget_resets_on_a_new_day(fresh_db):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO page_access(day, account, kind, count) VALUES (?, ?, ?, ?)",
            (yesterday, "default", "detail", 99),
        )
    assert budget.used_today("detail", "default") == 0
    budget.reserve("detail", "default", limit=1)
    assert budget.used_today("detail", "default") == 1


def test_snapshot_lists_every_kind(fresh_db):
    budget.reserve("seller", "default", limit=5)
    snap = budget.snapshot("default")
    assert set(snap) == {"search", "detail", "seller"}
    assert snap["seller"]["used"] == 1
    assert snap["seller"]["limit"] >= 1
    assert snap["detail"]["used"] == 0


def test_prune_drops_only_old_ledgers(fresh_db):
    old = (date.today() - timedelta(days=30)).isoformat()
    today = date.today().isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO page_access(day, account, kind, count) VALUES (?, ?, 'detail', 5)",
            (old, "default"),
        )
    budget.reserve("detail", "default", limit=10)
    assert budget.prune(days=14) == 1
    with db() as conn:
        days = {row["day"] for row in conn.execute("SELECT day FROM page_access")}
    assert days == {today}
