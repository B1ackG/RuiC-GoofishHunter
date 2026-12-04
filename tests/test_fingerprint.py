"""抓取指纹：只把移动端指纹套到无头扫描上，桌面扫码指纹不能串过去。"""
from hunter.goofish import fingerprint


def test_normalize_and_mobile_detection():
    fp = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 (Linux; Android 6.0; Nexus 5) Mobile Safari/537.36",
        "language": "zh-CN",
        "viewport": {"width": 412, "height": 915},
        "device_scale_factor": 2.625,
        "timezone_id": "Asia/Shanghai",
    })
    assert fp is not None
    assert fp["is_mobile"] is True
    assert fingerprint.is_mobile_fingerprint(fp) is True

    desktop = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
        "viewport": {"width": 1440, "height": 900},
    })
    assert desktop is not None
    assert fingerprint.is_mobile_fingerprint(desktop) is False


def test_apply_to_options_rejects_cross_form_fingerprint():
    mobile_fp = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 Android Mobile",
        "language": "zh-CN",
        "viewport": {"width": 390, "height": 844},
        "device_scale_factor": 3,
        "timezone_id": "Asia/Shanghai",
    })
    desktop_fp = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 (Macintosh) Chrome/131",
        "viewport": {"width": 1440, "height": 900},
    })
    base = {"user_agent": "default", "viewport": {"width": 412, "height": 915}, "locale": "zh-CN"}
    applied = fingerprint.apply_to_options(base, mobile_fp, mobile=True)
    assert applied["user_agent"].endswith("Android Mobile")
    assert applied["viewport"]["width"] == 390
    assert applied["locale"] == "zh-CN"

    untouched = fingerprint.apply_to_options(base, desktop_fp, mobile=True)
    assert untouched["user_agent"] == "default"
    assert fingerprint.apply_to_options(base, mobile_fp, mobile=False)["user_agent"] == "default"


def test_fingerprint_from_chrome_snapshot():
    snapshot = {
        "cookies": [],
        "headers": {"User-Agent": "Mozilla/5.0 (Linux; Android 13) Mobile Safari/537.36"},
        "env": {
            "navigator": {"language": "zh-CN", "languages": ["zh-CN", "zh"], "maxTouchPoints": 5},
            "screen": {"width": 412, "height": 915},
            "window": {"innerWidth": 412, "innerHeight": 780, "devicePixelRatio": 2.625},
            "intl": {"timeZone": "Asia/Shanghai"},
        },
    }
    fp = fingerprint.fingerprint_from_snapshot(snapshot)
    assert fp is not None
    assert fp["is_mobile"] is True
    assert fp["viewport"]["width"] == 412
    assert fp["timezone_id"] == "Asia/Shanghai"


def test_save_and_load_roundtrip(tmp_path):
    fp = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 Android Mobile",
        "language": "zh-CN",
        "viewport": {"width": 412, "height": 915},
    })
    path = fingerprint.save_fingerprint("default", fp, states_dir=tmp_path)
    assert path.exists()
    loaded = fingerprint.load_fingerprint("default", states_dir=tmp_path)
    assert loaded["user_agent"] == fp["user_agent"]
    assert loaded["viewport"]["width"] == 412


def test_session_exposes_linger_scroll():
    from hunter.goofish.session import SCROLL_JS

    assert "scrollBy" in SCROLL_JS


def test_absurd_viewport_falls_back_to_sane_default():
    """实测踩过：抓到 565410×1255134 的视口，下次启动 Edge 建窗口时当场退出，
    Playwright 只报 TargetClosedError。离谱尺寸必须退回默认值。"""
    fp = fingerprint.normalize_fingerprint({
        "user_agent": "Mozilla/5.0 Android Mobile",
        "viewport": {"width": 565410, "height": 1255134},
        "device_scale_factor": 1372,
    })
    assert fp["viewport"] == fingerprint.DEFAULT_VIEWPORT
    assert fp["device_scale_factor"] == fingerprint.DEFAULT_DEVICE_SCALE_FACTOR


def test_apply_to_options_sanitizes_legacy_bad_fingerprint():
    """老版本已经写到磁盘的坏指纹，套参数时也要被夹回来。"""
    legacy = {
        "user_agent": "Mozilla/5.0 Android Mobile",
        "viewport": {"width": 565410, "height": 1255134},
        "device_scale_factor": 2.625,
        "is_mobile": True,
    }
    base = {"user_agent": "default", "viewport": {"width": 412, "height": 915}}
    applied = fingerprint.apply_to_options(base, legacy, mobile=True)
    assert applied["viewport"] == {"width": 412, "height": 915}
    assert applied["user_agent"].endswith("Android Mobile")


def test_viewport_single_axis_overflow_keeps_other_axis():
    assert fingerprint.sane_viewport(390, 900000) == {"width": 390, "height": 915}
    assert fingerprint.sane_viewport(12, 700) == {"width": 412, "height": 700}
    assert fingerprint.sane_viewport(1440, 900, default={"width": 1280, "height": 800}) == {
        "width": 1440, "height": 900,
    }

