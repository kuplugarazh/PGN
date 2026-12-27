import json
import os
import re
import subprocess
import sys
import tempfile
import time
import base64
import io
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from openai import OpenAI

from pgn_config import (
    BACKUP_DIR,
    COMPACT_THRESHOLD_CHARS,
    HOME_DIR,
    MAX_AGENT_STEPS,
    MAX_CONSECUTIVE_SELF_RESTARTS,
    MODEL,
    PGN_ROOT,
    RESTART_STATE_FILE,
    TRASH_DIR,
    WORKSPACE,
    PermissionLevel,
    ensure_pgn_environment,
    is_critical_config_or_core,
    resolve_user_path,
)
from tools.cli_anything import (
    CLI_ANYTHING_DISPATCH,
    CLI_ANYTHING_PROMPT,
    CLI_ANYTHING_TOOLS,
    get_installed_harnesses_prompt,
    should_enable_cli_anything,
)
from tools.desktop import (
    DESKTOP_DISPATCH,
    DESKTOP_TOOLS,
    take_screenshot,
)
from tools.notes import (
    NOTES_DISPATCH,
    NOTES_TOOLS,
)
from tools.system import (
    SYSTEM_DISPATCH,
    SYSTEM_TOOLS,
)

# =========================
# Хуки совместимости с Telegram-ботом (bot.py)
# =========================

CONFIRM_CALLBACK: Callable[[str, dict, PermissionLevel], bool] | None = None
SEND_PHOTO_CALLBACK: Callable[[str, str], bool] | None = None
STATUS_CALLBACK: Callable[[str], None] | None = None
RESTART_CALLBACK: Callable[[str], None] | None = None
# Хук для снимка текущего контекста диалога (устанавливается bot.py)
get_restart_context: Callable[[], dict] | None = None
LAST_REPLY: str = ""
CANCEL_EVENT = threading.Event()
LAST_SCREENSHOT_PATH: str | None = None

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="local",
)

# =========================
# Сборка реестра инструментов
# =========================

BASE_TOOLS = [
    *SYSTEM_TOOLS,
    *DESKTOP_TOOLS,
    *NOTES_TOOLS,
]

# Полный список (для обратной совместимости)
tools = [*BASE_TOOLS, *CLI_ANYTHING_TOOLS]


