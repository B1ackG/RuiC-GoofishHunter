"""通知：把「发现了什么」讲成一条能立刻做决定的消息。

设计要点：
- 只在分数过线时发，不重复发（同一商品同一分数只发一次）；
- 消息里一定带「市场价 + 省了多少 + 卖家画像 + 该问什么」；
- 静默时段只入站内收件箱，不推手机；
- desktop 渠道走本机系统 Toast，弹在当前虚拟桌面。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from datetime import datetime, time as dtime

import httpx

from hunter import httpclient
from hunter.logbus import BUS

# 已注册的 PowerShell AUMID：未打包应用也能弹出 Toast。
_POWERSHELL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def in_quiet_hours(spec: str) -> bool:
    """spec 形如 23:30-08:00，跨午夜。"""
    try:
        start_text, end_text = spec.split("-")
        start = dtime.fromisoformat(start_text.strip())
        end = dtime.fromisoformat(end_text.strip())
    except (ValueError, AttributeError):
        return False
    now = datetime.now().time()
    if start <= end:
        return start <= now <= end
    return now >= start or now <= end


def format_alert(item: dict, score: dict, *, base_url: str = "") -> tuple[str, str]:
    price = item.get("price") or 0
    median = score.get("market_median")
    discount = score.get("discount_pct")
    flags = score.get("flags") or []
    reasons = score.get("reasons") or []
    llm = score.get("llm") or {}

    lines = [f"{item.get('title', '')[:60]}"]
    price_line = f"¥{price:,.0f}"
    if median:
        price_line += f" · 中位 ¥{median:,.0f}"
    if discount:
        price_line += f" · 低 {discount:.0f}%"
    lines.append(price_line)
    if item.get("area"):
        lines.append(f"📍 {item['area']}" + (f" · {item['seller_nick']}" if item.get("seller_nick") else ""))
    detail_labels = item.get("labels_json") or {}
    if isinstance(detail_labels, dict):
        bits = [detail_labels.get(key) for key in ("成色", "拆修和功能", "存储容量") if detail_labels.get(key)]
        if bits:
            lines.append(" · ".join(bits))
    retail_price = llm.get("retail_price")
    retail_discount = llm.get("retail_discount_pct")
    if retail_price and retail_discount is not None:
        try:
            if float(retail_discount) >= 0:
                lines.append(f"一手价 ¥{float(retail_price):,.0f} · 低 {float(retail_discount):.0f}%")
            else:
                lines.append(f"一手价 ¥{float(retail_price):,.0f} · 高 {abs(float(retail_discount)):.0f}%")
        except (TypeError, ValueError):
            pass
    if reasons:
        lines.append("理由：" + "；".join(reasons[:3]))
    if flags:
        lines.append("注意：" + "、".join(flags[:4]))
    if llm.get("ask_seller"):
        lines.append(f"问卖家：{llm['ask_seller']}")
    if llm.get("summary"):
        lines.append(f"AI：{llm['summary']}")
    delta = llm.get("ai_delta")
    if delta is not None:
        lines.append(f"AI 加减：{int(delta):+d}")
    link = item.get("link") or f"https://www.goofish.com/item?id={item.get('item_id')}"
    lines.append(link)
    title = f"【{score.get('score', 0)}分·{score.get('verdict', '')}】{item.get('title', '')[:24]}"
    return title, "\n".join(lines)


def _channels(settings: dict[str, str]) -> list[str]:
    raw = settings.get("notify_channels") or ""
    return [chunk.strip() for chunk in raw.split(",") if chunk.strip()]


async def send(title: str, body: str, settings: dict[str, str]) -> dict[str, bool]:
    channels = _channels(settings)
    if not channels:
        return {}
    results: dict[str, bool] = {}
    remote = [channel for channel in channels if channel != "desktop"]
    if "desktop" in channels:
        try:
            results["desktop"] = await asyncio.to_thread(_send_desktop, title, body)
        except Exception as exc:  # noqa: BLE001
            results["desktop"] = False
            BUS.emit("warn", f"通知 desktop 发送失败：{exc}")
    if not remote:
        return results
    async with httpclient.async_client(timeout=12) as client:
        for channel in remote:
            try:
                results[channel] = await _send_one(client, channel, title, body, settings)
            except Exception as exc:  # noqa: BLE001
                results[channel] = False
                BUS.emit("warn", f"通知 {channel} 发送失败：{type(exc).__name__}")
    return results


async def _send_one(client: httpx.AsyncClient, channel: str, title: str, body: str,
                    settings: dict[str, str]) -> bool:
    if channel == "ntfy":
        url = settings.get("ntfy_url", "").strip()
        if not url:
            return False
        response = await client.post(url, content=body.encode("utf-8"),
                                     headers={"Title": title.encode("utf-8").decode("latin-1", "ignore"),
                                              "Tags": "moneybag"})
        return response.status_code < 300

    if channel == "bark":
        url = settings.get("bark_url", "").strip().rstrip("/")
        if not url:
            return False
        response = await client.post(f"{url}/{title}/{body}".replace("\n", " "),
                                     params={"group": "闲鱼猎手"})
        return response.status_code < 300

    if channel == "telegram":
        token = settings.get("telegram_token", "").strip()
        chat = settings.get("telegram_chat", "").strip()
        if not token or not chat:
            return False
        response = await client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": f"{title}\n\n{body}", "disable_web_page_preview": False},
        )
        return response.status_code < 300

    if channel == "wecom":
        url = settings.get("wecom_url", "").strip()
        if not url:
            return False
        response = await client.post(url, json={
            "msgtype": "markdown",
            "markdown": {"content": f"**{title}**\n{body}"},
        })
        return response.status_code < 300 and (response.json().get("errcode") == 0)

    if channel == "webhook":
        url = settings.get("webhook_url", "").strip()
        if not url:
            return False
        response = await client.post(url, json={"title": title, "body": body})
        return response.status_code < 300

    return False


def _send_desktop(title: str, body: str) -> bool:
    """当前虚拟桌面弹出系统 Toast。提示音只是附属，不算成功。"""
    if os.name != "nt":
        return False
    shown = _show_windows_toast(title, body)
    if shown:
        _beep()
    return shown


def _beep() -> bool:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        return True
    except Exception:  # noqa: BLE001
        return False


def _first_url(text: str) -> str:
    for line in text.splitlines():
        bit = line.strip()
        if bit.startswith("http://") or bit.startswith("https://"):
            return bit
    return ""


def _xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _toast_xml(title: str, body: str, launch: str) -> str:
    visual_body = "\n".join(body.splitlines()[:6])[:400]
    launch_attr = ""
    if launch:
        launch_attr = f' activationType="protocol" launch="{_xml_escape(launch)}"'
    return (
        f"<toast{launch_attr}>"
        "<visual><binding template=\"ToastGeneric\">"
        f"<text>{_xml_escape(title[:120])}</text>"
        f"<text>{_xml_escape(visual_body)}</text>"
        "</binding></visual>"
        '<audio silent="true"/>'
        "</toast>"
    )


def _temp_text(prefix: str, suffix: str, content: str) -> str:
    with tempfile.NamedTemporaryFile(
        "w", suffix=suffix, prefix=prefix, delete=False, encoding="utf-8",
    ) as handle:
        handle.write(content)
        return handle.name


def _powershell(script: str, timeout: int = 20) -> bool:
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-STA",
             "-WindowStyle", "Hidden", "-Command", script],
            capture_output=True, text=True, timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001
        BUS.emit("warn", f"本机通知发送失败：{exc}")
        return False
    if completed.returncode == 0:
        return True
    err = (completed.stderr or completed.stdout or "").strip()
    if err:
        BUS.emit("warn", f"本机通知脚本失败：{err[:240]}")
    return False


def _show_windows_toast(title: str, body: str) -> bool:
    xml = _toast_xml(title, body, _first_url(body))
    path = _temp_text("hunter-toast-", ".xml", xml)
    try:
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
            "ContentType = WindowsRuntime] | Out-Null\n"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
            "ContentType = WindowsRuntime] | Out-Null\n"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
            f"$xml.LoadXml([System.IO.File]::ReadAllText({_ps_quote(path)}, "
            "[System.Text.Encoding]::UTF8))\n"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
            f"$appId = {_ps_quote(_POWERSHELL_AUMID)}\n"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier"
            "($appId).Show($toast)\n"
            "Start-Sleep -Milliseconds 800\n"
        )
        return _powershell(script, timeout=12)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def digest_text(alerts: list[dict]) -> tuple[str, str]:
    lines = [f"本轮捡到 {len(alerts)} 条候选："]
    for entry in alerts[:8]:
        score = entry.get("score", {})
        item = entry.get("item", {})
        lines.append(
            f"· {score.get('score', 0)}分 ¥{item.get('price') or 0:,.0f} {item.get('title', '')[:28]}"
        )
    title = f"闲鱼猎手 · {len(alerts)} 条新候选"
    return title, "\n".join(lines)
