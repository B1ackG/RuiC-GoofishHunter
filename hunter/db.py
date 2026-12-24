"""SQLite 连接与建表。

设计要点：
- WAL + busy_timeout，让「采集写」和「网页读」不互相卡死；
- 所有价格存 float，同时保留原文，避免「¥1.2万」这类展示丢信息；
- 商品按 item_id 全局去重：同一件商品被多个关键词命中，只抓一次详情、只存一份。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from hunter.config import PATHS

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    profile_dir TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'unknown',   -- ok | expired | risk | unknown
    last_ok_at  TEXT,
    last_error  TEXT,
    -- 风控退避：连击次数越多，冷却越久（15m → 1h → 4h → 12h），重启后仍生效
    risk_strikes    INTEGER NOT NULL DEFAULT 0,
    risk_at         TEXT,
    cooldown_until  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watches (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    keyword       TEXT NOT NULL,
    account_id    INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    sort          TEXT NOT NULL DEFAULT 'newest',
    pages         INTEGER NOT NULL DEFAULT 2,
    page_size     INTEGER NOT NULL DEFAULT 30,
    personal_only INTEGER NOT NULL DEFAULT 1,
    free_shipping INTEGER NOT NULL DEFAULT 1,
    min_price     REAL,
    max_price     REAL,
    min_score     INTEGER NOT NULL DEFAULT 60,
    interval_sec  INTEGER NOT NULL DEFAULT 300,
    enabled       INTEGER NOT NULL DEFAULT 1,
    use_llm       INTEGER NOT NULL DEFAULT 1,
    notify        INTEGER NOT NULL DEFAULT 1,
    note          TEXT DEFAULT '',
    ai_criteria   TEXT DEFAULT '',
    created_at    TEXT NOT NULL,
    last_run_at   TEXT,
    next_run_at   TEXT
);

CREATE TABLE IF NOT EXISTS items (
    item_id        TEXT PRIMARY KEY,
    title          TEXT NOT NULL DEFAULT '',
    price          REAL,
    price_display  TEXT DEFAULT '',
    original_price REAL,
    area           TEXT DEFAULT '',
    seller_id      TEXT DEFAULT '',
    seller_nick    TEXT DEFAULT '',
    publish_at     TEXT,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    pics_json      TEXT DEFAULT '[]',
    tags_json      TEXT DEFAULT '[]',
    desc           TEXT DEFAULT '',
    labels_json    TEXT DEFAULT '{}',
    spec_key       TEXT DEFAULT '',
    want_cnt       INTEGER,
    browse_cnt     INTEGER,
    collect_cnt    INTEGER,
    transport_fee  REAL,
    status         TEXT DEFAULT '',
    -- 在售状态：sold_at 非空 = 已售/下架，默认不再出现在商品库里
    sold_at          TEXT,
    sold_reason      TEXT,
    sold_source      TEXT,      -- auto | manual
    status_checked_at TEXT,
    detail_json    TEXT,
    detail_at      TEXT,
    link           TEXT DEFAULT '',
    feedback       TEXT,           -- good | bad | deal | null
    feedback_note  TEXT,
    feedback_at    TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id  TEXT NOT NULL,
    watch_id INTEGER,
    price    REAL NOT NULL,
    want_cnt INTEGER,
    seen_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap_item ON snapshots(item_id, seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_snap_watch ON snapshots(watch_id, seen_at DESC);

CREATE TABLE IF NOT EXISTS scores (
    item_id        TEXT NOT NULL,
    watch_id       INTEGER NOT NULL,
    score          INTEGER NOT NULL,
    verdict        TEXT NOT NULL,
    market_median  REAL,
    market_p25     REAL,
    -- 手动复核/AI prompt 需要完整市场口径，不能只存中位价
    market_p75     REAL,
    market_min     REAL,
    market_max     REAL,
    market_basis   TEXT DEFAULT '',
    market_count   INTEGER DEFAULT 0,
    discount_pct   REAL,
    spec_key       TEXT DEFAULT '',
    breakdown_json TEXT DEFAULT '{}',
    flags_json     TEXT DEFAULT '[]',
    reasons_json   TEXT DEFAULT '[]',
    match_state    TEXT DEFAULT 'ok',       -- ok | absent | conflict | miss
    llm_json       TEXT,
    -- AI 复核派生列：llm_ai_score 存并进总分的加减分
    llm_error      TEXT DEFAULT '',
    llm_verdict    TEXT,                    -- 旧结论残留，不再参与排序
    llm_confidence REAL,
    llm_ai_score   INTEGER,                 -- ai_delta，可空
    llm_stale      INTEGER NOT NULL DEFAULT 0,  -- 1 = 输入已变，复核过期
    llm_at         TEXT,
    llm_input_hash TEXT DEFAULT '',         -- 仅审计，不参与失效判断
    scored_at      TEXT NOT NULL,
    PRIMARY KEY (item_id, watch_id)
);
CREATE INDEX IF NOT EXISTS idx_scores_watch ON scores(watch_id, score DESC);
-- idx_scores_llm 放在 _migrate 里建：老库执行 SCHEMA 时还没有 llm_stale 列

CREATE TABLE IF NOT EXISTS sellers (
    seller_id    TEXT PRIMARY KEY,
    nick         TEXT DEFAULT '',
    city         TEXT DEFAULT '',
    reg_days     INTEGER,
    item_count   INTEGER,
    sold_count   INTEGER,
    credit_level INTEGER,
    credit_text  TEXT DEFAULT '',
    zhima        INTEGER DEFAULT 0,
    real_name    INTEGER DEFAULT 0,
    reply_ratio  REAL,
    good_ratio   REAL,
    rate_total   INTEGER,
    tags_json    TEXT DEFAULT '[]',
    raw_json     TEXT,
    profile_json TEXT,
    profile_at   TEXT,
    fetched_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      TEXT NOT NULL,
    watch_id     INTEGER,
    price        REAL,
    score        INTEGER,
    channel      TEXT DEFAULT '',
    ok           INTEGER DEFAULT 0,
    payload_json TEXT DEFAULT '{}',
    created_at   TEXT NOT NULL,
    UNIQUE(item_id, watch_id, price)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id    INTEGER,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    found       INTEGER DEFAULT 0,
    new_items   INTEGER DEFAULT 0,
    scored      INTEGER DEFAULT 0,
    alerted     INTEGER DEFAULT 0,
    status      TEXT DEFAULT 'running',   -- running | ok | error | risk | login
    error       TEXT,
    stats_json  TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_runs_watch ON runs(watch_id, started_at DESC);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 手动「复核在售」的用量流水：用来做每日预算，避免连着点几百条详情
CREATE TABLE IF NOT EXISTS recheck_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account    TEXT NOT NULL DEFAULT '',
    items      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recheck_created ON recheck_events(created_at DESC);

-- 页面访问预算：按账号 + 自然日记账。
-- 风控看的是「一天打开了多少页」，不是「每条间隔多久」；间隔只决定节奏，预算决定总量。
CREATE TABLE IF NOT EXISTS page_access (
    day     TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    kind    TEXT NOT NULL,               -- search | detail | seller
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, account, kind)
);

-- 评分队列：把「待评分」从每轮现算变成可断点的队列。
-- 冷却恢复后也只按每轮额度继续，不会把积压一次性补回来（雪球的直接解药）。
CREATE TABLE IF NOT EXISTS score_queue (
    item_id     TEXT NOT NULL,
    watch_id    INTEGER NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 0,
    state       TEXT NOT NULL DEFAULT 'pending',   -- pending | done | skipped
    attempts    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT DEFAULT '',
    enqueued_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (item_id, watch_id)
);
CREATE INDEX IF NOT EXISTS idx_queue_pick
    ON score_queue(watch_id, state, priority DESC, enqueued_at);

-- 卖家回复对话：用户把闲鱼聊天里的回复粘进来，AI 结合上下文重新判断
CREATE TABLE IF NOT EXISTS ai_followups (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      TEXT NOT NULL,
    watch_id     INTEGER,
    role         TEXT NOT NULL,          -- seller | ai
    text         TEXT NOT NULL DEFAULT '',
    payload_json TEXT DEFAULT '{}',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_followup_item
    ON ai_followups(item_id, watch_id, created_at);

-- 发给卖家的审计：这是本项目唯一的写操作，每次尝试都留痕
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT,
    item_id     TEXT NOT NULL,
    account     TEXT NOT NULL DEFAULT '',
    seller_id   TEXT DEFAULT '',
    seller_nick TEXT DEFAULT '',
    text        TEXT NOT NULL,
    status      TEXT NOT NULL,          -- sent | unconfirmed | failed | blocked
    reason      TEXT DEFAULT '',        -- disabled|busy|item_missing|no_seller|login|risk|
                                        -- no_input|click_failed|readback_failed|timeout|duplicate
    chat_url    TEXT DEFAULT '',
    mode        TEXT DEFAULT '',        -- mobile | desktop
    waited_ms   INTEGER DEFAULT 0,
    screenshot  TEXT DEFAULT '',
    raw_json    TEXT DEFAULT '{}',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_item ON messages(item_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at DESC);
-- SQLite 的唯一索引允许多个 NULL，所以不用部分索引
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_req ON messages(request_id);

-- 只存去重和额度所需信息，清理聊天内容时保留。
CREATE TABLE IF NOT EXISTS send_ledger (
    request_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_item ON send_ledger(item_id);
CREATE INDEX IF NOT EXISTS ledger_time ON send_ledger(created_at);
CREATE TRIGGER IF NOT EXISTS record_send AFTER INSERT ON messages
BEGIN
    INSERT INTO send_ledger VALUES (
        COALESCE(NEW.request_id, 'legacy:' || NEW.id), NEW.item_id, NEW.status, NEW.created_at
    ) ON CONFLICT(request_id) DO UPDATE SET status=excluded.status
      WHERE send_ledger.status='pending' AND send_ledger.item_id=excluded.item_id;
END;

-- 会话消息：监听到的卖家回复 + AI 生成的回复建议草稿。
-- 这是「读」的产物，只有 suggestion 被人工采纳时才会走 messages 表真正发送。
-- fingerprint 用于去重：同一条对方消息只入库一次，避免每轮监听重复提醒。
CREATE TABLE IF NOT EXISTS chat_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      TEXT DEFAULT '',
    seller_id    TEXT DEFAULT '',
    seller_nick  TEXT DEFAULT '',
    account      TEXT DEFAULT '',
    direction    TEXT NOT NULL DEFAULT 'seller',  -- seller | me | system
    role         TEXT NOT NULL DEFAULT 'observed', -- observed | suggestion
    text         TEXT NOT NULL DEFAULT '',
    fingerprint  TEXT NOT NULL DEFAULT '',
    -- observed：new | seen | handled；suggestion：draft | accepted | dismissed
    state        TEXT NOT NULL DEFAULT 'new',
    reply_to     INTEGER,               -- suggestion 指向的 observed 消息 id
    model        TEXT DEFAULT '',
    raw_json     TEXT DEFAULT '{}',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_item ON chat_messages(item_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_state ON chat_messages(role, state, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_fp ON chat_messages(fingerprint);
"""