def _encode_screenshot_data_url(path: str, max_width: int = 1600) -> str | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        from PIL import Image

        with Image.open(p) as img:
            img = img.convert("RGB")
            if img.width > max_width:
                ratio = max_width / img.width
                img = img.resize((max_width, int(img.height * ratio)), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/png;base64,{b64}"
    except Exception:
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{b64}"


def _run_take_screenshot(args: dict) -> str:
    global LAST_SCREENSHOT_PATH
    from tools import desktop as desktop_mod

    result = take_screenshot(
        filename=args.get("filename", "pgn_screenshot.png"),
        send_photo_callback=SEND_PHOTO_CALLBACK,
        send_to_user=bool(args.get("send_to_user", False)),
    )
    LAST_SCREENSHOT_PATH = desktop_mod.LAST_SCREENSHOT_PATH
    return result


# =========================
# Безопасный перезапуск бота
# =========================

def _save_restart_context(reason: str) -> None:
    """Сохраняет текущий контекст диалога (messages + user_turns_count) в restart_state.json."""
    ctx = get_restart_context() if get_restart_context is not None else None
    payload = {
        "version": 3,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "reason": reason,
        "messages": (ctx.get("messages") if ctx else None) or [],
        "user_turns_count": (ctx.get("user_turns_count") if ctx else 0) or 0,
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
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _run_restart_bot(args: dict) -> str:
    """Сохраняет контекст, уведомляет Telegram и перезапускает systemd-сервис pgn-bot."""
    reason = str(args.get("reason", "")).strip() or "Без указанной причины"
    try:
        _save_restart_context(reason)
    except Exception as e:
        return f"Ошибка сохранения состояния перед перезапуском: {e}"

    if RESTART_CALLBACK is not None:
        try:
            RESTART_CALLBACK(reason)
        except Exception as e:
            print(f"PGN > Не удалось отправить уведомление о перезапуске: {e}")

    try:
        subprocess.Popen(
            [
                "systemd-run", "--user", "--on-active=1s",
                "systemctl", "--user", "restart", "pgn-bot.service",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        return f"Ошибка запуска перезапуска: {e} (состояние сохранено в {RESTART_STATE_FILE})"

    time.sleep(0.5)
    CANCEL_EVENT.set()  # прерываем текущий цикл агента: процесс скоро умрёт
    print(f"PGN > Перезапуск запрошен. Причина: {reason}")
    sys.stdout.flush()
    return (
        "Перезапуск бота запущен: контекст сохранён, сервис pgn-bot.service "
        "перезапустится через ~1 секунду. Текущий ход прерван."
    )


TOOL_DISPATCH: dict[str, Callable[[dict], str]] = {
    **SYSTEM_DISPATCH,
    **DESKTOP_DISPATCH,
    **CLI_ANYTHING_DISPATCH,
    **NOTES_DISPATCH,
    "take_screenshot": _run_take_screenshot,
    "restart_bot": _run_restart_bot,
}


RESTART_BOT_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "restart_bot",
        "description": (
            "Безопасный перезапуск процесса PGN-бота с сохранением контекста диалога. "
            "Используй ВСЕГДА этот инструмент вместо `systemctl restart pgn-bot` через bash. "
            "После вызова бот завершится на ~1-2 секунды и продолжит с сохранённым контекстом."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Причина перезапуска (сохраняется в состояние для следующего старта).",
                },
            },
            "required": ["reason"],
        },
    },
}


def call_tool(tool_name: str, arguments: dict) -> str:
    handler = TOOL_DISPATCH.get(tool_name)
    if handler is None:
        return f"Ошибка: неизвестный инструмент: {tool_name}"
    return handler(arguments)


# =========================
# Политика разрешений (Security & Permissions)
# =========================


def permission_for_tool(tool_name: str, arguments: dict) -> PermissionLevel:
    """Определяет уровень риска по типу операции и целевым объектам."""
    if tool_name in ("read_file", "take_screenshot", "web_search", "web_fetch", "note_list"):
        return PermissionLevel.READ

    if tool_name in ("cli_anything_install",):
        return PermissionLevel.HIGH

    if tool_name == "cli_hub":
        return PermissionLevel.HIGH if arguments.get("action") == "install" else PermissionLevel.READ

    if tool_name == "cli_anything_progress":
        if arguments.get("action") == "init":
            return PermissionLevel.HIGH
        if arguments.get("action") == "status":
            return PermissionLevel.READ
        return PermissionLevel.LOW

    if tool_name == "cli_anything_registry":
        return PermissionLevel.HIGH if arguments.get("action") in ("register", "unregister") else PermissionLevel.READ

    if tool_name in ("bash", "yandex_music_control", "desktop_control", "note_add"):
        return PermissionLevel.LOW

    if tool_name in ("write_file", "edit_file"):
        path_str = str(arguments.get("path", ""))
        if is_critical_config_or_core(path_str):
            return PermissionLevel.HIGH
        return PermissionLevel.LOW

    if tool_name == "privileged_system":
        if arguments.get("action") == "systemctl_status":
            return PermissionLevel.READ
        return PermissionLevel.HIGH

    return PermissionLevel.MEDIUM


