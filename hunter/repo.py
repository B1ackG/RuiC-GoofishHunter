"""数据读写：所有 SQL 收在这里，上层只认这些函数。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from hunter.db import db
from hunter.models import (
    ItemCard,
    ItemDetail,
    MarketStats,
    ScoreResult,
    SellerInfo,
    Watch,
    now_iso,
)
from hunter.scoring.rules import attributes_hit


# --------------------------------------------------------------------------- 设置
def settings_all() -> dict[str, str]:
    with db() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}


def settings_get(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def settings_set(values: dict[str, Any]) -> None:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for key, value in values.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, "" if value is None else str(value)),
            )
        conn.execute("COMMIT")


# --------------------------------------------------------------------------- 账号
def accounts_list() -> list[dict]:
    with db() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM accounts ORDER BY id")]


def account_get(account_id: int) -> Optional[dict]:
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return dict(row) if row else None


def account_ensure(name: str) -> dict:
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
        if row:
            return dict(row)
        conn.execute(
            "INSERT INTO accounts(name, profile_dir, status, created_at) VALUES (?, ?, 'unknown', ?)",
            (name, name, now_iso()),
        )
        row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
        return dict(row)


def account_get_by_name(name: str) -> Optional[dict]:
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


def account_set_status(account_id: int, status: str, error: str | None = None) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET status = ?, last_error = ?, last_ok_at = CASE WHEN ? = 'ok' "
            "THEN ? ELSE last_ok_at END WHERE id = ?",
            (status, error, status, now_iso(), account_id),
        )


# 风控退避：第 1/2/3/4 次分别冷却 15 分钟 / 1 小时 / 4 小时 / 12 小时
RISK_BACKOFF_MAX_SEC = 12 * 3600


def account_risk_bump(name: str, *, base_sec: int = 900) -> tuple[int, int]:
    """记一次风控，按连击次数返回 (冷却秒数, 累计次数)，并把截止时间落库。"""
    with db() as conn:
        row = conn.execute(
            "SELECT id, risk_strikes FROM accounts WHERE name = ?", (name,)
        ).fetchone()
        strikes = int((row["risk_strikes"] if row else 0) or 0) + 1
        seconds = min(base_sec * (4 ** (strikes - 1)), RISK_BACKOFF_MAX_SEC)
        until = (datetime.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        if row:
            conn.execute(
                "UPDATE accounts SET risk_strikes = ?, risk_at = ?, cooldown_until = ?, "
                "status = 'risk' WHERE name = ?",
                (strikes, now_iso(), until, name),
            )
        else:
            conn.execute(
                "INSERT INTO accounts(name, profile_dir, status, risk_strikes, risk_at, "
                "cooldown_until, created_at) VALUES (?, ?, 'risk', ?, ?, ?, ?)",
                (name, name, strikes, now_iso(), until, now_iso()),
            )
    return seconds, strikes


def account_risk_clear(name: str) -> None:
    """成功跑完一轮 / 一次复核后清零，避免历史连击一直放大冷却。"""
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET risk_strikes = 0, risk_at = NULL, cooldown_until = NULL "
            "WHERE name = ?",
            (name,),
        )


def account_cooldown_remaining(name: str) -> int:
    """库里记录的剩余冷却秒数（0 表示已过期或没冷却），用于重启后恢复。"""
    with db() as conn:
        row = conn.execute(
            "SELECT cooldown_until FROM accounts WHERE name = ?", (name,)
        ).fetchone()
    if not row or not row["cooldown_until"]:
        return 0
    try:
        until = datetime.fromisoformat(str(row["cooldown_until"]))
    except ValueError:
        return 0
    return max(0, int((until - datetime.now()).total_seconds()))


def restore_runtime_cooldowns(start_cooldown) -> int:
    """把库里还没过期的冷却写回运行时。已过期的不加时，返回恢复了几个账号。"""
    restored = 0
    for account in accounts_list():
        remaining = account_cooldown_remaining(account["name"])
        if remaining <= 0:
            continue
        start_cooldown(account["name"], remaining)
        restored += 1
    return restored


def watches_postpone_account(account: str, seconds: int) -> int:
    """把该账号下关注的 next_run_at 推到至少 now+seconds，避免冷却期内反复到期。"""
    seconds = max(0, int(seconds))
    if seconds <= 0:
        return 0
    until = (datetime.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    row = account_get_by_name(account)
    account_id = int(row["id"]) if row else None
    accounts = accounts_list()
    is_default = bool(accounts) and accounts[0]["name"] == account
    with db() as conn:
        if is_default:
            cursor = conn.execute(
                """UPDATE watches SET next_run_at = ?
                   WHERE enabled = 1
                     AND (account_id IS NULL OR account_id = ?)
                     AND (next_run_at IS NULL OR next_run_at < ?)""",
                (until, account_id, until),
            )
        elif account_id is not None:
            cursor = conn.execute(
                """UPDATE watches SET next_run_at = ?
                   WHERE enabled = 1 AND account_id = ?
                     AND (next_run_at IS NULL OR next_run_at < ?)""",
                (until, account_id, until),
            )
        else:
            return 0
        return int(cursor.rowcount or 0)


def recheck_add(account: str, items: int) -> None:
    if items <= 0:
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO recheck_events(account, items, created_at) VALUES (?, ?, ?)",
            (account, int(items), now_iso()),
        )


def recheck_used_today(account: str = "") -> int:
    """今天已经手动复核了多少条；account 为空则统计全部。"""
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    sql = "SELECT COALESCE(SUM(items), 0) AS n FROM recheck_events WHERE created_at >= ?"
    params: list[Any] = [start]
    if account:
        sql += " AND account = ?"
        params.append(account)
    with db() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["n"] if row else 0)


# --------------------------------------------------------------------------- 关注
def watch_create(watch: Watch) -> Watch:
    with db() as conn:
        cursor = conn.execute(
            """INSERT INTO watches(name, keyword, account_id, sort, pages, page_size,
                personal_only, free_shipping, min_price, max_price, min_score, interval_sec,
                enabled, use_llm, notify, note, ai_criteria, created_at, next_run_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                watch.name, watch.keyword, watch.account_id, watch.sort, watch.pages,
                watch.page_size, int(watch.personal_only), int(watch.free_shipping),
                watch.min_price, watch.max_price, watch.min_score, watch.interval_sec,
                int(watch.enabled), int(watch.use_llm), int(watch.notify), watch.note,
                watch.ai_criteria, watch.created_at, now_iso(),
            ),
        )
        watch.id = cursor.lastrowid
    return watch


def watch_list() -> list[Watch]:
    with db() as conn:
        return [Watch.from_row(row) for row in conn.execute("SELECT * FROM watches ORDER BY id")]


def watch_get(watch_id: int) -> Optional[Watch]:
    with db() as conn:
        row = conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
    return Watch.from_row(row) if row else None


WATCH_UPDATABLE = {
    "name", "keyword", "account_id", "sort", "pages", "page_size", "personal_only",
    "free_shipping", "min_price", "max_price", "min_score", "interval_sec", "enabled",
    "use_llm", "notify", "note", "ai_criteria",
}


def watch_update(watch_id: int, fields: dict[str, Any]) -> None:
    payload = {k: v for k, v in fields.items() if k in WATCH_UPDATABLE}
    if not payload:
        return
    for key in ("personal_only", "free_shipping", "enabled", "use_llm", "notify"):
        if key in payload:
            payload[key] = int(bool(payload[key]))
    columns = ", ".join(f"{key} = ?" for key in payload)
    with db() as conn:
        stale_llm = False
        if "ai_criteria" in payload:
            old = conn.execute(
                "SELECT ai_criteria FROM watches WHERE id = ?", (watch_id,)
            ).fetchone()
            previous = (old["ai_criteria"] if old else "") or ""
            stale_llm = (payload["ai_criteria"] or "") != previous
        conn.execute(f"UPDATE watches SET {columns} WHERE id = ?", (*payload.values(), watch_id))
        if stale_llm:
            conn.execute(
                "UPDATE scores SET llm_stale = 1 "
                "WHERE watch_id = ? AND llm_json IS NOT NULL AND COALESCE(llm_stale, 0) = 0",
                (watch_id,),
            )


def watch_delete(watch_id: int) -> dict[str, int]:
    """删除关注，并同时清理该关注保存的商品。

    共享商品只移除本关注记录；已经没有任何关注引用的商品连同聊天记录从商品库删除。
    与 watch_items_delete 共用同一个事务内的清理逻辑，避免删了关注却留下孤儿商品。
    """
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _watch_items_cleanup(conn, watch_id)
            cursor = conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
            if cursor.rowcount == 0:
                conn.execute("ROLLBACK")
                return {"deleted": 0, **result}
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"deleted": 1, **result}


_WATCH_ITEM_TABLES = ("scores", "snapshots", "alerts", "ai_followups", "score_queue")


def _chunks(values: list[str], size: int = 400) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _watch_item_ids(conn: Any, watch_id: int) -> set[str]:
    """该关注下出现过的所有商品：评分、快照、告警、AI 对话、待评分队列任一路径都算。"""
    ids: set[str] = set()
    for table in _WATCH_ITEM_TABLES:
        ids.update(
            row[0] for row in conn.execute(
                f"SELECT DISTINCT item_id FROM {table} WHERE watch_id = ?", (watch_id,)
            )
        )
    return ids


def _existing_item_ids(conn: Any, item_ids: Iterable[str]) -> set[str]:
    ids = list(item_ids)
    if not ids:
        return set()
    found: set[str] = set()
    for chunk in _chunks(ids):
        placeholders = ",".join("?" * len(chunk))
        found.update(
            row[0] for row in conn.execute(
                f"SELECT item_id FROM items WHERE item_id IN ({placeholders})", chunk
            )
        )
    return found


def _referenced_item_ids(conn: Any, item_ids: Iterable[str],
                         *, exclude_watch_id: Optional[int] = None) -> set[str]:
    """这些商品仍在哪些关注里被引用；exclude_watch_id 用于「删之前」估算独占数量。"""
    ids = list(item_ids)
    if not ids:
        return set()
    refs: set[str] = set()
    for table in _WATCH_ITEM_TABLES:
        for chunk in _chunks(ids):
            placeholders = ",".join("?" * len(chunk))
            sql = f"SELECT DISTINCT item_id FROM {table} WHERE item_id IN ({placeholders})"
            params: list[Any] = list(chunk)
            if exclude_watch_id is not None:
                sql += " AND (watch_id IS NULL OR watch_id != ?)"
                params.append(exclude_watch_id)
            refs.update(row[0] for row in conn.execute(sql, params))
    return refs


