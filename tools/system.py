import ipaddress
import json
import os
import py_compile
import re
import shutil
import signal
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from pgn_config import (
    BACKUP_DIR,
    HOME_DIR,
    PGN_ROOT,
    SANDBOX_BIN_DIR,
    WORKSPACE,
    backup_file_before_modify,
    ensure_pgn_environment,
    find_cli_hub,
    is_protected_secret,
    resolve_user_path,
)
# Единая точка определения пути к БД памяти: pgn_memory.py удалён как мёртвый код,
# константа живёт здесь, чтобы не плодить дубли и не ломать bwrap ro-bind ниже.
MEMORY_DB_PATH = Path(
    os.environ.get("PGN_MEMORY_DB", str(HOME_DIR / ".local/share/pgn/memory.db"))
).expanduser()

# =========================
# 1. Изолированный Execution Engine (bwrap + bash)
# =========================


def build_bwrap_command(command: str, cwd: Path) -> list[str]:
    """Собирает команду bwrap с ro-корнем, скрытием секретов и защитой критичных путей."""
    ensure_pgn_environment()

    bwrap_cmd: list[str] = [
        "bwrap",
        "--die-with-parent",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--bind", "/tmp", "/tmp",
    ]

    # Пробрасываем XDG_RUNTIME_DIR (Wayland, Hyprland IPC, PipeWire, D-Bus)
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime and Path(xdg_runtime).exists():
        bwrap_cmd.extend(["--bind", xdg_runtime, xdg_runtime])

    # Домашняя директория доступна на запись
    bwrap_cmd.extend(["--bind", str(HOME_DIR), str(HOME_DIR)])

    # Защищаем исходники PGN, конфиг Hyprland, бэкапы и БД памяти от прямой записи из bash
    for ro_path in (
        PGN_ROOT,
        HOME_DIR / ".config/hypr/hyprland.lua",
        BACKUP_DIR,
        MEMORY_DB_PATH,
    ):
        if ro_path.exists():
            bwrap_cmd.extend(["--ro-bind", str(ro_path), str(ro_path)])

    # Скрываем критические секреты пустыми tmpfs или /dev/null
    for secret_dir in (
        HOME_DIR / ".ssh",
        HOME_DIR / ".gnupg",
        HOME_DIR / ".local/share/keyrings",
        HOME_DIR / ".aws",
        HOME_DIR / ".config/gh",
    ):
        if secret_dir.exists() and secret_dir.is_dir():
            bwrap_cmd.extend(["--tmpfs", str(secret_dir)])

    for env_file in (PGN_ROOT / ".env", HOME_DIR / ".env"):
        if env_file.exists() and env_file.is_file():
            bwrap_cmd.extend(["--ro-bind", "/dev/null", str(env_file)])

    # Ставим SANDBOX_BIN_DIR первым в PATH, чтобы rm перехватывался карантином
    current_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    hub_bin = find_cli_hub()
    path_parts = [str(SANDBOX_BIN_DIR)]
    if hub_bin is not None:
        path_parts.append(str(hub_bin.parent))
    path_parts.extend(current_path.split(os.pathsep))
    sandbox_path = os.pathsep.join(dict.fromkeys(path_parts))

    bwrap_cmd.extend([
        "--setenv", "PATH", sandbox_path,
        "--chdir", str(cwd),
        "/bin/bash", "-c", command,
    ])
    return bwrap_cmd


def execute_bash(command: str, cwd: str | None = None, timeout: int = 30) -> str:
    """Выполняет bash-команду в песочнице Bubblewrap (или обычном bash, если bwrap недоступен)."""
    work_dir = Path(cwd).expanduser().resolve() if cwd else WORKSPACE.resolve()
    if not work_dir.exists() or not work_dir.is_dir():
        work_dir = HOME_DIR

    timeout = max(1, min(300, int(timeout)))

    use_bwrap = shutil.which("bwrap") is not None
    if use_bwrap:
        cmd_to_run = build_bwrap_command(command, work_dir)
    else:
        ensure_pgn_environment()
        cmd_to_run = ["/bin/bash", "-c", command]

    env = dict(os.environ)
    env_path = env.get("PATH", "/usr/bin:/bin").split(os.pathsep)
    hub_bin = find_cli_hub()
    if hub_bin is not None:
        env_path.insert(0, str(hub_bin.parent))
    env_path.insert(0, str(SANDBOX_BIN_DIR))
    env["PATH"] = os.pathsep.join(dict.fromkeys(env_path))

    process = None
    try:
        process = subprocess.Popen(
            cmd_to_run,
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,  # отдельная process group: при таймауте убьём всю группу
        )

        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Убиваем всю группу процессов, а не только bash: команды любят порождать
            # детей (sleep, фоны, пайпы), которые пережили бы proc.kill().
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    process.kill()
                except Exception:
                    pass
            try:
                stdout, stderr = process.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
            output = [
                f"Код завершения: 124 (cwd: {work_dir})",
                f"Ошибка: команда превысила лимит времени ({timeout} сек) — группе процессов отправлен SIGKILL.",
            ]
            if stderr:
                output.append(f"STDERR (частично):\n{str(stderr)[:2000]}")
            return "\n".join(output)

        output = [f"Код завершения: {process.returncode} (cwd: {work_dir})"]

        if stdout:
            out = stdout[:15_000]
            if len(stdout) > 15_000:
                out += "\n[STDOUT обрезан: превышен лимит 15000 символов]"
            output.append(f"STDOUT:\n{out}")

        if stderr:
            err = stderr[:15_000]
            if len(stderr) > 15_000:
                err += "\n[STDERR обрезан: превышен лимит 15000 символов]"
            output.append(f"STDERR:\n{err}")

        return "\n".join(output)

    except Exception as e:
        return f"Ошибка выполнения команды: {e}"


