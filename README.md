---
title: opencode Space
emoji: 💻
colorFrom: blue
colorTo: purple
sdk: gradio
app_file: app.py
pinned: false
---

# opencode on a Hugging Face Space

Runs [opencode](https://opencode.ai) (`opencode web`) inside a free **Gradio SDK / CPU basic** Space.
`app.py` starts opencode on `127.0.0.1:4096` and reverse-proxies it (HTTP, SSE and WebSocket)
through the Space's single public port (7860), behind a password page.
It also serves a **browser terminal** at `/_term` (xterm.js + a real PTY over WebSocket).
Sessions, config and your workspace persist on a private HF bucket mounted at `/data`.

```
Browser ──HTTPS──> FastAPI proxy :7860 (password cookie)
                      ├── /_term  + /_term/ws ──> bash / tmux (PTY), cwd /data/workspace
                      ├── HTTP / SSE / WebSocket ──> opencode web 127.0.0.1:4096
                      └── /data  (private HF bucket volume)
                            ├── workspace/          project files
                            └── opencode/{share,config,state}   sessions, auth, settings
```

## Setup

1. **Create the Space**: SDK **Gradio**, hardware **CPU basic** (free). ZeroGPU is not needed
   (and hosting one requires PRO).
2. **Upload** `app.py`, `requirements.txt`, `packages.txt` and this `README.md`.
3. **Create a private bucket** and mount it on the Space at `/data`
   (same way as the Huggingface-telegram-downloader Space).
4. **Add secrets** (Space → Settings → Secrets):

   | Name | Required | Description |
   | --- | --- | --- |
   | `ACCESS_PASSWORD` | yes | Password for the login page. The app refuses to start without it. |
   | `PERSISTENT_STORAGE` | no | Mount path of the bucket. Default `/data`. |
   | LLM provider key | yes* | For example `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, whatever your provider uses. You can also log in from inside opencode. |

5. **Open the direct URL** `https://<user>-<space>.hf.space`, not the embedded view on huggingface.co
   (the login cookie is blocked inside the iframe), then enter the password.

The first boot installs opencode with npm (a minute or two). Until it's up you'll see
"Backend is still starting, refresh in a few seconds."

## Files

| File | Purpose |
| --- | --- |
| `app.py` | Starts opencode and serves the authenticated reverse proxy |
| `requirements.txt` | Python deps: fastapi, uvicorn, httpx, websockets |
| `packages.txt` | apt packages: nodejs, npm, git, curl, tmux |

## Browser terminal

Open `https://<user>-<space>.hf.space/_term` (after logging in). It starts a shell in `/data/workspace`
with `opencode` on the PATH. If `tmux` is installed (it is, via `packages.txt`), the terminal attaches
to a persistent session named `main`, so a dropped connection or a sleeping phone doesn't kill your
running commands. Just reload the page to reattach. The on-screen bar has Esc, Tab, Ctrl-C/D/L and arrow keys for mobile.

It's a terminal, not SSH: no `scp`, `sftp` or port forwarding. Use `git`, `curl` or the bucket for moving files.
The tmux session lives only while the Space is running; the Space restarting ends it.

## Using something else

- **code-server (browser VS Code):** in `start_backend()` replace the `opencode web ...` command with
  `code-server --bind-addr 127.0.0.1:4096 --auth none` and install it instead of `opencode-ai`.
- **Your own Python app:** run it on `127.0.0.1:4096` as a subprocess, or mount it in the same FastAPI app.
- **Antigravity** is a desktop IDE and can't be hosted.

## Caveats

- **Free tier:** the Space sleeps when idle and the local disk is wiped on restart. Only `/data` persists.
- **Bucket mounts aren't a real disk.** Sessions, config and normal files are fine. For heavy small-file
  work (`npm install`, large `.git` operations) work in `/tmp` and copy results back or `git push`.
- **Security:** anyone with `ACCESS_PASSWORD` gets a shell and can read everything in `/data`, including
  stored provider keys. Use a strong password and don't share the URL.
- **Hugging Face policy:** Spaces used as general-purpose remote shells or proxies may be removed.
  Keep usage light.
- If `/data` isn't mounted, the app logs a warning and falls back to ephemeral disk, so check the logs on first boot.
- `opencode web` flags can change between versions. If it won't start, check the Space logs and `opencode web --help`.
