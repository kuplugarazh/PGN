import asyncio
import base64
import html
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from file_parser import extract_file_content
import pgn as pgn
import skills_manager
from tools.desktop import take_screenshot, yandex_music_control
from tools.notes import get_undigested_notes, mark_notes_digested, note_add, note_list

BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or "").strip().strip("'\"")
if not BOT_TOKEN:
    raise ValueError("Ошибка: не задана переменная окружения TELEGRAM_BOT_TOKEN или BOT_TOKEN!")

allowed_user_id_str = (os.environ.get("TELEGRAM_ALLOWED_USER_ID") or os.environ.get("ALLOWED_USER_ID") or "").strip()
if not allowed_user_id_str:
    raise ValueError("Ошибка: не задана переменная окружения TELEGRAM_ALLOWED_USER_ID или ALLOWED_USER_ID!")
ALLOWED_USER_ID = int(allowed_user_id_str)

MAX_USER_TURNS = 10          # Количество запросов пользователя до автосброса диалога
IDLE_TIMEOUT_SEC = 3600       # Выгружать Server из VRAM через 10 минут тишины
SERVER_STARTUP_TIMEOUT = 150  # Макс. время ожидания холодного старта модели (сек)
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # Лимит входящего изображения: 10 MiB
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # Лимит входящего документа: 20 MiB (лимит Bot API)
LOCAL_LLM_TEXT_LIMIT = 12000  # Порог: текст длиннее -> агент читает файл фрагментами
UPLOADS_DIR = Path.home() / ".local/share/pgn/uploads"
SUPPORTED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
DIGEST_TIME = os.environ.get("PGN_DIGEST_TIME", "09:00").strip()  # Время утренней сводки (HH:MM)
WIN_BOOT_NUM = os.environ.get("PGN_WIN_BOOT_NUM", "0000").strip()  # Номер UEFI-записи Windows (из efibootmgr)
AI_MEMORY_INDEX = Path("/home/gomosek/PGNWorkspace/AI-Memory/02_БАЗА_ИИ/INDEX.md")  # Индекс базы знаний

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Состояние сессии
messages: list[dict] = [{"role": "system", "content": pgn.SYSTEM_PROMPT}]
user_turns_count = 0
planned_restart = False  # True, если рестарт инициирован через restart_bot (плановый, не отмена пользователем)
RESTART_STATE_FILE = Path.home() / ".local/share/pgn/restart_state.json"
last_activity = time.time()
idle_task: asyncio.Task | None = None
digest_task: asyncio.Task | None = None
last_digest_date: str | None = None
agent_lock = asyncio.Lock()

# Мосты для синхронного потока pgn.py -> asyncio Telegram
main_loop: asyncio.AbstractEventLoop | None = None
pending_confirm_futures: dict[str, asyncio.Future] = {}

# TTL-кэш подтверждений: ключ -> момент времени (time.monotonic), до которого разрешение действует
CONFIRM_TTL_SEC = 300
confirm_cache: dict[str, float] = {}


def read_ai_memory_index(limit_chars: int = 6000) -> str:
    """Читает индекс базы знаний AI-Memory. Возвращает текст или сообщение об ошибке."""
    try:
        text = AI_MEMORY_INDEX.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"Индекс не найден: {AI_MEMORY_INDEX}"
    except OSError as e:
        return f"Не удалось прочитать индекс: {e}"
    if len(text) > limit_chars:
        text = text[:limit_chars] + "\n\n… (обрезано — см. файл целиком)"
    return text


def reset_chat_context() -> None:
    global user_turns_count
    # In-place очистка: агенты в других потоках держат ссылку на тот же список,
    # переприсваивание глобала оставило бы их со старым контекстом.
    messages.clear()
    messages.append({"role": "system", "content": pgn.SYSTEM_PROMPT})
    user_turns_count = 0


def get_restart_context() -> dict:
    """Снимок текущего контекста для сохранения в restart_state.json (вызывается из pgn.py)."""
    return {"messages": list(messages), "user_turns_count": user_turns_count}


def save_restart_state_local() -> None:
    """Сохраняет messages и user_turns_count в ~/.local/share/pgn/restart_state.json (атомарно)."""
    payload = {
        "version": 3,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "messages": list(messages),
        "user_turns_count": user_turns_count,
    }
    RESTART_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f"{RESTART_STATE_FILE.name}.",
        dir=str(RESTART_STATE_FILE.parent),
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, RESTART_STATE_FILE)
        print(f"PGN > Состояние сохранено: {RESTART_STATE_FILE}")
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    confirm_cache.clear()


def build_macro_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура быстрых макросов (работает мгновенно, без запуска LLM)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⏮️", callback_data="macro:ym_prev"),
            InlineKeyboardButton(text="⏯️ Музыка", callback_data="macro:ym_play"),
            InlineKeyboardButton(text="⏭️", callback_data="macro:ym_next"),
            InlineKeyboardButton(text="❤️", callback_data="macro:ym_like"),
        ],
        [
            InlineKeyboardButton(text="🔇 Mute", callback_data="macro:vol_mute"),
            InlineKeyboardButton(text="🔉 -10%", callback_data="macro:vol_down"),
            InlineKeyboardButton(text="🔊 +10%", callback_data="macro:vol_up"),
        ],
        [
            InlineKeyboardButton(text="📸 Скриншот", callback_data="macro:screenshot"),
            InlineKeyboardButton(text="📊 Статус ПК", callback_data="macro:pc_status"),
        ],
        [
            InlineKeyboardButton(text="📝 Заметки", callback_data="macro:notes"),
            InlineKeyboardButton(text="☀️ Сводка", callback_data="macro:digest"),
            InlineKeyboardButton(text="🧠 Память", callback_data="macro:memory"),
        ],
        [
            InlineKeyboardButton(text="🧹 Очистить чат", callback_data="macro:clear"),
            InlineKeyboardButton(text="🛑 Стоп LLM", callback_data="macro:stop_llm"),
            InlineKeyboardButton(text="🔄 Рестарт бота", callback_data="macro:restart_bot"),
        ],
        [
            InlineKeyboardButton(text="🪟 В Windows", callback_data="macro:boot_windows"),
            InlineKeyboardButton(text="⏻ Выключить ПК", callback_data="macro:poweroff"),
        ],
    ])