def execute_shell(command: str) -> str:
    return execute_bash(command)


# =========================
# 2. Интернет-поиск и извлечение страниц (Tavily)
# =========================


def _tavily_request(endpoint: str, payload: dict, timeout: int = 35) -> dict:
    """Выполняет запрос к Tavily API. Ключ берётся только из окружения процесса PGN."""
    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        return {"error": "Не задан TAVILY_API_KEY. Добавь ключ Tavily в переменные окружения сервиса PGN."}

    request = urllib.request.Request(
        f"https://api.tavily.com/{endpoint}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:2000]
        return {"error": f"Tavily API вернул HTTP {e.code}: {detail}"}
    except Exception as e:
        return {"error": f"Ошибка запроса к Tavily: {e}"}


def web_search(
    query: str,
    topic: str = "general",
    time_range: str | None = None,
    max_results: int = 5,
) -> str:
    """Ищет информацию в интернете через Tavily для получения сведений и проверки достоверности фактов. Возвращает краткую сводку и источники с URL."""
    query = str(query).strip()
    if not query:
        return "Ошибка: поисковый запрос пуст."
    if len(query) > 500:
        return "Ошибка: поисковый запрос слишком длинный (максимум 500 символов)."
    if topic not in ("general", "news", "finance"):
        topic = "general"
    if time_range not in (None, "day", "week", "month", "year"):
        time_range = None
    try:
        max_results = max(1, min(10, int(max_results)))
    except (TypeError, ValueError):
        max_results = 5

    payload = {
        "query": query,
        "search_depth": "basic",
        "topic": topic,
        "max_results": max_results,
        "include_answer": True,
        "include_raw_content": False,
    }
    if time_range:
        payload["time_range"] = time_range

    data = _tavily_request("search", payload)
    if data.get("error"):
        return data["error"]

    output = []
    if data.get("answer"):
        output.append(f"Краткий ответ Tavily:\n{data['answer']}")
    for index, item in enumerate(data.get("results", []), 1):
        output.append(
            f"[{index}] {item.get('title', 'Без названия')}\n"
            f"URL: {item.get('url', '')}\n"
            f"Дата публикации: {item.get('published_date') or 'не указана'}\n"
            f"Фрагмент: {item.get('content', '')}"
        )
    if not output:
        return "Tavily не вернул результатов."
    result = "\n\n".join(output)
    if len(result) > 8_000:
        result = result[:8_000] + "\n[Результат обрезан]"
    return result + "\n\nИнструкция: в конце ответа приложи URL использованных источников из выдачи выше."

def web_fetch(url: str) -> str:
    """Извлекает текстовое содержимое веб-страницы по её URL через Tavily Extract."""
    url = str(url).strip()
    if len(url) > 2048:
        return "Ошибка: URL слишком длинный."
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "Ошибка: укажи полный публичный URL, начинающийся с http:// или https://."

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "Ошибка: локальные и внутренние адреса запрещены."
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return "Ошибка: локальные и непубличные IP-адреса запрещены."
    except ValueError:
        pass

    data = _tavily_request("extract", {"urls": [url], "format": "markdown", "extract_depth": "basic"}, timeout=45)
    if data.get("error"):
        return data["error"]
    results = data.get("results", [])
    if not results:
        failures = data.get("failed_results", [])
        first = failures[0] if failures else None
        if isinstance(first, dict):
            detail = first.get("error", "страница не извлечена")
        elif first:
            detail = str(first)
        else:
            detail = "страница не извлечена"
        return f"Tavily не смог прочитать страницу: {detail}"
    item = results[0]
    content = item.get("raw_content") or item.get("content") or ""
    if not content:
        return "Tavily открыл страницу, но не вернул текстовое содержимое."
    return f"Источник: {item.get('url', url)}\n\n{content[:12_000]}" + ("\n[Содержимое обрезано]" if len(content) > 12_000 else "")


# =========================
# 3. Работа с файлами (с автобэкапом и проверкой синтаксиса)
# =========================


def read_file(path: str, start_line: int = 1, end_line: int = 500) -> str:
    target = resolve_user_path(path)
    if is_protected_secret(target):
        return f"Ошибка безопасности: доступ к секретному файлу запрещён: {target}"

    if not target.exists():
        return f"Ошибка: файл не существует: {target}"
    if not target.is_file():
        return f"Ошибка: путь не является файлом: {target}"

    try:
        content = target.read_text(encoding="utf-8")
        lines = content.splitlines()
        total = len(lines)
        s = max(1, int(start_line))
        e = min(total, max(s, int(end_line)))
        selected = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1))
        if len(selected) > 25_000:
            selected = selected[:25_000] + "\n[Вывод обрезан до 25000 символов]"
        header = f"Файл: {target} (строки {s}..{e} из {total})\n"
        return header + selected
    except UnicodeDecodeError:
        return "Ошибка: файл не является текстовым UTF-8."
    except OSError as e:
        return f"Ошибка чтения файла: {e}"