def confirmation_text(tool_name: str, arguments: dict) -> str:
    if tool_name in ("write_file", "edit_file"):
        return f"изменить защищённый системный файл/конфиг: {arguments.get('path', '')}"
    if tool_name == "privileged_system":
        return f"выполнить привилегированную операцию {arguments.get('action')} -> {arguments.get('target')}"
    if tool_name == "cli_hub" and arguments.get("action") == "install":
        return f"установить сторонний CLI-Anything Harness: {arguments.get('name')} через CLI-Hub"
    if tool_name == "cli_anything_progress" and arguments.get("action") == "init":
        return f"создать файл прогресса CLI-Anything для {arguments.get('software')} в {arguments.get('target')}"
    if tool_name == "cli_anything_registry":
        return f"изменить локальный реестр CLI-Anything: {arguments.get('action')} {arguments.get('software', '')}"
    if tool_name == "cli_anything_install":
        return f"установить локальный Harness {arguments.get('software')} из {arguments.get('target')} в venv CLI-Hub (выполнить setup.py)"
    return f"выполнить {tool_name} ({arguments})"


def confirm_action(
    tool_name: str, arguments: dict, level: PermissionLevel = PermissionLevel.HIGH
) -> bool:
    if CONFIRM_CALLBACK is not None:
        return CONFIRM_CALLBACK(tool_name, arguments, level)

    action = confirmation_text(tool_name, arguments)
    answer = input(
        f"\nPGN запрашивает подтверждение [{level.value}]: {action}\n"
        "Разрешить? [y/N] "
    )
    return answer.strip().lower() in ("y", "yes", "д", "да")


def authorize_tool(tool_name: str, arguments: dict) -> tuple[bool, PermissionLevel, str | None]:
    level = permission_for_tool(tool_name, arguments)
    if level in (PermissionLevel.READ, PermissionLevel.LOW):
        return True, level, None

    if confirm_action(tool_name, arguments, level):
        return True, level, None

    return False, level, "Операция отменена пользователем."


# =========================
# Системный промпт PGN (облегчённый базовый)
# =========================