def build_skills_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура переключения скиллов-режимов (/skills)."""
    active = {s["name"].lower() for s in skills_manager.get_active_skills()}
    skills = skills_manager.list_skills()
    rows = []
    for s in skills:
        mark = "🟢" if s["name"].lower() in active else "⚪"
        rows.append([
            InlineKeyboardButton(
                text=f"{mark} {s['name']}",
                callback_data=f"skill:{s['name']}",
            )
        ])
    if not rows:
        rows = [[InlineKeyboardButton(text="Скиллов нет — добавь в ~/pgn/skills/", callback_data="skill:none")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _run_cmd_quick(*args: str, timeout: float = 5.0) -> tuple[int, str]:
    """Быстрый неблокирующий запуск системной утилиты для макросов."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        out = (stdout or b"").decode("utf-8", errors="replace").strip()
        err = (stderr or b"").decode("utf-8", errors="replace").strip()
        return proc.returncode or 0, out or err
    except asyncio.TimeoutError:
        if proc is not None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        return 124, f"Таймаут {timeout}s: процесс убит — {' '.join(args)}"
    except Exception as e:
        return 1, str(e)


async def control_pipewire_volume(action: str) -> str:
    """Управляет громкостью PipeWire через wpctl без пробуждения LLM."""
    if action == "vol_mute":
        rc, out = await _run_cmd_quick("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")
    elif action == "vol_up":
        rc, out = await _run_cmd_quick("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "10%+")
    elif action == "vol_down":
        rc, out = await _run_cmd_quick("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "10%-")
    else:
        return "Неизвестное действие громкости."

    if rc != 0:
        return f"Ошибка wpctl: {out[:120]}"

    rc_get, vol_raw = await _run_cmd_quick("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")
    if rc_get != 0:
        return "Громкость изменена."

    muted = "[MUTED]" in vol_raw
    parts = vol_raw.split()
    pct_str = ""
    if len(parts) >= 2:
        try:
            pct_str = f"{round(float(parts[1]) * 100)}%"
        except ValueError:
            pct_str = parts[1]
    if muted:
        return f"🔇 Звук выключен ({pct_str})"
    return f"🔊 Громкость: {pct_str}"


async def collect_pc_status() -> str:
    """Собирает краткую телеметрию ПК (CPU, RAM, диск, GPU, Server) за <0.2 сек."""
    lines = ["📊 <b>Статус ПК</b>"]

    try:
        la1, la5, la15 = os.getloadavg()
        lines.append(f"⚙️ <b>CPU Load:</b> {la1:.2f} / {la5:.2f} / {la15:.2f}")
    except OSError:
        pass

    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k in ("MemTotal", "MemAvailable"):
                    meminfo[k] = int(v.strip().split()[0])
        if "MemTotal" in meminfo and "MemAvailable" in meminfo:
            total_gb = meminfo["MemTotal"] / (1024 * 1024)
            used_gb = (meminfo["MemTotal"] - meminfo["MemAvailable"]) / (1024 * 1024)
            pct = used_gb / total_gb * 100 if total_gb else 0
            lines.append(f"💾 <b>RAM:</b> {used_gb:.1f} / {total_gb:.1f} ГБ ({pct:.0f}%)")
    except Exception:
        pass

    try:
        du = shutil.disk_usage("/")
        used_gb = du.used / (1024 ** 3)
        total_gb = du.total / (1024 ** 3)
        free_gb = du.free / (1024 ** 3)
        lines.append(f"💿 <b>Диск (/):</b> занято {used_gb:.0f} / {total_gb:.0f} ГБ (свободно {free_gb:.0f} ГБ)")
    except Exception:
        pass

    if shutil.which("nvidia-smi"):
        rc, gpu_out = await _run_cmd_quick(
            "nvidia-smi",
            "--query-gpu=temperature.gpu,memory.used,memory.total,utilization.gpu",
            "--format=csv,noheader,nounits",
        )
        if rc == 0 and gpu_out:
            parts = [p.strip() for p in gpu_out.splitlines()[0].split(",")]
            if len(parts) >= 4:
                temp, vram_used, vram_total, util = parts[:4]
                lines.append(
                    f"🎮 <b>GPU:</b> {temp}°C | VRAM {vram_used}/{vram_total} МиБ | нагрузка {util}%"
                )

    rc_llm, llm_state = await _run_cmd_quick("systemctl", "--user", "is-active", "llama-server.service")
    llm_icon = "🟢 активен" if (rc_llm == 0 and llm_state == "active") else f"⚪ выгружен ({llm_state or 'inactive'})"
    lines.append(f"🧠 <b>llama-server:</b> {llm_icon}")
    lines.append(f"💬 <b>Контекст:</b> {user_turns_count}/{MAX_USER_TURNS} | <b>Сводка:</b> {DIGEST_TIME}")

    return "\n".join(lines)


async def _trigger_bot_restart(notify_target_id: int | None = None) -> None:
    """
    Перезапуск pgn-bot.service. Не блокируется на agent_lock:
    должен работать, даже если агент завис.
    Сначала отправляет подтверждение, затем отвязанным процессом
    дергает systemctl --user restart (start_new_session, чтобы systemd
    корректно перезапустил юнит, а не похоронил процесс вместе с ботом).
    """
    try:
        await bot.send_message(
            notify_target_id or ALLOWED_USER_ID,
            "🔄 Перезапускаю pgn-bot.service...",
        )
    except Exception as e:
        print(f"PGN > Не удалось отправить уведомление о рестарте: {e}")

    await asyncio.sleep(0.3)  # даём Telegram доставить сообщение

    try:
        subprocess.Popen(
            ["systemctl", "--user", "restart", "pgn-bot.service"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        try:
            await bot.send_message(
                notify_target_id or ALLOWED_USER_ID,
                f"❌ Не удалось запустить рестарт: <code>{html.escape(str(e))}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass


async def trigger_systemctl_power(action: str) -> tuple[bool, str]:
    """
    Выполняет poweroff или reboot через systemd.
    Сначала пробует без sudo (через logind/polkit), при отказе — через sudo -n.
    """
    if action not in ("poweroff", "reboot"):
        return False, f"Неизвестное действие питания: {action}"

    rc, out = await _run_cmd_quick("systemctl", action, timeout=10.0)
    if rc == 0:
        return True, out

    rc_sudo, out_sudo = await _run_cmd_quick("sudo", "-n", "/usr/bin/systemctl", action, timeout=10.0)
    if rc_sudo == 0:
        return True, out_sudo

    return False, out_sudo or out


async def reboot_into_windows() -> tuple[bool, str]:
    """Назначает одноразовую загрузку в Windows через efibootmgr и перезагружает ПК."""
    if not re.fullmatch(r"[0-9A-Fa-f]{4}", WIN_BOOT_NUM):
        return False, f"Некорректный PGN_WIN_BOOT_NUM: '{WIN_BOOT_NUM}' (ожидается 4 hex-цифры, например 0000)."

    rc, out = await _run_cmd_quick("sudo", "-n", "/usr/bin/efibootmgr", "-n", WIN_BOOT_NUM, timeout=10.0)
    if rc != 0:
        if "password" in out.lower() or "пароль" in out.lower():
            return False, (
                "Нет прав NOPASSWD для efibootmgr. Добавь правило в /etc/sudoers.d/pgn-power:\n"
                "gomosek ALL=(root) NOPASSWD: /usr/bin/efibootmgr, /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff"
            )
        return False, f"Ошибка efibootmgr: {out}"

    return await trigger_systemctl_power("reboot")


async def ensure_llama_server_running(status_msg: Message | None = None) -> bool:
    """Проверяет, запущен ли Server, и поднимает его при необходимости."""
    async with httpx.AsyncClient() as http:
        try:
            r = await http.get("http://127.0.0.1:8080/v1/models", timeout=1.5)
            if r.status_code == 200:
                return True
        except Exception:
            pass

        if status_msg:
            await status_msg.edit_text("⚡ Бужу Server (загрузка модели в VRAM)...")

        proc = await asyncio.create_subprocess_exec(
            "systemctl", "--user", "start", "llama-server.service"
        )
        await proc.wait()

        deadline = time.monotonic() + SERVER_STARTUP_TIMEOUT
        loading_notified = False

        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            try:
                r = await http.get("http://127.0.0.1:8080/v1/models", timeout=1.5)
                if r.status_code == 200:
                    return True
                if r.status_code == 503 and status_msg and not loading_notified:
                    await status_msg.edit_text("🧠 Сервер запущен, загружаю веса модели в VRAM...")
                    loading_notified = True
            except Exception:
                continue

    return False


async def stop_llama_server() -> None:
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "stop", "llama-server.service"
    )
    await proc.wait()
    reset_chat_context()


async def idle_watchdog() -> None:
    """Гасит Server через 10 минут бездействия, освобождая RTX 4060."""
    while True:
        await asyncio.sleep(30)
        # Пытаемся захватить лок без блокировки: если агент активен — выходим.
        # Перепроверка idle происходит уже под захваченным локом, без гонки.
        try:
            acquired = await asyncio.wait_for(agent_lock.acquire(), timeout=0.05)
        except asyncio.TimeoutError:
            continue
        try:
            if time.time() - last_activity > IDLE_TIMEOUT_SEC:
                await stop_llama_server()
                break
        finally:
            try:
                agent_lock.release()
            except RuntimeError:
                pass


async def send_long_text(chat_id: int, text: str, header_html: str = "") -> None:
    """Безопасно разбивает длинный ответ на части и отправляет в Telegram."""
    chunk_size = 3800
    chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)] or ["(пустой ответ)"]
    for idx, chunk in enumerate(chunks):
        escaped = html.escape(chunk)
        body = (header_html + escaped) if (idx == 0 and header_html) else escaped
        await bot.send_message(chat_id, body, parse_mode="HTML")


async def send_morning_digest(manual: bool = False) -> None:
    """Собирает неразобранные заметки, прогоняет через LLM и присылает сводку в Telegram."""
    global last_activity, idle_task

    notes = get_undigested_notes()
    if not notes:
        if manual:
            await bot.send_message(
                ALLOWED_USER_ID,
                "📭 Новых заметок для сводки пока нет. Добавь мысль через /note <текст>.",
            )
        return

    async with agent_lock:
        last_activity = time.time()
        if idle_task is None or idle_task.done():
            idle_task = asyncio.create_task(idle_watchdog())

        status_msg = await bot.send_message(ALLOWED_USER_ID, "☀️ Готовлю сводку твоих заметок...")

        server_ok = await ensure_llama_server_running(status_msg)
        digest_ok = False
        if server_ok:
            try:
                digest_text = await asyncio.to_thread(pgn.generate_notes_digest, notes)
                digest_ok = True
            except Exception as e:
                digest_text = f"(Ошибка генерации сводки: {e})\n\n" + note_list(include_digested=False)
        else:
            digest_text = "⚠️ Server не успел запуститься, присылаю заметки как есть:\n\n" + note_list(include_digested=False)

        last_activity = time.time()
        if digest_ok:
            mark_notes_digested([n["id"] for n in notes])

        try:
            await status_msg.delete()
        except Exception:
            pass

        header = f"☀️ <b>Утренняя сводка заметок ({len(notes)} шт.)</b>\n\n"
        await send_long_text(ALLOWED_USER_ID, digest_text, header_html=header)


async def morning_digest_scheduler() -> None:
    """Фоновый планировщик: раз в день в DIGEST_TIME отправляет сводку, если накопились заметки."""
    global last_digest_date
    while True:
        await asyncio.sleep(30)
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        if last_digest_date == today_str:
            continue
        try:
            hh, mm = (int(x) for x in DIGEST_TIME.split(":")[:2])
        except ValueError:
            hh, mm = 8, 0
        # >= вместо == по строке: sleep(30) может перескочить точную минуту
        if now.hour > hh or (now.hour == hh and now.minute >= mm):
            last_digest_date = today_str
            try:
                await send_morning_digest(manual=False)
            except Exception as e:
                print(f"[DIGEST] Ошибка фоновой сводки: {e}")


def request_soft_cancel() -> bool:
    if not agent_lock.locked():
        return False
    pgn.CANCEL_EVENT.set()
    for fut in list(pending_confirm_futures.values()):
        if not fut.done():
            fut.set_result(False)
    return True


def _confirm_cache_key(tool_name: str, arguments: dict, level: pgn.PermissionLevel) -> str:
    """Ключ кэша: для файловых операций — уровень+абсолютный путь, иначе уровень+описание действия."""
    path = arguments.get("path") or arguments.get("file_path")
    if path:
        return f"{level.value}:file:{os.path.abspath(os.path.expanduser(str(path)))}"
    return f"{level.value}:{pgn.confirmation_text(tool_name, arguments)}"


def tg_confirm_bridge(tool_name: str, arguments: dict, level: pgn.PermissionLevel) -> bool:
    """Мост из синхронного потока pgn.py в асинхронные кнопки Telegram."""
    global last_activity
    last_activity = time.time()

    cache_key = _confirm_cache_key(tool_name, arguments, level)
    if time.monotonic() < confirm_cache.get(cache_key, 0.0):
        return True  # разрешение ещё действует — не дёргаем пользователя

    action = html.escape(pgn.confirmation_text(tool_name, arguments))
    req_id = uuid.uuid4().hex[:8]

    async def _ask_user() -> bool:
        fut = main_loop.create_future()
        pending_confirm_futures[req_id] = fut
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Разрешить", callback_data=f"conf_yes_{req_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"conf_no_{req_id}"),
        ]])
        await bot.send_message(
            ALLOWED_USER_ID,
            f"⚠️ <b>PGN запрашивает подтверждение [{level.value}]</b>:\n<code>{action}</code>",
            parse_mode="HTML",
            reply_markup=kb,
        )
        try:
            return await asyncio.wait_for(fut, timeout=120.0)
        except asyncio.TimeoutError:
            return False
        finally:
            pending_confirm_futures.pop(req_id, None)

    future = asyncio.run_coroutine_threadsafe(_ask_user(), main_loop)
    result = future.result()
    if result:
        confirm_cache[cache_key] = time.monotonic() + CONFIRM_TTL_SEC
    last_activity = time.time()
    return result


