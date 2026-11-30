"""Browser terminal on a Hugging Face Gradio-SDK Space (free CPU).

xterm.js in the browser <-> WebSocket <-> a real PTY running tmux/bash.
Password protected. Files persist on the private HF bucket mounted at /data.

ZeroGPU startup fix (same method as Huggingface-telegram-downloader/app.py):
1. a module-level no-op @spaces.GPU function, and
2. demo.launch(prevent_thread_lock=True) on an empty gr.Blocks(): the ZeroGPU
     "@spaces.GPU function detected" startup check only runs inside Gradio's launch().
Our routes are then attached to Gradio's own FastAPI app (demo.app).
"""
import asyncio
import base64
import fcntl
import hashlib
import hmac
import html
import inspect
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
from urllib.parse import parse_qs, urlparse

import gradio as gr
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

# ---------------- config ----------------
PASSWORD = os.environ.get("ACCESS_PASSWORD")  # Space -> Settings -> Secrets
if not PASSWORD:
    raise RuntimeError("Set the ACCESS_PASSWORD secret in your Space settings.")

# Persistent storage: private HF bucket mounted as a volume at /data
DATA = os.environ.get("PERSISTENT_STORAGE", "/data")
if not (os.path.isdir(DATA) and os.access(DATA, os.W_OK)):
    print(f"[warn] {DATA} is not mounted/writable -> falling back to ephemeral disk")
    DATA = os.path.join(os.path.expanduser("~"), "data")
print(f"[info] data dir: {DATA}", flush=True)
WORKDIR = f"{DATA}/workspace"   # shell starts here
SHELL_HOME = f"{DATA}/home"     # dotfiles, shell history, git config persist here

COOKIE = "space_auth"
SESSION_TTL = 86400 * 7
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "512")) * 1024 * 1024

# Login brute-force protection: max 5 failed attempts per IP per 60s window
LOGIN_WINDOW_SEC = 60
LOGIN_MAX_FAILS = 5
_LOGIN_FAILS: dict[str, list[float]] = {}

# ZeroGPU startup check: needs at least one @spaces.GPU function (never called).
# Harmless on CPU hardware; skipped if the `spaces` package isn't installed.
try:
    import spaces

    @spaces.GPU
    def _dummy_gpu():
        pass
except ImportError:
    pass

router = APIRouter()


# ---------------- auth helpers ----------------
def _sign_ts(ts: str) -> str:
    return hmac.new(
        PASSWORD.encode(), f"space-term-v2:{ts}".encode(), hashlib.sha256
    ).hexdigest()


def make_token() -> str:
    ts = str(int(time.time()))
    return f"{ts}.{_sign_ts(ts)}"


def verify_token(raw: str) -> bool:
    if not raw or "." not in raw:
        return False
    ts_str, sig = raw.split(".", 1)
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    age = time.time() - ts
    if age < -60 or age > SESSION_TTL:
        return False
    return hmac.compare_digest(sig, _sign_ts(ts_str))


def authed(cookies) -> bool:
    return verify_token(cookies.get(COOKIE, ""))


def is_https(request: Request) -> bool:
    xfp = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return xfp == "https" or request.url.scheme == "https"


def cookie_header(value: str, max_age: int, https: bool) -> str:
    base = f"{COOKIE}={value}; Max-Age={max_age}; Path=/; HttpOnly"
    if https:
        # SameSite=None + Partitioned (CHIPS) works inside huggingface.co iframes
        return f"{base}; Secure; SameSite=None; Partitioned"
    # Plain HTTP local/LAN dev fallback
    return f"{base}; SameSite=Lax"


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str) -> int:
    now = time.time()
    if len(_LOGIN_FAILS) > 500:
        for k in list(_LOGIN_FAILS.keys()):
            kept = [t for t in _LOGIN_FAILS[k] if now - t < LOGIN_WINDOW_SEC]
            if kept:
                _LOGIN_FAILS[k] = kept
            else:
                _LOGIN_FAILS.pop(k, None)
    recent = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
    _LOGIN_FAILS[ip] = recent
    if len(recent) >= LOGIN_MAX_FAILS:
        return max(1, int(LOGIN_WINDOW_SEC - (now - recent[0])))
    return 0


def record_login_fail(ip: str):
    _LOGIN_FAILS.setdefault(ip, []).append(time.time())


def clear_login_fails(ip: str):
    _LOGIN_FAILS.pop(ip, None)


