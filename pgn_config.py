import json
import os
import shutil
import stat
import tempfile
from datetime import datetime
from enum import Enum
from pathlib import Path



# =========================
# Конфигурация ядра PGN
# =========================

MODEL = "qwen4-35b-a3b-ud-iq4_xs"

HOME_DIR = Path.home()
PGN_ROOT = HOME_DIR / "pgn"
WORKSPACE = HOME_DIR / "PGNWorkspace"

PGN_STATE_DIR = HOME_DIR / ".local/share/pgn"
BACKUP_DIR = PGN_STATE_DIR / "backups"
TRASH_DIR = PGN_STATE_DIR / "trash"
SANDBOX_BIN_DIR = PGN_STATE_DIR / "bin"

MAX_CONTEXT_TOKENS = 65536
COMPACT_THRESHOLD_CHARS = 110_000
MAX_AGENT_STEPS = 100
RESTART_STATE_FILE = PGN_STATE_DIR / "restart_state.json"
MAX_CONSECUTIVE_SELF_RESTARTS = 3

# CLI-Anything / CLI-Hub
CLI_ANYTHING_REPO = Path(
    os.environ.get("CLI_ANYTHING_REPO", str(HOME_DIR / "AI/tools/CLI-Anything"))
).expanduser()
CLI_HUB_DEFAULT = HOME_DIR / ".venvs/cli-anything/bin/cli-hub"
CLI_ANYTHING_STATE_DIR = PGN_STATE_DIR / "cli-anything"
CLI_ANYTHING_REGISTRY_FILE = CLI_ANYTHING_STATE_DIR / "registry.json"
CLI_ANYTHING_PHASES = tuple(str(i) for i in range(8))

APP_ALIASES: dict[str, list[str]] = {
    "телеграм": ["telegram", "org.telegram.desktop"],
    "тг": ["telegram", "org.telegram.desktop"],
    "дискорд": ["discord", "vesktop", "webcord"],
    "стим": ["steam"],
    "браузер": ["firefox", "chromium", "brave", "google-chrome", "zen-browser"],
    "фаерфокс": ["firefox"],
    "хром": ["chromium", "google-chrome"],
    "яндекс музыка": ["yandex-music", "yandexmusic"],
    "музыка": ["yandex-music", "yandexmusic", "spotify"],
    "спотифай": ["spotify"],
    "код": ["code", "codium", "cursor"],
    "вскод": ["code", "codium"],
    "обсидиан": ["obsidian"],
    "терминал": ["kitty", "alacritty", "wezterm", "foot"],
    "китти": ["kitty"],
    "файлы": ["thunar", "nautilus", "dolphin", "nemo", "pcmanfm"],
    "проводник": ["thunar", "nautilus", "dolphin", "nemo"],
    "обс": ["obs", "com.obsproject.studio"],
    "влс": ["vlc"],
    "блендер": ["blender"],
    "гимп": ["gimp"],
    "майнкрафт": ["prismlauncher", "minecraft", "modrinth"],
    "призма": ["prismlauncher"],
}


class PermissionLevel(str, Enum):
    READ = "READ"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


# =========================
# Карантин rm, бэкапы и защита секретов
# =========================

SAFE_RM_SCRIPT = """#!/usr/bin/env python3
import shutil
import sys
from datetime import datetime
from pathlib import Path

trash_base = Path.home() / ".local/share/pgn/trash"
args = [a for a in sys.argv[1:] if not a.startswith("-")]
force = any(a.startswith("-") and "f" in a for a in sys.argv[1:])

if not args:
    sys.exit(0)

batch_dir = trash_base / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
batch_dir.mkdir(parents=True, exist_ok=True)

exit_code = 0
for raw in args:
    p = Path(raw)
    if not p.exists() and not p.is_symlink():
        if not force:
            print(f"rm (pgn-quarantine): невозможно удалить '{raw}': Нет такого файла или каталога", file=sys.stderr)
            exit_code = 1
        continue
    dest = batch_dir / p.name
    counter = 1
    while dest.exists():
        dest = batch_dir / f"{p.name}.{counter}"
        counter += 1
    try:
        shutil.move(str(p), str(dest))
        print(f"[PGN Quarantine] '{raw}' перемещён в карантин: {dest}")
    except Exception as e:
        print(f"rm (pgn-quarantine): ошибка перемещения '{raw}': {e}", file=sys.stderr)
        exit_code = 1

sys.exit(exit_code)
"""