def tg_send_photo_bridge(file_path: str, caption: str) -> bool:
    """Мост для мгновенной отправки скриншота из pgn.py в Telegram."""
    async def _send() -> bool:
        await bot.send_photo(
            ALLOWED_USER_ID,
            photo=FSInputFile(file_path),
            caption=caption,
        )
        return True

    future = asyncio.run_coroutine_threadsafe(_send(), main_loop)
    return future.result(timeout=30.0)


def tg_restart_bridge(reason: str) -> None:
    """Уведомление пользователя о перезапуске (вызывается из pgn.py)."""
    global planned_restart
    planned_restart = True
    if main_loop is None:
        print(f"PGN > 🔄 Перезапускаюсь... (причина: {reason})")
        return
    try:
        asyncio.run_coroutine_threadsafe(
            bot.send_message(ALLOWED_USER_ID, f"🔄 Перезапускаюсь... Причина: {reason}"),
            main_loop,
        )
    except Exception:
        pass


pgn.CONFIRM_CALLBACK = tg_confirm_bridge
pgn.SEND_PHOTO_CALLBACK = tg_send_photo_bridge
pgn.RESTART_CALLBACK = tg_restart_bridge
pgn.get_restart_context = get_restart_context


# =========================
# Callback-обработчики
# =========================


