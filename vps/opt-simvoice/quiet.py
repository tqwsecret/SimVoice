"""定时静音 / 定时关机（2026-11-30）。

每台 SIM 一份设置，存在语音库 device_settings 的同一份覆盖里（键都以 quiet_ 开头），
所以会跟着 node_sync 同步到 US2 / HK，换机主时也和接听设置一起清掉。

- 静音（mute）：来电照样进服务器，但不振铃 App / 网页、不推送；可选「自动接听留言」。短信照收不推送。
- 关机（poweroff）：板子按服务器算好的时间段（绝对时间戳）自己开关飞行模式。
  对方听到运营商的「已关机」，短信由运营商暂存，开机后补发；板子收不到来电，来电记录靠运营商的来电提醒短信。
- 时间按 quiet_tz（IANA 时区名）算；quiet_tz_follow=True 时 App 发现手机时区变了会自动改 quiet_tz。

只用标准库：语音节点上的 voice_agi.py 也要用。
"""
import re
import time
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:   # 节点 Python 太老时：时区一律按北京时间算，不至于整个功能报错
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception

KEYS = ("quiet_mode", "quiet_start", "quiet_end", "quiet_days", "quiet_tz",
        "quiet_tz_follow", "quiet_answer", "quiet_skip_until")
DEFAULTS = {"quiet_mode": "off", "quiet_start": "23:00", "quiet_end": "07:00",
            "quiet_days": [0, 1, 2, 3, 4, 5, 6], "quiet_tz": "Asia/Shanghai",
            "quiet_tz_follow": True, "quiet_answer": False, "quiet_skip_until": 0}
MODES = ("off", "mute", "poweroff")
HORIZON_DAYS = 8          # 下发给板子的时间段覆盖多少天（板子离线也能按计划开关）
MAX_WINDOWS = 10
_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_TZ_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}")


def zone(name):
    """时区名 → tzinfo；无效名返回 None。"""
    if not isinstance(name, str) or not _TZ_RE.fullmatch(name) or len(name) > 64:
        return None
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def validate(values):
    """校验 App 提交的（部分）静音设置，返回只含 quiet_ 键的 dict；取值不对抛 ValueError。"""
    if not isinstance(values, dict):
        raise ValueError("设置必须是对象")
    cleaned = {}
    for key, value in values.items():
        if key not in KEYS or key == "quiet_skip_until":
            continue
        if key == "quiet_mode":
            if value not in MODES:
                raise ValueError("模式无效")
        elif key in ("quiet_start", "quiet_end"):
            if not isinstance(value, str) or not _TIME_RE.fullmatch(value):
                raise ValueError("时间格式应为 HH:MM")
        elif key == "quiet_days":
            if not isinstance(value, list) or not value or len(value) > 7 \
                    or any(type(d) is not int or not 0 <= d <= 6 for d in value):
                raise ValueError("星期无效")
            value = sorted(set(value))
        elif key == "quiet_tz":
            if zone(value) is None:
                raise ValueError("时区无效")
        elif key in ("quiet_tz_follow", "quiet_answer"):
            if type(value) is not bool:
                raise ValueError("开关必须是 true / false")
        cleaned[key] = value
    start = cleaned.get("quiet_start")
    end = cleaned.get("quiet_end")
    if start is not None and start == end:
        raise ValueError("开始和结束时间不能相同")
    return cleaned


def config(settings):
    """从有效设置里取出完整的静音配置（缺的补默认值，坏值也回到默认）。"""
    settings = settings if isinstance(settings, dict) else {}
    cfg = dict(DEFAULTS)
    for key in KEYS:
        if key in settings:
            cfg[key] = settings[key]
    if cfg["quiet_mode"] not in MODES:
        cfg["quiet_mode"] = "off"
    for key in ("quiet_start", "quiet_end"):
        if not isinstance(cfg[key], str) or not _TIME_RE.fullmatch(cfg[key]):
            cfg[key] = DEFAULTS[key]
    days = cfg["quiet_days"]
    if not isinstance(days, list) or not all(type(d) is int and 0 <= d <= 6 for d in days) or not days:
        cfg["quiet_days"] = list(DEFAULTS["quiet_days"])
    if zone(cfg["quiet_tz"]) is None:
        cfg["quiet_tz"] = DEFAULTS["quiet_tz"]
    try:
        cfg["quiet_skip_until"] = float(cfg["quiet_skip_until"] or 0)
    except (TypeError, ValueError):
        cfg["quiet_skip_until"] = 0
    cfg["quiet_answer"] = cfg["quiet_answer"] is True
    cfg["quiet_tz_follow"] = cfg["quiet_tz_follow"] is not False
    return cfg


def _hm(text):
    hour, minute = text.split(":")
    return int(hour), int(minute)


def windows(cfg, now=None, days=HORIZON_DAYS, include_skipped=False):
    """从「现在」起（含正在进行的那段）往后 days 天的时间段，[(开始, 结束)] 绝对时间戳，按开始排序。

    开始时刻落在选中的星期几；结束早于等于开始就算到第二天（跨午夜，如 23:00→07:00）。
    quiet_skip_until：结束不晚于它的时间段被跳过（「提前结束本次」）。
    """
    cfg = config(cfg)
    if cfg["quiet_mode"] == "off":
        return []
    now = time.time() if now is None else now
    tz = zone(cfg["quiet_tz"])
    sh, sm = _hm(cfg["quiet_start"])
    eh, em = _hm(cfg["quiet_end"])
    local_today = datetime.fromtimestamp(now, tz).date() if tz else \
        (datetime.utcfromtimestamp(now) + timedelta(hours=8)).date()
    result = []
    for offset in range(-1, days + 1):
        day = local_today + timedelta(days=offset)
        if day.weekday() not in cfg["quiet_days"]:
            continue
        end_day = day if (eh, em) > (sh, sm) else day + timedelta(days=1)
        if tz:
            start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=tz).timestamp()
            end = datetime(end_day.year, end_day.month, end_day.day, eh, em, tzinfo=tz).timestamp()
        else:
            base = datetime(1970, 1, 1)
            start = (datetime(day.year, day.month, day.day, sh, sm) - base).total_seconds() - 8 * 3600
            end = (datetime(end_day.year, end_day.month, end_day.day, eh, em) - base).total_seconds() - 8 * 3600
        if end <= now or end <= start:
            continue
        if not include_skipped and end <= cfg["quiet_skip_until"]:
            continue
        result.append((int(start), int(end)))
    result.sort()
    return result[:MAX_WINDOWS]


def active(cfg, now=None):
    """现在是否在静音 / 关机时段：返回 (模式, 结束时间戳)，不在时段里返回 (None, None)。"""
    cfg = config(cfg)
    now = time.time() if now is None else now
    for start, end in windows(cfg, now, days=1):
        if start <= now < end:
            return cfg["quiet_mode"], end
    return None, None


def current_window(cfg, now=None):
    """正在进行的那段（不管有没有被跳过）：(开始, 结束) 或 None。「提前结束本次」用。"""
    now = time.time() if now is None else now
    for start, end in windows(cfg, now, days=1, include_skipped=True):
        if start <= now < end:
            return start, end
    return None


def board_windows(cfg, now=None):
    """下发给板子的关机时段：只有关机模式才有；其余模式给空表（板子据此退出飞行模式）。"""
    cfg = config(cfg)
    if cfg["quiet_mode"] != "poweroff":
        return []
    return [[start, end] for start, end in windows(cfg, now)]
