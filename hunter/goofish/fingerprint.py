"""抓取用的浏览器指纹：和 Playwright storage_state 分开存。

扫码登录是桌面窗，扫描是移动端 UA。桌面指纹不能套到无头移动端上，
所以指纹写在 `{account}.fp.json`，不塞进会被 storage_state 覆盖的登录态文件。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from hunter.config import PATHS

# 视口/DPR 的合理区间。抓到的值一旦离谱（实测出现过 565410×1255134，可能是页面
# 缩放把 CSS 像素放大了上千倍），下一次冷启动会把这个尺寸直接塞给 Edge 当窗口大小，
# 浏览器建窗口时当场退出，Playwright 随后只报 TargetClosedError（看不出真因）。
MIN_VIEWPORT_WIDTH = 240
MAX_VIEWPORT_WIDTH = 4000
MIN_VIEWPORT_HEIGHT = 320
MAX_VIEWPORT_HEIGHT = 4000
MIN_DEVICE_SCALE_FACTOR = 0.5
MAX_DEVICE_SCALE_FACTOR = 5.0
DEFAULT_VIEWPORT = {"width": 412, "height": 915}
DEFAULT_DEVICE_SCALE_FACTOR = 1.0

CAPTURE_JS = """() => ({
    user_agent: navigator.userAgent,
    language: navigator.language,
    languages: Array.from(navigator.languages || []),
    max_touch_points: navigator.maxTouchPoints || 0,
    device_scale_factor: window.devicePixelRatio || 1,
    viewport: {width: window.innerWidth, height: window.innerHeight},
    timezone_id: Intl.DateTimeFormat().resolvedOptions().timeZone,
    is_mobile: /Mobile|Android|iPhone|iPad/i.test(navigator.userAgent),
})"""


def fingerprint_path(account: str, states_dir: Optional[Path] = None) -> Path:
    return (states_dir or PATHS.states) / f"{account}.fp.json"


def is_mobile_ua(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    return any(token in ua for token in ("mobile", "android", "iphone", "ipad"))


def is_mobile_fingerprint(fingerprint: Optional[dict]) -> bool:
    if not fingerprint:
        return False
    if fingerprint.get("is_mobile") is True:
        return True
    return is_mobile_ua(str(fingerprint.get("user_agent") or ""))


def _as_int(value: Any, default: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _as_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def sane_viewport(
    width: Any, height: Any, default: Optional[dict] = None
) -> dict:
    """把视口夹回可用区间：越界就整对退回默认值，绝不把离谱尺寸传给浏览器。"""
    fallback = default or DEFAULT_VIEWPORT
    dw = _as_int(fallback.get("width"), DEFAULT_VIEWPORT["width"])
    dh = _as_int(fallback.get("height"), DEFAULT_VIEWPORT["height"])
    w = _as_int(width, dw)
    h = _as_int(height, dh)
    if not MIN_VIEWPORT_WIDTH <= w <= MAX_VIEWPORT_WIDTH:
        w = dw
    if not MIN_VIEWPORT_HEIGHT <= h <= MAX_VIEWPORT_HEIGHT:
        h = dh
    return {"width": w, "height": h}


def sane_device_scale_factor(value: Any) -> float:
    dpr = _as_float(value, DEFAULT_DEVICE_SCALE_FACTOR)
    if not MIN_DEVICE_SCALE_FACTOR <= dpr <= MAX_DEVICE_SCALE_FACTOR:
        return DEFAULT_DEVICE_SCALE_FACTOR
    return dpr


def normalize_fingerprint(raw: Optional[dict]) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    ua = raw.get("user_agent") or raw.get("userAgent")
    if not ua:
        return None
    viewport = raw.get("viewport") if isinstance(raw.get("viewport"), dict) else {}
    languages = raw.get("languages")
    if not isinstance(languages, list):
        languages = [raw.get("language") or "zh-CN"]
    languages = [str(item) for item in languages if item][:6]
    language = str(raw.get("language") or (languages[0] if languages else "zh-CN"))
    return {
        "user_agent": str(ua),
        "language": language,
        "languages": languages or [language],
        "max_touch_points": _as_int(raw.get("max_touch_points") or raw.get("maxTouchPoints"), 0),
        "device_scale_factor": sane_device_scale_factor(
            raw.get("device_scale_factor") or raw.get("devicePixelRatio")
        ),
        "viewport": sane_viewport(viewport.get("width"), viewport.get("height")),
        "timezone_id": str(raw.get("timezone_id") or raw.get("timeZone") or "Asia/Shanghai"),
        "is_mobile": bool(raw.get("is_mobile")) or is_mobile_ua(str(ua)),
        "captured_at": raw.get("captured_at") or datetime.now().isoformat(timespec="seconds"),
    }


def fingerprint_from_snapshot(raw: Any) -> Optional[dict]:
    """兼容猎手自己的 fp 文件，以及浏览器扩展导出的 env/headers 快照。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("user_agent") or raw.get("userAgent"):
        return normalize_fingerprint(raw)
    nested = raw.get("fingerprint")
    if isinstance(nested, dict):
        return normalize_fingerprint(nested)
    env = raw.get("env") if isinstance(raw.get("env"), dict) else {}
    headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
    navigator = env.get("navigator") if isinstance(env.get("navigator"), dict) else {}
    screen = env.get("screen") if isinstance(env.get("screen"), dict) else {}
    intl = env.get("intl") if isinstance(env.get("intl"), dict) else {}
    window_info = env.get("window") if isinstance(env.get("window"), dict) else {}
    ua = (
        headers.get("User-Agent")
        or headers.get("user-agent")
        or navigator.get("userAgent")
    )
    if not ua:
        return None
    width = window_info.get("innerWidth") or screen.get("width")
    height = window_info.get("innerHeight") or screen.get("height")
    return normalize_fingerprint({
        "user_agent": ua,
        "language": navigator.get("language") or intl.get("locale") or "zh-CN",
        "languages": navigator.get("languages"),
        "max_touch_points": navigator.get("maxTouchPoints"),
        "device_scale_factor": env.get("devicePixelRatio") or window_info.get("devicePixelRatio"),
        "viewport": {"width": width, "height": height},
        "timezone_id": intl.get("timeZone") or intl.get("timezone"),
    })