# ---------------- installable web app (PWA) ----------------
# Public on purpose (no login): browsers fetch the manifest and icons without credentials.
ICON_192 = base64.b64decode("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")
ICON_512 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAIAAAB7GkOtAAAIuUlEQVR42u3dQU4jTbuEUZflWQ1qUiuBjbEUNgZrYmrJwoBVRpkR50x/6Q6gHY/f7L76lnXbTwD0OfsRAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAAAIAgAAAIAAACAAAAgCAAAAgAAAIAAACAIAAACAAAAgAgAAAIAAACAAAAgCAAAAgAADM7OJHMKOXj7fv/qfP13c/H+A3lnXb/RQCdl8JAAEw/TIACED39MsAcJ+/BM5f/wP/7wACwEzrrwGAAPSuvwYAAtC7/hoACEDv+msAcM2/Aupa/2v+aRC4ABAbQAAoW2QNAAGgujoyAAJA19d/pwAIAGgACAD1DZABEAB6v31rAAgATgFAAHCXAAKABgACQEsDZAAEAKcAIAA4BQABwCkACAAaAEzDfw/Aqj7Of1EAXACIFiAAaAAwCU9AxvQYnoPABYB6AS4AKmfUKQAuADQMEADKvj5rAEzBE5AB1TNwAWA3lQxcAFhPSQMXAEZTzEAA0AANgCCegKynqoEAIAMaAAKADMgAxPN3AHZTyUAA0AANgCaegAyopIELALupZCAAaIAGQDxPQDk8BwEuAKeAkgEuAKeApAEuAKeAkgECoAEaAHgCSuc5CHABOAWUDHABOAUkDXABOAWUDAQADdAA6OIJqJHnIMAF4BRQMnAB4BTQMxAANEAGoIEnoHaeg8AFgFPAKQAuAJwCSgYCgAZoAKTyBETygHoOAhcATgHABYBTAHAB4BQAAQANgDqegKgbUM9B4ALAKQAuAOgbUHcACADVX6JlgGaegKjeTc9BuADAKeAUwAUATgEQANAACOYJCAMamzRwAWA3nQLgAsCAOgXABYDddAogAKABGkAjT0AY0K6kgQsAu+kUwAXgAsCAOgVwAYDddAogAKABGkA4T0AYUEnDBQB20ymAAIAGaADxPAFhQCUNFwDYTSXDBQAGVNJwAYDddAogAKABGkAQT0AYUD3DBQCmU8YQABihAb5BgwDgFHAEgACgARoAAkBVAzwHgQDgFHAEgADgFAAEAKcAIABowIi8AiEAcGQDnAIgADgFAAFAAwABoKoBMgB/dfEjIIC/YgUXANYfEACsP3CXJyBMP7gAwPo/jb+jRgDAd38YhScgTD+4AMD6P4f3H1wA4Is/uACgZv19/UcAwPrDWDwBYfrBBQDW39d/XABg+q0/LgCw/tYfAQDrb/0J4gkI02/6cQGA9bf+uADA9Jt+XABg/a0/AgDW3/oTxBMQpt/04wIA62/9EQCw/tafeJ6AMP2mHxcAWH/rjwsATL/pxwUA1h8EAKw/BPEEhOk3/bgAwPpbf1wAYPrBBQDWHwQArD8E8QSE6Tf9uADA+oMLAOLX3/SDAOCLP5TyBIT1BxcAmH5wAYD1BwHA+lt/yOQJCNMPLgCw/uACwPSbfnABYP2tPwgA1t/6QxBPQJh+cAFg/a0/uACw/qYfBADTb/0hkycg62/9wQWA6Tf94ALA+lt/EACsv/WHTJ6ATL/pBxcA1t/6gwsA02/6wQWA9bf+IABYf+sPQTwBmX7TDy4ArL/1BxcApt/0gwsA62/9QQCw/tYfgngCMv2mH1wAWH/rDwKA9bf+EM8TkOk3/SAAmH7rDwKA6Tf9IABYf+vvV+zPRqZl3XY/BdPgE+736w+JAGAdfKr9fv1paeGfgVoHn2e/Xz8ZFwA+A6bf79cfHhcA1sEH2O/XT0kAwPpDJk9AvviYfr9ff5xcAODjCk38P4L5emj6wQUA1h8EAKw/xPMENITp3n9MP7gA8MUfEACsPzAVT0CYfnABgPUHFwCYfnABYP0BAcD6A0E8AWH6wQWAwbX+4AJAhwAXANYfEABy99f6QyFPQMJj+sEFQN8WW38QAPQGqOM/Cj+cf/hvA5j+4F+ubye4APzR99ECBEADrL8vtn5KCED5Z8Dnyrr5+SAAjZ8Enysb5yeDADR+HnyuLJ2fCbf8K6A5PPyvR3yoUn+zph8BMBY+VIAAKIHdBwQAgB/5S2AAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAAAfAjABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAAAQAAAEAQAAAEAAABAAAAQBAAAAQAAAEAAABAEAAABAAAAQAAAEAQAAAEAAABAEAAAAQAAAEAQAAAEAAABACAFF9J34Wck29ExwAAAABJRU5ErkJggg==")
MANIFEST = {
    "name": "Web Terminal",
    "short_name": "Terminal",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#000000",
    "theme_color": "#000000",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}
SW_JS = (
    "self.addEventListener('install', () => self.skipWaiting());\n"
    "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
    "self.addEventListener('fetch', () => {});\n"
)


@router.get("/manifest.webmanifest")
async def manifest():
    return Response(json.dumps(MANIFEST), media_type="application/manifest+json")


