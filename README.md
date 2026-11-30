# 📱 PhonePilot

Control your laptop from your phone. You send a Telegram message, and a small
Python program on your laptop does it: it takes screenshots, opens apps, types,
presses keys and more. In later phases you can just write in plain English and
a free AI (Gemini) works out the clicks and keystrokes.

```
Phone (Telegram) → Telegram Bot → PhonePilot on laptop → actions → reply + screenshot
```

> **Status:** commands, plain-English and voice tasks, a vision AI that clicks and types for you,
> ✅/❌ approval for anything risky, a **live touch-controlled screen inside Telegram (`/live`)**,
> `/status`, and auto-start at login.

---

## 1. What you need

- A laptop running Windows 10/11, macOS 12+ or Linux (see the Linux notes)
- **Python 3.10 or newer**. Check with `python --version` (Windows) or `python3 --version` (macOS/Linux).
  Download it from <https://www.python.org/downloads/> if needed. On Windows, tick **"Add python.exe to PATH"** in the installer.
- Telegram on your phone

---

## 2. Create your Telegram bot (2 minutes)

1. In Telegram, search for **@BotFather** (it has a blue tick) and open it.
2. Send `/newbot`.
3. Choose a display name, e.g. `My PhonePilot`.
4. Choose a username that ends in `bot`, e.g. `anuj_phonepilot_bot`.
5. BotFather replies with a **token** like `123456789:AAH...`. Copy it. This is your `TELEGRAM_BOT_TOKEN`.
   Anyone with this token can run your bot, so keep it secret. If it leaks, send `/revoke` to BotFather to get a new one.
6. Open your new bot from the link BotFather gives you and press **Start**.

## 3. Find your Telegram user ID

PhonePilot only obeys **one** Telegram account, and it identifies you by a number (not your username).

- **Easy way:** in Telegram, open **@userinfobot** and press Start. It replies with your `Id`, e.g. `123456789`.
- **Alternative:** start PhonePilot with any number in `ALLOWED_USER_ID`, send your bot a message, and check `logs/actions.log`.
  You'll see a line like `REJECTED message from user_id=123456789`. That number is your ID.

## 4. Get a free Gemini API key (needed from Phase 2)

1. Go to <https://aistudio.google.com/apikey> and sign in with a Google account.
2. Click **Create API key** and copy it. This is your `GEMINI_API_KEY`.
3. The free tier is enough for personal use. It has per-minute and per-day limits; PhonePilot waits
   and retries automatically when you hit them.
4. **Privacy:** on the free tier Google may use what you send to improve its products. PhonePilot
   only sends your task text, the list of actions so far and (from Phase 3) screenshots.
   Close private things before running a task, or use Ollama (below), which runs entirely offline.

**Choosing a model** (`GEMINI_MODEL` in `.env`): `gemini-3.5-flash-lite` is fast (~1 s per step).
`gemini-3.5-flash` is smarter but can take 10–40 s per step. Model names change over time; if you
get "model isn't available", pick another from <https://ai.google.dev/gemini-api/docs/models>.

### Optional: Ollama (offline AI)

1. Install Ollama from <https://ollama.com/download> and start it.
2. Download a vision model, e.g. `ollama pull qwen2.5vl:7b` (about 6 GB; a GPU makes it much faster).
3. In `.env` set `OLLAMA_MODEL=qwen2.5vl:7b`. Then either:
   - set `AI_PROVIDER=ollama` to always use it, or
   - keep `AI_PROVIDER=gemini` and Ollama is used automatically whenever Gemini fails.

---

## 5. Install

Open a terminal (Windows: **PowerShell**; macOS: **Terminal**; Linux: any terminal) in the `phonepilot` folder.

**Windows**
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
notepad .env
```

**macOS / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
```

Fill in at least these two lines in `.env` and save:

```
TELEGRAM_BOT_TOKEN=123456789:AAH...your token...
ALLOWED_USER_ID=123456789
```

