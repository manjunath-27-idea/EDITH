# E.D.I.T.H. Local (v2.0.0)

A single-file, **offline-by-default Windows desktop assistant**. One language
(Python), one file (`edith.py`), no cloud service required and no AI API unless
*you* switch one on. Device control runs locally through Win32 APIs; speech
recognition and text-to-speech run locally on the PC.

- **UI:** dark Tkinter bubble that stays **always on top** of every application
  window, with a live state badge and room for long replies.
- **Wake word:** say **“hi edith”** to wake it hands-free.
- **Voice:** local Whisper speech-to-text with live streaming text for long
  speech (up to 2 minutes), multi-turn conversation, dictation anywhere, and a
  **smooth neural female/male voice** (Microsoft Ava/Guy via `edge-tts`) with
  offline local fallback. The name is spoken as one smooth word **“Edith”**, and
  `spell your name` spells **E. D. I. T. H.**
- **Confident persona:** strong, self-assured introduction and decisive replies
  in every command — *“I am E.D.I.T.H. — Even Dead, I'm The Hero.”*
- **Laptop map:** drives, shell folders, home folders, Start Menu / registry apps
  and a cached file & folder index — plus **search everywhere** across all drives.
- **Per-app controls:** confirmed shortcut maps for the apps you use, with an
  honest list of what each app **can** and **cannot** do.
- **Browser / file manager on this PC:** **Kestrel** for web browsing and **Arke**
  for folders. File Explorer and Microsoft Edge are not used by EDITH.
- **Web navigation:** Kestrel's own loopback API + site search (YouTube, GitHub,
  Wikipedia, Reddit, Amazon, Flipkart, Google), plus music/media keys, Spotify
  URIs, Windows Settings pages, calendar and date/time.
- **Personalization:** remembers your name, preferences and notes, learns which
  apps/places you use, and keeps recent conversation context.
- **Reminders & timers:** persistent, with desktop notification, bell and spoken
  reminder — and missed reminders are announced at next startup.
- **Updates & crash reports:** local update manifest check, “what’s new” on
  startup/upgrade, local crash log, and an introduction after an unexpected
  shutdown or interruption.
- **Optional AI layer (off by default):** any OpenAI-compatible endpoint; only
  used for free-form requests the local router does not recognise.

---

## Requirements

| Item | Notes |
|---|---|
| OS | Windows 10/11 (uses Win32 APIs, SAPI/OneCore, Tkinter) |
| Python | 3.10+ for running from source; tested on Python 3.13 |
| Packages | `psutil`, `pywin32` (SAPI/OneCore voices), `PyAudio` (mic); `PyInstaller` only for building |
| Optional (recommended) | `edge-tts` >= 7.4.2 + `ffmpeg`/`ffplay` for the smooth neural voice (default `auto` falls back to local voices if unavailable) |
| Speech-to-text | Local Whisper model at `%USERPROFILE%\.cache\whisper\<model>.pt` |
| Build | `python build.py` (one-folder) or `python build.py --onefile` |

The built `dist\EDITH\EDITH.exe` bundles Tkinter, psutil, PyAudio and pywin32
SAPI/OneCore. Heavy ML packages are excluded; the microphone button and wake
word reuse the locally cached Whisper model through the system Python. Without
Python the exe still does everything except local speech-to-text/wake word.

---

## Quick Start

```powershell
python edith.py                        # run from source
python edith.py --selftest             # 140 command-dispatch checks, no side effects
python edith.py --version              # print EDITH version
python edith.py --test-voice           # local voice check (female default)
python edith.py --test-voice --voice=male
python edith.py --crash-report         # print local crash/interruption log summary
```

Or double-click `run_edith.bat`: it runs `dist\EDITH\EDITH.exe` when built,
otherwise `pythonw edith.py` (or `python edith.py`).

### Build a standalone exe

```powershell
python build.py              # dist\EDITH\EDITH.exe  (~28 MB folder, fast start)
python build.py --onefile    # dist\EDITH.exe        (~12 MB, slower first start)
```

---

## Using EDITH

### The always-on-top bubble

EDITH sits above other application windows (`always_on_top` is on by default and
is re-asserted every 2 seconds). It never steals a reply: command responses are
printed **and** spoken, long replies wrap onto multiple lines, and the bubble
grows upward so its bottom edge stays in place.