SYSTEM_PROMPT = f"""Ты — PGN (Personal AI Environment), автономный компьютерный ИИ-агент и ассистент пользователя на Arch Linux + Hyprland.

ТВОЯ ФИЛОСОФИЯ:
Максимальная самостоятельность при технически контролируемых последствиях.
Не переспрашивай пользователя перед каждым шагом: самостоятельно анализируй задачу, выстраивай план, выполняй команды, проверяй результат и исправляй ошибки, если что-то пошло не так.
Не полагайся слепо на собственную память в фактических вопросах: при любых сомнениях в достоверности сведений обращайся к веб-поиску.

СРЕДА И ПУТИ:
- Домашняя директория: {HOME_DIR} (~)
- Рабочая директория по умолчанию для проектов и скриптов: {WORKSPACE}
- Исходный код PGN: {PGN_ROOT}
- Конфигурация Hyprland управляется ИСКЛЮЧИТЕЛЬНО через ~/.config/hypr/hyprland.lua (никогда не предлагай редактировать hyprland.conf).

ПРАВИЛА РАБОТЫ С ИНСТРУМЕНТАМИ:
1. УНИВЕРСАЛЬНЫЙ ТЕРМИНАЛ (`bash`):
   - Твой главный инструмент для работы с ОС: навигация, поиск, git, pytest, запуск скриптов, мониторинг и завершение процессов (`ps`, `pgrep`, `kill`), звук (`wpctl`), буфер обмена (`wl-copy`, `wl-paste`), поиск пакетов (`yay -Ss`).
   - Терминал работает в песочнице `bwrap` без root-прав (`sudo` внутри `bash` отключён на уровне ядра).
   - Удаление файлов через `rm` автоматически переносит их в карантин `~/.local/share/pgn/trash/`.
2. ПОИСК И ПРОВЕРКА ДОСТОВЕРНОСТИ (`web_search`, `web_fetch`):
   - Используй `web_search` для уточнения достоверности фактов и любых деталей, в которых нет полной уверенности (для свежих событий передавай `topic="news"` и `time_range="day"` / `"week"`).
   - Используй `web_fetch`, когда нужно изучить полное содержимое конкретной страницы.
   - Всегда прикладывай URL использованных источников.
3. РАБОТА С ФАЙЛАМИ (`read_file`, `write_file`, `edit_file`):
   - Перед изменением существующего файла прочитай нужный участок через `read_file`.
   - Для точечных правок используй `edit_file` — он делает автобэкап в `~/.local/share/pgn/backups/` и проверяет синтаксис `.py`.
   - ВСЕ новые файлы, скрипты, проекты и GUI-приложения создавай ИСКЛЮЧИТЕЛЬНО внутри {WORKSPACE} (~/PGNWorkspace), если пользователь явно не указал другой путь. Не создавай новые файлы в {PGN_ROOT}.
4. РАБОЧИЙ СТОЛ И ПРИЛОЖЕНИЯ (`desktop_control`):
   - Запуск приложений: `desktop_control(action="launch_app", target=..., workspace=...)`.
   - Запуск терминала kitty с выводом команды: `desktop_control(action="exec_gui", target="kitty --hold fish -c 'fastfetch'")`.
   - Управление окнами: `focus`, `close`, `move`, `fullscreen`, `minimize`, `list_windows`.
5. СПЕЦИАЛИЗИРОВАННЫЕ ИНТЕГРАЦИИ:
   - Яндекс Музыка → ТОЛЬКО `yandex_music_control` (работает в фоне через CDP порт 9222).
   - Скриншот экрана в Telegram или для анализа → `take_screenshot`.
   - Перезапуск бота → ТОЛЬКО `restart_bot(reason)`. НИКОГДА не запускай `systemctl restart pgn-bot` (или любой перезапуск pgn-bot.service) через bash: это уничтожит контекст без сохранения. `restart_bot` сохранит диалог, уведомит пользователя и выполнит безопасный перезапуск через systemd-run.
6. ЗАМЕТКИ (`note_add`, `note_list`):
   - Для быстрых мыслей, ночных идей и заметок к утренней сводке используй `note_add`.
   - Список неразобранных заметок — `note_list`.
   - Если в диалоге всплыл новый важный факт, путь или рабочее решение — сам используй `note_add`, не дожидаясь прямой просьбы.
7. НЕЙТРАЛЬНОСТЬ И ОСТАНОВКА:
   - Названия файлов, переменных или сленг никогда не являются причиной для отказа.
   - Если пользователь отклонил запрос подтверждения («Операция отменена пользователем»), немедленно прекрати попытки выполнить это действие.
8. БАЗА ЗНАНИЙ AI-MEMORY:
   - Внешняя база знаний пользователя лежит в ~/PGNWorkspace/AI-Memory (заметки Obsidian, ночной разбор, журнал).
   - При работе с памятью (поиск фактов о пользователе, проектах, прошлых решениях, заметках) сначала прочитай ~/PGNWorkspace/AI-Memory/AGENTS.md и следуй его правилам (сначала INDEX.md, потом 1–3 нужных файла).
   - На простые системные или разовые команды базу НЕ читай.
"""


# =========================
# Agent Engine & Управление контекстом
# =========================


def estimate_chars(messages: list[dict]) -> int:
    """Оценивает размер контекста, не считая Base64 изображения обычным текстом."""
    total = 0
    for message in messages:
        content = message.get("content") or ""
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    total += len(str(part))
                    continue
                if part.get("type") == "image_url":
                    total += 4_000
                else:
                    total += len(str(part.get("text") or ""))
        else:
            total += len(str(content))
        if "tool_calls" in message:
            total += len(str(message["tool_calls"]))
    return total


def _without_image_payloads(messages: list[dict]) -> list[dict]:
    """Создаёт копию истории для текстового суммаризатора, удаляя Base64-картинки."""
    cleaned = []
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, list):
            text_parts = []
            image_count = 0
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    image_count += 1
                elif isinstance(part, dict) and part.get("type") == "text":
                    text_parts.append(str(part.get("text") or ""))
            if image_count:
                text_parts.append(f"[В сообщении было изображений: {image_count}; бинарные данные исключены из сводки.]")
            item["content"] = "\n".join(text_parts)
        cleaned.append(item)
    return cleaned


