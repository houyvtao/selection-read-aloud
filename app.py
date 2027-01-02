# -*- coding: utf-8 -*-
"""ChatGPT / Obsidian / 豆包桌面端 / Edge 浏览器划词朗读助手。

只监听 ChatGPT.exe / Obsidian.exe / Doubao.exe / msedge.exe 窗口内的鼠标划词/双击选词：
- 检测到选区就在选区旁弹出深色小窗，默认静音，不自动朗读；
- 选中英文：小窗显示中文翻译，后台预加载英文原文语音；
- 选中中文：小窗显示英文翻译，后台预加载英文译文语音；
- 顶部只有一个喇叭切换按钮：点亮即从头朗读英文，再点熄灭立即停止；
- 按住卡片可拖动位置；点空白处卡片收起（播放中则让声音继续播完再清缓存）；
- 点 × 关闭并同步清掉当前应用的选区高亮；Esc 关闭并停止朗读；
- 托盘右键菜单里可以单独勾选每个应用是否生效。
"""
import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEvent, QMimeData, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QFrame,
    QGraphicsDropShadowEffect, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

import edge_tts
import miniaudio
import requests
import uiautomation as auto
from PIL import Image, ImageDraw
from pynput import keyboard, mouse
import pystray

from tencent_tts import (
    DEFAULT_VOICE_TYPE, VOICE_OPTIONS, safe_error, stream_tencent_tts,
    synthesize_tencent_bytes, voice_label,
)

# ---------------- 基础设置 ----------------
APP_NAME = "ChatGPT划词朗读"
EDGE_VOICE = "en-GB-HollieNeural"
BG = "#2B2B2E"
BORDER = "#46464B"
TEXT = "#F3F3F5"
MUTED = "#A9A9B1"
GREEN = "#7FE3A1"
AMBER = "#F4C56A"
RED = "#F58B8B"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32
# 高 DPI 由 Qt 自动处理（QApplication 创建时启用 per-monitor v2）

LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ChatGPTReadAloud")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "helper.log")
SETTINGS_PATH = os.path.join(LOG_DIR, "settings.json")
logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("chatgpt-read-aloud")

# Windows 常量
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SPI_GETWORKAREA = 0x0030


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _t():
    return time.perf_counter()


def log_t(msg, t0=None):
    if t0 is None:
        log.info(msg)
    else:
        log.info("%s (+%dms)", msg, round((_t() - t0) * 1000))


def window_pid(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_process_name(hwnd):
    pid = window_pid(hwnd)
    if not pid:
        return ""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


# 可单独开关的目标应用：key、托盘菜单显示名、对应进程名
TARGET_APPS = (
    ("chatgpt", "ChatGPT", ("chatgpt.exe",)),
    ("obsidian", "Obsidian", ("obsidian.exe",)),
    ("doubao", "豆包", ("doubao.exe",)),
    ("edge", "浏览器（Edge）", ("msedge.exe",)),
)
PROCESS_TARGET = {proc: key for key, _, procs in TARGET_APPS for proc in procs}
TARGET_PROCESSES = tuple(PROCESS_TARGET)
UIA_PROCESSES = ("chatgpt.exe", "doubao.exe")

# 勾选状态（True=启用）；启动时从 settings.json 读取，托盘菜单点击后写回
_enabled_targets = {key: True for key, _, _ in TARGET_APPS}

# 语音服务设置：默认腾讯云精品音色；没有填写腾讯云密钥时自动退回 Edge 免费语音
_tts_config = {
    "provider": "tencent",
    "secret_id": "",
    "secret_key": "",
    "app_id": "",
    "voice_type": DEFAULT_VOICE_TYPE,
    "speed": 0.0,
    "volume": 0.0,
    "fallback_edge": True,
}


def tencent_configured(cfg=None):
    cfg = cfg or _tts_config
    return bool(
        str(cfg.get("provider") or "") == "tencent"
        and str(cfg.get("secret_id") or "").strip()
        and str(cfg.get("secret_key") or "").strip()
        and str(cfg.get("app_id") or "").strip().isdigit()
    )


def tts_config_snapshot():
    cfg = dict(_tts_config)
    if cfg.get("provider") != "edge" and not tencent_configured(cfg):
        cfg["provider"] = "edge"
    return cfg


def validate_tts_config(cfg):
    if cfg.get("provider") == "tencent":
        if not str(cfg.get("secret_id") or "").strip() or not str(cfg.get("secret_key") or "").strip():
            return "请填写腾讯云 SecretId 和 SecretKey。"
        if not str(cfg.get("app_id") or "").strip().isdigit():
            return "AppId 应为腾讯云控制台「API 密钥管理」页面显示的纯数字账号 AppID。"
    return ""


def _normalize_tts_config(raw):
    cfg = dict(_tts_config)
    if not isinstance(raw, dict):
        return cfg
    provider = str(raw.get("provider") or cfg["provider"]).strip().lower()
    cfg["provider"] = provider if provider in ("tencent", "edge") else "tencent"
    cfg["secret_id"] = str(raw.get("secret_id") or "").strip()
    cfg["secret_key"] = str(raw.get("secret_key") or "").strip()
    cfg["app_id"] = str(raw.get("app_id") or "").strip()
    try:
        cfg["voice_type"] = int(raw.get("voice_type") or DEFAULT_VOICE_TYPE)
    except (TypeError, ValueError):
        cfg["voice_type"] = DEFAULT_VOICE_TYPE
    try:
        cfg["speed"] = max(-2.0, min(6.0, float(raw.get("speed") or 0.0)))
    except (TypeError, ValueError):
        cfg["speed"] = 0.0
    try:
        cfg["volume"] = max(-10.0, min(10.0, float(raw.get("volume") or 0.0)))
    except (TypeError, ValueError):
        cfg["volume"] = 0.0
    cfg["fallback_edge"] = bool(raw.get("fallback_edge", True))
    return cfg


def load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        log.info("load settings failed: %r", e)
        return
    if not isinstance(data, dict):
        return
    targets = data.get("targets")
    if isinstance(targets, dict):
        for key, _, _ in TARGET_APPS:
            if key in targets:
                _enabled_targets[key] = bool(targets[key])
    tts = data.get("tts")
    if isinstance(tts, dict):
        _tts_config.update(_normalize_tts_config(tts))
    log.info(
        "settings loaded: targets=%s tts_provider=%s voice=%s tencent_ready=%s fallback_edge=%s",
        _enabled_targets, _tts_config.get("provider"), _tts_config.get("voice_type"),
        tencent_configured(), _tts_config.get("fallback_edge"),
    )


def save_settings():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        data = {"targets": _enabled_targets, "tts": _tts_config}
        tmp_path = SETTINGS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SETTINGS_PATH)
    except Exception as e:
        log.info("save settings failed: %r", e)


def is_target_enabled(proc):
    key = PROCESS_TARGET.get(proc)
    return bool(key and _enabled_targets.get(key, True))


def foreground_process_name():
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    return window_process_name(hwnd)


def is_chatgpt_foreground():
    return foreground_process_name() == "chatgpt.exe"


def is_target_foreground():
    return is_target_enabled(foreground_process_name())


def get_work_area():
    r = RECT()
    user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0)
    return r.left, r.top, r.right, r.bottom


def set_noactivate(hwnd):
    try:
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
    except Exception:
        pass


# ---------------- 选区读取（UI Automation） ----------------
_ui_ready = False
_ui_lock = threading.Lock()


def init_uia():
    global _ui_ready
    if not _ui_ready:
        try:
            auto.SetGlobalSearchTimeout(0.45)
        except Exception:
            pass
        _ui_ready = True


def _find_document_control(root, max_depth=12):
    """DFS 查找 DocumentControl；豆包主窗口的文档控件在 UIA 第 9 层左右，searchDepth=8 会漏掉。"""
    try:
        stack = [(root, 0)]
        while stack:
            c, d = stack.pop()
            if c is None:
                continue
            if d > 0 and c.ControlTypeName == "DocumentControl":
                return c
            if d < max_depth:
                try:
                    children = c.GetChildren()
                except Exception:
                    children = []
                for child in reversed(children):
                    stack.append((child, d + 1))
    except Exception:
        pass
    return None


def query_uia_selection(hwnd=None):
    """返回 (supported, (text, rect) | None)。

    supported=False 表示该窗口的文档控件不支持 UIA TextPattern（例如豆包的小对话窗口），
    调用方可以改用剪贴板方式读取选区；supported=True 但没有选区时第二项为 None。
    """
    init_uia()
    if hwnd is None:
        hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False, None
    proc = window_process_name(hwnd)
    if proc not in UIA_PROCESSES:
        return False, None
    try:
        with _ui_lock:
            root = auto.ControlFromHandle(hwnd)
            if not root:
                return False, None
            if proc == "doubao.exe":
                doc = _find_document_control(root, max_depth=12)
            else:
                doc = root.DocumentControl(searchDepth=8)
                if not doc:
                    doc = _find_document_control(root, max_depth=12)
            if not doc:
                return False, None
            try:
                tp = doc.GetTextPattern()
            except Exception:
                tp = None
            if not tp:
                return False, None
            sels = tp.GetSelection()
            if not sels:
                return True, None
            texts = []
            left = top = 10 ** 9
            right = bottom = -(10 ** 9)
            got_rect = False
            for s in sels:
                t = s.GetText(-1)
                if t:
                    texts.append(t)
                for r in (s.GetBoundingRectangles() or []):
                    if r.right > r.left and r.bottom > r.top:
                        left = min(left, r.left)
                        top = min(top, r.top)
                        right = max(right, r.right)
                        bottom = max(bottom, r.bottom)
                        got_rect = True
            text = "\n".join(texts).strip()
            # ChatGPT 的列表项选区有时会把下一项的序号（如 "\n3."）带进来，去掉
            if proc == "chatgpt.exe" and "\n" in text:
                text = re.sub(r"(?:\s*\n\s*\d{1,3}[\.、\)）]?)+\s*$", "", text).strip()
            if proc == "doubao.exe" and text:
                text = clean_markdown_text(text)
            if not text:
                return True, None
            if got_rect:
                rect = (int(left), int(top), int(right), int(bottom))
            else:
                pt = wt.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                rect = (pt.x, pt.y, pt.x + 1, pt.y + 22)
            return True, (text, rect)
    except Exception as e:
        log.info("selection query failed: %r", e)
        return False, None


def edge_document_rect(hwnd):
    """返回 Edge 网页内容区（不包含标签栏、地址栏等浏览器界面）的屏幕矩形；拿不到返回 None。"""
    init_uia()
    try:
        with _ui_lock:
            root = auto.ControlFromHandle(hwnd)
            if not root:
                return None
            doc = root.DocumentControl(searchDepth=8)
            if not doc:
                doc = _find_document_control(root, max_depth=12)
            if not doc:
                return None
            r = doc.BoundingRectangle
            if r and r.right - r.left > 80 and r.bottom - r.top > 80:
                return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception as e:
        log.info("edge document rect failed: %r", e)
    return None


def point_in_rect(x, y, rect):
    return bool(rect and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3])


# 鼠标指针样式（用来在 Edge 页面里挑一块不会点到链接/按钮的空白处）
_IDC_ARROW = 32512
_IDC_IBEAM = 32513
_IDC_HAND = 32649


class _CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hCursor", wt.HANDLE), ("ptScreenPos", wt.POINT)]


user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wt.HANDLE
user32.GetCursorInfo.argtypes = [ctypes.c_void_p]
user32.GetCursorInfo.restype = wt.BOOL
_CURSOR_HANDLES = {}
for _name, _cid in (("arrow", _IDC_ARROW), ("ibeam", _IDC_IBEAM), ("hand", _IDC_HAND)):
    try:
        _CURSOR_HANDLES[_name] = user32.LoadCursorW(None, ctypes.c_void_p(_cid))
    except Exception:
        pass


def cursor_kind():
    """返回当前鼠标指针样式：arrow / ibeam / hand / other。"""
    try:
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        if not user32.GetCursorInfo(ctypes.byref(ci)):
            return "other"
        for name, h in _CURSOR_HANDLES.items():
            if h and ci.hCursor == h:
                return name
    except Exception:
        pass
    return "other"


# ---------------- Obsidian / Edge 选区读取（Ctrl+C + 剪贴板） ----------------
# Obsidian 的编辑区是 WebView，UIA TextPattern 返回 None，所以改用一次 Ctrl+C 读取
# 当前选区；读完立刻把用户原来的剪贴板内容完整恢复。只有鼠标拖拽或双击/三击
# 这类“选区手势”才会走这里，单击不会触发（Obsidian 空选区按 Ctrl+C 会复制整行）。
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.EmptyClipboard.restype = wt.BOOL
user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
user32.MapVirtualKeyW.restype = wt.UINT
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL


