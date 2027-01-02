# -*- coding: utf-8 -*-
"""腾讯云语音合成（实时 WebSocket 流式接口）客户端。

只负责把文本变成 MP3 字节流并通过回调交出去，不依赖 Qt，方便单独测试。
使用实时语音合成接口 TextToStreamAudioWS：
- 边合成边返回二进制音频帧，首包快，适合划词朗读；
- 走直连，不经过系统代理；
- 长文本会按句切成多段，逐段合成后顺序写入同一个音频流。
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from urllib.parse import urlencode

import aiohttp

log = logging.getLogger("chatgpt-read-aloud")

TTS_HOST = "tts.cloud.tencent.com"
TTS_PATH = "/stream_ws"
TTS_SAMPLE_RATE = 16000  # 精品英文音色 101050 / 101051 最高支持 16k
TTS_MAX_UNITS = 1800  # 接口上限：英文 1800 字母或中文 600 字，按 1:3 折算

DEFAULT_VOICE_TYPE = 101051
VOICE_OPTIONS = (
    (101051, "WeRose · 英文女声（精品音色）"),
    (101050, "WeJack · 英文男声（精品音色）"),
)


def voice_label(voice_type):
    for vid, label in VOICE_OPTIONS:
        if int(vid) == int(voice_type):
            return label
    return "音色 %s" % voice_type


def _fmt_num(value):
    value = float(value)
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return ("%.2f" % value).rstrip("0").rstrip(".")


def _char_units(ch):
    return 3 if ord(ch) > 127 else 1


def text_units(text):
    return sum(_char_units(ch) for ch in text)


def split_text(text, limit=TTS_MAX_UNITS):
    """把长文本切成不超过接口上限的片段，优先在句末/空格处断开。"""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    if text_units(text) <= limit:
        return [text]
    chunks = []
    rest = text
    while rest:
        if text_units(rest) <= limit:
            chunks.append(rest)
            break
        units = 0
        cut = 0
        for i, ch in enumerate(rest):
            u = _char_units(ch)
            if units + u > limit:
                break
            units += u
            cut = i + 1
        if cut <= 0:
            cut = 1
        if cut >= len(rest):
            chunks.append(rest.strip())
            break
        seg = rest[:cut]
        split_at = None
        for sep in (". ", "! ", "? ", "。", "！", "？", "; ", "；", ", ", "，", " "):
            p = seg.rfind(sep)
            if p >= max(1, int(cut * 0.35)):
                end = p + len(sep)
                if split_at is None or end > split_at:
                    split_at = end
        end = split_at or cut
        part = rest[:end].strip()
        if part:
            chunks.append(part)
        rest = rest[end:].strip()
    return chunks


class TencentTTSError(RuntimeError):
    def __init__(self, code, message):
        super().__init__("tencent tts error %s: %s" % (code, message))
        self.code = code
        self.message = message


def safe_error(exc, cfg=None):
    """返回不含密钥、签名和查询串的错误描述，避免写进日志。"""
    cfg = cfg or {}
    msg = str(exc) or exc.__class__.__name__
    msg = re.sub(r"(https?://[^\s?]+)\?[^\s]*", r"\1?***", msg)
    msg = re.sub(r"(wss?://[^\s?]+)\?[^\s]*", r"\1?***", msg)
    for key in ("secret_id", "secret_key"):
        val = str(cfg.get(key) or "").strip()
        if val:
            msg = msg.replace(val, "***")
    msg = " ".join(msg.split())
    return "%s: %s" % (exc.__class__.__name__, msg[:300])


def build_ws_url(text, cfg):
    secret_id = str(cfg.get("secret_id") or "").strip()
    secret_key = str(cfg.get("secret_key") or "").strip()
    app_id = str(cfg.get("app_id") or "").strip()
    if not secret_id or not secret_key or not app_id.isdigit():
        raise ValueError("腾讯云 SecretId / SecretKey / AppId 未配置完整")
    try:
        voice_type = int(cfg.get("voice_type") or DEFAULT_VOICE_TYPE)
    except (TypeError, ValueError):
        voice_type = DEFAULT_VOICE_TYPE
    speed = cfg.get("speed", 0.0)
    volume = cfg.get("volume", 0.0)
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = 0.0
    try:
        volume = float(volume)
    except (TypeError, ValueError):
        volume = 0.0
    speed = max(-2.0, min(6.0, speed))
    volume = max(-10.0, min(10.0, volume))

    ts = int(time.time())
    params = {
        "Action": "TextToStreamAudioWS",
        "AppId": int(app_id),
        "SecretId": secret_id,
        "Timestamp": ts,
        "Expired": ts + 3600,
        "SessionId": str(uuid.uuid4()),
        "Text": text,
        "VoiceType": voice_type,
        "Codec": "mp3",
        "SampleRate": TTS_SAMPLE_RATE,
        "Speed": _fmt_num(speed),
        "Volume": _fmt_num(volume),
        "EnableSubtitle": "False",
    }
    pairs = sorted(params.items(), key=lambda kv: kv[0])
    sign_src = "GET%s%s?%s" % (TTS_HOST, TTS_PATH, "&".join("%s=%s" % (k, v) for k, v in pairs))
    digest = hmac.new(secret_key.encode("utf-8"), sign_src.encode("utf-8"), hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode("ascii")
    query = urlencode([(k, str(v)) for k, v in params.items()] + [("Signature", signature)])
    return "wss://%s%s?%s" % (TTS_HOST, TTS_PATH, query)


async def _stream_once(session, text, cfg, on_audio, is_cancelled, stats):
    url = build_ws_url(text, cfg)
    ws_timeout = aiohttp.ClientWSTimeout(ws_receive=25, ws_close=5)
    final = False
    got_audio = False
    async with session.ws_connect(
        url,
        heartbeat=20.0,
        max_msg_size=0,
        timeout=ws_timeout,
    ) as ws:
        async for msg in ws:
            if is_cancelled():
                await ws.close()
                return got_audio
            if msg.type == aiohttp.WSMsgType.BINARY:
                data = msg.data or b""
                if not data:
                    continue
                now = time.perf_counter()
                if stats.get("first_audio_ms") is None:
                    stats["first_audio_ms"] = round((now - stats["_t0"]) * 1000)
                    log.info("tencent tts first audio +%dms chars=%d", stats["first_audio_ms"], len(text))
                got_audio = True
                stats["bytes"] = int(stats.get("bytes", 0)) + len(data)
                stats["frames"] = int(stats.get("frames", 0)) + 1
                on_audio(data)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    obj = json.loads(msg.data)
                except Exception:
                    continue
                code = obj.get("code", 0)
                if code not in (0, None):
                    raise TencentTTSError(code, obj.get("message") or "unknown error")
                if int(obj.get("final") or 0) == 1:
                    final = True
                    break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise RuntimeError("websocket error: %r" % (ws.exception(),))
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                break
    if is_cancelled():
        return got_audio
    if not final:
        if got_audio:
            raise RuntimeError("tencent tts connection closed before final")
        raise RuntimeError("tencent tts ended without audio")
    return got_audio


async def stream_tencent_tts(text, cfg, on_audio, is_cancelled=None, max_attempts=2):
    """流式合成文本，音频字节通过 on_audio 回调按到达顺序交出。

    返回统计信息 dict；失败时抛 RuntimeError，消息已脱敏，不会包含密钥。
    同一片段在尚未收到任何音频时失败会自动重试一次；已经开始出声后不重试，避免重复播放。
    """
    if is_cancelled is None:
        is_cancelled = lambda: False
    chunks = split_text(text)
    if not chunks:
        raise ValueError("empty text")
    stats = {
        "_t0": time.perf_counter(),
        "chunks": len(chunks),
        "first_audio_ms": None,
        "bytes": 0,
        "frames": 0,
        "attempts": 0,
    }
    timeout = aiohttp.ClientTimeout(total=None, connect=8, sock_connect=8, sock_read=30)
    async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as session:
        for idx, chunk in enumerate(chunks):
            if is_cancelled():
                break
            attempt = 0
            last_err = None
            while attempt < max(1, int(max_attempts)):
                attempt += 1
                stats["attempts"] += 1
                try:
                    await _stream_once(session, chunk, cfg, on_audio, is_cancelled, stats)
                    last_err = None
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if is_cancelled():
                        return stats
                    last_err = safe_error(e, cfg)
                    partial = stats.get("frames", 0) > 0
                    log.info(
                        "tencent tts failed chunk=%d/%d attempt=%d/%d partial=%s err=%s",
                        idx + 1, len(chunks), attempt, max_attempts, partial, last_err,
                    )
                    # 片段已经吐出过音频再重试会重复朗读，直接交给上层处理
                    if partial:
                        raise RuntimeError(last_err) from None
                    if attempt < max_attempts:
                        await asyncio.sleep(0.15)
                        continue
            if last_err is not None:
                raise RuntimeError(last_err) from None
    stats["total_ms"] = round((time.perf_counter() - stats["_t0"]) * 1000)
    stats.pop("_t0", None)
    return stats


def synthesize_tencent_bytes(text, cfg, timeout=15.0):
    """一次性合成完整 MP3 字节（给设置页试听/自检用）。"""
    async def collect():
        buf = bytearray()
        await stream_tencent_tts(text, cfg, buf.extend, max_attempts=2)
        return bytes(buf)

    async def run():
        return await asyncio.wait_for(collect(), timeout=timeout)

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(run())
    finally:
        try:
            loop.close()
        except Exception:
            pass
