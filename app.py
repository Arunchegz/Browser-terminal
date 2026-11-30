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
import inspect
import json
import os
import pty
import shutil
import signal
import struct
import subprocess
import termios
import threading
from urllib.parse import parse_qs, urlparse

import gradio as gr
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, Response

# ---------------- config ----------------
PASSWORD = os.environ.get("ACCESS_PASSWORD")  # Space -> Settings -> Secrets
if not PASSWORD:
    raise RuntimeError("Set the ACCESS_PASSWORD secret in your Space settings.")

# Persistent storage: private HF bucket mounted as a volume at /data
# (same as the Huggingface-telegram-downloader Space, PERSISTENT_STORAGE=/data).
DATA = os.environ.get("PERSISTENT_STORAGE", "/data")
if not (os.path.isdir(DATA) and os.access(DATA, os.W_OK)):
    print(f"[warn] {DATA} is not mounted/writable -> falling back to ephemeral disk")
    DATA = os.path.join(os.path.expanduser("~"), "data")
print(f"[info] data dir: {DATA}", flush=True)
WORKDIR = f"{DATA}/workspace"   # shell starts here
SHELL_HOME = f"{DATA}/home"     # dotfiles, shell history, git config persist here

COOKIE = "space_auth"
TOKEN = hmac.new(PASSWORD.encode(), b"space-term-v1", hashlib.sha256).hexdigest()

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


def authed(cookies) -> bool:
    return hmac.compare_digest(cookies.get(COOKIE, ""), TOKEN)


# ---------------- installable web app (PWA) ----------------
# Public on purpose (no login): browsers fetch the manifest and icons without credentials.
ICON_192 = base64.b64decode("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")
ICON_512 = base64.b64decode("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")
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
SW_JS = "self.addEventListener('install', () => self.skipWaiting());\nself.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\nself.addEventListener('fetch', () => {});\n"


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
    # no caching: the terminal is live-only, this just makes the site installable
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


# ---------------- login ----------------
LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Login</title>
<link rel=manifest href=/manifest.webmanifest>
<meta name=theme-color content="#000000">
<link rel=icon type=image/png href=/icon-192.png>
<body style="font-family:sans-serif;display:grid;place-items:center;height:100vh;margin:0">
<form method=post action=/_login>
<h3>Access password</h3>
<input type=password name=password autofocus style="padding:8px">
<button style="padding:8px">Enter</button>
<p style="color:#c00">__MSG__</p>
<p id=n style="font-size:13px;color:#555"></p>
</form>
<script>
if (window.top !== window.self) {
  document.getElementById('n').innerHTML =
    'Embedded view detected. If login does not work here, <a href="' + location.origin +
    '" target="_blank">open the Space in its own tab</a>.';
}
</script></body>"""


def login_html(msg: str = "") -> str:
    return LOGIN_HTML.replace("__MSG__", msg)


@router.get("/_login")
async def login_page():
    return HTMLResponse(login_html())


@router.post("/_login")
async def login(request: Request):
    form = parse_qs((await request.body()).decode())
    given = form.get("password", [""])[0]
    if hmac.compare_digest(given, PASSWORD):
        resp = RedirectResponse("/", status_code=303)
        # SameSite=None + Partitioned (CHIPS): the cookie also works when the Space is
        # embedded in the huggingface.co page (a third-party iframe). A plain/Lax cookie
        # is dropped there, which looks like "nothing happens" after entering the password.
        resp.headers.append(
            "set-cookie",
            f"{COOKIE}={TOKEN}; Max-Age={86400 * 7}; Path=/; HttpOnly; Secure; SameSite=None; Partitioned",
        )
        return resp
    return HTMLResponse(login_html("Wrong password"), status_code=401)


# ---------------- terminal ----------------
TERM_HTML = r"""<!doctype html>
<meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover,interactive-widget=resizes-content">
<title>Terminal</title>
<link rel=manifest href=/manifest.webmanifest>
<meta name=theme-color content="#000000">
<link rel=icon type=image/png href=/icon-192.png>
<link rel=stylesheet href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css">
<style>
  html,body{margin:0;background:#000;overscroll-behavior:none}
  body{position:fixed;left:0;right:0;top:0;height:100dvh;display:flex;flex-direction:column;overflow:hidden}
  #t{flex:1;min-height:0;padding:2px 4px}
  #t, #t *{touch-action:none}
  #bar{display:flex;gap:4px;padding:4px 4px calc(4px + env(safe-area-inset-bottom));background:#222;
       overflow-x:auto;touch-action:pan-x;-webkit-overflow-scrolling:touch;flex:none}
  #bar button{flex:none;min-width:40px;padding:10px 12px;background:#444;color:#fff;border:0;
              border-radius:6px;font:14px monospace;user-select:none;-webkit-user-select:none}
  #bar button.on{background:#2a7}