PROTECTED_SECRET_PATHS = (
    HOME_DIR / ".ssh",
    HOME_DIR / ".gnupg",
    HOME_DIR / ".local/share/keyrings",
    HOME_DIR / ".aws",
    HOME_DIR / ".config/gh",
    PGN_ROOT / ".env",
)

CRITICAL_CONFIG_FILES = (
    HOME_DIR / ".config/hypr/hyprland.lua",
    PGN_ROOT / "pgn.py",
    PGN_ROOT / "pgn_config.py",
    PGN_ROOT / "bot.py",
)


def _cleanup_old_files(directory: Path, max_age_days: int = 14, _last_run: list[float] | None = None) -> None:
    """Удаляет файлы старше max_age_days из directory (best-effort, не чаще раза в сутки)."""
    try:
        import time as _time
        if _last_run is None:
            _last_run = []
            _cleanup_old_files._last_run = _last_run
        now = _time.monotonic()
        if _last_run and now - _last_run[0] < 86400:
            return
        _last_run.append(now)
        if not directory.is_dir():
            return
        cutoff = datetime.now().timestamp() - max_age_days * 86400
        for f in directory.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue
    except OSError:
        pass


def ensure_pgn_environment() -> None:
    """Создаёт служебные директории PGN, перехватчик rm, чистит старые файлы и инициализирует БД памяти."""
    for d in (WORKSPACE, BACKUP_DIR, TRASH_DIR, SANDBOX_BIN_DIR):
        d.mkdir(parents=True, exist_ok=True)

    # Раз в сессии подчищаем старые бэкапы и карантин (не чаще раза в сутки)
    _cleanup_old_files(BACKUP_DIR)
    _cleanup_old_files(TRASH_DIR)

    rm_wrapper = SANDBOX_BIN_DIR / "rm"
    if not rm_wrapper.exists() or rm_wrapper.read_text(encoding="utf-8") != SAFE_RM_SCRIPT:
        rm_wrapper.write_text(SAFE_RM_SCRIPT, encoding="utf-8")
        rm_wrapper.chmod(rm_wrapper.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def resolve_user_path(raw_path: str) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = WORKSPACE / p
    return p.resolve()


def is_protected_secret(path: Path) -> bool:
    resolved = path.expanduser().resolve()
    if resolved.name == ".env" or resolved.name.startswith(".env."):
        return True
    for secret in PROTECTED_SECRET_PATHS:
        sec_res = secret.resolve()
        if resolved == sec_res or sec_res in resolved.parents:
            return True
    return False


def is_critical_config_or_core(raw_path: str) -> bool:
    target = resolve_user_path(raw_path)
    if target in CRITICAL_CONFIG_FILES:
        return True
    if PGN_ROOT.resolve() in target.parents:
        return True
    return False


def backup_file_before_modify(target: Path) -> Path | None:
    """Автоматически сохраняет резервную копию существующего файла перед изменением."""
    if not target.exists() or not target.is_file():
        return None
    ensure_pgn_environment()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_rel = str(target.resolve()).lstrip("/").replace("/", "__")
    backup_path = BACKUP_DIR / f"{timestamp}__{safe_rel}"
    shutil.copy2(target, backup_path)
    return backup_path


def find_cli_hub() -> Path | None:
    """Находит CLI-Hub в PATH или в известном пользовательском venv."""
    configured = os.environ.get("CLI_HUB_BIN", "").strip()
    candidates = [Path(configured).expanduser()] if configured else []
    found = shutil.which("cli-hub")
    if found:
        candidates.append(Path(found))
    candidates.append(CLI_HUB_DEFAULT)
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
        except OSError:
            continue
    return None


def write_json_atomic(path: Path, payload: dict) -> None:
    """Атомарно сохраняет JSON, чтобы аварийное завершение не портило файлы состояния."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