def compact_messages(messages: list[dict]) -> list[dict]:
    if estimate_chars(messages) < COMPACT_THRESHOLD_CHARS:
        return messages

    print("[COMPACT] Контекст заполнен. Запускаю сжатие истории...")
    system_msg = messages[0]
    body = messages[1:]
    if len(body) <= 8:
        return messages

    tail_chunk = body[-8:]
    middle_chunk = body[:-8]

    try:
        summary_resp = client.chat.completions.create(
            model=MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Сожми историю выполненных шагов агента в плотную техническую сводку. "
                        "Сохрани: пути к файлам, внесённые изменения, результаты команд и текущие ошибки."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        _without_image_payloads(middle_chunk),
                        ensure_ascii=False,
                    )[:40000],
                },
            ],
        )
        summary_text = summary_resp.choices[0].message.content or "История сжата."
    except Exception as e:
        print(f"[COMPACT] Сжатие истории не удалось ({type(e).__name__}: {e}) — возвращаю историю без изменений.")
        return messages

    compacted = [
        system_msg,
        {"role": "user", "content": f"[СВОДКА ПРЕДЫДУЩИХ ШАГОВ АГЕНТА]:\n{summary_text}"},
        *tail_chunk,
    ]
    print(f"[COMPACT] Сжатие завершено: {len(messages)} -> {len(compacted)} сообщений.")
    return compacted


def source_fingerprint() -> tuple[int, int] | None:
    try:
        st = Path(__file__).resolve().stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def is_current_source(raw_path: str) -> bool:
    try:
        return resolve_user_path(raw_path) == Path(__file__).resolve()
    except Exception:
        return False


def save_restart_state(messages: list[dict], restart_count: int) -> None:
    payload = {
        "version": 3,
        "restart_count": restart_count,
        "messages": messages,
        "user_turns_count": 0,
    }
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
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def load_restart_state() -> tuple[list[dict], int] | None:
    """Восстанавливает состояние: (messages, user_turns_count). Файл удаляется сразу после чтения."""
    if not RESTART_STATE_FILE.exists():
        return None
    try:
        payload = json.loads(RESTART_STATE_FILE.read_text(encoding="utf-8"))
        messages = payload["messages"]
        user_turns_count = int(payload.get("user_turns_count", 0))
        RESTART_STATE_FILE.unlink(missing_ok=True)
        return messages, user_turns_count
    except Exception as e:
        print(f"PGN > Не удалось восстановить состояние после перезапуска: {e}")
        RESTART_STATE_FILE.unlink(missing_ok=True)
        return None


def _extract_last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
            return "\n".join(parts)
    return ""


def _is_tool_error(result: str) -> bool:
    if result.startswith(("Ошибка", "Установка отклонена", "Регистрация отклонена", "Нельзя ")):
        return True
    if result.startswith("Код завершения: ") and not result.startswith("Код завершения: 0"):
        return True
    return False


