# 🐦 Pigeon General Network (PGN)

**Your Linux. Your AI. Your Pigeon.**

Pigeon General Network (PGN) is a personal, multimodal AI environment for Linux. It combines a conversational assistant with a semi-autonomous agent capable of interacting with the operating system, controlling the desktop via GUI and Hyprland, processing voice and vision inputs, searching the web, and maintaining persistent Markdown memory.

PGN follows a **semi-autonomous execution model**: you define the goal, the agent plans and executes multi-step actions, verifies results, and asks for Telegram confirmation before sensitive operations.

The project targets **Arch Linux with Hyprland** and runs on a local language model served through `llama-server`.

---

## ✨ Features

### AI Agent & Multimodality

- Local LLM integration through an OpenAI-compatible API (`Qwen4-35B-A3B` with native thinking/reasoning and vision).
- Multi-step function calling with retries, timeouts, and circuit-breaker protection.
- **Vision:** Send images in Telegram or let the agent inspect live desktop screenshots.
- **Voice Input (STT):** Send voice messages in Telegram — transcribed locally with Whisper and executed as regular requests.
- Automatic context compaction, task cancellation, and self-update restart recovery.

### Computer Use & Desktop Control

- **GUI Automation (`ydotool`):** Move cursor, click, scroll, press hotkeys, and type text (including Cyrillic via Wayland clipboard).
- **OCR Overlay:** Automatically annotates screenshots with numbered bounding boxes so the agent can visually locate and click UI elements.
- **Hyprland Integration:** Launch apps, execute commands, list and manage windows and workspaces (focus, move, close, minimize, fullscreen).
- **Screenshots & Media:** Instant screen capture to Telegram and Yandex Music playback control via CDP.

### Linux & Web Integration

- Sandboxed Bash terminal (`bwrap`) for shell commands, scripts, Git, PipeWire audio, and system inspection.
- File management (`read_file`, `write_file`, `edit_file`) with automatic backups, Python syntax validation, and secret path protection.
- Privileged package and `systemd` operations with explicit user confirmation.
- **Web Access:** Online search via Tavily API and direct page reading (`web_fetch`).
- **CLI-Anything:** Tooling to discover, build, test, and install custom CLI harnesses.

### Persistent Memory & Notes (`AI-Memory`)

- Obsidian-compatible Markdown memory (`AI-Memory`) for quick notes and long-term context.
- **Morning Digest:** Automated daily summary of incoming notes delivered to Telegram.
- **Nightly Maintenance:** Scheduled `systemd` timer (05:00) for background note processing.

### Telegram Control Panel & PC Macros

- Interactive inline panel (`/panel`, `/status`) for instant actions without waking the LLM:
  - Live PC status (GPU stats via `nvidia-smi`, active `systemd` services).
  - One-tap screenshots, Yandex Music controls, context reset, and manual LLM stop.
  - Power management (shutdown and one-time reboot to Windows with confirmation).

---

## 🏗️ Architecture

PGN is organized into a modular Python core, a Telegram interface, and a dedicated `tools/` package.

```mermaid
flowchart TD
    USER[User<br/>Text / Voice / Image] <--> BOT[Telegram Bot<br/>bot.py]
    BOT <--> CORE[PGN Core<br/>pgn.py + pgn_config.py]

    CORE <--> LLM[Local LLM<br/>llama-server]
    CORE --> LOOP[Agent Execution Loop]

    LOOP --> PERM[Permission System]
    PERM --> DISPATCH[Tool Dispatch]

    DISPATCH --> SYS[tools/system.py<br/>Bash + bwrap, Files, Web, Sudo]
    DISPATCH --> DESK[tools/desktop.py<br/>Hyprland, Screenshots, Music]
    DISPATCH --> CU[tools/computer_use.py<br/>ydotool + OCR Overlay]
    DISPATCH --> NOTES[tools/notes.py<br/>AI-Memory / Obsidian]
    DISPATCH --> CLI[tools/cli_anything.py<br/>CLI Harnesses]

    SYS --> RESULT[Tool Results]
    DESK --> RESULT
    CU --> RESULT
    NOTES --> RESULT
    CLI --> RESULT

    RESULT --> CORE
```

### Main Components

| Component | Responsibility |
| --- | --- |
| `pgn.py` | Agent core, LLM client, execution loop, compaction, and circuit breaker |
| `pgn_config.py` | Paths, permission levels, backups, safe `rm` wrapper, and atomic JSON writes |
| `bot.py` | Telegram bot, voice/image handling, control panel, digests, and idle watchdog |
| `tools/system.py` | Sandboxed Bash, file operations, privileged system commands, web search/fetch |
| `tools/desktop.py` | Hyprland backend, app launcher, screenshots, and Yandex Music control |
| `tools/computer_use.py` | GUI automation (`ydotool`) and OCR element overlay |
| `tools/notes.py` | `AI-Memory` Markdown inbox/archive management and digest tracking |
| `tools/cli_anything.py` | CLI-Hub integration and harness build/install pipeline |
| `llama-server` | Local model inference through an OpenAI-compatible API |

---

## 🧰 Tool System

| Module / Tool | Purpose |
| --- | --- |
| `bash` | Sandboxed Linux terminal (`bwrap` + safe `rm` quarantine) |
| `read_file` / `write_file` / `edit_file` | File operations with automatic backups and syntax checks |
| `web_search` / `web_fetch` | Search the web (Tavily) and fetch page contents |
| `privileged_system` | Authorized package (`yay`) and `systemd` operations |
| `desktop_control` | Manage Hyprland windows, workspaces, and launch applications |
| `take_screenshot` | Capture screen via `grim` for vision analysis or Telegram |
| `yandex_music_control` | Control Yandex Music playback |
| `computer_use` | Click, move, scroll, type, and press hotkeys via `ydotool` + OCR |
| `note_add` / `note_list` | Save and read notes in `AI-Memory` (Obsidian vault) |
| `cli_hub` / `cli_anything_*` | Search, build, install, and register CLI harnesses |