</style>
<div id=t></div>
<div id=bar></div>
<script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js"></script>
<script>
const holder = document.getElementById('t');
const bar = document.getElementById('bar');
const FONT = innerWidth < 640 ? 12 : 14;

// ---- layout: follow the visual viewport so the on-screen keyboard never hides the terminal
const vv = window.visualViewport;
function layout() {
  document.body.style.height = (vv ? vv.height : innerHeight) + 'px';
  document.body.style.top = (vv ? vv.offsetTop : 0) + 'px';
}
if (vv) { vv.addEventListener('resize', layout); vv.addEventListener('scroll', layout); }
addEventListener('resize', layout);
layout();

// ---- terminal
const term = new Terminal({
  cursorBlink: true,
  fontSize: FONT,
  scrollback: 5000,
  fontFamily: 'Menlo, Consolas, "DejaVu Sans Mono", monospace',
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(holder);

// ---- websocket with auto-reconnect (mobile browsers drop sockets when backgrounded; tmux keeps the session)
let ws = null, timer = null, fails = 0;
const send = o => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };
const sendInput = d => send({type: 'input', data: d});
function refit() { try { fit.fit(); } catch (e) {} send({type: 'resize', cols: term.cols, rows: term.rows}); }

function connect() {
  clearTimeout(timer);
  if (ws && ws.readyState <= 1) return;
  const sock = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
  ws = sock;
  sock.binaryType = 'arraybuffer';
  let opened = false, openedAt = 0;
  sock.onopen = () => { opened = true; openedAt = Date.now(); refit(); };
  sock.onmessage = e => term.write(new Uint8Array(e.data));
  sock.onclose = () => {
    if (ws !== sock) return;
    const lived = opened ? Date.now() - openedAt : 0;
    if (lived < 2000) {
      // closing right away usually means the login cookie expired: reload shows the login page
      if (++fails >= 3) { location.reload(); return; }
    } else { fails = 0; }
    term.write('\r\n[reconnecting...]\r\n');
    timer = setTimeout(connect, 1500);
  };
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && (!ws || ws.readyState > 1)) connect();
});
setInterval(() => send({type: 'ping'}), 25000);  // keep proxies from idling the socket out

// ---- input, with a sticky Ctrl button for phone keyboards
let ctrl = false, ctrlBtn = null;
function setCtrl(v) { ctrl = v; if (ctrlBtn) ctrlBtn.classList.toggle('on', v); }
term.onData(d => {
  if (ctrl && d.length === 1) {
    const c = d.toUpperCase().charCodeAt(0);
    if (c >= 64 && c <= 95) d = String.fromCharCode(c - 64);
    setCtrl(false);
  }
  sendInput(d);
});