def validate_python_file_if_needed(target: Path) -> str | None:
    if target.suffix != ".py":
        return None
    try:
        py_compile.compile(str(target), doraise=True)
        return "Синтаксис Python корректен."
    except py_compile.PyCompileError as e:
        return f"ВНИМАНИЕ — Ошибка синтаксиса Python: {e}"


def write_file(path: str, content: str) -> str:
    target = resolve_user_path(path)
    if is_protected_secret(target):
        return f"Ошибка безопасности: запрещено перезаписывать защищённый путь: {target}"

    if target.exists() and target.is_dir():
        return f"Ошибка: указанный путь является директорией: {target}"

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_path = backup_file_before_modify(target)
        target.write_text(content, encoding="utf-8")
        msg = f"Файл записан: {target}"
        if backup_path:
            msg += f" (резервная копия: {backup_path.name})"
        syntax_note = validate_python_file_if_needed(target)
        if syntax_note:
            msg += f"\n{syntax_note}"
        return msg
    except OSError as e:
        return f"Ошибка записи файла: {e}"


def edit_file(path: str, old_text: str, new_text: str) -> str:
    target = resolve_user_path(path)
    if is_protected_secret(target):
        return f"Ошибка безопасности: запрещено изменять защищённый путь: {target}"

    if not target.exists() or not target.is_file():
        return f"Ошибка: файл не найден: {target}"

    try:
        content = target.read_text(encoding="utf-8")
    except Exception as e:
        return f"Ошибка чтения файла: {e}"

    count = content.count(old_text)
    if count == 0:
        return "Ошибка: исходный фрагмент old_text не найден в файле."
    if count > 1:
        return f"Ошибка: фрагмент old_text найден {count} раз. Укажи более точный контекст."

    try:
        backup_path = backup_file_before_modify(target)
        target.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
        msg = f"Файл успешно изменён: {target}"
        if backup_path:
            msg += f" (бэкап: {backup_path.name})"
        syntax_note = validate_python_file_if_needed(target)
        if syntax_note:
            msg += f"\n{syntax_note}"
        return msg
    except OSError as e:
        return f"Ошибка сохранения изменений: {e}"


# =========================
# 4. Привилегированные операции (ВНЕ песочницы)
# =========================

ALLOWED_SYSTEMCTL_ACTIONS = {"start", "stop", "restart", "reload", "enable", "disable", "status"}


def privileged_system(action: str, target: str) -> str:
    """
    Выполняет привилегированные операции (установка/удаление пакетов, управление сервисами)
    вне песочницы bwrap ТОЛЬКО после подтверждения пользователем через CONFIRM_CALLBACK.
    """
    clean_target = target.strip()
    if not clean_target or not re.fullmatch(r"[a-zA-Z0-9@._+-]+(\s+[a-zA-Z0-9@._+-]+)*", clean_target):
        return f"Ошибка: недопустимое имя пакета или сервиса: '{target}'"

    targets = clean_target.split()

    if action == "install_pkg":
        cmd = ["yay", "-S", "--noconfirm", "--needed", "--sudoflags=-n", *targets]
        timeout = 180
    elif action == "remove_pkg":
        cmd = ["yay", "-Rns", "--noconfirm", "--sudoflags=-n", *targets]
        timeout = 90
    elif action.startswith("systemctl_"):
        sub = action.replace("systemctl_", "")
        if sub not in ALLOWED_SYSTEMCTL_ACTIONS:
            return f"Ошибка: неподдерживаемое действие systemctl: {sub}"
        cmd = ["sudo", "-n", "/usr/bin/systemctl", sub, *targets]
        timeout = 30
    else:
        return f"Ошибка: неизвестное привилегированное действие: {action}"

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return f"Ошибка: операция {action} превысила таймаут {timeout} сек."
    except Exception as e:
        return f"Ошибка запуска привилегированной операции: {e}"

    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if "password is required" in combined.lower():
        return (
            "Ошибка: системе требуется правило NOPASSWD в /etc/sudoers.d/ для неинтерактивного выполнения "
            "(пароли через агента не передаются по соображениям безопасности)."
        )
    if proc.returncode != 0:
        return f"Ошибка ({action}, код {proc.returncode}):\n{combined[:4000]}"
    return f"Успешно выполнено ({action} -> {clean_target}):\n{combined[-2500:]}"