def load_fingerprint(account: str, states_dir: Optional[Path] = None) -> Optional[dict]:
    path = fingerprint_path(account, states_dir)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return fingerprint_from_snapshot(raw)


def save_fingerprint(account: str, fingerprint: dict, states_dir: Optional[Path] = None) -> Path:
    path = fingerprint_path(account, states_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = normalize_fingerprint(fingerprint) or fingerprint
    path.write_text(json.dumps(normalized, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def apply_to_options(options: dict, fingerprint: Optional[dict], *, mobile: bool) -> dict:
    """只把同形态的指纹套到启动参数上：桌面扫码指纹不会污染移动端抓取。"""
    if not fingerprint or is_mobile_fingerprint(fingerprint) != mobile:
        return options
    out = dict(options)
    ua = fingerprint.get("user_agent")
    if ua:
        out["user_agent"] = ua
    viewport = fingerprint.get("viewport") if isinstance(fingerprint.get("viewport"), dict) else {}
    if viewport:
        # 老版本存下来的坏指纹也要兜住：这里再过一次区间检查
        out["viewport"] = sane_viewport(
            viewport.get("width"),
            viewport.get("height"),
            default=out.get("viewport") if isinstance(out.get("viewport"), dict) else None,
        )
    locale = str(fingerprint.get("language") or "")
    if locale:
        out["locale"] = locale
    timezone_id = fingerprint.get("timezone_id")
    if timezone_id:
        out["timezone_id"] = timezone_id
    dpr = fingerprint.get("device_scale_factor")
    if dpr:
        out["device_scale_factor"] = sane_device_scale_factor(dpr)
    if locale:
        headers = dict(out.get("extra_http_headers") or {})
        headers["Accept-Language"] = f"{locale},{locale.split('-')[0]};q=0.9,en;q=0.8"
        out["extra_http_headers"] = headers
    return out


async def capture_from_page(page) -> Optional[dict]:
    try:
        raw = await page.evaluate(CAPTURE_JS)
    except Exception:  # noqa: BLE001
        return None
    return normalize_fingerprint(raw)


async def capture_and_save(page, account: str, *, mobile: bool = True) -> Optional[Path]:
    fingerprint = await capture_from_page(page)
    if not fingerprint:
        return None
    if mobile and not is_mobile_fingerprint(fingerprint):
        return None
    if not mobile and is_mobile_fingerprint(fingerprint):
        return None
    return save_fingerprint(account, fingerprint)
