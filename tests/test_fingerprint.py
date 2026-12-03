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