@router.get("/icon-192.png")
async def icon192():
    return Response(ICON_192, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/icon-512.png")
async def icon512():
    return Response(ICON_512, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/sw.js")
async def service_worker():
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


# ---------------- login / logout / auth check ----------------
LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Login</title>
<link rel=manifest href=/manifest.webmanifest>
<meta name=theme-color content="#000000">
<link rel=icon type=image/png href=/icon-192.png>
<body style="font-family:sans-serif;background:#111;color:#eee;display:grid;place-items:center;height:100vh;margin:0">
<form method=post action=/_login style="background:#1c1c1c;padding:24px;border-radius:10px;min-width:260px">
<h3 style="margin-top:0">Access password</h3>
<input type=password name=password autofocus style="padding:8px;width:100%;box-sizing:border-box;background:#000;color:#fff;border:1px solid #444;border-radius:6px">
<button style="margin-top:10px;padding:8px 14px;width:100%;background:#2a7;color:#fff;border:0;border-radius:6px;cursor:pointer">Enter</button>
<p style="color:#f66;min-height:1.2em;margin-bottom:0">__MSG__</p>
<p id=n style="font-size:13px;color:#999"></p>
</form>
<script>
if (window.top !== window.self) {
  document.getElementById('n').innerHTML =
    'Embedded view detected. If login does not work here, <a style="color:#6cf" href="' + location.href +
    '" target="_blank">open the Space in its own tab</a>.';
}
</script></body>"""


def login_html(msg: str = "") -> str:
    return LOGIN_HTML.replace("__MSG__", html.escape(msg))


@router.get("/_login")
async def login_page():
    return HTMLResponse(login_html())


@router.post("/_login")
async def login(request: Request):
    ip = client_ip(request)
    wait_s = check_rate_limit(ip)
    if wait_s:
        return HTMLResponse(
            login_html(f"Too many attempts. Try again in {wait_s}s."),
            status_code=429,
            headers={"Retry-After": str(wait_s)},
        )

    form = parse_qs((await request.body()).decode(errors="replace"))
    given = form.get("password", [""])[0]
    if hmac.compare_digest(given, PASSWORD):
        clear_login_fails(ip)
        resp = RedirectResponse("/", status_code=303)
        resp.headers.append("set-cookie", cookie_header(make_token(), SESSION_TTL, is_https(request)))
        return resp

    record_login_fail(ip)
    await asyncio.sleep(1.0)
    return HTMLResponse(login_html("Wrong password"), status_code=401)


@router.post("/_logout")
async def logout(request: Request):
    resp = JSONResponse({"ok": True})
    resp.headers.append("set-cookie", cookie_header("", 0, is_https(request)))
    return resp


@router.get("/_auth")
async def auth_check(request: Request):
    if authed(request.cookies):
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False}, status_code=401)


# ---------------- file transfer (scoped to WORKDIR) ----------------
def _resolve_workdir_path(rel: str = "") -> str:
    os.makedirs(WORKDIR, exist_ok=True)
    base = os.path.realpath(WORKDIR)
    cleaned = rel.lstrip("/\\")
    target = os.path.realpath(os.path.join(base, cleaned))
    if os.path.commonpath([base, target]) != base:
        raise ValueError("Path escapes workspace")
    return target


@router.get("/_files")
async def list_files(request: Request, dir: str = ""):
    if not authed(request.cookies):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        target = _resolve_workdir_path(dir)
        if not os.path.isdir(target):
            return JSONResponse({"error": "not a directory"}, status_code=404)
        base = os.path.realpath(WORKDIR)
        rel_dir = os.path.relpath(target, base)
        if rel_dir == ".":
            rel_dir = ""
        entries = []
        with os.scandir(target) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                    entries.append({
                        "name": e.name,
                        "is_dir": e.is_dir(follow_symlinks=False),
                        "size": st.st_size,
                        "rel": f"{rel_dir}/{e.name}".lstrip("/"),
                    })
                except OSError:
                    continue
        entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        return JSONResponse({"dir": rel_dir, "entries": entries})
    except ValueError:
        return JSONResponse({"error": "invalid path"}, status_code=400)


@router.post("/_upload")
async def upload_file(request: Request, name: str = "", dir: str = ""):
    if not authed(request.cookies):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    safe_name = os.path.basename(name.strip().replace("\\", "/"))
    if not safe_name or safe_name in (".", ".."):
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    try:
        dest_dir = _resolve_workdir_path(dir)
        if not os.path.isdir(dest_dir):
            return JSONResponse({"error": "target directory not found"}, status_code=404)
        dest = _resolve_workdir_path(os.path.join(dir, safe_name))
    except ValueError:
        return JSONResponse({"error": "invalid path"}, status_code=400)

    written = 0
    fd, tmp_path = tempfile.mkstemp(prefix=".upload-", dir=dest_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise OverflowError("file too large")
                f.write(chunk)
        os.replace(tmp_path, dest)
    except OverflowError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return JSONResponse({"error": f"file exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit"}, status_code=413)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return JSONResponse({"error": "upload failed"}, status_code=500)

    rel = os.path.relpath(dest, os.path.realpath(WORKDIR))
    return JSONResponse({"ok": True, "path": rel, "size": written})


@router.get("/_download")
async def download_file(request: Request, path: str = ""):
    if not authed(request.cookies):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        target = _resolve_workdir_path(path)
    except ValueError:
        return JSONResponse({"error": "invalid path"}, status_code=400)
    if not os.path.isfile(target):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(target, filename=os.path.basename(target))


# ---------------- terminal ----------------
TERM_HTML = r"""<!doctype html>
<meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover,interactive-widget=resizes-content">
<title>Terminal</title>
<link rel=manifest href=/manifest.webmanifest>
<meta name=theme-color content="#000000">
<link rel=icon type=image/png href=/icon-192.png>
<link rel=stylesheet href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css" crossorigin="anonymous">
<style>
  html,body{margin:0;background:#000;overscroll-behavior:none;color:#eee;font-family:system-ui,sans-serif}
  body{position:fixed;left:0;right:0;top:0;height:100dvh;display:flex;flex-direction:column;overflow:hidden}
  #wrap{position:relative;flex:1;min-height:0;display:flex}
  #t{flex:1;min-height:0;padding:2px 4px}
  #t, #t *{touch-action:none}
  #status{position:absolute;top:6px;right:8px;z-index:20;display:flex;align-items:center;gap:6px;
          padding:3px 8px;border-radius:999px;background:rgba(24,24,24,.82);font:11px monospace;
          color:#ddd;pointer-events:none;transition:opacity .3s}
  #status.idle{opacity:.35}
  #dot{width:8px;height:8px;border-radius:50%;background:#d90}
  #dot.ok{background:#2c7}
  #dot.err{background:#e44}
  #toast{position:absolute;bottom:10px;left:50%;transform:translateX(-50%);z-index:25;
         padding:6px 12px;border-radius:6px;background:rgba(30,30,30,.92);border:1px solid #444;
         font:12px monospace;color:#fff;opacity:0;pointer-events:none;transition:opacity .2s}
  #toast.show{opacity:1}
  #drop{position:absolute;inset:0;z-index:30;display:none;place-items:center;
        background:rgba(0,0,0,.72);border:2px dashed #2a7;font:16px monospace;color:#8fb}
  #drop.show{display:grid}
  #searchbar{display:none;gap:4px;padding:4px 6px;background:#1b1b1b;border-bottom:1px solid #333;align-items:center}
  #searchbar.open{display:flex}
  #searchbar input{flex:1;min-width:0;padding:6px 8px;background:#000;color:#fff;border:1px solid #444;border-radius:5px;font:13px monospace}
  #searchbar button{padding:6px 10px;background:#333;color:#fff;border:0;border-radius:5px;font:13px monospace;cursor:pointer}
  #files{position:fixed;inset:0;z-index:40;display:none;background:rgba(0,0,0,.7);place-items:center}
  #files.open{display:grid}
  #fbox{width:min(92vw,460px);max-height:78vh;background:#1a1a1a;border:1px solid #333;border-radius:10px;
        display:flex;flex-direction:column;overflow:hidden}
  #fhead{display:flex;gap:6px;align-items:center;padding:8px 10px;background:#222;border-bottom:1px solid #333}
  #fpath{flex:1;font:12px monospace;color:#aaa;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  #fhead button,#fhead label{padding:6px 10px;background:#3a3a3a;color:#fff;border:0;border-radius:5px;font:12px monospace;cursor:pointer}
  #fhead label{background:#2a7}
  #flist{flex:1;overflow:auto;padding:4px 0}
  .frow{display:flex;align-items:center;justify-content:space-between;padding:8px 12px;border-bottom:1px solid #262626;
        font:13px monospace;color:#eee;text-decoration:none;cursor:pointer}
  .frow:hover{background:#262626}
  .fsize{color:#888;font-size:11px;margin-left:8px;flex:none}
  #bar{display:flex;gap:4px;padding:4px 4px calc(4px + env(safe-area-inset-bottom));background:#222;
       overflow-x:auto;touch-action:pan-x;-webkit-overflow-scrolling:touch;flex:none}
  #bar button{flex:none;min-width:38px;padding:10px 11px;background:#444;color:#fff;border:0;
              border-radius:6px;font:13px monospace;user-select:none;-webkit-user-select:none;cursor:pointer}
  #bar button.on{background:#2a7}
</style>
<div id=searchbar>
  <input id=q placeholder="Find in terminal..." autocomplete=off>
  <button id=qprev title="Previous">&#9650;</button>
  <button id=qnext title="Next">&#9660;</button>
  <button id=qclose title="Close">&times;</button>
</div>
<div id=wrap>
  <div id=t></div>
  <div id=status><span id=dot></span><span id=stxt>Connecting...</span></div>
  <div id=toast></div>
  <div id=drop>Drop files to upload to workspace</div>
</div>
<div id=bar></div>
<div id=files>
  <div id=fbox>
    <div id=fhead>
      <button id=fup title="Parent folder">..</button>
      <div id=fpath>/</div>
      <label>Upload<input id=fin type=file multiple hidden></label>
      <button id=fclose>&times;</button>
    </div>
    <div id=flist></div>
  </div>
</div>
<script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-web-links@0.9.0/lib/xterm-addon-web-links.js" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-search@0.13.0/lib/xterm-addon-search.js" crossorigin="anonymous"></script>
<script>
const holder = document.getElementById('t');
const wrap = document.getElementById('wrap');
const bar = document.getElementById('bar');
const statusEl = document.getElementById('status');
const dotEl = document.getElementById('dot');
const stxtEl = document.getElementById('stxt');
const toastEl = document.getElementById('toast');
const dropEl = document.getElementById('drop');

const params = new URLSearchParams(location.search);
const sessionName = (params.get('s') || 'main').replace(/[^A-Za-z0-9_-]/g, '').slice(0, 32) || 'main';
if (sessionName !== 'main') document.title = 'Terminal: ' + sessionName;

let toastTimer = 0;
function showToast(msg) {
  toastEl.textContent = msg;
  toastEl.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove('show'), 2200);
}

let statusFade = 0;
function setStatus(state, text) {
  clearTimeout(statusFade);
  dotEl.className = state === 'ok' ? 'ok' : (state === 'err' ? 'err' : '');
  stxtEl.textContent = text;
  statusEl.classList.remove('idle');
  if (state === 'ok') statusFade = setTimeout(() => statusEl.classList.add('idle'), 2000);
}

// ---- layout: follow the visual viewport so the on-screen keyboard never hides the terminal
const vv = window.visualViewport;
function layout() {
  document.body.style.height = (vv ? vv.height : innerHeight) + 'px';
  document.body.style.top = (vv ? vv.offsetTop : 0) + 'px';
}
if (vv) { vv.addEventListener('resize', layout); vv.addEventListener('scroll', layout); }
addEventListener('resize', layout);
layout();

// ---- terminal & addons
const savedFont = parseInt(localStorage.getItem('term_font') || '', 10);
let fontSize = (savedFont >= 8 && savedFont <= 28) ? savedFont : (innerWidth < 640 ? 12 : 14);
const term = new Terminal({
  cursorBlink: true,
  fontSize: fontSize,
  scrollback: 5000,
  fontFamily: 'Menlo, Consolas, "DejaVu Sans Mono", monospace',
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
if (window.WebLinksAddon) {
  term.loadAddon(new WebLinksAddon.WebLinksAddon());
}
const searchAddon = window.SearchAddon ? new SearchAddon.SearchAddon() : null;
if (searchAddon) term.loadAddon(searchAddon);
term.open(holder);

// ---- OSC 52 clipboard support (tmux / vim copy -> browser clipboard; silent fallback in iframes)
if (term.parser && term.parser.registerOscHandler) {
  term.parser.registerOscHandler(52, data => {
    const idx = data.indexOf(';');
    if (idx < 0) return true;
    const b64 = data.slice(idx + 1);
    if (!b64 || b64 === '?') return true;
    try {
      const bin = atob(b64);
      const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
      const text = new TextDecoder().decode(bytes);
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => showToast('Copied (OSC 52)')).catch(() => {});
      }
    } catch (e) {}
    return true;
  });
}

// ---- websocket with real ping/pong heartbeat & exponential backoff
let ws = null, reconnectTimer = null, pongTimer = null, attempt = 0, aliveTimer = null;
const send = o => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };
const sendInput = d => send({type: 'input', data: d});
function refit() {
  try { fit.fit(); } catch (e) {}
  if (term.cols > 0 && term.rows > 0) send({type: 'resize', cols: term.cols, rows: term.rows});
}

async function scheduleReconnect() {
  clearTimeout(reconnectTimer);
  try {
    const r = await fetch('/_auth', {credentials: 'same-origin', cache: 'no-store'});
    if (r.status === 401) { location.reload(); return; }
  } catch (e) {}
  const delay = Math.min(15000, Math.round(1000 * Math.pow(1.6, attempt++)));
  setStatus('warn', `Reconnecting (${(delay / 1000).toFixed(1)}s)...`);
  reconnectTimer = setTimeout(connect, delay);
}

function connect() {
  clearTimeout(reconnectTimer);
  clearTimeout(pongTimer);
  clearTimeout(aliveTimer);
  if (ws && ws.readyState <= 1) return;
  setStatus('warn', 'Connecting...');
  const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
  const sock = new WebSocket(`${proto}${location.host}/ws?s=${encodeURIComponent(sessionName)}`);
  ws = sock;
  sock.binaryType = 'arraybuffer';

  sock.onopen = () => {
    setStatus('ok', sessionName);
    refit();
    aliveTimer = setTimeout(() => { if (ws === sock) attempt = 0; }, 2500);
  };
  sock.onmessage = e => {
    if (typeof e.data === 'string') {
      try {
        const m = JSON.parse(e.data);
        if (m.type === 'pong') clearTimeout(pongTimer);
      } catch (err) {}
      return;
    }
    term.write(new Uint8Array(e.data));
  };
  sock.onclose = () => {
    if (ws !== sock) return;
    clearTimeout(pongTimer);
    clearTimeout(aliveTimer);
    scheduleReconnect();
  };
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && (!ws || ws.readyState > 1)) {
    attempt = 0;
    connect();
  }
});
addEventListener('online', () => {
  if (!ws || ws.readyState > 1) { attempt = 0; connect(); }
});
setInterval(() => {
  if (!ws || ws.readyState !== 1) return;
  const sock = ws;
  send({type: 'ping'});
  clearTimeout(pongTimer);
  pongTimer = setTimeout(() => {
    if (ws === sock && sock.readyState === 1) {
      setStatus('err', 'Connection lost');
      sock.close();
    }
  }, 10000);
}, 25000);

