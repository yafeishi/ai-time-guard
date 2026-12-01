#!/usr/bin/env python3
"""
AI Time Guard - Mac 菜单栏应用
监控 AI 工具（CodeBuddy、Claude Code）使用时间，防止沉迷。

功能：
- 实时监控 AI 工具进程活跃状态
- 每日使用时长统计
- 达到限额时弹窗提醒
- 可配置每日限额、提醒间隔
- 支持暂停/恢复监控
- 使用数据持久化，每日自动重置
"""

from event_reminders import DEFAULT_EVENT_PREFERENCES, EventReminders
from camera_monitor import CameraService
from away_screen import AwayScreenSession
from system_lock import SecureAwayLock
from device_sync import DeviceSync, atomic_json, sum_daily

import rumps
import psutil
import json
import os
import time
import math
import subprocess
import sys
import threading
import unicodedata
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
from datetime import datetime, date, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs

try:
    from AppKit import (
        NSWorkspace, NSApplication,
        NSApplicationActivationPolicyAccessory, NSApplicationActivationPolicyRegular,
        NSImage,
        NSColor, NSAttributedString, NSMutableAttributedString, NSFont,
        NSForegroundColorAttributeName, NSFontAttributeName,
    )
    # 默认使用菜单栏应用模式，避免常驻 Dock 图标影响显示与聚焦行为。
    # 若需排查菜单栏问题，可设置环境变量 AITG_DOCK_DEBUG=1 临时启用 Dock 图标。
    debug_dock = os.environ.get("AITG_DOCK_DEBUG") == "1"
    activation_policy = (
        NSApplicationActivationPolicyRegular
        if debug_dock
        else NSApplicationActivationPolicyAccessory
    )
    NSApplication.sharedApplication().setActivationPolicy_(activation_policy)
    HAS_APPKIT = True
except ImportError:
    HAS_APPKIT = False


# ─── 配置 ───────────────────────────────────────────────

APP_NAME = "AI Time Guard"
CONFIG_DIR = Path.home() / ".ai-time-guard"
CONFIG_FILE = CONFIG_DIR / "config.json"
HISTORY_FILE = CONFIG_DIR / "history.json"
STAND_UP_FILE = CONFIG_DIR / "stand-up.json"
STAND_UP_RETRY_SECONDS = 5 * 60

DEBUG_LOG_FILE = CONFIG_DIR / "debug.log"

HISTORY_SAVE_INTERVAL_SECONDS = 60  # 历史数据写入节流间隔（秒）

# 菜单栏倒计时的可选时长（分钟）。用户的选择记在 countdown_duration_seconds，
# 下次打开菜单时沿用。
COUNTDOWN_DURATION_CHOICES = (1, 2, 3, 5, 10, 15, 20, 30)

DEFAULT_CONFIG = {
    "daily_limit_minutes": 180,       # 每日限额（分钟）
    "warning_at_percent": 80,         # 使用达到百分比时首次提醒
    "remind_interval_minutes": 15,    # 超限后每隔多久再次提醒
    "periodic_alert_minutes": 30,     # 每隔多久弹一次阻塞式提醒（必须手动关闭）
    "periodic_alert_enabled": True,   # 是否启用定时弹窗
    "check_interval_seconds": 10,     # 检测进程间隔（秒）
    "strict_mode": False,             # 严格模式：超限后尝试发送通知并持续提醒
    "theme": "dark",                  # 主题: dark | tencent-blue
    "stand_up_interval_minutes": 45,  # 站立活动提醒间隔（分钟）
    "stand_up_enabled": False,        # 是否启用站立提醒（默认关闭，按需启用）
    "stand_up_last_reminder_time": 0, # 上次提醒时间戳（秒），0 表示从未提醒
    "stand_up_pending": False,
    "stand_up_pause_until": 0.0,
    "stand_up_pause_hours": 0,
    "work_on_duty": True,
    "event_schedule_enabled": False,
    "camera_blink_enabled": False,
    "camera_away_enabled": False,
    "camera_away_fullscreen": True,
    "camera_away_system_lock": False,
    "camera_blink_target": 12,
    "camera_away_seconds": 10,
    "camera_device_id": "",
    "stand_up_title_mode": "final5",  # 菜单栏显示方式：final5 | always
    "countdown_duration_seconds": 180,# 菜单内倒计时时长（秒），记住用户上次选择
}

SYNC_CONFIG_KEYS = (
    'daily_limit_minutes', 'warning_at_percent', 'remind_interval_minutes',
    'periodic_alert_minutes', 'periodic_alert_enabled', 'check_interval_seconds',
    'strict_mode', 'theme', 'stand_up_interval_minutes', 'stand_up_title_mode',
    'countdown_duration_seconds', 'event_schedule_enabled', 'camera_blink_target', 'camera_away_seconds',
)
CONFIG_LOCK = threading.RLock()


# ─── 工具函数 ─────────────────────────────────────────────

def ensure_config_dir():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def debug_log(message):
    try:
        ensure_config_dir()
        with open(DEBUG_LOG_FILE, "a") as f:
            f.write(f"[{datetime.now().isoformat()}] {message}\n")
    except Exception:
        pass


def load_config():
    ensure_config_dir()
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r") as f:
                saved = json.load(f)
            config = {**DEFAULT_CONFIG, **saved}
            return config
        except Exception:
            pass
    save_config(DEFAULT_CONFIG)
    return DEFAULT_CONFIG.copy()


def save_config(config):
    with CONFIG_LOCK:
        atomic_json(CONFIG_FILE, config)


# POST /api/config 数值项的合理范围（min, max）
_CONFIG_NUMERIC_RANGES = {
    "daily_limit_minutes": (10, 24 * 60),
    "warning_at_percent": (1, 100),
    "remind_interval_minutes": (1, 24 * 60),
    "periodic_alert_minutes": (1, 24 * 60),
    "check_interval_seconds": (2, 3600),
    "stand_up_interval_minutes": (1, 24 * 60),
    "countdown_duration_seconds": (60, 12 * 3600),
    "camera_blink_target": (5, 40),
    "camera_away_seconds": (3, 120),
}