| State badge | Meaning |
|---|---|
| `● IDLE` | Waiting for a command |
| `● DICTATION ON` | Dictation mode is active; mic transcripts will be typed literally |
| `● LISTENING` | Microphone is recording (shows elapsed seconds and live partial text) |
| `● THINKING` | Transcribing speech or processing a command |
| `● TYPING` | Inserting dictated text into the active window |
| `● SPEAKING` | EDITH is speaking a reply |

- Every result shown in the bubble is the same text handed to the speaker,
  including the startup line (time-of-day greeting, your name if known, any
  update notice, and any missed reminders or crash/recovery notice).
- While EDITH types into another window it briefly steps out of the way
  (`before_typing`), then comes back on top with the result.
- `Esc` clears the input and message but keeps the bubble visible.
- `Alt+E` shows/hides the bubble from anywhere. Drag the top strip to move it.
- `✕` quits (and records a clean shutdown).

### Wake word (“hi edith”)

- While EDITH is running and the local Whisper model is available, a background
  listener records short clips and checks for the wake phrase **“hi edith”**
  (also accepts “hey edith”, “hello edith”, “ok edith” from Whisper).
- Say **“hi edith”** alone → EDITH answers “Yes? Listening...” and starts the
  main microphone automatically.
- Say **“hi edith, open notepad”** or **“hi edith what time is it”** → the rest
  of the sentence is routed like a typed command (or typed literally if
  dictation mode is ON).
- The wake listener pauses automatically while EDITH is listening, thinking,
  typing or speaking so it never reacts to its own voice.
- Disable with `"wake_word_enabled": false` in config (it also stays idle when
  the Whisper model is missing).

### Voice input, long speech and streaming text

- Click **MIC** (or press `Ctrl+Alt+Space`) and speak. The equalizer and badge
  show `● LISTENING`; while you talk, elapsed time and **live partial
  transcript** appear in the bubble (about every 1.5 s).
- Long speech is supported: recording runs up to `long_speech_seconds`
  (default **120 s**) and stops automatically after a short silence
  (~1.25 s), or immediately when you click **STOP** / press `Ctrl+Alt+Space`
  again.
- After recording, the full clip is transcribed locally and shown as
  `● THINKING`.
- **Command mode:** the transcript is routed like typed text — say
  `open notepad`, `go to downloads`, `type hello in kestrel`, etc.
- **Dictation mode:** say `dictate` / `start dictation`, or press
  `Ctrl+Alt+D`. EDITH shows `● DICTATION ON`. Every MIC/wake transcript is then
  typed **literally into the active window** — words like “open” or “save” are
  not executed as commands. Say/type `stop dictation` or press `Ctrl+Alt+D`
  again to stop.

### Dictation and typing everywhere

- Typing works into whichever window is active when EDITH types. Clipboard
  paste is terminal-aware (`Ctrl+Shift+V` in Windows Terminal, cmd, PowerShell,
  etc.; `Ctrl+V` everywhere else) and your previous clipboard is restored.
- If clipboard paste fails or is blocked, EDITH falls back to Windows
  `SendInput` Unicode typing (`type_unicode`), which works in more apps and
  supports arbitrary characters. Force it with `"typing_method": "unicode"`.
- `open <app> and type ...`, `type ... in <app>`, `switch to <app> and type ...`
  focus/launch the app and type into it.

### Male and female voices (smooth “E.D.I.T.H.” voice)

- **Pronunciation:** EDITH is spoken as one smooth word **“Edith”** (never
  split letter-by-letter in normal replies), like a strong, confident AI.
  When you ask `spell your name`, it answers **“E. D. I. T. H. — Even Dead,
  I'm The Hero.”** `what does edith stand for` gives the full form.
- **Default smooth voice:** `voice_gender: "female"` uses **`en-US-AvaNeural`**
  (warm, calm, smooth) through Microsoft neural TTS (`edge-tts`), slightly
  slower (`-2%`) and softer (`-2 Hz`) for a composed, confident delivery. Male uses
  `en-US-GuyNeural`. If the network or `edge-tts` is unavailable (note: old
  `edge-tts` 7.2.x can get HTTP 403 — upgrade with
  `python -m pip install -U edge-tts`), EDITH automatically falls back to local
  Windows OneCore/SAPI voices so it never goes silent.