// ---- touch scrolling (xterm.js has none of its own)
const WHEEL_STEP = 4;   // finger rows per tmux wheel event (tmux scrolls ~5 lines per event)
let ty = null, acc = 0, wheelAcc = 0;
const rowPx = () => Math.max(10, holder.clientHeight / Math.max(1, term.rows));
function scrollLines(n) {
  if (term.buffer.active.type !== 'alternate') { term.scrollLines(n); return; }
  const m = term.modes || {};
  if (m.mouseTrackingMode && m.mouseTrackingMode !== 'none') {
    // tmux (mouse on) and similar: send mouse-wheel events
    wheelAcc += n;
    const ev = Math.trunc(wheelAcc / WHEEL_STEP);
    if (!ev) return;
    wheelAcc -= ev * WHEEL_STEP;
    const c = Math.max(1, Math.floor(term.cols / 2)), r = Math.max(1, Math.floor(term.rows / 2));
    const seq = '\x1b[<' + (ev < 0 ? 64 : 65) + ';' + c + ';' + r + 'M';
    sendInput(seq.repeat(Math.min(Math.abs(ev), 10)));
  } else {
    // full-screen apps without mouse support (htop, less): arrow keys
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
  acc += ty - y; ty = y;               // finger down = older output (content follows the finger)
  const n = Math.trunc(acc / rowPx());
  if (n) { acc -= n * rowPx(); scrollLines(n); }
  e.preventDefault();
}, {passive: false});
holder.addEventListener('touchend', () => { ty = null; }, {passive: true});

// ---- key bar (Esc/Tab/Ctrl/arrows/symbols that phone keyboards lack)
const cur = l => () => ((term.modes && term.modes.applicationCursorKeysMode) ? '\x1bO' : '\x1b[') + l;
const keys = [
  ['Esc', '\x1b'], ['Tab', '\t'], ['Ctrl', 'CTRL'],
  ['\u2191', cur('A')], ['\u2193', cur('B')], ['\u2190', cur('D')], ['\u2192', cur('C')],
  ['|', '|'], ['/', '/'], ['~', '~'], ['-', '-'], ['_', '_'],
  ['PgUp', '\x1b[5~'], ['PgDn', '\x1b[6~'], ['Home', cur('H')], ['End', cur('F')],
  ['^C', '\x03'], ['^D', '\x04'], ['^L', '\x0c'], ['^Z', '\x1a'], ['Paste', 'PASTE'],
];
async function doPaste() {
  try {
    const t = await navigator.clipboard.readText();
    if (t) term.paste(t);
  } catch (e) {
    term.write('\r\n[paste blocked here: use the keyboard paste, or open the Space in its own tab]\r\n');
  }
}
for (const [label, val] of keys) {
  const b = document.createElement('button');
  b.textContent = label;
  b.tabIndex = -1;
  b.addEventListener('mousedown', e => e.preventDefault());   // don't steal focus from the terminal
  b.addEventListener('click', () => {
    if (val === 'CTRL') setCtrl(!ctrl);
    else if (val === 'PASTE') doPaste();
    else sendInput(typeof val === 'function' ? val() : val);
    term.focus();
  });
  if (val === 'CTRL') ctrlBtn = b;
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
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


TMUX_CONF = """set -g mouse on
set -g history-limit 50000
set -g escape-time 10
set -g status-right ''
"""


def ensure_tmux_conf():
    path = os.path.join(SHELL_HOME, ".tmux.conf")
    if not os.path.exists(path):
        try:
            with open(path, "w") as f:
                f.write(TMUX_CONF)
        except OSError:
            pass


def shell_env() -> dict:
    env = os.environ.copy()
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
    # tmux (if installed) keeps the shell alive across reconnects / phone sleep
    if shutil.which("tmux"):
        cmd = ["tmux", "new-session", "-A", "-s", "main"]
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

    queue: asyncio.Queue = asyncio.Queue()

    def on_readable():
        try:
            data = os.read(master, 65536)
        except OSError:
            data = b""
        if data:
            queue.put_nowait(data)
        else:
            loop.remove_reader(master)
            queue.put_nowait(None)

    loop.add_reader(master, on_readable)

    async def pty_to_ws():
        while True:
            data = await queue.get()
            if data is None:
                break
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
                if m.get("type") == "input":
                    os.write(master, str(m.get("data", "")).encode())
                elif m.get("type") == "resize":
                    set_winsize(master, int(m["rows"]), int(m["cols"]))
            except (ValueError, KeyError, OSError):
                continue

    tasks = [asyncio.create_task(pty_to_ws()), asyncio.create_task(ws_to_pty())]
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
    except Exception:
        pass
    finally:
        try:
            loop.remove_reader(master)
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
    threading.Event().wait()  # park the main thread (same as the downloader app)
