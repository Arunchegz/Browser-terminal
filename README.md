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
   (routes are attached to Gradio's own FastAPI app, as in Huggingface-telegram-downloader)
                            /data  (private HF bucket volume)
                              ├── workspace/   shell starts here
                              └── home/        $HOME: dotfiles, shell history, git config
```

## Setup

1. **Create the Space**: SDK **Gradio**. Hardware can be **ZeroGPU** or **CPU basic**; both work.
   The terminal needs no GPU, so CPU basic is the natural choice. On ZeroGPU the app passes the startup check the same way as
   your downloader Space: a no-op `@spaces.GPU` function plus `demo.launch()` (see "ZeroGPU note" below).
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
- **Mobile:** the layout follows the on-screen keyboard, swipe up/down scrolls the output (with tmux this scrolls its
  history; tap the terminal or press `q` to leave scroll mode), and the bar under the terminal has Esc, Tab, a sticky
  **Ctrl** (tap it, then a letter), arrows, `| / ~ - _`, PgUp/PgDn, Home/End, Ctrl-C/D/L/Z and Paste. The page also
  reconnects by itself when the browser was in the background; tmux keeps your session.
- On first start the app writes `~/.tmux.conf` (mouse on, 50k lines of history) if you don't have one. Edit it freely; it won't be overwritten.
  With tmux mouse mode on, select text on desktop by holding **Shift** while dragging.
- It's a terminal, not SSH: no `scp`, `sftp` or port forwarding. Move files with `git`, `curl`/`wget` or the bucket.
- You can install tools with `pip install --user` or `npm`, but only `/data` survives a restart.
  Anything under `/data/home` (for example `~/.local`) persists; system packages don't (add them to `packages.txt`).

## Install as an app (Android)

The site is an installable web app (manifest, icons, service worker). Open the **direct URL**
`https://<user>-<space>.hf.space` in Chrome (not the huggingface.co page, which is an iframe and can't be installed),
log in, then use the **⋮ menu → Install app** (or **Add to Home screen → Install**). It then opens full-screen from your
home screen like any app. It still needs internet and a running Space, so it's a shortcut to the live terminal, not an offline app.

## Files

| File | Purpose |
| --- | --- |
| `app.py` | Login page, terminal page, and WebSocket-to-PTY bridge |
| `requirements.txt` | Empty (comments only); Gradio's own dependencies cover everything |
| `packages.txt` | apt packages: git, curl, wget, tmux, nano, htop, procps |

## ZeroGPU note

A ZeroGPU Space stops at startup with `No @spaces.GPU function detected during startup` unless two things are true:
a function decorated with `@spaces.GPU` exists, and `demo.launch()` actually runs (the check lives inside Gradio's launch).
`app.py` does both, copied from the Huggingface-telegram-downloader `app.py`: a module-level no-op `@spaces.GPU`
function, and an empty `gr.Blocks()` launched with `prevent_thread_lock=True`. The terminal routes are then attached to
Gradio's FastAPI app and moved ahead of Gradio's own routes, so `/` shows the login page and terminal. The GPU is never used.

## Caveats

- **Free tier:** the Space sleeps when idle, and the local disk is wiped on restart. Only `/data` persists.
- **Don't pin `fastapi`/`uvicorn`/`gradio` versions** in `requirements.txt` unless you must; a mismatch with the Gradio SDK version is the most likely cause of build errors.
- **Bucket mounts aren't a real disk.** Config, notes and scripts are fine. Heavy small-file work
  (`npm install`, large `.git` operations) is better done in `/tmp`, then copied back or pushed with `git`.
- **Security:** anyone with `ACCESS_PASSWORD` gets a full shell and can read everything in `/data`,
  including any tokens or keys you store there. Use a strong password and don't share the URL.
- **Hugging Face policy:** Spaces used as general-purpose remote shells or proxies may be removed. Keep usage light.
- If `/data` isn't mounted, the app logs a warning and falls back to ephemeral disk, so check the logs on first boot.