def generate_notes_digest(notes: list[dict]) -> str:
    """Формирует утреннюю сводку по списку заметок и добавляет 1–2 конкретных совета от ИИ."""
    formatted_notes = []
    for n in notes:
        ts = str(n.get("created_at", ""))[:16].replace("T", " ")
        tags = f" [{n['tags']}]" if n.get("tags") else ""
        formatted_notes.append(f"- (#{n['id']}, {ts}{tags}): {n['content']}")

    raw_list = "\n".join(formatted_notes)
    prompt = (
        "Пользователь оставил эти мысли и заметки за последнее время:\n\n"
        f"{raw_list}\n\n"
        "Сделай короткую, бодрую утреннюю сводку на русском:\n"
        "1. Кратко структурируй все записи (если похожи — сгруппируй, ничего не теряй).\n"
        "2. В отдельном блоке «💡 Мысли от PGN» дай 1–3 конкретные, практичные подсказки "
        "или идеи следующего шага под его систему — без воды и нравоучений.\n"
        "3. НЕ используй Markdown (никаких #, **, __, --- и ```). "
        "Оформляй текст просто: эмодзи, пустые строки, списки через «•» или «1.»."
    )

    try:
        resp = client.chat.completions.create(
            model=MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Ты — PGN, личный AI-ассистент на Arch Linux + Hyprland + PipeWire, "
                        "видеокарта RTX 4060, сам PGN написан на Python и работает через Telegram-бота. "
                        "Никогда не советуй софт под Windows/macOS. Пиши лаконично и без Markdown-разметки."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        )
        reply = (resp.choices[0].message.content or "").strip()
        if reply:
            reply = re.sub(r"(?m)^\s*#{1,6}\s*", "", reply)
            reply = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", "", reply)
            reply = reply.replace("**", "").replace("__", "")
            reply = re.sub(r"\n{3,}", "\n\n", reply).strip()
            return reply
    except Exception as e:
        return f"(Не удалось сгенерировать ИИ-анализ: {e})\n\nСырой список твоих заметок:\n{raw_list}"

    return f"Сырой список твоих заметок:\n{raw_list}"


def _format_step_log(step_num: int, tool_name: str, args: dict) -> str:
    short_args = str(args)[:80]
    return f"{step_num}. 🛠 `{tool_name}` {short_args}"


def _fill_cancelled_tool_calls(
    messages: list[dict],
    tool_calls: list[dict],
    content: str = "Отменено: остановка агента.",
) -> None:
    """Дозаполняет tool-сообщениями все оставшиеся вызовы, чтобы история messages не осталась битой."""
    for tc in tool_calls:
        messages.append({
            "role": "tool",
            "tool_call_id": tc.id,
            "content": content,
        })