- `voice_gender` selects **female** (default) or **male**. `tts_engine` selects:

| Engine | What it uses | Notes |
|---|---|---|
| `auto` (default) | Smooth Microsoft neural voice via `edge-tts` first, then local OneCore (male Mark/David/Guy, female Aria/Zira/Heera/Jenny), then Desktop SAPI | Smooth by default; falls back automatically offline |
| `edge` | Microsoft neural voices via `edge-tts` (`en-US-AvaNeural` female / `en-US-GuyNeural` male) | Online; needs `edge-tts` + `ffplay`. Falls back to local if blocked |
| `sapi` | Local Windows OneCore/Desktop SAPI voices only | Fully offline, older sound |

The built exe stays small: it reuses the system Python’s `edge-tts` for neural
speech (and for Whisper STT). Set `"tts_engine": "sapi"` if you want no network
TTS at all.

### Confident personality

- The startup / wake greeting is a strong introduction:
  *“Good evening. I am E.D.I.T.H. — Even Dead, I'm The Hero. Every system on this
  machine is online and answers to me. Give me a command, and I will get it
  done.”* Your name is included if remembered.
- `who are you` / `introduce yourself` gives the same strong identity.
- Every short reply ends with a confident closer — e.g. `Done.`, `Handled.`,
  `Consider it done.`, `As ordered.`, `Locked in.`, `That's certain.`; failures
  are firm and never guessy (`I don't guess — give me the exact target.`).
- The optional AI layer is also instructed to speak decisively with quiet
  authority and never sound unsure.
- Set `"confident_persona": false` in config to turn off the reply closers.

Voice commands / settings:

- `use male voice`, `use female voice`, `use voice david` (any local voice name),
  `voice status`, `voice on`, `voice off`
- `speak faster` / `speak slower` / `set voice speed 2` (`voice_speed` −10..10;
  old configs with SAPI-style 0..300 values are migrated automatically)
- `set volume 70` (`voice_volume` 0.0–1.0 in config)

### Multi-turn conversation

EDITH keeps context between commands:

- `repeat` / `do that again` repeats the last command.
- `open it` reopens the last app/URL/folder; `close it` closes the last app.
- `what about youtube?` / `open that` switches to a related target.
- Recent turns are saved to `conversation_history.jsonl` and supplied to the
  optional AI layer (together with memory) so follow-up questions have context.

### Search everywhere

- `search everywhere for resume`, `find notes.txt anywhere`,
  `search all drives for project` — checks the cached laptop index first, then
  walks all fixed/removable drives (bounded to ~7 seconds / 12 results) and
  shows the matches as clickable chips (`go to <path>`).

### Web navigation and browser commands

- `open youtube`, `go to github.com`, `open gmail`, `open https://...` open in
  **Kestrel**.
- `search youtube for python tutorial`, `youtube search lofi`,
  `google search for cats` open a site search in Kestrel.
- How EDITH reaches Kestrel (in order, each step verified before moving on):
  1. **Kestrel loopback API** — reads `%LOCALAPPDATA%\Kestrel\api.json`
     (host/port/pid), checks the PID is alive, then `POST /api/tabs/new?url=...`
     or `POST /api/navigate?url=...`.
  2. **Kestrel CLI URL argument** when Kestrel is not running (single-instance
     forwarding).
  3. Focus Kestrel and type the URL into its address bar.
  4. Launch Kestrel, then type the URL.
  5. Last resort: Windows URL handler (default browser).
- `search for ai news` / `google ...` uses web search and is refused while
  `allow_browser_search` is `false` (offline default); explicit site navigation
  and site search go to Kestrel.
- Existing browser/app shortcuts still work: `new tab in kestrel`,
  `reload page in browser`, `find in page in chrome`, etc.

### Spotify, media keys and volume

- `play music`, `play` / `resume` → starts Spotify (`spotify:` URI) and sends
  the media play/pause key.
- `play despacito`, `play song despacito on spotify`, `spotify play ...` →
  opens `spotify:search:` for that query. Choose a result in Spotify, then say
  `play` / `next song`.
- `pause music`, `next song`, `previous track`, `what's playing`.
- `volume up`, `volume down`, `mute` use Windows global volume keys.
- **Honest limitation:** without a Spotify Web API token/OAuth setup EDITH
  cannot read the actual track list, play a specific track directly, or control
  Spotify’s internal queue. Media keys control whatever app is playing.
  `what's playing` reads Spotify’s window title when visible and otherwise says
  metadata needs the Web API.