// ---- unified input pipeline with sticky Ctrl and Alt
let ctrl = false, alt = false, ctrlBtn = null, altBtn = null;
function setCtrl(v) { ctrl = v; if (ctrlBtn) ctrlBtn.classList.toggle('on', v); }
function setAlt(v) { alt = v; if (altBtn) altBtn.classList.toggle('on', v); }

function applyModifiers(d) {
  if (!ctrl && !alt) return d;
  let out = d;
  if (d.length === 1) {
    if (ctrl) {
      const ch = d;
      const up = ch.toUpperCase().charCodeAt(0);
      if (ch === ' ') out = '\x00';
      else if (ch === '/' || ch === '?') out = '\x1f';
      else if (up >= 64 && up <= 95) out = String.fromCharCode(up - 64);
    }
    if (alt) out = '\x1b' + out;
  } else {
    // Support Ctrl/Alt + Arrow/Home/End sequences from key bar
    const m = /^\x1b(?:\[|O)([ABCDHF])$/.exec(d);
    if (m) {
      const mod = 1 + (alt ? 2 : 0) + (ctrl ? 4 : 0);
      out = `\x1b[1;${mod}${m[1]}`;
    }
  }
  setCtrl(false);
  setAlt(false);
  return out;
}

term.onData(d => sendInput(applyModifiers(d)));

// ---- touch scrolling (xterm.js has none of its own)
const WHEEL_STEP = 4;
let ty = null, acc = 0, wheelAcc = 0;
const rowPx = () => Math.max(10, holder.clientHeight / Math.max(1, term.rows));
function scrollLines(n) {
  if (term.buffer.active.type !== 'alternate') { term.scrollLines(n); return; }
  const m = term.modes || {};
  if (m.mouseTrackingMode && m.mouseTrackingMode !== 'none') {
    wheelAcc += n;
    const ev = Math.trunc(wheelAcc / WHEEL_STEP);
    if (!ev) return;
    wheelAcc -= ev * WHEEL_STEP;
    const c = Math.max(1, Math.floor(term.cols / 2)), r = Math.max(1, Math.floor(term.rows / 2));
    const seq = '\x1b[<' + (ev < 0 ? 64 : 65) + ';' + c + ';' + r + 'M';
    sendInput(seq.repeat(Math.min(Math.abs(ev), 10)));
  } else {
    const pre = m.applicationCursorKeysMode ? '\x1bO' : '\x1b[';
    sendInput((pre + (n < 0 ? 'A' : 'B')).repeat(Math.min(Math.abs(n), 20)));
  }
}
holder.addEventListener('touchstart', e => {
  if (e.touches.length === 1) { ty = e.touches[0].clientY; acc = 0; wheelAcc = 0; } else { ty = null; }
}, {passive: true});
holder.addEventListener('touchmove', e => {
  if (ty === null || e.touches.length !== 1) return;
  const y = e.touches[0].clientY;
  acc += ty - y; ty = y;
  const n = Math.trunc(acc / rowPx());
  if (n) { acc -= n * rowPx(); scrollLines(n); }
  e.preventDefault();
}, {passive: false});
const resetTouch = () => { ty = null; };
holder.addEventListener('touchend', resetTouch, {passive: true});
holder.addEventListener('touchcancel', resetTouch, {passive: true});

// ---- search overlay (Ctrl+Shift+F or Find button)
const searchbar = document.getElementById('searchbar');
const qInput = document.getElementById('q');
function toggleSearch(force) {
  if (!searchAddon) return;
  const open = typeof force === 'boolean' ? force : !searchbar.classList.contains('open');
  searchbar.classList.toggle('open', open);
  if (open) { qInput.focus(); qInput.select(); } else { term.focus(); }
  requestAnimationFrame(refit);
}
qInput.addEventListener('input', () => { if (qInput.value) searchAddon.findNext(qInput.value); });
qInput.addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    e.preventDefault();
    if (qInput.value) (e.shiftKey ? searchAddon.findPrevious : searchAddon.findNext).call(searchAddon, qInput.value);
  } else if (e.key === 'Escape') {
    toggleSearch(false);
  }
});
document.getElementById('qprev').onclick = () => { if (qInput.value) searchAddon.findPrevious(qInput.value); };
document.getElementById('qnext').onclick = () => { if (qInput.value) searchAddon.findNext(qInput.value); };
document.getElementById('qclose').onclick = () => toggleSearch(false);
addEventListener('keydown', e => {
  if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 'f') {
    e.preventDefault();
    toggleSearch(true);
  }
});