# =========================
# Схемы и диспетчер системных инструментов
# =========================

SYSTEM_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Поиск информации в интернете через Tavily. Используй для свежих новостей, актуальных сведений, "
                "сравнения источников и вопросов, требующих веб-поиска. Всегда указывай URL найденных источников. "
                "Для новостей используй topic='news' и при необходимости time_range='day' или 'week'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Поисковый запрос."},
                    "topic": {"type": "string", "enum": ["general", "news", "finance"]},
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Прочитать содержимое публичной веб-страницы по URL через Tavily Extract. Используй после web_search, если нужен полный текст источника.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Полный публичный URL страницы."},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Универсальный неинтерактивный терминал Linux (в изолированной среде bwrap без root-доступа). "
                "Используй его для всех базовых операций ОС: навигации и поиска файлов (ls, find, rg), "
                "работы с git, запуска тестов (pytest) и скриптов, проверки и завершения процессов (ps, pgrep, kill), "
                "управления звуком PipeWire (wpctl), буфером обмена (wl-copy, wl-paste), поиска пакетов (yay -Ss), "
                "системной информации. Удаление через rm внутри терминала безопасно перемещает файлы в карантин."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Bash-команда для выполнения."},
                    "cwd": {"type": "string", "description": "Рабочая директория (по умолчанию ~/PGNWorkspace)."},
                    "timeout": {"type": "integer", "description": "Лимит времени в секундах (по умолчанию 30, максимум 300)."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Прочитать содержимое текстового файла с нумерацией строк.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу (абсолютный, с ~ или относительно ~/PGNWorkspace)."},
                    "start_line": {"type": "integer", "description": "Начальная строка (по умолчанию 1)."},
                    "end_line": {"type": "integer", "description": "Конечная строка (по умолчанию 500)."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Создать новый файл или полностью перезаписать существующий. "
                "Если файл уже существует, автоматически создаётся его резервная копия в ~/.local/share/pgn/backups/."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу (по умолчанию относительно ~/PGNWorkspace)."},
                    "content": {"type": "string", "description": "Полное текстовое содержимое файла."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Точечно изменить существующий файл, заменив ровно одно вхождение old_text на new_text. "
                "Автоматически сохраняет резервную копию перед записью и проверяет синтаксис Python-файлов."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу."},
                    "old_text": {"type": "string", "description": "Точный исходный фрагмент текста для замены."},
                    "new_text": {"type": "string", "description": "Новый фрагмент текста."},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "privileged_system",
            "description": (
                "Выполнение привилегированных системных операций ВНЕ песочницы (установка и удаление пакетов Arch/AUR, "
                "управление системными службами systemd). Всегда запрашивает подтверждение у пользователя."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "install_pkg", "remove_pkg",
                            "systemctl_start", "systemctl_stop", "systemctl_restart",
                            "systemctl_enable", "systemctl_disable", "systemctl_status",
                        ],
                    },
                    "target": {
                        "type": "string",
                        "description": "Имя пакета (или нескольких через пробел) либо имя systemd-сервиса.",
                    },
                },
                "required": ["action", "target"],
            },
        },
    },
]

SYSTEM_DISPATCH: dict[str, Callable[[dict], str]] = {
    "web_search": lambda a: web_search(a["query"], a.get("topic", "general"), a.get("time_range"), a.get("max_results", 5)),
    "web_fetch": lambda a: web_fetch(a["url"]),
    "bash": lambda a: execute_bash(a["command"], a.get("cwd"), a.get("timeout", 30)),
    "read_file": lambda a: read_file(a["path"], a.get("start_line", 1), a.get("end_line", 500)),
    "write_file": lambda a: write_file(a["path"], a["content"]),
    "edit_file": lambda a: edit_file(a["path"], a["old_text"], a["new_text"]),
    "privileged_system": lambda a: privileged_system(a["action"], a["target"]),
}