### Calendar, date and time

- `what time is it`, `what is today's date`, `date and time` — from the local
  system clock/timezone.
- `what's on my calendar`, `my schedule` — reports today’s date and scheduled
  EDITH reminders, and suggests opening the Windows Calendar app.
- `open calendar` launches the Windows Calendar app via its `outlookcal:` URI.
- **Honest limitation:** reading real Outlook/Windows Calendar events needs
  Microsoft Graph/OAuth; EDITH does not sign in or read your mailbox/calendar
  without that.

### Windows Settings pages (app APIs)

- `open wifi settings`, `open bluetooth settings`, `open display settings`,
  `show sound settings`, `open notifications settings`, `open privacy settings`,
  `open windows update settings`, `open default apps settings`, etc. use official
  `ms-settings:` URIs. `open settings` opens the main Settings app.

### Personal memory

- `my name is <name>` → remember your name (`call me ...` works too).
- `remember my favorite color is blue` → stores a preference;
  `remember that I like tea` → stores a note.
- `what is my name`, `who am i`, `what is my favorite color`,
  `what do you remember about tea`, `show memory` → recall it.
- `forget my favorite color`, `forget everything` → remove saved data.
- Memory lives locally in `memory.json`; it also tracks most-used apps/places.
  Disable with `"memory_enabled": false`.

### Reminders and timers

- `remind me in 10 minutes to stretch`
- `remind me at 5:30 pm to call mom`
- `remind me tomorrow at 9 am to meet`
- `set a timer for 30 seconds` / `set a timer for 5 minutes`
- `show reminders`, `cancel reminder 1`, `clear reminders`
- When due: topmost bubble message, bell, Windows toast notification, and spoken
  reminder. Reminders persist in `reminders.json`; reminders missed while EDITH
  was closed are announced at the next startup. Disable with
  `"reminders_enabled": false`.

### Updates, crash reports and startup recovery

- `what's new` / `version` shows the current version and release notes.
- `check for updates` checks (only when asked) a local
  `%USERPROFILE%\.edith-assistant\update.json` and/or the configured
  `update_url` (JSON with `version`, `notes`, `url`). It never downloads or
  installs silently; to update, rebuild with `python build.py` or fetch the
  listed URL yourself.
- Startup notices: when EDITH starts it:
  - detects if the previous session ended without a clean shutdown
    (`session.json` left `clean: false` and PID gone — e.g. killed, crash or
    power loss) and logs/says an interruption notice;
  - announces any missed reminders;
  - shows what’s new when the version changes, and a local update notice if
    `update.json` advertises a newer version.
- Crash reporting is **local only** (`crash.log`): uncaught exceptions, thread
  exceptions, task/voice errors and unclean shutdowns are appended as JSON
  lines with time/version/details. Nothing is uploaded.
- `crash report` / `why did you crash` reads the log; `clear crash log` clears
  it; CLI `--crash-report` prints the same summary.

---

## Commands