@dp.callback_query(F.from_user.id == ALLOWED_USER_ID, F.data.startswith(("conf_yes_", "conf_no_")))
async def on_confirm_callback(call: CallbackQuery) -> None:
    global last_activity
    last_activity = time.time()

    parts = call.data.split("_")
    if len(parts) < 3:
        await call.answer("Некорректные данные кнопки.", show_alert=True)
        return

    action_type, req_id = parts[1], parts[2]
    allowed = (action_type == "yes")

    # Сначала гасим спиннер кнопки — иначе Telegram может показать
    # «this message was deleted» при медленном edit_text.
    await call.answer()

    fut = pending_confirm_futures.get(req_id)
    if fut and not fut.done():
        fut.set_result(allowed)
        status = "✅ Разрешено" if allowed else "❌ Отклонено"
    else:
        status = "Запрос устарел или уже обработан."

    try:
        await call.message.edit_text(
            f"{call.message.html_text}\n\n<b>Итог:</b> {status}",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"PGN > Не удалось обновить сообщение подтверждения: {e}")


@dp.callback_query(F.from_user.id == ALLOWED_USER_ID, F.data == "cancel_task")
async def on_cancel_callback(call: CallbackQuery) -> None:
    stopped = request_soft_cancel()
    await call.answer("Останавливаю..." if stopped else "Задача уже завершена.", show_alert=False)
    if not stopped:
        return
    try:
        await call.message.edit_text("🛑 Прерываю выполнение текущего шага...")
    except Exception as e:
        print(f"PGN > Не удалось обновить сообщение отмены: {e}")


@dp.callback_query(F.from_user.id == ALLOWED_USER_ID, F.data.startswith("skill:"))
async def on_skill_callback(call: CallbackQuery) -> None:
    """Переключение скилла-режима тумблером из /skills."""
    skill_name = call.data.split(":", 1)[1]
    now_active = skills_manager.toggle_active(skill_name)
    mark = "🟢" if now_active else "⚪"
    state = "включён как постоянный режим" if now_active else "выключен"
    await call.answer(f"{mark} {skill_name} {state}", show_alert=False)

    # Обновляем клавиатуру, чтобы индикатор переключился
    try:
        await call.message.edit_reply_markup(reply_markup=build_skills_keyboard())
    except Exception:
        pass