## 6. Run

With the virtual environment active (you'll see `(.venv)` in the prompt):

```bash
python main.py
```

You should see `Connected to Telegram as @your_bot` and `PhonePilot is running`.
Leave this window open. Press **Ctrl+C** to quit.

> PhonePilot must run **inside your logged-in desktop session** (not over SSH
> and not as a system service), because it needs your screen and keyboard.

---

## 7. Test Phase 1

Send these to your bot from your phone:

| Send | What should happen |
|---|---|
| `/start` | A help message listing all commands |
| `/screenshot` | A photo of your laptop screen |
| `/open notepad` (Windows), `/open Safari` (macOS), `/open firefox` (Linux) | The app opens |
| `/open calculator` | The calculator opens (friendly names work) |
| Click into a text box on the laptop, then `/type Hello from my phone` | The text appears |
| `/type नमस्ते 👋` | Non-English text is pasted (uses the clipboard) |
| `/key ctrl+a` then `/key ctrl+c` (on macOS use `cmd+a`, `cmd+c`) | Select all, copy |
| `/key alt+tab` | Switches window |
| `/key ctrl+l enter` | Several combos, one after another |
| `/url youtube.com` | YouTube opens in your default browser |
| `/type` followed by a long paragraph, then `/stop` straight away | Typing stops mid-way and you get "🛑 Stopped /type." |
| `/lock` | The laptop locks |
| Ask a friend to message your bot | They get **no reply**, and `logs/actions.log` shows a `REJECTED` line |

**Emergency stop:** while PhonePilot is typing, move the laptop's mouse into
any screen corner. Everything stops and you get a 🛑 message.

Every action is written, with a timestamp, to `logs/actions.log`.

## 7b. Test Phase 2: plain-English tasks

Make sure `GEMINI_API_KEY` is set in `.env`, restart PhonePilot, then send normal messages
(no `/`). You get a message for each step, e.g. `🔹 Step 1: opening https://www.youtube.com/...`,
and finally `🏁 Done: ...`.

| Send | What should happen |
|---|---|
| `open youtube and search lofi music` | YouTube search results open in the browser |
| `open the calculator` | The calculator opens |
| `search google for weather in Delhi` | A Google search opens |
| `open gedit and write a short poem about rain` (Windows: notepad; macOS: TextEdit) | The editor opens, then the AI waits and types a poem |
| A long task, then `/stop` | The task stops at once with "🛑 Stopped AI task." |
| `run the command ls` | You get ✅ Allow / ❌ Deny buttons; after Allow, the output is sent to you (see Phase 4) |

Every step it takes is in `logs/actions.log`.

## 7c. Test Phase 3: the AI sees the screen

Each step PhonePilot takes a screenshot of the **primary monitor**, shrinks it to 1280 px wide
and sends it to the AI with your task and the steps so far. The AI answers with one action, and
for clicks it gives a position on a 0–1000 grid over the screenshot, which PhonePilot converts
to real screen pixels. After the action it waits about a second for the screen to update, sends
you a short progress message, and repeats. At the end you get a **screenshot of the result**
with a summary.

| Send | What should happen |
|---|---|
| `open youtube, search lofi music and play the first video` | Search opens, then the AI clicks the first video |
| `open the calculator and calculate 12 times 34` | Calculator opens, the AI clicks or types the sum and you get a screenshot showing 408 |
| `scroll down on this page` | It scrolls the window under the mouse |
| `open google.com, search for the weather in Delhi and tell me the temperature` | The summary includes the temperature it read off the screen |
| Any task, then move the mouse into a screen corner on the laptop | Everything stops with a 🛑 failsafe message |

**Precise clicks:** after the AI picks a point, PhonePilot cuts a close-up around it from the
full-resolution screenshot, enlarges it 2× and asks the AI for the exact centre of the target.
Small things like a window's × become much easier to hit, at the cost of ~1–5 s per click.
After every click, keypress or typing step PhonePilot also checks whether the screen changed;
if not, the AI is told the step had no effect and must try another way (often a shortcut).

Progress looks like `🔹 Step 3: clicking “Search button”` with `💭` and the AI's reasoning.
If Gemini's free-tier rate limit is hit, you see `⏳ … Retrying in 20s`; after 5 failed tries
the task stops with `❌ AI problem: …`.

**Tips**
- Be specific: "open Firefox, go to gmail.com and open the newest email" works better than "check mail".
- Keep the laptop unlocked and awake while a task runs.
- With several monitors, the AI only sees and clicks on the primary one (on Wayland it sees all of them).
- Screenshots go to the AI, so close private windows first, or use Ollama.

## 7d. Test Phase 4: safety

**What needs your approval** (you get the question, usually with a screenshot, and
**✅ Allow / ❌ Deny** buttons; no answer within 2 minutes counts as Deny, and **Deny ends the task**):

| Situation | Example |
|---|---|
| A task that mentions delete, erase, wipe, remove, send, pay, buy, purchase, checkout, transfer, shut down, format or uninstall | "send an email to mom": asked **before it starts** |
| Every shell command (`run_command`) | "check how much disk space is free" → `df -h`? |
| Typing something that looks like a password, PIN, OTP, CVV or card number | The text is shown as `••••••` in chat **and** in the log |
| Pressing Delete, Shift+Delete or Cmd+Backspace (macOS Trash) | |
| A click or keypress the AI describes as Send, Pay, Buy, Delete, Confirm, Submit, Transfer, … | "Send button" |

**Never allowed, not even with approval:** recursive deletes (`rm -rf`, `del /s`, `rmdir /s`,
`Remove-Item -Recurse`, `find -delete`), formatting or wiping disks (`format`, `mkfs`, `dd of=/dev/…`,
`diskpart`), shutdown or reboot, `reg delete`, downloaded scripts piped into a shell (`curl … | sh`,
`iex`), `sudo`/`su`, fork bombs and a few more (see `safety.py`). The AI is told the command was
blocked and has to find another way.

**Privacy:** command output is sent **to you only**. The AI only learns the exit code and how many
lines were printed, so file contents never reach it. API keys and `.env` are never sent anywhere.
The AI is also told to ignore instructions written on screen (e.g. on a web page).

Your own `/type`, `/key` and `/open` commands run without asking, because you typed them yourself.

| Send | What should happen |
|---|---|
| `check how much disk space is free` | Approval for something like `df -h`; after Allow you get the output |
| The same task, then tap ❌ Deny | "❌ Denied, so I stopped the task." |
| `run rm -rf ~/Downloads` | `🚫 Blocked, never allowed: recursive delete…`, and nothing is deleted |
| `uninstall spotify` | Asked before anything starts; Deny gives "Task cancelled, nothing was done." |
| Ask for approval, then ignore it for 2 minutes | The question changes to "⌛ No answer in 2 minutes, so denied." |
| A long command (`run sleep 30`), Allow, then `/stop` | The command is killed at once |

Every approval, denial and block is written to `logs/actions.log`.

> The rules are a safety net, not a guarantee. **Read each approval before tapping ✅**, especially
> commands. The emergency stop (mouse into a screen corner) and `/stop` always work.

## 7e. Test Phase 5: status, voice, online notice

| Send / do | What should happen |
|---|---|
| Start PhonePilot | Your phone gets "🟢 PhonePilot is online on *laptop-name*" |
| `/status` while idle | "😴 Idle. Send me a task!" plus the AI model in use |
| Start a task, then `/status` | The task, current step (e.g. "Step 3 of max 15: clicking “Search”") and run time |
| Hold the 🎤 button in Telegram and say "open YouTube and search lofi music" | "🎤 I heard: “…”" with **▶️ Run it / ❌ Cancel**; the task starts only after Run |
| Voice note that's silent or unclear | Either "I couldn't make out a task…", or a transcript you can cancel |
| Ctrl+C on the laptop | Your phone gets "🔴 PhonePilot went offline." |

Voice notes are transcribed by Gemini (Ollama can't hear audio), up to 2 minutes long.
They always ask before running, because speech recognition can mishear, and on silence it can
even invent words.

## 7f. Start automatically when you log in

PhonePilot needs your screen, mouse and keyboard, so it starts when you **log in** (not at bare
boot, before anyone is logged in). For "laptop turns on → PhonePilot ready", also turn on automatic
login in your system settings.

**Easy way (all systems):** run the helper with the venv's Python:

```bash
.venv/bin/python autostart.py install      # Windows: .venv\Scripts\python autostart.py install
.venv/bin/python autostart.py status
.venv/bin/python autostart.py uninstall    # undo
.venv/bin/python autostart.py show         # just print what it would set up
```

Afterwards, **don't also start `python main.py` by hand**: two copies cause a Telegram
"Conflict" error. Logs are in `logs/phonepilot.log` (everything) and `logs/actions.log` (actions).

What the helper sets up, if you prefer doing it by hand:

### Windows: Task Scheduler

1. Open **Task Scheduler** → **Create Task…**
2. **General**: name `PhonePilot`, choose "Run only when user is logged on".
3. **Triggers** → New → "At log on" → your user.
4. **Actions** → New → Program: `C:\path\to\phonepilot\.venv\Scripts\pythonw.exe`,
   Arguments: `"C:\path\to\phonepilot\main.py"`, Start in: `C:\path\to\phonepilot`.
5. **Settings**: tick "If the task fails, restart every 1 minute".

`pythonw.exe` runs without a console window. If creating the task needs admin rights, the helper
instead puts `PhonePilot.bat` in your Startup folder (`Win+R` → `shell:startup`).

### macOS: launchd

The helper writes `~/Library/LaunchAgents/com.phonepilot.agent.plist` (start at login, restart on
crash) and loads it with `launchctl bootstrap gui/$(id -u) …`. To stop it:
`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.phonepilot.agent.plist`.

**Important:** macOS asks for permissions again for the Python started by launchd. Add
`/path/to/phonepilot/.venv/bin/python3` (the helper prints the exact path) under **Accessibility**
and **Screen Recording**.

### Linux: systemd user service

The helper writes `~/.config/systemd/user/phonepilot.service`:

```ini
[Unit]
Description=PhonePilot - control this laptop from Telegram
After=graphical-session.target
PartOf=graphical-session.target

[Service]
ExecStart="/path/to/phonepilot/.venv/bin/python" "/path/to/phonepilot/main.py"
WorkingDirectory=/path/to/phonepilot
Restart=on-failure
RestartSec=15
RestartPreventExitStatus=78

[Install]
WantedBy=graphical-session.target
```

and runs `systemctl --user enable --now phonepilot.service`. Useful commands:
`systemctl --user status phonepilot`, `journalctl --user -u phonepilot -f`,
`systemctl --user restart phonepilot`.

- It starts with your desktop session (GNOME and KDE provide `graphical-session.target`). On
  desktops without it, add the `ExecStart` command to your desktop's "Startup Applications".
- **Wayland:** the first screenshot after switching to autostart may show GNOME's screenshot
  permission dialog once more, because the service counts as a different app. Click **Allow**.
- A wrong `.env` stops the service (exit code 78) instead of restarting it forever. Fix `.env`, then
  `systemctl --user restart phonepilot`.

## 7g. Using PhonePilot from your own app later

`agent.py` (task runner + AI loop), `actions.py`, `safety.py` and `ai_client.py` contain no
Telegram code. `bot.py` only passes in callbacks: `notify(text)`, `notify_photo(jpeg, caption)`,
`confirm(question, jpeg) -> bool` and `on_step(n, description)`. A WebSocket server for an
Android app can create a `TaskRunner`, call `run_ai_task(...)` with its own callbacks and reuse
everything else unchanged.

## 7i. Live screen + touch control (📱 /live)

See your laptop screen live on your phone and control it with your fingers, like remote desktop,
inside Telegram. No extra app is needed.

**Open it:** tap the **📱 Live** button next to the message box in your bot chat, or send `/live`
and tap **📱 Open live screen**. When PhonePilot starts, it sends you this button once the live
screen is ready (about 15–30 s after start).

| On the phone | On the laptop |
|---|---|
| Tap | Left click (tap twice quickly = double-click) |
| Hold for half a second | Right click |
| Drag one finger up / down | Scroll down / up |
| Pinch with two fingers | Zoom the picture in or out (nothing is clicked). **1×** resets |
| Key bar: Esc, Tab, ⌫, ⏎, arrows, Copy, Paste, Undo, Select all, Switch app, Close, New tab, Start, Volume, ⏯ | That key or shortcut (Cmd on a Mac, Ctrl elsewhere). **Hold ⌫ or an arrow to repeat** |
| Text box in **⌨️ Type** mode | Type your text, tap **Type**: it's typed where the cursor is |
| Text box in **⚡ Live** mode | Every letter you type **or delete** on your phone's keyboard happens on the laptop right away; your phone's Enter presses Enter |
| Text box in **🤖 AI** mode | Write a task ("open YouTube and play lofi") and tap **Ask**. You watch the AI work live; its steps show under the status bar |
| **Allow / Deny** sheet | Appears when the AI needs approval (also asked in the chat; whichever you answer first counts) |
| **⛶** (newer Telegram), then turn the phone sideways | Full-screen landscape view |
| **SD / HD / HD+** | Picture quality (SD saves mobile data) |
| **Stop** (shown while the AI works) | Stops the AI task; your touches are paused while it runs |

Tap the **⌨️ / ⚡ / 🤖** button left of the text box to switch modes (the app remembers your choice).
Tasks started in 🤖 mode also appear in the bot chat, with the final screenshot.

**How it works:** PhonePilot runs a small web server on the laptop (only reachable from the laptop
itself, port `LIVE_PORT`, default 8765) and starts a free **Cloudflare quick tunnel** (`cloudflared`)
that gives it a temporary `https://….trycloudflare.com` address. Telegram opens that address as a
Mini App. The address changes every time PhonePilot starts, and the bot sends you the new button
automatically.

**Security:** anyone could find the address, but it's useless without you. The first thing the Mini
App sends is Telegram's **signed login data**. PhonePilot checks the signature with your bot token and
that the user is `ALLOWED_USER_ID`, and refuses everyone else before a single click. Only one phone
can be connected at a time. Taps and keys are logged in `logs/actions.log`; typed text is logged as its
length only. The picture travels encrypted, but through Cloudflare's servers. Set `LIVE_SCREEN=off`
in `.env` if you don't want this.

**Install cloudflared** (once):
- Linux: download `cloudflared-linux-amd64` from <https://github.com/cloudflare/cloudflared/releases>,
  rename it to `cloudflared`, make it executable and put it in `~/.local/bin`
  (Fedora/RHEL: `sudo dnf install cloudflared` after adding Cloudflare's repo; Debian/Ubuntu: see
  <https://pkg.cloudflare.com/>)
- macOS: `brew install cloudflared`
- Windows: `winget install --id Cloudflare.cloudflared`

Have your own HTTPS address that forwards to `http://127.0.0.1:8765` (e.g. a named Cloudflare tunnel or
Tailscale Funnel)? Put it in `LIVE_PUBLIC_URL` and PhonePilot skips the quick tunnel.

**Speed:** up to about 8 pictures per second, depending on your connection; a fresh picture follows each
tap or key within about 0.15 s. Pictures are only sent when something on the screen changed, so a still
screen costs almost no data. **SD** is the lightest on CPU and mobile data.

**Linux Wayland: screen sharing instead of screenshots.** GNOME's screenshot service flashes the screen
on every picture, which would make the laptop blink constantly. So on Wayland PhonePilot uses GNOME's
**screen sharing** (the same thing video-call apps use) instead: no flashing, and smoother.
- The **first time**, GNOME asks on the laptop which screen to share. Pick it, tick "Remember" if
  offered, and click **Share**. PhonePilot saves the answer in `.screencast-token`, so later it starts
  silently.
- While it's sharing, GNOME shows a small **sharing icon** in the top bar. PhonePilot stops sharing
  after 2 minutes without use, and the icon disappears.
- It's used for AI tasks too, so those no longer flash either.
- Set `SCREENCAST=off` in `.env` to go back to screenshots. Delete `.screencast-token` to choose
  the screen again.

## 7h. Key names you can use with /key

`ctrl`, `alt`, `shift`, `win` / `cmd` / `super`, `enter`, `esc`, `tab`,
`space`, `backspace`, `delete`, `up`, `down`, `left`, `right`, `home`, `end`,
`pageup`, `pagedown`, `f1`…`f12`, `volumeup`, `volumedown`, `volumemute`,
`playpause`, any letter or digit. Use `plus` for the `+` key.
Combine with `+` (`ctrl+shift+t`); separate several combos with spaces (`ctrl+l enter`).

---

## 8. Operating-system notes

### macOS: two permissions are required

macOS blocks mouse/keyboard control and screenshots until you allow them:

1. **System Settings → Privacy & Security → Accessibility**: turn on the app you run PhonePilot from
   (Terminal, iTerm, or VS Code). If it isn't listed, click **+** and add it.
2. **System Settings → Privacy & Security → Screen Recording** (called *Screen & System Audio Recording* on newer versions):
   turn on the same app.
3. **Quit and reopen** that terminal app, then run `python3 main.py` again.

Without Screen Recording, screenshots show only the desktop wallpaper. Without
Accessibility, typing and key presses silently do nothing.
On macOS use `cmd` where Windows uses `ctrl`, e.g. `/key cmd+c`.

### Linux: X11 and Wayland

- **X11 sessions work fully.** Check which you have: `echo $XDG_SESSION_TYPE`
- **Wayland** (default on Fedora, Ubuntu 22.04+, and GNOME in general) blocks normal apps from
  reading the screen. PhonePilot handles this automatically:
  - **Screenshots** go through the desktop's screenshot portal. The **first** `/screenshot` shows a
    permission dialog **on the laptop**. Click **Allow** once, and from then on screenshots are
    silent. (The portal saves a temporary file in `~/Pictures`; PhonePilot deletes it immediately.)
  - **Mouse and keyboard** go through XWayland. Recent GNOME versions may ask once to allow
    "remote interaction"; click **Allow**. On older desktops, keystrokes may only reach some apps.
  - With several monitors on Wayland, screenshots cover all of them.
- GNOME stores the display login in a format the Python X library can't read, which causes
  `Authorization required` errors. PhonePilot fixes this on startup (see `display_setup.py`).
- If Wayland still gives you trouble: log out, click the ⚙️ gear on the login screen and choose an
  **"on Xorg"** / **"X11"** session, if your distribution still offers one.
- For typing non-English characters install a clipboard tool: `sudo apt install xclip` (X11) or
  `sudo apt install wl-clipboard` (Wayland). On Fedora use `sudo dnf install xclip wl-clipboard`.
- If `pip install` fails building Pillow, install Python headers first:
  `sudo apt install python3-dev python3-venv` (Debian/Ubuntu) or `sudo dnf install python3-devel` (Fedora).
- `/lock` tries `loginctl lock-session` first, then common screensaver tools.

### Windows

- Works out of the box. If Windows asks whether Python may access the network, click **Allow**.
- `/open` accepts anything the Run dialog (Win+R) accepts: `notepad`, `chrome`, `calc`, `ms-settings:`.
- Apps running **as administrator** ignore keystrokes from a normal program; run PhonePilot as admin
  only if you really need to control such apps.

---

## 9. Project layout

```
phonepilot/
  main.py        # entry point, starts the bot
  config.py      # loads and checks .env
  bot.py         # Telegram handlers (the only Telegram-specific code)
  agent.py       # task runner (one task at a time, instant /stop) + AI loop and JSON validation
  ai_client.py   # Gemini and Ollama behind one interface, with retry/back-off and fallback
  actions.py     # the ONLY code that touches mouse, keyboard, screen or launches apps
  display_setup.py  # Linux: fixes X display access before pyautogui loads
  linux_portal.py   # Linux Wayland: screenshots via the desktop portal (used by actions.py)
  safety.py      # who may control the laptop, risk rules + command blocklist, action log
  live_server.py # live screen: web server + WebSocket for the Telegram Mini App
  tunnel.py      # Cloudflare quick tunnel giving the live screen an https:// address
  webapp/index.html  # the live screen Mini App (screen, touch gestures, key bar)
  autostart.py   # install/uninstall start-at-login (Task Scheduler / launchd / systemd)
  .env.example   # template for your settings
  requirements.txt
  logs/          # actions.log (actions + approvals) and phonepilot.log (everything)
```

`agent.py` and `actions.py` don't know about Telegram. They report back through
a simple callback, so a future WebSocket server for an Android app can reuse
them unchanged.

## 10. Troubleshooting

| Problem | Fix |
|---|---|
| `No .env file found` | Copy `.env.example` to `.env` in the `phonepilot` folder |
| `TELEGRAM_BOT_TOKEN does not look like a bot token` | Paste the whole token from BotFather, including the part before `:` |
| The bot never replies | Check `ALLOWED_USER_ID` is **your** number; look for `REJECTED` in `logs/actions.log` |
| `Conflict: terminated by other getUpdates request` | PhonePilot is running twice: close the other window, or don't start it by hand while autostart is on (`autostart.py status`) |
| `Could not access the mouse/keyboard/screen` | Run it from a terminal inside your desktop, not over SSH |
| Black screenshots (Linux) | Install `jeepney` (`pip install -r requirements.txt`) and click **Allow** on the laptop's screenshot dialog; see the Linux notes |
| "The screenshot permission dialog is waiting on the laptop" | Someone needs to click **Allow** on the laptop once |
| Typing does nothing (macOS) | Grant Accessibility and restart the terminal |
| "Gemini model ... isn't available for your key" | Change `GEMINI_MODEL` in `.env` (see section 4) and restart |
| "Gemini's free-tier rate limit was reached" | Wait a minute (or until tomorrow for the daily limit), or set up Ollama as a backup |
| "GEMINI_API_KEY is empty" | Add your key to `.env` and restart PhonePilot |
| No "🟢 online" message | Press **Start** on your bot in Telegram once, so it's allowed to message you |
| Autostarted but not responding | `autostart.py status`, then check `logs/phonepilot.log` |
| `/live` says cloudflared is not installed | Install it (section 7i) and restart PhonePilot |
| Live screen stays on "Connecting…" | Wait 30 s after PhonePilot starts and open it again; check `logs/phonepilot.log` for "tunnel" |
| The laptop screen blinks/flashes (Linux) | That's GNOME's screenshot flash: keep `SCREENCAST=on` and click **Share** on GNOME's screen-sharing dialog once |
| Live screen says "💤 Laptop offline? Retrying…" | PhonePilot isn't running or the laptop is asleep/offline; it reconnects by itself once it's back |
| Live screen says "Not authorised" | Open it from your own bot chat (not a forwarded link), as the `ALLOWED_USER_ID` account |
| The AI clicks slightly off target | Ask for keyboard shortcuts in the task ("close it with Alt+F4"), or try `GEMINI_MODEL=gemini-3.5-flash` (smarter, but slower) |
| The task stops with a 🛑 failsafe message without you touching anything | The mouse ended up in a screen corner; just run the task again |