def sanitize_config_update(new_config):
    """校验并过滤 POST 上来的配置：只接受 DEFAULT_CONFIG 里已知的 key，
    类型必须与默认值一致，数值收敛到合理范围；未知 key 直接忽略。"""
    if not isinstance(new_config, dict):
        raise ValueError("config must be a JSON object")
    cleaned = {}
    for key, value in new_config.items():
        if key not in DEFAULT_CONFIG:
            continue
        default = DEFAULT_CONFIG[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean")
        elif key == "theme":
            if value not in ("dark", "tencent-blue"):
                raise ValueError("theme must be 'dark' or 'tencent-blue'")
        elif key == "stand_up_title_mode":
            if value not in ("final5", "always"):
                raise ValueError("stand_up_title_mode must be 'final5' or 'always'")
        elif isinstance(default, (int, float)):
            # bool 是 int 的子类，必须先排除
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a number")
            if key in _CONFIG_NUMERIC_RANGES:
                lo, hi = _CONFIG_NUMERIC_RANGES[key]
                value = min(max(value, lo), hi)
            value = type(default)(value)
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
        cleaned[key] = value
    return cleaned


def load_history():
    """加载历史数据，兼容旧格式（纯数字）和新格式（含工具分类）"""
    ensure_config_dir()
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r") as f:
                raw = json.load(f)
            # 兼容旧格式：将 {日期: 数字} 迁移为 {日期: {total: 数字, tools: {}}}
            migrated = {}
            for key, val in raw.items():
                if isinstance(val, (int, float)):
                    migrated[key] = {"total": val, "tools": {}}
                elif isinstance(val, dict):
                    migrated[key] = val
                else:
                    migrated[key] = {"total": 0, "tools": {}}
            return migrated
        except Exception:
            pass
    return {}


def save_history(history):
    ensure_config_dir()
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def load_stand_up_history():
    if STAND_UP_FILE.exists():
        with open(STAND_UP_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def record_stand_up_event(kind):
    """单独存储事件，避免 AI 时长保存覆盖站立记录。"""
    ensure_config_dir()
    history = load_stand_up_history()
    day = history.setdefault(str(date.today()), {"reminders": [], "stood_up": []})
    day[kind].append(datetime.now().isoformat())
    temporary = STAND_UP_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STAND_UP_FILE)


def stand_up_summary(date_str):
    day = report_standing_history().get(date_str, {})
    return {"reminder_count": len(day.get("reminders", [])),
            "stood_up_count": len(day.get("stood_up", [])), **day}


def remote_results(kind):
    sync = getattr(_app_instance, 'device_sync', None)
    return [snapshot[kind] for snapshot in sync.results.values() if kind in snapshot] if sync else []


def report_standing_history():
    history = load_stand_up_history()
    for source in remote_results('standing'):
        for day, row in source.items():
            target = history.setdefault(day, {})
            for kind, stamps in row.items():
                target[kind] = sorted(set(target.get(kind, ())) | set(stamps))
    return history


def report_ai_history(today_key):
    if _app_instance:
        history = dict(_app_instance.history)
        live_day = getattr(_app_instance, 'today_key', today_key)
        history[live_day] = {'total': _app_instance.today_seconds, 'tools': _app_instance.today_tools}
    else:
        history = load_history()
    sources = remote_results('ai')
    return sum_daily(history, sources, ('total',)) if sources else history


# ── NSColor 工厂：用名字解析为 NSColor 实例（无 AppKit 时全为 None） ──
# NSColor.systemBlueColor 等是类方法，必须加 () 拿实例；这里把"调出实例"这一步延后到 _set_attributed_title 内部
_STAND_UP_COLOR_NAMES = (
    "gray", "secondary", "blue", "green", "yellow", "orange", "red", "purple", "label",
)


def _resolve_color(name):
    """把名字解析成 NSColor 实例；无 AppKit 时返回 None

    全部使用系统动态色（labelColor / secondaryLabelColor / systemXxxColor），
    它们会跟随 macOS 的浅色/深色外观自动切换，所以在深色窗口下也能保持对比度。
    """
    if not HAS_APPKIT:
        return None
    if name == "gray":
        return NSColor.tertiaryLabelColor()
    if name == "quaternary":
        return NSColor.quaternaryLabelColor()
    if name == "secondary":
        return NSColor.secondaryLabelColor()
    if name == "blue":
        return NSColor.systemBlueColor()
    if name == "green":
        return NSColor.systemGreenColor()
    if name == "yellow":
        return NSColor.systemYellowColor()
    if name == "orange":
        return NSColor.systemOrangeColor()
    if name == "red":
        return NSColor.systemRedColor()
    if name == "purple":
        return NSColor.systemPurpleColor()
    if name == "label":
        return NSColor.labelColor()
    return None


# ── 字体工厂 ──
# 菜单默认字体是 SF Pro（比例字体），方块字符 █░│ 会回退到 Apple Symbols，
# 宽度与正文不一致，导致 ljust/rjust 补出来的列全是歪的。
# 因此方块段单独用等宽字体（Menlo），数字段用等宽数字字体，两者都能对齐。
_MONO_FONT_NAME = "Menlo"
_MONO_FONT_SIZE = 11.0


def _resolve_font(kind):
    """kind: None/'label' → 系统字体, 'bold' → 系统粗体, 'mono' → 等宽, 'digit' → 等宽数字"""
    if not HAS_APPKIT:
        return None
    if kind == "bold":
        return NSFont.boldSystemFontOfSize_(0)
    if kind == "mono":
        return NSFont.fontWithName_size_(_MONO_FONT_NAME, _MONO_FONT_SIZE)
    if kind == "digit":
        # 等宽数字：让 1:14:49 和 15:36 的冒号/数字占位一致
        return NSFont.monospacedDigitSystemFontOfSize_weight_(0, 0.0)
    return NSFont.systemFontOfSize_(0)


def _color_name_for_total_hours(hours):
    """按总时长返回色彩名"""
    if hours <= 0:
        return "label"
    if hours < 20:
        return "green"
    if hours < 40:
        return "yellow"
    if hours < 60:
        return "orange"
    return "red"


def _color_name_for_day_seconds(secs, limit_minutes):
    """按单日时长相对每日限额返回色彩名"""
    if secs <= 0:
        return "secondary"
    limit_sec = max(1, limit_minutes * 60)
    ratio = secs / limit_sec
    if ratio < 0.3:
        return "blue"
    if ratio < 0.6:
        return "green"
    if ratio < 1.0:
        return "yellow"
    if ratio < 1.5:
        return "orange"
    return "red"


def _set_attributed_title(menu_item, text, color_name=None, bold=False, secondary_label=False):
    """给 rumps MenuItem 设置带色/加粗的标题；缺 AppKit/NSMenuItem 时退化为纯文本"""
    # 不需要富文本：直接走纯文本
    if color_name is None and not bold and not secondary_label:
        menu_item.title = text
        return
    # 没有 AppKit 或没有 NSMenuItem 包装：退化为纯文本
    if not HAS_APPKIT:
        menu_item.title = text
        return
    nsitem = getattr(menu_item, "_menuitem", None)
    if nsitem is None or not hasattr(nsitem, "setAttributedTitle_"):
        menu_item.title = text
        return
    attrs = {}
    if bold:
        attrs[NSFontAttributeName] = NSFont.boldSystemFontOfSize_(0)
    chosen_name = color_name if color_name is not None else (
        "secondary" if secondary_label else None
    )
    if chosen_name is not None:
        chosen_color = _resolve_color(chosen_name)
        if chosen_color is not None:
            attrs[NSForegroundColorAttributeName] = chosen_color
    attr_str = NSAttributedString.alloc().initWithString_attributes_(text, attrs)
    nsitem.setAttributedTitle_(attr_str)


def _set_segmented_title(menu_item, segments):
    """把一行拆成多段富文本，每段可独立指定颜色和字体

    segments: [(text, color_name, font_kind), ...]
    典型用法是「日期 + 方块柱 + 时长」三段：柱子和时长用语义色，
    日期用 labelColor，这样深色窗口下每一段都清晰可见。
    无 AppKit 时退化为拼接纯文本。
    """
    plain = "".join(seg[0] for seg in segments)
    nsitem = getattr(menu_item, "_menuitem", None) if HAS_APPKIT else None
    if nsitem is None or not hasattr(nsitem, "setAttributedTitle_"):
        menu_item.title = plain
        return
    result = NSMutableAttributedString.alloc().initWithString_("")
    for text, color_name, font_kind in segments:
        if not text:
            continue
        attrs = {}
        font = _resolve_font(font_kind)
        if font is not None:
            attrs[NSFontAttributeName] = font
        if color_name is not None:
            color = _resolve_color(color_name)
            if color is not None:
                attrs[NSForegroundColorAttributeName] = color
        result.appendAttributedString_(
            NSAttributedString.alloc().initWithString_attributes_(text, attrs)
        )
    nsitem.setAttributedTitle_(result)
    # 同步 .title，/api/debug/menu 等纯文本读取仍能拿到完整内容
    menu_item.title = plain


def format_duration(seconds):
    """将秒数格式化为 h:mm:ss 或 m:ss"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_minutes(minutes):
    """将分钟数格式化为可读字符串"""
    h = int(minutes // 60)
    m = int(minutes % 60)
    if h > 0 and m > 0:
        return f"{h}小时{m}分钟"
    elif h > 0:
        return f"{h}小时"
    return f"{m}分钟"


def _display_width(text):
    """估算字符串在菜单里的显示列宽，CJK/全角字符按 2 列算

    str.ljust/rjust 按字符个数补空格，对 "今天"(2 字 = 4 列) 和 "09/23"(5 字 = 5 列)
    会补出不同的宽度，导致日期列歪掉。这里统一按显示列宽来算。
    """
    width = 0
    for ch in text:
        # CJK 统一表意文字、全角标点、假名等
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def _pad_display(text, width, align="left"):
    """按显示列宽对齐（CJK 安全）"""
    pad = max(0, width - _display_width(text))
    if align == "right":
        return " " * pad + text
    return text + " " * pad


def shift_months(base_date, months_delta):
    """将日期按月偏移，返回目标月份的第一天"""
    month_index = (base_date.year * 12 + (base_date.month - 1)) + months_delta
    year = month_index // 12
    month = (month_index % 12) + 1
    return date(year, month, 1)


def get_frontmost_app():
    """获取当前前台活跃应用的名称和 Bundle ID"""
    if HAS_APPKIT:
        try:
            active = NSWorkspace.sharedWorkspace().frontmostApplication()
            return {
                "name": active.localizedName(),
                "bundle_id": active.bundleIdentifier() or "",
            }
        except Exception:
            pass
    # fallback: 用 osascript
    try:
        result = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to get name of first application process whose frontmost is true'],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0:
            return {"name": result.stdout.strip(), "bundle_id": ""}
    except Exception:
        pass
    return {"name": "", "bundle_id": ""}


def get_active_window_title():
    """获取当前前台应用的窗口标题（用于检测Obsidian等笔记软件是否在运行AI插件）"""
    try:
        script = '''
        tell application "System Events"
            set frontApp to name of first application process whose frontmost is true
            try
                tell process frontApp
                    set windowTitle to name of front window
                end tell
                return windowTitle
            on error
                return ""
            end try
        end tell
        '''
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0:
            return result.stdout.strip().lower()
    except Exception:
        pass
    return ""


_terminal_ai_cache = {
    "tool": None,
    "last_check": 0,
    "ttl": 3,  # 终端进程扫描缓存（秒）
}

# 终端里可能跑的 AI CLI。顺序敏感：更具体的（*-internal）必须排在前面，
# 否则 "claude-internal" 会被 "claude" 先匹配走。
TERMINAL_AI_TOOLS = (
    ("claude-internal", "Claude Internal"),
    ("claude internal", "Claude Internal"),
    ("claude", "Claude Code"),
    ("gemini-internal", "Gemini Internal"),
    ("gemini internal", "Gemini Internal"),
    ("gemini", "Gemini"),
    ("codex-internal", "Codex Internal"),
    ("codex internal", "Codex Internal"),
    ("codex", "Codex"),
    ("workbuddy", "WorkBuddy"),
    ("work buddy", "WorkBuddy"),
    ("kimi", "Kimi"),
)


def _match_terminal_ai_tool(cmd_str):
    """命令行 → 工具名；匹配不上返回 None"""
    for pattern, tool in TERMINAL_AI_TOOLS:
        if pattern in cmd_str:
            return tool
    return None


# 可执行名必须完全相等才认的工具。
# "agy" 只有三个字母，做子串匹配会误伤 legacy / agyl / 任何路径里含 agy
# 的东西；而真实会话的命令行就是光秃秃一个 "agy"，子串匹配反而抓不到。
AI_TOOL_EXACT_EXE = {
    "agy": "Antigravity",
}

# 后台常驻进程（更新器等），不是真实的 AI 会话。
# `agy --bg-updater` 的命令行里含 "antigravity-cli"，子串匹配会把它误判成
# Antigravity，而真正的两个 agy 会话反而认不出来——方向正好反了。
AI_TOOL_BG_FLAGS = ("--bg-updater",)

# 资源面板用的进程关键字（工具名, 关键字列表）。这里的"antigravity"只能认出
# GUI 版 Antigravity 应用——CLI 的可执行名是 agy，认不出来，见 AI_TOOL_EXACT_EXE。
ai_tool_patterns = [
    ('CodeBuddy', ['codebuddy', 'code buddy']),
    ('WorkBuddy', ['workbuddy', 'work buddy']),
    ('Cursor', ['cursor']),
    ('Claude Code', ['claude']),
    ('Claude Internal', ['claude-internal']),
    ('Gemini', ['gemini']),
    ('Gemini Internal', ['gemini-internal']),
    ('Codex', ['codex']),
    ('Codex Internal', ['codex-internal']),
    ('Kimi', ['kimi', 'kimi-client']),
    ('Antigravity', ['antigravity']),
    ('ZCode', ['zcode']),
    ('MiniMax Code', ['minimax code', 'com.minimax.agent']),
]


def _is_background_helper(cmd_str):
    """是否是后台辅助进程（更新器等），这类不该计入使用时间"""
    return any(flag in cmd_str for flag in AI_TOOL_BG_FLAGS)


def _exact_exe_tool(name, cmdline):
    """按可执行名精确匹配 AI 工具，匹配不上返回 None

    优先用 cmdline[0] 的 basename——真实命令行是 /Users/dang/.local/bin/agy，
    psutil 的 name 字段在不同环境下时而是 agy 时而是完整路径。
    """
    base = name
    if cmdline:
        candidate = os.path.basename(cmdline[0])
        if candidate:
            base = candidate
    return AI_TOOL_EXACT_EXE.get(base)


def _pick_terminal_ai_tool(candidates):
    """从候选里挑一个工具名，结果必须稳定。

    candidates: [(工具名, 进程启动时间), ...]
    规则：取启动时间最新的（通常是最后开的那个）；时间相同再按名字排，
    保证同一组候选无论扫描顺序如何都得出同一个结果。
    """
    if not candidates:
        return None
    best = max(candidates, key=lambda c: (c[1], c[0]))
    return best[0]


def _tty_foreground_pgids():
    """返回 {tty 名: 该 tty 的前台进程组 pid}

    macOS 禁止对别人的 tty 调 TIOCGPGRP（ENOTTY），只有 ps 的 tpgid 列可用。
    用来判断"这个 CLI 是不是它所在终端的前台进程"——你切到别的窗格时，
    它就不该再被算作正在使用。
    """
    mapping = {}
    try:
        result = subprocess.run(
            ["ps", "-axo", "tty=,tpgid="],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode != 0:
            return mapping
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                mapping[parts[0]] = int(parts[1])
            except ValueError:
                continue
    except Exception:
        pass
    return mapping


def find_terminal_ai_tools():
    """扫描所有终端里跑的 AI CLI，返回 [(工具名, 启动时间), ...]

    优先只认"自己 tty 的前台进程"；万一一个都没有（ps 拿不到、或某些 CLI
    不占前台），退回"只要挂在 tty 上就算"，避免把原来能检出的情况判没了。
    """
    foreground = _tty_foreground_pgids()
    in_foreground = []
    merely_has_tty = []

    for proc in psutil.process_iter(['name', 'cmdline', 'ppid', 'status']):
        try:
            cmdline = proc.info.get('cmdline') or []
            cmd_str = ' '.join(cmdline).lower()
            if 'ai_time_guard' in cmd_str:
                continue
            # 后台更新器之类的常驻进程不算真实会话
            if _is_background_helper(cmd_str):
                continue

            tty = None
            try:
                tty = proc.terminal()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

            name = (proc.info.get('name') or '').lower()
            tool = (
                _match_terminal_ai_tool(cmd_str)
                or _match_terminal_ai_tool(name)
                or _exact_exe_tool(name, cmdline)
            )
            if not tool:
                continue

            # node 包装的 claude 进程可能没挂 tty，靠可执行名兜底
            is_node_claude = (
                name == 'node' and cmdline
                and cmdline[0].lower() == 'claude'
            )
            if not tty:
                if is_node_claude:
                    merely_has_tty.append((tool, proc.create_time()))
                continue

            try:
                started = proc.create_time()
            except Exception:
                started = 0.0

            entry = (tool, started)
            tty_name = tty.split("/")[-1]
            if foreground.get(tty_name) == proc.pid:
                in_foreground.append(entry)
            else:
                merely_has_tty.append(entry)

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except (SystemError, OSError, RuntimeError):
            continue

    picked = in_foreground if in_foreground else merely_has_tty
    # 同一工具可能开了多个进程（主进程 + 子进程），去重但保留最新启动时间
    latest = {}
    for tool, started in picked:
        if tool not in latest or started > latest[tool]:
            latest[tool] = started
    return [(tool, started) for tool, started in latest.items()]


def check_terminal_has_ai_tool():
    """检查终端中是否有活跃的 AI CLI 工具进程，返回工具名或 None"""
    now = time.time()
    if now - _terminal_ai_cache["last_check"] < _terminal_ai_cache["ttl"]:
        return _terminal_ai_cache["tool"]

    tool = _pick_terminal_ai_tool(find_terminal_ai_tools())

    _terminal_ai_cache["tool"] = tool
    _terminal_ai_cache["last_check"] = now
    return tool


# 资源数据缓存
_resource_cache = {
    'data': [],
    'last_update': 0,
    'cache_ttl': 5,  # 缓存有效期 5 秒
}


def get_ai_tool_resource_usage(use_cache=True):
    """获取所有 AI 工具的资源使用情况（CPU、内存）"""
    global _resource_cache
    
    # 检查缓存是否有效
    now = time.time()
    if use_cache and now - _resource_cache['last_update'] < _resource_cache['cache_ttl']:
        return _resource_cache['data']
    
    resources = []
    
    # 定义要监控的进程关键字
    seen_pids = set()
    
    for proc in psutil.process_iter(['pid', 'name', 'cmdline', 'cpu_percent', 'memory_info', 'memory_percent']):
        try:
            pid = proc.info['pid']
            if pid in seen_pids:
                continue
                
            cmdline = proc.info.get('cmdline') or []
            cmd_str = ' '.join(cmdline).lower()
            name = (proc.info.get('name') or '').lower()
            
            # 跳过自身
            if 'ai_time_guard' in cmd_str:
                continue

            # 后台更新器之类的常驻进程，不是真实会话
            if _is_background_helper(cmd_str):
                continue

            # 匹配 AI 工具
            matched_tool = None
            for tool_name, patterns in ai_tool_patterns:
                for pattern in patterns:
                    if pattern in cmd_str or pattern in name:
                        matched_tool = tool_name
                        break
                if matched_tool:
                    break

            # 长关键字表抓不到的短名字工具（如 agy），按可执行名精确匹配兜底
            if not matched_tool:
                matched_tool = _exact_exe_tool(name, cmdline)

            if matched_tool:
                seen_pids.add(pid)
                # 使用非阻塞方式获取 CPU（首次可能为 0，但响应快）
                try:
                    proc_obj = psutil.Process(pid)
                    cpu_percent = proc_obj.cpu_percent(interval=None)  # 非阻塞
                    memory_mb = proc_obj.memory_info().rss / 1024 / 1024
                    memory_percent = proc_obj.memory_percent()

                    resources.append({
                        'tool': matched_tool,
                        'pid': pid,
                        'cpu_percent': round(cpu_percent, 1),
                        'memory_mb': round(memory_mb, 1),
                        'memory_percent': round(memory_percent, 2),
                    })
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
                    break
                    
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except (SystemError, OSError, RuntimeError):
            continue
    
    # 更新缓存
    _resource_cache['data'] = resources
    _resource_cache['last_update'] = now
    
    return resources


# GUI 应用关键字（只在前台时才计时）
FOREGROUND_APP_KEYWORDS = [
    "codebuddy", "code buddy",
    "workbuddy", "work buddy",
    "cursor",
    "codex",
    "kimi", "kimi-client",
    "antigravity",
    "zcode",
    "minimax code", "com.minimax.agent",
]

# Obsidian + AI 插件检测配置
OBSIDIAN_AI_KEYWORDS = ["claude", "chat", "ai assistant", "copilot", "gpt"]  # 窗口标题中可能出现的AI关键词

# 笔记应用（需要进一步检查是否在运行AI插件）
NOTE_APP_KEYWORDS = [
    "obsidian",
    "notion",
    "logseq",
]

# 终端应用名和 bundle ID（前台是终端时，进一步检查是否在跑 claude CLI）
TERMINAL_APP_NAMES = [
    "terminal", "iterm", "iterm2", "warp", "alacritty", "kitty",
    "hyper", "tabby", "ghostty", "rio", "wezterm", "contour",
    "foot", "zellij", "cool-retro-term", "terminus",
]
# Electron 终端（Tabby/Hyper 等）在 System Events 可能报告为 electron
TERMINAL_BUNDLE_KEYWORDS = [
    "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp",
    "org.tabby", "net.kovidgoyal.kitty", "io.alacritty",
    "co.zeit.hyper", "com.mitchellh.ghostty", "com.github.wez.wezterm",
]


def check_ai_active(config):
    """
    智能检测 AI 工具是否正在被"真正使用"：

    1. GUI 应用（CodeBuddy）：只有在前台（当前活跃窗口）才计时
       - 开着但切到别的应用 → 不计时
       - 最小化 → 不计时

    2. CLI 工具（claude）：终端在前台 + claude 进程存在 → 计时
       - 终端在后台 → 不计时（你在做别的事）
       - 终端在前台但没跑 claude → 不计时

    返回: (is_active, detail_str)
    """
    front = get_frontmost_app()
    front_name = front["name"].lower()
    front_bundle = front["bundle_id"].lower()

    # 1) GUI AI 工具在前台
    for kw in FOREGROUND_APP_KEYWORDS:
        if kw in front_name or kw in front_bundle:
            # 根据匹配到的关键字返回对应的工具名
            if "codebuddy" in kw or "code buddy" in kw:
                return True, "CodeBuddy（前台）"
            elif "workbuddy" in kw or "work buddy" in kw:
                return True, "WorkBuddy（前台）"
            elif "cursor" in kw:
                return True, "Cursor（前台）"
            elif "codex" in kw:
                return True, "Codex（前台）"
            elif "kimi" in kw:
                return True, "Kimi（前台）"
            elif "antigravity" in kw:
                return True, "Antigravity（前台）"
            elif "zcode" in kw:
                return True, "ZCode（前台）"
            elif "minimax" in kw:
                return True, "MiniMax Code（前台）"
            else:
                return True, "其他 AI 工具（前台）"

    # 2) 笔记应用在前台 → 检查窗口标题是否包含AI关键词（如Obsidian+Claudian）
    for note_kw in NOTE_APP_KEYWORDS:
        if note_kw in front_name.lower():
            window_title = get_active_window_title()
            for ai_kw in OBSIDIAN_AI_KEYWORDS:
                if ai_kw in window_title:
                    return True, f"{front_name.title()} + AI（前台）"
            # 如果在笔记应用中但未检测到AI关键词，不计时
            return False, ""

    # 3) 终端在前台 → 检查是否在跑 claude CLI
    is_terminal = any(t in front_name for t in TERMINAL_APP_NAMES)
    # 也通过 bundle ID 匹配（更可靠，避免 Electron 终端名称不一致）
    if not is_terminal and front_bundle:
        is_terminal = any(b in front_bundle for b in TERMINAL_BUNDLE_KEYWORDS)
    # Electron 终端 fallback：名为 electron 但有 claude 进程
    if not is_terminal and ("electron" in front_name):
        is_terminal = True
    if is_terminal:
        # 检查各种 CLI 工具
        tool_name = check_terminal_has_ai_tool()
        if tool_name:
            return True, f"{tool_name}（终端前台）"

    return False, ""


def infer_tool_name(active_detail):
    """从活跃明细中提取统一的工具名。"""
    tool_name = "其他"
    if "CodeBuddy" in active_detail:
        tool_name = "CodeBuddy"
    elif "WorkBuddy" in active_detail:
        tool_name = "WorkBuddy"
    elif "Cursor" in active_detail:
        tool_name = "Cursor"
    elif "Claude Internal" in active_detail:
        tool_name = "Claude Internal"
    elif "Claude" in active_detail:
        tool_name = "Claude Code"
    elif "Gemini Internal" in active_detail:
        tool_name = "Gemini Internal"
    elif "Gemini" in active_detail:
        tool_name = "Gemini"
    elif "Codex Internal" in active_detail:
        tool_name = "Codex Internal"
    elif "Codex" in active_detail:
        tool_name = "Codex"
    elif "Kimi" in active_detail:
        tool_name = "Kimi"
    elif "Antigravity" in active_detail:
        tool_name = "Antigravity"
    elif "ZCode" in active_detail:
        tool_name = "ZCode"
    elif "MiniMax Code" in active_detail:
        tool_name = "MiniMax Code"
    elif "AI" in active_detail:
        if "Obsidian" in active_detail:
            tool_name = "Obsidian + AI"
        elif "Notion" in active_detail:
            tool_name = "Notion + AI"
        else:
            tool_name = "笔记 + AI"
    return tool_name


# ─── 内置 HTTP 报告服务器 ──────────────────────────────────

REPORT_PORT = 19527
APP_DIR = Path(__file__).parent.resolve()
_app_instance = None  # 全局引用，供 handler 访问实时状态


class ReportHandler(SimpleHTTPRequestHandler):
    """处理报告页面和 API 请求"""

    def do_GET(self):
        global _app_instance
        if urlparse(self.path).path == '/api/sync':
            self.handle_sync()
            return
        if urlparse(self.path).path == '/api/camera/diagnostics':
            if _app_instance and hasattr(_app_instance, 'camera'):
                self.send_json_response(_app_instance.camera.diagnostics())
            else:
                self.send_json_response({'error': '应用未运行'}, status=503)
            return
        if urlparse(self.path).path == '/api/camera/history':
            if not _app_instance or not hasattr(_app_instance, 'camera'):
                self.send_json_response({'error': '应用未运行'}, status=503)
                return
            try:
                query = parse_qs(urlparse(self.path).query)
                self.send_json_response(_app_instance.camera.blink_details(
                    query.get('date', [None])[0], query.get('page', [1])[0],
                    remote_results('blink'), remote_results('camera')))
            except (ValueError, OverflowError):
                self.send_json_response({'error': '日期或页码无效'}, status=400)
            return
        if urlparse(self.path).path == '/api/camera':
            if _app_instance and hasattr(_app_instance, 'camera'):
                state = _app_instance.camera.snapshot()
                if hasattr(_app_instance, 'secure_lock'):
                    state['security'] = _app_instance.secure_lock.snapshot()
                    if _app_instance.secure_lock.blocking and (_app_instance.config.get('camera_away_system_lock') or _app_instance.secure_lock.pending or _app_instance.secure_lock.lock_seen):
                        state['status'] = 'system_locked'
                sources = remote_results('camera')
                if sources:
                    today = str(date.today())
                    state['history'] = sum_daily(state['history'], sources,
                                                 ('blinks', 'observed_seconds', 'blink_exercises'))
                    for source in sources:
                        row = source.get(today, {})
                        state['today_blinks'] += row.get('blinks', 0)
                        state['today_observed_seconds'] += row.get('observed_seconds', 0)
                        state['today_exercises'] += row.get('blink_exercises', 0)
                self.send_json_response(state)
            else:
                self.send_json_response({'error': '应用未运行'}, status=503)
            return
        if urlparse(self.path).path == '/api/events':
            if _app_instance and hasattr(_app_instance, 'events'):
                data = _app_instance.events.snapshot()
                sources = remote_results('events')
                if sources:
                    data['history'] = sorted((row for source in [data['history'], *sources] for row in source),
                                             key=lambda row: row['time'])
                self.send_json_response({**data, 'on_duty': _app_instance.config.get('work_on_duty', True)})
            else:
                self.send_json_response({'error': '应用未运行'}, status=503)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == '/' or path == '/index.html':
            # 直接读取 report.html 返回
            html_path = APP_DIR / 'report.html'
            try:
                content = html_path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except Exception as e:
                self.send_error(500, str(e))
            return

        if path == '/focus.html':
            content = (APP_DIR / 'focus.html').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == '/share' or path == '/share.html':
            html_path = APP_DIR / 'share.html'
            try:
                content = html_path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except Exception as e:
                self.send_error(500, str(e))
            return

        # 浏览器经常会直接请求 /favicon.ico，统一映射到项目图标
        if path == '/favicon.ico' or path == '/favicon.svg':
            favicon = APP_DIR / 'assets' / 'favicon.svg'
            if favicon.exists():
                try:
                    content = favicon.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/svg+xml')
                    self.send_header('Content-Length', str(len(content)))
                    self.send_header('Cache-Control', 'public, max-age=300')
                    self.end_headers()
                    self.wfile.write(content)
                except Exception as e:
                    self.send_error(500, str(e))
            else:
                self.send_error(404)
            return

        if path.startswith('/assets/'):
            asset_path = (APP_DIR / path.lstrip('/')).resolve()
            assets_root = (APP_DIR / 'assets').resolve()
            if not asset_path.is_relative_to(assets_root):
                self.send_error(403)
                return
            if not asset_path.exists() or not asset_path.is_file():
                self.send_error(404)
                return
            try:
                content = asset_path.read_bytes()
                if asset_path.suffix == '.svg':
                    content_type = 'image/svg+xml'
                elif asset_path.suffix == '.png':
                    content_type = 'image/png'
                elif asset_path.suffix == '.ico':
                    content_type = 'image/x-icon'
                else:
                    content_type = 'application/octet-stream'
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except Exception as e:
                self.send_error(500, str(e))
            return

        if path == '/api/report':
            self.send_json_response(self.build_report())
            return

        if path == '/api/config':
            if _app_instance:
                config = _app_instance.config.copy()
            else:
                config = load_config()
            self.send_json_response(config)
            return

        if path == '/api/today':
            self.send_json_response(self.build_today())
            return

        if path == '/api/debug/menu':
            app = _app_instance
            if not app:
                self.send_json_response({"error": "app not running"}, status=503)
                return
            titles = {
                "status": app.status_item.title,
                "today": app.today_item.title,
                "limit": app.limit_item.title,
                "stats_header": app.stats_header_item.title,
            }
            for i, item in enumerate(app.stats_day_items):
                titles[f"stats_day_{i}"] = item.title
            titles["stand_up_menu"] = app.stand_up_menu.title
            titles["stand_up_toggle"] = app.stand_up_toggle_item.title
            titles["stand_up_enabled"] = app.stand_up_enabled
            titles["stand_up_last_time"] = app.stand_up_last_reminder_time
            titles["countdown_menu"] = app.countdown_menu.title
            titles["countdown_action"] = app.countdown_action_item.title
            titles["countdown_duration_minutes"] = app.countdown_duration_minutes
            titles["countdown_state"] = app.countdown_state
            titles["menubar_title"] = app.title
            titles["root_menu"] = [item.title for item in app.menu.values() if hasattr(item, "title")]
            titles["event_rows"] = [item.title for item in getattr(app, "event_menu_items", {}).values()]
            self.send_json_response(titles)
            return

        if path.startswith('/api/daily/'):
            date_str = path[len('/api/daily/'):]
            self.send_json_response(self.build_daily(date_str))
            return

        if path == '/api/summary':
            try:
                days = int(query.get('days', ['7'])[0])
            except ValueError:
                days = 7
            days = max(1, min(days, 365))  # 限制在 1-365 天
            self.send_json_response(self.build_summary(days))
            return

        if path == '/api/summary/monthly':
            try:
                months = int(query.get('months', ['12'])[0])
            except ValueError:
                months = 12
            months = max(1, min(months, 120))
            self.send_json_response(self.build_monthly_summary(months))
            return

        if path == '/api/summary/yearly':
            try:
                years = int(query.get('years', ['3'])[0])
            except ValueError:
                years = 3
            years = max(1, min(years, 20))
            self.send_json_response(self.build_yearly_summary(years))
            return

        if path == '/api/generate-image':
            # 生成分享图片
            import os
            # 临时清除代理
            for k in ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy']:
                os.environ.pop(k, None)

            try:
                from playwright.sync_api import sync_playwright

                image_type = query.get('type', ['share'])[0]  # share, card

                # 强制禁用代理
                browser_args = [
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--proxy-server=direct://',
                    '--no-proxy-server=127.0.0.1,localhost',
                ]

                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        headless=True,
                        args=browser_args,
                    )
                    page = browser.new_page()
                    page.goto(f'http://127.0.0.1:{REPORT_PORT}/share.html', timeout=30000)
                    page.wait_for_timeout(3000)

                    if image_type == 'card':
                        card = page.locator('#shareCard')
                        screenshot = card.screenshot(scale='device', type='png')
                    else:
                        screenshot = page.screenshot(scale='device', type='png')

                    browser.close()

                # 返回图片
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(screenshot)))
                self.send_header('Content-Disposition', f'attachment; filename="ai-time-guard-{date.today()}.png"')
                self.end_headers()
                self.wfile.write(screenshot)
                return
            except Exception as e:
                import traceback
                self.send_json_response({"success": False, "error": str(e) + "\n" + traceback.format_exc()[:500]}, status=500)
                return

        self.send_error(404)

    def do_POST(self):
        global _app_instance
        if urlparse(self.path).path == '/api/sync':
            self.handle_sync()
            return
        if self.path.startswith('/api/camera/exercise/'):
            try:
                if not _app_instance or not hasattr(_app_instance, 'camera'):
                    raise ValueError('应用未运行')
                action = self.path.rsplit('/', 1)[-1]
                if action == 'native':
                    _app_instance.open_blink_exercise()
                    result = {'success': True}
                else:
                    if action != 'cancel' and (_app_instance.secure_lock.blocking or not _app_instance.config.get('work_on_duty', True)):
                        raise ValueError('锁屏或休息时段内不能进行练习')
                    result = _app_instance.camera.exercise_command(action)
                    if action in ('start', 'heartbeat'):
                        _app_instance.focus_until = time.time()+3
                self.send_json_response(result)
            except (ValueError, RuntimeError, OSError) as exc:
                self.send_json_response({'error': str(exc)}, status=400)
            return
        if self.path in ('/api/camera/test/start', '/api/camera/test/result'):
            try:
                if not _app_instance or not hasattr(_app_instance, 'camera'):
                    raise ValueError('应用未运行')
                if self.path.endswith('/start'):
                    result = _app_instance.camera.start_comparison()
                    _app_instance.focus_until = max(getattr(_app_instance, 'focus_until', 0), result['end_at'])
                else:
                    size = int(self.headers.get('Content-Length', 0))
                    if not 0 < size <= 1024:
                        raise ValueError('请求大小无效')
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise ValueError('请填写次数')
                    result = _app_instance.camera.submit_comparison(data.get('count'))
                self.send_json_response(result)
            except (ValueError, TypeError) as exc:
                self.send_json_response({'error': str(exc)}, status=400)
            return
        if self.path in ('/api/camera/config', '/api/camera/recalibrate', '/api/camera/devices'):
            try:
                if not _app_instance or not hasattr(_app_instance, 'camera'):
                    raise ValueError('应用未运行')
                if self.path == '/api/camera/recalibrate':
                    _app_instance.camera.recalibrate()
                    self.send_json_response({'success': True})
                    return
                if self.path == '/api/camera/devices':
                    self.send_json_response({'devices': _app_instance.camera.list_devices()})
                    return
                size = int(self.headers.get('Content-Length', 0))
                if not 0 < size <= 16384:
                    raise ValueError('配置大小无效')
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict) or any(not key.startswith('camera_') for key in payload):
                    raise ValueError('只能修改摄像头设置')
                update = sanitize_config_update(payload)
                if update.get('camera_away_system_lock') and hasattr(_app_instance, 'secure_lock') and _app_instance.secure_lock.session.error:
                    raise ValueError(_app_instance.secure_lock.session.error)
                with CONFIG_LOCK:
                    _app_instance.config.update(update)
                    save_config(_app_instance.config)
                self.send_json_response({'success': True})
            except Exception as exc:
                self.send_json_response({'error': str(exc)}, status=400)
            return
        if self.path == '/api/events':
            try:
                if not _app_instance or not hasattr(_app_instance, 'events'):
                    raise ValueError('应用未运行')
                size = int(self.headers.get('Content-Length', 0))
                if not 0 < size <= 65536:
                    raise ValueError('请求大小无效')
                payload = json.loads(self.rfile.read(size))
                action = payload['action']
                if action in ('native_focus', 'focus') and _app_instance.config.get('event_schedule_enabled', False) and not _app_instance.events.sync_schedule(True):
                    raise ValueError('活动已暂停，工作日早上 8 点自动恢复')
                if action == 'native_focus':
                    event_id = payload.get('id')
                    if not any(e['id'] == event_id for e in _app_instance.events.snapshot()['events']):
                        raise ValueError('事件不存在')
                    event = next(e for e in _app_instance.events.snapshot()['events'] if e['id'] == event_id)
                    if event['scope'] == 'work' and not _app_instance.config.get('work_on_duty', True):
                        raise ValueError('请先上班，或将事件设置为全天')
                    _app_instance.open_native_focus(event_id)
                    self.send_json_response({'success': True})
                    return
                if action in ('focus', 'focus_heartbeat', 'focus_end'):
                    event = next((e for e in _app_instance.events.snapshot()['events'] if e['id'] == payload.get('id')), None)
                    if not event:
                        raise ValueError('事件不存在')
                    if action == 'focus':
                        if event['scope'] == 'work' and not _app_instance.config.get('work_on_duty', True):
                            raise ValueError('请先上班，或将事件设置为全天')
                        if event['state'] == 'paused':
                            _app_instance.events.command('resume', event['id'])
                        elif event['state'] == 'idle':
                            _app_instance.events.command('start', event['id'])
                        _app_instance.focus_event_id = event['id']
                        _app_instance.focus_until = time.time() + 15
                    elif action == 'focus_heartbeat' and getattr(_app_instance, 'focus_event_id', None) == event['id']:
                        _app_instance.focus_until = time.time() + 15
                    elif action == 'focus_end' and getattr(_app_instance, 'focus_event_id', None) == event['id']:
                        _app_instance.focus_until = 0
                else:
                    _app_instance.events.command(action, payload.get('id'), payload.get('config'))
                if payload.get('id') == 'standing' and payload['action'] in ('complete', 'standing_finish'):
                    record_stand_up_event('stood_up')
                _app_instance.events_menu_dirty = True
                self.send_json_response({'success': True})
            except (ValueError, KeyError, TypeError) as exc:
                self.send_json_response({'error': str(exc)}, status=400)
            return
        if self.path == '/api/config':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 64 * 1024:
                    raise ValueError("config body too large")
                body = self.rfile.read(content_length).decode('utf-8')
                new_config = sanitize_config_update(json.loads(body))

                # 加载现有配置并更新
                with CONFIG_LOCK:
                    config = load_config()
                    config.update(new_config)
                    save_config(config)
                    if _app_instance:
                        _app_instance.apply_config(config)
                
                self.send_json_response({"success": True, "config": config})
            except Exception as e:
                self.send_json_response({"success": False, "error": str(e)}, status=400)
            return

        self.send_error(404)

    def handle_sync(self):
        allowed_hosts = {f'127.0.0.1:{REPORT_PORT}', f'localhost:{REPORT_PORT}'}
        host = self.headers.get('Host')
        origin = self.headers.get('Origin')
        if host not in allowed_hosts or (origin is not None and origin != f'http://{host}'):
            self.send_json_response({'error': '同步设置只能从本机报告页访问'}, status=403)
            return
        sync = getattr(_app_instance, 'device_sync', None)
        if sync is None:
            self.send_json_response({'error': '应用未运行'}, status=503)
            return
        if self.command == 'POST':
            if origin != f'http://{host}' or self.headers.get_content_type() != 'application/json':
                self.send_json_response({'error': '同步设置只能从本机报告页修改'}, status=403)
                return
            try:
                size = int(self.headers.get('Content-Length', 0))
                if not 0 < size <= 16384:
                    raise ValueError('同步请求大小无效')
                payload = json.loads(self.rfile.read(size))
                with CONFIG_LOCK:
                    sync.configure(payload)
            except (ValueError, OSError) as exc:
                self.send_json_response({'error': str(exc)}, status=400)
                return
        self.send_json_response(sync.status())

    def build_today(self):
        """构建今日数据摘要（轻量级端点，供报表页 30 秒轮询使用）"""
        global _app_instance
        config = _app_instance.config.copy() if _app_instance else load_config()
        today_key = str(date.today())
        today_seconds = 0
        today_tools = {}
        is_active = False
        is_monitoring = True
        detail = ""
        resources = []

        day_data = report_ai_history(today_key).get(today_key, {})
        if isinstance(day_data, (int, float)):
            today_seconds = round(day_data, 1)
        else:
            today_seconds = round(day_data.get("total", 0), 1)
            today_tools = {k: round(v, 1) for k, v in day_data.get("tools", {}).items()}
        if _app_instance:
            is_active = _app_instance.is_ai_active
            is_monitoring = _app_instance.is_monitoring
            detail = _app_instance.active_detail
            resources = get_ai_tool_resource_usage()

        return {
            "date": today_key,
            "stand_up": stand_up_summary(today_key),
            "total_seconds": today_seconds,
            "tools": today_tools,
            "limit_minutes": config.get("daily_limit_minutes", 180),
            "is_active": is_active,
            "is_monitoring": is_monitoring,
            "detail": detail,
            "resources": resources,
        }

    def build_daily(self, date_str):
        """构建指定日期的数据"""
        # 验证日期格式
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return {"error": "Invalid date format. Use YYYY-MM-DD."}

        global _app_instance
        config = _app_instance.config.copy() if _app_instance else load_config()
        history = report_ai_history(str(date.today()))
        day_data = history.get(date_str, {})
        if isinstance(day_data, (int, float)):
            total = round(day_data, 1)
            tools = {}
        else:
            total = round(day_data.get("total", 0), 1)
            tools = {k: round(v, 1) for k, v in day_data.get("tools", {}).items()}

        return {
            "date": date_str,
            "stand_up": stand_up_summary(date_str),
            "total_seconds": total,
            "tools": tools,
            "limit_minutes": config.get("daily_limit_minutes", 180),
        }

    def build_summary(self, days):
        """构建多日汇总摘要"""
        global _app_instance
        config = _app_instance.config.copy() if _app_instance else load_config()
        today_obj = date.today()
        today_key = str(today_obj)
        history = report_ai_history(today_key)
        limit_minutes = config.get("daily_limit_minutes", 180)

        # 收集指定天数的数据
        total_seconds = 0
        active_days = 0
        max_day = {"date": "", "seconds": 0}
        all_tools = {}
        daily = []

        for i in range(days - 1, -1, -1):  # 从最早到最近
            d = today_obj - timedelta(days=i)
            d_str = str(d)
            day_data = history.get(d_str, {"total": 0, "tools": {}})

            if isinstance(day_data, (int, float)):
                day_total = day_data
                day_tools = {}
            else:
                day_total = day_data.get("total", 0)
                day_tools = day_data.get("tools", {})

            total_seconds += day_total
            if day_total > 60:
                active_days += 1
            if day_total > max_day["seconds"]:
                max_day = {"date": d_str, "seconds": round(day_total, 1)}

            for tool_name, secs in day_tools.items():
                all_tools[tool_name] = all_tools.get(tool_name, 0) + secs

            daily.append({
                "date": d_str,
                "total": round(day_total, 1),
                "tools": {k: round(v, 1) for k, v in day_tools.items()},
            })

        start_date = str(today_obj - timedelta(days=days - 1))
        end_date = today_key

        return {
            "start_date": start_date,
            "end_date": end_date,
            "days": days,
            "total_seconds": round(total_seconds, 1),
            "daily_avg_seconds": round(total_seconds / days, 1) if days > 0 else 0,
            "active_days": active_days,
            "max_day": max_day,
            "tools": {k: round(v, 1) for k, v in sorted(all_tools.items(), key=lambda x: -x[1])},
            "daily": daily,
            "limit_minutes": limit_minutes,
        }

    def build_monthly_summary(self, months):
        """按月聚合统计（用于 1-2 年趋势）"""
        global _app_instance
        config = _app_instance.config.copy() if _app_instance else load_config()
        today_obj = date.today()
        history = report_ai_history(str(today_obj))
        limit_seconds = config.get("daily_limit_minutes", 180) * 60

        monthly = []
        all_tools = {}
        total_seconds = 0
        max_month = {"month": "", "seconds": 0}

        for idx in range(months - 1, -1, -1):
            month_start = shift_months(today_obj, -idx)
            month_end = shift_months(month_start, 1) - timedelta(days=1)
            if month_end > today_obj:
                month_end = today_obj

            cur = month_start
            month_total = 0
            active_days = 0
            over_limit_days = 0
            month_tools = {}

            while cur <= month_end:
                day_data = history.get(str(cur), {"total": 0, "tools": {}})
                if isinstance(day_data, (int, float)):
                    day_total = float(day_data)
                    day_tools = {}
                else:
                    day_total = float(day_data.get("total", 0))
                    day_tools = day_data.get("tools", {})

                month_total += day_total
                if day_total > 60:
                    active_days += 1
                if day_total > limit_seconds:
                    over_limit_days += 1
                for tool_name, secs in day_tools.items():
                    month_tools[tool_name] = month_tools.get(tool_name, 0) + secs
                cur += timedelta(days=1)

            month_key = f"{month_start.year}-{month_start.month:02d}"
            total_seconds += month_total
            if month_total > max_month["seconds"]:
                max_month = {"month": month_key, "seconds": round(month_total, 1)}
            for tool_name, secs in month_tools.items():
                all_tools[tool_name] = all_tools.get(tool_name, 0) + secs

            days_count = (month_end - month_start).days + 1 if month_end >= month_start else 0
            monthly.append({
                "month": month_key,
                "total_seconds": round(month_total, 1),
                "avg_daily_seconds": round(month_total / days_count, 1) if days_count > 0 else 0,
                "days_count": days_count,
                "active_days": active_days,
                "over_limit_days": over_limit_days,
                "tools": {k: round(v, 1) for k, v in sorted(month_tools.items(), key=lambda x: -x[1])},
            })

        start_month = monthly[0]["month"] if monthly else ""
        end_month = monthly[-1]["month"] if monthly else ""
        return {
            "months": months,
            "start_month": start_month,
            "end_month": end_month,
            "total_seconds": round(total_seconds, 1),
            "avg_monthly_seconds": round(total_seconds / months, 1) if months > 0 else 0,
            "max_month": max_month,
            "tools": {k: round(v, 1) for k, v in sorted(all_tools.items(), key=lambda x: -x[1])},
            "monthly": monthly,
            "limit_minutes": config.get("daily_limit_minutes", 180),
        }

    def build_yearly_summary(self, years):
        """按年聚合统计（用于多年趋势）"""
        global _app_instance
        config = _app_instance.config.copy() if _app_instance else load_config()
        today_obj = date.today()
        history = report_ai_history(str(today_obj))
        limit_seconds = config.get("daily_limit_minutes", 180) * 60

        yearly = []
        all_tools = {}
        total_seconds = 0
        max_year = {"year": "", "seconds": 0}

        for year in range(today_obj.year - years + 1, today_obj.year + 1):
            start_day = date(year, 1, 1)
            end_day = date(year, 12, 31)
            if year == today_obj.year:
                end_day = today_obj

            cur = start_day
            year_total = 0
            active_days = 0
            over_limit_days = 0
            year_tools = {}
            days_count = 0

            while cur <= end_day:
                days_count += 1
                day_data = history.get(str(cur), {"total": 0, "tools": {}})
                if isinstance(day_data, (int, float)):
                    day_total = float(day_data)
                    day_tools = {}
                else:
                    day_total = float(day_data.get("total", 0))
                    day_tools = day_data.get("tools", {})

                year_total += day_total
                if day_total > 60:
                    active_days += 1
                if day_total > limit_seconds:
                    over_limit_days += 1
                for tool_name, secs in day_tools.items():
                    year_tools[tool_name] = year_tools.get(tool_name, 0) + secs
                cur += timedelta(days=1)

            total_seconds += year_total
            if year_total > max_year["seconds"]:
                max_year = {"year": str(year), "seconds": round(year_total, 1)}
            for tool_name, secs in year_tools.items():
                all_tools[tool_name] = all_tools.get(tool_name, 0) + secs

            yearly.append({
                "year": str(year),
                "total_seconds": round(year_total, 1),
                "avg_daily_seconds": round(year_total / days_count, 1) if days_count > 0 else 0,
                "days_count": days_count,
                "active_days": active_days,
                "over_limit_days": over_limit_days,
                "tools": {k: round(v, 1) for k, v in sorted(year_tools.items(), key=lambda x: -x[1])},
            })

        return {
            "years": years,
            "start_year": str(today_obj.year - years + 1),
            "end_year": str(today_obj.year),
            "total_seconds": round(total_seconds, 1),
            "avg_yearly_seconds": round(total_seconds / years, 1) if years > 0 else 0,
            "max_year": max_year,
            "tools": {k: round(v, 1) for k, v in sorted(all_tools.items(), key=lambda x: -x[1])},
            "yearly": yearly,
            "limit_minutes": config.get("daily_limit_minutes", 180),
        }

    def build_report(self):
        global _app_instance
        today = str(date.today())
        history = report_ai_history(today)
        status = {
            "is_active": False,
            "is_monitoring": True,
            "detail": "",
            "today_seconds": 0,
            "today_tools": {},
            "resources": [],
        }
        if _app_instance:
            config = _app_instance.config.copy()
            status["is_active"] = _app_instance.is_ai_active
            status["is_monitoring"] = _app_instance.is_monitoring
            status["detail"] = _app_instance.active_detail
            status["today_seconds"] = history.get(today, {}).get('total', 0)
            status["today_tools"] = history.get(today, {}).get('tools', {})
            # 获取资源使用情况
            status["resources"] = get_ai_tool_resource_usage()
        else:
            config = load_config()
        return {"history": history, "config": config, "status": status,
                "stand_up": report_standing_history()}

    def send_json_response(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # 静默日志


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """多线程 HTTP 服务器，支持同时处理多个请求"""
    daemon_threads = True


def start_report_server():
    """在后台线程启动报告服务器"""
    try:
        server = ThreadingHTTPServer(('127.0.0.1', REPORT_PORT), ReportHandler)
        server.serve_forever()
    except OSError as e:
        print(f"Report server failed to start: {e}")


# ─── 主应用 ───────────────────────────────────────────────

class AITimeGuardApp(rumps.App):
    def __init__(self):
        super().__init__(
            APP_NAME,
            icon=None,
            quit_button=None,
        )
        self.config = load_config()
        defaults = {key: DEFAULT_CONFIG[key] for key in SYNC_CONFIG_KEYS}
        self.device_sync = DeviceSync(CONFIG_DIR, APP_DIR / 'native' / 'SyncCrypto.swift',
                                      {**defaults, **DEFAULT_EVENT_PREFERENCES})
        self.history = load_history()
        self.today_key = str(date.today())
        today_data = self.history.get(self.today_key, {"total": 0, "tools": {}})
        self.today_seconds = today_data.get("total", 0)
        self.today_tools = today_data.get("tools", {})  # {工具名: 秒数}
        self.is_monitoring = True
        self.is_ai_active = False
        self.active_detail = ""
        self.last_check_time = time.time()
        self.last_warning_time = 0
        self.warning_sent = False
        self.limit_warning_sent = False
        self.last_periodic_alert_usage_seconds = self.today_seconds  # 按活跃时长触发周期提醒
        self.last_history_save_time = time.time()     # 历史数据写入节流

        # 倒计时状态（运行时不依赖 AI 监控是否暂停）
        self.countdown_duration_seconds = int(self.config.get("countdown_duration_seconds", 180))
        self.countdown_duration_minutes = max(1, round(self.countdown_duration_seconds / 60))
        self.countdown_remaining_seconds = 0
        self.countdown_state = "idle"  # idle | running | finished
        self.countdown_timer = None

        # 45 分钟站立提醒状态（独立于 AI 监控，到点系统通知）
        self._restore_stand_up_state()

        # 启动一次性诊断：确认菜单栏状态项是否创建并可见
        self.debug_timer = rumps.Timer(self.debug_status_item, 3)
        self.debug_timer.start()

        # 注册全局引用并启动报告服务器
        global _app_instance
        _app_instance = self
        server_thread = threading.Thread(target=start_report_server, daemon=True)
        server_thread.start()

        # 构建菜单
        self.status_item = rumps.MenuItem("状态: 检测中...")
        self.today_item = rumps.MenuItem(f"今日: {format_duration(self.today_seconds)}")
        self.limit_item = rumps.MenuItem(
            f"限额: {format_minutes(self.config['daily_limit_minutes'])}"
        )

        # 近 7 天 AI 使用量可视化（电量监测样式）
        self.stats_header_item = rumps.MenuItem("📊 近 7 天           0:00")
        self.stats_day_items = []
        for _ in range(7):
            self.stats_day_items.append(rumps.MenuItem("  ·"))

        self.separator1 = rumps.separator

        self.pause_item = rumps.MenuItem("暂停监控", callback=self.toggle_monitoring)
        self.separator2 = rumps.separator

        # 限额设置子菜单
        self.limit_menu = rumps.MenuItem("设置每日限额")
        for mins in [60, 90, 120, 150, 180, 240, 300, 360, 480]:
            label = format_minutes(mins)
            item = rumps.MenuItem(label, callback=self.set_limit)
            item._mins = mins
            if mins == self.config['daily_limit_minutes']:
                item.state = True
            self.limit_menu.add(item)

        # 定时弹窗间隔子菜单
        self.periodic_menu = rumps.MenuItem("定时弹窗提醒间隔")
        for mins in [15, 20, 30, 45, 60, 90, 120]:
            label = format_minutes(mins)
            item = rumps.MenuItem(label, callback=self.set_periodic_interval)
            item._mins = mins
            if mins == self.config.get('periodic_alert_minutes', 30):
                item.state = True
            self.periodic_menu.add(item)

        self.periodic_enabled_item = rumps.MenuItem(
            "启用定时弹窗提醒",
            callback=self.toggle_periodic_alert
        )
        self.periodic_enabled_item.state = self.config.get("periodic_alert_enabled", True)

        self.strict_item = rumps.MenuItem(
            "严格模式（超限持续提醒）",
            callback=self.toggle_strict
        )
        self.strict_item.state = self.config.get("strict_mode", False)

        self.reset_item = rumps.MenuItem("重置今日计时", callback=self.reset_today)
        self.separator3 = rumps.separator

        self.history_item = rumps.MenuItem("最近7天统计", callback=self.show_history)
        self.report_item = rumps.MenuItem("查看使用报告", callback=self.open_report)
        self.separator4 = rumps.separator

        # ── 新增：可配置时长的倒计时 ──
        self.countdown_menu = rumps.MenuItem(f"🕒 {self.countdown_duration_minutes} 分钟倒计时")
        self.countdown_action_item = rumps.MenuItem(
            f"开始 {self.countdown_duration_minutes:02d}:00 倒计时",
            callback=self.toggle_countdown,
        )
        self.countdown_menu.add(self.countdown_action_item)
        self.countdown_duration_submenu = rumps.MenuItem("选择时长")
        for mins in COUNTDOWN_DURATION_CHOICES:
            item = rumps.MenuItem(
                f"{mins} 分钟", callback=self.set_countdown_duration
            )
            item._mins = mins
            item.state = (mins == self.countdown_duration_minutes)
            self.countdown_duration_submenu.add(item)
        self.countdown_menu.add(rumps.separator)
        self.countdown_menu.add(self.countdown_duration_submenu)

        # ── 新增：站立提醒 ──
        self.work_shift_item = rumps.MenuItem("下班", callback=self.toggle_work_shift)
        self.stand_up_menu = rumps.MenuItem("🧍 站立提醒")
        self.stand_up_pause_menu = rumps.MenuItem("暂停站立提醒")
        self.stand_up_toggle_item = rumps.MenuItem("启用站立提醒", callback=self.toggle_stand_up)
        self.stand_up_pause_menu.add(self.stand_up_toggle_item)
        self.stand_up_pause_menu.add(rumps.separator)
        self.stand_up_pause_items = []
        for hours in (1, 2):
            item = rumps.MenuItem(f"暂停 {hours} 小时（到期自动恢复）", callback=self.pause_stand_up)
            item._hours = hours
            self.stand_up_pause_items.append(item)
            self.stand_up_pause_menu.add(item)
        self.stand_up_menu.add(self.stand_up_pause_menu)
        self.update_stand_up_pause_controls()

        self.stand_up_interval_submenu = rumps.MenuItem("调整间隔")
        for mins in [30, 45, 60, 90, 120]:
            item = rumps.MenuItem(f"{mins} 分钟", callback=self.set_stand_up_interval)
            item._mins = mins
            if mins == self.stand_up_interval_minutes:
                item.state = True
            self.stand_up_interval_submenu.add(item)
        self.stand_up_menu.add(self.stand_up_interval_submenu)

        self.stand_up_test_item = rumps.MenuItem(
            "立即提醒一次", callback=self.test_stand_up_reminder
        )
        self.stand_up_menu.add(self.stand_up_test_item)
        self.stand_up_menu.add(rumps.MenuItem("我已经站立（记录一次）", callback=self.confirm_stand_up))

        self.stand_up_separator2 = rumps.separator
        self.stand_up_menu.add(self.stand_up_separator2)

        # 菜单栏标题显示方式子菜单
        self.stand_up_title_mode_submenu = rumps.MenuItem("菜单栏显示方式")
        for mode, label in (
            ("final5", "仅剩 5 分钟时显示"),
            ("always", "始终显示倒计时"),
        ):
            item = rumps.MenuItem(label, callback=self.set_stand_up_title_mode)
            item._mode = mode
            if mode == self.stand_up_title_mode:
                item.state = True
            self.stand_up_title_mode_submenu.add(item)
        self.stand_up_menu.add(self.stand_up_title_mode_submenu)

        self.separator5 = rumps.separator

        self.quit_item = rumps.MenuItem("退出", callback=self.quit_app)

        self.events = EventReminders(CONFIG_DIR / 'events.json', self.config)
        self.camera = CameraService(CONFIG_DIR, APP_DIR)
        self.away_screen = AwayScreenSession(APP_DIR)
        self.secure_lock = SecureAwayLock()
        self.events_menu = rumps.MenuItem("⏱ 事件提醒")
        self.events_menu_dirty = True
        self.refresh_event_menu()
        self.events_timer = rumps.Timer(self.tick_events, 1)
        self.events_timer.start()

        self.ai_menu = rumps.MenuItem("AI 使用统计与设置")
        for item in [self.status_item, self.today_item, self.limit_item, self.stats_header_item,
                     *self.stats_day_items, rumps.separator, self.pause_item, self.limit_menu,
                     self.periodic_menu, self.periodic_enabled_item, self.strict_item,
                     self.reset_item, self.history_item]:
            self.ai_menu.add(item)
        self.build_camera_menu()
        self.event_section_item = rumps.MenuItem("⏱ 事件提醒")
        self.event_manage_item = rumps.MenuItem("设置…", callback=self.open_report)
        self.menu = [*self.event_root_items, self.camera_menu, rumps.separator, self.work_shift_item,
                     self.event_manage_item, self.quit_item]
        self.event_root_installed = True

        self.update_title()

        # 启动定时检测
        self.timer = rumps.Timer(self.on_tick, self.config["check_interval_seconds"])
        self.timer.start()

    def capture_sync_results(self):
        history = {day: {'total': row.get('total', 0), 'tools': dict(row.get('tools', {}))}
                   for day, row in self.history.items()}
        history[self.today_key] = {'total': self.today_seconds, 'tools': dict(self.today_tools)}
        return {'ai': history, 'events': self.events.snapshot()['history'], 'standing': load_stand_up_history()}

    def sync_preferences(self):
        return {**{key: self.config[key] for key in SYNC_CONFIG_KEYS}, **self.events.preferences()}

    def apply_sync_preferences(self, desired, expected):
        updates = sanitize_config_update({key: desired[key] for key in SYNC_CONFIG_KEYS if key in desired})
        if any(self.config[key] != value for key, value in updates.items()):
            config = {**self.config, **updates}
            if config['daily_limit_minutes'] != self.config['daily_limit_minutes']:
                self.warning_sent = self.limit_warning_sent = False
            if config['periodic_alert_minutes'] != self.config['periodic_alert_minutes']:
                self.last_periodic_alert_usage_seconds = self.today_seconds
            save_config(config)
            self.apply_config(config)
            self.countdown_duration_seconds = config['countdown_duration_seconds']
            self.countdown_duration_minutes = max(1, round(self.countdown_duration_seconds / 60))
            self.stand_up_interval_minutes = config['stand_up_interval_minutes']
            self.stand_up_title_mode = config['stand_up_title_mode']
            self.events.sync_schedule(config['event_schedule_enabled'])
            self.limit_item.title = f"限额: {format_minutes(config['daily_limit_minutes'])}"
            self.strict_item.state = config['strict_mode']
            self.periodic_enabled_item.state = config['periodic_alert_enabled']
            for item in self.limit_menu.values():
                if hasattr(item, '_mins'):
                    item.state = item._mins == config['daily_limit_minutes']
            for item in self.periodic_menu.values():
                if hasattr(item, '_mins'):
                    item.state = item._mins == config['periodic_alert_minutes']
            for item in self.stand_up_title_mode_submenu.values():
                if hasattr(item, '_mode'):
                    item.state = item._mode == config['stand_up_title_mode']
        if self.events.apply_preferences(desired, expected):
            self.events_menu_dirty = True

    def build_camera_menu(self):
        self.camera_menu = rumps.MenuItem("眨眼检测 · 未开启")
        self.camera_status_item = rumps.MenuItem("检测状态：未开启")
        self.camera_rate_item = rumps.MenuItem("近期频率：等待有效画面")
        self.camera_today_item = rumps.MenuItem("今日：0 次 · 有效检测 0 分钟")
        self.camera_week_item = rumps.MenuItem("近 7 天：0 次")
        self.camera_exercise_item = rumps.MenuItem("连续偏低 0 / 10 分钟 · 今日练习 0 次")
        self.camera_presence_item = rumps.MenuItem("在座状态：未知")
        self.camera_security_item = rumps.MenuItem("屏幕保护：全屏休息展示")
        self.camera_blink_item = rumps.MenuItem("启用眨眼检测", callback=self.toggle_camera_setting)
        self.camera_blink_item._camera_key = 'camera_blink_enabled'
        self.camera_away_item = rumps.MenuItem("离座自动暂停活动", callback=self.toggle_camera_setting)
        self.camera_away_item._camera_key = 'camera_away_enabled'
        self.camera_away_mode_menu = rumps.MenuItem('离座后的屏幕行为')
        self.camera_away_mode_items = []
        for mode, label in [('lock', '系统安全锁屏'), ('fullscreen', '全屏休息展示'), ('none', '仅暂停活动')]:
            item = rumps.MenuItem(label, callback=self.set_away_screen_mode)
            item._away_mode = mode
            self.camera_away_mode_menu.add(item)
            self.camera_away_mode_items.append(item)
        target_menu = rumps.MenuItem("目标眨眼频率")
        self.camera_target_items = []
        for target in (8, 10, 12, 15, 20):
            item = rumps.MenuItem(f"{target} 次／分钟", callback=self.set_camera_value)
            item._camera_key, item._camera_value = 'camera_blink_target', target
            target_menu.add(item)
            self.camera_target_items.append(item)
        delay_menu = rumps.MenuItem("离座确认时间")
        self.camera_delay_items = []
        for seconds in (5, 10, 20, 30, 60):
            item = rumps.MenuItem(f"连续 {seconds} 秒未检测到人", callback=self.set_camera_value)
            item._camera_key, item._camera_value = 'camera_away_seconds', seconds
            delay_menu.add(item)
            self.camera_delay_items.append(item)
        for item in [self.camera_status_item, self.camera_rate_item, self.camera_today_item,
                     self.camera_week_item, self.camera_exercise_item, self.camera_presence_item, self.camera_security_item, rumps.separator,
                     self.camera_blink_item, self.camera_away_item, self.camera_away_mode_menu, target_menu, delay_menu,
                     rumps.MenuItem("重新校准", callback=self.recalibrate_camera),
                     rumps.MenuItem("开始 1 分钟眨眼练习", callback=self.manual_blink_exercise),
                     rumps.MenuItem("详细设置与统计…", callback=self.open_camera_settings)]:
            self.camera_menu.add(item)
        self.update_camera_menu(self.camera.snapshot())

    def toggle_camera_setting(self, sender):
        key = sender._camera_key
        self.config[key] = not self.config.get(key, False)
        save_config(self.config)
        sender.state = self.config[key]

    def set_away_screen_mode(self, sender):
        if sender._away_mode == 'lock' and self.secure_lock.session.error:
            self.show_modal_alert('无法启用安全锁屏', self.secure_lock.session.error)
            return
        self.config['camera_away_system_lock'] = sender._away_mode == 'lock'
        self.config['camera_away_fullscreen'] = sender._away_mode == 'fullscreen'
        save_config(self.config)
        self.update_camera_menu(self.camera.snapshot())

    def set_camera_value(self, sender):
        self.config[sender._camera_key] = sender._camera_value
        save_config(self.config)
        self.update_camera_menu(self.camera.snapshot())

    def recalibrate_camera(self, _):
        self.camera.recalibrate()
        self.update_camera_menu(self.camera.snapshot())

    def open_camera_settings(self, _):
        webbrowser.open(f"http://127.0.0.1:{REPORT_PORT}/#cameraPanel")

    def update_camera_menu(self, state):
        if not hasattr(self, 'camera_menu'):
            return
        statuses = {'disabled': '未开启', 'starting': '正在启动', 'awaiting_permission': '等待系统授权',
                    'running': '检测中', 'system_locked': '安全暂停／等待系统认证', 'outside_hours': '休息时段', 'denied': '未获摄像头权限', 'error': '摄像头不可用'}
        qualities = {'warming': '正在准备', 'calibrating': '正在校准', 'low_fps': '帧率不足',
                     'multiple_faces': '多人入镜', 'eyes_unreliable': '眼部不清晰',
                     'no_person': '未检测到人', 'unavailable': '等待有效画面'}
        status = statuses.get(state['status'], '等待检测')
        blink_enabled = self.config.get('camera_blink_enabled', False)
        if state['status'] == 'running':
            status = qualities.get(state['quality'], '检测中') if blink_enabled else '仅检测离座'
        rate = state.get('blink_rate') if blink_enabled and state['status'] == 'running' else None
        target = self.config.get('camera_blink_target', 12)
        self.camera_menu.title = f"眨眼 · {rate:g} 次/分" if rate is not None else f"眨眼检测 · {status}"
        self.camera_status_item.title = '检测状态：' + status
        result = '低于目标' if rate is not None and rate < target else '达到目标'
        detail = f"{rate:g} 次/分（{result}）" if rate is not None else '等待有效检测满约一分钟' if blink_enabled else '未开启眨眼检测'
        self.camera_rate_item.title = f"近期：{detail} · 目标 {target} 次/分"
        self.camera_today_item.title = f"今日：{state['today_blinks']} 次 · 有效检测 {state['today_observed_seconds']/60:.1f} 分钟"
        today = date.today()
        days = {str(today-timedelta(days=index)) for index in range(7)}
        total = state['today_blinks'] + sum(value.get('blinks', 0) for day, value in state.get('history', {}).items()
                                              if day in days and day != str(today))
        self.camera_week_item.title = f"近 7 天：{total} 次（有效画面内检测）"
        self.camera_exercise_item.title = f"连续偏低 {state.get('low_blink_minutes', 0)} / 10 分钟 · 今日练习 {state.get('today_exercises', 0)} 次"
        presence = {'present': '在座', 'away': '离座', 'unknown': '未知'}.get(state['presence'], '未知')
        self.camera_presence_item.title = '在座状态：' + presence
        self.camera_blink_item.state = blink_enabled
        self.camera_away_item.state = self.config.get('camera_away_enabled', False)
        mode = 'lock' if self.config.get('camera_away_system_lock') else 'fullscreen' if self.config.get('camera_away_fullscreen', True) else 'none'
        for item in self.camera_away_mode_items:
            item.state = item._away_mode == mode
        security = self.secure_lock.snapshot() if hasattr(self, 'secure_lock') else {}
        mode_label = {'lock': '系统安全锁屏', 'fullscreen': '全屏休息展示', 'none': '仅暂停活动'}[mode]
        self.camera_security_item.title = security.get('error') or ('屏幕保护：' + mode_label)
        for item in self.camera_target_items + self.camera_delay_items:
            item.state = self.config.get(item._camera_key) == item._camera_value

    def manual_blink_exercise(self, _):
        try:
            self.open_blink_exercise()
        except (ValueError, OSError) as exc:
            self.show_modal_alert('无法开始练习', str(exc))

    def open_blink_exercise(self):
        if not self.config.get('work_on_duty', True) or self.secure_lock.blocking:
            raise ValueError('锁屏或休息时段内不能进行练习')
        state = self.camera.snapshot()
        if not self.config.get('camera_blink_enabled') or state['status'] != 'running' or state['presence'] != 'present':
            raise ValueError('请先开启眨眼检测并确认在座')
        process = getattr(self, 'native_focus_process', None)
        if process is not None and process.poll() is None:
            raise ValueError('请先结束当前全屏专注')
        self.native_focus_process = subprocess.Popen([sys.executable, str(APP_DIR/'native_focus.py'), '--blink-minute'])

    def show_blink_reminder(self, allowed=True):
        if getattr(self, '_blink_alert_open', False):
            return
        allowed = allowed and self.config.get('work_on_duty', True) and time.time() >= getattr(self, 'focus_until', 0)
        exercise = self.camera.take_blink_exercise_reminder(allowed=allowed)
        state = None if exercise else self.camera.take_blink_reminder(allowed=allowed)
        if state is None and exercise is None:
            return
        self._blink_alert_open = True
        try:
            if exercise:
                result = self.show_modal_alert('一分钟专项眨眼',
                    f"连续 10 个有效检测分钟的眨眼频率都低于你设置的 {exercise['target']} 次／分钟。\n现在做一分钟眨眼练习，暂时放下手头的事情。",
                    ok='开始 1 分钟练习', cancel='稍后')
                if result == 1:
                    try:
                        self.open_blink_exercise()
                    except (ValueError, OSError) as exc:
                        self.show_modal_alert('无法开始练习', str(exc))
            else:
                self.show_modal_alert('眨眼提醒',
                    f"近期眨眼频率约 {state['blink_rate']:g} 次／分钟，低于你设置的 {state['target']} 次／分钟。\n请停一下，自然、轻柔地眨几次眼，放松一下。",
                    ok='知道了')
        finally:
            self.camera.blink_reminder_dismissed(exercise=bool(exercise))
            self._blink_alert_open = False

    def perform_event_action(self, event_id, action):
        try:
            self.events.command(action, event_id)
            if event_id == 'standing' and action == 'complete':
                record_stand_up_event('stood_up')
        except ValueError as exc:
            self.show_modal_alert('事件提醒', str(exc))

    def open_native_focus(self, event_id):
        if self.config.get('event_schedule_enabled', False) and not self.events.sync_schedule(True):
            self.show_modal_alert('活动已暂停', '工作日早上 8 点自动恢复，可点击上班临时恢复。')
            return
        event = next((e for e in self.events.snapshot()['events'] if e['id'] == event_id), None)
        if not event:
            return
        if event['scope'] == 'work' and not self.config.get('work_on_duty', True):
            self.show_modal_alert('已下班', '请先上班，或将事件设置为全天。')
            return
        existing = getattr(self, 'native_focus_process', None)
        if existing and existing.poll() is None:
            return
        arguments = [sys.executable, str(APP_DIR / 'native_focus.py'), event_id]
        if event_id == 'standing':
            arguments.append('--standing-minute')
        self.native_focus_process = subprocess.Popen(arguments)

    def primary_event_action(self, event_id):
        event = next((e for e in self.events.snapshot()['events'] if e['id'] == event_id), None)
        if not event:
            return
        if event['scope'] == 'work' and not self.config.get('work_on_duty', True):
            self.show_modal_alert('已下班', '请先点击上班，再开始工作期间的事件。')
            return
        if event_id == 'standing' or event['mode'] == 'once':
            self.open_native_focus(event_id)
        elif event['pending']:
            result = self.show_modal_alert(event['name'], '现在方便完成吗？', ok='已完成', cancel='稍后提醒')
            self.perform_event_action(event_id, 'complete' if result == 1 else 'snooze')
        elif event['state'] == 'idle':
            self.perform_event_action(event_id, 'start')

    def refresh_event_menu(self):
        installed = getattr(self, 'event_root_installed', False)
        if installed:
            old_items = {id(item) for item in self.event_root_items}
            for key, item in list(self.menu.items()):
                if id(item) in old_items:
                    del self.menu[key]
        self.event_root_items = []
        self.event_menu_items = {}
        self.event_more_items = {}
        for event in self.events.snapshot()['events']:
            event_id = event['id']
            def primary(_, eid=event_id):
                self.primary_event_action(eid)
            item = rumps.MenuItem('event-' + event_id, callback=primary)
            self.event_menu_items[event_id] = item
            self.event_root_items.append(item)
        if installed:
            anchor = next(key for key, item in self.menu.items() if item is self.event_manage_item)
            for item in self.event_root_items:
                self.menu.insert_before(anchor, item)
        self.events_menu_dirty = False

    def tick_events(self, _):
        if hasattr(self, 'device_sync'):
            with CONFIG_LOCK, self.events.lock:
                self.device_sync.tick(self.capture_sync_results, self.sync_preferences, self.apply_sync_preferences)
        if self.config.get('event_schedule_enabled', False):
            active = self.events.sync_schedule(True)
            if active != self.config.get('work_on_duty', True):
                self.config['work_on_duty'] = active
                self.config['stand_up_enabled'] = active
                self.stand_up_enabled = active
                save_config(self.config)
                self.update_stand_up_menu_title()
        if hasattr(self, 'camera'):
            allowed = self.config.get('work_on_duty', True)
            lock_enabled = self.config.get('camera_away_enabled', False) and self.config.get('camera_away_system_lock', False)
            self.secure_lock.poll()
            pause_camera = self.secure_lock.blocking and (lock_enabled or self.secure_lock.pending or self.secure_lock.lock_seen)
            self.camera.configure(self.config, allowed=allowed and not pause_camera)
            camera_state = self.camera.snapshot()
            present = None
            if self.config.get('camera_away_enabled') and camera_state['status'] == 'running':
                present = True if camera_state['presence'] == 'present' else False if camera_state['presence'] == 'away' else None
            effective_presence = self.secure_lock.sync(present, enabled=lock_enabled, allowed=allowed)
            self.events.sync_presence(effective_presence)
            if pause_camera:
                camera_state['status'] = 'system_locked'
            self.update_camera_menu(camera_state)
            focus_process = getattr(self, 'native_focus_process', None)
            focus_running = focus_process is not None and focus_process.poll() is None
            self.away_screen.sync(away=present is False and allowed and not lock_enabled
                                  and not self.secure_lock.pending and self.secure_lock.state != 'locked' and self.config.get('camera_away_fullscreen', True),
                                  blocked=focus_running or time.time() < getattr(self, 'focus_until', 0)
                                  or getattr(self, '_blink_alert_open', False))
        request = getattr(self, 'native_focus_request', None)
        if request:
            self.native_focus_request = None
            self.open_native_focus(request)
        if self.events_menu_dirty:
            self.refresh_event_menu()
        on_duty = self.config.get('work_on_duty', True)
        focusing = time.time() < getattr(self, "focus_until", 0)
        due = [] if focusing else self.events.tick(on_duty)
        modal = []
        for event in due:
            if event['id'] == 'standing':
                record_stand_up_event('reminders')
            if event['notification'] == 'notification':
                self.send_notification('事件提醒', event['name'] + '：到时间了，请在菜单里记录完成。')
            else:
                modal.append(event)
        if modal:
            names = '、'.join(event['name'] for event in modal)
            standing_minute = len(modal) == 1 and modal[0]['id'] == 'standing'
            result = self.show_modal_alert('⏱ ' + names, ('请站起来活动至少 1 分钟。点击后开始倒计时，结束后记录站立。' if standing_minute else '以下事件已到时间：' + names + '\n完成后请确认，稍后处理会保留待完成状态。'),
                                           ok='站立 1 分钟' if standing_minute else ('开始站立并确认其他完成' if any(e['id'] == 'standing' for e in modal) else ('全部已完成' if len(modal) > 1 else '已完成')), cancel='稍后提醒')
            if result == 1:
                for event in modal:
                    if event['id'] == 'standing':
                        self.open_native_focus('standing')
                        continue
                    current = next((e for e in self.events.snapshot()['events'] if e['id'] == event['id']), None)
                    if not current or current['state'] != 'waiting' or not current['pending']:
                        continue
                    self.events.command('complete', event['id'])
                    if event['id'] == 'standing':
                        record_stand_up_event('stood_up')
        for event in self.events.snapshot()['events']:
            item = self.event_menu_items.get(event['id'])
            if item is None:
                continue
            if event['state'] == 'presence_paused':
                status = '离座 · 已暂停'
            elif event['state'] == 'scheduled_pause':
                status = '休息时段 · 已暂停'
            elif event['scope'] == 'work' and not on_duty:
                status = '已下班'
            elif event['state'] == 'paused':
                status = '暂停中 · ' + format_duration(event.get('remaining', 0))
            elif event['state'] == 'snoozed':
                status = '稍后提醒 · ' + format_duration(max(0, event['due'] - time.time()))
            elif event['pending']:
                status = '待完成'
            elif event['due'] is not None:
                status = '剩余 ' + format_duration(max(0, event['due'] - time.time()))
            else:
                status = '未开始'
            if event['mode'] == 'once':
                minutes = event['seconds'] / 60
                duration = f"{minutes:g} 分钟" if minutes >= 1 else f"{event['seconds']:g} 秒"
                item.title = f"开始 {duration}专注" if event['state'] == 'idle' else f"专注 · {status}"
            else:
                item.title = event['name'] + ' · ' + status + (' · 站立 1 分钟' if event['id'] == 'standing' else '')
            enabled = event['id'] == 'standing' or event['mode'] == 'once' or event['pending'] or event['state'] == 'idle'
            if hasattr(item, 'set_callback'):
                if enabled:
                    def primary(_, eid=event['id']):
                        self.primary_event_action(eid)
                    item.set_callback(primary)
                else:
                    item.set_callback(None)
        if hasattr(self, 'camera'):
            self.show_blink_reminder(allowed=not focusing and not modal)
        self.update_title()

    def update_title(self):
        """更新菜单栏显示的标题
        - 倒计时进行中时顶掉所有内容，显示 ⏱MM:SS
        - 站立提醒启用时，把"🧍MM:SS"加在前面作为提醒前缀
        - 其余场景显示 AI 时间状态（PAUSE/OVER/AI/IDLE）
        """
        today_min = self.today_seconds / 60
        limit_min = self.config["daily_limit_minutes"]

        if self.countdown_state == "running":
            mins = self.countdown_remaining_seconds // 60
            secs = self.countdown_remaining_seconds % 60
            self.title = f"⏱{mins:02d}:{secs:02d}"
            return

        # 站立提醒倒计时作为前缀（启用时按 title_mode 规则显示，倒计时不运行时才出现）
        stand_up_prefix = ""
        if not hasattr(self, "events") and self.stand_up_enabled and self.stand_up_last_reminder_time > 0:
            remaining_sec = max(
                0,
                int(self.stand_up_interval_minutes * 60
                    - (time.time() - self.stand_up_last_reminder_time)),
            )
            show_prefix = (
                self.stand_up_title_mode == "always"
                or remaining_sec <= 5 * 60
            )
            if remaining_sec > 0 and show_prefix:
                sm = remaining_sec // 60
                ss = remaining_sec % 60
                stand_up_prefix = f"🧍{sm:02d}:{ss:02d} "
            elif remaining_sec == 0 and self.stand_up_title_mode == "always":
                # 已到点时只在"始终显示"模式下提醒
                stand_up_prefix = "🧍⏰ "
            if self.config.get("stand_up_pending", False):
                stand_up_prefix = "🧍待站立 "

        if hasattr(self, "events"):
            standing = next((event for event in self.events.snapshot()['events'] if event['id'] == 'standing'), None)
            if standing and (standing['scope'] == 'all' or self.config.get('work_on_duty', True)):
                if standing['state'] in ('running', 'waiting'):
                    if standing['pending']:
                        stand_up_prefix = "🧍待站立 "
                    elif standing.get('due') is not None:
                        remaining = max(0, math.ceil(standing['due'] - time.time()))
                        if 0 < remaining <= 300 or self.stand_up_title_mode == 'always':
                            stand_up_prefix = f"🧍{remaining//60:02d}:{remaining%60:02d} " if remaining else "🧍⏰ "

        if not self.is_monitoring:
            self.title = f"{stand_up_prefix}PAUSE {format_duration(self.today_seconds)}"
        elif self.is_ai_active:
            if today_min >= limit_min:
                self.title = f"{stand_up_prefix}OVER {format_duration(self.today_seconds)}"
            else:
                self.title = f"{stand_up_prefix}AI {format_duration(self.today_seconds)}"
        else:
            self.title = f"{stand_up_prefix}IDLE {format_duration(self.today_seconds)}"

    def debug_status_item(self, _):
        """记录一次状态栏项状态，帮助定位不显示问题"""
        try:
            nsapp = getattr(self, "_nsapp", None)
            nsitem = getattr(nsapp, "nsstatusitem", None) if nsapp else None
            if nsitem:
                try:
                    nsitem.setVisible_(True)
                except Exception:
                    pass
                title = nsitem.title()
                visible = nsitem.isVisible() if hasattr(nsitem, "isVisible") else None
                has_image = nsitem.image() is not None
                if not has_image:
                    try:
                        nsitem.setImage_(NSImage.imageNamed_("NSStatusAvailable"))
                        has_image = nsitem.image() is not None
                    except Exception:
                        pass
                debug_log(f"status_item title={title!r} visible={visible} has_image={has_image}")
            else:
                debug_log("status_item missing: nsstatusitem not ready")
        except Exception as e:
            debug_log(f"status_item debug error: {e}")
        finally:
            try:
                self.debug_timer.stop()
            except Exception:
                pass

    def on_tick(self, _):
        """定时检测回调"""
        now = time.time()

        # 每日重置检查
        current_day = str(date.today())
        if current_day != self.today_key:
            self.today_key = current_day
            today_data = self.history.get(self.today_key, {"total": 0, "tools": {}})
            self.today_seconds = today_data.get("total", 0)
            self.today_tools = today_data.get("tools", {})
            self.last_periodic_alert_usage_seconds = self.today_seconds
            self.warning_sent = False
            self.limit_warning_sent = False

        # 事件提醒由独立的一秒定时器处理。
        # 刷新菜单栏标题（站立倒计时前缀）和下拉里的近 7 天可视化
        self.update_title()
        self.update_stand_up_menu_title()
        self.update_weekly_stats()

        if not self.is_monitoring:
            self.last_check_time = now
            return

        # 检测 AI 是否在前台活跃使用
        self.is_ai_active, self.active_detail = check_ai_active(self.config)

        # 累计时间
        if self.is_ai_active:
            elapsed = now - self.last_check_time
            # 防止休眠等导致的大跳跃，最多累计 2 倍检测间隔
            max_elapsed = self.config["check_interval_seconds"] * 2
            elapsed = min(elapsed, max_elapsed)
            self.today_seconds += elapsed

            # 按工具名分别记录（从 active_detail 提取工具名）
            tool_name = infer_tool_name(self.active_detail)
            self.today_tools[tool_name] = self.today_tools.get(tool_name, 0) + elapsed

            # 持久化（节流写入，降低磁盘 IO）
            self.history[self.today_key] = {
                "total": self.today_seconds,
                "tools": self.today_tools,
            }
            if now - self.last_history_save_time >= HISTORY_SAVE_INTERVAL_SECONDS:
                save_history(self.history)
                self.last_history_save_time = now

        self.last_check_time = now

        # 更新菜单项
        if self.is_ai_active:
            self.status_item.title = f"状态: 🟢 {self.active_detail}"
        else:
            self.status_item.title = "状态: ⚪ AI 工具未在前台使用"
        self.today_item.title = f"今日已用: {format_duration(self.today_seconds)}"
        self.update_title()

        # 检查是否需要提醒
        today_min = self.today_seconds / 60
        limit_min = self.config["daily_limit_minutes"]
        warn_at = limit_min * self.config["warning_at_percent"] / 100
        remind_interval = self.config["remind_interval_minutes"] * 60  # 转为秒

        # 80% 预警
        if today_min >= warn_at and not self.warning_sent and today_min < limit_min:
            self.warning_sent = True
            remaining = format_minutes(limit_min - today_min)
            self.show_modal_alert(
                "⚠️ AI 使用时间预警",
                f"今日已使用 {format_minutes(today_min)}，"
                f"剩余约 {remaining}。\n请注意控制使用时间！"
            )

        # 达到限额
        if today_min >= limit_min:
            if not self.limit_warning_sent:
                self.limit_warning_sent = True
                self.last_warning_time = now
                self.show_modal_alert(
                    "🔴 AI 使用时间已到！",
                    f"今日已使用 {format_minutes(today_min)}，"
                    f"已达到 {format_minutes(limit_min)} 的限额。\n"
                    "请休息一下，做点别的事情吧！"
                )
            elif (self.config.get("strict_mode") and
                  self.is_ai_active and
                  now - self.last_warning_time >= remind_interval):
                self.last_warning_time = now
                overtime = format_minutes(today_min - limit_min)
                self.show_modal_alert(
                    "🔴 你还在用 AI！",
                    f"已超出限额 {overtime}，请立即休息！\n"
                    "你可以散散步、喝杯水，或者做些不需要 AI 的工作。"
                )

        # ─── 每 N 分钟阻塞式弹窗提醒（必须手动关闭） ───
        periodic_enabled = self.config.get("periodic_alert_enabled", True)
        periodic_interval = self.config.get("periodic_alert_minutes", 30) * 60
        if (periodic_enabled and
            self.is_ai_active and
            self.today_seconds - self.last_periodic_alert_usage_seconds >= periodic_interval):
            self.last_periodic_alert_usage_seconds = self.today_seconds
            self.show_periodic_alert()

    def send_notification(self, title, message):
        """发送 macOS 通知"""
        try:
            rumps.notification(
                title=title,
                subtitle=APP_NAME,
                message=message,
                sound=True,
            )
        except Exception:
            # fallback: 使用 osascript
            try:
                script = (
                    f'display notification "{message}" '
                    f'with title "{title}" '
                    f'subtitle "{APP_NAME}" '
                    f'sound name "Glass"'
                )
                subprocess.run(
                    ["osascript", "-e", script],
                    capture_output=True, timeout=5
                )
            except Exception:
                pass

    def show_modal_alert(self, title, message, ok="知道了", cancel=None):
        """弹出阻塞式模态框，直到用户点击按钮才关闭

        凡是"必须让用户看到"的提醒都要走这里，不要用 send_notification：
        rumps 走的是已废弃的 NSUserNotification，而本项目跑在没有 bundle ID 的
        Python 进程里，系统没有对应的通知授权记录，横幅会被静默丢弃——通知确实
        进了通知中心（deliveredNotifications 里查得到），但屏幕上不会弹出来。
        模态框不依赖通知授权，是唯一可靠的用户可见提示。
        """
        if time.time() < getattr(self, "focus_until", 0) or (hasattr(self, "secure_lock") and (self.secure_lock.pending or self.secure_lock.state == "locked" or (self.config.get("camera_away_system_lock") and self.config.get("camera_away_enabled") and self.secure_lock.blocking))):
            return None
        try:
            options = dict(title=title, message=message, ok=ok)
            if cancel is not None:
                options["cancel"] = cancel
            return rumps.alert(**options)
        except Exception:
            # 极端情况下弹窗失败，退回系统通知，至少不静默失败
            self.send_notification(title, message)

    def show_periodic_alert(self):
        if hasattr(self, 'camera') and self.config.get('camera_away_enabled') and self.camera.snapshot()['presence'] == 'away':
            return
        """显示阻塞式弹窗，用户必须手动关闭"""
        today_min = self.today_seconds / 60
        limit_min = self.config["daily_limit_minutes"]
        remaining = max(0, limit_min - today_min)
        interval = self.config.get("periodic_alert_minutes", 30)

        if today_min >= limit_min:
            overtime = format_minutes(today_min - limit_min)
            title = "🔴 该休息了！你已经超出限额！"
            msg = (
                f"你已经连续使用 AI 工具很久了！\n\n"
                f"📊 今日已用: {format_duration(self.today_seconds)}\n"
                f"⏰ 每日限额: {format_minutes(limit_min)}\n"
                f"🚨 已超出: {overtime}\n\n"
                f"请立即停下来休息一下！\n"
                f"• 站起来走走，活动身体\n"
                f"• 喝杯水，看看远处\n"
                f"• 想想是否真的需要 AI 来完成这个任务\n\n"
                f"（此弹窗每 {interval} 分钟出现一次，你必须手动关闭）"
            )
        else:
            title = "⏰ 定时提醒：该休息一下了！"
            msg = (
                f"你已经持续使用 AI 工具 {format_duration(self.today_seconds)} 了。\n\n"
                f"📊 今日已用: {format_duration(self.today_seconds)}\n"
                f"⏰ 每日限额: {format_minutes(limit_min)}\n"
                f"⏳ 剩余: {format_minutes(remaining)}\n\n"
                f"休息一下再继续吧！\n"
                f"• 让眼睛休息 20 秒，看看 20 英尺外的东西\n"
                f"• 伸展一下肩膀和手腕\n"
                f"• 深呼吸几次，理清思路\n\n"
                f"（此弹窗每 {interval} 分钟出现一次，你必须手动关闭）"
            )

        # rumps.alert 是阻塞式的，用户必须点击按钮才能关闭
        rumps.alert(
            title=title,
            message=msg,
            ok="知道了，我会休息的",
        )

    def toggle_monitoring(self, sender):
        self.is_monitoring = not self.is_monitoring
        sender.title = "恢复监控" if not self.is_monitoring else "暂停监控"
        self.last_check_time = time.time()
        self.update_title()

    def apply_config(self, new_config):
        """应用配置到运行时状态，必要时重建定时器"""
        old_interval = self.config.get("check_interval_seconds", 10)
        self.config = new_config
        new_interval = self.config.get("check_interval_seconds", 10)
        if new_interval != old_interval:
            try:
                self.timer.stop()
            except Exception:
                pass
            self.timer = rumps.Timer(self.on_tick, new_interval)
            self.timer.start()

    def set_limit(self, sender):
        new_limit = sender._mins
        self.config["daily_limit_minutes"] = new_limit
        save_config(self.config)

        # 更新菜单勾选状态
        for item in self.limit_menu.values():
            if hasattr(item, '_mins'):
                item.state = (item._mins == new_limit)

        self.limit_item.title = f"限额: {format_minutes(new_limit)}"

        # 重置提醒状态，让新限额生效
        self.warning_sent = False
        self.limit_warning_sent = False
        self.update_title()

        self.show_modal_alert(
            "限额已更新",
            f"每日限额已设为 {format_minutes(new_limit)}",
        )

    def toggle_strict(self, sender):
        self.config["strict_mode"] = not self.config.get("strict_mode", False)
        sender.state = self.config["strict_mode"]
        save_config(self.config)

    def set_periodic_interval(self, sender):
        new_interval = sender._mins
        self.config["periodic_alert_minutes"] = new_interval
        save_config(self.config)

        for item in self.periodic_menu.values():
            if hasattr(item, '_mins'):
                item.state = (item._mins == new_interval)

        # 重置计时，从现在开始算下一个周期
        self.last_periodic_alert_usage_seconds = self.today_seconds

        self.show_modal_alert(
            "定时提醒已更新",
            f"每 {format_minutes(new_interval)} 弹窗提醒一次",
        )

    def toggle_periodic_alert(self, sender):
        enabled = not self.config.get("periodic_alert_enabled", True)
        self.config["periodic_alert_enabled"] = enabled
        sender.state = enabled
        save_config(self.config)
        if enabled:
            self.last_periodic_alert_usage_seconds = self.today_seconds

    def reset_today(self, _):
        response = rumps.alert(
            title="确认重置",
            message="确定要重置今日的使用计时吗？\n此操作不可撤销。",
            ok="确定重置",
            cancel="取消",
        )
        if response == 1:  # OK
            self.today_seconds = 0
            self.today_tools = {}
            self.last_periodic_alert_usage_seconds = 0
            self.history[self.today_key] = {"total": 0, "tools": {}}
            save_history(self.history)
            self.warning_sent = False
            self.limit_warning_sent = False
            self.update_title()
            self.today_item.title = f"今日已用: {format_duration(0)}"

    def show_history(self, _):
        history = load_history()
        lines = []
        today = date.today()
        total = 0
        stand_history = load_stand_up_history()
        reminder_total = stood_total = 0
        for i in range(6, -1, -1):
            d = date.fromordinal(today.toordinal() - i)
            key = str(d)
            day_data = history.get(key, {"total": 0, "tools": {}})
            if isinstance(day_data, (int, float)):
                secs = day_data
            else:
                secs = day_data.get("total", 0)
            if i == 0:
                secs = self.today_seconds
            total += secs
            stand_day = stand_history.get(key, {})
            reminders = len(stand_day.get("reminders", []))
            stood = len(stand_day.get("stood_up", []))
            reminder_total += reminders
            stood_total += stood
            day_label = "今天" if i == 0 else ("昨天" if i == 1 else d.strftime("%m/%d"))
            bar_len = min(30, int(secs / 60 / 10))  # 每10分钟一格
            bar = "█" * bar_len if bar_len > 0 else "·"
            lines.append(f"{day_label:>6}  {format_duration(secs):>8}  {bar}  提醒 {reminders} 次 · 站立 {stood} 次")

        avg_min = (total / 7) / 60
        lines.append(f"\n7日平均: {format_minutes(avg_min)}/天")
        lines.append(f"7日总计: {format_duration(total)}")

        lines.append(f"7日站立: 提醒 {reminder_total} 次 · 已站立 {stood_total} 次")

        rumps.alert(
            title="最近 7 天 AI 使用与站立统计",
            message="\n".join(lines),
            ok="好的",
        )

    def open_report(self, _):
        """在浏览器中打开使用报告"""
        webbrowser.open(f"http://127.0.0.1:{REPORT_PORT}")

    # ── 倒计时 ─────────────────────────────────────────────
    def toggle_countdown(self, _):
        """根据当前状态切换：开始 / 取消倒计时"""
        if self.countdown_state == "running":
            self.cancel_countdown()
        else:
            self.start_countdown()

    def start_countdown(self):
        """启动一次新的倒计时"""
        if self.countdown_state == "running":
            return
        self.countdown_remaining_seconds = self.countdown_duration_seconds
        self.countdown_state = "running"
        if self.countdown_timer is None:
            self.countdown_timer = rumps.Timer(self.countdown_tick, 1)
        self.countdown_timer.start()
        self.countdown_action_item.title = "取消倒计时"
        mins = self.countdown_remaining_seconds // 60
        secs = self.countdown_remaining_seconds % 60
        self.countdown_menu.title = f"🕒 倒计时 {mins:02d}:{secs:02d}"
        self.update_title()

    def cancel_countdown(self):
        """手动取消倒计时（运行中或已完成都重置为空闲）"""
        if self.countdown_timer is not None:
            try:
                self.countdown_timer.stop()
            except Exception:
                pass
        self.countdown_state = "idle"
        self.countdown_remaining_seconds = 0
        self.refresh_countdown_labels()
        self.update_title()

    def countdown_tick(self, _):
        """每秒回调，更新倒计时显示"""
        self.countdown_remaining_seconds -= 1
        if self.countdown_remaining_seconds <= 0:
            self.countdown_finished()
            return
        mins = self.countdown_remaining_seconds // 60
        secs = self.countdown_remaining_seconds % 60
        self.countdown_menu.title = f"🕒 倒计时 {mins:02d}:{secs:02d}"
        self.update_title()

    def countdown_finished(self):
        """倒计时结束：通知 + 切到 finished 状态"""
        if self.countdown_timer is not None:
            try:
                self.countdown_timer.stop()
            except Exception:
                pass
        self.countdown_state = "finished"
        self.countdown_remaining_seconds = 0
        self.refresh_countdown_labels()
        self.update_title()
        self.show_modal_alert(
            f"🕒 {self.countdown_duration_minutes} 分钟倒计时结束",
            "可以休息一下眼睛、伸个懒腰，或继续专注工作。",
        )

    def set_countdown_duration(self, sender):
        """选择倒计时时长，并记住该选择（下次启动沿用）

        没在倒计时就直接开始，省掉再点一次"开始"；已经在跑了就只改时长，
        不打断当前这次。
        """
        new_minutes = int(sender._mins)
        self.countdown_duration_minutes = new_minutes
        self.countdown_duration_seconds = new_minutes * 60
        self.config["countdown_duration_seconds"] = self.countdown_duration_seconds
        save_config(self.config)

        # 更新勾选状态
        for item in self.countdown_duration_submenu.values():
            if hasattr(item, "_mins"):
                item.state = (item._mins == new_minutes)

        if self.countdown_state == "running":
            self.refresh_countdown_labels()
            return
        self.start_countdown()

    def refresh_countdown_labels(self):
        """把菜单文案刷成当前时长；运行中只更新"取消"，避免打断正在跑的倒计时"""
        mins = self.countdown_duration_minutes
        if self.countdown_state == "running":
            self.countdown_action_item.title = "取消倒计时"
            return
        if self.countdown_state == "finished":
            self.countdown_action_item.title = f"重新开始 {mins:02d}:00 倒计时"
            self.countdown_menu.title = f"🕒 {mins} 分钟倒计时（已完成）"
            return
        self.countdown_action_item.title = f"开始 {mins:02d}:00 倒计时"
        self.countdown_menu.title = f"🕒 {mins} 分钟倒计时"

    # ── 站立提醒 ───────────────────────────────────────────
    def _restore_stand_up_state(self):
        """从配置恢复站立提醒状态

        关键点：配置里为 0（"从未提醒"）时用当前时间兜底，并**立刻落盘**。
        否则配置永远是 0，每次重启都会被重新当成"从未提醒"，
        倒计时每次都从头开始 —— 这正是之前"重启后站立提醒时间被重置"的根因。
        """
        self.stand_up_interval_minutes = int(self.config.get("stand_up_interval_minutes", 45))
        self.stand_up_enabled = bool(self.config.get("stand_up_enabled", False))
        if not self.config.get("work_on_duty", True):
            self.stand_up_enabled = False
        saved_last = float(self.config.get("stand_up_last_reminder_time", 0) or 0)
        if saved_last > 0:
            self.stand_up_last_reminder_time = saved_last
        else:
            self.stand_up_last_reminder_time = time.time()
            self.config["stand_up_last_reminder_time"] = self.stand_up_last_reminder_time
            save_config(self.config)
        # 菜单栏标题显示方式：final5 = 仅剩 5 分钟时显示前缀；always = 始终显示
        self.stand_up_title_mode = self.config.get("stand_up_title_mode", "final5")
        if self.stand_up_title_mode not in ("final5", "always"):
            self.stand_up_title_mode = "final5"

    def toggle_work_shift(self, _):
        on_duty = not self.config.get("work_on_duty", True)
        self.config["work_on_duty"] = on_duty
        self.config["stand_up_pause_until"] = 0.0
        self.config["stand_up_pause_hours"] = 0
        self.config["stand_up_pending"] = False
        self.config["stand_up_enabled"] = on_duty
        self.stand_up_enabled = on_duty
        if on_duty:
            # 明确上班开始新时段；普通重启不会改变计时起点。
            self.stand_up_last_reminder_time = time.time()
            self.config["stand_up_last_reminder_time"] = self.stand_up_last_reminder_time
        save_config(self.config)
        if hasattr(self, "events"):
            if self.config.get('event_schedule_enabled', False):
                self.events.override_schedule(on_duty)
            else:
                self.events.shift(on_duty)
            self.events_menu_dirty = True
        self.update_stand_up_menu_title()
        self.update_title()

    def toggle_stand_up(self, sender):
        """切换站立提醒开关"""
        if not self.config.get("work_on_duty", True):
            return
        if self.stand_up_enabled:
            AITimeGuardApp.pause_stand_up(self, None)
            sender.state = False
            return
        self.config["stand_up_pause_until"] = 0.0
        self.stand_up_enabled = True
        sender.state = False
        self.config["stand_up_enabled"] = self.stand_up_enabled
        if self.stand_up_enabled and self.stand_up_last_reminder_time <= 0:
            # 仅首次启用建立起点；关闭再启用保留已累计时间
            self.stand_up_last_reminder_time = time.time()
            self.config["stand_up_last_reminder_time"] = self.stand_up_last_reminder_time
        save_config(self.config)
        self.update_stand_up_menu_title()
        # 菜单栏标题前缀也要立刻刷，否则要等下一个 on_tick 才看到
        self.update_title()
        AITimeGuardApp.update_stand_up_pause_controls(self)

    def update_stand_up_pause_controls(self):
        on_duty = self.config.get("work_on_duty", True)
        if hasattr(self, "work_shift_item"):
            self.work_shift_item.title = "下班" if on_duty else "上班"
        paused = not self.stand_up_enabled and bool(self.config.get("stand_up_pause_until", 0))
        self.stand_up_toggle_item.state = False
        self.stand_up_toggle_item.title = (
            "已下班，请先点击上班" if not on_duty else
            "立即恢复站立提醒" if paused else
            "站立提醒已启用" if self.stand_up_enabled else "启用站立提醒"
        )
        # 状态文字不可点击；恢复和首次启用是动作，均不使用勾选。
        if hasattr(self.stand_up_toggle_item, "set_callback"):
            self.stand_up_toggle_item.set_callback(None if self.stand_up_enabled or not on_duty else self.toggle_stand_up)
        if hasattr(self, "stand_up_pause_menu"):
            self.stand_up_pause_menu.state = paused
            self.stand_up_pause_menu.title = "暂停站立提醒（暂停中）" if paused else "暂停站立提醒"
        for item in getattr(self, "stand_up_pause_items", []):
            item.state = paused and item._hours == self.config.get("stand_up_pause_hours", 0)
            if hasattr(item, "set_callback"):
                item.set_callback(self.pause_stand_up if on_duty else None)

    def pause_stand_up(self, sender):
        """限时静音提醒，保留计时起点和待站立状态。"""
        if not self.config.get("work_on_duty", True):
            return
        hours = max(1, min(2, int(getattr(sender, "_hours", 2))))
        self.config["stand_up_pause_hours"] = hours
        self.config["stand_up_pause_until"] = time.time() + hours * 3600
        self.config["stand_up_enabled"] = False
        self.stand_up_enabled = False
        self.stand_up_toggle_item.state = False
        AITimeGuardApp.update_stand_up_pause_controls(self)
        save_config(self.config)
        self.update_stand_up_menu_title()
        self.update_title()

    def resume_expired_stand_up_pause(self):
        if not self.config.get("work_on_duty", True):
            return False
        until = self.config.get("stand_up_pause_until", 0)
        if not until or time.time() < until:
            return False
        self.config["stand_up_pause_until"] = 0.0
        self.config["stand_up_enabled"] = True
        self.stand_up_enabled = True
        AITimeGuardApp.update_stand_up_pause_controls(self)
        save_config(self.config)
        self.fire_stand_up_reminder(force=True, resumed=True)
        return True

    def set_stand_up_interval(self, sender):
        """调整站立提醒间隔（分钟）"""
        new_interval = int(sender._mins)
        self.stand_up_interval_minutes = new_interval
        self.config["stand_up_interval_minutes"] = new_interval
        # 调整间隔只改变目标时长，保留本轮已经累计的时间
        save_config(self.config)
        # 更新勾选状态
        for item in self.stand_up_interval_submenu.values():
            if hasattr(item, "_mins"):
                item.state = (item._mins == new_interval)
        self.update_stand_up_menu_title()

    def test_stand_up_reminder(self, _):
        """立即触发一次站立提醒（用于测试通知）"""
        # fire_stand_up_reminder 内部已弹模态框，这里不再叠加第二个弹窗
        self.fire_stand_up_reminder(force=True)
        # 菜单标题给可见反馈
        self._show_stand_up_feedback("已发送 ✅")

    def fire_stand_up_reminder(self, force=False, resumed=False):
        """到点时由 on_tick 调用；force=True 表示手动测试"""
        if not self.config.get("work_on_duty", True):
            return
        now = time.time()
        pending = self.config.get("stand_up_pending", False)
        interval = STAND_UP_RETRY_SECONDS if pending else self.stand_up_interval_minutes * 60
        if not force and now - self.stand_up_last_reminder_time < interval:
            return
        self.stand_up_last_reminder_time = now
        self.config["stand_up_last_reminder_time"] = now
        self.config["stand_up_pending"] = True
        save_config(self.config)
        record_stand_up_event("reminders")
        result = self.show_modal_alert(
            "🧍 暂停已到期，站立提醒已恢复" if resumed else "🧍 站起来活动一下",
            "还没有记录站立，请站起来活动肩颈、眺望远处。\n"
            "点击“我已经站立”记录并开始下一轮倒计时。\n"
            "点击“知道了”将于 5 分钟后再次提醒。",
            ok="我已经站立", cancel="知道了",
        )
        if result == 1:
            AITimeGuardApp.confirm_stand_up(self, None)
        self.update_stand_up_menu_title()

    def confirm_stand_up(self, _):
        record_stand_up_event("stood_up")
        self.config["stand_up_pending"] = False
        self.stand_up_last_reminder_time = time.time()
        self.config["stand_up_last_reminder_time"] = self.stand_up_last_reminder_time
        save_config(self.config)
        self.update_stand_up_menu_title()
        self.update_title()

    def update_stand_up_menu_title(self):
        """根据开关、间隔、上次提醒时间刷新菜单标题（禁用时也显示间隔）"""
        now = time.time()
        AITimeGuardApp.update_stand_up_pause_controls(self)
        if not self.config.get("work_on_duty", True):
            self.stand_up_menu.title = "🧍 站立提醒（已下班）"
            return
        feedback_text = getattr(self, "_stand_up_feedback_text", "")
        feedback_expire = getattr(self, "_stand_up_feedback_expire", 0)
        if feedback_text and feedback_expire > now:
            self.stand_up_menu.title = f"🧍 站立提醒（{feedback_text}）"
            return
        until = self.config.get("stand_up_pause_until", 0)
        if not self.stand_up_enabled and until:
            remaining = max(0, int(until - now))
            self.stand_up_menu.title = f"🧍 站立提醒（暂停中 · {format_duration(remaining)} 后恢复）"
            self.stand_up_toggle_item.title = "立即恢复站立提醒"
            return
        if not self.stand_up_enabled:
            self.stand_up_menu.title = f"🧍 站立提醒（{self.stand_up_interval_minutes} 分钟）"
            return
        if self.config.get("stand_up_pending", False):
            self.stand_up_menu.title = "🧍 站立提醒（待站立 · 每 5 分钟提醒）"
            return
        elapsed = now - self.stand_up_last_reminder_time
        remaining_sec = max(
            0, int(self.stand_up_interval_minutes * 60 - elapsed)
        )
        if remaining_sec <= 0:
            self.stand_up_menu.title = "🧍 站立提醒（即将提醒…）"
        else:
            mins = remaining_sec // 60
            secs = remaining_sec % 60
            self.stand_up_menu.title = f"🧍 站立提醒（下次 {mins:02d}:{secs:02d}）"

    def _show_stand_up_feedback(self, text, duration=2.5):
        """在菜单标题里临时显示反馈文字，duration 秒后自动还原"""
        self._stand_up_feedback_text = text
        self._stand_up_feedback_expire = time.time() + duration
        self.update_stand_up_menu_title()
        # 用一次性 rumps.Timer 在主线程里清掉反馈
        timer = getattr(self, "_stand_up_feedback_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        new_timer = rumps.Timer(self._clear_stand_up_feedback, duration + 0.5)
        self._stand_up_feedback_timer = new_timer
        new_timer.start()

    def _clear_stand_up_feedback(self, _):
        self._stand_up_feedback_text = ""
        self._stand_up_feedback_expire = 0
        self.update_stand_up_menu_title()


    def set_stand_up_title_mode(self, sender):
        """切换菜单栏标题显示方式：final5 / always"""
        mode = getattr(sender, "_mode", None)
        if mode not in ("final5", "always"):
            return
        self.stand_up_title_mode = mode
        self.config["stand_up_title_mode"] = mode
        save_config(self.config)
        for item in self.stand_up_title_mode_submenu.values():
            if hasattr(item, "_mode"):
                item.state = (item._mode == mode)
        # 立刻刷新菜单栏标题，让用户看到效果
        self.update_title()

    def update_weekly_stats(self):
        """刷新菜单里近 7 天的可视化（电量监测样式 + NSColor 主题色）"""
        today = date.today()
        days = []
        total_secs = 0
        stand_history = load_stand_up_history()
        for i in range(6, -1, -1):
            d = date.fromordinal(today.toordinal() - i)
            d_str = str(d)
            day_data = self.history.get(d_str, {"total": 0, "tools": {}})
            if isinstance(day_data, dict):
                secs = day_data.get("total", 0)
            else:
                secs = day_data
            days.append((d, secs))
            total_secs += secs

        # 写入"今日"实时累计，保证今日的条和数字不会因为节流滞后
        if days:
            _, last_secs = days[-1]
            if abs(last_secs - self.today_seconds) > 0.5:
                days[-1] = (days[-1][0], self.today_seconds)
                total_secs = sum(s for _, s in days)

        limit_minutes = self.config.get("daily_limit_minutes", 180)

        stand_counts = [(len(stand_history.get(str(d), {}).get("reminders", [])),
                         len(stand_history.get(str(d), {}).get("stood_up", []))) for d, _ in days]
        count_width = max(1, *(len(str(count)) for pair in stand_counts for count in pair))
        reminder_total = sum(pair[0] for pair in stand_counts)
        stood_total = sum(pair[1] for pair in stand_counts)

        # ── 表头 ──
        # 「近 7 天」用 labelColor，合计时长用语义色；两段独立着色，
        # 避免整行染色导致深色窗口下标题看不清。
        _set_segmented_title(
            self.stats_header_item,
            [
                ("  近 7 天", "label", "bold"),
                (" · 合计 ", "gray", None),
                (format_duration(total_secs),
                 _color_name_for_total_hours(total_secs / 3600), "digit"),
                (f" · 提醒 {reminder_total} 次 · 站立 {stood_total} 次", "secondary", None),
            ],
        )

        # ── 柱状图：轨道 + 限额刻度 ──
        # 满格 = 5 小时，10 格；轨道用 ░ 铺满全长，一眼看出"占限额多少"。
        # │ 是每日限额在轨道上的位置，轨道本身代表 5 小时上限。
        bar_unit = 30 * 60          # 1 格 = 30 分钟
        max_bars = 10               # 10 格 = 5 小时
        limit_bars = limit_minutes / 30.0   # 限额落在第几格（可为小数）
        limit_col = max(1, min(max_bars - 1, int(round(limit_bars))))

        for i, (d, secs) in enumerate(days):
            if i == len(days) - 1:
                day_label = "今天"
            elif i == len(days) - 2:
                day_label = "昨天"
            else:
                day_label = d.strftime("%m/%d")

            # 柱子：填满的部分用语义色，剩余轨道用 quaternary（浅色下是浅灰、
            # 深色下是深灰，不会抢戏但能看出边界）
            bar_count = min(max_bars, secs / bar_unit)
            day_color = _color_name_for_day_seconds(secs, limit_minutes)
            filled = "█" * int(bar_count)
            # 不足一格的部分用 ▏ 表示，避免几十分钟的数据看起来是空的
            partial = "▏" if (0 < bar_count - int(bar_count) and not filled) else ""

            # 把 │ 插到限额位置（刻度线独占一列，所以整行恒为 max_bars + 1 列，
            # 所有日期的时长数字才会对齐）
            left_cells = filled + partial
            if len(left_cells) >= limit_col:
                # 柱子已经盖过刻度线：语义色本身已经表达"超限"，刻度线不再画，
                # 但补一格轨道保持行宽一致
                bar_segments = [
                    (left_cells, day_color, "mono"),
                    ("░" * (max_bars - len(left_cells) + 1), "quaternary", "mono"),
                ]
            else:
                bar_segments = [
                    (left_cells, day_color, "mono"),
                    ("░" * (limit_col - len(left_cells)), "quaternary", "mono"),
                    ("│", "gray", "mono"),
                    ("░" * (max_bars - limit_col), "quaternary", "mono"),
                ]

            # 日期与时长都用 labelColor 起步（自动跟随明暗），
            # 0 天的时长用 secondary —— 在深色窗口下依然可读。
            dur_text = format_duration(secs) if secs > 0 else "—"
            dur_color = day_color if secs > 0 else "secondary"
            is_today = i == len(days) - 1

            _set_segmented_title(
                self.stats_day_items[i],
                [
                    ("  ", None, None),
                    (_pad_display(day_label, 5, "right"),
                     "label", "bold" if is_today else None),
                    ("  ", None, None),
                    *bar_segments,
                    ("  ", None, None),
                    # 右补空格到固定宽度，让所有行的时长数字对齐。
                    # 时长段用的是等宽数字字体，按字符数补即可（"—" 在该字体下也是一格），
                    # 不能用 _pad_display：它按东亚字宽算，会给破折号多补一格。
                    (dur_text.rjust(7), dur_color, "digit"),
                    ("  提醒 ", "secondary", None),
                    (str(stand_counts[i][0]).rjust(count_width), "label", "digit"),
                    (" 次 · 站立 ", "secondary", None),
                    (str(stand_counts[i][1]).rjust(count_width), "green" if stand_counts[i][1] else "secondary", "digit"),
                    (" 次", "secondary", None),
                ],
            )

    def quit_app(self, _):
        if hasattr(self, "away_screen"):
            self.away_screen.stop()
        if hasattr(self, "camera"):
            self.camera.stop()
        if hasattr(self, "events_timer"):
            self.events_timer.stop()
        # 保存数据
        self.history[self.today_key] = {"total": self.today_seconds, "tools": self.today_tools}
        save_history(self.history)
        # 保存站立提醒状态，避免下次启动立即触发
        self.config["stand_up_last_reminder_time"] = self.stand_up_last_reminder_time
        save_config(self.config)
        # 清理倒计时定时器
        if self.countdown_timer is not None:
            try:
                self.countdown_timer.stop()
            except Exception:
                pass
        feedback_timer = getattr(self, "_stand_up_feedback_timer", None)
        if feedback_timer is not None:
            try:
                feedback_timer.stop()
            except Exception:
                pass
        rumps.quit_application()


if __name__ == "__main__":
    app = AITimeGuardApp()
    app.run()