@dp.callback_query(F.from_user.id == ALLOWED_USER_ID, F.data.startswith("macro:"))
async def on_macro_callback(call: CallbackQuery) -> None:
    """Обработчик пульта быстрых макросов (без пробуждения LLM)."""
    action = call.data.split(":", 1)[1]

    # Яндекс Музыка
    ym_map = {
        "ym_prev": "prev",
        "ym_play": "play_pause",
        "ym_next": "next",
        "ym_like": "like",
    }
    if action in ym_map:
        await call.answer("🎵 Отправляю команду...")
        res = await asyncio.to_thread(yandex_music_control, ym_map[action], None)
        if res.startswith("Ошибка") or "не ответил" in res:
            await bot.send_message(ALLOWED_USER_ID, f"⚠️ {res}")
        return

    # Звук PipeWire
    if action in ("vol_mute", "vol_down", "vol_up"):
        toast = await control_pipewire_volume(action)
        await call.answer(toast, show_alert=False)
        return

    # Скриншот
    if action == "screenshot":
        await call.answer("📸 Делаю скриншот...")
        res = await asyncio.to_thread(
            take_screenshot,
            "pgn_screenshot.png",
            tg_send_photo_bridge,
            True,  # send_to_user=True: дефолт в tools.desktop теперь False
        )
        if res.startswith("Ошибка"):
            await bot.send_message(ALLOWED_USER_ID, f"⚠️ {res}")
        return

    # Статус ПК
    if action == "pc_status":
        await call.answer("📊 Собираю статус...")
        status_text = await collect_pc_status()
        await bot.send_message(ALLOWED_USER_ID, status_text, parse_mode="HTML")
        return

    # Заметки
    if action == "notes":
        await call.answer("📝 Загружаю заметки...")
        text = note_list(include_digested=False, limit=20)
        await send_long_text(ALLOWED_USER_ID, text, header_html="📝 <b>Неразобранные заметки:</b>\n\n")
        return

    # Сводка заметок
    if action == "digest":
        await call.answer("☀️ Запускаю сводку...")
        asyncio.create_task(send_morning_digest(manual=True))
        return

    # База знаний
    if action == "memory":
        await call.answer("📚 Загружаю индекс базы знаний...")
        text = read_ai_memory_index()
        await send_long_text(ALLOWED_USER_ID, text, header_html="📚 <b>База знаний AI-Memory (INDEX.md):</b>\n\n")
        return

    # Очистить контекст
    if action == "clear":
        if agent_lock.locked():
            await call.answer("⏳ Агент сейчас занят — дождись завершения хода.", show_alert=True)
            return
        reset_chat_context()
        await call.answer("🧹 Контекст диалога очищен.", show_alert=False)
        return

    # Стоп LLM
    if action == "stop_llm":
        if agent_lock.locked():
            await call.answer("⏳ Агент сейчас занят — сначала дождись завершения хода.", show_alert=True)
            return
        await call.answer("🛑 Выгружаю модель...")
        request_soft_cancel()
        await stop_llama_server()
        await bot.send_message(ALLOWED_USER_ID, "🛑 Server остановлен, VRAM освобождена.")
        return

    # Рестарт бота (без подтверждения — это безопасно, agent_lock не блокируем)
    if action == "restart_bot":
        await call.answer("Перезапускаю бота...")
        await _trigger_bot_restart(call.message.chat.id if call.message else None)
        return

    # Перезагрузка в Windows (запрос подтверждения)
    if action == "boot_windows":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🪟 Да, в Windows", callback_data="macro:boot_windows_confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="macro:cancel_confirm"),
        ]])
        await call.answer()
        await bot.send_message(
            ALLOWED_USER_ID,
            f"⚠️ <b>Подтверждение:</b> перезагрузить ПК одноразово в Windows (<code>Boot{html.escape(WIN_BOOT_NUM)}</code>)?",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    if action == "boot_windows_confirm":
        await call.answer("🪟 Перезагружаю в Windows...")
        await call.message.edit_text(
            f"🪟 Назначаю <code>Boot{html.escape(WIN_BOOT_NUM)}</code> и перезагружаю ПК в Windows...",
            parse_mode="HTML",
        )
        ok, detail = await reboot_into_windows()
        if not ok:
            await call.message.edit_text(
                f"❌ <b>Не удалось перезагрузить в Windows:</b>\n<code>{html.escape(detail)}</code>",
                parse_mode="HTML",
            )
        return

    # Выключение ПК (запрос подтверждения)
    if action == "poweroff":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⏻ Да, выключить", callback_data="macro:poweroff_confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="macro:cancel_confirm"),
        ]])
        await call.answer()
        await bot.send_message(
            ALLOWED_USER_ID,
            "⚠️ <b>Подтверждение:</b> полностью выключить ПК?",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    if action == "poweroff_confirm":
        await call.answer("⏻ Выключаю ПК...")
        await call.message.edit_text("⏻ Выключаю ПК...", parse_mode="HTML")
        ok, detail = await trigger_systemctl_power("poweroff")
        if not ok:
            await call.message.edit_text(
                f"❌ <b>Не удалось выключить ПК:</b>\n<code>{html.escape(detail)}</code>",
                parse_mode="HTML",
            )
        return

    if action == "cancel_confirm":
        await call.answer("Отменено.")
        await call.message.edit_text("❌ Действие отменено.")
        return

    await call.answer("Неизвестный макрос.", show_alert=True)


# =========================
# Команды Telegram
# =========================


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("start", "panel", "menu"))
async def cmd_panel(message: Message) -> None:
    await message.answer(
        "🎛 <b>Пульт PGN</b>\nВсе кнопки работают мгновенно, без пробуждения LLM:",
        parse_mode="HTML",
        reply_markup=build_macro_keyboard(),
    )


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("skills"))
async def cmd_skills(message: Message) -> None:
    """Список скиллов с инлайн-тумблерами режима (активируется на стороне Python)."""
    skills = skills_manager.list_skills()
    if not skills:
        await message.answer(
            "🧩 Скиллов пока нет. Создай <code>~/pgn/skills/&lt;имя&gt;/SKILL.md</code> "
            "или плоский <code>~/pgn/skills/&lt;имя&gt;.md</code> и вызови /skills снова.",
            parse_mode="HTML",
        )
        return

    active = {s["name"].lower() for s in skills_manager.get_active_skills()}
    lines = ["🧩 <b>Скиллы</b> (тумблер ниже включает постоянный режим):", ""]
    for s in skills:
        mark = "🟢" if s["name"].lower() in active else "⚪"
        trig = f" | триггеры: <code>{html.escape(', '.join(s['triggers']))}</code>" if s["triggers"] else ""
        lines.append(f"{mark} <b>{html.escape(s['name'])}</b> — {html.escape(s['description'] or 'без описания')}{trig}")
    lines.append("")
    lines.append("Разовое применение: <code>/skill &lt;имя&gt; &lt;запрос&gt;</code>")

    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=build_skills_keyboard(),
    )


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("skill"))
async def cmd_skill(message: Message) -> None:
    """Разовое применение скилла: /skill <имя> <запрос>."""
    text = (message.text or "").partition(" ")[2].strip()
    skill_name, _, query = text.partition(" ")
    query = query.strip()

    if not skill_name or not query:
        skills = skills_manager.list_skills()
        names = ", ".join(s["name"] for s in skills) or "(скиллов нет)"
        await message.answer(
            f"Использование: <code>/skill &lt;имя&gt; &lt;запрос&gt;</code>\nДоступные скиллы: {names}",
            parse_mode="HTML",
        )
        return

    skill = skills_manager.get_skill(skill_name)
    if skill is None:
        skills = skills_manager.list_skills()
        names = ", ".join(s["name"] for s in skills) or "(скиллов нет)"
        await message.answer(
            f"⚠️ Скилл <code>{html.escape(skill_name)}</code> не найден.\nДоступные: {names}",
            parse_mode="HTML",
        )
        return

    print(f"PGN > 🧩 Скилл применён разово: {skill['name']} (/skill)")
    wrapped = skills_manager.wrap_request([skill["name"]], query)
    await process_pgn_request(message, wrapped)


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("status"))
async def cmd_status(message: Message) -> None:
    status_text = await collect_pc_status()
    await message.answer(status_text, parse_mode="HTML")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("note"))
