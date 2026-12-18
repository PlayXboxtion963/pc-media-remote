#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电脑媒体遥控器（手机浏览器控制）
================================
用法：
  1. 电脑上运行：python server.py
  2. 手机连接同一个 WiFi，浏览器打开终端里显示的地址（如 http://192.168.1.5:8765）
  3. 即可控制上一曲 / 下一曲 / 播放暂停 / 停止 / 音量大小 / 静音

说明：
  - 媒体按键通过 Windows 系统媒体键模拟，兼容 Spotify / 网易云 / QQ音乐 / 浏览器播放器 / 系统播放器等。
  - 音量控制优先使用精确音量接口（需安装 pycaw），未安装时自动退化为系统音量键 +/- 调节。
  - 仅依赖 Python 标准库；pycaw 为可选增强，不装也能用。
"""

import http.server
import socketserver
import ctypes
import json
import socket
import sys
import os
import base64
import time
import asyncio
import threading

PORT = 8765
VOLUME_STEP = 1  # 音量 +/- 按钮每次调整的百分比（单击 +1%，长按连续增加）

# 媒体信息读取（可选）：模块化 winrt，读取当前播放的歌名/歌手/封面
MEDIA_AVAILABLE = False
try:  # pragma: no cover - 依赖可选
    import winrt.windows.media.control as _wmc
    from winrt.windows.storage.streams import DataReader as _DataReader

    _MediaManager = _wmc.GlobalSystemMediaTransportControlsSessionManager
    MEDIA_AVAILABLE = True
except Exception:
    _MediaManager = None
    _DataReader = None


# 媒体信息缓存：封面 base64 较大且读取涉及 COM 跨线程，缓存 2 秒
_media_cache = {"ts": 0, "data": {"available": False}}
_media_lock = threading.Lock()


def _fetch_media_sync():
    """在工作线程里跑 asyncio，读取系统当前媒体会话。"""
    async def _read():
        mgr = await _MediaManager.request_async()
        session = mgr.get_current_session()
        if session is None:
            return {"available": False}
        props = await session.try_get_media_properties_async()
        title = (props.title or "").strip()
        artist = (props.artist or "").strip()
        album = (props.album_title or "").strip()
        try:
            status = int(session.get_playback_info().playback_status)  # 4=playing
        except Exception:
            status = 0

        cover = None
        if props.thumbnail is not None:
            try:
                stream = await props.thumbnail.open_read_async()
                size = stream.size
                reader = _DataReader(stream)
                await reader.load_async(size)
                buf = reader.read_buffer(size)
                raw = bytes(buf)
                mime = "image/jpeg" if raw[:2] == b"\xff\xd8" else "image/png"
                cover = "data:%s;base64,%s" % (
                    mime, base64.b64encode(raw).decode("ascii"))
            except Exception:
                cover = None

        # 播放进度：timedelta -> 秒。播放器不上报时 end<=0，视为不可用。
        position = duration = None
        try:
            tl = session.get_timeline_properties()
            position = max(0.0, tl.position.total_seconds())
            end = max(0.0, tl.end_time.total_seconds())
            seek_max = max(0.0, tl.max_seek_time.total_seconds())
            duration = end if end > 0 else seek_max
        except Exception:
            position = duration = None

        if not title and not artist:
            return {"available": False}
        return {
            "available": True,
            "title": title,
            "artist": artist,
            "album": album,
            "playing": status == 4,
            "cover": cover,
            "position": position,
            "duration": duration,
            "seekable": bool(duration and duration > 0),
        }

    try:
        return asyncio.run(_read())
    except Exception:
        return {"available": False}


def get_media_info():
    """带缓存地获取当前播放信息。"""
    now = time.time()
    with _media_lock:
        if now - _media_cache["ts"] < 2.0:
            return _media_cache["data"]
    if not MEDIA_AVAILABLE:
        return {"available": False}
    data = _fetch_media_sync()
    with _media_lock:
        _media_cache["data"] = data
        _media_cache["ts"] = time.time()
    return data


def seek_to(seconds):
    """跳转到指定秒数。返回是否成功发出命令（播放器不一定响应）。"""
    if not MEDIA_AVAILABLE:
        return False

    async def _do():
        mgr = await _MediaManager.request_async()
        session = mgr.get_current_session()
        if session is None:
            return False
        ticks = int(max(0.0, float(seconds)) * 10_000_000)  # 秒 -> 100ns ticks
        try:
            return bool(await session.try_change_playback_position_async(ticks))
        except Exception:
            return False

    try:
        return asyncio.run(_do())
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Windows 媒体按键（虚拟键码）
# ---------------------------------------------------------------------------
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

user32 = ctypes.windll.user32


def _press(vk):
    """模拟一次按键（按下+抬起），媒体键需要带 EXTENDEDKEY 标志。"""
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------------------
# 精确音量（可选）：优先 pycaw，失败则退化为音量键
# ---------------------------------------------------------------------------
_volume = None
try:  # pragma: no cover - 依赖可选
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    _dev = AudioUtilities.GetSpeakers()
    # 新版 pycaw 直接提供 EndpointVolume；旧版需要通过 Activate 获取
    if getattr(_dev, "EndpointVolume", None) is not None:
        _volume = _dev.EndpointVolume
    else:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL

        _iface = _dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        _volume = cast(_iface, POINTER(IAudioEndpointVolume))
except Exception:
    _volume = None

HAS_PRECISE_VOLUME = _volume is not None


def get_volume():
    if _volume is not None:
        try:
            return int(round(_volume.GetMasterVolumeLevelScalar() * 100))
        except Exception:
            return None
    return None


def set_volume(level):
    level = max(0, min(100, int(level)))
    if _volume is not None:
        _volume.SetMasterVolumeLevelScalar(level / 100.0, None)
        return
    # 退化方案：根据目标音量估算需要按几次音量键（每步约 2%）
    cur = get_volume()
    if cur is None:
        # 无法读取当前音量时，直接按一次对应方向的键
        _press(VK_VOLUME_UP if level >= 50 else VK_VOLUME_DOWN)
        return
    diff = level - cur
    key = VK_VOLUME_UP if diff > 0 else VK_VOLUME_DOWN
    for _ in range(max(1, abs(diff) // 2)):
        _press(key)


def volume_step(delta):
    if _volume is not None:
        cur = get_volume() or 0
        set_volume(cur + delta)
    else:
        key = VK_VOLUME_UP if delta > 0 else VK_VOLUME_DOWN
        for _ in range(max(1, abs(delta) // 2)):
            _press(key)


def toggle_mute():
    if _volume is not None:
        try:
            _volume.SetMute(not bool(_volume.GetMute()), None)
            return
        except Exception:
            pass
    _press(VK_VOLUME_MUTE)


def is_muted():
    if _volume is not None:
        try:
            return bool(_volume.GetMute())
        except Exception:
            return False
    return False


def do_action(action, value=None):
    if action == "prev":
        _press(VK_MEDIA_PREV_TRACK)
    elif action == "next":
        _press(VK_MEDIA_NEXT_TRACK)
    elif action == "play_pause":
        _press(VK_MEDIA_PLAY_PAUSE)
    elif action == "stop":
        _press(VK_MEDIA_STOP)
    elif action == "volume_up":
        volume_step(VOLUME_STEP)
    elif action == "volume_down":
        volume_step(-VOLUME_STEP)
    elif action == "mute":
        toggle_mute()
    elif action == "volume" and value is not None:
        set_volume(value)
    elif action == "seek" and value is not None:
        return seek_to(value)
    else:
        return False
    return True


# ---------------------------------------------------------------------------
# 获取局域网 IP
# ---------------------------------------------------------------------------
def get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            html = HTML.replace("__HAS_PRECISE_VOLUME__",
                                "true" if HAS_PRECISE_VOLUME else "false")
            html = html.replace("__MEDIA_AVAILABLE__",
                                "true" if MEDIA_AVAILABLE else "false")
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/api/status":
            self._send(200, json.dumps({
                "ok": True,
                "volume": get_volume(),
                "muted": is_muted(),
                "precise": HAS_PRECISE_VOLUME,
            }, ensure_ascii=False))
        elif self.path == "/api/nowplaying":
            self._send(200, json.dumps(get_media_info(), ensure_ascii=False))
        else:
            self._send(404, '{"ok":false,"error":"not found"}')

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = {}
        ok = do_action(data.get("action", ""), data.get("value"))
        self._send(200, json.dumps({
            "ok": ok,
            "volume": get_volume(),
            "muted": is_muted(),
            "precise": HAS_PRECISE_VOLUME,
        }, ensure_ascii=False))

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def write_address_file(ip):
    """开机无窗口运行时，把访问地址写到脚本同目录，方便随时查看。"""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "phone-address.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("手机连接同一个 WiFi 后，用浏览器打开下面地址：\n\n")
            f.write("    http://%s:%d\n\n" % (ip, PORT))
            f.write("（如果换了网络，重启服务后这个文件会自动更新为新地址）\n")
    except Exception:
        pass


def main():
    ip = get_lan_ip()
    write_address_file(ip)
    print("=" * 56)
    print("  电脑媒体遥控器已启动")
    print("=" * 56)
    print("  手机访问：  http://%s:%d" % (ip, PORT))
    print("  电脑本机：  http://localhost:%d" % PORT)
    print("  地址也已写入同目录的 phone-address.txt")
    print("  （确保手机和电脑在同一个 WiFi 下）")
    print("  音量模式：  %s" % ("精确控制 (pycaw)" if HAS_PRECISE_VOLUME
                              else "音量键 +/- 调节（可选装 pycaw 获得滑块）"))
    print("  歌曲信息：  %s" % ("已启用（歌名/歌手/封面/取色背景）" if MEDIA_AVAILABLE
                              else "未启用"))
    print("  按 Ctrl+C 停止")
    print("=" * 56)
    with Server(("0.0.0.0", PORT), Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。")


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="theme-color" content="#0f1020">
<title>电脑遥控器</title>
<style>
  :root{
    --bg:#0f1020; --card:#1a1c34; --card2:#23264a; --ink:#f2f3ff;
    --sub:#9aa0c8; --accent:#7c8bff; --accent2:#59e0c8; --danger:#ff6b81;
    --c1:#2a2d5e; --c2:#0f1020; --c3:#1a1c34;
  }
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;min-height:100%}
  body{
    background:linear-gradient(165deg,var(--c1) 0%,var(--c2) 55%,var(--c3) 100%);
    background-attachment:fixed;
    color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;
    display:flex; flex-direction:column; align-items:center; min-height:100vh; padding:20px 16px 32px;
  }
  /* 切歌入场动效 */
  @keyframes npIn{from{opacity:.25;transform:translateY(8px) scale(.98)}to{opacity:1;transform:none}}
  .np.refresh > *{animation:npIn .6s cubic-bezier(.2,.8,.2,1)}
  /* 正在播放 */
  .np{display:flex;align-items:center;gap:16px}
  .np-cover{width:76px;height:76px;flex:0 0 76px;border-radius:14px;object-fit:cover;
    background:rgba(255,255,255,.08);box-shadow:0 8px 20px rgba(0,0,0,.35)}
  .np-cover.placeholder{display:flex;align-items:center;justify-content:center}
  .np-cover.placeholder svg{width:34px;height:34px;fill:rgba(255,255,255,.25)}
  .np-meta{min-width:0;flex:1}
  .np-title{font-size:17px;font-weight:700;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .np-artist{font-size:13px;color:var(--sub);margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .np-badge{display:inline-flex;align-items:center;gap:5px;font-size:11px;color:var(--accent2);
    margin-top:9px;padding:3px 9px;border-radius:999px;background:rgba(89,224,200,.12)}
  .np-badge i{width:5px;height:5px;border-radius:50%;background:var(--accent2)}
  .np-badge.paused{color:var(--sub);background:rgba(255,255,255,.08)}
  .np-badge.paused i{background:var(--sub)}
  /* 进度条 */
  .np-progress{margin-top:14px;display:none}
  .np-progress.show{display:block}
  .np-times{display:flex;justify-content:space-between;font-size:11px;color:var(--sub);
    font-variant-numeric:tabular-nums;margin-bottom:6px}
  .seek{width:100%;height:6px;margin:0}
  .seek::-webkit-slider-thumb{width:16px;height:16px}
  .np-noseek{font-size:11px;color:var(--sub);margin-top:12px;opacity:.8}
  #viz{position:fixed;inset:0;width:100%;height:100%;z-index:0;pointer-events:none}
  .wrap{width:100%;max-width:420px;position:relative;z-index:1}
  header{display:flex;align-items:center;justify-content:space-between;margin:8px 2px 22px}
  h1{font-size:19px;margin:0;font-weight:700;letter-spacing:.5px}
  .status{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--sub)}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--danger);box-shadow:0 0 0 3px rgba(255,107,129,.15);transition:.25s}
  .dot.on{background:var(--accent2);box-shadow:0 0 0 3px rgba(89,224,200,.18)}
  .card{background:rgba(22,24,46,.42);backdrop-filter:blur(22px) saturate(160%);-webkit-backdrop-filter:blur(22px) saturate(160%);
    border:1px solid rgba(255,255,255,.14);
    border-radius:22px;padding:22px 18px;margin-bottom:16px;box-shadow:0 18px 40px rgba(0,0,0,.28),inset 0 1px 0 rgba(255,255,255,.10)}
  .label{font-size:12px;color:var(--sub);text-transform:uppercase;letter-spacing:1.4px;margin:0 0 16px 4px}
  .transport{display:grid;grid-template-columns:1fr 1.35fr 1fr;gap:14px;align-items:center}
  button{font:inherit;color:var(--ink);border:0;cursor:pointer;background:none;transition:transform .08s ease,filter .15s}
  button:active{transform:scale(.94);filter:brightness(1.15)}
  .tbtn{height:74px;border-radius:18px;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.07);
    display:flex;align-items:center;justify-content:center}
  .tbtn svg{width:30px;height:30px;fill:var(--ink)}
  .play{height:88px;border-radius:22px;background:linear-gradient(145deg,var(--accent),#5b6ae8);
    box-shadow:0 10px 26px rgba(124,139,255,.38)}
  .play svg{width:38px;height:38px;fill:#fff}
  .subrow{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}
  .sbtn{height:50px;border-radius:14px;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.07);
    display:flex;align-items:center;justify-content:center;gap:8px;font-size:14px;color:var(--sub)}
  .sbtn svg{width:18px;height:18px;fill:var(--sub)}
  /* 音量 */
  .vol-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px}
  .vol-val{font-size:26px;font-weight:700;font-variant-numeric:tabular-nums}
  .vol-val small{font-size:13px;color:var(--sub);font-weight:500}
  .mute{width:42px;height:42px;border-radius:12px;background:rgba(255,255,255,.05);
    border:1px solid rgba(255,255,255,.07);display:flex;align-items:center;justify-content:center}
  .mute svg{width:20px;height:20px;fill:var(--sub)}
  .mute.active svg{fill:var(--danger)}
  .vol-ctrl{display:flex;align-items:center;gap:14px}
  .vbtn{width:52px;height:52px;flex:0 0 52px;border-radius:14px;background:rgba(255,255,255,.05);
    border:1px solid rgba(255,255,255,.07);display:flex;align-items:center;justify-content:center}
  .vbtn svg{width:22px;height:22px;fill:var(--ink)}
  input[type=range]{-webkit-appearance:none;appearance:none;flex:1;height:8px;border-radius:8px;
    background:linear-gradient(90deg,var(--accent) var(--p,50%),rgba(255,255,255,.12) var(--p,50%));outline:none}
  input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:26px;height:26px;border-radius:50%;
    background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.4);cursor:pointer}
  input[type=range]::-moz-range-thumb{width:26px;height:26px;border-radius:50%;background:#fff;border:0;cursor:pointer}
  .hint{font-size:12px;color:var(--sub);margin:12px 2px 0;line-height:1.6}
  .toast{position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);background:#2b2e55;
    color:#fff;padding:10px 18px;border-radius:999px;font-size:13px;opacity:0;pointer-events:none;
    transition:.25s;box-shadow:0 8px 24px rgba(0,0,0,.35)}
  .toast.show{opacity:1;transform:translate(-50%,0)}
  footer{text-align:center;color:#666c94;font-size:11px;margin-top:6px;line-height:1.7}
</style>
</head>
<body>
<canvas id="viz" aria-hidden="true"></canvas>
<div class="wrap">
  <header>
    <h1>电脑遥控器</h1>
    <div class="status"><span class="dot" id="dot"></span><span id="statusText">连接中</span></div>
  </header>

  <div class="card" id="npCard" style="display:none">
    <div class="np">
      <img class="np-cover placeholder" id="npCover" alt="封面"
           src="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath fill='%23ffffff40' d='M12 3v10.55A4 4 0 1 0 14 17V7h4V3z'/%3E%3C/svg%3E">
      <div class="np-meta">
        <div class="np-title" id="npTitle">未在播放</div>
        <div class="np-artist" id="npArtist">开始播放后这里会显示歌曲信息</div>
        <span class="np-badge paused" id="npBadge"><i></i><span id="npBadgeText">暂停</span></span>
      </div>
    </div>
    <div class="np-progress" id="npProgress">
      <div class="np-times"><span id="npCur">0:00</span><span id="npDur">0:00</span></div>
      <input type="range" class="seek" id="seek" min="0" max="1000" value="0">
    </div>
    <div class="np-noseek" id="npNoseek" style="display:none">该播放器未提供播放进度</div>
  </div>

  <div class="card">
    <p class="label">播放控制</p>
    <div class="transport">
      <button class="tbtn" data-action="prev" aria-label="上一曲">
        <svg viewBox="0 0 24 24"><path d="M6 6h2v12H6zm3.5 6 8.5-6v12z"/></svg>
      </button>
      <button class="tbtn play" data-action="play_pause" aria-label="播放/暂停">
        <svg viewBox="0 0 24 24" id="playIcon"><path d="M8 5v14l11-7z"/></svg>
      </button>
      <button class="tbtn" data-action="next" aria-label="下一曲">
        <svg viewBox="0 0 24 24"><path d="M16 6h2v12h-2zM6 18l8.5-6L6 6z"/></svg>
      </button>
    </div>
    <div class="subrow">
      <button class="sbtn" data-action="stop">
        <svg viewBox="0 0 24 24"><path d="M6 6h12v12H6z"/></svg> 停止
      </button>
      <button class="sbtn" data-action="mute" id="muteBtn">
        <svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3a4.5 4.5 0 0 0-2.5-4v8a4.5 4.5 0 0 0 2.5-4z"/></svg> 静音
      </button>
    </div>
  </div>

  <div class="card">
    <p class="label">音量</p>
    <div class="vol-top">
      <div class="vol-val"><span id="volNum">--</span><small>%</small></div>
      <button class="mute" data-action="mute" id="muteIcon" aria-label="静音">
        <svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3a4.5 4.5 0 0 0-2.5-4v8a4.5 4.5 0 0 0 2.5-4z"/></svg>
      </button>
    </div>
    <div class="vol-ctrl">
      <button class="vbtn" data-action="volume_down" aria-label="减小音量">
        <svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3z"/></svg>
      </button>
      <input type="range" id="slider" min="0" max="100" value="50" style="display:none">
      <button class="vbtn" data-action="volume_up" aria-label="增大音量">
        <svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3a4.5 4.5 0 0 0-2.5-4v8a4.5 4.5 0 0 0 2.5-4zM14 3.2v2.1a7 7 0 0 1 0 13.4v2.1a9 9 0 0 0 0-17.6z"/></svg>
      </button>
    </div>
    <p class="hint" id="volHint"></p>
  </div>

  <footer>
    手机与电脑需连接同一个 WiFi<br>保持电脑上的服务窗口开启即可遥控
  </footer>
</div>
<div class="toast" id="toast">已发送</div>

<script>
const PRECISE = __HAS_PRECISE_VOLUME__;
const MEDIA_AVAILABLE = __MEDIA_AVAILABLE__;
const slider = document.getElementById('slider');
const volNum = document.getElementById('volNum');
const dot = document.getElementById('dot');
const statusText = document.getElementById('statusText');
const toast = document.getElementById('toast');
const npCard = document.getElementById('npCard');
const npCover = document.getElementById('npCover');
const npTitle = document.getElementById('npTitle');
const npArtist = document.getElementById('npArtist');
const npBadge = document.getElementById('npBadge');
const npBadgeText = document.getElementById('npBadgeText');
const npProgress = document.getElementById('npProgress');
const seek = document.getElementById('seek');
const npCur = document.getElementById('npCur');
const npDur = document.getElementById('npDur');
const npNoseek = document.getElementById('npNoseek');
let playing = false;
let toastTimer;
let lastCover = null;   // 上一张封面 dataURL，用于避免重复取色
let lastTitle = '';
const VIZ_ENABLED = true;   // 背景频谱动画开关
// 主题色调：cur 是当前显示值，target 是封面取到的目标值，逐帧缓动过渡
let themeCur = {h:0.65, s:0.62, l:0.55};
let themeTarget = {h:0.65, s:0.62, l:0.55};
let themeRaf = 0;
let vizH = 0.65, vizS = 0.62, vizL = 0.55;  // 频谱色调（= themeCur，供动画帧读取）
let seeking = false;    // 正在拖动进度条
let seekVal = 0;
let progDuration = 0;

if (PRECISE) {
  slider.style.display = 'block';
  document.getElementById('volHint').textContent = '拖动滑块可精确设置音量';
} else {
  document.getElementById('volHint').textContent = '当前为音量键模式：用 +/- 按钮调节（每步约 2%）。安装 pycaw 后可显示滑块。';
}

function showToast(msg){
  toast.textContent = msg; toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>toast.classList.remove('show'), 900);
}

function paintVolume(v){
  if (v === null || v === undefined) return;
  volNum.textContent = v;
  slider.value = v;
  slider.style.setProperty('--p', v + '%');
}

function paintStatus(ok, muted){
  dot.classList.toggle('on', ok);
  statusText.textContent = ok ? '在线' : '离线';
  document.getElementById('muteBtn').classList.toggle('active', !!muted);
  document.getElementById('muteIcon').classList.toggle('active', !!muted);
}

async function send(action, value){
  try{
    const body = {action:action};
    if (value !== undefined) body.value = value;
    const r = await fetch('/api/cmd', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d = await r.json();
    paintStatus(d.ok !== false, d.muted); paintVolume(d.volume);
    // 控制后立刻刷新一次播放状态/歌曲，体验更跟手
    if (action !== 'volume') pollNowPlaying();
  }catch(e){ paintStatus(false); }
}

/* ---------- 正在播放 + 封面取色 ---------- */
function rgbToHsl(r,g,b){
  r/=255; g/=255; b/=255;
  const mx=Math.max(r,g,b), mn=Math.min(r,g,b); let h=0,s=0,l=(mx+mn)/2;
  if(mx!==mn){
    const d=mx-mn;
    s = l>0.5 ? d/(2-mx-mn) : d/(mx+mn);
    switch(mx){
      case r: h=((g-b)/d+(g<b?6:0)); break;
      case g: h=((b-r)/d+2); break;
      default:h=((r-g)/d+4);
    }
    h/=6;
  }
  return [h,s,l];
}
function hslToCss(h,s,l,a){ return 'hsla('+Math.round(h*360)+','+Math.round(s*100)+'%,'+Math.round(l*100)+'%,'+(a||1)+')'; }

function colorFromCover(dataUrl){
  const img = new Image();
  img.onload = ()=>{
    try{
      const c = document.createElement('canvas');
      c.width=32; c.height=32;
      const ctx=c.getContext('2d');
      ctx.drawImage(img,0,0,32,32);
      const px=ctx.getImageData(0,0,32,32).data;
      // 统计饱和度足够、亮度适中的像素，取平均色相，避免取到黑边/白边
      let sr=0,sg=0,sb=0,n=0;
      for(let i=0;i<px.length;i+=4){
        const r=px[i],g=px[i+1],b=px[i+2];
        const [h,s,l]=rgbToHsl(r,g,b);
        if(s>0.18 && l>0.15 && l<0.85){ sr+=r; sg+=g; sb+=b; n++; }
      }
      if(n===0){ sr=0;sg=0;sb=0;n=1; }
      let [h,s,l]=rgbToHsl(sr/n,sg/n,sb/n);
      s=Math.min(0.72, Math.max(0.34, s));   // 收敛饱和度，保证文字可读
      l=Math.min(0.30, Math.max(0.14, l));
      // 不直接改 CSS 变量（那样会瞬间跳色），而是设为目标色，交给动画帧缓动过渡
      themeTarget = {h, s, l};
      startThemeTween();
    }catch(e){}
  };
  img.src = dataUrl;
}

// 色相按最短路径插值，避免从红到紫绕一大圈经过绿
function lerpHue(a, b, t){
  let d = ((b - a) % 1 + 1.5) % 1 - 0.5;   // 归一到 [-0.5, 0.5)
  return (a + d * t + 1) % 1;
}

// 把一组主题色写入背景渐变变量 + 频谱色变量
function paintTheme(t){
  const root = document.documentElement.style;
  root.setProperty('--c1', hslToCss(t.h, t.s, Math.min(0.40, t.l+0.10)));
  root.setProperty('--c2', hslToCss((t.h+0.04)%1, t.s*0.9, Math.max(0.06, t.l-0.04)));
  root.setProperty('--c3', hslToCss((t.h+0.92)%1, t.s*0.8, Math.min(0.42, t.l+0.02)));
  root.setProperty('--accent', hslToCss(t.h, Math.max(0.55,t.s), Math.min(0.68, t.l+0.34)));
  vizH=t.h; vizS=t.s; vizL=t.l;  // 频谱与背景同步变色
}

// 逐帧缓动：从当前色平滑过渡到目标色（约 1.1 秒，easeInOutCubic）
function startThemeTween(){
  if(themeRaf) cancelAnimationFrame(themeRaf);
  const from = {h:themeCur.h, s:themeCur.s, l:themeCur.l};
  let t0 = null;
  const DUR = 1100;
  function step(ts){
    if(t0===null) t0 = ts;
    let p = Math.min(1, (ts - t0)/DUR);
    const e = p<0.5 ? 4*p*p*p : 1-Math.pow(-2*p+2,3)/2;
    themeCur = {
      h: lerpHue(from.h, themeTarget.h, e),
      s: from.s + (themeTarget.s - from.s)*e,
      l: from.l + (themeTarget.l - from.l)*e,
    };
    paintTheme(themeCur);
    if(p<1) themeRaf = requestAnimationFrame(step);
    else { themeRaf = 0; themeCur = {h:themeTarget.h, s:themeTarget.s, l:themeTarget.l}; paintTheme(themeCur); }
  }
  themeRaf = requestAnimationFrame(step);
}

function fmtTime(sec){
  sec = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(sec/60), s = sec%60;
  return m + ':' + (s<10 ? '0' : '') + s;
}

function renderProgress(cur, dur){
  if(!dur || dur<=0){ return; }
  npCur.textContent = fmtTime(cur);
  npDur.textContent = fmtTime(dur);
  const pct = Math.max(0, Math.min(1, cur/dur));
  seek.value = Math.round(pct*1000);
  seek.style.setProperty('--p', (pct*100)+'%');
}

function paintNowPlaying(d){
  if(!d || !d.available){ npCard.style.display='none'; return; }
  npCard.style.display='block';
  if(d.title!==lastTitle){
    npTitle.textContent = d.title || '未知歌曲';
    npArtist.textContent = d.artist ? (d.album ? d.artist+' · '+d.album : d.artist) : (d.album || '');
    lastTitle = d.title;
    // 重放入场动效：移除 class -> 强制回流 -> 重新加上
    const npEl = npCard.querySelector('.np');
    if(npEl){ npEl.classList.remove('refresh'); void npEl.offsetWidth; npEl.classList.add('refresh'); }
  }
  npBadge.classList.toggle('paused', !d.playing);
  npBadgeText.textContent = d.playing ? '正在播放' : '已暂停';
  playing = !!d.playing;
  document.getElementById('playIcon').innerHTML = playing
    ? '<path d="M6 5h4v14H6zm8 0h4v14h-4z"/>'
    : '<path d="M8 5v14l11-7z"/>';
  if(d.cover && d.cover!==lastCover){
    lastCover = d.cover;
    npCover.src = d.cover;
    npCover.classList.remove('placeholder');
    colorFromCover(d.cover);
  } else if(!d.cover){
    lastCover = null;
  }
  // 进度：播放器上报时长才显示进度条
  progDuration = d.duration || 0;
  if(progDuration > 0){
    npProgress.classList.add('show');
    npNoSeek.style.display = 'none';
    if(!seeking) renderProgress(d.position || 0, progDuration);
  } else {
    npProgress.classList.remove('show');
    npNoSeek.style.display = 'block';   // 网易云等不支持进度的播放器
  }
}

async function pollNowPlaying(){
  if(!MEDIA_AVAILABLE) return;
  try{
    const r = await fetch('/api/nowplaying');
    paintNowPlaying(await r.json());
  }catch(e){}
}

// 普通按钮：点击触发
document.querySelectorAll('[data-action]').forEach(btn=>{
  const a = btn.dataset.action;
  if (a === 'volume_up' || a === 'volume_down') return; // 音量按钮单独处理长按
  btn.addEventListener('click', ()=>{
    send(a);
    showToast(a==='play_pause' ? '播放/暂停' :
              a==='next' ? '下一曲' : a==='prev' ? '上一曲' :
              a==='stop' ? '停止' : a==='mute' ? '静音' : a.replace('_',' '));
  });
});

// 音量按钮：单击一次 +1%；按住超过 450ms 后每 120ms 连续增加
function bindHoldVolume(btn){
  const action = btn.dataset.action;
  let delayTimer = null, repeatTimer = null;
  const fire = ()=>send(action);
  const start = (e)=>{
    e.preventDefault();
    fire();                                   // 立即响应一下
    delayTimer = setTimeout(()=>{             // 长按后进入连发
      repeatTimer = setInterval(fire, 120);
    }, 450);
  };
  const stop = ()=>{
    clearTimeout(delayTimer);
    clearInterval(repeatTimer);
    delayTimer = repeatTimer = null;
  };
  btn.addEventListener('pointerdown', start);
  ['pointerup','pointerleave','pointercancel','pointerout'].forEach(
    ev=>btn.addEventListener(ev, stop));
}
document.querySelectorAll('[data-action="volume_up"],[data-action="volume_down"]')
  .forEach(bindHoldVolume);

let slideTimer;
slider.addEventListener('input', ()=>{
  paintVolume(Number(slider.value));
  clearTimeout(slideTimer);
});
slider.addEventListener('change', ()=>{
  send('volume', Number(slider.value));
});

// 进度条：拖动时本地预览，松手后跳转
seek.addEventListener('input', ()=>{
  seeking = true;
  seekVal = Number(seek.value)/1000 * progDuration;
  renderProgress(seekVal, progDuration);
});
seek.addEventListener('change', ()=>{
  seeking = false;
  send('seek', Number(seekVal.toFixed(2)));
  showToast('已跳转到 ' + fmtTime(seekVal));
});

// 本地平滑推进度：播放时每 250ms 自增，轮询时由服务端校准
setInterval(()=>{
  if(seeking || !playing || progDuration<=0) return;
  const cur = Math.min(progDuration, Number(seek.value)/1000*progDuration + 0.25);
  renderProgress(cur, progDuration);
}, 250);

async function ping(){
  try{
    const r = await fetch('/api/status'); const d = await r.json();
    paintStatus(true, d.muted); paintVolume(d.volume);
  }catch(e){ paintStatus(false); }
}
ping();
pollNowPlaying();
setInterval(ping, 5000);
setInterval(pollNowPlaying, 2500);

// ===== 背景频谱动画 =====
// 浏览器无法读取系统音频数据，这里用算法模拟律动：
// 播放时柱状跳动、暂停时平滑归零；色调跟随封面取色。
(function(){
  const cv = document.getElementById('viz');
  if(!cv || !VIZ_ENABLED) return;
  const ctx = cv.getContext('2d');
  const N = 56;                              // 柱子数量
  const disp = new Array(N).fill(0);         // 当前显示高度(平滑用)
  const phase = Array.from({length:N}, ()=>Math.random()*Math.PI*2);
  let W=0, H=0, dpr=1, t=0, raf=0, running=false;

  function resize(){
    dpr = Math.min(2, window.devicePixelRatio||1);
    W = window.innerWidth; H = window.innerHeight;
    cv.width = Math.floor(W*dpr); cv.height = Math.floor(H*dpr);
    cv.style.width = W+'px'; cv.style.height = H+'px';
    ctx.setTransform(dpr,0,0,dpr,0,0);
  }
  window.addEventListener('resize', resize, {passive:true});
  resize();

  function frame(){
    ctx.clearRect(0,0,W,H);
    t += playing ? 0.05 : 0.014;
    const barW = W/N;
    const amp = playing ? H*0.42 : H*0.05;   // 播放幅度大，暂停幅度小
    for(let i=0;i<N;i++){
      const x = (i+0.5)/N;
      const env = Math.pow(Math.sin(x*Math.PI), 1.25);   // 中间高两边低的包络
      const wave = Math.sin(t*1.7+phase[i])*0.45
                 + Math.sin(t*3.3+i*0.42)*0.30
                 + Math.sin(t*0.9+phase[i]*1.6)*0.25;
      const target = (0.25 + 0.35*(wave*0.5+0.5)) * env;
      // 平滑跟随，避免跳变
      const speed = playing ? 0.20 : 0.06;
      disp[i] += (target - disp[i]) * speed;
      const bh = Math.max(1.5, disp[i]*amp);
      const bw = Math.max(1.5, barW*0.55);
      const bx = i*barW + (barW-bw)/2;
      const y = H - bh;
      const g = ctx.createLinearGradient(0, H, 0, y);
      g.addColorStop(0, hslToCss(vizH, vizS, vizL, 0.02));
      g.addColorStop(0.6, hslToCss(vizH, vizS, vizL+0.06, 0.18));
      g.addColorStop(1, hslToCss(vizH, Math.min(0.9,vizS+0.12), Math.min(0.72,vizL+0.28), 0.42));
      ctx.fillStyle = g;
      const r = Math.min(bw/2, 5);
      ctx.beginPath();
      ctx.moveTo(bx, H);
      ctx.lineTo(bx, y+r);
      ctx.quadraticCurveTo(bx, y, bx+r, y);
      ctx.lineTo(bx+bw-r, y);
      ctx.quadraticCurveTo(bx+bw, y, bx+bw, y+r);
      ctx.lineTo(bx+bw, H);
      ctx.closePath();
      ctx.fill();
    }
    raf = requestAnimationFrame(frame);
  }

  function start(){ if(!running){ running=true; frame(); } }
  // 页面不可见时暂停动画，省电
  document.addEventListener('visibilitychange', ()=>{
    if(document.hidden){ cancelAnimationFrame(raf); running=false; }
    else start();
  });
  paintTheme(themeCur);  // 初始主题色（频谱与背景同步）
  start();
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
