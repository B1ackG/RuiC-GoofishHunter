"""探测闲鱼 IM 会话列表与会话页：只导航、只截图、只 evaluate，绝不发送。

用法（在项目根目录，先停掉本地服务，独占浏览器 profile）：
    .venv/Scripts/python scripts/probe_im.py
    .venv/Scripts/python scripts/probe_im.py --item 1101689613531 --seller 1086438692
    .venv/Scripts/python scripts/probe_im.py --mode desktop

产物：~/.ruic-goofish-hunter/shots/im_probe_*.png / .html / .json
用途：校准 JS_EXTRACT_IM_LIST / JS_EXTRACT_IM_MESSAGES 的选择器。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hunter.config import PATHS  # noqa: E402
from hunter.goofish.session import (  # noqa: E402
    CHAT_LOGIN_MARKERS,
    CHAT_RISK_MARKERS,
    CHAT_URL,
    IM_INBOX_URL,
    JS_EXTRACT_IM_LIST,
    JS_EXTRACT_IM_MESSAGES,
    BrowserHub,
)


async def _dump(hub: BrowserHub, ctx, url: str, prefix: str, stamp: str) -> dict:
    page = await ctx.new_page()
    shot = PATHS.shots / f"{prefix}_{stamp}.png"
    html = PATHS.shots / f"{prefix}_{stamp}.html"
    report: dict = {"url": url}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        await asyncio.sleep(6.0)
        report["final_url"] = page.url
        report["title"] = await page.title()
        report["login_redirect"] = "passport" in page.url or "/login" in page.url
        body = ""
        try:
            body = await page.inner_text("body")
        except Exception:  # noqa: BLE001
            pass
        report["body_head"] = body[:1500]
        report["risk_text"] = [m for m in CHAT_RISK_MARKERS if m in body]
        report["login_text"] = [m for m in CHAT_LOGIN_MARKERS if m in body]
        await page.screenshot(path=str(shot), full_page=True, timeout=10_000)
        html.write_text(await page.content(), encoding="utf-8")
        report["screenshot"] = str(shot)
        report["html"] = str(html)
    finally:
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass
    return report


async def main() -> int:
    parser = argparse.ArgumentParser(description="闲鱼 IM 只读探测")
    parser.add_argument("--account", default="default")
    parser.add_argument("--item", default="")
    parser.add_argument("--seller", default="")
    parser.add_argument("--mode", choices=("mobile", "desktop"), default="mobile")
    args = parser.parse_args()

    PATHS.ensure()
    hub = BrowserHub()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    report: dict = {"mode": args.mode, "account": args.account}
    try:
        async with hub.session_lock(args.account):
            await hub.ensure_login(args.account)
            if args.mode == "desktop":
                ctx = await hub.context(args.account, headless=False, minimized=False, mobile=False)
            else:
                ctx = await hub.context(args.account)

            # 1) 会话列表
            inbox_report = await _dump(hub, ctx, IM_INBOX_URL, "im_inbox", stamp)
            page = await ctx.new_page()
            try:
                await page.goto(IM_INBOX_URL, wait_until="domcontentloaded", timeout=45_000)
                await asyncio.sleep(6.0)
                await hub._detect_chat_wall(args.account, page)
                raw = await page.evaluate(JS_EXTRACT_IM_LIST)
                try:
                    inbox_report["extracted"] = json.loads(raw) if isinstance(raw, str) else raw
                except (json.JSONDecodeError, TypeError):
                    inbox_report["extracted_raw"] = str(raw)[:500]
            finally:
                await page.close()
            report["inbox"] = inbox_report

            # 2) 指定/第一个会话
            item_id, seller_id = args.item, args.seller
            if not item_id or not seller_id:
                convs = inbox_report.get("extracted") or []
                for conv in convs:
                    if conv.get("item_id") and conv.get("seller_id"):
                        item_id, seller_id = conv["item_id"], conv["seller_id"]
                        break
            if item_id and seller_id:
                conv_report = await _dump(hub, ctx, CHAT_URL.format(item_id=item_id, seller_id=seller_id),
                                          "im_conversation", stamp)
                page = await ctx.new_page()
                try:
                    await page.goto(CHAT_URL.format(item_id=item_id, seller_id=seller_id),
                                    wait_until="domcontentloaded", timeout=45_000)
                    await asyncio.sleep(6.0)
                    await hub._detect_chat_wall(args.account, page)
                    raw = await page.evaluate(JS_EXTRACT_IM_MESSAGES)
                    try:
                        conv_report["extracted"] = json.loads(raw) if isinstance(raw, str) else raw
                    except (json.JSONDecodeError, TypeError):
                        conv_report["extracted_raw"] = str(raw)[:500]
                finally:
                    await page.close()
                report["conversation"] = conv_report
            else:
                report["conversation"] = {"skipped": "列表里没抓到带 itemId+peerUserId 的会话，请用 --item/--seller 指定"}

            if args.mode == "desktop":
                await hub.restart(args.account)
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    finally:
        await hub.close()

    out = PATHS.shots / f"im_probe_{stamp}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n报告已写入：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