---

## 🔐 Security

PGN balances broad system capability with explicit user control over sensitive actions.

### Permission Levels

- **Automatic (`READ` / `LOW`):** Reading files, screenshots, web search, notes, standard desktop/music control, and sandboxed Bash.
- **Confirmed (`MEDIUM` / `HIGH`):** Editing PGN source code, Hyprland configuration, protected secret paths (`.env`, `.ssh`, etc.), installing harnesses, and privileged system operations (`yay`, `systemd`).

When confirmation is required, PGN sends an inline approval prompt to Telegram.

### Bubblewrap Sandbox & Recovery

- Bash commands run inside Bubblewrap (`bwrap`) when available: read-only root filesystem, masked sensitive directories (`.ssh`, `.gnupg`, `.aws`, keyrings), and a custom `rm` wrapper that moves deleted files to quarantine instead of deleting them permanently.
- **Backups:** `~/.local/share/pgn/backups/` (created automatically before file edits).
- **Trash quarantine:** `~/.local/share/pgn/trash/`.

*Note: `$HOME` remains writable inside the sandbox for practical usability. This is a safety net against mistakes, not a hardened container.*

---

## 🛠️ Tech Stack

- **Python 3** — core logic and modular tools.
- **llama.cpp / llama-server** — local LLM inference (`Qwen4-35B-A3B`).
- **OpenAI Python SDK** & **httpx** — API communication.
- **aiogram** — Telegram bot interface and inline control panel.
- **Whisper** + **ffmpeg** — local voice message transcription.
- **Bubblewrap (`bwrap`)** — command sandboxing.
- **Hyprland (`hyprctl`)**, **grim**, **ydotool**, **wl-clipboard** — desktop and GUI automation.
- **websocket-client** — Yandex Music CDP integration.

---

## 📋 Requirements

- **Arch Linux** with **Hyprland**.
- **Python 3** and a virtual environment (`.venv`).
- **`llama-server`** with a compatible GGUF model (default: `Qwen4-35B-A3B` on `http://127.0.0.1:8080/v1`).
- System utilities:

```bash
sudo pacman -S bubblewrap grim ydotool wl-clipboard ffmpeg
```

- `yay` for privileged package operations.
- A Telegram bot token and your authorized Telegram user ID.

---

## 🚀 Installation

### 1. Clone the repository

```bash
git clone https://github.com/kuplugarazh/PGN.git ~/pgn
cd ~/pgn
```

### 2. Create a virtual environment and install dependencies

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 3. Configure environment variables

```bash
cp .env.example bot.env
```

Fill in `bot.env`:

```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_ALLOWED_USER_ID=your_telegram_user_id
TAVILY_API_KEY=your_tavily_key_optional
```

### 4. Configure `systemd` user services

Copy and adjust the service files in `~/.config/systemd/user/`:
- `llama-server.service` — points to your local GGUF model.
- `pgn-bot.service` — runs `~/pgn/.venv/bin/python ~/pgn/bot.py`.
- `nightly-maintenance.timer` / `.service` *(optional)* — scheduled background note processing at `05:00` (`Persistent=false`).

Reload and enable:

```bash
systemctl --user daemon-reload
systemctl --user enable --now pgn-bot.service
```

---

## ▶️ Running & Usage

The bot starts `llama-server.service` on demand when a request arrives and automatically unloads the model after **60 minutes of inactivity** to free VRAM/RAM.

### Useful `systemd` Commands

```bash
systemctl --user status pgn-bot.service llama-server.service
journalctl --user -u pgn-bot.service -f
```

### Telegram Commands

| Command | Description |
| --- | --- |
| `/panel` | Open the interactive PC & media control panel |
| `/status` | Show GPU stats and `systemd` service status |
| `/notes` | List recent notes in `AI-Memory` |
| `/memory` | View `AI-Memory` index |
| `/digest` | Manually trigger a summary of undigested notes |
| `/clear` | Clear the current conversation context |
| `/stop` | Stop `llama-server` and reset the conversation |
| `/cancel` | Cancel the currently running agent task |

---

## 🗺️ Roadmap

- [x] Local LLM integration (`llama-server`, thinking & vision)
- [x] Modular tool architecture (`tools/`)
- [x] Telegram interface & interactive control panel
- [x] Multi-step agent execution with retries & circuit breaker
- [x] Sandboxed Bash (`bwrap`), backups & `rm` quarantine
- [x] Permission checks and Telegram confirmations
- [x] Hyprland desktop integration & screenshots
- [x] Computer Use (`ydotool` + OCR overlay)
- [x] Voice input (local Whisper STT)
- [x] Persistent long-term memory (`AI-Memory` / Obsidian + digests)
- [x] Web search & page fetching
- [ ] Desktop-native interface (Quickshell)
- [ ] Home Assistant integration
- [ ] Automated test suite migration (`pai_g` → `pgn`)

---

## 💡 Philosophy

PGN is not meant to be an unrestricted black-box agent. It is a personal AI layer for Linux that stays under your control: you set the goal, PGN plans and executes, and sensitive actions always wait for your confirmation.

<p align="center">
  <b>🐦 Pigeon General Network</b><br>
  Your Linux. Your AI. Your Pigeon.
</p>