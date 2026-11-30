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

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from starlette.background import BackgroundTask

# ---------------- config ----------------
PASSWORD = os.environ.get("ACCESS_PASSWORD")  # set in Space -> Settings -> Secrets
if not PASSWORD:
    raise RuntimeError("Set the ACCESS_PASSWORD secret in your Space settings.")

BACKEND_PORT = 4096
HOME = os.path.expanduser("~")
NPM_PREFIX = f"{HOME}/.npm-global"  # kept on local disk (fast, symlink-safe)

# Persistent storage: the private HF bucket mounted as a volume at /data
# (same as the Huggingface-telegram-downloader Space, PERSISTENT_STORAGE=/data).
DATA = os.environ.get("PERSISTENT_STORAGE", "/data")
if not (os.path.isdir(DATA) and os.access(DATA, os.W_OK)):
    print(f"[warn] {DATA} is not mounted/writable -> falling back to ephemeral disk")
    DATA = f"{HOME}/data"
WORKDIR = f"{DATA}/workspace"
OC_DATA = f"{DATA}/opencode/share"    # sessions, auth, history
OC_CONFIG = f"{DATA}/opencode/config"  # opencode.json, agents, etc.
OC_STATE = f"{DATA}/opencode/state"
COOKIE = "space_auth"
TOKEN = hmac.new(PASSWORD.encode(), b"space-proxy-v1", hashlib.sha256).hexdigest()

HOP_BY_HOP = {
    "host", "connection", "keep-alive", "transfer-encoding", "upgrade",
    "proxy-authenticate", "proxy-authorization", "te", "trailers",
}


# ---------------- backend (opencode) ----------------
def base_env() -> dict:
    """Environment shared by opencode and the browser terminal."""
    env = os.environ.copy()
    env["HOME"] = HOME
    env["XDG_DATA_HOME"] = OC_DATA
    env["XDG_CONFIG_HOME"] = OC_CONFIG
    env["XDG_STATE_HOME"] = OC_STATE
    env["PATH"] = f"{NPM_PREFIX}/bin:" + env.get("PATH", "")
    return env


def start_backend():
    for d in (WORKDIR, OC_DATA, OC_CONFIG, OC_STATE):
        os.makedirs(d, exist_ok=True)
    env = base_env()
    if not shutil.which("opencode", path=env["PATH"]):
        subprocess.run(
            ["npm", "install", "-g", "opencode-ai", "--prefix", NPM_PREFIX],
            check=True,
        )
    # Check `opencode web --help` in case flags change between versions.
    return subprocess.Popen(
        ["opencode", "web", "--hostname", "127.0.0.1", "--port", str(BACKEND_PORT)],
        cwd=WORKDIR,
        env=env,
    )


# ---------------- proxy ----------------
app = FastAPI()
client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{BACKEND_PORT}", timeout=None)


def authed(cookies) -> bool:
    return hmac.compare_digest(cookies.get(COOKIE, ""), TOKEN)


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


# ---------------- browser terminal ----------------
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
const ws = new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/_term/ws');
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


@app.get("/_term")
async def term_page(request: Request):
    if not authed(request.cookies):
        return RedirectResponse("/_login")
    return HTMLResponse(TERM_HTML)


@app.websocket("/_term/ws")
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
    env = base_env()
    env["TERM"] = "xterm-256color"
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
        env=env,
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
            os.killpg(proc.pid, signal.SIGHUP)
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


@app.websocket("/{path:path}")
async def ws_proxy(ws: WebSocket, path: str):
    if not authed(ws.cookies):
        await ws.close(code=1008)
        return
    subprotocols = ws.scope.get("subprotocols") or []
    await ws.accept(subprotocol=subprotocols[0] if subprotocols else None)
    query = f"?{ws.url.query}" if ws.url.query else ""
    uri = f"ws://127.0.0.1:{BACKEND_PORT}/{path}{query}"
    try:
        async with websockets.connect(
            uri, max_size=None, subprotocols=subprotocols or None
        ) as up:

            async def client_to_upstream():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("text") is not None:
                        await up.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await up.send(msg["bytes"])

            async def upstream_to_client():
                async for m in up:
                    if isinstance(m, str):
                        await ws.send_text(m)
                    else:
                        await ws.send_bytes(m)

            tasks = [
                asyncio.create_task(client_to_upstream()),
                asyncio.create_task(upstream_to_client()),
            ]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except Exception:
        pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass


@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
)
async def http_proxy(request: Request, path: str):
    if not authed(request.cookies):
        return RedirectResponse("/_login")

    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    url = httpx.URL(path="/" + path, query=request.url.query.encode())
    req = client.build_request(
        request.method, url, headers=headers, content=request.stream()
    )
    try:
        r = await client.send(req, stream=True)
    except httpx.ConnectError:
        return HTMLResponse("Backend is still starting, refresh in a few seconds.", 503)

    resp_headers = {
        k: v for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP
    }
    return StreamingResponse(
        r.aiter_raw(),
        status_code=r.status_code,
        headers=resp_headers,
        background=BackgroundTask(r.aclose),
    )


if __name__ == "__main__":
    start_backend()
    uvicorn.run(app, host="0.0.0.0", port=7860)
