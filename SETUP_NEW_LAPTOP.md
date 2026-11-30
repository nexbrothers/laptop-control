# PhonePilot: set up on a new laptop

A short checklist to get PhonePilot running on another laptop. Full details are in `README.md`.

> **One laptop at a time.** A Telegram bot token can only be used by one running PhonePilot.
> Stop it on the old laptop first (`systemctl --user disable --now phonepilot`), or create a
> second bot with @BotFather for the new laptop.

---

## 1. Copy the project

Copy the `phonepilot` folder to the new laptop, **without** these (they are per-laptop):

- `.venv/` (recreated in step 3)
- `logs/`
- `.screencast-token`

Keep your `.env` file if you want to reuse the same bot and keys (see the warning above).

## 2. Install the basics

**Fedora**
```bash
sudo dnf install python3 python3-devel gstreamer1-plugins-good pipewire-gstreamer xclip wl-clipboard
```

**Ubuntu / Debian**
```bash
sudo apt install python3 python3-venv python3-dev gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-pipewire xclip wl-clipboard
```

**macOS**: install Python 3.10+ from <https://www.python.org/downloads/> and Homebrew from <https://brew.sh>.

**Windows**: install Python 3.10+ from <https://www.python.org/downloads/> and tick **"Add python.exe to PATH"**.

## 3. Install PhonePilot

**Linux / macOS**
```bash
cd phonepilot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**Windows (PowerShell)**
```powershell
cd phonepilot
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

## 4. Install cloudflared (for the 📱 Live screen)

- **Linux**: download `cloudflared-linux-amd64` from
  <https://github.com/cloudflare/cloudflared/releases>, then:
  ```bash
  mkdir -p ~/.local/bin && mv ~/Downloads/cloudflared-linux-amd64 ~/.local/bin/cloudflared && chmod +x ~/.local/bin/cloudflared
  ```
- **macOS**: `brew install cloudflared`
- **Windows**: `winget install --id Cloudflare.cloudflared`

## 5. Fill in `.env`

If you didn't copy it, create it from the template:
```bash
cp .env.example .env
```

| Setting | Where to get it |
|---|---|
| `TELEGRAM_BOT_TOKEN` | @BotFather → `/newbot` (or reuse the old one, but only one laptop at a time) |
| `ALLOWED_USER_ID` | @userinfobot in Telegram (your number, same on every laptop) |
| `GEMINI_API_KEY` | <https://aistudio.google.com/apikey> (the same key works on every laptop) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` (fast, free) |

Optional backup AI: install Ollama, run `ollama pull qwen2.5vl:7b`, and set `OLLAMA_MODEL=qwen2.5vl:7b`.

## 6. Test it once by hand

```bash
.venv/bin/python main.py
```

On your phone, open your bot and send `/start`, then `/screenshot`.

**First-time permission dialogs on the laptop (click Allow or Share once each):**

- **Linux Wayland (GNOME)**: a screenshot permission dialog, then a screen-sharing dialog (pick your
  screen, tick "Remember", click **Share**). GNOME may also ask to allow remote interaction.
- **macOS**: System Settings → Privacy & Security → turn on **Accessibility** and **Screen Recording**
  for your terminal app, then restart the terminal.
- **Windows**: allow Python through the firewall if asked.

Press **Ctrl+C** when it works.

## 7. Start automatically at login

```bash
.venv/bin/python autostart.py install
```
(Windows: `.venv\Scripts\python autostart.py install`)

After this, **don't run `main.py` by hand again**. Day-to-day commands on Linux:

| To… | Run |
|---|---|
| Restart | `systemctl --user restart phonepilot` |
| Check status | `systemctl --user status phonepilot` |
| Watch the log | `journalctl --user -u phonepilot -f` |
| Stop | `systemctl --user stop phonepilot` |

On Linux, the service counts as a new app, so GNOME may ask for screen sharing once more the
first time you open 📱 Live. Click **Share**.

## 8. Keep it reachable

- Turn off automatic sleep while plugged in (Linux: **Settings → Power → Automatic Suspend**).
- For "laptop on = PhonePilot ready", turn on automatic login (**Settings → Users → Automatic Login**).

## 9. Final check from your phone

1. "🟢 PhonePilot is online" arrives after login.
2. "📱 Live screen is ready" arrives about 20–40 s later; open it and tap around.
3. Send `open the calculator and calculate 12 times 34, then close it`.
4. Send `check how much disk space is free` and tap ✅ Allow.

## Quick fixes

| Problem | Fix |
|---|---|
| `Conflict: terminated by other getUpdates request` | PhonePilot is running on another laptop or twice here; stop the other one |
| Laptop screen blinks (Linux) | Install `pipewire-gstreamer` (or `gstreamer1.0-pipewire`) and click **Share** on GNOME's dialog |
| `/live` says cloudflared is not installed | Do step 4, then restart PhonePilot |
| Bot never replies | Check `ALLOWED_USER_ID`; look for `REJECTED` in `logs/actions.log` |
| `Gemini model … isn't available` | Change `GEMINI_MODEL` in `.env`, then restart |