| Area | Example commands |
|---|---|
| Apps | `open kestrel`, `open arke`, `open chrome`, `open notepad`, `open vs code`, `open antigravity ide`, `open calendar`, `open spotify`, `close notepad`, `close active window` |
| Navigation | `go to downloads`, `go to c drive`, `go to antigravityprojects`, `navigate to C:\Users\me\Desktop`, `open folder downloads`, `go to parent folder` |
| Explore | `where am i`, `go up`, `go back`, `go forward` |
| Laptop map | `drives`, `show places`, `map`, `refresh map` |
| Find files | `find edith`, `find my resume`, `locate notes`, `search files for report`, `search everywhere for resume`, `find notes.txt anywhere` |
| Web / Kestrel | `open youtube`, `go to github.com`, `search youtube for python tutorial`, `google search for cats`, `new tab in kestrel`, `reload page in browser` |
| Media / Spotify | `play music`, `play despacito`, `pause music`, `next song`, `previous track`, `what's playing`, `volume up`, `volume down`, `mute` |
| Settings | `open wifi settings`, `open bluetooth settings`, `open display settings`, `open settings` |
| Date / time / calendar | `what time is it`, `what is today's date`, `date and time`, `what's on my calendar`, `open calendar` |
| Memory | `my name is Manjunath`, `who am i`, `remember my favorite color is blue`, `what is my favorite color`, `show memory`, `forget everything` |
| Reminders | `remind me in 10 minutes to stretch`, `remind me at 5:30 pm to call mom`, `set a timer for 30 seconds`, `show reminders`, `cancel reminder 1`, `clear reminders` |
| Voice | `use male voice`, `use female voice`, `voice status`, `voice off`, `voice on`, `speak faster`, `speak slower`, `set volume 70` |
| Identity | `who are you`, `introduce yourself`, `spell your name`, `what does edith stand for` |
| Updates / crash | `check for updates`, `what's new`, `version`, `crash report`, `clear crash log` |
| Typing | `type hello world`, `type hello and press enter`, `open notepad and type meeting notes`, `type hello world in kestrel`, `switch to kestrel and type hello`, `type in notepad: meeting at five` |
| Dictation | `dictate`, `stop dictation` (also `Ctrl+Alt+D`) |
| Windows | `minimize window`, `maximize window`, `snap window left`, `snap window right`, `show desktop`, `switch window` |
| Files | `create folder named Project Alpha`, `create file notes.txt`, `list files in downloads`, `list files in anti gravity projects` |
| Dialogs | `click next`, `click install`, `click ok`, `click finish`, `click cancel`, `click escape` |
| System | `system status`, `battery`, `screenshot` |
| Per-app controls | `new tab in kestrel`, `reload page in browser`, `find in page in kestrel`, `zoom in in kestrel`, `command palette in antigravity ide`, `save file in notepad` |
| What an app can do | `controls here`, `controls for kestrel`, `what can you do in arke`, `what can you do in antigravity app`, `show app controls` |
| Conversation | `repeat`, `open it`, `close it`, `what about youtube` |
| AI (off by default) | `ai status`, `ask ai <question>`, or any free-form sentence once AI is connected |
| Web search (off by default) | `search for ai news` — politely refused while `allow_browser_search` is `false` |

Wake words and politeness are stripped automatically, so `hey edith, please open
kestrel` works like `open kestrel`. Bare greetings (`hello`, `hi`, `good
morning`) get a time-of-day greeting with your name if remembered.

If EDITH is not sure which app or folder you mean (for example `go to blender`
matches both a setup folder and a projects folder), it shows clickable choice
chips instead of guessing; click one or type `first` / `second`.

`close *`, unknown names and protected system processes (Explorer, LSASS, etc.)
are refused. Closing an app asks its visible windows to close first (`WM_CLOSE`)
so unsaved work can be saved; background/tray apps are terminated by exact
image name only.

---

## Per-Application Control Maps

Every known app has a profile (`AppProfile`): how to recognise it (process
names and spoken names), what it supports, and which shortcuts are safe to send.
EDITH only sends shortcuts in that map — it never guesses.