def watch_items_summary(watch_id: int) -> dict[str, int]:
    """清空前的预览：一共有多少条，其中多少条只属于这个关注。"""
    with db() as conn:
        ids = _watch_item_ids(conn, watch_id)
        existing = _existing_item_ids(conn, ids)
        shared_refs = _referenced_item_ids(conn, existing, exclude_watch_id=watch_id)
    exclusive = len(existing - shared_refs)
    return {
        "items": len(existing),
        "exclusive": exclusive,
        "shared": len(existing) - exclusive,
    }


def _watch_items_cleanup(conn: Any, watch_id: int) -> dict[str, int]:
    """事务内清理一个关注的商品关联；调用方负责 BEGIN / COMMIT。"""
    ids = _watch_item_ids(conn, watch_id)
    existing = _existing_item_ids(conn, ids)
    links = 0
    for table in _WATCH_ITEM_TABLES:
        cursor = conn.execute(f"DELETE FROM {table} WHERE watch_id = ?", (watch_id,))
        links += int(cursor.rowcount)

    still_referenced = _referenced_item_ids(conn, existing)
    orphans = sorted(existing - still_referenced)
    for chunk in _chunks(orphans):
        placeholders = ",".join("?" * len(chunk))
        conn.execute(
            f"DELETE FROM messages WHERE item_id IN ({placeholders})", chunk
        )
        conn.execute(
            f"DELETE FROM chat_messages WHERE item_id IN ({placeholders})", chunk
        )
        conn.execute(
            f"DELETE FROM items WHERE item_id IN ({placeholders})", chunk
        )
    return {
        "deleted_items": len(orphans),
        "deleted_links": links,
        "kept_shared": len(existing) - len(orphans),
    }


