---
title: Web Terminal
emoji: 💻
colorFrom: blue
colorTo: purple
sdk: gradio
app_file: app.py
pinned: false
---

# Web terminal on a Hugging Face Space

A password-protected terminal in your browser (xterm.js + a real PTY over WebSocket) running on a free
**Gradio SDK / CPU basic** Space. Files persist on a private HF bucket mounted at `/data`.

```
Browser ──HTTPS──> FastAPI :7860 (password cookie)
                      └── /ws ──> tmux / bash (PTY)
                            /data  (private HF bucket volume)
                              ├── workspace/   shell starts here
                              └── home/        $HOME: dotfiles, shell history, git config
```

## Setup

1. **Create the Space**: SDK **Gradio**, hardware **CPU basic** (free). ZeroGPU isn't needed.
2. **Upload** `app.py`, `requirements.txt`, `packages.txt`, `README.md` (and the `.github` folder if you sync from GitHub).
3. **Create a private bucket** and mount it on the Space at `/data`
   (same way as the Huggingface-telegram-downloader Space).
4. **Add secrets** (Space → Settings → Secrets):

   | Name | Required | Description |
   | --- | --- | --- |
   | `ACCESS_PASSWORD` | yes | Password for the login page. The app refuses to start without it. |
   | `PERSISTENT_STORAGE` | no | Mount path of the bucket. Default `/data`. |

5. **Open the direct URL** `https://<user>-<space>.hf.space` (not the embedded view on huggingface.co,
   which blocks the login cookie), enter the password and you get a shell.

## Using it

- `tmux` is installed, so the terminal attaches to a persistent session named `main`. If the connection
  drops or your phone sleeps, reload the page and you're back where you left off. The session ends when the Space restarts.
- The bar under the terminal has Esc, Tab, Ctrl-C/D/L and arrow keys for mobile.
- It's a terminal, not SSH: no `scp`, `sftp` or port forwarding. Move files with `git`, `curl`/`wget` or the bucket.
- You can install tools with `pip install --user` or `npm`, but only `/data` survives a restart.
  Anything under `/data/home` (for example `~/.local`) persists; system packages don't (add them to `packages.txt`).

## Files

| File | Purpose |
| --- | --- |
| `app.py` | Login page, terminal page, and WebSocket-to-PTY bridge |
| `requirements.txt` | fastapi, uvicorn, websockets |
| `packages.txt` | apt packages: git, curl, wget, tmux, nano, htop, procps |

## Caveats

- **Free tier:** the Space sleeps when idle, and the local disk is wiped on restart. Only `/data` persists.
- **Bucket mounts aren't a real disk.** Config, notes and scripts are fine. Heavy small-file work
  (`npm install`, large `.git` operations) is better done in `/tmp`, then copied back or pushed with `git`.
- **Security:** anyone with `ACCESS_PASSWORD` gets a full shell and can read everything in `/data`,
  including any tokens or keys you store there. Use a strong password and don't share the URL.
- **Hugging Face policy:** Spaces used as general-purpose remote shells or proxies may be removed. Keep usage light.
- If `/data` isn't mounted, the app logs a warning and falls back to ephemeral disk, so check the logs on first boot.