// ---- file manager + drag-and-drop upload
const filesModal = document.getElementById('files');
const flist = document.getElementById('flist');
const fpath = document.getElementById('fpath');
const fin = document.getElementById('fin');
let curDir = '';

function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1048576).toFixed(1) + ' MB';
}

async function loadFiles(dir) {
  curDir = dir || '';
  fpath.textContent = '/' + curDir;
  flist.innerHTML = '<div class=frow>Loading...</div>';
  try {
    const r = await fetch('/_files?dir=' + encodeURIComponent(curDir), {credentials: 'same-origin'});
    if (r.status === 401) { location.reload(); return; }
    const data = await r.json();
    flist.innerHTML = '';
    if (!data.entries || !data.entries.length) {
      flist.innerHTML = '<div class=frow style="color:#888">(empty)</div>';
      return;
    }
    for (const item of data.entries) {
      if (item.is_dir) {
        const div = document.createElement('div');
        div.className = 'frow';
        div.innerHTML = '<span>&#128193; ' + item.name.replace(/</g, '&lt;') + '</span><span class=fsize>dir</span>';
        div.onclick = () => loadFiles(item.rel);
        flist.appendChild(div);
      } else {
        const a = document.createElement('a');
        a.className = 'frow';
        a.href = '/_download?path=' + encodeURIComponent(item.rel);
        a.download = item.name;
        a.innerHTML = '<span>' + item.name.replace(/</g, '&lt;') + '</span><span class=fsize>' + fmtSize(item.size) + '</span>';
        flist.appendChild(a);
      }
    }
  } catch (e) {
    flist.innerHTML = '<div class=frow style="color:#f66">Failed to load</div>';
  }
}