def watch_items_delete(watch_id: int) -> dict[str, int]:
    """清空一个关注下保存的商品。

    只删这个关注的评分/快照/告警/对话/评分队列；商品如果还出现在别的关注里就保留，
    只有已经没有任何关注引用的商品才真正从 items 删除（连同聊天记录）。
    """
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _watch_items_cleanup(conn, watch_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return result


def watch_items_prune_unmatched(watch_id: int, attributes: str) -> dict[str, int]:
    """改商品属性后，把不再命中新属性的旧商品从本关注移除。

    只删本关注的 scores / snapshots / alerts / ai_followups；
    独占旧商品连同 items / messages 删除，仍被其他关注引用的商品只解除本关注关联。
    """
    empty = {"removed": 0, "removed_links": 0, "deleted_items": 0, "kept_shared": 0}
    if not (attributes or "").strip():
        return empty

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ids = _watch_item_ids(conn, watch_id)
            rows: list[Any] = []
            for chunk in _chunks(sorted(ids)):
                placeholders = ",".join("?" * len(chunk))
                rows.extend(conn.execute(
                    f"SELECT item_id, title, desc, labels_json FROM items "
                    f"WHERE item_id IN ({placeholders})",
                    chunk,
                ).fetchall())
            stale: list[str] = []
            for row in rows:
                try:
                    labels = json.loads(row["labels_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    labels = {}
                if not isinstance(labels, dict):
                    labels = {}
                if not attributes_hit(
                    row["title"] or "", attributes, note="",
                    desc=row["desc"] or "", labels=labels,
                ):
                    stale.append(row["item_id"])

            if not stale:
                conn.execute("COMMIT")
                return empty

            shared = _referenced_item_ids(conn, stale, exclude_watch_id=watch_id)
            removed_links = 0
            for table in _WATCH_ITEM_TABLES:
                for chunk in _chunks(stale):
                    placeholders = ",".join("?" * len(chunk))
                    cursor = conn.execute(
                        f"DELETE FROM {table} WHERE watch_id = ? "
                        f"AND item_id IN ({placeholders})",
                        (watch_id, *chunk),
                    )
                    removed_links += int(cursor.rowcount)

            # 独占旧商品连同聊天记录一起删；仍被其他关注引用的只解除本关注关联。
            orphans = sorted(set(stale) - shared)
            for chunk in _chunks(orphans):
                placeholders = ",".join("?" * len(chunk))
                conn.execute(
                    f"DELETE FROM messages WHERE item_id IN ({placeholders})", chunk
                )
                conn.execute(
                    f"DELETE FROM chat_messages WHERE item_id IN ({placeholders})", chunk
                )
                conn.execute(
                    f"DELETE FROM items WHERE item_id IN ({placeholders})", chunk
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "removed": len(stale),
        "removed_links": removed_links,
        "deleted_items": len(orphans),
        "kept_shared": len(stale) - len(orphans),
    }


def watch_touch_run(watch_id: int) -> None:
    now = datetime.now()
    with db() as conn:
        row = conn.execute("SELECT interval_sec FROM watches WHERE id = ?", (watch_id,)).fetchone()
        interval = int(row["interval_sec"]) if row else 300
        conn.execute(
            "UPDATE watches SET last_run_at = ?, next_run_at = ? WHERE id = ?",
            (now.isoformat(timespec="seconds"),
             (now + timedelta(seconds=interval)).isoformat(timespec="seconds"),
             watch_id),
        )


def watches_due() -> list[Watch]:
    now = now_iso()
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM watches WHERE enabled = 1 AND (next_run_at IS NULL OR next_run_at <= ?) "
            "ORDER BY id",
            (now,),
        ).fetchall()
    return [Watch.from_row(row) for row in rows]


# --------------------------------------------------------------------------- 商品
def item_get(item_id: str) -> Optional[dict]:
    with db() as conn:
        row = conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()
    return _decode_item(row) if row else None


# ------------------------------------------------------------------ AI 复核失效判断
# 只比「语义字段」：价格/标题/描述/标签/卖家信用。
# 热度（want/browse/collect）每轮都变，绝不参与，否则每轮全量作废。
_SEMANTIC_LABELS = ("成色", "拆修和功能", "版本", "存储容量")


def _num_changed(old: Any, new: Any, tol: float = 0.01) -> bool:
    """新值缺失 = 本次没给，不算变化；老值缺失 = 从无到有，算变化。"""
    if new is None:
        return False
    if old is None:
        return True
    try:
        return abs(float(old) - float(new)) > tol
    except (TypeError, ValueError):
        return True


def _text_changed(old: Any, new: Any) -> bool:
    if not new:
        return False
    return " ".join(str(old or "").split()) != " ".join(str(new).split())


def _labels_changed(old_json: Any, new_labels: Optional[dict]) -> bool:
    if not new_labels:
        return False
    try:
        old = json.loads(old_json or "{}")
    except (TypeError, json.JSONDecodeError):
        old = {}
    if not isinstance(old, dict):
        old = {}
    return any(str(old.get(key) or "") != str(new_labels.get(key) or "") for key in _SEMANTIC_LABELS)


def _mark_stale(conn: Any, item_id: str, *, watch_id: Optional[int] = None) -> None:
    """只标已有结论的行；没跑过/只有报错的行不需要「过期」。"""
    sql = (
        "UPDATE scores SET llm_stale = 1 "
        "WHERE item_id = ? AND llm_json IS NOT NULL AND COALESCE(llm_stale, 0) = 0"
    )
    params: list[Any] = [item_id]
    if watch_id is not None:
        sql += " AND watch_id = ?"
        params.append(watch_id)
    conn.execute(sql, params)


def llm_mark_stale(item_id: str, *, watch_id: Optional[int] = None) -> None:
    with db() as conn:
        _mark_stale(conn, item_id, watch_id=watch_id)


def item_upsert_card(card: ItemCard, detail: Optional[ItemDetail] = None) -> bool:
    """写入或刷新一张商品卡。返回 True 表示这是第一次见到这个商品。"""
    now = now_iso()
    labels = detail.labels if detail else {}
    labels_text = json.dumps(labels, ensure_ascii=False)
    spec_text = detail.spec if detail else ""
    card_pics = card.pics or ([card.pic] if card.pic else [])
    pics_text = json.dumps(card_pics, ensure_ascii=False)
    with db() as conn:
        existing = conn.execute(
            "SELECT item_id, title, price, original_price, spec_key, labels_json, pics_json "
            "FROM items WHERE item_id = ?",
            (card.item_id,),
        ).fetchone()
        is_new = existing is None
        if is_new:
            conn.execute(
                """INSERT INTO items(item_id, title, price, price_display, original_price, area,
                    seller_id, seller_nick, publish_at, first_seen_at, last_seen_at, pics_json,
                    tags_json, labels_json, spec_key, want_cnt, link)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    card.item_id, card.title, card.price, card.price_display, card.original_price,
                    card.area, card.seller_id, card.seller_nick, card.publish_at, now, now,
                    pics_text, json.dumps(card.tags, ensure_ascii=False), labels_text,
                    spec_text, card.want_cnt, card.link,
                ),
            )
        else:
            material = (
                _num_changed(existing["price"], card.price)
                or _text_changed(existing["title"], card.title)
                or (card.original_price is not None
                    and _num_changed(existing["original_price"], card.original_price))
                or bool(spec_text and (existing["spec_key"] or "") != spec_text)
                or _labels_changed(existing["labels_json"], labels)
            )
            # 列表卡通常只有一张封面图，详情里有多张实拍；刷新列表时不能把详情图覆盖掉
            try:
                old_pics = json.loads(existing["pics_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                old_pics = []
            merged_pics = list(dict.fromkeys([
                *(old_pics if isinstance(old_pics, list) else []),
                *card_pics,
            ]))[:9]
            merged_text = json.dumps(merged_pics, ensure_ascii=False) if card_pics else (
                existing["pics_json"] or "[]"
            )
            # 列表页没有描述和规格标签，不能在刷新列表卡时把它们抹掉
            conn.execute(
                """UPDATE items SET title = ?, price = COALESCE(?, price),
                    price_display = COALESCE(NULLIF(?, ''), price_display), last_seen_at = ?,
                    area = ?, seller_nick = ?,
                    seller_id = CASE WHEN seller_id = '' THEN ? ELSE seller_id END,
                    pics_json = CASE WHEN ? != '[]' THEN ? ELSE pics_json END,
                    tags_json = ?, want_cnt = ?, link = ?,
                    labels_json = CASE WHEN ? != '{}' THEN ? ELSE labels_json END,
                    spec_key = CASE WHEN ? != '' THEN ? ELSE spec_key END,
                    -- 又出现在搜索结果里说明还在售：自动判定的已售标记自动撤销，人工标记保留
                    sold_at = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_at END,
                    sold_reason = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_reason END,
                    sold_source = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_source END
                   WHERE item_id = ?""",
                (
                    card.title, card.price, card.price_display, now, card.area,
                    card.seller_nick, card.seller_id, merged_text, merged_text,
                    json.dumps(card.tags, ensure_ascii=False), card.want_cnt, card.link,
                    labels_text, labels_text, spec_text, spec_text, card.item_id,
                ),
            )
            if material:
                _mark_stale(conn, card.item_id)
    return is_new


def item_apply_detail(detail: ItemDetail, *, touch: bool = True) -> None:
    """touch=False 用于把缓存详情里的标签补写回商品表，不刷新缓存时间。"""
    now = now_iso()
    seller_id = detail.seller.seller_id if detail.seller else ""
    seller_nick = detail.seller.nick if detail.seller else ""
    with db() as conn:
        old = conn.execute(
            "SELECT title, desc, labels_json, spec_key, original_price, transport_fee, publish_at "
            "FROM items WHERE item_id = ?",
            (detail.item_id,),
        ).fetchone()
        material = False
        if old is not None:
            material = (
                _text_changed(old["title"], detail.title or "")
                or _text_changed(old["desc"], detail.desc or "")
                or (detail.spec and (old["spec_key"] or "") != detail.spec)
                or _labels_changed(old["labels_json"], detail.labels)
                or (detail.original_price is not None
                    and _num_changed(old["original_price"], detail.original_price))
                or (detail.transport_fee is not None
                    and _num_changed(old["transport_fee"], detail.transport_fee))
                or _text_changed(old["publish_at"], detail.publish_at or "")
            )
        conn.execute(
            f"""UPDATE items SET title = ?, desc = ?, labels_json = ?, spec_key = ?,
                want_cnt = ?, browse_cnt = ?, collect_cnt = ?, transport_fee = ?, status = ?,
                original_price = COALESCE(?, original_price), detail_json = ?,
                publish_at = COALESCE(NULLIF(?, ''), publish_at),
                detail_at = CASE WHEN ? THEN ? ELSE detail_at END,
                status_checked_at = CASE WHEN ? THEN ? ELSE status_checked_at END,
                pics_json = CASE WHEN ? != '[]' THEN ? ELSE pics_json END,
                seller_id = CASE WHEN ? != '' THEN ? ELSE seller_id END,
                seller_nick = CASE WHEN ? != '' THEN ? ELSE seller_nick END
               WHERE item_id = ?""",
            (
                detail.title or "", detail.desc,
                json.dumps(detail.labels, ensure_ascii=False), detail.spec,
                detail.want_cnt, detail.browse_cnt, detail.collect_cnt, detail.transport_fee,
                detail.status, detail.original_price,
                json.dumps(detail.raw, ensure_ascii=False),
                detail.publish_at or "",
                int(touch), now, int(touch), now,
                json.dumps(detail.images, ensure_ascii=False),
                json.dumps(detail.images, ensure_ascii=False),
                seller_id, seller_id, seller_nick, seller_nick,
                detail.item_id,
            ),
        )
        if material:
            _mark_stale(conn, detail.item_id)


def item_needs_detail(item: dict, ttl_hours: int) -> bool:
    detail_at = item.get("detail_at")
    if not detail_at:
        return True
    try:
        seen = datetime.fromisoformat(detail_at)
    except ValueError:
        return True
    return datetime.now() - seen > timedelta(hours=ttl_hours)


def item_set_spec(item_id: str, spec: str) -> None:
    if not spec:
        return
    with db() as conn:
        conn.execute(
            "UPDATE items SET spec_key = ? WHERE item_id = ? AND (spec_key IS NULL OR spec_key = '')",
            (spec, item_id),
        )


def item_set_feedback(item_id: str, feedback: str, note: str = "") -> None:
    """写反馈；标成「已成交」时顺带把商品从在售列表里收起。

    这是用户自己下的结论，和平台复核分开记（sold_source='feedback'）：
    取消成交标记、或改成其它反馈时，只有「因成交而收起」的商品会恢复在售。
    """
    with db() as conn:
        conn.execute(
            "UPDATE items SET feedback = ?, feedback_note = ?, feedback_at = ? WHERE item_id = ?",
            (feedback or None, note, now_iso(), item_id),
        )
    item_sync_feedback_sold(item_id, feedback == "deal")


def item_sync_feedback_sold(item_id: str, deal: bool) -> None:
    item = item_get(item_id)
    if item is None:
        return
    if deal:
        if not item.get("sold_at"):
            item_mark_sold(item_id, "已成交", source="feedback")
    elif item.get("sold_source") == "feedback":
        item_mark_active(item_id)


# --------------------------------------------------------------------------- 在售状态
def item_status_update(item_id: str, *, status: str = "", gone_reason: str = "",
                       source: str = "auto") -> None:
    """复核结果落库。

    gone_reason 非空 → 标成已售/下架（只改展示状态，不删数据，历史和评分都还在）；
    否则 → 记为在售，并撤销之前的**自动**误判（人工标记保留，需要手动恢复）。
    """
    stamp = now_iso()
    with db() as conn:
        if gone_reason:
            conn.execute(
                """UPDATE items SET sold_at = ?, sold_reason = ?, sold_source = ?,
                   status_checked_at = ?,
                   status = CASE WHEN ? != '' THEN ? ELSE status END
                   WHERE item_id = ?""",
                (stamp, gone_reason, source, stamp, status, status, item_id),
            )
        else:
            conn.execute(
                """UPDATE items SET status_checked_at = ?,
                   status = CASE WHEN ? != '' THEN ? ELSE status END,
                   sold_at = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_at END,
                   sold_reason = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_reason END,
                   sold_source = CASE WHEN sold_source = 'auto' THEN NULL ELSE sold_source END
                   WHERE item_id = ?""",
                (stamp, status, status, item_id),
            )


def item_mark_sold(item_id: str, reason: str = "已售出", source: str = "manual") -> None:
    item_status_update(item_id, gone_reason=reason or "已售出", source=source)


def item_mark_active(item_id: str) -> None:
    """人工恢复在售：无条件清掉已售标记（包括之前人工标的）。"""
    with db() as conn:
        conn.execute(
            """UPDATE items SET sold_at = NULL, sold_reason = NULL, sold_source = NULL,
               status_checked_at = ? WHERE item_id = ?""",
            (now_iso(), item_id),
        )


def items_status_candidates(
    *,
    watch_id: Optional[int] = None,
    days: int = 30,
    ttl_hours: int = 12,
    stale_hours: int = 0,
    limit: int = 40,
) -> list[dict]:
    """在售状态复核候选：在库、未标记已售、最近出现过、且状态检查已过期。

    按分数从高到低排。stale_hours > 0 时只挑「超过这么久没被搜索看到」的商品，
    避免刚扫过的商品被重复检查。
    """
    now = datetime.now()
    since = (now - timedelta(days=max(1, days))).isoformat(timespec="seconds")
    checked_before = (now - timedelta(hours=max(0, ttl_hours))).isoformat(timespec="seconds")
    seen_before = (now - timedelta(hours=max(0, stale_hours))).isoformat(timespec="seconds")
    sql = """
        SELECT i.item_id, i.title, i.price, i.publish_at, i.last_seen_at, i.status,
               i.sold_at, i.sold_source, i.status_checked_at, i.detail_at,
               COALESCE(s.score, 0) AS score, s.watch_id AS score_watch
        FROM items i
        LEFT JOIN scores s ON s.rowid = (
            SELECT s2.rowid FROM scores s2
            WHERE s2.item_id = i.item_id AND (? IS NULL OR s2.watch_id = ?)
            ORDER BY s2.score DESC LIMIT 1
        )
        WHERE i.sold_at IS NULL
          AND i.last_seen_at >= ?
          AND i.last_seen_at <= ?
          AND (? IS NULL OR s.watch_id IS NOT NULL)
          AND (i.status_checked_at IS NULL OR i.status_checked_at <= ?)
        ORDER BY COALESCE(s.score, 0) DESC, i.last_seen_at DESC
        LIMIT ?
    """
    params: list[Any] = [watch_id, watch_id, since, seen_before, watch_id, checked_before, limit]
    with db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_decode_item(row) for row in rows]


def _items_filters(
    *,
    watch_id: Optional[int],
    min_score: int,
    search: str,
    feedback: str,
    include_gone: bool,
    ai: str = "",
) -> tuple[str, list[Any]]:
    where = ["1=1"]
    params: list[Any] = []
    if watch_id:
        where.append("s.watch_id = ?")
        params.append(watch_id)
    if min_score:
        where.append("COALESCE(s.score, 0) >= ?")
        params.append(min_score)
    if search:
        where.append("(i.title LIKE ? OR i.desc LIKE ?)")
        params.extend([f"%{search}%", f"%{search}%"])
    if feedback:
        where.append("i.feedback = ?")
        params.append(feedback)
    if ai == "none":
        where.append("(s.llm_json IS NULL OR json_extract(s.llm_json, '$.ai_delta') IS NULL)")
    elif ai == "stale":
        where.append("s.llm_json IS NOT NULL AND COALESCE(s.llm_stale, 0) = 1")
    elif ai == "done":
        where.append(
            "json_extract(s.llm_json, '$.ai_delta') IS NOT NULL AND COALESCE(s.llm_stale, 0) = 0"
        )
    # 规格写错 / 关注属性一项都没命中：不进商品库（漏写只扣分，仍显示）
    where.append("(s.match_state IS NULL OR s.match_state NOT IN ('conflict', 'miss'))")
    if not include_gone:
        where.append("i.sold_at IS NULL")
    return " AND ".join(where), params


def items_list(
    *,
    watch_id: Optional[int] = None,
    min_score: int = 0,
    search: str = "",
    limit: int = 60,
    offset: int = 0,
    order: str = "score",
    feedback: str = "",
    include_gone: bool = False,
    ai: str = "",
) -> list[dict]:
    where_sql, params = _items_filters(
        watch_id=watch_id, min_score=min_score, search=search,
        feedback=feedback, include_gone=include_gone, ai=ai,
    )

    order_sql = {
        "score": "COALESCE(s.score, 0) DESC, i.first_seen_at DESC",
        "ai": "COALESCE(s.score, 0) DESC, i.first_seen_at DESC",
        "new": "i.first_seen_at DESC",
        # 卖家发布时间优先：没有发布时间的退回「第一次被发现」的时间，不至于沉底
        "publish": "COALESCE(NULLIF(i.publish_at, ''), i.first_seen_at) DESC, i.first_seen_at DESC",
        "price": "i.price ASC",
        "discount": "COALESCE(s.discount_pct, 0) DESC",
    }.get(order, "COALESCE(s.score, 0) DESC")

    sql = f"""
        SELECT i.*, s.score, s.verdict, s.discount_pct, s.market_median, s.market_count,
               s.market_p25, s.market_p75, s.market_min, s.market_max, s.market_basis,
               s.spec_key AS score_spec, s.flags_json, s.reasons_json, s.breakdown_json,
               s.match_state, s.llm_json, s.llm_verdict, s.llm_confidence, s.llm_ai_score, s.llm_stale,
               s.llm_at, s.llm_error, s.scored_at, s.watch_id AS score_watch,
               se.credit_text AS seller_credit, se.reg_days AS seller_reg_days,
               se.reply_ratio AS seller_reply_ratio, se.item_count AS seller_item_count
        FROM items i
        LEFT JOIN sellers se ON se.seller_id = i.seller_id
        LEFT JOIN scores s ON s.rowid = (
            SELECT s2.rowid FROM scores s2
            WHERE s2.item_id = i.item_id AND (? IS NULL OR s2.watch_id = ?)
            ORDER BY s2.score DESC LIMIT 1
        )
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
    """
    params = [watch_id, watch_id, *params, limit, offset]
    with db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_decode_item(row) for row in rows]


def items_count(
    watch_id: Optional[int] = None,
    *,
    min_score: int = 0,
    search: str = "",
    feedback: str = "",
    include_gone: bool = True,
    ai: str = "",
) -> int:
    """默认把已售/下架也算进总数（这是「库里有多少条」）；商品库按需传 include_gone=False。"""
    where_sql, params = _items_filters(
        watch_id=watch_id, min_score=min_score, search=search,
        feedback=feedback, include_gone=include_gone, ai=ai,
    )
    sql = f"""
        SELECT COUNT(*) AS n FROM (
            SELECT i.item_id
            FROM items i
            LEFT JOIN scores s ON s.rowid = (
                SELECT s2.rowid FROM scores s2
                WHERE s2.item_id = i.item_id AND (? IS NULL OR s2.watch_id = ?)
                ORDER BY s2.score DESC LIMIT 1
            )
            WHERE {where_sql}
        )
    """
    params = [watch_id, watch_id, *params]
    with db() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["n"])


def scores_llm_map(watch_id: int, item_ids: Iterable[str]) -> dict[str, dict]:
    """一次取回一批商品的 AI 复核派生列，避免 N 次查询。"""
    ids = [str(item_id) for item_id in item_ids if item_id]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    sql = (
        "SELECT item_id, llm_verdict, llm_confidence, llm_ai_score, llm_stale, llm_at, llm_error "
        f"FROM scores WHERE watch_id = ? AND item_id IN ({placeholders})"
    )
    with db() as conn:
        rows = conn.execute(sql, (watch_id, *ids)).fetchall()
    return {
        row["item_id"]: {
            "verdict": row["llm_verdict"],
            "confidence": row["llm_confidence"],
            "ai_score": row["llm_ai_score"],
            "stale": bool(row["llm_stale"]),
            "at": row["llm_at"],
            "error": row["llm_error"] or "",
        }
        for row in rows
    }


def _decode_item(row: Any) -> dict:
    data = dict(row)
    for key in ("pics_json", "tags_json", "labels_json", "flags_json", "reasons_json", "breakdown_json"):
        if key in data and isinstance(data[key], str):
            try:
                data[key] = json.loads(data[key] or "null")
            except json.JSONDecodeError:
                data[key] = None
    if "llm_json" in data and data["llm_json"]:
        try:
            data["llm"] = json.loads(data["llm_json"])
        except json.JSONDecodeError:
            data["llm"] = None
    if "llm_stale" in data:
        data["llm_stale"] = bool(data["llm_stale"])
    return data


# --------------------------------------------------------------------------- 快照
def snapshot_add(item_id: str, watch_id: int, price: float, want_cnt: Optional[int]) -> None:
    stamp = datetime.now().isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            "INSERT INTO snapshots(item_id, watch_id, price, want_cnt, seen_at) VALUES (?,?,?,?,?)",
            (item_id, watch_id, price, want_cnt, stamp),
        )


def snapshot_last_price(item_id: str, watch_id: int) -> Optional[float]:
    with db() as conn:
        row = conn.execute(
            "SELECT price FROM snapshots WHERE item_id = ? AND watch_id = ? "
            "ORDER BY seen_at DESC LIMIT 1",
            (item_id, watch_id),
        ).fetchone()
    return float(row["price"]) if row else None


def snapshot_seen_in_watch(item_id: str, watch_id: int) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM snapshots WHERE item_id = ? AND watch_id = ? LIMIT 1",
            (item_id, watch_id),
        ).fetchone()
    return row is not None


def snapshot_series(item_id: str) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT price, want_cnt, seen_at FROM snapshots WHERE item_id = ? "
            "ORDER BY seen_at DESC LIMIT 60",
            (item_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def market_prices(watch_id: int, days: int = 30) -> list[tuple[float, str]]:
    """近 N 天该关注下见过的每个商品的最新价 + 规格指纹。

    已售/下架的商品不进基准：它们的成交价会把在售行情整体拉低。
    商品属性没全中、或命中备注排除词的也不进：配件/跑偏结果会把中位价拉低。
    AI 终判 conflict/miss 的也不进：初筛假命中（15.6≈16 寸）不能去拉低/拉高下四分位。
    """
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db() as conn:
        watch_row = conn.execute(
            "SELECT keyword, note FROM watches WHERE id = ?", (watch_id,)
        ).fetchone()
        attributes = (watch_row["keyword"] if watch_row else "") or ""
        note = (watch_row["note"] if watch_row else "") or ""
        rows = conn.execute(
            """SELECT i.price AS price, i.spec_key AS spec_key, i.title AS title,
                      i.desc AS desc, i.labels_json AS labels_json,
                      s.match_state AS match_state
               FROM items i
               LEFT JOIN scores s ON s.item_id = i.item_id AND s.watch_id = ?
               WHERE i.price IS NOT NULL AND i.sold_at IS NULL AND i.item_id IN (
                   SELECT item_id FROM snapshots WHERE watch_id = ? AND seen_at >= ?
               )
               GROUP BY i.item_id""",
            (watch_id, watch_id, since),
        ).fetchall()
    out: list[tuple[float, str]] = []
    for row in rows:
        if (row["match_state"] or "ok") in ("conflict", "miss"):
            continue
        try:
            labels = json.loads(row["labels_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            labels = {}
        if attributes_hit(row["title"] or "", attributes, note,
                          desc=row["desc"] or "", labels=labels):
            out.append((float(row["price"]), row["spec_key"] or ""))
    return out


def _spread(rows: list[Any], limit: int) -> list[Any]:
    """等距抽样，保留最低价和最高价，避免竞品全落在某一个价位。"""
    if len(rows) <= limit:
        return rows
    if limit <= 1:
        return [rows[len(rows) // 2]]
    step = (len(rows) - 1) / (limit - 1)
    return [rows[round(index * step)] for index in range(limit)]


def market_competitors(
    watch_id: int,
    *,
    spec_key: str = "",
    days: int = 30,
    exclude_item_id: str = "",
    limit: int = 6,
    pool: int = 80,
) -> list[dict]:
    """同关注、近 N 天、同存储桶的在售竞品明细。

    只进 AI prompt 做横向参照，不参与规则分；spec_key 为空时退化为该关注下全部在售。
    """
    from hunter.goofish import parsers

    limit = max(1, min(int(limit or 6), 12))
    since = (datetime.now() - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
    with db() as conn:
        rows = conn.execute(
            """SELECT i.item_id, i.title, i.price, i.original_price, i.spec_key, i.labels_json,
                      i.seller_nick, i.want_cnt, i.browse_cnt, i.collect_cnt, i.area, i.publish_at,
                      i.transport_fee, i.first_seen_at,
                      COALESCE(s.score, 0) AS score, s.verdict AS rule_verdict
               FROM items i
               LEFT JOIN scores s ON s.rowid = (
                   SELECT s2.rowid FROM scores s2
                   WHERE s2.item_id = i.item_id AND s2.watch_id = ?
                   ORDER BY s2.score DESC LIMIT 1
               )
               WHERE i.sold_at IS NULL AND i.price IS NOT NULL AND i.price > 0
                 AND i.item_id <> ?
                 AND i.item_id IN (
                     SELECT item_id FROM snapshots WHERE watch_id = ? AND seen_at >= ?
                 )
               GROUP BY i.item_id
               ORDER BY i.price ASC
               LIMIT ?""",
            (watch_id, exclude_item_id or "", watch_id, since, max(limit, int(pool or 80))),
        ).fetchall()
    bucket = parsers.storage_bucket(spec_key)
    rows = [row for row in rows if not bucket or parsers.storage_bucket(row["spec_key"] or "") == bucket]
    return [_decode_item(row) for row in _spread(rows, limit)]


def price_track(item_id: str, *, days: int = 60, max_points: int = 8) -> dict:
    """把快照压成一段能给模型/前端看的轨迹；没有快照返回 samples=0。"""
    since = (datetime.now() - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
    with db() as conn:
        rows = conn.execute(
            "SELECT price, want_cnt, seen_at FROM snapshots "
            "WHERE item_id = ? AND seen_at >= ? ORDER BY seen_at ASC",
            (item_id, since),
        ).fetchall()
        item = conn.execute(
            "SELECT price, want_cnt, first_seen_at FROM items WHERE item_id = ?", (item_id,)
        ).fetchone()
    if not rows:
        return {"samples": 0}
    prices = [float(row["price"]) for row in rows]
    current = float(item["price"]) if item and item["price"] else prices[-1]
    drops = sum(1 for before, after in zip(prices, prices[1:]) if after < before - 0.01)
    rises = sum(1 for before, after in zip(prices, prices[1:]) if after > before + 0.01)
    start = (item["first_seen_at"] if item else None) or rows[0]["seen_at"]
    try:
        list_days = max(0, (datetime.now() - datetime.fromisoformat(start)).days)
    except (TypeError, ValueError):
        list_days = 0
    points = _spread(list(rows), max(2, min(int(max_points or 8), 20)))
    return {
        "samples": len(rows),
        "first_price": prices[0],
        "current_price": current,
        "min_price": min(prices),
        "max_price": max(prices),
        "drop_count": drops,
        "rise_count": rises,
        "list_days": list_days,
        "want_from": rows[0]["want_cnt"],
        "want_to": rows[-1]["want_cnt"] if rows[-1]["want_cnt"] is not None else (
            item["want_cnt"] if item else None
        ),
        "points": [
            {"day": str(row["seen_at"])[5:10], "price": float(row["price"])}
            for row in points
        ],
    }


# --------------------------------------------------------------------------- 评分队列
def queue_enqueue(watch_id: int, item_id: str, priority: int = 0) -> None:
    """入队；已在队列里就刷新优先级并重新置为 pending。

    只对「没评过分」或「刚降价/重上架」的条目调用，所以重新置 pending 是安全的；
    enqueued_at 保留第一次入队的时间，同优先级下先来先做。
    """
    stamp = now_iso()
    with db() as conn:
        conn.execute(
            """INSERT INTO score_queue(item_id, watch_id, priority, state,
                                       enqueued_at, updated_at)
               VALUES (?, ?, ?, 'pending', ?, ?)
               ON CONFLICT(item_id, watch_id) DO UPDATE SET
                   priority = excluded.priority,
                   state = 'pending',
                   reason = '',
                   updated_at = excluded.updated_at""",
            (item_id, int(watch_id), int(priority), stamp, stamp),
        )


def queue_pick(watch_id: int, limit: int = 12) -> list[str]:
    """按优先级取本轮要抓详情的条目。limit 是硬上限，不是建议值。"""
    if limit <= 0:
        return []
    with db() as conn:
        rows = conn.execute(
            """SELECT item_id FROM score_queue
                WHERE watch_id = ? AND state = 'pending'
                ORDER BY priority DESC, enqueued_at ASC
                LIMIT ?""",
            (watch_id, int(limit)),
        ).fetchall()
    return [row["item_id"] for row in rows]


def queue_finish(watch_id: int, item_id: str, state: str = "done", reason: str = "") -> None:
    with db() as conn:
        conn.execute(
            "UPDATE score_queue SET state = ?, reason = ?, updated_at = ? "
            "WHERE item_id = ? AND watch_id = ?",
            (state, reason, now_iso(), item_id, int(watch_id)),
        )


def queue_fail(watch_id: int, item_id: str, reason: str = "",
               *, max_attempts: int = 3) -> str:
    """失败的条目留在待办里重试，但连续三次抓不到就放弃。

    没有上限的话，一条坏数据会永远排在队头，把每轮的详情额度吃掉一个。
    """
    with db() as conn:
        row = conn.execute(
            "SELECT attempts FROM score_queue WHERE item_id = ? AND watch_id = ?",
            (item_id, int(watch_id)),
        ).fetchone()
        attempts = int((row["attempts"] if row else 0) or 0) + 1
        state = "skipped" if attempts >= max_attempts else "pending"
        conn.execute(
            "UPDATE score_queue SET attempts = ?, state = ?, reason = ?, updated_at = ? "
            "WHERE item_id = ? AND watch_id = ?",
            (attempts, state, (reason or "")[:300], now_iso(), item_id, int(watch_id)),
        )
    return state


def queue_prune(watch_id: int, keep_ids: Iterable[str],
                reason: str = "已不在搜索结果里") -> int:
    """本轮搜索结果里已经不存在的条目不再排队。

    它们要么下架了、要么掉出翻页范围；留着只会让它们永远占着队头，
    每轮都拿一次额度去抓一个已经不存在的商品。
    """
    keep = set(keep_ids)
    with db() as conn:
        rows = conn.execute(
            "SELECT item_id FROM score_queue WHERE watch_id = ? AND state = 'pending'",
            (int(watch_id),),
        ).fetchall()
        stale = [row["item_id"] for row in rows if row["item_id"] not in keep]
        for chunk in _chunks(stale):
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE score_queue SET state = 'skipped', reason = ?, updated_at = ? "
                f"WHERE watch_id = ? AND item_id IN ({placeholders})",
                (reason, now_iso(), int(watch_id), *chunk),
            )
    return len(stale)


def queue_counts(watch_id: int) -> dict[str, int]:
    with db() as conn:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM score_queue WHERE watch_id = ? GROUP BY state",
            (int(watch_id),),
        ).fetchall()
    return {row["state"]: int(row["n"]) for row in rows}


def queue_exhausted_ids(watch_id: int, *, max_attempts: int = 3) -> set[str]:
    """已经放弃的条目。入队时要跳过它们，否则「三次就放弃」会被下一轮推翻。"""
    with db() as conn:
        return {
            row["item_id"]
            for row in conn.execute(
                "SELECT item_id FROM score_queue WHERE watch_id = ? AND state = 'skipped' "
                "AND attempts >= ?",
                (int(watch_id), int(max_attempts)),
            )
        }


def queue_clear(watch_id: int) -> int:
    with db() as conn:
        cursor = conn.execute("DELETE FROM score_queue WHERE watch_id = ?", (int(watch_id),))
        return int(cursor.rowcount or 0)


# --------------------------------------------------------------------------- 评分
def score_upsert(item_id: str, watch_id: int, result: ScoreResult) -> None:
    market = result.market or MarketStats()
    with db() as conn:
        conn.execute(
            """INSERT INTO scores(item_id, watch_id, score, verdict, market_median, market_p25,
                market_p75, market_min, market_max, market_basis, market_count, discount_pct,
                spec_key, match_state, breakdown_json, flags_json, reasons_json, scored_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(item_id, watch_id) DO UPDATE SET
                 score = excluded.score, verdict = excluded.verdict,
                 market_median = excluded.market_median, market_p25 = excluded.market_p25,
                 market_p75 = excluded.market_p75, market_min = excluded.market_min,
                 market_max = excluded.market_max, market_basis = excluded.market_basis,
                 market_count = excluded.market_count, discount_pct = excluded.discount_pct,
                 spec_key = excluded.spec_key, match_state = excluded.match_state,
                 breakdown_json = excluded.breakdown_json,
                 flags_json = excluded.flags_json, reasons_json = excluded.reasons_json,
                 -- 市场基准明显漂移时旧 AI 复核不再成立；小幅波动不折腾
                 llm_stale = CASE
                   WHEN llm_json IS NOT NULL
                    AND market_median IS NOT NULL AND excluded.market_median IS NOT NULL
                    AND abs(excluded.market_median - market_median)
                        > max(50, market_median * 0.02)
                   THEN 1 ELSE llm_stale END,
                 scored_at = excluded.scored_at""",
            (
                item_id, watch_id, result.score, result.verdict, market.median, market.p25,
                market.p75, market.minimum, market.maximum, market.basis, market.count,
                result.discount_pct, result.spec_key, result.match_state or "ok",
                json.dumps(result.breakdown, ensure_ascii=False),
                json.dumps(result.flags, ensure_ascii=False),
                json.dumps(result.reasons, ensure_ascii=False), now_iso(),
            ),
        )


def score_set_llm(item_id: str, watch_id: int, payload: dict, *, input_hash: str = "") -> None:
    """写 AI 复核。

    成功（有 ai_delta、没 error）→ 覆盖派生列并清除过期标记；
    失败 → 只记错误与时间，保留上一份加减分，避免一次失败把好结果清掉。
    """
    ok = payload.get("ai_delta") is not None and not payload.get("error")
    confidence = payload.get("confidence")
    ai_delta = payload.get("ai_delta") if ok else None
    with db() as conn:
        conn.execute(
            """UPDATE scores SET
                 llm_json = ?, llm_at = ?, llm_error = ?,
                 llm_confidence = COALESCE(?, llm_confidence),
                 llm_ai_score   = COALESCE(?, llm_ai_score),
                 llm_stale      = CASE WHEN ? THEN 0 ELSE llm_stale END,
                 llm_input_hash = CASE WHEN ? <> '' THEN ? ELSE llm_input_hash END
               WHERE item_id = ? AND watch_id = ?""",
            (
                json.dumps(payload, ensure_ascii=False), now_iso(),
                payload.get("error") or "",
                confidence, ai_delta, 1 if ok else 0,
                input_hash, input_hash,
                item_id, watch_id,
            ),
        )


def score_get(item_id: str, watch_id: int) -> Optional[dict]:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM scores WHERE item_id = ? AND watch_id = ?", (item_id, watch_id)
        ).fetchone()
    return _decode_item(row) if row else None


def score_ids(watch_id: int) -> set[str]:
    """这个关注下已经评过分的商品。一次查完，别在循环里逐条查。"""
    with db() as conn:
        return {
            row["item_id"]
            for row in conn.execute("SELECT item_id FROM scores WHERE watch_id = ?", (watch_id,))
        }


def score_best_for_item(item_id: str) -> Optional[dict]:
    """这条商品在所有关注下的最高分，手动 AI 复核默认用它。"""
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM scores WHERE item_id = ? ORDER BY score DESC LIMIT 1", (item_id,)
        ).fetchone()
    return _decode_item(row) if row else None


# 复核失败的条目冷却一段时间再重试，避免每个闲时循环都拿同一个报错反复烧 token
LLM_ERROR_RETRY_MINUTES = 10


def _llm_retry_cutoff() -> str:
    return (datetime.now() - timedelta(minutes=LLM_ERROR_RETRY_MINUTES)).isoformat(timespec="seconds")


def scores_pending_llm(watch_id: int, min_score: int = 0, limit: int = 8) -> list[dict]:
    """本关注下从未有过成功 AI 结论的分数；只复核新商品和上次报错的。

    默认 min_score=0 即所有未复核商品都排进来；传 min_score 可只挑过线的。
    已售/下架、以及规格写错/全未命中的商品不再浪费 AI 复核。
    结论过期（llm_stale=1）的商品不自动重跑，留给用户手动复核。
    报错的条目冷却 10 分钟再重试。
    """
    sql = """
        SELECT sc.item_id, sc.watch_id, sc.score, sc.verdict, sc.market_median, sc.market_p25,
               sc.market_p75, sc.market_min, sc.market_max, sc.market_basis, sc.market_count,
               sc.discount_pct, sc.spec_key, sc.match_state, sc.breakdown_json, sc.flags_json,
               sc.reasons_json, sc.llm_json, sc.llm_verdict, sc.llm_stale,
               sc.llm_error, sc.llm_at
        FROM scores sc
        JOIN items i ON i.item_id = sc.item_id
        WHERE sc.watch_id = ?
          AND i.sold_at IS NULL
          AND sc.score >= ?
          AND COALESCE(sc.match_state, 'ok') NOT IN ('conflict', 'miss')
          AND json_extract(sc.llm_json, '$.ai_delta') IS NULL
          AND (
            COALESCE(sc.llm_stale, 0) = 0
            OR COALESCE(sc.llm_error, '') <> ''
            OR COALESCE(json_extract(sc.llm_json, '$.error'), '') <> ''
          )
          AND (
            (COALESCE(sc.llm_error, '') = ''
             AND COALESCE(json_extract(sc.llm_json, '$.error'), '') = '')
            OR sc.llm_at IS NULL OR sc.llm_at <= ?
          )
        ORDER BY sc.score DESC
        LIMIT ?
    """
    with db() as conn:
        rows = conn.execute(sql, (watch_id, min_score, _llm_retry_cutoff(), limit)).fetchall()
    return [_decode_item(row) for row in rows]


def scores_pending_llm_all(
    min_score: int = 0,
    limit: int = 8,
    watch_ids: Optional[list[int]] = None,
) -> list[dict]:
    """在跑（已启用）且开了 AI 的关注里，闲时要复核的候选。按分数从高到低。

    默认 min_score=0：不再只挑高分头部，所有从未复核的在售商品都排队（全部复核）。
    结论过期（llm_stale=1）的不自动重跑，留给用户手动复核。
    `watch_ids` 为空列表表示一个在跑的关注都没有，直接不挑。
    传入具体 id 时只在这些关注里挑，暂停的关注不会进候选。
    """
    if watch_ids is not None and not watch_ids:
        return []
    sql = """
        SELECT sc.item_id, sc.watch_id, sc.score, sc.verdict, sc.market_median, sc.market_p25,
               sc.market_p75, sc.market_min, sc.market_max, sc.market_basis, sc.market_count,
               sc.discount_pct, sc.spec_key, sc.match_state, sc.breakdown_json, sc.flags_json,
               sc.reasons_json, sc.llm_json, sc.llm_verdict, sc.llm_stale,
               sc.llm_error, sc.llm_at
        FROM scores sc
        JOIN items i ON i.item_id = sc.item_id
        JOIN watches w ON w.id = sc.watch_id
        WHERE i.sold_at IS NULL
          AND w.enabled = 1
          AND w.use_llm = 1
          AND sc.score >= ?
          AND COALESCE(sc.match_state, 'ok') NOT IN ('conflict', 'miss')
          AND json_extract(sc.llm_json, '$.ai_delta') IS NULL
          AND (
            COALESCE(sc.llm_stale, 0) = 0
            OR COALESCE(sc.llm_error, '') <> ''
            OR COALESCE(json_extract(sc.llm_json, '$.error'), '') <> ''
          )
          AND (
            (COALESCE(sc.llm_error, '') = ''
             AND COALESCE(json_extract(sc.llm_json, '$.error'), '') = '')
            OR sc.llm_at IS NULL OR sc.llm_at <= ?
          )
    """
    params: list[Any] = [min_score, _llm_retry_cutoff()]
    if watch_ids:
        sql += f" AND sc.watch_id IN ({','.join('?' * len(watch_ids))})"
        params.extend(int(wid) for wid in watch_ids)
    sql += " ORDER BY sc.score DESC LIMIT ?"
    params.append(limit)
    with db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_decode_item(row) for row in rows]


# --------------------------------------------------------------------------- 卖家
def _crossed(old: Any, new: Any, threshold: float) -> bool:
    """是否跨过某个阈值（比如「像商家」的在售件数分界）。"""
    if old is None or new is None:
        return False
    return (float(old) < threshold) != (float(new) < threshold)


def _seller_material_change(old: Any, seller: SellerInfo) -> bool:
    """卖家画像变化到会影响判断时，才作废该卖家所有商品的 AI 复核。"""
    if (old["credit_level"], old["credit_text"] or "", bool(old["zhima"]), bool(old["real_name"]),
            old["city"] or "") != (
            seller.credit_level, seller.credit_text or "", bool(seller.zhima),
            bool(seller.real_name), seller.city or ""):
        return True
    if old["reply_ratio"] is not None and seller.reply_ratio is not None \
            and abs(float(old["reply_ratio"]) - float(seller.reply_ratio)) >= 5:
        return True
    if old["good_ratio"] is not None and seller.good_ratio is not None \
            and abs(float(old["good_ratio"]) - float(seller.good_ratio)) >= 3:
        return True
    return _crossed(old["item_count"], seller.item_count, 80) or _crossed(
        old["item_count"], seller.item_count, 150
    )


def seller_upsert(seller: SellerInfo) -> None:
    with db() as conn:
        old = conn.execute(
            "SELECT credit_level, credit_text, zhima, real_name, city, reply_ratio, "
            "good_ratio, item_count FROM sellers WHERE seller_id = ?",
            (seller.seller_id,),
        ).fetchone()
        material = old is not None and _seller_material_change(old, seller)
        profile_json = None
        profile_at = None
        if seller.listings or seller.ratings or seller.profile_summary:
            profile_json = json.dumps(
                {
                    "listings": seller.listings,
                    "ratings": seller.ratings,
                    "summary": seller.profile_summary,
                    "seller_rate": seller.seller_rate,
                    "buyer_rate": seller.buyer_rate,
                },
                ensure_ascii=False,
            )
            profile_at = now_iso()
        conn.execute(
            """INSERT INTO sellers(seller_id, nick, city, reg_days, item_count, sold_count,
                credit_level, credit_text, zhima, real_name, reply_ratio, good_ratio, rate_total,
                tags_json, raw_json, profile_json, profile_at, fetched_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(seller_id) DO UPDATE SET
                 nick=excluded.nick, city=excluded.city, reg_days=excluded.reg_days,
                 item_count=excluded.item_count, sold_count=excluded.sold_count,
                 credit_level=excluded.credit_level, credit_text=excluded.credit_text,
                 zhima=excluded.zhima, real_name=excluded.real_name,
                 reply_ratio=excluded.reply_ratio, good_ratio=excluded.good_ratio,
                 rate_total=excluded.rate_total, tags_json=excluded.tags_json,
                 raw_json=excluded.raw_json,
                 profile_json=COALESCE(excluded.profile_json, sellers.profile_json),
                 profile_at=COALESCE(excluded.profile_at, sellers.profile_at),
                 fetched_at=excluded.fetched_at""",
            (
                seller.seller_id, seller.nick, seller.city, seller.reg_days, seller.item_count,
                seller.sold_count, seller.credit_level, seller.credit_text, int(seller.zhima),
                int(seller.real_name), seller.reply_ratio, seller.good_ratio, seller.rate_total,
                json.dumps(seller.tags, ensure_ascii=False),
                json.dumps(seller.raw, ensure_ascii=False),
                profile_json, profile_at, now_iso(),
            ),
        )
        if material:
            conn.execute(
                "UPDATE scores SET llm_stale = 1 "
                "WHERE llm_json IS NOT NULL AND COALESCE(llm_stale, 0) = 0 "
                "AND item_id IN (SELECT item_id FROM items WHERE seller_id = ?)",
                (seller.seller_id,),
            )


def seller_get(seller_id: str) -> Optional[dict]:
    with db() as conn:
        row = conn.execute("SELECT * FROM sellers WHERE seller_id = ?", (seller_id,)).fetchone()
    if not row:
        return None
    data = dict(row)
    try:
        data["tags"] = json.loads(data.get("tags_json") or "[]")
    except json.JSONDecodeError:
        data["tags"] = []
    try:
        data["profile"] = json.loads(data.get("profile_json") or "{}") or {}
    except json.JSONDecodeError:
        data["profile"] = {}
    return data


# --------------------------------------------------------------------------- AI 对话
def followup_add(item_id: str, watch_id: Optional[int], role: str, text: str,
                 payload: Optional[dict] = None) -> int:
    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO ai_followups(item_id, watch_id, role, text, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, watch_id, role, text[:4000],
             json.dumps(payload or {}, ensure_ascii=False), now_iso()),
        )
        return int(cursor.lastrowid)


def followups_for_item(item_id: str, watch_id: Optional[int] = None,
                       limit: int = 30) -> list[dict]:
    sql = "SELECT * FROM ai_followups WHERE item_id = ?"
    params: list[Any] = [item_id]
    if watch_id is not None:
        sql += " AND watch_id = ?"
        params.append(watch_id)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(max(1, limit))
    with db() as conn:
        rows = conn.execute(sql, params).fetchall()
    out: list[dict] = []
    for row in rows:
        entry = dict(row)
        try:
            entry["payload"] = json.loads(entry.pop("payload_json", None) or "{}")
        except json.JSONDecodeError:
            entry["payload"] = {}
        out.append(entry)
    return out


# --------------------------------------------------------------------------- 消息审计
def _decode_message(row: Any) -> dict:
    data = dict(row)
    try:
        data["raw"] = json.loads(data.get("raw_json") or "{}")
    except json.JSONDecodeError:
        data["raw"] = {}
    return data


def message_add(
    *,
    item_id: str,
    text: str,
    status: str,
    account: str = "",
    seller_id: str = "",
    seller_nick: str = "",
    reason: str = "",
    chat_url: str = "",
    mode: str = "",
    waited_ms: int = 0,
    screenshot: str = "",
    raw: Optional[dict] = None,
    request_id: Optional[str] = None,
) -> Optional[int]:
    """写一条发送审计。request_id 重复时返回 None，调用方据此判定幂等命中。"""
    rid = (request_id or "").strip() or None
    with db() as conn:
        cursor = conn.execute(
            """INSERT INTO messages(request_id, item_id, account, seller_id, seller_nick, text,
                status, reason, chat_url, mode, waited_ms, screenshot, raw_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(request_id) DO NOTHING""",
            (
                rid, item_id, account, seller_id, seller_nick, text,
                status, reason, chat_url, mode, int(waited_ms), screenshot,
                json.dumps(raw or {}, ensure_ascii=False), now_iso(),
            ),
        )
        if cursor.rowcount == 0:
            return None
        return int(cursor.lastrowid)


def message_by_request(request_id: str) -> Optional[dict]:
    rid = (request_id or "").strip()
    if not rid:
        return None
    with db() as conn:
        row = conn.execute("SELECT * FROM messages WHERE request_id = ?", (rid,)).fetchone()
    return _decode_message(row) if row else None


def messages_for_item(item_id: str, limit: int = 5) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE item_id = ? ORDER BY id DESC LIMIT ?",
            (item_id, max(1, limit)),
        ).fetchall()
    return [_decode_message(row) for row in rows]


def message_last_sent_at(account: str) -> Optional[str]:
    with db() as conn:
        row = conn.execute(
            "SELECT created_at FROM messages WHERE account = ? AND status = 'sent' "
            "ORDER BY id DESC LIMIT 1",
            (account,),
        ).fetchone()
    return row["created_at"] if row else None


# --------------------------------------------------------------------------- 会话消息（监听 + AI 建议）
def _decode_chat(row: Any) -> dict:
    data = dict(row)
    try:
        data["raw"] = json.loads(data.get("raw_json") or "{}")
    except json.JSONDecodeError:
        data["raw"] = {}
    return data


def chat_message_add(
    *,
    item_id: str = "",
    seller_id: str = "",
    seller_nick: str = "",
    account: str = "",
    direction: str = "seller",
    role: str = "observed",
    text: str = "",
    fingerprint: str = "",
    state: str = "new",
    reply_to: Optional[int] = None,
    model: str = "",
    raw: Optional[dict] = None,
    created_at: str = "",
) -> Optional[int]:
    """写一条会话消息。fingerprint 重复时返回 None（幂等去重）。"""
    fp = (fingerprint or "").strip()
    if not fp:
        # 没给指纹时用内容兜底，避免同一条被重复提醒
        import hashlib
        fp = hashlib.sha1(
            f"{item_id}|{seller_id}|{direction}|{role}|{reply_to or 0}|{(text or '').strip()}".encode("utf-8")
        ).hexdigest()
    stamp = (created_at or "").strip() or now_iso()
    with db() as conn:
        cursor = conn.execute(
            """INSERT INTO chat_messages(item_id, seller_id, seller_nick, account, direction,
                    role, text, fingerprint, state, reply_to, model, raw_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(fingerprint) DO NOTHING""",
            (
                item_id, seller_id, seller_nick, account, direction, role, text,
                fp, state, reply_to, model,
                json.dumps(raw or {}, ensure_ascii=False), stamp,
            ),
        )
        return int(cursor.lastrowid) if cursor.rowcount else None


def chat_message_by_fingerprint(fp: str) -> Optional[dict]:
    with db() as conn:
        row = conn.execute("SELECT * FROM chat_messages WHERE fingerprint = ?", (fp,)).fetchone()
    return _decode_chat(row) if row else None


def chat_messages_for_item(item_id: str, limit: int = 50) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE item_id = ? ORDER BY id DESC LIMIT ?",
            (item_id, max(1, limit)),
        ).fetchall()
    return [_decode_chat(row) for row in rows]


def chat_observed_exists(item_id: str, seller_id: str = "") -> bool:
    """这个会话以前有没有监听到过卖家消息（用来区分「首次建基线」和「真新回复」）。"""
    sql = "SELECT 1 FROM chat_messages WHERE role = 'observed' AND direction = 'seller' AND item_id = ?"
    args: list = [item_id]
    if seller_id:
        sql += " AND seller_id = ?"
        args.append(seller_id)
    sql += " LIMIT 1"
    with db() as conn:
        return conn.execute(sql, args).fetchone() is not None


def item_has_sent_message(item_id: str) -> bool:
    """这个商品我们有没有成功发过消息（发过就说明会话是我们主动开的）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM messages WHERE item_id = ? AND status = 'sent' LIMIT 1",
            (item_id,),
        ).fetchone()
    return row is not None


def chat_last_observed_ts(item_id: str, seller_id: str = "") -> int:
    """最近一条已监听消息的时间戳（毫秒），存在 raw.ts 里；没有则 0。"""
    sql = ("SELECT raw_json FROM chat_messages WHERE role = 'observed' AND direction = 'seller' AND item_id = ?")
    args: list = [item_id]
    if seller_id:
        sql += " AND seller_id = ?"
        args.append(seller_id)
    sql += " ORDER BY id DESC LIMIT 20"
    latest = 0
    with db() as conn:
        for row in conn.execute(sql, args).fetchall():
            raw = row["raw_json"] if row is not None else None
            if not raw:
                continue
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(data, dict):
                try:
                    latest = max(latest, int(data.get("ts") or 0))
                except (TypeError, ValueError):
                    continue
    return latest


def chat_monitor_candidates(limit: int = 10) -> list[dict]:
    """会话列表抓不到时的降级候选：本地库里「有来往」的商品会话。

    只挑我们发过消息或已经有会话历史的商品——没来往的商品不该每轮都去翻。
    """
    with db() as conn:
        rows = conn.execute(
            """SELECT i.item_id, i.seller_id, i.seller_nick, i.title,
                       COALESCE(
                           (SELECT MAX(m.created_at) FROM messages m WHERE m.item_id = i.item_id),
                           (SELECT MAX(cm.created_at) FROM chat_messages cm WHERE cm.item_id = i.item_id),
                           i.last_seen_at
                       ) AS last_at
                FROM items i
                WHERE i.seller_id GLOB '[0-9]*'
                  AND i.seller_id <> ''
                  AND (
                      EXISTS (SELECT 1 FROM messages m WHERE m.item_id = i.item_id)
                      OR EXISTS (SELECT 1 FROM chat_messages cm WHERE cm.item_id = i.item_id)
                  )
                ORDER BY last_at DESC
                LIMIT ?""",
            (max(1, limit),),
        ).fetchall()
    return [dict(row) for row in rows]


def chat_pending_observed(limit: int = 50) -> list[dict]:
    """待生成建议的新消息：卖家方向、observed、state=new。给 AI 建议循环用。"""
    with db() as conn:
        rows = conn.execute(
            """SELECT * FROM chat_messages
                WHERE role = 'observed' AND direction = 'seller' AND state = 'new'
                ORDER BY id ASC LIMIT ?""",
            (max(1, limit),),
        ).fetchall()
    return [_decode_chat(row) for row in rows]


def chat_has_suggestion_for(observed_id: int) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM chat_messages WHERE role = 'suggestion' AND reply_to = ? LIMIT 1",
            (observed_id,),
        ).fetchone()
    return row is not None


def chat_mark_state(message_id: int, state: str) -> None:
    with db() as conn:
        conn.execute("UPDATE chat_messages SET state = ? WHERE id = ?", (state, message_id))


def chat_mark_read(item_id: str = "") -> None:
    """把新消息标成已读。item_id 为空时全部标已读。"""
    with db() as conn:
        if item_id:
            conn.execute(
                """UPDATE chat_messages SET state = 'seen'
                    WHERE role = 'observed' AND direction = 'seller' AND state = 'new' AND item_id = ?""",
                (item_id,),
            )
        else:
            conn.execute(
                """UPDATE chat_messages SET state = 'seen'
                    WHERE role = 'observed' AND direction = 'seller' AND state = 'new'"""
            )


def chat_suggestion_mark(suggestion_id: int, state: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE chat_messages SET state = ? WHERE id = ? AND role = 'suggestion'",
            (state, suggestion_id),
        )


def chat_mark_seen_before(cutoff_iso: str) -> None:
    """把早于某时间的 new 消息标成 seen（避免每次重启都翻旧账）。"""
    with db() as conn:
        conn.execute(
            """UPDATE chat_messages SET state = 'seen'
                WHERE role = 'observed' AND direction = 'seller' AND state = 'new' AND created_at < ?""",
            (cutoff_iso,),
        )


def chat_conversations(limit: int = 50, *, only_new: bool = False) -> list[dict]:
    """按 (item_id, seller_id) 聚合的会话列表，给前端「会话」页用。

    每个会话带最后一条消息、未处理数、是否已发过开场白。
    """
    where = "WHERE cm.direction = 'seller'" if only_new else ""
    with db() as conn:
        rows = conn.execute(
            f"""SELECT cm.item_id, cm.seller_id,
                       MAX(cm.seller_nick) AS seller_nick,
                       MAX(i.title) AS title,
                       MAX(i.link) AS link,
                       MAX(cm.created_at) AS last_at,
                       SUM(CASE WHEN cm.state = 'new' AND cm.role = 'observed' THEN 1 ELSE 0 END) AS new_count
                FROM chat_messages cm
                LEFT JOIN items i ON i.item_id = cm.item_id
                {where}
                GROUP BY cm.item_id, cm.seller_id
                ORDER BY last_at DESC
                LIMIT ?""",
            (max(1, limit),),
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            last = conn.execute(
                """SELECT text, direction, role, created_at FROM chat_messages
                    WHERE item_id = ? AND seller_id = ? AND role = 'observed'
                    ORDER BY id DESC LIMIT 1""",
                (data["item_id"], data["seller_id"]),
            ).fetchone()
            data["last_text"] = last["text"] if last else ""
            data["last_direction"] = last["direction"] if last else ""
            sent = conn.execute(
                """SELECT 1 FROM messages WHERE item_id = ? AND status = 'sent' LIMIT 1""",
                (data["item_id"],),
            ).fetchone()
            data["contacted"] = bool(sent)
            out.append(data)
    return out


def chat_unseen_count() -> int:
    with db() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM chat_messages
                WHERE role = 'observed' AND direction = 'seller' AND state = 'new'"""
        ).fetchone()
    return int(row["n"]) if row else 0


_AUTO_ELIGIBLE = """
    FROM items i JOIN scores s ON s.item_id=i.item_id
    JOIN watches w ON w.id=s.watch_id
    WHERE w.enabled=1 AND i.sold_at IS NULL
      AND i.seller_id != '' AND i.seller_id NOT GLOB '*[^0-9]*'
      AND s.score >= ? AND COALESCE(s.match_state,'ok') NOT IN ('conflict','miss')
      AND s.llm_stale=0
      AND datetime(i.last_seen_at) >= datetime('now','localtime','-1 day')
      AND datetime(s.scored_at) >= datetime('now','localtime','-1 day')
"""
_AUTO_USED = """SELECT COUNT(*) FROM send_ledger
    WHERE request_id LIKE 'auto:%' AND created_at >= ?
    AND status IN ('sent','unconfirmed','pending')"""


def auto_send_candidates(min_score: int, limit: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            """WITH ranked AS (
                SELECT i.item_id, i.title, i.price, i.seller_id, i.seller_nick, i.desc,
                       i.labels_json, s.score, s.llm_json, s.watch_id, i.last_seen_at,
                       ROW_NUMBER() OVER (PARTITION BY i.item_id ORDER BY s.score DESC,s.watch_id) AS rn
            """ + _AUTO_ELIGIBLE + """
                AND NOT EXISTS (SELECT 1 FROM send_ledger l WHERE l.item_id=i.item_id)
            ) SELECT * FROM ranked WHERE rn=1 ORDER BY score DESC,last_seen_at DESC LIMIT ?""",
            (int(min_score), max(1, limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def auto_send_count_since(since_iso: str) -> int:
    with db() as conn:
        return int(conn.execute(_AUTO_USED, (since_iso,)).fetchone()[0])


def reserve_send(rid: str, item_id: str, seller_id: str, auto_watch: int | None,
                 *, check_only: bool = False) -> bool:
    """选中商品后及点击前重新核对。异常中断的 pending 继续占用额度。"""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        settings = dict(conn.execute("SELECT key,value FROM settings"))
        if settings.get("contact_enabled") != "1":
            return False
        stamp = now_iso()
        if auto_watch is not None:
            if settings.get("chat_auto_send_enabled") != "1":
                return False
            try:
                minimum = max(1, int(settings.get("chat_auto_send_min_score", "85")))
                limit = int(settings.get("chat_auto_send_daily_limit", "10"))
            except ValueError:
                return False
            if limit < 1:
                return False
            if not conn.execute("SELECT 1 " + _AUTO_ELIGIBLE + """
                    AND i.item_id=? AND i.seller_id=? AND s.watch_id=?
                    AND NOT EXISTS (SELECT 1 FROM send_ledger l
                        WHERE l.item_id=i.item_id AND l.request_id!=?)""",
                    (minimum, item_id, seller_id, auto_watch, rid)).fetchone():
                return False
            today = stamp[:10] + "T00:00:00"
            used = conn.execute(_AUTO_USED + " AND request_id!=?", (today, rid)).fetchone()[0]
            if used >= limit:
                return False
        if check_only:
            cursor = conn.execute("""UPDATE send_ledger SET created_at=?
                WHERE request_id=? AND item_id=? AND status='pending'""", (stamp, rid, item_id))
        else:
            cursor = conn.execute("INSERT OR IGNORE INTO send_ledger VALUES (?,?, 'pending',?)",
                                  (rid, item_id, stamp))
        conn.execute("COMMIT")
        return cursor.rowcount == 1


# --------------------------------------------------------------------------- 告警与运行
def alert_exists(item_id: str, watch_id: int, price: Optional[float]) -> bool:
    """同一个商品同一个价格只推一次：分数微调不该重复打扰。"""
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM alerts WHERE ok=1 AND item_id = ? AND watch_id = ? AND price IS ?",
            (item_id, watch_id, price),
        ).fetchone()
    return row is not None


def _after(seconds: int) -> str:
    return (datetime.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def claim_alert(item_id: str, watch_id: int, price: Optional[float], score: int,
                *, defer: bool = False) -> dict | None:
    """等待 AI 最多两分钟。投递前领取短租约，避免扫描与重试并发推送。"""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT * FROM alerts WHERE item_id=? AND watch_id=? AND price IS ?
                              ORDER BY ok DESC LIMIT 1""", (item_id, watch_id, price)).fetchone()
        if row is None:
            cursor = conn.execute("""INSERT INTO alerts(item_id,watch_id,price,score,channel,due_at,created_at)
                VALUES (?,?,?,?,?,?,?)""", (item_id, watch_id, price, score,
                                            "await_ai" if defer else "", _after(120), now_iso()))
            row = conn.execute("SELECT * FROM alerts WHERE id=?", (cursor.lastrowid,)).fetchone()
        elif (defer or row["ok"] or row["attempts"] >= 4 or
              (row["channel"] != "await_ai" and (row["due_at"] or "") > now_iso())):
            return None
        if not defer:
            conn.execute("UPDATE alerts SET channel='sending', due_at=?, score=? WHERE id=?",
                         (_after(300), score, row["id"]))
        conn.execute("COMMIT")
        return dict(row)


def delay_alert(alert_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE alerts SET due_at=? WHERE id=? AND ok=0", (_after(300), alert_id))


def finish_alert(row: dict, results: dict[str, bool], payload: dict) -> int:
    failed = ",".join(channel for channel, ok in results.items() if not ok)
    attempts = row["attempts"] + 1
    delay = [60, 300, 900][attempts - 1] if failed and attempts < 4 else None
    with db() as conn:
        conn.execute("""UPDATE alerts SET channel=?,ok=?,payload_json=?,failed_channels=?,
            attempts=?,due_at=?,created_at=? WHERE id=?""",
            (",".join(results) or "console", int(not failed), json.dumps(payload, ensure_ascii=False),
             failed, attempts, _after(delay) if delay else None, now_iso(), row["id"]))
    return attempts


def due_alerts() -> list[dict]:
    with db() as conn:
        return [dict(row) for row in conn.execute("""
            SELECT a.* FROM alerts a JOIN watches w ON w.id=a.watch_id
              JOIN items i ON i.item_id=a.item_id
              JOIN scores s ON s.item_id=a.item_id AND s.watch_id=a.watch_id
            WHERE a.ok=0 AND a.due_at<=? AND w.enabled=1 AND w.notify=1
              AND i.price IS a.price AND i.sold_at IS NULL AND s.score>=w.min_score
            ORDER BY a.due_at LIMIT 20""", (now_iso(),))]


def alert_add(item_id: str, watch_id: int, price: Optional[float], score: int,
              channel: str, ok: bool, payload: dict) -> None:
    row = claim_alert(item_id, watch_id, price, score)
    if row:
        finish_alert(row, {channel: ok}, payload)


def run_start(watch_id: int) -> int:
    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO runs(watch_id, started_at, status) VALUES (?, ?, 'running')",
            (watch_id, now_iso()),
        )
        return int(cursor.lastrowid)


def run_finish(run_id: int, **fields: Any) -> None:
    allowed = {"found", "new_items", "scored", "alerted", "status", "error", "stats_json"}
    payload = {k: v for k, v in fields.items() if k in allowed}
    if "stats_json" in payload and not isinstance(payload["stats_json"], str):
        payload["stats_json"] = json.dumps(payload["stats_json"], ensure_ascii=False)
    payload["finished_at"] = now_iso()
    columns = ", ".join(f"{key} = ?" for key in payload)
    with db() as conn:
        conn.execute(f"UPDATE runs SET {columns} WHERE id = ?", (*payload.values(), run_id))


def runs_mark_interrupted(message: str = "服务重启，这一轮被中断") -> int:
    """进程退出时没跑完的那一轮，别让它永远停在「进行中」。"""
    with db() as conn:
        cursor = conn.execute(
            "UPDATE runs SET status = 'error', error = ?, finished_at = ? WHERE status = 'running'",
            (message, now_iso()),
        )
        return int(cursor.rowcount)


def runs_list(limit: int = 30) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            """SELECT r.*, w.name AS watch_name, w.keyword FROM runs r
               LEFT JOIN watches w ON w.id = r.watch_id
               ORDER BY r.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    out = []
    for row in rows:
        data = dict(row)
        try:
            data["stats"] = json.loads(data.get("stats_json") or "{}")
        except json.JSONDecodeError:
            data["stats"] = {}
        out.append(data)
    return out


def overview_stats() -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    with db() as conn:
        total_items = conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"]
        active_items = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE sold_at IS NULL"
        ).fetchone()["n"]
        sold_items = int(total_items) - int(active_items)
        today_items = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE first_seen_at LIKE ?", (f"{today}%",)
        ).fetchone()["n"]
        today_runs = conn.execute(
            "SELECT COUNT(*) AS n FROM runs WHERE started_at LIKE ?", (f"{today}%",)
        ).fetchone()["n"]
        alerts_today = conn.execute(
            "SELECT COUNT(*) AS n FROM alerts WHERE created_at LIKE ? AND ok = 1", (f"{today}%",)
        ).fetchone()["n"]
        avg_score = conn.execute(
            """SELECT AVG(score) AS s FROM scores s JOIN items i ON i.item_id = s.item_id
               WHERE i.sold_at IS NULL"""
        ).fetchone()["s"]
        by_verdict = {
            row["verdict"]: row["n"]
            for row in conn.execute(
                """SELECT s.verdict, COUNT(*) AS n FROM scores s
                   JOIN items i ON i.item_id = s.item_id
                   WHERE i.sold_at IS NULL GROUP BY s.verdict"""
            )
        }
        last_run = conn.execute("SELECT started_at, status FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        watch_count = conn.execute("SELECT COUNT(*) AS n FROM watches WHERE enabled = 1").fetchone()["n"]
        best = conn.execute(
            """SELECT i.title, i.price, s.score FROM scores s JOIN items i ON i.item_id = s.item_id
               WHERE i.sold_at IS NULL
               ORDER BY s.score DESC, s.discount_pct DESC LIMIT 1"""
        ).fetchone()
    return {
        "total_items": int(total_items),
        "active_items": int(active_items),
        "sold_items": sold_items,
        "today_items": int(today_items),
        "today_runs": int(today_runs),
        "alerts_today": int(alerts_today),
        "avg_score": round(float(avg_score), 1) if avg_score else None,
        "by_verdict": by_verdict,
        "active_watches": int(watch_count),
        "last_run": dict(last_run) if last_run else None,
        "best": dict(best) if best else None,
    }


def price_trend(days: int = 14, watch_id: Optional[int] = None) -> list[dict]:
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    sql = """SELECT substr(seen_at, 1, 10) AS day, COUNT(*) AS n, AVG(price) AS avg_price,
                    MIN(price) AS min_price
             FROM snapshots WHERE seen_at >= ?"""
    params: list[Any] = [since]
    if watch_id:
        sql += " AND watch_id = ?"
        params.append(watch_id)
    sql += " GROUP BY day ORDER BY day"
    with db() as conn:
        return [dict(row) for row in conn.execute(sql, params)]
