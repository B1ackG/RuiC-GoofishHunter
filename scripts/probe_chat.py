"""探测闲鱼会话页：只截图 + dump 选择器，绝不发送任何消息。

用法（在项目根目录）：
    .venv/Scripts/python scripts/probe_chat.py --mode mobile
    .venv/Scripts/python scripts/probe_chat.py --mode desktop --item 1101689613531 --seller 1086438692

不指定 --item/--seller 时，自动挑一条「有数字卖家 ID、分数最高」的商品。
--mode desktop 会拉起一个可见窗口，探测完自动重建回无头模式。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hunter import repo  # noqa: E402
from hunter.config import PATHS  # noqa: E402
from hunter.db import init_db  # noqa: E402
from hunter.goofish.session import (  # noqa: E402
    CHAT_LOGIN_MARKERS,
    CHAT_RISK_MARKERS,
    CHAT_URL,
    BrowserHub,
)


def pick_item() -> tuple[str, str, str]:
    with repo.db() as conn:
        row = conn.execute(
            """SELECT i.item_id, i.seller_id, i.title
               FROM items i
               LEFT JOIN scores s ON s.rowid = (
                   SELECT s2.rowid FROM scores s2 WHERE s2.item_id = i.item_id
                   ORDER BY s2.score DESC LIMIT 1
               )
               WHERE i.seller_id != '' AND i.sold_at IS NULL
               ORDER BY COALESCE(s.score, 0) DESC LIMIT 1"""
        ).fetchone()
    if not row:
        raise SystemExit("库里没有带数字卖家 ID 的在售商品，先跑一轮扫描。")
    return row["item_id"], row["seller_id"], row["title"]


async def main() -> int:
    parser = argparse.ArgumentParser(description="闲鱼会话页只读探测")
    parser.add_argument("--account", default="default")
    parser.add_argument("--item", default="")
    parser.add_argument("--seller", default="")
    parser.add_argument("--mode", choices=("mobile", "desktop"), default="mobile")
    args = parser.parse_args()

    init_db()
    PATHS.ensure()
    if args.item and args.seller:
        item_id, seller_id, title = args.item, args.seller, "(手动指定)"
    else:
        item_id, seller_id, title = pick_item()
    if not seller_id.isdigit():
        raise SystemExit(f"卖家 ID 不是明文数字：{seller_id!r}（列表里的加密 ID 不能用于聊天）")

    hub = BrowserHub()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shot = PATHS.shots / f"chat_probe_{args.mode}_{stamp}.png"
    html_path = PATHS.shots / f"chat_probe_{args.mode}_{stamp}.html"
    report: dict = {
        "mode": args.mode, "account": args.account, "item_id": item_id,
        "seller_id": seller_id, "title": title,
        "chat_url": CHAT_URL.format(item_id=item_id, seller_id=seller_id),
    }
    try:
        async with hub.session_lock(args.account):
            await hub.ensure_login(args.account)
            if args.mode == "desktop":
                ctx = await hub.context(args.account, headless=False, minimized=False, mobile=False)
            else:
                ctx = await hub.context(args.account)
            page = await ctx.new_page()
            try:
                await page.goto(report["chat_url"], wait_until="domcontentloaded", timeout=45_000)
                await asyncio.sleep(6.0)
                report["final_url"] = page.url
                report["title"] = await page.title()
                report["login_redirect"] = "passport" in page.url or "/login" in page.url
                body = ""
                try:
                    body = await page.inner_text("body")
                except Exception:  # noqa: BLE001
                    pass
                report["risk_text"] = [m for m in CHAT_RISK_MARKERS if m in body]
                report["login_text"] = [m for m in CHAT_LOGIN_MARKERS if m in body]
                report["app_gate"] = "打开闲鱼" in body or "下载闲鱼" in body
                report["dom"] = await hub._probe_chat_dom(page)
                await page.screenshot(path=str(shot), full_page=True, timeout=10_000)
                html_path.write_text(await page.content(), encoding="utf-8")
                report["screenshot"] = str(shot)
                report["html"] = str(html_path)
            finally:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
                if args.mode == "desktop":
                    await hub.restart(args.account)
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    finally:
        await hub.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