async function uploadFiles(fileList, targetDir = '') {
  for (const file of fileList) {
    showToast('Uploading ' + file.name + '...');
    try {
      const url = `/_upload?dir=${encodeURIComponent(targetDir)}&name=${encodeURIComponent(file.name)}`;
      const r = await fetch(url, {method: 'POST', body: file, credentials: 'same-origin'});
      if (r.status === 401) { location.reload(); return; }
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        showToast('Upload failed: ' + (err.error || r.status));
      } else {
        showToast('Uploaded ' + file.name);
      }
    } catch (e) {
      showToast('Upload error');
    }
  }
  if (filesModal.classList.contains('open')) loadFiles(curDir);
}

document.getElementById('fup').onclick = () => {
  if (!curDir) return;
  const parts = curDir.split('/'); parts.pop();
  loadFiles(parts.join('/'));
};
document.getElementById('fclose').onclick = () => { filesModal.classList.remove('open'); term.focus(); };
filesModal.addEventListener('click', e => { if (e.target === filesModal) { filesModal.classList.remove('open'); term.focus(); } });
fin.addEventListener('change', () => { if (fin.files.length) uploadFiles(fin.files, curDir); fin.value = ''; });

let dragDepth = 0;
wrap.addEventListener('dragenter', e => { e.preventDefault(); dragDepth++; dropEl.classList.add('show'); });
wrap.addEventListener('dragover', e => e.preventDefault());
wrap.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; dropEl.classList.remove('show'); } });
wrap.addEventListener('drop', e => {
  e.preventDefault();
  dragDepth = 0;
  dropEl.classList.remove('show');
  if (e.dataTransfer && e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files, '');
});