async def cmd_note(message: Message) -> None:
    text = (message.text or "").partition(" ")[2].strip()
    if not text:
        await message.answer("Использование: <code>/note Твоя мысль или идея</code>", parse_mode="HTML")
        return
    result = note_add(text)
    await message.answer(f"📝 {result}")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("notes"))
async def cmd_notes(message: Message) -> None:
    text = note_list(include_digested=False, limit=20)
    await send_long_text(message.chat.id, text, header_html="📝 <b>Неразобранные заметки:</b>\n\n")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("digest"))
async def cmd_digest(message: Message) -> None:
    await send_morning_digest(manual=True)


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("memory"))
async def cmd_memory(message: Message) -> None:
    text = read_ai_memory_index(limit_chars=25000)
    await send_long_text(message.chat.id, text, header_html="📚 <b>База знаний AI-Memory (INDEX.md):</b>\n\n")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("clear"))
async def cmd_clear(message: Message) -> None:
    if agent_lock.locked():
        await message.answer("⏳ Агент сейчас занят — дождись завершения хода или нажми /cancel.")
        return
    reset_chat_context()
    await message.answer("🧹 Контекст диалога очищен.")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("stop"))
async def cmd_stop(message: Message) -> None:
    if agent_lock.locked():
        await message.answer("⏳ Агент сейчас занят — сначала дождись завершения хода или нажми /cancel.")
        return
    request_soft_cancel()
    await stop_llama_server()
    await message.answer("🛑 Server остановлен, VRAM освобождена, контекст очищен.")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    if request_soft_cancel():
        await message.answer("🛑 Прерываю текущую задачу...")
    else:
        await message.answer("Сейчас нет активной задачи.")


@dp.message(F.from_user.id == ALLOWED_USER_ID, Command("restart"))
async def cmd_restart(message: Message) -> None:
    """Перезапуск pgn-bot.service. Работает даже при зависшем агенте (без agent_lock)."""
    await _trigger_bot_restart(message.chat.id)


# =========================
# Обработка обычных сообщений и изображений -> LLM
# =========================


async def _extract_user_content(message: Message) -> tuple[str | list[dict] | None, str | None]:
    """Извлекает текст и/или изображение (в формате OpenAI image_url) из сообщения Telegram."""
    caption_or_text = (message.caption or message.text or "").strip()

    file_id: str | None = None
    mime_type: str = "image/jpeg"

    if message.photo:
        photo = message.photo[-1]
        if photo.file_size and photo.file_size > MAX_IMAGE_BYTES:
            return None, "Изображение слишком большое (лимит 10 МБ)."
        file_id = photo.file_id
        mime_type = "image/jpeg"
    elif message.document and (message.document.mime_type or "").lower() in SUPPORTED_IMAGE_MIMES:
        if message.document.file_size and message.document.file_size > MAX_IMAGE_BYTES:
            return None, "Изображение слишком большое (лимит 10 МБ)."
        file_id = message.document.file_id
        mime_type = (message.document.mime_type or "image/png").lower()

    if not file_id:
        if not caption_or_text:
            return None, None
        return caption_or_text, None

    buf = io.BytesIO()
    tg_file = await bot.get_file(file_id)
    await bot.download_file(tg_file.file_path, destination=buf)
    raw_bytes = buf.getvalue()
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        return None, "Изображение превышает лимит 10 МБ."

    b64 = base64.b64encode(raw_bytes).decode("ascii")
    parts: list[dict] = [
        {"type": "text", "text": caption_or_text or "Посмотри на это изображение и опиши/помоги по контексту."},
        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
    ]
    return parts, None


async def process_pgn_request(message: Message, content: str | list[dict]) -> None:
    """Общая логика обработки запроса к PGN: блокировка, статус, запуск агента, ответ."""
    global user_turns_count, last_activity, idle_task, planned_restart

    # Атомарный try-acquire (wait_for c минимальным таймаутом): исключает гонку
    # «два сообщения одновременно прошли проверку locked()» до захвата лока.
    try:
        await asyncio.wait_for(agent_lock.acquire(), timeout=0.001)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await message.answer("⏳ PGN уже выполняет задачу. Дождись завершения или нажми /cancel.")
        return

    try:
        last_activity = time.time()
        if idle_task is None or idle_task.done():
            idle_task = asyncio.create_task(idle_watchdog())

        if user_turns_count >= MAX_USER_TURNS:
            reset_chat_context()
            await message.answer("♻️ Достигнут лимит диалога — контекст автоматически обновлён.")

        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🛑 Прервать", callback_data="cancel_task"),
        ]])
        status_msg = await message.answer("⚙️ Выполняю задачу...", reply_markup=cancel_kb)

        server_ok = await ensure_llama_server_running(status_msg)
        if not server_ok:
            await status_msg.edit_text("❌ Не удалось запустить Server за отведённое время.")
            return

        messages.append({"role": "user", "content": content})
        user_turns_count += 1

        def _status_bridge(text: str) -> None:
            if main_loop is None:
                return

            async def _edit() -> None:
                try:
                    await status_msg.edit_text(text[:4000], reply_markup=cancel_kb)
                except Exception:
                    pass

            asyncio.run_coroutine_threadsafe(_edit(), main_loop)

        pgn.STATUS_CALLBACK = _status_bridge
        try:
            await asyncio.to_thread(pgn.run_agent_turn, messages)
            reply = pgn.LAST_REPLY or "(пустой ответ)"
            # Плановый перезапуск через restart_bot: агент прерывается CANCEL_EVENT'ом —
            # не показываем «🛑 Действие остановлено пользователем», контекст подхватит пост-рестартовый ход
            if planned_restart and reply.startswith("🛑"):
                print(f"PGN > Плановый перезапуск: скрыт ответ '{reply[:60]}' от Telegram.")
                return
        except Exception as e:
            reply = f"❌ Ошибка выполнения агента: {e}"
        finally:
            pgn.STATUS_CALLBACK = None
            last_activity = time.time()
            try:
                await status_msg.delete()
            except Exception:
                pass

        await send_long_text(
            message.chat.id,
            reply,
            header_html=f"💬 <i>Запрос {user_turns_count}/{MAX_USER_TURNS}</i>\n\n",
        )
    finally:
        try:
            agent_lock.release()
        except RuntimeError:
            pass