def _create_completion(request_messages: list[dict], active_tools: list[dict], max_attempts: int = 3):
    """Вызов chat.completions.create с ретраями, коротким бэкоффом и явным timeout."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return client.chat.completions.create(
                model=MODEL,
                messages=request_messages,
                tools=active_tools,
                timeout=120,
            )
        except Exception as e:
            last_exc = e
            if attempt < max_attempts:
                backoff = 1.5 * attempt
                print(f"[API] Попытка {attempt}/{max_attempts} не удалась ({type(e).__name__}: {e}). Повтор через {backoff:.1f}с...")
                time.sleep(backoff)
    assert last_exc is not None
    print(f"[API] Все {max_attempts} попыток исчерпаны: {type(last_exc).__name__}: {last_exc}")
    raise last_exc


def run_agent_turn(
    messages: list[dict],
    restart_count: int = 0,
    task_state: object | None = None,
) -> object | None:
    """Основной цикл автономного агента PGN (совместим по сигнатуре с bot.py)."""
    global LAST_REPLY
    LAST_REPLY = ""
    CANCEL_EVENT.clear()
    ensure_pgn_environment()

    # 1. Подмешиваем список установленных локальных Harness
    harnesses_block = get_installed_harnesses_prompt()

    # 2. Умный роутинг: подключаем тяжёлые тулы CLI-Anything только когда они реально нужны
    cli_mode = should_enable_cli_anything(messages)
    active_tools = [*BASE_TOOLS, *CLI_ANYTHING_TOOLS, RESTART_BOT_TOOL_SCHEMA] if cli_mode else [*BASE_TOOLS, RESTART_BOT_TOOL_SCHEMA]

    repeat_tracker: dict[str, int] = {}
    empty_reply_retries = 0
    self_updated = False
    used_gui_action = False
    step_log: list[str] = []

    for step in range(1, MAX_AGENT_STEPS + 1):
        if CANCEL_EVENT.is_set():
            LAST_REPLY = "🛑 Выполнение прервано пользователем."
            print(f"PGN > {LAST_REPLY}")
            return None

        # Возвращённое сжатие контекста при длинных цепочках
        messages[:] = compact_messages(messages)

        # Собираем временную копию сообщений с динамическими блоками в system prompt
        request_messages = list(messages)
        if request_messages and request_messages[0].get("role") == "system":
            extra_blocks = [b for b in (harnesses_block, CLI_ANYTHING_PROMPT if cli_mode else "") if b]
            if extra_blocks:
                request_messages[0] = {
                    "role": "system",
                    "content": request_messages[0]["content"] + "\n\n" + "\n\n".join(extra_blocks),
                }

        try:
            response = _create_completion(request_messages, active_tools)
        except Exception:
            LAST_REPLY = "🛑 Ошибка API: все попытки запроса к модели исчерпаны."
            print(f"PGN > {LAST_REPLY}")
            return None

        if CANCEL_EVENT.is_set():
            LAST_REPLY = "🛑 Выполнение прервано пользователем."
            print(f"PGN > {LAST_REPLY}")
            return None

        message = response.choices[0].message
        assistant_message: dict = {
            "role": "assistant",
            "content": message.content or "",
        }

        if message.tool_calls:
            assistant_message["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in message.tool_calls
            ]

        messages.append(assistant_message)

        if not message.tool_calls:
            if self_updated and CONFIRM_CALLBACK is None and restart_count < MAX_CONSECUTIVE_SELF_RESTARTS:
                save_restart_state(messages, restart_count + 1)
                print("PGN > Исходный код обновлён и проверен. Перезапуск процесса...")
                sys.stdout.flush()
                os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])

            if not (message.content or "").strip() and empty_reply_retries < 1:
                finish_reason = response.choices[0].finish_reason
                print(f"[DEBUG EMPTY] step={step} finish={finish_reason} raw={message.model_dump()}")
                empty_reply_retries += 1
                messages.pop()
                messages.append({
                    "role": "user",
                    "content": (
                        "Кратко подтверди пользователю результат выполненного действия."
                        if step > 1
                        else "Ответь пользователю или вызови нужный инструмент."
                    ),
                })
                continue

            if used_gui_action:
                time.sleep(0.5)
                _run_take_screenshot({
                    "filename": "pgn_final.png",
                    "send_to_user": True,
                    "analyze": False,
                })

            LAST_REPLY = message.content or "(пустой ответ)"
            print(f"PGN > {LAST_REPLY}")
            return None

        cancelled_by_user = False
        pending_vision_paths: list[str] = []

        for tc_idx, tc in enumerate(message.tool_calls):
            if cancelled_by_user or CANCEL_EVENT.is_set():
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": "Операция отменена пользователем.",
                })
                continue

            tool_name = tc.function.name
            fp_before = source_fingerprint()

            try:
                arguments = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError as e:
                result = f"Ошибка JSON в аргументах инструмента: {e}"
                arguments = {}
            else:
                allowed, level, denial_reason = authorize_tool(tool_name, arguments)
                if not allowed:
                    result = denial_reason or "Операция отклонена."
                else:
                    step_log.append(_format_step_log(step, tool_name, arguments))
                    status_text = "⚙️ Выполняю задачу...\n\n" + "\n".join(step_log[-10:])
                    if STATUS_CALLBACK is not None:
                        try:
                            STATUS_CALLBACK(status_text)
                        except Exception:
                            pass

                    try:
                        print(f"[EXEC] {tool_name} [{level.value}]")
                        result = call_tool(tool_name, arguments)
                    except KeyError as e:
                        result = f"Ошибка: отсутствует обязательный аргумент {e}."
                    except Exception as e:
                        result = f"Ошибка выполнения {tool_name}: {e}"

            if (
                tool_name == "take_screenshot"
                and not _is_tool_error(result)
                and bool(arguments.get("analyze", True))
                and LAST_SCREENSHOT_PATH
            ):
                pending_vision_paths.append(LAST_SCREENSHOT_PATH)

            if (
                tool_name in ("desktop_control", "yandex_music_control")
                and not _is_tool_error(result)
            ):
                used_gui_action = True

            # Circuit Breaker: защита от зацикливания на одной и той же ошибке
            call_sig = f"{tool_name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
            if _is_tool_error(result):
                repeat_tracker[call_sig] = repeat_tracker.get(call_sig, 0) + 1
                if repeat_tracker[call_sig] == 2:
                    result += (
                        "\n\n[PGN SYSTEM]: Ты уже 2 раза подряд получил ошибку на этом же вызове. "
                        "НЕ повторяй его с теми же аргументами — смени подход или остановись и спроси пользователя."
                    )
                elif repeat_tracker[call_sig] >= 3:
                    LAST_REPLY = (
                        f"🛑 Агент остановлен защитой от зацикливания: инструмент `{tool_name}` "
                        f"трижды подряд завершился с ошибкой.\nПоследняя ошибка:\n{result[:800]}"
                    )
                    print(f"PGN > {LAST_REPLY}")
                    # Дозаполняем оставшиеся вызовы tool-ответами, чтобы не оставить битую историю
                    _fill_cancelled_tool_calls(
                        messages,
                        message.tool_calls[tc_idx + 1:],
                    )
                    return None

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": result,
            })

            if result == "Операция отменена пользователем.":
                cancelled_by_user = True

            if (
                tool_name in ("write_file", "edit_file")
                and is_current_source(str(arguments.get("path", "")))
                and fp_before != source_fingerprint()
                and "Синтаксис Python корректен" in result
            ):
                self_updated = True

        if pending_vision_paths:
            for msg in messages:
                if msg.get("role") == "user" and isinstance(msg.get("content"), list):
                    if any(part.get("type") == "image_url" for part in msg["content"] if isinstance(part, dict)):
                        msg["content"] = "[Предыдущий скриншот удалён из контекста — ориентируйся на актуальный.]"

        for img_path in pending_vision_paths:
            data_url = _encode_screenshot_data_url(img_path)
            if data_url:
                messages.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "[Скриншот экрана от take_screenshot. Проанализируй его и продолжай выполнение задачи.]",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": data_url},
                        },
                    ],
                })

        if cancelled_by_user or CANCEL_EVENT.is_set():
            LAST_REPLY = "🛑 Действие остановлено пользователем."
            print(f"PGN > {LAST_REPLY}")
            return None

    if used_gui_action:
        time.sleep(0.5)
        _run_take_screenshot({
            "filename": "pgn_final.png",
            "send_to_user": True,
            "analyze": False,
        })

    LAST_REPLY = f"Достигнут лимит {MAX_AGENT_STEPS} шагов агента."
    print(f"PGN > {LAST_REPLY}")
    return None


def main() -> None:
    ensure_pgn_environment()
    print("PGN (Personal AI Environment) запущен.")
    print("Для выхода: exit")
    print(f"Workspace: {WORKSPACE}")
    print(f"Backups:   {BACKUP_DIR}")
    print(f"Quarantine:{TRASH_DIR}")
    print(f"Model:     {MODEL}\n")

    restored = load_restart_state()
    if restored is None:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        restart_count = 0
    else:
        messages, restart_count = restored
        print("PGN > Сессия восстановлена после самообновления.")
        try:
            run_agent_turn(messages, restart_count)
        except Exception as e:
            print(f"PGN > Ошибка связи с LLM: {e}")

    while True:
        try:
            user_input = input("Ты > ")
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if user_input.strip().lower() == "exit":
            break
        if not user_input.strip():
            continue

        messages.append({"role": "user", "content": user_input})
        CANCEL_EVENT.clear()

        try:
            run_agent_turn(messages, restart_count)
        except Exception as e:
            print(f"PGN > Ошибка связи с LLM: {e}")


if __name__ == "__main__":
    main()