// ---- key bar (Esc/Tab/Ctrl/Alt/arrows/tmux/clipboard/font/files)
const cur = l => () => ((term.modes && term.modes.applicationCursorKeysMode) ? '\x1bO' : '\x1b[') + l;
function setFont(delta) {
  fontSize = Math.max(8, Math.min(28, fontSize + delta));
  term.options.fontSize = fontSize;
  try { localStorage.setItem('term_font', String(fontSize)); } catch (e) {}
  refit();
  showToast('Font: ' + fontSize + 'px');
}

async function doCopy() {
  const sel = term.getSelection();
  if (!sel) { showToast('Select text first'); return; }
  try {
    await navigator.clipboard.writeText(sel);
    showToast('Copied');
  } catch (e) {
    showToast('Copy blocked in embedded view');
  }
}

async function doPaste() {
  try {
    const t = await navigator.clipboard.readText();
    if (t) term.paste(t);
  } catch (e) {
    showToast('Paste blocked: use keyboard paste or own tab');
  }
}

const keys = [
  ['Esc', '\x1b'], ['Tab', '\t'], ['Ctrl', 'CTRL'], ['Alt', 'ALT'],
  ['\u2191', cur('A')], ['\u2193', cur('B')], ['\u2190', cur('D')], ['\u2192', cur('C')],
  ['^B', '\x02'], ['^C', '\x03'], ['^D', '\x04'], ['^L', '\x0c'], ['^Z', '\x1a'],
  ['|', '|'], ['/', '/'], ['~', '~'], ['-', '-'], ['_', '_'],
  ['PgUp', '\x1b[5~'], ['PgDn', '\x1b[6~'], ['Home', cur('H')], ['End', cur('F')],
  ['Copy', 'COPY'], ['Paste', 'PASTE'], ['Find', 'FIND'],
  ['A-', 'FONT-'], ['A+', 'FONT+'], ['Files', 'FILES'], ['Logout', 'LOGOUT'],
];

for (const [label, val] of keys) {
  const b = document.createElement('button');
  b.textContent = label;
  b.tabIndex = -1;
  b.addEventListener('mousedown', e => e.preventDefault());
  b.addEventListener('click', () => {
    if (val === 'CTRL') { setCtrl(!ctrl); term.focus(); }
    else if (val === 'ALT') { setAlt(!alt); term.focus(); }
    else if (val === 'COPY') { doCopy(); term.focus(); }
    else if (val === 'PASTE') { doPaste(); term.focus(); }
    else if (val === 'FIND') { toggleSearch(); }
    else if (val === 'FONT-') { setFont(-1); term.focus(); }
    else if (val === 'FONT+') { setFont(1); term.focus(); }
    else if (val === 'FILES') { filesModal.classList.add('open'); loadFiles(curDir); }
    else if (val === 'LOGOUT') { fetch('/_logout', {method: 'POST', credentials: 'same-origin'}).finally(() => location.reload()); }
    else {
      const raw = typeof val === 'function' ? val() : val;
      sendInput(applyModifiers(raw));
      term.focus();
    }
  });
  if (val === 'CTRL') ctrlBtn = b;
  if (val === 'ALT') altBtn = b;
  bar.appendChild(b);
}

// ---- installable web app
if ('serviceWorker' in navigator) { navigator.serviceWorker.register('/sw.js').catch(() => {}); }