# =========================
# Голосовые сообщения -> faster-whisper -> PGN
# =========================
# ВАЖНО: voice-хендлер должен быть зарегистрирован ВЫШЕ общего handle_user_message,
# иначе общий хендлер перехватывает голосовые и молча их игнорирует.

WHISPER_MODEL = os.environ.get("PGN_WHISPER_MODEL", "small").strip()  # tiny/small/medium
_whisper_model = None


def _get_whisper():
    """Ленивая загрузка Whisper: модель создаётся один раз при первом голосовом."""
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel

        _whisper_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _whisper_model


def _transcribe_audio(audio_path: str) -> tuple[str | None, str | None]:
    """Синхронная расшифровка голоса (cpu/int8, русский). Возвращает (текст, ошибка)."""
    try:
        import subprocess

        import numpy as np

        # Обходим баг av.open(metadata_errors): декодируем .ogg через ffmpeg
        # в сырой PCM s16le 16kHz mono и передаём numpy-массив в модель напрямую.
        res = subprocess.run(
            ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", "-f", "s16le", "-"],
            capture_output=True,
            check=True,
        )
        audio = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        model = _get_whisper()
        segments, info = model.transcribe(audio, language="ru", beam_size=1)
        text = " ".join(seg.text.strip() for seg in segments).strip()
    except Exception as e:
        return None, f"Не удалось расшифровать голосовое: {e}"
    if not text:
        return None, "В голосовом сообщении ничего не распознано."
    return text, None


async def _augment_with_skills(content: str | list[dict]) -> str | list[dict]:
    """
    Перед вызовом process_pgn_request: подмешивает активные скиллы-режимы
    и скиллы, сработавшие по триггерам (без дублей). Только для текстового контента.
    """
    if isinstance(content, list) or not content.strip():
        return content

    active = skills_manager.get_active_skills()
    triggered = skills_manager.match_trigger_skills(content)

    merged: list[dict] = []
    seen: set[str] = set()
    for s in active + triggered:
        key = s["name"].lower()
        if key not in seen:
            seen.add(key)
            merged.append(s)

    if not merged:
        return content

    triggered_names = {s["name"] for s in triggered}
    for s in triggered:
        print(f"PGN > 🧩 Скилл сработал по триггеру: {s['name']}")

    wrapped = f"{skills_manager.build_skill_block(merged)}\n\n{content}"
    status_note = " + ".join(s["name"] for s in merged)
    src = "триггеры" if triggered_names & {s["name"] for s in merged} else "режимы"
    print(f"PGN > 🧩 К запросу добавлены скиллы ({src}): {status_note}")
    return wrapped


async def _handle_voice(message: Message) -> None:
    status = await message.answer("🎤 Распознаю голосовое (Whisper)…")
    buf = io.BytesIO()
    try:
        tg_file = await bot.get_file(message.voice.file_id)
        await bot.download_file(tg_file.file_path, destination=buf)
        buf.seek(0)
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=True) as tmp:
            tmp.write(buf.getvalue())
            tmp.flush()
            text, err = await asyncio.to_thread(_transcribe_audio, tmp.name)
    except Exception as e:
        await status.edit_text(f"⚠️ Ошибка скачивания голосового: {e}")
        return

    if err:
        await status.edit_text(f"⚠️ {err}")
        return

    await status.edit_text(f"🗣️ Распознано: <i>{html.escape(text[:600])}</i>\n\n⚙️ Отправляю в PGN…", parse_mode="HTML")
    await process_pgn_request(message, await _augment_with_skills(text))
    await status.delete()


@dp.message(F.from_user.id == ALLOWED_USER_ID, F.voice)
async def handle_voice(message: Message) -> None:
    await _handle_voice(message)


# =========================
# Документы (PDF, DOCX, XLSX, текст/код) -> PGN
# =========================
# ВАЖНО: document-хендлер должен быть зарегистрирован ВЫШЕ общего handle_user_message,
# иначе общий хендлер перехватит документ и проигнорирует его.

def _encode_png_image_part(image_path: Path) -> dict | None:
    """Кодирует PNG в OpenAI image_url part (та же механика Vision, что и для F.photo)."""
    try:
        raw = image_path.read_bytes()
    except Exception:
        return None
    b64 = base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