| App | Spoken names / notes | Confirmed controls |
|---|---|---|
| **Kestrel** (this PC's browser) | `kestrel`, `kestral`, `browser`, `web browser` | new/close tab, next/previous tab, reload, address bar, find in page, zoom in/out/reset, history, developer tools (`F12`), print, back/forward, copy/paste |
| **Arke** (this PC's folder browser) | `arke`, `file manager`, `files`, `file explorer` | navigation: go up, go back, go forward |
| Google Chrome | `chrome`, `google chrome` | standard browser set (tabs, reload, address bar, find, zoom, history, devtools, back/forward, save, print, copy/paste) |
| Mozilla Firefox | `firefox` | same browser set with Firefox private window |
| Visual Studio Code | `vs code`, `code editor` | command palette, quick open, new file, save/save as, find/replace, terminal panel, sidebar, explorer panel, search in files, settings, zoom, tabs, copy/paste, print |
| Antigravity IDE | `antigravity ide`, `gravity ide`, `agy` | VS Code-based editor shortcuts (same editor set) |
| Antigravity (standalone app) | `antigravity app`, `gravity app` | no confirmed shortcut map yet — type, open, close and window control only |
| Notepad | `notepad`, `notes` | new file/tab, close tab, save/save as, find/replace, zoom, copy/paste, print |
| Windows Terminal | `windows terminal`, `terminal`, `wt` | new/close tab, next/previous tab, copy/paste, clear, new window |
| Command Prompt / PowerShell / Paint | — | type, open, close, window control only until shortcuts are confirmed |
| Microsoft Word / Excel | `word`, `excel` | save, save as, new file, find, print, copy/paste |

**Kestrel is the default web browser in EDITH.** Microsoft Edge was removed:
`open edge`, `microsoft edge`, `ms edge` and generic `browser` route to Kestrel.

**Arke is the folder browser.** File Explorer is disabled: `open file explorer`
routes to Arke, and `close explorer` is refused. Chrome and Firefox still work
if you name them explicitly.

### What is here and what is not

- `controls here` / `controls for <app>` lists what the app **can** do, followed
  by what is **not** in its map. Example: Kestrel has no new-window,
  private-window or save-page shortcut, so those are listed as not supported.
- Unsupported actions are refused with a clear reason and no keys are sent.
  Example: `new folder in arke` is refused because Arke's new-folder shortcut
  has not been confirmed.
- For an app with no profile, EDITH says it has no control map; only universal
  actions (type, open, close, window control) are available.
- Generic words like `browser`, `editor` or `file manager` prefer the matching
  app already in front, then fall back to Kestrel / Antigravity IDE / Arke.

Kestrel's profile was verified from its own key handler; it has no
new-window/private-window/save-page shortcuts. Arke's up/back/forward keys are
confirmed. Antigravity standalone remains unconfirmed on purpose rather than
guessing shortcuts.

---

## How EDITH Maps Your Laptop

At startup EDITH builds a local map (no internet):

- **Drives:** Win32 `GetLogicalDrives` / `GetVolumeInformation` — letters,
  labels, type and free space. `go to c drive` or `go to d:` opens the root.
- **Known places:** real Desktop / Documents / Downloads / Pictures / Music /
  Videos paths from the registry (so OneDrive redirection works), plus `home`
  and each non-hidden top-level folder in your profile (for example
  `AntiGravityProjects`).
- **Apps:** the built-in table plus every Start Menu `.lnk` shortcut and every
  registry `App Paths` entry (about 200+ apps on this PC). Shortcuts resolve
  lazily, only when launched; `close` only touches exact image names.
- **File & folder index:** a bounded background walk of your places and home
  folders (up to 15,000 files / 4,000 folders, depth 4; skips `AppData`,
  `node_modules`, `.git`, `venv`, build/cache and system folders). Stored in
  `%USERPROFILE%\.edith-assistant\knowledge.json` (~1.4 MB) and reused for
  24 hours; `refresh map` rebuilds drives/places/apps and re-indexes.
- **Point-to-point lookup:** `go to <anything>` tries, in order: a web
  address/site name (to Kestrel) → a real path → exact indexed folder name →
  known place (substring) → indexed folder containing the text → fuzzy match
  on known places → an app. Missing drive letters and ambiguous matches are
  never guessed.
- **Opening folders:** `go to …` / `open …` open folders in the default folder
  app — on this PC that is **Arke**.
- **Navigation keys:** `go up` works only in a folder window (Arke); `go back`
  / `go forward` use the confirmed shortcut of whichever profile is active
  (Kestrel, Arke, Chrome, Firefox, etc.). In an app with no confirmed
  navigation key the keys are refused, so they can never leak into an editor or
  browser.

Nothing in the map leaves your machine: it is local JSON in your profile.

---

## Local vs AI: Which Command Goes Where

Routing is strictly layered — **local always wins**, AI is the last resort.

| Layer | Handles | Needs AI? |
|---|---|---|
| Pending choice | `first`, `second`, `third`, chip text | No |
| Conversation | `repeat`, `open it`, `close it`, `what about …` | No |
| Local router | voice/memory/date-time/calendar/reminder/update/crash/media/settings/site-search/everywhere-search commands, `click …`, `dictate`, `controls …`, `go up/back/forward`, `go to/navigate to/take me to …`, `open/show … folder`, `drives`, `show places`, `map`, `refresh map`, `where am i`, `find/locate …`, `search files …`, `search …` (web), `open … and type …`, `type …`, per-app actions like `new tab in kestrel`, `minimize/maximize/snap/show desktop/switch window`, `create folder/file`, `list files in …`, `system status`, `battery`, `screenshot`, `open/launch/start …`, `close …` | No |
| Bare name | a single known app or place (`photos`, `kestrel`, `desktop`) | No |
| **AI fallback** | **only** free-form text none of the above matched (for example "make my pc feel faster") | Yes |

`ask ai <question>` always goes to the AI (once connected) and returns a text
answer without touching the PC. The AI fallback sends your text plus known
places/apps, your saved memory (if enabled) and recent conversation turns to the
model, which must answer with **one JSON object** naming an action from a fixed
allow-list — `go_to`, `open_app`, `find`, `type`, `close_app`, `window`,
`create_folder`, `create_file`, `list`, `diagnostics`, `screenshot`, or `reply`
(plain text). EDITH then runs that action through the *same local engine
methods*, so all safety rules still apply:

- protected processes cannot be closed by the AI;
- unknown or unsupported actions are rejected with "nothing was executed";
- unreadable AI output is rejected;
- `close` only removes exact image names.

If AI is off (default), free-form text simply gets the local help message.

### Connecting an AI (optional)

Add these keys to `%USERPROFILE%\.edith-assistant\config.json` and restart EDITH:

```json
{
  "ai_enabled": true,
  "ai_base_url": "http://localhost:11434/v1",
  "ai_model": "llama3.2",
  "ai_api_key_env": "EDITH_AI_API_KEY",
  "ai_timeout": 40
}
```

- `ai_base_url` is any OpenAI-compatible `/chat/completions` endpoint: Ollama
  (`http://localhost:11434/v1`), LM Studio (`http://localhost:1234/v1`), or a
  remote provider URL.
- For remote providers, put the key in the environment variable named by
  `ai_api_key_env` (default `EDITH_AI_API_KEY`). It is sent as a Bearer token and
  is never written to disk by EDITH.
- `ai_model` must be set. `ai status` reports what is configured and whether AI
  is on.
- With `ai_enabled: false` (or an empty model) EDITH makes no network calls
  (other than optional update check when you explicitly say `check for updates`
  and `update_url` is set).
- Only the free-form fallback and `ask ai` ever contact the endpoint; every
  explicit local command stays local and works offline.

---

## Configuration

Config lives at `%USERPROFILE%\.edith-assistant\config.json` (same as
`~/.edith-assistant/config.json`). Missing keys take defaults.

| Key | Default | Meaning |
|---|---|---|
| `voice_enabled` | `true` | Speak replies (toggle with `voice on/off`) |
| `whisper_model` | `"base"` | Local Whisper model name → `~/.cache/whisper/<name>.pt` |
| `offline_stt` | `true` | Reserved; speech recognition is always local |
| `allow_browser_search` | `false` | When `true`, `search …` opens a Google query in Kestrel; when `false` it is refused |
| `ai_enabled` | `false` | Enable the optional OpenAI-compatible fallback |
| `ai_base_url` | `"http://localhost:11434/v1"` | API base URL |
| `ai_model` | `""` | Model name; empty disables AI calls |
| `ai_api_key_env` | `"EDITH_AI_API_KEY"` | Environment variable holding the API key |
| `ai_timeout` | `40` | Request timeout in seconds |
| `always_on_top` | `true` | Keep the bubble above other applications |
| `wake_word_enabled` | `true` | Listen for “hi edith” when Whisper model is available |
| `wake_word` | `"hi edith"` | Wake phrase label (listener matches edith + hi/hey/hello/ok) |
| `long_speech_seconds` | `120` | Maximum single voice recording length |
| `streaming_stt` | `true` | Show live partial transcript while recording |
| `tts_engine` | `"auto"` | `auto` (smooth neural via edge-tts, local fallback), `edge` (neural only, local fallback), `sapi` (local only) |
| `voice_gender` | `"female"` | `female` or `male` |
| `voice_name` | `""` | Optional explicit voice name (e.g. `en-US-AvaNeural`, `en-US-GuyNeural`, `david`, `zira`) |
| `voice_speed` | `0` | Rate -10..10 for local SAPI/OneCore (edge maps to ~5% steps, default bias -2% for calm speech); old 0..300 values auto-migrated |
| `voice_pitch` | `-2` | Edge neural pitch in Hz (−20..20); negative is softer/calmer |
| `voice_volume` | `1.0` | 0.0–1.0 |
| `typing_method` | `"auto"` | `auto` (paste, terminal-aware, Unicode fallback) or `unicode` (force SendInput) |
| `dictation_default` | `false` | Start with dictation mode ON |
| `hotkey_mic` | `"ctrl+alt+space"` | Global start/stop recording hotkey |
| `hotkey_dictation` | `"ctrl+alt+d"` | Global dictation mode toggle |
| `memory_enabled` | `true` | Save/use personal memory |
| `conversation_history` | `true` | Save recent turns to `conversation_history.jsonl` |
| `reminders_enabled` | `true` | Allow reminders/timers |
| `update_check_enabled` | `false` | Reserved for automatic checks (explicit `check for updates` always works) |
| `update_url` | `""` | Optional URL returning JSON `{version, notes, url}` |
| `crash_reporting` | `true` | Write local `crash.log` entries |
| `confident_persona` | `true` | Strong introduction and confident closers on replies |

Data files in `%USERPROFILE%\.edith-assistant\`:

- `config.json` — settings above
- `knowledge.json` — cached laptop map / file index
- `memory.json` — name, preferences, notes, usage counts, last version
- `reminders.json` — pending reminders/timers
- `conversation_history.jsonl` — recent conversation turns
- `session.json` — clean/unclean session marker
- `crash.log` — local crash/interruption events (JSON lines)
- `update.json` (optional, you create it) — `{ "version": "2.1.0", "notes": "...", "url": "..." }`

---

## Hotkeys & Controls

| Action | Control |
|---|---|
| Always on top | On by default (`"always_on_top": true`); re-asserted every 2 s |
| Show / hide bubble | `Alt + E` (system-wide, no admin needed) |
| Start / stop microphone | Click `MIC` or press `Ctrl + Alt + Space` |
| Toggle dictation mode | `Ctrl + Alt + D` or say `dictate` / `stop dictation` |
| Clear input / message | `Esc` (bubble stays visible) |
| Quit | `✕` button |
| Move bubble | Drag the top strip |
| Wake word | Say “hi edith” (optionally followed by your command) |

---

## Offline & Safety Notes

- **Offline by default:** no network calls are made unless you set
  `"allow_browser_search": true` (opens a Google search in Kestrel), use explicit
  web navigation/site search/Spotify (Kestrel/Spotify need internet), enable the
  optional AI layer, run `check for updates` with an `update_url`, or leave
  `tts_engine: "auto"`/`"edge"` (smooth neural TTS uses the network when
  `edge-tts` is installed; it falls back to offline local voices automatically —
  set `"sapi"` for a 100% offline voice).
- **Speech model is never downloaded by EDITH:** put `<model>.pt` in
  `%USERPROFILE%\.cache\whisper\` yourself. If missing, the MIC button and wake
  word explain/disable themselves.
- **TTS:** local OneCore/SAPI via `win32com`; optional `edge-tts` online; last
  resort env-safe PowerShell `System.Speech`. Spoken text is never interpolated
  into a script.
- **Typing:** terminal-aware clipboard paste with clipboard restore; Unicode
  `SendInput` fallback. Spoken transcripts are only typed into the active window
  in dictation mode; in command mode they are routed as commands.
- **Protected processes** (Explorer, LSASS, etc.) are never closed. Closing an
  app first sends `WM_CLOSE`; tray/background processes are terminated by exact
  image name only.
- **File Explorer and Microsoft Edge** are intentionally not used as targets on
  this PC: Arke handles folders and Kestrel handles web browsing.
- **Kestrel API:** EDITH only talks to the loopback address from
  `%LOCALAPPDATA%\Kestrel\api.json` after confirming its PID is alive; it never
  connects to arbitrary URLs for control.
- **Crash reports are local only** (`crash.log`); nothing is uploaded. Personal
  memory, history and reminders stay in your profile folder.
- **Spotify/calendar limits:** media keys and URIs work without secrets;
  reading track metadata/playlists needs Spotify Web API OAuth, and reading
  Outlook/Windows Calendar events needs Microsoft Graph OAuth — EDITH does not
  pretend to do those.
- `legacy/`, `dist/`, `__pycache__/` and `.agent/` are local-only (ignored by git)
  and not part of the source commit. `legacy/` holds the old multi-file v1/v2
  code and an unrelated Rust UI — none of it is used by this app.