// ---- go
let raf = 0;
new ResizeObserver(() => { cancelAnimationFrame(raf); raf = requestAnimationFrame(refit); }).observe(holder);
fit.fit();
connect();
term.focus();
</script>"""


def set_winsize(fd: int, rows: int, cols: int):
    rows = max(1, min(500, int(rows)))
    cols = max(1, min(500, int(cols)))
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


OLD_TMUX_CONF = """set -g mouse on
set -g history-limit 50000
set -g escape-time 10
set -g status-right ''
"""

TMUX_CONF = """set -g mouse on
set -g history-limit 50000
set -g escape-time 10
set -g status-right ''
setw -g aggressive-resize on
set -g set-clipboard on
"""


def ensure_tmux_conf():
    path = os.path.join(SHELL_HOME, ".tmux.conf")
    try:
        if os.path.exists(path):
            with open(path) as f:
                existing = f.read()
            if existing != OLD_TMUX_CONF:
                return  # preserve custom user edits
        with open(path, "w") as f:
            f.write(TMUX_CONF)
    except OSError:
        pass


def shell_env() -> dict:
    env = os.environ.copy()
    env.pop("ACCESS_PASSWORD", None)
    env["HOME"] = SHELL_HOME
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["LANG"] = env.get("LANG", "C.UTF-8")
    return env


@router.api_route("/", methods=["GET", "HEAD"])
async def index(request: Request):
    # Always answer 200 here (login page if not logged in), so Hugging Face's
    # startup/health probe never sees a redirect or an error on "/".
    if not authed(request.cookies):
        return HTMLResponse(login_html())
    return HTMLResponse(TERM_HTML)


@router.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"ok": True}


@router.websocket("/ws")
async def term_ws(ws: WebSocket):
    origin = ws.headers.get("origin")
    if not authed(ws.cookies) or (
        origin and urlparse(origin).netloc != ws.headers.get("host")
    ):
        await ws.close(code=1008)
        return
    await ws.accept()

    loop = asyncio.get_running_loop()
    os.makedirs(WORKDIR, exist_ok=True)
    os.makedirs(SHELL_HOME, exist_ok=True)
    ensure_tmux_conf()

    raw_session = ws.query_params.get("s", "main")
    session = re.sub(r"[^A-Za-z0-9_-]", "", raw_session)[:32] or "main"

    if shutil.which("tmux"):
        cmd = ["tmux", "new-session", "-A", "-s", session]
    else:
        cmd = ["/bin/bash", "-l"]

    master, slave = pty.openpty()
    proc = subprocess.Popen(
        cmd,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=WORKDIR,
        env=shell_env(),
        close_fds=True,
        start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    )
    os.close(slave)
    os.set_blocking(master, False)

    # Bounded read queue with backpressure (high-water 255 leaves 1 slot guaranteed for EOF sentinel)
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    read_paused = False
    pty_eof = False

    # Non-blocking PTY write buffer (prevents large pastes from blocking or dropping bytes)
    write_buf = bytearray()
    write_active = False
    MAX_WRITE_BUF = 4 * 1024 * 1024

    ws_send_lock = asyncio.Lock()

    def on_readable():
        nonlocal read_paused, pty_eof
        try:
            data = os.read(master, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""

        if not data:
            pty_eof = True
            try:
                loop.remove_reader(master)
            except Exception:
                pass
            queue.put_nowait(None)
            return

        queue.put_nowait(data)
        if queue.qsize() >= 255 and not read_paused:
            read_paused = True
            try:
                loop.remove_reader(master)
            except Exception:
                pass

    def flush_write():
        nonlocal write_active
        while write_buf:
            try:
                n = os.write(master, write_buf)
                if n <= 0:
                    break
                del write_buf[:n]
            except BlockingIOError:
                return
            except OSError:
                write_buf.clear()
                break
        if not write_buf and write_active:
            write_active = False
            try:
                loop.remove_writer(master)
            except Exception:
                pass

    def enqueue_write(payload: bytes):
        nonlocal write_active
        if not payload or len(write_buf) + len(payload) > MAX_WRITE_BUF:
            return
        write_buf.extend(payload)
        if not write_active:
            flush_write()
            if write_buf:
                write_active = True
                loop.add_writer(master, flush_write)

    loop.add_reader(master, on_readable)

    async def pty_to_ws():
        nonlocal read_paused
        while True:
            data = await queue.get()
            if data is None:
                break
            if read_paused and not pty_eof and queue.qsize() < 128:
                read_paused = False
                loop.add_reader(master, on_readable)
            async with ws_send_lock:
                await ws.send_bytes(data)

    async def ws_to_pty():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            raw = msg.get("text")
            if raw is None:
                continue
            try:
                m = json.loads(raw)
                mtype = m.get("type")
                if mtype == "input":
                    enqueue_write(str(m.get("data", "")).encode())
                elif mtype == "resize":
                    set_winsize(master, m["rows"], m["cols"])
                elif mtype == "ping":
                    async with ws_send_lock:
                        await ws.send_text('{"type":"pong"}')
            except (ValueError, TypeError, KeyError, OSError, struct.error):
                continue

    tasks = [asyncio.create_task(pty_to_ws()), asyncio.create_task(ws_to_pty())]
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    except Exception:
        pass
    finally:
        for fn in (loop.remove_reader, loop.remove_writer):
            try:
                fn(master)
            except Exception:
                pass
        try:
            os.killpg(proc.pid, signal.SIGHUP)  # detaches tmux client; session keeps running
        except OSError:
            pass
        try:
            await asyncio.to_thread(proc.wait, 3)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                await asyncio.to_thread(proc.wait, 2)  # reap zombie after SIGKILL
            except Exception:
                pass
        try:
            os.close(master)
        except OSError:
            pass
        try:
            await ws.close()
        except Exception:
            pass


def attach_routes(gradio_app):
    """Add our routes to Gradio's FastAPI app and put them BEFORE Gradio's own routes
    (so "/" is our login/terminal page instead of Gradio's page)."""
    n = len(router.routes)
    gradio_app.include_router(router)
    routes = gradio_app.router.routes
    mine = routes[-n:]
    del routes[-n:]
    routes[0:0] = mine


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "7860"))
    with gr.Blocks(title="Terminal") as demo:
        pass  # empty UI: only needed so demo.launch() runs the ZeroGPU startup check

    kwargs = {}
    if "ssr_mode" in inspect.signature(demo.launch).parameters:
        kwargs["ssr_mode"] = False  # Gradio 5+: don't let the SSR proxy intercept "/"
    demo.launch(
        server_name="0.0.0.0",
        server_port=port,
        share=False,
        prevent_thread_lock=True,
        **kwargs,
    )
    attach_routes(demo.app)
    threading.Event().wait()