def _clipboard_get_text():
    if not user32.OpenClipboard(None):
        return None
    try:
        h = user32.GetClipboardData(_CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def _send_ctrl_c():
    VK_CONTROL, VK_C, KEYUP = 0x11, 0x43, 0x0002
    sc_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
    sc_c = user32.MapVirtualKeyW(VK_C, 0)
    user32.keybd_event(VK_CONTROL, sc_ctrl, 0, 0)
    time.sleep(0.012)
    user32.keybd_event(VK_C, sc_c, 0, 0)
    time.sleep(0.012)
    user32.keybd_event(VK_C, sc_c, KEYUP, 0)
    time.sleep(0.012)
    user32.keybd_event(VK_CONTROL, sc_ctrl, KEYUP, 0)


def _clone_mime(md):
    out = QMimeData()
    if md is None:
        return out
    for fmt in md.formats():
        try:
            out.setData(fmt, md.data(fmt))
        except Exception:
            pass
    return out


def read_selection_via_clipboard(hwnd):
    """用 Ctrl+C 读取 Obsidian / 豆包小窗口 / Edge 网页当前选区并瞬间恢复原剪贴板，返回原始文本。"""
    try:
        if window_process_name(hwnd) not in ("obsidian.exe", "doubao.exe", "msedge.exe"):
            return ""
    except Exception:
        return ""
    cb = QGuiApplication.clipboard()
    saved = _clone_mime(cb.mimeData())
    seq0 = user32.GetClipboardSequenceNumber()
    new_text = None
    try:
        _send_ctrl_c()
        deadline = _t() + 0.32
        while _t() < deadline:
            if user32.GetClipboardSequenceNumber() != seq0:
                t = _clipboard_get_text()
                if t:
                    new_text = t
                    break
            time.sleep(0.008)
    except Exception as e:
        log.info("obsidian copy failed: %r", e)
    finally:
        try:
            cb.setMimeData(saved)
        except Exception as e:
            log.info("clipboard restore failed: %r", e)
    if not new_text:
        return ""
    return new_text.strip()


def clean_markdown_text(text):
    """去掉 Obsidian/豆包小窗口复制选区时带出的 Markdown 标记（==高亮==、**加粗**、链接等）。"""
    text = text.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"%%.*?%%", "", text, flags=re.S)
    text = re.sub(r"==(.+?)==", r"\1", text, flags=re.S)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"__(.+?)__", r"\1", text, flags=re.S)
    text = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|>\s*|[-*+]\s+)", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clean_web_text(text):
    """网页里复制出来的文字只做轻量清理（不按 Markdown 规则删字符）。"""
    text = (text or "").replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _get_window_text(hwnd):
    try:
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 2)
        user32.GetWindowTextW(hwnd, buf, n + 2)
        return buf.value
    except Exception:
        return ""


def obsidian_is_reading_mode(hwnd):
    """从 Obsidian 的 workspace.json 判断当前笔记是否处于阅读模式（preview）。"""
    try:
        cfg_path = os.path.join(os.environ.get("APPDATA", ""), "obsidian", "obsidian.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        vault = None
        for v in (cfg.get("vaults") or {}).values():
            if v.get("open") and v.get("path"):
                vault = v["path"]
                break
        if not vault:
            return False
        ws_path = os.path.join(vault, ".obsidian", "workspace.json")
        with open(ws_path, "r", encoding="utf-8") as f:
            ws = json.load(f)
        leaves = []

        def walk(node):
            if not isinstance(node, dict):
                return
            if node.get("type") == "leaf":
                st = node.get("state") or {}
                if st.get("type") == "markdown":
                    leaves.append(node)
                return
            for ch in node.get("children") or []:
                walk(ch)

        walk(ws.get("main"))
        if not leaves:
            return False
        win_title = _get_window_text(hwnd)
        chosen = None
        for leaf in leaves:
            st = leaf.get("state") or {}
            title = leaf.get("title") or st.get("title") or ""
            if title and title in win_title:
                chosen = leaf
                break
        if chosen is None:
            if len(leaves) != 1:
                return False
            chosen = leaves[0]
        st = chosen.get("state") or {}
        inner = st.get("state") or {}
        return inner.get("mode") == "preview"
    except Exception as e:
        log.info("obsidian mode check failed: %r", e)
        return False


# ---------------- 翻译 ----------------
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0",
})
_HTTP = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
_SESSION.mount("https://", _HTTP)


def detect_lang(text):
    cjk = len(_CJK_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    return "zh" if cjk and cjk >= latin * 0.35 else "en"


def _translate_edge(text, target):
    code = "zh-Hans" if target == "zh" else "en"
    r = _SESSION.post(
        f"https://edge.microsoft.com/translate/translatetext?from=&to={code}",
        headers={"Content-Type": "application/json; charset=UTF-8"},
        data=json.dumps([text], ensure_ascii=False).encode("utf-8"),
        timeout=(3.0, 10.0),
    )
    r.raise_for_status()
    arr = r.json()
    parts = []
    for item in arr:
        trs = item.get("translations") or []
        for tr in trs:
            t = (tr.get("text") or "").strip()
            if t:
                parts.append(t)
                break
    if not parts:
        raise RuntimeError("empty edge translation")
    return (" " if target == "en" else "").join(parts).strip()


def _translate_google(text, target):
    tl = "zh-CN" if target == "zh" else "en"
    r = _SESSION.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "auto", "tl": tl, "dt": "t", "q": text},
        timeout=(3.0, 8.0),
    )
    r.raise_for_status()
    data = r.json()
    out = "".join(seg[0] for seg in (data[0] or []) if seg and seg[0])
    if not out.strip():
        raise RuntimeError("empty google translation")
    return out.strip()


def translate_text(text, target):
    """target: 'zh' | 'en'"""
    text = text.strip()
    errors = []
    for name, fn in (("edge", _translate_edge), ("google", _translate_google)):
        try:
            t0 = _t()
            out = fn(text, target)
            log_t(f"translation [{name}] {target} len={len(out)}", t0)
            return out
        except Exception as e:
            errors.append(f"{name}:{type(e).__name__}:{e}")
            log.info("translation %s failed: %r", name, e)
    try:
        pair = "en|zh-CN" if target == "zh" else "zh-CN|en"
        r = _SESSION.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text[:490], "langpair": pair},
            timeout=(3.0, 12.0),
        )
        r.raise_for_status()
        out = (r.json().get("responseData") or {}).get("translatedText") or ""
        if out.strip():
            log_t("translation [mymemory]", None)
            return out.strip()
    except Exception as e:
        errors.append(f"mymemory:{e}")
    raise RuntimeError("; ".join(errors) or "translation failed")


# ---------------- 单词词典释义 ----------------
_LOOKUP_POS_ZH = {
    "n": "名词", "v": "动词", "vt": "及物动词", "vi": "不及物动词",
    "adj": "形容词", "adv": "副词", "prep": "介词", "conj": "连词",
    "pron": "代词", "int": "感叹词", "interj": "感叹词", "num": "数词",
    "art": "冠词", "aux": "助动词", "modal": "情态动词", "abbr": "缩写",
    "phr": "短语", "pl": "复数", "det": "限定词",
}
_LOOKUP_CN_POS = {
    "名词": "n.", "动词": "v.", "形容词": "adj.", "副词": "adv.",
    "介词": "prep.", "连词": "conj.", "代词": "pron.", "数词": "num.",
    "量词": "quant.", "感叹词": "int.", "拟声词": "onom.", "助词": "part.",
    "成语": "idiom", "短语": "phr.",
}


def word_lookup_query(text, lang):
    """如果是单个英文单词或单个中文词语，返回规范化的词典查询词；否则返回 None。"""
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = t.strip(" \t\r\n.,!?;:\"'“”‘’()[]{}<>《》")
    if not t or len(t) > 40:
        return None
    if lang == "en":
        if re.fullmatch(r"[A-Za-z][A-Za-z'’\-]*", t):
            return t.lower()
    else:
        if re.fullmatch(r"[\u3400-\u9fff]{1,6}", t):
            return t
    return None


def _lookup_flatten_text(x):
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return "".join(_lookup_flatten_text(i) for i in x)
    if isinstance(x, dict):
        return x.get("#text") or ""
    return ""


