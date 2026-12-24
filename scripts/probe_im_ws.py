"""一次性诊断脚本：抓 /im 页面（列表/会话）的 WS 帧、网络响应与 DOM，用于校准只读监听。

只导航、只读取，不点击、不发送。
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
from hunter.goofish.session import CHAT_URL, IM_INBOX_URL, BrowserHub  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description="抓 /im 页面的 WS 帧")
    parser.add_argument("--url", default="")
    parser.add_argument("--item", default="")
    parser.add_argument("--seller", default="")
    parser.add_argument("--sid", default="")
    parser.add_argument("--mode", choices=("mobile", "desktop"), default="mobile")
    parser.add_argument("--wait", type=float, default=18.0)
    args = parser.parse_args()

    if args.url:
        target_url = args.url
    elif args.item and args.seller:
        target_url = CHAT_URL.format(item_id=args.item, seller_id=args.seller)
        if args.sid:
            target_url += f"&sid={args.sid}"
    else:
        target_url = IM_INBOX_URL

    PATHS.ensure()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = PATHS.shots / f"im_ws_{stamp}.json"
    frames: list[dict] = []
    responses: list[dict] = []
    hub = BrowserHub()
    try:
        async with hub.session_lock("default"):
            ctx = await hub.context("default", headless=True, mobile=(args.mode == "mobile"))
            page = await ctx.new_page()

            def on_ws(ws):
                frames.append({"event": "open", "url": ws.url})

                def on_frame(payload):
                    try:
                        text = payload.decode("utf-8", "ignore") if isinstance(payload, bytes) else str(payload)
                    except Exception:  # noqa: BLE001
                        return
                    frames.append({"url": ws.url, "body": text[:2_000_000]})

                ws.on("framereceived", on_frame)

            async def on_response(resp):
                if "idlemessage" not in resp.url:
                    return
                try:
                    body = await resp.text()
                except Exception:  # noqa: BLE001
                    return
                responses.append({"url": resp.url[:300], "body": body[:200_000]})

            page.on("websocket", on_ws)
            page.on("response", on_response)
            await page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
            await asyncio.sleep(args.wait)
            report = {
                "target": target_url,
                "mode": args.mode,
                "final_url": page.url,
                "frames": frames,
                "responses": responses,
            }
            try:
                report["title"] = await page.title()
                report["text"] = (await page.inner_text("body"))[:1500]
                report["html_head"] = (await page.content())[:3000]
                shot = PATHS.shots / f"im_ws_{stamp}.png"
                await page.screenshot(path=str(shot), full_page=False, timeout=10_000)
                report["screenshot"] = str(shot)
            except Exception as exc:  # noqa: BLE001
                report["domError"] = str(exc)
            target.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
            print("saved", target)
            print("final_url", page.url)
            print("frames", len(frames), "responses", len(responses))
            await page.close()
    finally:
        try:
            await hub.close_all()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
