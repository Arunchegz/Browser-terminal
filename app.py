"""Browser terminal on a Hugging Face Gradio-SDK Space (free CPU).

xterm.js in the browser <-> WebSocket <-> a real PTY running tmux/bash.
Password protected. Files persist on the private HF bucket mounted at /data.
"""
import asyncio
import fcntl
import hashlib
import hmac
import json
import os
import pty
import shutil
import signal
import struct
import subprocess
import termios
from urllib.parse import parse_qs, urlparse

import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse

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
WORKDIR = f"{DATA}/workspace"   # shell starts here
SHELL_HOME = f"{DATA}/home"     # dotfiles, shell history, git config persist here

COOKIE = "space_auth"
TOKEN = hmac.new(PASSWORD.encode(), b"space-term-v1", hashlib.sha256).hexdigest()

app = FastAPI()


def authed(cookies) -> bool:
    return hmac.compare_digest(cookies.get(COOKIE, ""), TOKEN)


# ---------------- login ----------------
LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Login</title>
<body style="font-family:sans-serif;display:grid;place-items:center;height:100vh;margin:0">
<form method=post action=/_login>
<h3>Access password</h3>
<input type=password name=password autofocus style="padding:8px">
<button style="padding:8px">Enter</button>
<p style="color:#c00">{msg}</p>
</form></body>"""


@app.get("/_login")
async def login_page():
    return HTMLResponse(LOGIN_HTML.format(msg=""))


@app.post("/_login")
async def login(request: Request):
    form = parse_qs((await request.body()).decode())
    given = form.get("password", [""])[0]
    if hmac.compare_digest(given, PASSWORD):
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, TOKEN, httponly=True, secure=True, samesite="lax", max_age=86400 * 7)
        return resp
    return HTMLResponse(LOGIN_HTML.format(msg="Wrong password"), status_code=401)


# ---------------- terminal ----------------
TERM_HTML = r"""<!doctype html>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Terminal</title>
<link rel=stylesheet href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css">
<style>
  html,body{height:100%;margin:0;background:#000}
  body{display:flex;flex-direction:column}
  #t{flex:1;min-height:0;padding:4px}
  #bar{display:flex;gap:4px;padding:4px;background:#222;overflow-x:auto}
  #bar button{flex:none;padding:8px 12px;background:#444;color:#fff;border:0;border-radius:4px;font:14px monospace}
</style>
<div id=t></div>
<div id=bar></div>
<script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js"></script>
<script>
const term = new Terminal({cursorBlink:true, fontSize:14});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('t'));
fit.fit();
const ws = new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');
ws.binaryType = 'arraybuffer';
const send = o => { if (ws.readyState === 1) ws.send(JSON.stringify(o)); };
const sendSize = () => send({type:'resize', cols:term.cols, rows:term.rows});
ws.onopen = sendSize;
ws.onmessage = e => term.write(new Uint8Array(e.data));
ws.onclose = () => term.write('\r\n[disconnected - reload to reconnect]\r\n');
term.onData(d => send({type:'input', data:d}));
addEventListener('resize', () => { fit.fit(); sendSize(); });
const keys = {'Esc':'\x1b','Tab':'\t','Ctrl-C':'\x03','Ctrl-D':'\x04','Ctrl-L':'\x0c',
              '\u2191':'\x1b[A','\u2193':'\x1b[B','\u2190':'\x1b[D','\u2192':'\x1b[C'};
for (const [label, seq] of Object.entries(keys)) {
  const b = document.createElement('button');
  b.textContent = label;
  b.onmousedown = b.ontouchstart = e => { e.preventDefault(); send({type:'input', data:seq}); term.focus(); };
  document.getElementById('bar').appendChild(b);
}
term.focus();
</script>"""


def set_winsize(fd: int, rows: int, cols: int):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def shell_env() -> dict:
    env = os.environ.copy()
    env["HOME"] = SHELL_HOME
    env["TERM"] = "xterm-256color"
    env["LANG"] = env.get("LANG", "C.UTF-8")
    return env


@app.get("/")
async def index(request: Request):
    if not authed(request.cookies):
        return RedirectResponse("/_login")
    return HTMLResponse(TERM_HTML)


@app.websocket("/ws")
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


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=7860)