DEFAULT_SETTINGS = {
    "notify_channels": "",          # 逗号分隔：desktop,ntfy,bark,telegram,webhook,wecom
    "ntfy_url": "",
    "bark_url": "",
    "telegram_token": "",
    "telegram_chat": "",
    "webhook_url": "",
    "wecom_url": "",
    "quiet_hours": "23:30-08:00",   # 静默时段，只收不发（日报除外）
    "llm_enabled": "1",
    "llm_auto": "0",                # 0=纯手动（详情里单条复核），1=闲时自动复核全部未复核商品（过期结论留手动）
    "llm_base_url": "https://api.deepseek.com",
    "llm_model": "deepseek-flash",
    "llm_api_key": "",
    "llm_top_n": "8",               # 每次闲时最多让 LLM 复核 N 个（全部复核按批排队）
    "llm_competitor_n": "6",        # prompt 里带几条同规格竞品（1-8）
    "llm_vision_enabled": "1",      # 是否把商品实拍图一起发给多模态模型
    "llm_max_images": "3",          # 每次最多带几张图（0-5）
    "search_enabled": "1",          # AI 没给出一手价时，是否联网查公开报价
    "search_provider": "deepseek",  # deepseek | bocha | tavily | serper
    "search_api_key": "",           # 仅 bocha/tavily/serper 需要；deepseek 复用 llm_api_key
    "search_max_results": "5",      # 每次搜几条结果（1-8）
    "digest_enabled": "1",
    "min_samples": "4",             # 市场统计最少样本数
    "per_round_details": "12",      # 单轮最多抓几条详情（评分队列的每次消费额度）
    "status_check_budget": "8",     # 每轮最多复核多少条在售状态
    "status_check_ttl_hours": "12", # 同一条商品多久之后才重新复核
    "recheck_batch_limit": "15",    # 手动「复核在售」单批上限
    "recheck_daily_budget": "60",   # 手动「复核在售」每日总条数上限
    "contact_enabled": "0",         # 给卖家发消息的总开关（写操作，默认关）
    "contact_pace_sec": "4",        # 点击发送前的软节流（秒）
    "contact_desktop_fallback": "0",# 移动端 H5 不可用时，是否允许拉起可见桌面窗
    "contact_max_len": "500",       # 单条话术上限
    "seller_profile_pages": "2",    # AI 复核前补卖家在售/评价，最多翻几页
    "seller_profile_ttl_hours": "24",
    "seller_profile_budget": "8",   # 每次闲时复核最多补几个卖家画像
    # --- 会话：监听默认开（只读），任何真实发送默认关 ---
    "chat_monitor_enabled": "1",    # 监听卖家回复的总开关（只读，默认开）
    "chat_monitor_interval_sec": "300",  # 监听周期（秒）
    "chat_monitor_max_conversations": "10",  # 每轮最多翻几个会话
    "chat_monitor_lookback_hours": "72",     # 只关心里这段时间内的会话
    "chat_auto_reply_enabled": "1", # AI 回复建议自动生成（只读草稿，默认开）
    "chat_auto_send_enabled": "0",  # 【写】自动给高分商品发开场白（默认关）
    "chat_auto_send_min_score": "85",      # 触发自动发送的最低合成分
    "chat_auto_send_daily_limit": "10",    # 每天最多自动发几条
    "chat_auto_send_interval_sec": "300",  # 两条自动发送之间的最小间隔
    "chat_auto_reply_send_enabled": "0",   # 【写】采纳建议后是否允许程序代发（默认关）
    "chat_greeting_template": "",   # 固定话术模板；非空时自动发送优先用它，不调 AI
    "chat_reply_style": "",         # 回复风格偏好（写进 AI prompt）
}