async def _handle_document(message: Message) -> None:
    doc = message.document
    if doc is None:
        return

    original_name = Path(doc.file_name or "file").name  # очистка пути: Path(name).name
    ext = Path(original_name).suffix.lower()

    # Изображения, присланные как файл, оставляем на прежней vision-ветке общего хендлера.
    if ext in IMAGE_EXTENSIONS or (doc.mime_type or "").lower() in SUPPORTED_IMAGE_MIMES:
        content, err = await _extract_user_content(message)
        if err:
            await message.answer(f"⚠️ {err}")
            return
        if content is not None:
            await process_pgn_request(message, content)
        return

    if doc.file_size and doc.file_size > MAX_DOCUMENT_BYTES:
        await message.answer("⚠️ Файл слишком большой (лимит 20 МБ).")
        return

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{original_name}"
    dest = UPLOADS_DIR / safe_name

    status = await message.answer("📄 Скачиваю файл…")
    try:
        tg_file = await bot.get_file(doc.file_id)
        await bot.download_file(tg_file.file_path, destination=dest)
        if dest.stat().st_size > MAX_DOCUMENT_BYTES:
            dest.unlink()  # unlink переносит в карантин ~/.local/share/pgn/trash/
            await status.edit_text("⚠️ Файл слишком большой (лимит 20 МБ).")
            return
    except Exception as e:
        await status.edit_text(f"⚠️ Ошибка скачивания файла: {e}")
        return

    user_request = (message.caption or "").strip() or "Проанализируй этот файл"

    result = await asyncio.to_thread(extract_file_content, dest)
    if result.get("error"):
        await status.edit_text(f"⚠️ {result['error']}")
        return

    text = result.get("text") or ""
    preview_images = result.get("preview_images") or []

    # --- Скан-PDF: передаём превью через ту же vision-механику, что и для фото ---
    if result.get("is_scanned_pdf") and preview_images:
        parts: list[dict] = [
            {
                "type": "text",
                "text": (
                    f"{user_request}\n\n"
                    f"Пользователь прислал сканированный PDF: {dest.name} "
                    f"(текстовый слой отсутствует, это картинки страниц). "
                    f"Ниже — первые страницы документа как изображения."
                ),
            }
        ]
        for img_path in preview_images:
            part = _encode_png_image_part(img_path)
            if part:
                parts.append(part)
        await status.delete()
        await process_pgn_request(message, parts)
        return

    # --- Короткий текст: целиком в контекст ---
    if len(text) <= LOCAL_LLM_TEXT_LIMIT:
        if text.strip():
            prompt = (
                f"{user_request}\n\n"
                f"Пользователь прислал файл: {dest.name} (сохранён: {dest})\n"
                f"Содержимое файла:\n---\n{text}\n---"
            )
        else:
            prompt = (
                f"{user_request}\n\n"
                f"Пользователь прислал файл: {dest.name} (сохранён: {dest}). "
                f"Из файла не удалось извлечь текст — он пуст. "
                f"Можешь посмотреть на него через read_file или bash."
            )
        await status.delete()
        await process_pgn_request(message, prompt)
        return

    # --- Длинный текст: файл + превью, агент читает фрагменты сам ---
    txt_path = dest.with_name(f"{dest.name}.txt")
    txt_path.write_text(text, encoding="utf-8")
    lines_count = text.count("\n") + 1
    prompt = (
        f"{user_request}\n\n"
        f"Пользователь прислал файл: {dest.name}\n"
        f"Исходный файл: {dest}\n"
        f"Извлечённый текст: {len(text)} символов, {lines_count} строк "
        f"(слишком большой для контекста, сохранён в {txt_path}).\n\n"
        f"Первые 1500 символов:\n---\n{text[:1500]}\n---\n\n"
        f"Чтобы изучить содержимое, читай нужные фрагменты через read_file или bash "
        f"(head/sed/grep) в файле {txt_path}."
    )
    await status.delete()
    await process_pgn_request(message, prompt)


@dp.message(F.from_user.id == ALLOWED_USER_ID, F.document)
async def handle_document(message: Message) -> None:
    await _handle_document(message)


@dp.message(F.from_user.id == ALLOWED_USER_ID)
async def handle_user_message(message: Message) -> None:
    content, err = await _extract_user_content(message)
    if err:
        await message.answer(f"⚠️ {err}")
        return
    if content is None:
        return
    content = await _augment_with_skills(content)
    await process_pgn_request(message, content)


async def main() -> None:
    global main_loop, digest_task, messages, user_turns_count
    main_loop = asyncio.get_running_loop()

    # --- Автовосстановление после перезапуска ---
    restored = False
    if RESTART_STATE_FILE.exists():
        try:
            payload = json.loads(RESTART_STATE_FILE.read_text(encoding="utf-8"))
            saved_messages = payload.get("messages") or []
            if saved_messages:
                messages = saved_messages
                user_turns_count = int(payload.get("user_turns_count", 0))
                restored = True
                print(
                    f"PGN > Контекст восстановлен: {len(messages)} сообщений, "
                    f"ходов: {user_turns_count}. Причина перезапуска: {payload.get('reason', 'не указана')}"
                )
        except Exception as e:
            print(f"PGN > Ошибка чтения restart_state.json: {e}")
        finally:
            RESTART_STATE_FILE.unlink(missing_ok=True)  # немедленное удаление файла состояния

    await bot.set_my_commands([
        BotCommand(command="panel", description="Пульт быстрых макросов"),
        BotCommand(command="status", description="Статус ПК и GPU"),
        BotCommand(command="note", description="Быстрая заметка к утренней сводке"),
        BotCommand(command="notes", description="Список неразобранных заметок"),
        BotCommand(command="digest", description="Сформировать сводку заметок сейчас"),
        BotCommand(command="memory", description="Показать долговременную память"),
        BotCommand(command="clear", description="Очистить контекст диалога"),
        BotCommand(command="stop", description="Выгрузить LLM из VRAM"),
        BotCommand(command="restart", description="Перезапустить pgn-bot.service"),
        BotCommand(command="cancel", description="Прервать текущую задачу"),
        BotCommand(command="skills", description="Список скиллов и тумблеры режимов"),
        BotCommand(command="skill", description="Разовое применение скилла: /skill <имя> <запрос>"),
    ])

    digest_task = asyncio.create_task(morning_digest_scheduler())
    print(f"PGN Telegram Bot запущен. Утренняя сводка в {DIGEST_TIME}, Windows Boot{WIN_BOOT_NUM}.")

    if restored:
        asyncio.create_task(_post_restart_one_turn())

    await dp.start_polling(bot)


async def _post_restart_one_turn() -> None:
    """После восстановления: делает ОДИН ход PGN без искусственных сообщений и сообщает о перезапуске."""
    try:
        await asyncio.sleep(1)
        async with agent_lock:
            # Предварительно поднимаем llama-server, иначе ход упадёт на мёртвом endpoint
            await ensure_llama_server_running()

            # Один агентный ход на восстановленном контексте (без подмешивания мусора в messages)
            await asyncio.to_thread(pgn.run_agent_turn, messages)
            await bot.send_message(
                ALLOWED_USER_ID,
                "🔄 Бот перезапущен. Контекст восстановлен из restart_state.json. "
                "Тебе нужно завершить ответ пользователю по прерванной задаче.",
            )
            # Итоговый ответ агента — тоже в Telegram, а не только в stdout/journalctl
            reply = pgn.LAST_REPLY
            if reply:
                await send_long_text(
                    ALLOWED_USER_ID,
                    reply,
                    header_html="🔄 <i>Ответ после перезапуска</i>\n\n",
                )
            else:
                print("PGN > Пост-перезапусковый ход вернул пустой LAST_REPLY — ответ не отправлен.")
    except Exception as e:
        print(f"PGN > Ошибка пост-перезапускового хода: {e}")


if __name__ == "__main__":
    asyncio.run(main())