def _lookup_clean_text(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


def _format_phone(raw):
    s = _lookup_clean_text(raw)
    if not s:
        return ""
    s = re.sub(r"\s*;\s*", "; ", s)
    if len(s) >= 2 and s[0] == "/" and s[-1] == "/":
        return s
    return f"/{s}/"


def _extract_en_phone(data):
    """从有道 JSON 中取英式音标（优先），没有就退回美式音标。"""
    words = (data.get("ec") or {}).get("word")
    if isinstance(words, dict):
        words = [words]
    if isinstance(words, list) and words:
        w = words[0]
        for key in ("ukphone", "usphone", "phone"):
            phone = _format_phone(w.get(key))
            if phone:
                return phone
    simple_words = (data.get("simple") or {}).get("word")
    if isinstance(simple_words, list) and simple_words:
        w = simple_words[0]
        for key in ("ukphone", "usphone", "phone"):
            phone = _format_phone(w.get(key))
            if phone:
                return phone
    return ""


def _format_en_pos(pos_raw):
    toks = re.findall(r"[A-Za-z]+\.", pos_raw or "")
    if not toks:
        return ""
    return " / ".join(toks)


def _parse_en_word_lookup(data):
    ec = data.get("ec") or {}
    words = ec.get("word")
    if isinstance(words, dict):
        words = [words]
    if not words:
        return []
    groups = []
    total = 0
    for tr in words[0].get("trs") or []:
        for item in tr.get("tr") or []:
            l = item.get("l") or {}
            s = _lookup_clean_text(
                _lookup_flatten_text(l.get("i")) or l.get("#text") or l.get("#tran") or ""
            )
            if not s or s.startswith("【名】") or s.startswith("〈名〉"):
                continue
            pos_raw = ""
            body = s
            m = re.match(
                r"^([A-Za-z]{1,6}\.(?:\s*(?:&|/)\s*[A-Za-z]{1,6}\.)*\s*)(.*)$",
                s,
                re.S,
            )
            if m and any(t[:-1].lower() in _LOOKUP_POS_ZH for t in re.findall(r"[A-Za-z]+\.", m.group(1))):
                pos_raw = m.group(1).strip()
                body = m.group(2).strip()
            body = body.strip(" ：:。.;；")
            senses = []
            for chunk in re.split(r"[；;]", body):
                for part in re.split(r"[，,]", chunk):
                    p = part.strip(" \t：:。.;；")
                    if p and p not in senses:
                        senses.append(p)
            if not senses:
                continue
            label = _format_en_pos(pos_raw)
            g = next((x for x in groups if x["pos"] == label), None)
            if g is None:
                if len(groups) >= 3:
                    continue
                g = {"pos": label, "senses": []}
                groups.append(g)
            for p in senses:
                if len(g["senses"]) >= 4 or total >= 10:
                    break
                if p not in g["senses"]:
                    g["senses"].append(p)
                    total += 1
        if total >= 10:
            break
    lines = []
    for g in groups:
        if not g["senses"]:
            continue
        joined = "；".join(g["senses"])
        lines.append(f"{g['pos']} {joined}".strip())
    return lines


def _parse_zh_word_lookup(data):
    """返回 (格式化的英文释义行, 中文词语对应的英文朗读文本)；没查到返回 ([], '')。"""
    phone = None
    simple_words = (data.get("simple") or {}).get("word")
    if isinstance(simple_words, list) and simple_words:
        phone = simple_words[0].get("phone")
    default_pos = ""
    for item in (data.get("newhh") or {}).get("dataList") or []:
        if item.get("cat"):
            default_pos = item["cat"]
            break
        for sense in item.get("sense") or []:
            if sense.get("cat"):
                default_pos = sense["cat"]
                break
        if default_pos:
            break
    words = (data.get("ce_new") or {}).get("word") or []
    if phone:
        words = sorted(words, key=lambda w: 0 if w.get("phone") == phone else 1)
    groups = []
    total = 0
    first_items = []

    def add_group(pos, senses):
        nonlocal total
        if not senses:
            return
        label = pos or default_pos or ""
        abbr = _LOOKUP_CN_POS.get(label, "")
        disp = abbr or label
        g = next((x for x in groups if x["pos"] == disp), None)
        if g is None:
            if len(groups) >= 2:
                return
            g = {"pos": disp, "senses": []}
            groups.append(g)
        for s in senses:
            if len(g["senses"]) >= 3 or total >= 5:
                break
            g["senses"].append(s)
            total += 1

    for w in words:
        for trs in w.get("trs") or []:
            pos = trs.get("pos") or default_pos
            senses = []
            for item in trs.get("tr") or []:
                l = item.get("l") or {}
                s = _lookup_clean_text(_lookup_flatten_text(l.get("i")) or l.get("#text") or "")
                if not s:
                    continue
                s = s.strip().rstrip(":：").strip()
                label = ""
                m = re.match(r"^[（(]([^）)]*)[）)]\s*(.*)$", s)
                if m:
                    label = _lookup_clean_text(m.group(1))
                    label = re.sub(r"\s*[;；]\s*", "、", label)
                    s = m.group(2).strip()
                s = s.strip(":：").strip()
                items = []
                for part in re.split(r"[;；]", s):
                    p = _lookup_clean_text(part).strip(" :：,，")
                    if not p or not re.search(r"[A-Za-z]", p):
                        continue
                    if re.search(r"[\u4e00-\u9fff]", p):
                        continue
                    if p not in items:
                        items.append(p)
                if not items:
                    continue
                if not first_items:
                    first_items.extend(items[:4])
                line = "；".join(items[:6])
                if label:
                    line = f"{label}：{line}"
                senses.append(line)
            add_group(pos, senses)
        if total >= 5:
            break
    lines = []
    for g in groups:
        if not g["senses"]:
            continue
        joined = "；".join(g["senses"])
        lines.append(f"{g['pos']} {joined}".strip())
    speech = ", ".join(first_items[:4]) if first_items else ""
    return lines, speech


def _lookup_en_phone(word):
    """查英文词/短语的音标，用于中文词语卡片显示首个英文表达的发音。"""
    try:
        r = _SESSION.get(
            "https://dict.youdao.com/jsonapi",
            params={"q": word, "lang": "en"},
            timeout=(2.5, 6.0),
        )
        r.raise_for_status()
        return _extract_en_phone(r.json())
    except Exception as e:
        log.info("en phone lookup failed for %r: %r", word, e)
        return ""


def rich_lookup(query, lang):
    """查询单个单词/中文词语的词典释义。失败返回 None，由调用方回退到普通翻译。"""
    try:
        t0 = _t()
        r = _SESSION.get(
            "https://dict.youdao.com/jsonapi",
            params={"q": query, "lang": "en" if lang == "en" else "zh_CHS"},
            timeout=(2.5, 6.0),
        )
        r.raise_for_status()
        data = r.json()
        if lang == "en":
            lines = _parse_en_word_lookup(data)
            if not lines:
                return None
            phone = _extract_en_phone(data)
            log_t("rich lookup [youdao] en", t0)
            return {"title": "中文释义", "body": "\n".join(lines), "speech": "", "phone": phone}
        lines, speech = _parse_zh_word_lookup(data)
        if not lines or not speech:
            return None
        first_en = speech.split(",")[0].strip()
        phone = _lookup_en_phone(first_en) if first_en else ""
        log_t("rich lookup [youdao] zh", t0)
        return {"title": "英文释义", "body": "\n".join(lines), "speech": speech, "phone": phone}
    except Exception as e:
        log.info("rich lookup failed: %r", e)
        return None


# ---------------- 在线神经语音（边收边播） ----------------
AUDIO_SAMPLE_RATE = 24000
AUDIO_CHANNELS = 1
# 腾讯云首包约 0.4~0.5s、整体合成速度约为实时的 1.8~3 倍；先攒 1 秒音频再开播，
# 既不会明显拖慢首音，也能把网络小抖动完全吃掉。
AUDIO_PREFILL_FRAMES = 24000  # 1000ms
AUDIO_LOW_FRAMES = 4800  # 200ms：低于这个水位就暂停设备，等重新攒够再继续
AUDIO_RESUME_FRAMES = 19200  # 800ms：欠载暂停后重新攒到 0.8 秒再恢复


class _PlaybackCancelled(Exception):
    pass


class TTSReader:
    """从同一个 TTSStream 里顺序读取音频；已到达的字节立即返回，没有就等。"""

    def __init__(self, stream):
        self.stream = stream
        self.pos = 0

    def read(self, num_bytes, cancel_event):
        stream = self.stream
        with stream.cond:
            while True:
                if cancel_event.is_set():
                    return b""
                if self.pos < len(stream.buf):
                    end = min(len(stream.buf), self.pos + num_bytes)
                    data = bytes(stream.buf[self.pos:end])
                    self.pos = end
                    return data
                if stream.done:
                    if stream.error is not None:
                        raise stream.error
                    return b""
                stream.cond.wait(0.05)


class TTSStream:
    """一次朗读请求的音频流：后台接收 MP3 字节，多个播放器可各自从头上读。

    默认走腾讯云实时语音合成（WebSocket 流式）；腾讯云失败且还没有任何音频时，
    可自动回退到 Edge 免费 TTS。每个流在创建时锁定当时的语音配置快照。
    """

    def __init__(self, text, config):
        self.text = text
        self.config = dict(config)
        self.requested_provider = self.config.get("provider") or "edge"
        self.provider_used = None
        self.stats = {}
        self.buf = bytearray()
        self.cond = threading.Condition()
        self.done = False
        self.error = None
        self.cancelled = False
        self._loop = None
        self._task = None
        self._thread = threading.Thread(target=self._run, name="tts-stream", daemon=True)
        self._thread.start()

    def open_reader(self):
        return TTSReader(self)

    def is_complete(self):
        with self.cond:
            return self.done and self.error is None and bool(self.buf)

    def is_failed(self):
        with self.cond:
            return self.done and self.error is not None

    def cancel(self):
        with self.cond:
            if self.done:
                return
            self.cancelled = True
            loop = self._loop
            task = self._task
            self.cond.notify_all()
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    def _append_audio(self, data):
        if not data:
            return
        with self.cond:
            if self.cancelled:
                return
            self.buf.extend(data)
            self.cond.notify_all()

    async def _consume(self):
        task = asyncio.current_task()
        with self.cond:
            self._task = task
            if self.cancelled:
                return
        cfg = self.config
        want_tencent = cfg.get("provider") == "tencent" and tencent_configured(cfg)
        if want_tencent:
            try:
                await self._consume_tencent(cfg)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.cancelled:
                    return
                safe = safe_error(e, cfg)
                with self.cond:
                    partial = bool(self.buf) or int(self.stats.get("frames", 0)) > 0
                log.info(
                    "tencent tts failed chars=%d partial=%s err=%s",
                    len(self.text), partial, safe,
                )
                if partial or not cfg.get("fallback_edge", True):
                    raise RuntimeError(safe) from None
                log.info("falling back to Edge TTS chars=%d", len(self.text))
        await self._consume_edge()

    async def _consume_tencent(self, cfg):
        t0 = _t()

        def on_audio(data):
            self._append_audio(data)

        stats = await stream_tencent_tts(
            self.text, cfg, on_audio, is_cancelled=lambda: self.cancelled,
        )
        self.stats = dict(stats)
        self.provider_used = "tencent"
        if self.cancelled:
            return
        if not stats.get("bytes"):
            raise RuntimeError("tencent tts returned no audio")
        log.info(
            "tencent tts done chars=%d voice=%s chunks=%s attempts=%s bytes=%s frames=%s first_audio_ms=%s total_ms=%s wall_ms=%d",
            len(self.text), cfg.get("voice_type"), stats.get("chunks"), stats.get("attempts"),
            stats.get("bytes"), stats.get("frames"), stats.get("first_audio_ms"),
            stats.get("total_ms"), round((_t() - t0) * 1000),
        )

    async def _consume_edge(self):
        self.provider_used = "edge"
        comm = edge_tts.Communicate(self.text, EDGE_VOICE, rate="+0%", volume="+0%", pitch="+0Hz")
        got_audio = False
        async for chunk in comm.stream():
            if self.cancelled:
                break
            if chunk.get("type") != "audio":
                continue
            data = chunk.get("data") or b""
            if not data:
                continue
            got_audio = True
            self._append_audio(data)
        if not got_audio and not self.cancelled:
            raise RuntimeError("no audio received")

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self.cond:
            self._loop = loop
            cancelled = self.cancelled
        error = None
        if not cancelled:
            try:
                loop.run_until_complete(self._consume())
            except asyncio.CancelledError:
                pass
            except Exception as e:
                error = e
        with self.cond:
            if error is not None and not self.cancelled:
                self.error = error
            self.done = True
            self._loop = None
            self._task = None
            self.cond.notify_all()
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        try:
            loop.close()
        except Exception:
            pass


class TTSStreamCache:
    def __init__(self, maxsize=30):
        self.maxsize = maxsize
        self.d = OrderedDict()
        self.lock = threading.Lock()

    @staticmethod
    def _config_key(cfg):
        return (
            cfg.get("provider"),
            int(cfg.get("voice_type") or DEFAULT_VOICE_TYPE) if cfg.get("provider") == "tencent" else EDGE_VOICE,
            round(float(cfg.get("speed") or 0.0), 2),
            round(float(cfg.get("volume") or 0.0), 2),
            str(cfg.get("app_id") or ""),
        )

    def get_or_create(self, text):
        cfg = tts_config_snapshot()
        key = ("tts", self._config_key(cfg), text)
        with self.lock:
            stream = self.d.get(key)
            if stream is not None:
                if not stream.is_failed():
                    self.d.move_to_end(key)
                    return stream
                self.d.pop(key, None)
            stream = TTSStream(text, cfg)
            self.d[key] = stream
            while len(self.d) > self.maxsize:
                self.d.popitem(last=False)
            return stream

    def clear(self):
        with self.lock:
            items = list(self.d.values())
            self.d.clear()
        for stream in items:
            stream.cancel()


class _LiveMp3Source(miniaudio.StreamableSource):
    """把 TTSReader 接到 miniaudio 的增量解码器上。"""

    def __init__(self, reader, cancel_event):
        self.reader = reader
        self.cancel_event = cancel_event
        self.error_in_readcallback = None

    def read(self, num_bytes):
        return self.reader.read(num_bytes, self.cancel_event)


class _PcmBuffer:
    """解码线程写入 PCM，音频回调非阻塞地取走；缓冲区见底时补静音，但只统计真正播放的音频帧。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.played_frames = 0  # 真正从缓冲区取走并交给设备的音频帧
        self.padded_frames = 0  # 欠载时补出的静音帧
        self.underruns = 0

    def write(self, data):
        with self.lock:
            self.buf.extend(data)

    def read(self, frames):
        n_bytes = frames * 2 * AUDIO_CHANNELS
        with self.lock:
            if len(self.buf) >= n_bytes:
                data = bytes(self.buf[:n_bytes])
                del self.buf[:n_bytes]
                self.played_frames += frames
                return data
            real_bytes = len(self.buf) - (len(self.buf) % (2 * AUDIO_CHANNELS))
            data = bytes(self.buf[:real_bytes])
            self.buf.clear()
            real_frames = real_bytes // (2 * AUDIO_CHANNELS)
            pad_frames = frames - real_frames
            if pad_frames > 0:
                data += b"\x00" * (pad_frames * 2 * AUDIO_CHANNELS)
                self.padded_frames += pad_frames
                self.underruns += 1
            self.played_frames += real_frames
            return data

    def remaining_bytes(self):
        with self.lock:
            return len(self.buf)

    def buffered_frames(self):
        with self.lock:
            return len(self.buf) // (2 * AUDIO_CHANNELS)


class PlaybackSession:
    def __init__(self, stream, gen, token, t0):
        self.stream = stream
        self.gen = gen
        self.token = token
        self.t0 = t0
        self.cancel_event = threading.Event()
        self.pcm = _PcmBuffer()
        self.source = _LiveMp3Source(stream.open_reader(), self.cancel_event)
        self.cbgen = None
        self.device_started = False  # 是否已经成功开始过（用于统计）
        self.device_running = False  # 当前设备是否正在走音频回调
        self.decode_done = False
        self.paused_underrun = False
        self.pause_t0 = 0.0
        self.pause_count = 0
        self.resume_count = 0
        self.stop_watch = threading.Event()

    def cancel(self):
        self.cancel_event.set()



# ---------------- 缓存 ----------------
class FutureCache:
    """按 key 缓存 Future，保留最近 N 个。"""
    def __init__(self, maxsize=40):
        self.maxsize = maxsize
        self.d = OrderedDict()
        self.lock = threading.Lock()

    def get_or_create(self, key, fn):
        with self.lock:
            fut = self.d.get(key)
            if fut is not None:
                if not fut.done():
                    self.d.move_to_end(key)
                    return fut
                if not fut.cancelled() and fut.exception() is None:
                    self.d.move_to_end(key)
                    return fut
                self.d.pop(key, None)
            from concurrent.futures import Future
            fut = Future()
            self.d[key] = fut
            while len(self.d) > self.maxsize:
                self.d.popitem(last=False)

        def run():
            try:
                res = fn()
                fut.set_result(res)
            except Exception as e:
                fut.set_exception(e)

        threading.Thread(target=run, daemon=True).start()
        return fut

    def invalidate_key(self, key):
        with self.lock:
            self.d.pop(key, None)

    def invalidate_prefix(self, prefix):
        with self.lock:
            for k in list(self.d.keys()):
                if k[0] == "trans" and k[1] == prefix:
                    self.d.pop(k, None)
                if k[0] == "tts" and prefix in k:
                    self.d.pop(k, None)

    def clear(self):
        with self.lock:
            self.d.clear()


# ---------------- 弹窗 ----------------
class ClickableLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


def _make_speaker_icon(color_hex, size=17):
    scale = 2
    pm = QPixmap(size * scale, size * scale)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(scale, scale)
    col = QColor(color_hex)
    # 喇叭主体
    path = QPainterPath()
    path.moveTo(2.2, 6.7)
    path.lineTo(5.2, 6.7)
    path.lineTo(9.2, 3.2)
    path.lineTo(9.2, 13.8)
    path.lineTo(5.2, 10.3)
    path.lineTo(2.2, 10.3)
    path.closeSubpath()
    p.setPen(Qt.NoPen)
    p.setBrush(col)
    p.drawPath(path)
    # 声波弧
    pen = QPen(col, 1.55)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawArc(QRectF(8.4, 5.2, 5.8, 6.6), -52 * 16, 104 * 16)
    p.drawArc(QRectF(9.0, 2.9, 8.6, 11.2), -50 * 16, 100 * 16)
    p.end()
    return QIcon(pm)


class SpeakerButton(QPushButton):
    """单个喇叭切换按钮：熄灭=未播放，点亮=正在播放。"""

    def __init__(self, on_click):
        super().__init__("播放朗读")
        self._on = False
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setFixedHeight(28)
        self.setMinimumWidth(104)
        self.setFocusPolicy(Qt.NoFocus)
        self.setIconSize(QSize(17, 17))
        self.setToolTip("点击开始朗读，再点一下停止")
        self.clicked.connect(on_click)
        self.set_on(False)

    def set_on(self, on):
        self._on = bool(on)
        self.setIcon(_make_speaker_icon(GREEN if self._on else "#B9B9C1", 17))
        if self._on:
            self.setStyleSheet(
                f"QPushButton {{ color: {GREEN}; background-color: #33483D; "
                f"border: 1px solid {GREEN}; border-radius: 13px; padding: 2px 10px 2px 7px; "
                f"font-family: 'Microsoft YaHei UI'; font-size: 9pt; font-weight: 600; }}"
            )
        else:
            self.setStyleSheet(
                f"QPushButton {{ color: #D2D2D8; background-color: #3A3A40; "
                f"border: 1px solid #55555C; border-radius: 13px; padding: 2px 10px 2px 7px; "
                f"font-family: 'Microsoft YaHei UI'; font-size: 9pt; }}"
                f"QPushButton:hover {{ background-color: #47474E; }}"
            )


class CopyButton(QPushButton):
    """复制当前选中原文，并收起卡片。"""

    def __init__(self, on_click):
        super().__init__("复制")
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setFixedHeight(28)
        self.setMinimumWidth(48)
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip("复制选中的原文并收起卡片")
        self.setStyleSheet(
            f"QPushButton {{ color: #D2D2D8; background-color: #3A3A40; "
            f"border: 1px solid #55555C; border-radius: 13px; padding: 2px 10px; "
            f"font-family: 'Microsoft YaHei UI'; font-size: 9pt; }}"
            f"QPushButton:hover {{ background-color: #47474E; }}"
        )
        self.clicked.connect(on_click)


class Popup(QWidget):
    def __init__(self, on_close, on_speaker, on_copy):
        super().__init__(None)
        self.on_close = on_close
        self.on_speaker = on_speaker
        self.on_copy = on_copy
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setFixedWidth(424)
        self.visible = False
        self.gen = None
        self.title = "中文翻译"
        self.body = ""
        self.phone = ""
        self.status = ""
        self.status_color = MUTED
        self.rect = None
        self._user_pos = None
        self._drag_offset = None
        self._dragging = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 18)
        outer.setSpacing(0)
        self.card = QFrame(self)
        self.card.setObjectName("card")
        self.card.setFixedWidth(396)
        self.card.setCursor(QCursor(Qt.OpenHandCursor))
        self.card.setStyleSheet(f"#card {{ background-color: {BG}; border: 1px solid {BORDER}; border-radius: 14px; }}")
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 5)
        shadow.setColor(QColor(0, 0, 0, 175))
        self.card.setGraphicsEffect(shadow)
        outer.addWidget(self.card)

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(12, 7, 12, 8)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        self.speak_btn = SpeakerButton(self._speaker_clicked)
        self.close_btn = ClickableLabel("✕")
        self.close_btn.setFont(QFont("Segoe UI", 11))
        self.close_btn.setStyleSheet(f"color: #B8B8BE; background: transparent; border: none; padding: 0 2px;")
        self.close_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setAlignment(Qt.AlignCenter)
        self.close_btn.clicked.connect(self._close_clicked)
        head.addWidget(self.speak_btn, 0, Qt.AlignVCenter)
        self.copy_btn = CopyButton(self._copy_clicked)
        head.addWidget(self.copy_btn, 0, Qt.AlignVCenter)
        self.phone_lbl = QLabel("")
        self.phone_lbl.setFont(QFont("Segoe UI", 10))
        self.phone_lbl.setStyleSheet(f"color: {MUTED}; background: transparent; border: none;")
        self.phone_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.phone_lbl.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.phone_lbl.setVisible(False)
        head.addWidget(self.phone_lbl, 0, Qt.AlignVCenter)
        head.addStretch(1)
        head.addWidget(self.close_btn, 0, Qt.AlignVCenter)
        lay.addLayout(head)

        self.body_lbl = QLabel("")
        self.body_lbl.setFont(QFont("Microsoft YaHei UI", 11))
        self.body_lbl.setStyleSheet(f"color: {TEXT}; background: transparent; border: none;")
        self.body_lbl.setWordWrap(True)
        self.body_lbl.setTextFormat(Qt.PlainText)
        self.body_lbl.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.body_lbl.setFixedWidth(372)
        lay.addWidget(self.body_lbl)

        # 按住卡片或文字区域即可拖动；喇叭按钮和 × 不参与拖动
        self._drag_widgets = (self.card, self.body_lbl, self.phone_lbl)
        for w in self._drag_widgets:
            w.installEventFilter(self)

    def _begin_drag(self, global_pt):
        self._dragging = True
        self._drag_offset = global_pt - self.frameGeometry().topLeft()
        self.card.setCursor(QCursor(Qt.ClosedHandCursor))

    def _drag_to(self, global_pt):
        if not self._dragging or self._drag_offset is None:
            return
        pos = global_pt - self._drag_offset
        x, y = self._clamp_pos(pos.x(), pos.y(), global_pt)
        self.move(x, y)
        self._user_pos = (x, y)

    def _end_drag(self, global_pt):
        if not self._dragging:
            return
        self._drag_to(global_pt)
        self._dragging = False
        self._drag_offset = None
        self.card.setCursor(QCursor(Qt.OpenHandCursor))
        if self._user_pos:
            log.info("popup dragged to (%d,%d)", self._user_pos[0], self._user_pos[1])

    def _clamp_pos(self, x, y, ref_point):
        screen = QGuiApplication.screenAt(ref_point) or QGuiApplication.primaryScreen()
        if screen is None:
            return int(x), int(y)
        geo = screen.availableGeometry()
        w, h = self.width(), self.height()
        x = max(geo.left(), min(int(x), geo.right() + 1 - w))
        y = max(geo.top(), min(int(y), geo.bottom() + 1 - h))
        return int(x), int(y)

    def eventFilter(self, obj, event):
        if obj in self._drag_widgets:
            et = event.type()
            if et == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._begin_drag(event.globalPosition().toPoint())
                return True
            if et == QEvent.MouseMove and self._dragging:
                self._drag_to(event.globalPosition().toPoint())
                return True
            if et == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton and self._dragging:
                self._end_drag(event.globalPosition().toPoint())
                return True
        return super().eventFilter(obj, event)

    def _close_clicked(self):
        self.on_close(clear_selection=True)

    def _speaker_clicked(self):
        if self.visible:
            self.on_speaker()

    def _copy_clicked(self):
        if self.visible:
            self.on_copy()

    def _apply_content(self):
        self.phone_lbl.setText(self.phone or "")
        self.phone_lbl.setVisible(bool(self.phone))
        self.body_lbl.setText(self.body)
        self.body_lbl.setMinimumHeight(0)
        self.body_lbl.setMaximumHeight(16777215)
        hfw = self.body_lbl.heightForWidth(372)
        fm_h = self.body_lbl.fontMetrics().height()
        self.body_lbl.setFixedHeight(max(int(hfw), fm_h) + 2)
        self.card.layout().activate()
        self.layout().activate()
        self.adjustSize()

    def _screen_info(self):
        ratio = 1.0
        screen = None
        try:
            if self.rect:
                cx = int((self.rect[0] + self.rect[2]) / 2)
                cy = int((self.rect[1] + self.rect[3]) / 2)
            else:
                pt = wt.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                cx, cy = pt.x, pt.y
            screen = QGuiApplication.screenAt(QPoint(int(cx / ratio), int(cy / ratio)))
        except Exception:
            screen = None
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is not None:
            ratio = float(screen.devicePixelRatio()) or 1.0
        geo = screen.availableGeometry() if screen is not None else None
        return screen, ratio, geo

    def _position(self):
        w, h = self.width(), self.height()
        if self._user_pos is not None:
            x, y = self._user_pos
            screen = QGuiApplication.screenAt(QPoint(int(x + w / 2), int(y + h / 2))) or QGuiApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                x = max(geo.left(), min(int(x), geo.right() + 1 - w))
                y = max(geo.top(), min(int(y), geo.bottom() + 1 - h))
            self._user_pos = (int(x), int(y))
            self.move(int(x), int(y))
            return
        screen, ratio, geo = self._screen_info()
        if geo is not None:
            wl, wt_, wr, wb = geo.left(), geo.top(), geo.right() + 1, geo.bottom() + 1
        else:
            wl, wt_, wr, wb = 0, 0, 1920, 1080
        if self.rect:
            left, top, right, bottom = [int(v / ratio) for v in self.rect]
            x = left - 14  # 弹窗左侧含阴影留白，让卡片左缘对齐选区
            y = bottom + 8 - 12
        else:
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            x = int(pt.x / ratio) + 8
            y = int(pt.y / ratio) + 14
        if y + h > wb - 6:
            y = (top - h - 4) if self.rect else (wb - h - 6)
        if y < wt_ + 6:
            y = wt_ + 6
        x = max(wl + 6, min(x, wr - w - 6))
        y = max(wt_ + 6, min(y, wb - h - 6))
        self.move(int(x), int(y))

    def _ensure_noactivate(self):
        try:
            set_noactivate(int(self.winId()))
        except Exception as e:
            log.info("noactivate failed: %r", e)

    def show_update(self, gen, title, body, status, rect, status_color=MUTED, speaker_on=False, phone=""):
        self.gen = gen
        self.title = title
        self.body = body
        self.phone = phone or ""
        self.status = status
        self.status_color = status_color
        self._user_pos = None
        self._dragging = False
        self._drag_offset = None
        self.card.setCursor(QCursor(Qt.OpenHandCursor))
        if rect is not None:
            self.rect = rect
        self.speak_btn.set_on(bool(speaker_on))
        self._apply_content()
        self._position()
        self.visible = True
        self.show()
        self._ensure_noactivate()
        self.raise_()

    def update_text(self, gen, body, title=None, rect=None, phone=None):
        if gen != self.gen or not self.visible:
            return
        if title is not None:
            self.title = title
        if rect is not None:
            self.rect = rect
        if phone is not None:
            self.phone = phone
        self.body = body
        self._apply_content()
        self._position()

    def update_status(self, gen, status, color=None):
        if gen != self.gen or not self.visible:
            return
        self.status = status
        self.status_color = color or self.status_color

    def set_speaker(self, gen, on):
        if gen != self.gen or not self.visible:
            return
        self.speak_btn.set_on(bool(on))

    def hide_popup(self):
        self.visible = False
        self.gen = None
        self._dragging = False
        self._drag_offset = None
        self._user_pos = None
        self.card.setCursor(QCursor(Qt.OpenHandCursor))
        self.speak_btn.set_on(False)
        self.hide()

    def screen_rect(self):
        if not self.visible:
            return None
        try:
            _, ratio, _ = self._screen_info()
            g = self.frameGeometry()
            return (
                int(g.x() * ratio), int(g.y() * ratio),
                int((g.x() + g.width()) * ratio), int((g.y() + g.height()) * ratio),
            )
        except Exception:
            return None


# ---------------- 语音设置弹窗 ----------------
class SettingsDialog(QDialog):
    test_done = Signal(bool, str)

    def __init__(self):
        super().__init__(None)
        self.setWindowTitle("语音服务设置")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setMinimumWidth(560)
        self._testing = False
        self.setStyleSheet(
            f"QDialog {{ background-color: {BG}; color: {TEXT}; }}"
            f"QLabel {{ color: {TEXT}; font-family: 'Microsoft YaHei UI'; font-size: 9.5pt; }}"
            f"QLabel#hint {{ color: {MUTED}; font-size: 9pt; }}"
            f"QLineEdit, QComboBox, QDoubleSpinBox {{ background-color: #3A3A40; color: {TEXT}; "
            f"border: 1px solid #55555C; border-radius: 6px; padding: 5px 8px; "
            f"font-family: 'Microsoft YaHei UI'; font-size: 9.5pt; }}"
            f"QLineEdit:disabled, QComboBox:disabled, QDoubleSpinBox:disabled {{ color: #77777E; background-color: #323237; }}"
            f"QComboBox QAbstractItemView {{ background-color: #3A3A40; color: {TEXT}; "
            f"selection-background-color: #4A5A8A; border: 1px solid #55555C; }}"
            f"QCheckBox {{ color: {TEXT}; font-family: 'Microsoft YaHei UI'; font-size: 9.5pt; }}"
            f"QPushButton {{ color: #E8E8EC; background-color: #3A3A40; border: 1px solid #55555C; "
            f"border-radius: 7px; padding: 6px 16px; font-family: 'Microsoft YaHei UI'; font-size: 9.5pt; }}"
            f"QPushButton:hover {{ background-color: #47474E; }}"
            f"QPushButton:disabled {{ color: #77777E; }}"
            f"QPushButton#primary {{ color: #0E1F16; background-color: {GREEN}; border: 1px solid {GREEN}; font-weight: 600; }}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)

        hint = QLabel(
            "朗读默认使用腾讯云「通用语音合成 · 精品音色」，消耗已领取的 800 万字符免费资源包。\n"
            "密钥只保存在本机 %LOCALAPPDATA%\\ChatGPTReadAloud\\settings.json，不会上传到其他地方。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        self.provider_combo = QComboBox()
        self.provider_combo.addItem("腾讯云语音合成（推荐，使用已领免费资源包）", "tencent")
        self.provider_combo.addItem("微软 Edge 免费语音（备用）", "edge")
        form.addRow("语音服务", self.provider_combo)

        self.secret_id_edit = QLineEdit()
        self.secret_id_edit.setPlaceholderText("腾讯云 API 密钥 SecretId（AKID 开头）")
        form.addRow("SecretId", self.secret_id_edit)

        self.secret_key_edit = QLineEdit()
        self.secret_key_edit.setEchoMode(QLineEdit.Password)
        self.secret_key_edit.setPlaceholderText("腾讯云 API 密钥 SecretKey")
        form.addRow("SecretKey", self.secret_key_edit)

        self.app_id_edit = QLineEdit()
        self.app_id_edit.setPlaceholderText("纯数字账号 AppID，可在 API 密钥管理页看到")
        form.addRow("AppId", self.app_id_edit)

        self.voice_combo = QComboBox()
        for vid, label in VOICE_OPTIONS:
            self.voice_combo.addItem(label + "（消耗精品免费包）", int(vid))
        form.addRow("朗读音色", self.voice_combo)

        self.speed_spin = QDoubleSpinBox()
        self.speed_spin.setRange(-2.0, 6.0)
        self.speed_spin.setSingleStep(0.1)
        self.speed_spin.setDecimals(2)
        self.speed_spin.setToolTip("0 为正常语速；正数加快，负数放慢")
        form.addRow("语速（0 正常）", self.speed_spin)

        self.volume_spin = QDoubleSpinBox()
        self.volume_spin.setRange(-10.0, 10.0)
        self.volume_spin.setSingleStep(0.5)
        self.volume_spin.setDecimals(1)
        self.volume_spin.setToolTip("0 为正常音量；正数变大，负数变小")
        form.addRow("音量（0 正常）", self.volume_spin)

        self.fallback_check = QCheckBox("腾讯云失败时自动回退到 Edge 免费语音，尽量不中断朗读")
        form.addRow("", self.fallback_check)
        lay.addLayout(form)

        self.status_label = QLabel("")
        self.status_label.setObjectName("hint")
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumHeight(34)
        lay.addWidget(self.status_label)

        row = QHBoxLayout()
        self.test_btn = QPushButton("测试并试听")
        self.test_btn.clicked.connect(self._on_test)
        row.addWidget(self.test_btn)
        row.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("保存")
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self._on_save)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.save_btn)
        lay.addLayout(row)

        self.provider_combo.currentIndexChanged.connect(self._sync_enabled)
        self.test_done.connect(self._on_test_done)

    def load_values(self, cfg):
        idx = self.provider_combo.findData(cfg.get("provider") or "tencent")
        self.provider_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.secret_id_edit.setText(str(cfg.get("secret_id") or ""))
        self.secret_key_edit.setText(str(cfg.get("secret_key") or ""))
        self.app_id_edit.setText(str(cfg.get("app_id") or ""))
        try:
            vt = int(cfg.get("voice_type") or DEFAULT_VOICE_TYPE)
        except (TypeError, ValueError):
            vt = DEFAULT_VOICE_TYPE
        vi = self.voice_combo.findData(vt)
        if vi < 0:
            self.voice_combo.addItem(voice_label(vt), vt)
            vi = self.voice_combo.findData(vt)
        self.voice_combo.setCurrentIndex(vi)
        self.speed_spin.setValue(float(cfg.get("speed") or 0.0))
        self.volume_spin.setValue(float(cfg.get("volume") or 0.0))
        self.fallback_check.setChecked(bool(cfg.get("fallback_edge", True)))
        self._sync_enabled()
        self.status_label.setText("")

    def _sync_enabled(self):
        tencent = self.provider_combo.currentData() == "tencent"
        for w in (self.secret_id_edit, self.secret_key_edit, self.app_id_edit,
                  self.voice_combo, self.speed_spin, self.volume_spin, self.fallback_check):
            w.setEnabled(tencent)

    def values(self):
        return {
            "provider": self.provider_combo.currentData() or "tencent",
            "secret_id": self.secret_id_edit.text().strip(),
            "secret_key": self.secret_key_edit.text().strip(),
            "app_id": self.app_id_edit.text().strip(),
            "voice_type": int(self.voice_combo.currentData() or DEFAULT_VOICE_TYPE),
            "speed": round(float(self.speed_spin.value()), 2),
            "volume": round(float(self.volume_spin.value()), 1),
            "fallback_edge": bool(self.fallback_check.isChecked()),
        }

    def _set_status(self, text, color=MUTED):
        self.status_label.setStyleSheet(
            f"color: {color}; font-family: 'Microsoft YaHei UI'; font-size: 9pt; background: transparent;"
        )
        self.status_label.setText(text)

    def _on_save(self):
        vals = self.values()
        err = validate_tts_config(vals)
        if err:
            self._set_status(err, RED)
            return
        self.accept()

    def _on_test(self):
        if self._testing:
            return
        vals = self.values()
        err = validate_tts_config(vals)
        if err:
            self._set_status(err, RED)
            return
        self._testing = True
        self.test_btn.setEnabled(False)
        self._set_status("正在合成试听语音…", AMBER)
        threading.Thread(target=self._test_worker, args=(vals,), daemon=True).start()

    @staticmethod
    def _edge_sample(text):
        async def collect():
            buf = bytearray()
            comm = edge_tts.Communicate(text, EDGE_VOICE, rate="+0%", volume="+0%", pitch="+0Hz")
            async for chunk in comm.stream():
                if chunk.get("type") == "audio" and chunk.get("data"):
                    buf.extend(chunk["data"])
            return bytes(buf)
        return asyncio.run(collect())

    @staticmethod
    def _play_mp3_bytes(audio):
        decoded = miniaudio.decode(
            audio,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=AUDIO_CHANNELS,
            sample_rate=AUDIO_SAMPLE_RATE,
        )
        samples = decoded.samples
        raw = samples.tobytes() if hasattr(samples, "tobytes") else bytes(samples)
        if not raw:
            raise RuntimeError("没有解码出音频")
        dev = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=AUDIO_CHANNELS,
            sample_rate=AUDIO_SAMPLE_RATE,
            buffersize_msec=80,
        )

        def gen():
            n = yield b""
            pos = 0
            while pos < len(raw):
                end = min(len(raw), pos + n * 2 * AUDIO_CHANNELS)
                chunk = raw[pos:end]
                if len(chunk) < n * 2 * AUDIO_CHANNELS:
                    chunk += b"\x00" * (n * 2 * AUDIO_CHANNELS - len(chunk))
                pos = end
                n = yield chunk
            while True:
                n = yield b"\x00" * (n * 2 * AUDIO_CHANNELS)

        cbgen = gen()
        next(cbgen)
        try:
            dev.start(cbgen)
            time.sleep(len(raw) / (2 * AUDIO_CHANNELS * AUDIO_SAMPLE_RATE) + 0.25)
        finally:
            try:
                dev.stop()
            except Exception:
                pass
            try:
                cbgen.close()
            except Exception:
                pass
            try:
                dev.close()
            except Exception:
                pass

    def _test_worker(self, vals):
        try:
            sample = "A sleek rescue craft waited offshore, ready to launch at first light."
            if vals.get("provider") == "tencent":
                audio = synthesize_tencent_bytes(sample, vals, timeout=15.0)
                label = "腾讯云 · " + voice_label(vals.get("voice_type"))
            else:
                audio = self._edge_sample(sample)
                label = "Edge 免费语音"
            if not audio:
                raise RuntimeError("没有收到音频")
            self._play_mp3_bytes(audio)
            self.test_done.emit(True, "试听成功：" + label)
        except Exception as e:
            self.test_done.emit(False, "试听失败：" + safe_error(e, vals)[:180])

    def _on_test_done(self, ok, msg):
        self._testing = False
        self.test_btn.setEnabled(True)
        self._set_status(msg, GREEN if ok else RED)


# ---------------- 主程序 ----------------
class App:
    def __init__(self, qt_app):
        self.app = qt_app
        self.paused = False
        self.gen = 0
        self.play_token = 0
        self.prefetch_token = 0
        self.speaker_on = False
        self.play_dispatched = False
        self.clear_cache_after_play = False
        self._suppress_click_until = 0.0
        self.trans_failed = False
        self.tts_text = None
        self.tts_stream = None
        self.dragging = False
        self.drag_serial = 0
        self.drag_last_text = None
        self.ignore_drag = False
        self._down_pos = None
        self._up_pos = None
        self._last_down_time = 0.0
        self._last_down_pos = None
        self._click_count = 0
        self._drag_hwnd = 0
        self.uia_supported_hwnds = set()
        self.last_text = None
        self.last_rect = None
        self.last_lang = None
        self.collector_note = ""

        self.evq = queue.Queue()
        self.uiq = queue.Queue()
        self.trans_cache = FutureCache(40)
        self.rich_cache = FutureCache(40)
        self.tts_cache = TTSStreamCache(30)
        self.settings_dialog = None
        self._pending_prefetch_text = None
        self.prefetch_timer = QTimer()
        self.prefetch_timer.setSingleShot(True)
        self.prefetch_timer.setInterval(350)
        self.prefetch_timer.timeout.connect(self._fire_prefetch)

        self.popup = Popup(on_close=self.on_close, on_speaker=self.on_speaker, on_copy=self.on_copy)

        self.audio_lock = threading.Lock()
        self.playback = None
        self.audio_device = None
        self.audio_error = None
        try:
            self.audio_device = miniaudio.PlaybackDevice(
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=AUDIO_CHANNELS,
                sample_rate=AUDIO_SAMPLE_RATE,
                buffersize_msec=80,
            )
            log.info("audio device ready backend=%s", self.audio_device.backend)
        except Exception as e:
            self.audio_error = e
            log.info("audio device init failed: %r", e)

        # 监听鼠标 / Esc
        self.mouse_listener = mouse.Listener(on_click=self._on_mouse_click)
        self.mouse_listener.start()
        self.key_listener = keyboard.Listener(on_press=self._on_key_press)
        self.key_listener.start()

        # 托盘
        self.tray = None
        self._start_tray()

        self.poll_timer = QTimer()
        self.poll_timer.setInterval(15)
        self.poll_timer.timeout.connect(self._tick)
        self.poll_timer.start()
        log.info("helper started, pid=%s targets=%s", os.getpid(), _enabled_targets)

    # ---- 托盘 ----
    def _tray_image(self):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((3, 3, 61, 61), radius=15, fill=(72, 82, 196, 255))
        # 喇叭
        d.polygon([(17, 27), (25, 27), (34, 18), (34, 46), (25, 37), (17, 37)], fill=(255, 255, 255, 255))
        # 声波弧
        for r in (10, 17):
            d.arc((40 - r, 32 - r, 40 + r, 32 + r), start=-50, end=50, fill=(255, 255, 255, 255), width=3)
        return img

    def _tray_tooltip(self):
        names = [label for key, label, _ in TARGET_APPS if _enabled_targets.get(key, True)]
        if names:
            return "划词朗读（已启用：" + " / ".join(names) + "）"
        return "划词朗读（未启用任何应用）"

    def _start_tray(self):
        def on_toggle_pause(icon, item):
            self.evq.put(("toggle_pause",))

        def on_quit(icon, item):
            self.evq.put(("quit",))

        def make_target_toggle(key):
            def on_toggle_target(icon, item):
                self.evq.put(("toggle_target", key))
            return on_toggle_target

        items = [
            pystray.MenuItem(lambda item: "恢复划词朗读" if self.paused else "暂停划词朗读", on_toggle_pause),
            pystray.MenuItem("语音设置…", lambda icon, item: self.evq.put(("open_settings",))),
            pystray.Menu.SEPARATOR,
        ]
        for key, label, _ in TARGET_APPS:
            items.append(pystray.MenuItem(
                label,
                make_target_toggle(key),
                checked=(lambda item, k=key: bool(_enabled_targets.get(k, True))),
            ))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("退出", on_quit))
        menu = pystray.Menu(*items)
        self.tray = pystray.Icon(APP_NAME, self._tray_image(), self._tray_tooltip(), menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _refresh_tray(self):
        if self.tray is None:
            return
        try:
            self.tray.title = self._tray_tooltip()
            self.tray.update_menu()
        except Exception as e:
            log.info("tray refresh failed: %r", e)

    # ---- 语音设置 ----
    def _open_settings(self):
        try:
            if self.settings_dialog is not None and self.settings_dialog.isVisible():
                self.settings_dialog.raise_()
                self.settings_dialog.activateWindow()
                return
        except Exception:
            self.settings_dialog = None
        dlg = SettingsDialog()
        dlg.load_values(dict(_tts_config))
        dlg.accepted.connect(lambda d=dlg: self._apply_settings(d))
        dlg.finished.connect(lambda _result, d=dlg: self._settings_closed(d))
        self.settings_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _settings_closed(self, dlg):
        if self.settings_dialog is dlg:
            self.settings_dialog = None
        try:
            dlg.deleteLater()
        except Exception:
            pass

    def _apply_settings(self, dlg):
        vals = dlg.values()
        err = validate_tts_config(vals)
        if err:
            log.info("tts settings rejected: invalid config")
            return
        self.prefetch_timer.stop()
        self._pending_prefetch_text = None
        self._abort_current()
        self._clear_caches()
        self.popup.hide_popup()
        _tts_config.update(_normalize_tts_config(vals))
        save_settings()
        log.info(
            "tts settings updated: provider=%s voice=%s tencent_ready=%s fallback_edge=%s",
            _tts_config.get("provider"), _tts_config.get("voice_type"),
            tencent_configured(), _tts_config.get("fallback_edge"),
        )

    # ---- 输入监听（后台线程 -> 队列） ----
    def _on_mouse_click(self, x, y, button, pressed):
        if button == mouse.Button.left:
            self.evq.put(("down" if pressed else "up", int(x), int(y)))

    def _on_key_press(self, key):
        if key == keyboard.Key.esc:
            self.evq.put(("esc",))

    # ---- 主循环 ----
    def _tick(self):
        try:
            while True:
                ev = self.evq.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass
        try:
            while True:
                item = self.uiq.get_nowait()
                self._handle_ui(item)
        except queue.Empty:
            pass

    def _handle_event(self, ev):
        kind = ev[0]
        if kind == "toggle_pause":
            self.paused = not self.paused
            if self.paused:
                self._abort_current()
                self.popup.hide_popup()
            log.info("paused=%s", self.paused)
            self._refresh_tray()
        elif kind == "open_settings":
            self._open_settings()
        elif kind == "toggle_target":
            key = ev[1]
            _enabled_targets[key] = not _enabled_targets.get(key, True)
            save_settings()
            self._refresh_tray()
            log.info("target %s enabled=%s", key, _enabled_targets[key])
        elif kind == "quit":
            self.shutdown()
        elif kind == "esc":
            # 卡片还在，或者卡片已收起但朗读还在继续：Esc 停止当前朗读
            if self.popup.visible or self.speaker_on:
                self.on_close()
        elif kind == "down":
            self._mouse_down(ev[1], ev[2])
        elif kind == "up":
            self._mouse_up(ev[1], ev[2])

    def _inside_popup(self, x, y):
        r = self.popup.screen_rect()
        return bool(r and r[0] <= x <= r[2] and r[1] <= y <= r[3])

    def _mouse_down(self, x, y):
        if self.paused:
            return
        if _t() < self._suppress_click_until:
            # 刚点过小窗的 ×：这次鼠标按下属于关窗动作，不要当成新选区
            self.ignore_drag = True
            return
        if self._inside_popup(x, y):
            self.ignore_drag = True
            return
        self.ignore_drag = False
        self.prefetch_token += 1  # 作废上一次点击遗留的预加载任务
        self.prefetch_timer.stop()
        self._pending_prefetch_text = None
        if not is_target_foreground():
            # 点其他窗口的空白处：收起卡片，正在读的继续读完
            self.dragging = False
            if self.popup.visible:
                log.info("blank click outside target app -> dismiss card")
                self.dismiss_card()
            return
        now = _t()
        self._drag_hwnd = user32.GetForegroundWindow()
        try:
            dbl_sec = min(0.6, max(0.25, user32.GetDoubleClickTime() / 1000.0))
        except Exception:
            dbl_sec = 0.5
        if (self._last_down_pos is not None
                and now - self._last_down_time <= dbl_sec
                and math.hypot(x - self._last_down_pos[0], y - self._last_down_pos[1]) <= 5):
            self._click_count += 1
        else:
            self._click_count = 1
        self._last_down_time = now
        self._last_down_pos = (x, y)
        self._down_pos = (x, y)
        self._up_pos = None
        self.dragging = True
        self.drag_serial += 1
        self.drag_last_text = None
        serial = self.drag_serial
        QTimer.singleShot(80, lambda s=serial: self._poll_drag(s))

    def _mouse_up(self, x, y):
        if self.ignore_drag:
            self.ignore_drag = False
            return
        if not self.dragging:
            return
        self.dragging = False
        self._up_pos = (x, y)
        serial = self.drag_serial
        QTimer.singleShot(70, lambda s=serial: self._finalize_selection(s))

    def _poll_drag(self, serial):
        if self.paused or not self.dragging or serial != self.drag_serial:
            return
        proc = foreground_process_name()
        if not is_target_enabled(proc):
            return
        if proc in ("obsidian.exe", "msedge.exe"):
            # Obsidian / Edge 选区要等松开鼠标后走一次 Ctrl+C，拖动过程中不轮询
            return
        if proc == "doubao.exe" and self._drag_hwnd not in self.uia_supported_hwnds:
            # 豆包小对话窗口没有 UIA TextPattern，拖动时也不轮询，松开后再走剪贴板
            return
        _, sel = query_uia_selection(self._drag_hwnd)
        if sel:
            text, rect = sel
            if len(text) >= 1 and text != self.drag_last_text:
                self.drag_last_text = text
                self._schedule_prefetch(text)
        QTimer.singleShot(110, lambda s=serial: self._poll_drag(s))

    def _schedule_prefetch(self, text):
        """拖动选区时防抖：选区稳定 350ms 才真正发预加载请求，避免每个中间选区都扣腾讯云字数。"""
        self._pending_prefetch_text = text
        self.prefetch_timer.start()

    def _fire_prefetch(self):
        text = self._pending_prefetch_text
        self._pending_prefetch_text = None
        if self.paused or not self.dragging or not text or text != self.drag_last_text:
            return
        self.prefetch(text)

    def _finalize_selection(self, serial):
        if self.paused or serial != self.drag_serial or self.dragging:
            return
        proc = foreground_process_name()
        hwnd = user32.GetForegroundWindow()
        if not is_target_enabled(proc):
            if self.popup.visible:
                log.info("click outside enabled target app -> dismiss card")
                self.dismiss_card()
            return
        if proc == "msedge.exe":
            # 只处理网页内容区里的选区；地址栏、标签栏这些浏览器界面不触发
            rect = edge_document_rect(hwnd)
            if rect and self._down_pos and not point_in_rect(self._down_pos[0], self._down_pos[1], rect):
                log.info("edge click outside page content -> skip %s", self._down_pos)
                if self.popup.visible:
                    self.dismiss_card()
                return
            self._finalize_clipboard_selection(hwnd, "edge")
            return
        if proc == "obsidian.exe":
            self._finalize_clipboard_selection(hwnd, "obsidian")
            return
        if proc == "chatgpt.exe":
            _, sel = query_uia_selection(hwnd)
            self._handle_uia_selection(sel)
            return
        if proc == "doubao.exe":
            supported, sel = query_uia_selection(hwnd)
            if supported:
                self.uia_supported_hwnds.add(hwnd)
                self._handle_uia_selection(sel)
            else:
                self.uia_supported_hwnds.discard(hwnd)
                self._finalize_clipboard_selection(hwnd, "doubao")
            return
        if self.popup.visible:
            log.info("click outside target app -> dismiss card")
            self.dismiss_card()

    def _handle_uia_selection(self, sel):
        if not sel:
            # 点空白处（选区已被清掉）：收起卡片；没在播放则清缓存，正在播则播完再清
            if self.popup.visible:
                log.info("blank click -> dismiss card")
                self.dismiss_card()
            return
        text, rect = sel
        if not text.strip():
            return
        # 双击选词：也允许直接触发
        self.start_read(text, rect)

    def _finalize_clipboard_selection(self, hwnd, app_key):
        drag_dist = 0.0
        if self._down_pos and self._up_pos:
            drag_dist = math.hypot(self._up_pos[0] - self._down_pos[0], self._up_pos[1] - self._down_pos[1])
        is_multi = self._click_count >= 2
        if drag_dist < 5 and not is_multi:
            # 空选区按 Ctrl+C 可能复制整行，所以单击不能去读剪贴板
            if self.popup.visible:
                log.info("%s single click -> dismiss card", app_key)
                self.dismiss_card()
            return
        raw = read_selection_via_clipboard(hwnd)
        if raw:
            text = clean_web_text(raw) if app_key == "edge" else clean_markdown_text(raw)
        else:
            text = ""
        log.info("%s selection gesture=%s raw=%r cleaned=%r",
                 app_key, "double" if is_multi else "drag", (raw or "")[:70], text[:70])
        if not text:
            if self.popup.visible:
                log.info("%s no selection -> dismiss card", app_key)
                self.dismiss_card()
            return
        self.start_read(text, self._gesture_anchor_rect(text))

    def _gesture_anchor_rect(self, text):
        if self._down_pos and self._up_pos:
            dx, dy = self._down_pos
            ux, uy = self._up_pos
            if math.hypot(ux - dx, uy - dy) >= 5:
                left, right = sorted((dx, ux))
                top, bottom = sorted((dy, uy))
                return (int(left), int(top), int(right), int(bottom) + 4)
        pt = self._up_pos or self._down_pos
        if pt:
            ex, ey = pt
        else:
            p = wt.POINT()
            user32.GetCursorPos(ctypes.byref(p))
            ex, ey = p.x, p.y
        width = min(600, max(100, len(text) * 10))
        return (int(ex - 4), int(ey - 10), int(ex + width), int(ey + 14))

    def _handle_ui(self, item):
        kind = item[0]
        if kind == "trans":
            _, gen, body = item
            if gen != self.gen:
                return
            self.popup.update_text(gen, body)
            self.trans_failed = False
            if self.last_lang == "zh":
                self.tts_text = body
                self.tts_stream = self._tts_stream(body)
            if self.speaker_on and not self.play_dispatched and self.tts_stream is not None:
                self._dispatch_playback(gen)
            elif not self.speaker_on:
                self.popup.update_status(gen, "点喇叭朗读", MUTED)
            log.info("translation shown")
        elif kind == "rich":
            _, gen, info = item
            if gen != self.gen:
                return
            self.popup.update_text(gen, info.get("body") or "", title=info.get("title"), phone=info.get("phone") or "")
            self.trans_failed = False
            if self.last_lang == "zh":
                speech = info.get("speech") or ""
                if speech:
                    self.tts_text = speech
                    self.tts_stream = self._tts_stream(speech)
            if self.speaker_on and not self.play_dispatched and self.tts_stream is not None:
                self._dispatch_playback(gen)
            elif not self.speaker_on:
                self.popup.update_status(gen, "点喇叭朗读", MUTED)
            log.info("rich lookup shown")
        elif kind == "rich_fallback":
            _, gen = item
            if gen != self.gen:
                return
            title = "中文翻译" if self.last_lang == "en" else "英文翻译"
            self.popup.update_text(gen, "正在翻译…", title=title)
            target = "zh" if self.last_lang == "en" else "en"
            self._begin_translation(gen, self.last_text, target)
            log.info("rich lookup unavailable -> plain translation")
        elif kind == "trans_error":
            _, gen = item
            if gen != self.gen:
                return
            self.trans_failed = True
            if self.last_lang == "zh" and self.speaker_on:
                self.speaker_on = False
                self.play_dispatched = False
                self.popup.set_speaker(gen, False)
            self.popup.update_text(gen, "翻译暂不可用，再点喇叭重试。")
            if self.last_lang != "en" or not self.speaker_on:
                self.popup.update_status(gen, "翻译失败", AMBER)
            log.info("translation error shown")
        elif kind == "play_started":
            _, gen, token = item
            if gen == self.gen and token == self.play_token and self.speaker_on:
                self.popup.update_status(gen, "正在朗读…", GREEN)
        elif kind == "play_finished":
            _, gen, token = item
            if gen != self.gen or token != self.play_token:
                return
            self.speaker_on = False
            self.play_dispatched = False
            self.popup.set_speaker(gen, False)
            self.popup.update_status(gen, "朗读完成", MUTED)
            if self.clear_cache_after_play:
                self.clear_cache_after_play = False
                self._clear_caches()
                log.info("playback finished after card hidden -> caches cleared")
        elif kind == "play_error":
            _, gen, token, msg = item
            if gen != self.gen or token != self.play_token:
                return
            self.speaker_on = False
            self.play_dispatched = False
            self.popup.set_speaker(gen, False)
            self.popup.update_status(gen, msg, AMBER)
            if self.clear_cache_after_play:
                self.clear_cache_after_play = False
                self._clear_caches()
                log.info("playback failed after card hidden -> caches cleared")

    # ---- 缓存任务 ----
    def _trans_future(self, text, target):
        key = ("trans", text, target)
        return self.trans_cache.get_or_create(key, lambda: translate_text(text, target))

    def _rich_future(self, query, lang):
        key = ("rich", query, lang)
        return self.rich_cache.get_or_create(key, lambda: rich_lookup(query, lang))

    def _tts_stream(self, text):
        return self.tts_cache.get_or_create(text)

    def prefetch(self, text):
        """划词过程中提前加载译文和英文语音，不自动播放。"""
        try:
            token = self.prefetch_token
            lang = detect_lang(text)
            target = "zh" if lang == "en" else "en"
            query = word_lookup_query(text, lang)
            if query:
                rf = self._rich_future(query, lang)
                if lang == "en":
                    self._tts_stream(text)
                else:
                    def after_rich():
                        try:
                            info = rf.result()
                        except Exception:
                            info = None
                        if token != self.prefetch_token:
                            return
                        if info and info.get("speech"):
                            self._tts_stream(info["speech"])
                        else:
                            self._trans_future(text, target)
                    threading.Thread(target=after_rich, daemon=True).start()
                return
            tf = self._trans_future(text, target)
            if lang == "en":
                self._tts_stream(text)
            else:
                def after_trans():
                    try:
                        tr = tf.result()
                    except Exception:
                        return
                    if tr and token == self.prefetch_token:
                        self._tts_stream(tr)
                threading.Thread(target=after_trans, daemon=True).start()
        except Exception as e:
            log.info("prefetch error: %r", e)

    def _clear_caches(self):
        try:
            self.tts_cache.clear()
        except Exception:
            pass
        try:
            self.trans_cache.clear()
        except Exception:
            pass
        try:
            self.rich_cache.clear()
        except Exception:
            pass

    def _abort_current(self):
        self.gen += 1
        self.play_token += 1
        self.speaker_on = False
        self.play_dispatched = False
        self.clear_cache_after_play = False
        self.trans_failed = False
        self.tts_text = None
        self.tts_stream = None
        self.stop_audio()

    def stop_audio(self):
        session = self.playback
        self.playback = None
        if session is not None:
            session.cancel()
        with self.audio_lock:
            if self.audio_device is not None:
                try:
                    self.audio_device.stop()
                except Exception:
                    pass

    def on_copy(self):
        """复制当前选中的原文并收起卡片，同时清掉选区高亮；正在朗读则继续播完。"""
        if not self.popup.visible:
            return
        text = self.last_text or ""
        try:
            QGuiApplication.clipboard().setText(text)
        except Exception as e:
            log.info("copy selected text failed: %r", e)
        was_visible = self.popup.visible
        self._suppress_click_until = _t() + 0.4
        self.prefetch_token += 1
        if self.speaker_on:
            self.clear_cache_after_play = True
            self.popup.hide_popup()
            log.info("copy -> hide card, audio continues (len=%d)", len(text))
        else:
            self._abort_current()
            self._clear_caches()
            self.popup.hide_popup()
            log.info("copy -> hide card, caches cleared (len=%d)", len(text))
        if was_visible:
            QTimer.singleShot(40, self._clear_selection_after_close)

    def dismiss_card(self):
        """点空白收起卡片：正在播就让它播完并清缓存；没在播就立即清缓存。"""
        self.prefetch_token += 1
        if self.speaker_on:
            self.clear_cache_after_play = True
            self.popup.hide_popup()
            log.info("blank click -> hide card, audio continues")
        else:
            self._abort_current()
            self._clear_caches()
            self.popup.hide_popup()
            log.info("blank click -> hide card, caches cleared")

    def on_close(self, clear_selection=False):
        was_visible = self.popup.visible
        if clear_selection:
            # × 的点击事件可能比全局鼠标钩子先到；短暂屏蔽这次点击，避免关窗后又被当成划词
            self._suppress_click_until = _t() + 0.4
        self._abort_current()
        self._clear_caches()
        self.popup.hide_popup()
        log.info("popup closed clear_selection=%s", clear_selection)
        if clear_selection and was_visible:
            QTimer.singleShot(40, self._clear_selection_after_close)

    def _click_obsidian_blank(self, hwnd):
        """阅读模式下用一次空白处点击清掉选区；点击期间屏蔽全局鼠标钩子，避免重新弹卡。"""
        try:
            r = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            x = int(r.right - 30)
            y = int((r.top + r.bottom) / 2)
            if self.last_rect:
                y = int((self.last_rect[1] + self.last_rect[3]) / 2)
            y = max(r.top + 120, min(y, r.bottom - 120))
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            self._suppress_click_until = _t() + 0.5
            user32.SetCursorPos(x, y)
            time.sleep(0.02)
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.02)
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.02)
            user32.SetCursorPos(pt.x, pt.y)
        except Exception as e:
            log.info("obsidian blank click failed: %r", e)

    def _click_doubao_mini_blank(self):
        """豆包小窗口是 CommonPopupWebView，UIA 与方向键都清不掉 DOM 选区：
        在刚才选区末尾右侧 14px 同一条线上点一下，走一次空白点击清掉选区高亮。"""
        try:
            dx, dy = self._down_pos or (0, 0)
            ux, uy = self._up_pos or self._down_pos or (dx, dy)
            x = int(max(dx, ux) + 14)
            y = int((dy + uy) / 2)
            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            x = max(4, min(x, sw - 5))
            y = max(4, min(y, sh - 5))
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            self._suppress_click_until = _t() + 0.5
            user32.SetCursorPos(x, y)
            time.sleep(0.02)
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.02)
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.02)
            user32.SetCursorPos(pt.x, pt.y)
            return True
        except Exception as e:
            log.info("doubao mini blank click failed: %r", e)
            return False

    def _click_edge_blank(self, hwnd):
        """Edge 网页里方向键收不起选区，只能像用户点一下页面空白处那样清掉高亮。
        先移过去看光标样式：手型（链接/按钮）一律避开，优先找背景空白，其次普通文字。"""
        rect = edge_document_rect(hwnd)
        if not rect:
            return False
        left, top, right, bottom = rect
        w, h = right - left, bottom - top
        if w < 120 or h < 120:
            return False
        cx, cy = (left + right) // 2, (top + bottom) // 2
        # 从页面底部、右侧这些最可能是空白的地方开始试，右边留 36px 躲开滚动条
        candidates = [
            (cx, bottom - 30),
            (left + 36, bottom - 30),
            (right - 36, bottom - 30),
            (right - 36, cy),
            (left + 36, cy),
            (right - 36, top + 36),
            (left + 36, top + 36),
            (cx, top + 30),
        ]
        pt0 = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt0))
        try:
            chosen = None
            for want in ("arrow", "ibeam"):
                for (x, y) in candidates:
                    user32.SetCursorPos(int(x), int(y))
                    time.sleep(0.035)
                    if cursor_kind() == want:
                        chosen = (x, y)
                        break
                if chosen:
                    break
            if chosen is None:
                return False
            self._suppress_click_until = _t() + 0.5
            user32.SetCursorPos(int(chosen[0]), int(chosen[1]))
            time.sleep(0.02)
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.02)
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.02)
            log.info("edge blank click at %s", chosen)
            return True
        except Exception as e:
            log.info("edge blank click failed: %r", e)
            return False
        finally:
            try:
                user32.SetCursorPos(pt0.x, pt0.y)
            except Exception:
                pass

    def _clear_selection_after_close(self):
        """点 × 关闭小窗后清掉当前应用选区：
        ChatGPT / 豆包主窗口走 UIA TextPattern；Obsidian / Edge 与豆包小窗口走各自的空白点击。"""
        try:
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return
            proc = window_process_name(hwnd)
            if proc == "msedge.exe":
                if not is_target_enabled(proc):
                    return
                if self._click_edge_blank(hwnd):
                    log.info("selection cleared via blank click (edge)")
                else:
                    log.info("edge selection clear skipped: no safe blank spot")
                return
            if proc == "obsidian.exe":
                if obsidian_is_reading_mode(hwnd):
                    self._click_obsidian_blank(hwnd)
                    log.info("selection cleared via blank click (obsidian reading)")
                else:
                    scan = user32.MapVirtualKeyW(0x27, 0)
                    user32.keybd_event(0x27, scan, 0, 0)
                    time.sleep(0.012)
                    user32.keybd_event(0x27, scan, 0x0002, 0)
                    log.info("selection cleared via VK_RIGHT (obsidian)")
                return
            if proc not in ("chatgpt.exe", "doubao.exe"):
                log.info("collapse selection skipped: %s not foreground", proc or "none")
                return
            tp = None
            with _ui_lock:
                root = auto.ControlFromHandle(hwnd)
                if root:
                    if proc == "doubao.exe":
                        doc = _find_document_control(root, max_depth=12)
                    else:
                        doc = root.DocumentControl(searchDepth=8)
                        if not doc:
                            doc = _find_document_control(root, max_depth=12)
                    if doc:
                        try:
                            tp = doc.GetTextPattern()
                        except Exception:
                            tp = None
                if tp:
                    sels = tp.GetSelection()
                    if not sels:
                        log.info("selection already cleared")
                        return
                    for r in sels:
                        r.MoveEndpointByRange(
                            auto.TextPatternRangeEndpoint.Start, r, auto.TextPatternRangeEndpoint.End, waitTime=0
                        )
                        r.Select(waitTime=0)
                    log.info("selection cleared via TextPattern (%s)", proc)
                    return
            if proc == "doubao.exe":
                # 豆包的小对话窗口是 CommonPopupWebView，UIA 没有 TextPattern，方向键也清不掉
                if self._click_doubao_mini_blank():
                    log.info("selection cleared via blank click (doubao small window)")
        except Exception as e:
            log.info("collapse selection failed: %r", e)

    def on_speaker(self):
        """单个喇叭按钮：点一下亮并从头朗读，再点一下灭并立即停止。"""
        if not self.popup.visible:
            return
        gen = self.gen
        if self.speaker_on:
            # 停止：立刻停声，保留已缓存语音，下次点亮从头播
            self.play_token += 1
            self.stop_audio()
            self.speaker_on = False
            self.play_dispatched = False
            self.popup.set_speaker(gen, False)
            self.popup.update_status(gen, "已停止，再点喇叭重播", MUTED)
            log.info("speaker off -> stopped")
            return
        # 点亮
        self.speaker_on = True
        self.play_dispatched = False
        self.clear_cache_after_play = False
        self.popup.set_speaker(gen, True)
        log.info("speaker on")
        if self.tts_text:
            # 复用预取的同一条语音流；上次失败则这里会重新请求
            self.tts_stream = self._tts_stream(self.tts_text)
            self._dispatch_playback(gen)
        else:
            # 中文选区还没翻译完（或上次翻译失败），等翻译回来后自动接上
            if self.trans_failed and self.last_text:
                self.trans_failed = False
                target = "zh" if self.last_lang == "en" else "en"
                self.trans_cache.invalidate_key(("trans", self.last_text, target))
                self.popup.update_text(gen, "正在翻译…")
                self._begin_translation(gen, self.last_text, target)
            self.popup.update_status(gen, "正在翻译…", AMBER)

    def _playback_invalid(self, session):
        return (
            session.cancel_event.is_set()
            or session.gen != self.gen
            or session.token != self.play_token
            or self.playback is not session
        )

    def _dispatch_playback(self, gen):
        if gen != self.gen or not self.speaker_on or self.play_dispatched:
            return
        stream = self.tts_stream
        if stream is None:
            return
        self.play_dispatched = True
        self.play_token += 1
        token = self.play_token
        t0 = _t()
        cached = stream.is_complete()
        log.info(
            "tts dispatch chars=%d requested=%s cached=%s used=%s",
            len(stream.text), stream.requested_provider, cached, stream.provider_used,
        )
        if cached:
            self.popup.update_status(gen, "正在朗读…", GREEN)
        else:
            self.popup.update_status(gen, "正在加载语音…", AMBER)
        session = PlaybackSession(stream, gen, token, t0)
        self.playback = session
        threading.Thread(target=self._play_worker, args=(session,), daemon=True).start()

    def _play_worker(self, session):
        gen, token, t0 = session.gen, session.token, session.t0
        try:
            self._play_stream(session)
        except _PlaybackCancelled:
            log.info("playback cancelled")
        except Exception as e:
            if self._playback_invalid(session):
                log.info("playback stopped during error: %r", e)
            else:
                log.info("tts/audio failed: %r", e)
                self.uiq.put(("play_error", gen, token, "朗读失败，再点喇叭重试"))
        finally:
            session.stop_watch.set()
            with self.audio_lock:
                if self.playback is session:
                    if session.device_running and self.audio_device is not None:
                        try:
                            self.audio_device.stop()
                        except Exception:
                            pass
                        session.device_running = False
                    self.playback = None
            if session.cbgen is not None:
                try:
                    session.cbgen.close()
                except Exception:
                    pass
                session.cbgen = None

    def _play_stream(self, session):
        if self.audio_device is None:
            raise RuntimeError("audio device unavailable: %r" % (self.audio_error,))
        pcm = session.pcm
        gen, token, t0 = session.gen, session.token, session.t0
        stop_watch = session.stop_watch

        def audio_callback():
            n = yield b""
            while True:
                data = pcm.read(n)
                n = yield data

        cbgen = audio_callback()
        next(cbgen)
        session.cbgen = cbgen
        decoder = None
        total_frames = 0
        started = False
        prefill_bytes = AUDIO_PREFILL_FRAMES * 2 * AUDIO_CHANNELS

        def start_or_resume_device():
            nonlocal started
            with self.audio_lock:
                if self._playback_invalid(session):
                    raise _PlaybackCancelled()
                if session.device_running:
                    return
                self.audio_device.start(cbgen)
                session.device_running = True
                session.device_started = True
            if not started:
                started = True
                self.uiq.put(("play_started", gen, token))
                log_t("audio started", t0)

        def watchdog():
            """播放中缓冲区见底时先暂停音频设备，等重新攒够再恢复，避免用静音硬撑导致声音变慢发飘。"""
            while not stop_watch.is_set() and not self._playback_invalid(session):
                time.sleep(0.015)
                if not session.device_started or session.decode_done:
                    continue
                if session.paused_underrun:
                    wait_deadline = time.perf_counter() + 30.0
                    while not stop_watch.is_set() and not self._playback_invalid(session):
                        if session.decode_done or pcm.buffered_frames() >= AUDIO_RESUME_FRAMES:
                            break
                        if time.perf_counter() > wait_deadline:
                            break
                        time.sleep(0.02)
                    if stop_watch.is_set() or self._playback_invalid(session) or session.decode_done:
                        continue
                    if pcm.buffered_frames() <= 0:
                        continue
                    with self.audio_lock:
                        if stop_watch.is_set() or self._playback_invalid(session) or session.decode_done:
                            continue
                        if not session.device_running:
                            try:
                                self.audio_device.start(cbgen)
                                session.device_running = True
                            except Exception as e:
                                log.info("audio resume failed: %r", e)
                                return
                    session.paused_underrun = False
                    session.resume_count += 1
                    log.info(
                        "audio resumed after rebuffer wait_ms=%d buf_ms=%d paused_times=%d",
                        round((time.perf_counter() - session.pause_t0) * 1000),
                        pcm.buffered_frames() * 1000 // AUDIO_SAMPLE_RATE,
                        session.pause_count,
                    )
                    continue
                if pcm.buffered_frames() < AUDIO_LOW_FRAMES:
                    paused = False
                    with self.audio_lock:
                        if stop_watch.is_set() or self._playback_invalid(session) or session.decode_done:
                            continue
                        if session.device_running and pcm.buffered_frames() < AUDIO_LOW_FRAMES:
                            try:
                                self.audio_device.stop()
                            except Exception as e:
                                log.info("audio pause failed: %r", e)
                            session.device_running = False
                            paused = True
                    if paused:
                        session.paused_underrun = True
                        session.pause_t0 = time.perf_counter()
                        session.pause_count += 1
                        log.info(
                            "audio buffer low -> paused device buf_ms=%d paused_times=%d",
                            pcm.buffered_frames() * 1000 // AUDIO_SAMPLE_RATE,
                            session.pause_count,
                        )

        try:
            decoder = miniaudio.stream_any(
                session.source,
                source_format=miniaudio.FileFormat.MP3,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=AUDIO_CHANNELS,
                sample_rate=AUDIO_SAMPLE_RATE,
                frames_to_read=1024,
            )
            threading.Thread(target=watchdog, name="audio-watchdog", daemon=True).start()

            for samples in decoder:
                if self._playback_invalid(session):
                    raise _PlaybackCancelled()
                if not samples:
                    continue
                pcm.write(samples.tobytes())
                total_frames += len(samples) // AUDIO_CHANNELS
                if not started and pcm.remaining_bytes() >= prefill_bytes:
                    start_or_resume_device()

            session.decode_done = True
            if self._playback_invalid(session):
                raise _PlaybackCancelled()
            if total_frames <= 0:
                raise RuntimeError("no audio received")
            if not started:
                if pcm.remaining_bytes() <= 0:
                    raise RuntimeError("no audio decoded")
                start_or_resume_device()
            elif (session.paused_underrun or not session.device_running) and pcm.buffered_frames() > 0:
                with self.audio_lock:
                    if not self._playback_invalid(session) and not session.device_running:
                        self.audio_device.start(cbgen)
                        session.device_running = True
                        session.resume_count += 1
                        log.info(
                            "audio resumed after decode finished buf_ms=%d",
                            pcm.buffered_frames() * 1000 // AUDIO_SAMPLE_RATE,
                        )
                session.paused_underrun = False

            while not self._playback_invalid(session):
                if pcm.remaining_bytes() == 0 and pcm.played_frames >= total_frames:
                    break
                time.sleep(0.02)
            if self._playback_invalid(session):
                raise _PlaybackCancelled()

            # 最后一段已经交给音频设备，留一点时间让设备缓冲里的尾音播完
            deadline = time.perf_counter() + 0.2
            while time.perf_counter() < deadline:
                if self._playback_invalid(session):
                    raise _PlaybackCancelled()
                time.sleep(0.02)

            with self.audio_lock:
                if self.playback is session and session.device_running:
                    self.audio_device.stop()
                    session.device_running = False
            if not self._playback_invalid(session):
                log.info(
                    "playback summary chars=%d provider=%s audio_ms=%d wall_ms=%d first_audio_ms=%s "
                    "prefill_ms=%d paused_times=%d resumed_times=%d underruns=%d pad_ms=%d",
                    len(session.stream.text), getattr(session.stream, "provider_used", None),
                    total_frames * 1000 // AUDIO_SAMPLE_RATE, round((_t() - t0) * 1000),
                    session.stream.stats.get("first_audio_ms"),
                    AUDIO_PREFILL_FRAMES * 1000 // AUDIO_SAMPLE_RATE,
                    session.pause_count, session.resume_count, pcm.underruns,
                    pcm.padded_frames * 1000 // AUDIO_SAMPLE_RATE,
                )
                self.uiq.put(("play_finished", gen, token))
                log_t("audio finished", t0)
        finally:
            stop_watch.set()
            if decoder is not None:
                try:
                    decoder.close()
                except Exception:
                    pass

    def _begin_translation(self, gen, text, target):
        tf = self._trans_future(text, target)

        def handle_trans():
            try:
                tr = tf.result()
            except Exception as e:
                log.info("translation error: %r", e)
                if gen == self.gen:
                    self.uiq.put(("trans_error", gen))
                return
            if gen == self.gen:
                self.uiq.put(("trans", gen, tr))

        threading.Thread(target=handle_trans, daemon=True).start()

    def _begin_rich_lookup(self, gen, query, lang):
        rf = self._rich_future(query, lang)

        def handle_lookup():
            try:
                info = rf.result()
            except Exception as e:
                log.info("rich lookup error: %r", e)
                info = None
            if gen != self.gen:
                return
            if info:
                self.uiq.put(("rich", gen, info))
            else:
                self.uiq.put(("rich_fallback", gen))

        threading.Thread(target=handle_lookup, daemon=True).start()

    def start_read(self, text, rect):
        text = text.strip()
        if not text:
            return
        self._abort_current()
        gen = self.gen
        self.last_text = text
        self.last_rect = rect
        lang = detect_lang(text)
        self.last_lang = lang
        target = "zh" if lang == "en" else "en"
        query = word_lookup_query(text, lang)
        if query:
            # 单个单词/中文词语：查带词性和多条释义的词典结果
            title = "中文释义" if lang == "en" else "英文释义"
            status = "正在预加载语音…" if lang == "en" else "正在查找英文表达…"
            if lang == "en":
                self.tts_text = text
                self.tts_stream = self._tts_stream(text)
            self.popup.show_update(gen, title, "正在查询词典…", status, rect, MUTED, speaker_on=False)
            log.info("TRIGGER lang=%s len=%d text=%r (manual play)", lang, len(text), text[:80])
            log.info("word lookup query=%r lang=%s", query, lang)
            self._begin_rich_lookup(gen, query, lang)
            return
        title = "中文翻译" if lang == "en" else "英文翻译"
        if lang == "en":
            # 英文选区：显示中文翻译，朗读英文原文；立刻后台预加载语音
            self.tts_text = text
            self.tts_stream = self._tts_stream(text)
        # 弹出卡片：默认喇叭熄灭、不自动朗读
        self.popup.show_update(gen, title, "正在翻译…", "正在预加载语音…", rect, MUTED, speaker_on=False)
        log.info("TRIGGER lang=%s len=%d text=%r (manual play)", lang, len(text), text[:80])
        self._begin_translation(gen, text, target)

    # ---- 退出 ----
    def shutdown(self):
        log.info("shutting down")
        self._abort_current()
        try:
            self.mouse_listener.stop()
        except Exception:
            pass
        try:
            self.key_listener.stop()
        except Exception:
            pass
        try:
            if self.tray:
                self.tray.stop()
        except Exception:
            pass
        try:
            with self.audio_lock:
                if self.audio_device is not None:
                    self.audio_device.close()
                    self.audio_device = None
        except Exception:
            pass
        try:
            self.poll_timer.stop()
        except Exception:
            pass
        try:
            self.popup.hide_popup()
        except Exception:
            pass
        try:
            self.app.quit()
        except Exception:
            pass
        os._exit(0)


def main():
    # 单实例
    mutex_name = "Local\\ChatGPTReadAloudHelper_SingleInstance"
    if os.environ.get("SRA_TEST_MUTEX"):
        mutex_name += "_" + os.environ["SRA_TEST_MUTEX"]
    mutex = kernel32.CreateMutexW(None, False, mutex_name)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return
    load_settings()
    qt_app = QApplication(sys.argv)
    qt_app.setQuitOnLastWindowClosed(False)
    app = App(qt_app)
    try:
        qt_app.exec()
    except KeyboardInterrupt:
        app.shutdown()


if __name__ == "__main__":
    main()