def connect(path: str | None = None) -> sqlite3.Connection:
    PATHS.ensure()
    conn = sqlite3.connect(path or str(PATHS.db), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """轻量迁移：只补缺失的列，已有数据不动。"""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _backfill_sold_status(conn: sqlite3.Connection) -> int:
    """老数据里状态已经是「卖掉了」但 sold_at 为空的，一次性补上已售标记。

    只跑一次：之后用户手动恢复在售，不会被每次启动重新标回去。
    """
    done = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'sold_status_backfill_v1'"
    ).fetchone()
    if done:
        return 0
    cursor = conn.execute(
        """UPDATE items
              SET sold_at = COALESCE(sold_at, status_checked_at,
                                     strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')),
                  sold_reason = COALESCE(sold_reason, '已售出'),
                  sold_source = COALESCE(sold_source, 'auto')
            WHERE sold_at IS NULL
              AND (status LIKE '%卖掉了%' OR status LIKE '%卖掉%'
                   OR status LIKE '%已售罄%' OR status LIKE '%售罄%')"""
    )
    conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('sold_status_backfill_v1', '1')"
    )
    return int(cursor.rowcount)


def _migrate(conn: sqlite3.Connection) -> None:
    """v0.1 早期版本的告警表按分数去重，会导致每次分数微调都重复推送。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(alerts)")}
    if columns and "price" not in columns:
        conn.executescript(
            """
            ALTER TABLE alerts RENAME TO alerts_legacy;
            CREATE TABLE alerts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id      TEXT NOT NULL,
                watch_id     INTEGER,
                price        REAL,
                score        INTEGER,
                channel      TEXT DEFAULT '',
                ok           INTEGER DEFAULT 0,
                payload_json TEXT DEFAULT '{}',
                created_at   TEXT NOT NULL,
                UNIQUE(item_id, watch_id, price)
            );
            INSERT INTO alerts(item_id, watch_id, score, channel, ok, payload_json, created_at)
                SELECT item_id, watch_id, score, channel, ok, payload_json, created_at
                FROM alerts_legacy;
            DROP TABLE alerts_legacy;
            """
        )

    _add_columns(conn, "alerts", {
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "due_at": "TEXT",
        "failed_channels": "TEXT NOT NULL DEFAULT ''",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS alerts_due ON alerts(due_at) WHERE ok=0")

    # 在售状态复核（v0.2）：老库里 items 没有这几列，补上之后默认都算「在售」。
    _add_columns(
        conn,
        "items",
        {
            "sold_at": "TEXT",
            "sold_reason": "TEXT",
            "sold_source": "TEXT",
            "status_checked_at": "TEXT",
        },
    )
    # 索引必须放在补列之后：老库执行 SCHEMA 时还没有 sold_at 这一列
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_sold ON items(sold_at)")

    # 风控退避（v0.4）：冷却时长与连击次数落库，重启后不重置
    _add_columns(
        conn,
        "accounts",
        {
            "risk_strikes": "INTEGER NOT NULL DEFAULT 0",
            "risk_at": "TEXT",
            "cooldown_until": "TEXT",
        },
    )

    # 「已成交」反馈从 v0.2 起等同于不在售：存量只补一次，已经有 sold_at 的不动
    conn.execute(
        """UPDATE items
              SET sold_at = COALESCE(sold_at, feedback_at,
                                     strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')),
                  sold_reason = COALESCE(sold_reason, '已成交'),
                  sold_source = COALESCE(sold_source, 'feedback')
            WHERE feedback = 'deal' AND sold_at IS NULL"""
    )
    _backfill_sold_status(conn)

    # AI 复核 v2：市场口径与结论派生列。老库补列后，先用 llm_json 回填，再按 prompt 版本作废旧结论。
    _add_columns(
        conn,
        "scores",
        {
            "market_p75": "REAL",
            "market_min": "REAL",
            "market_max": "REAL",
            "market_basis": "TEXT DEFAULT ''",
            "llm_error": "TEXT DEFAULT ''",
            "llm_verdict": "TEXT",
            "llm_confidence": "REAL",
            "llm_ai_score": "INTEGER",
            "llm_stale": "INTEGER NOT NULL DEFAULT 0",
            "llm_at": "TEXT",
            "llm_input_hash": "TEXT DEFAULT ''",
            "match_state": "TEXT DEFAULT 'ok'",
        },
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scores_llm "
        "ON scores(watch_id, llm_stale, llm_verdict, llm_ai_score DESC)"
    )
    # 只回填一次：已经有派生值的行不动，避免每次启动覆盖人工修正
    conn.execute(
        """UPDATE scores
              SET llm_verdict    = json_extract(llm_json, '$.verdict'),
                  llm_confidence = json_extract(llm_json, '$.confidence'),
                  llm_ai_score   = CAST(json_extract(llm_json, '$.ai_score') AS INTEGER),
                  llm_at         = COALESCE(llm_at, scored_at)
            WHERE llm_json IS NOT NULL AND json_valid(llm_json) AND llm_verdict IS NULL
              AND json_extract(llm_json, '$.verdict') IN ('buy', 'watch', 'skip')"""
    )
    conn.execute(
        """UPDATE scores
              SET llm_error = json_extract(llm_json, '$.error')
            WHERE llm_json IS NOT NULL AND json_valid(llm_json)
              AND COALESCE(llm_error, '') = ''
              AND json_extract(llm_json, '$.error') IS NOT NULL"""
    )
    _add_columns(conn, "watches", {"ai_criteria": "TEXT DEFAULT ''"})
    _add_columns(
        conn,
        "sellers",
        {
            "profile_json": "TEXT",
            "profile_at": "TEXT",
        },
    )

    # 函数内 import：避免 db -> llm -> httpx 的模块加载链拖慢 CLI 启动
    from hunter.scoring.llm import PROMPT_VERSION

    # 只在「prompt 版本切换」的那一次作废旧结论。
    # 不能每次启动都跑：刚写入但没带 prompt_version 的结论会被误标。
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'llm_prompt_version'"
    ).fetchone()
    migrated_version = (row["value"] if row else "") or ""
    if migrated_version != PROMPT_VERSION:
        conn.execute(
            """UPDATE scores
                  SET llm_stale = 1
                WHERE llm_json IS NOT NULL AND json_valid(llm_json)
                  AND COALESCE(json_extract(llm_json, '$.prompt_version'), '') <> ?""",
            (PROMPT_VERSION,),
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('llm_prompt_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (PROMPT_VERSION,),
        )

    _backfill_retail_prices(conn)


def _backfill_retail_prices(conn: sqlite3.Connection) -> int:
    """把旧结论里「只写在口径文字里的价格」补成数字字段。

    早期模型有时把「日常售价约199元」写在 retail_price_basis，却把 retail_price
    留空，商品库因此不显示一手价。这里只跑一次：能从口径里提取到价格就补齐
    retail_* 字段，并按同一套档位修正 ai_score；提取不到就原样保留。
    """
    done = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'retail_backfill_v1'"
    ).fetchone()
    if done:
        return 0

    # 函数内 import：避免 db 启动时就拖进打分模块
    from hunter.scoring import retail

    rows = conn.execute(
        """SELECT s.item_id, s.watch_id, s.llm_json, i.price
             FROM scores s
             JOIN items i ON i.item_id = s.item_id
            WHERE s.llm_json IS NOT NULL AND json_valid(s.llm_json)
              AND json_extract(s.llm_json, '$.retail_price') IS NULL
              AND COALESCE(json_extract(s.llm_json, '$.retail_price_basis'), '') <> ''"""
    ).fetchall()

    changed = 0
    for row in rows:
        try:
            payload = json.loads(row["llm_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        info = retail.annotate(payload, row["price"])
        if info.get("retail_price") is None:
            continue
        payload.update(info)
        base = payload.get("ai_score_base")
        if base is None:
            base = payload.get("ai_score")
            if base is not None:
                payload["ai_score_base"] = base
        try:
            score = int(base) if base is not None else None
        except (TypeError, ValueError):
            score = None
        if score is not None:
            bonus = info.get("retail_bonus") or 0
            if bonus:
                payload["ai_score"] = int(max(0, min(100, score + bonus)))
        conn.execute(
            """UPDATE scores
                  SET llm_json = ?, llm_ai_score = COALESCE(?, llm_ai_score)
                WHERE item_id = ? AND watch_id = ?""",
            (json.dumps(payload, ensure_ascii=False), payload.get("ai_score"),
             row["item_id"], row["watch_id"]),
        )
        changed += 1

    conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('retail_backfill_v1', '1')"
    )
    return changed


def _migrate_search_provider(conn: sqlite3.Connection) -> None:
    """联网查价默认改用 DeepSeek 官方搜索：旧库从没配过搜索 Key 的，切到 deepseek。

    只跑一次：用户以后显式选回博查/Tavily/Serper 时，不会被每次启动改掉。
    """
    done = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'search_provider_migrated_v1'"
    ).fetchone()
    if done:
        return
    key_row = conn.execute(
        "SELECT value FROM settings WHERE key = 'search_api_key'"
    ).fetchone()
    has_search_key = bool(key_row and key_row["value"]) or bool(
        os.getenv("HUNTER_SEARCH_API_KEY")
    )
    if not has_search_key:
        conn.execute(
            "UPDATE settings SET value = 'deepseek' WHERE key = 'search_provider' "
            "AND value IN ('bocha', 'tavily', 'serper')"
        )
    conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) "
        "VALUES ('search_provider_migrated_v1', '1')"
    )


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value)
            )
        _migrate_search_provider(conn)
        if not conn.execute("SELECT 1 FROM settings WHERE key='ledger_backfill_v1'").fetchone():
            conn.execute("""INSERT OR IGNORE INTO send_ledger
                SELECT COALESCE(request_id, 'legacy:' || id), item_id, status, created_at FROM messages""")
            conn.execute("INSERT OR IGNORE INTO settings VALUES ('ledger_backfill_v1','1')")
        # 预算只关心今天，留两周足够排查「上周三为什么被风控」
        conn.execute(
            "DELETE FROM page_access WHERE day < date('now', '-14 day')"
        )
