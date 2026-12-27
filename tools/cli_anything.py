import ast
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

from pgn_config import (
    CLI_ANYTHING_PHASES,
    CLI_ANYTHING_REGISTRY_FILE,
    CLI_ANYTHING_REPO,
    CLI_ANYTHING_STATE_DIR,
    CLI_HUB_DEFAULT,
    HOME_DIR,
    WORKSPACE,
    find_cli_hub,
    is_protected_secret,
    write_json_atomic,
)

CLI_ANYTHING_PHASE_NAMES = {
    "0": "Получение исходников",
    "1": "Анализ кодовой базы",
    "2": "Проектирование CLI",
    "3": "Реализация Harness",
    "4": "План тестирования",
    "5": "Реализация тестов",
    "6": "Документирование тестов и SKILL.md",
    "7": "Упаковка и установка",
}

# Ключевые слова для динамической подгрузки тулов и промпта CLI-Anything
_CLI_ANYTHING_TRIGGERS = (
    "cli-anything",
    "cli_anything",
    "cli-hub",
    "cli_hub",
    "clihub",
    "harness",
    "харнесс",
    "харнес",
    "agent-harness",
)


def should_enable_cli_anything(messages: list[dict]) -> bool:
    """
    Проверяет последние сообщения диалога: если речь идёт про CLI-Anything / CLI-Hub / Harness,
    включает тяжёлые инструменты и подробную инструкцию. В обычных запросах экономит контекст 9B-модели.
    """
    recent = messages[-6:]
    for msg in recent:
        role = msg.get("role")
        if role == "system":
            continue
        # Если в истории уже вызывался один из инструментов CLI-Anything — держим режим активным
        for tc in msg.get("tool_calls") or []:
            fn_name = (tc.get("function") or {}).get("name", "")
            if fn_name in ("cli_hub", "cli_anything_progress", "cli_anything_install", "cli_anything_registry"):
                return True

        content = msg.get("content")
        text = ""
        if isinstance(content, str):
            text = content.lower()
        elif isinstance(content, list):
            text = " ".join(
                str(part.get("text") or "").lower()
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        if any(trigger in text for trigger in _CLI_ANYTHING_TRIGGERS):
            return True
    return False


def get_installed_harnesses_prompt() -> str:
    """
    Читает локальный реестр CLI-Anything и возвращает компактную строку со списком
    уже установленных CLI-инструментов, чтобы модель знала о них в любой сессии.
    """
    if not CLI_ANYTHING_REGISTRY_FILE.exists():
        return ""
    try:
        data = json.loads(CLI_ANYTHING_REGISTRY_FILE.read_text(encoding="utf-8"))
        entries = data.get("tools", {})
        if not isinstance(entries, dict) or not entries:
            return ""
        names = []
        for key, item in entries.items():
            if not isinstance(item, dict):
                continue
            exe = Path(str(item.get("executable") or "")).name or f"cli-anything-{key}"
            names.append(f"{exe} ({key})")
        if not names:
            return ""
        return (
            "[УСТАНОВЛЕННЫЕ ЛОКАЛЬНЫЕ CLI-ANYTHING ИНСТРУМЕНТЫ (доступны напрямую через `bash`)]: "
            + ", ".join(names)
        )
    except Exception:
        return ""


def cli_hub(action: str, name: str | None = None, query: str | None = None) -> str:
    """Работа с каталогом CLI-Hub. Установка вызывается только после authorize_tool."""
    action = str(action).strip().lower()
    if action not in ("list", "search", "info", "install"):
        return "Ошибка: действие CLI-Hub должно быть list, search, info или install."

    hub = find_cli_hub()
    if hub is None:
        return (
            "CLI-Hub не найден. Укажи CLI_HUB_BIN или установи cli-hub. "
            f"Ожидаемый путь по умолчанию: {CLI_HUB_DEFAULT}"
        )

    clean_name = (name or "").strip()
    if action in ("info", "install"):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,80}", clean_name):
            return "Ошибка: укажи корректное имя Harness (латиница, цифры, дефис или подчёркивание)."

    needle = ""
    if action == "list":
        cmd = [str(hub), "list"]
    elif action == "search":
        needle = str(query or "").strip()
        if not needle:
            return "Ошибка: для поиска укажи query."
        if len(needle) > 200:
            return "Ошибка: поисковый запрос слишком длинный."
        cmd = [str(hub), "list"]
    elif action == "info":
        cmd = [str(hub), "info", clean_name]
    else:
        cmd = [str(hub), "install", clean_name]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=240 if action == "install" else 60,
            stdin=subprocess.DEVNULL,
            shell=False,
            env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
        )
    except subprocess.TimeoutExpired:
        return f"Ошибка: CLI-Hub превысил лимит времени для действия {action}."
    except Exception as e:
        return f"Ошибка запуска CLI-Hub: {e}"

    output = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    if action == "search" and proc.returncode == 0:
        terms = [x.lower() for x in re.findall(r"[\w-]+", needle)]
        rows = [line for line in output.splitlines() if all(t in line.lower() for t in terms)]
        output = "\n".join(rows) if rows else f"Совпадений по запросу '{needle}' не найдено.\n\nПолный каталог:\n{output}"
    if len(output) > 18_000:
        output = output[:18_000] + "\n[Вывод CLI-Hub обрезан до 18000 символов]"
    if proc.returncode != 0:
        return f"CLI-Hub завершился с кодом {proc.returncode}:\n{output}"
    return output or f"CLI-Hub: действие {action} выполнено без текстового вывода."


def _cli_anything_progress_path(target: str) -> tuple[Path | None, str | None]:
    raw = Path(str(target)).expanduser()
    if not raw.is_absolute():
        raw = WORKSPACE / raw
    try:
        root = raw.resolve(strict=True)
    except OSError:
        return None, f"Ошибка: каталог исходников не существует: {raw}"
    if not root.is_dir():
        return None, f"Ошибка: путь исходников не является директорией: {root}"
    try:
        root.relative_to(HOME_DIR.resolve())
    except ValueError:
        return None, "Ошибка безопасности: исходники CLI-Anything должны находиться внутри домашней директории."
    if is_protected_secret(root):
        return None, "Ошибка безопасности: путь относится к защищённым данным."
    harness_dir = root / "agent-harness"
    return harness_dir / ".cli-anything-progress.json", None


def cli_anything_progress(
    action: str,
    target: str,
    software: str,
    phase: int | None = None,
    note: str = "",
    mode: str = "build",
) -> str:
    """Хранит и проверяет фазовый прогресс CLI-Anything в исходном дереве."""
    action = str(action).strip().lower()
    mode = str(mode).strip().lower()
    software = str(software).strip().lower().replace(" ", "-").replace("_", "-")
    if action not in ("init", "status", "start", "complete", "fail"):
        return "Ошибка: action должен быть init, status, start, complete или fail."
    if mode != "build":
        return "Ошибка: фазовый трекер 0–7 сейчас предназначен только для полной сборки (mode=build). Для refine/test/validate используй соответствующие инструкции CLI-Anything."
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", software):
        return "Ошибка: некорректное имя software."

    progress_path, error = _cli_anything_progress_path(target)
    if error:
        return error
    assert progress_path is not None

    progress_path.parent.mkdir(parents=True, exist_ok=True)
    if progress_path.exists():
        try:
            data = json.loads(progress_path.read_text(encoding="utf-8"))
        except Exception as e:
            return f"Ошибка чтения файла прогресса {progress_path}: {e}"
    else:
        data = None

    if action == "init":
        if data and not data.get("terminal", False):
            return (
                f"Незавершённая задача уже существует: {progress_path}. "
                "Используй action=status и продолжай с первой незавершённой фазы."
            )
        now = datetime.now().astimezone().isoformat()
        data = {
            "version": 1,
            "software": software,
            "mode": mode,
            "target": str(Path(target).expanduser().resolve()),
            "phases": {str(i): {"status": "pending", "updated_at": None, "note": ""} for i in range(8)},
            "terminal": False,
            "terminal_status": None,
            "created_at": now,
            "updated_at": now,
        }
        data["phases"]["0"] = {"status": "in_progress", "updated_at": now, "note": note[:1000]}
        write_json_atomic(progress_path, data)
        return f"Прогресс CLI-Anything инициализирован. Фаза 0 начата.\nФайл: {progress_path}"

    if data is None:
        return f"Файл прогресса не найден: {progress_path}. Сначала вызови action=init."
    if data.get("software") != software:
        return f"Ошибка: в файле прогресса записано software={data.get('software')}, а передано {software}."
    if data.get("terminal"):
        return f"Задача уже завершена: {data.get('terminal_status')}. Файл: {progress_path}"

    if action == "status":
        phases = data.get("phases", {})
        lines = [f"CLI-Anything: {software} | mode={data.get('mode')} | {progress_path}"]
        for idx in CLI_ANYTHING_PHASES:
            item = phases.get(idx, {})
            lines.append(
                f"{idx}. {CLI_ANYTHING_PHASE_NAMES[idx]}: {item.get('status', 'missing')}"
                + (f" — {item.get('note')}" if item.get("note") else "")
            )
        pending = next((idx for idx in CLI_ANYTHING_PHASES if phases.get(idx, {}).get("status") != "completed"), None)
        lines.append(f"Следующая незавершённая фаза: {pending if pending is not None else 'нет'}")
        return "\n".join(lines)

    if phase is None or str(phase) not in CLI_ANYTHING_PHASES:
        return "Ошибка: phase должен быть целым числом от 0 до 7."
    phase_key = str(phase)
    phases = data.setdefault("phases", {})
    current = phases.get(phase_key, {}).get("status", "pending")
    now = datetime.now().astimezone().isoformat()

    if action == "start":
        if phase > 0 and phases.get(str(phase - 1), {}).get("status") != "completed":
            return f"Нельзя начать фазу {phase}: фаза {phase - 1} ещё не завершена."
        if current == "completed":
            return f"Фаза {phase} уже завершена. Повторный запуск запрещён без ручного изменения файла прогресса."
        if current == "in_progress":
            return f"Фаза {phase} уже отмечена как выполняемая. Продолжай её, не сбрасывая прогресс."
        phases[phase_key] = {"status": "in_progress", "updated_at": now, "note": note[:1000]}
    elif action == "complete":
        if current != "in_progress":
            return f"Нельзя завершить фазу {phase}: её статус сейчас '{current}', ожидался 'in_progress'."
        phases[phase_key] = {"status": "completed", "updated_at": now, "note": note[:1000]}
    elif action == "fail":
        if current != "in_progress":
            return f"Нельзя отметить ошибку фазы {phase}: её статус сейчас '{current}'."
        phases[phase_key] = {"status": "failed", "updated_at": now, "note": note[:1000]}

    data["updated_at"] = now
    if action == "complete" and phase == 7:
        data["terminal"] = True
        data["terminal_status"] = "completed"
    write_json_atomic(progress_path, data)
    return f"Прогресс обновлён: фаза {phase} -> {phases[phase_key]['status']}.\nФайл: {progress_path}"


def cli_anything_install(target: str, software: str) -> str:
    """Устанавливает локальный Harness в venv CLI-Hub; запуск setup.py требует подтверждения."""
    slug = str(software).strip().lower().replace(" ", "-").replace("_", "-")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", slug):
        return "Ошибка: некорректное имя Harness."
    harness = Path(target).expanduser()
    if not harness.is_absolute():
        harness = WORKSPACE / harness
    try:
        harness = harness.resolve(strict=True)
        harness.relative_to(HOME_DIR.resolve())
    except (OSError, ValueError):
        return "Ошибка безопасности: каталог Harness должен существовать внутри домашней директории."
    if is_protected_secret(harness):
        return "Ошибка безопасности: установка из защищённого каталога запрещена."
    package_name = slug.replace("-", "_")
    package = harness / "cli_anything" / package_name
    if not (harness / "setup.py").is_file() or not (package / "__init__.py").is_file() or not (package / f"{package_name}_cli.py").is_file():
        return "Ошибка: структура Harness неполная. Ожидаются setup.py и cli_anything/<software>/<software>_cli.py."
    progress_file = harness / ".cli-anything-progress.json"
    if not progress_file.is_file():
        return "Установка отклонена: отсутствует файл прогресса CLI-Anything."
    try:
        progress = json.loads(progress_file.read_text(encoding="utf-8"))
    except Exception as e:
        return f"Установка отклонена: не удалось прочитать прогресс: {e}"
    if (
        progress.get("software") != slug
        or any(progress.get("phases", {}).get(str(i), {}).get("status") != "completed" for i in range(7))
        or progress.get("phases", {}).get("7", {}).get("status") != "in_progress"
    ):
        return "Установка отклонена: перед установкой должны быть завершены фазы 0–6, а фаза 7 должна быть in_progress."
    hub = find_cli_hub()
    if hub is None:
        return "CLI-Hub venv не найден. Установи CLI-Hub или укажи CLI_HUB_BIN."
    python_bin = hub.parent / "python"
    if not python_bin.is_file():
        return f"Не найден Python целевого venv: {python_bin}. Не буду устанавливать пакет в случайное окружение."
    try:
        proc = subprocess.run(
            [str(python_bin), "-m", "pip", "install", "-e", str(harness)],
            capture_output=True,
            text=True,
            timeout=300,
            stdin=subprocess.DEVNULL,
            shell=False,
            env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
        )
    except subprocess.TimeoutExpired:
        return "Ошибка: установка Harness превысила лимит 300 секунд."
    except Exception as e:
        return f"Ошибка запуска pip в CLI-Hub venv: {e}"
    output = "\n".join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x)
    if len(output) > 12000:
        output = output[-12000:]
    if proc.returncode != 0:
        return f"Установка Harness завершилась с кодом {proc.returncode}:\n{output}"
    executable = hub.parent / f"cli-anything-{slug}"
    return f"Harness установлен в {hub.parent}.\nCLI: {executable}\n{output}"


def cli_anything_registry(action: str, software: str | None = None, target: str | None = None) -> str:
    """Локальный реестр проверенных Harness, независимый от публичного CLI-Hub."""
    action = str(action).strip().lower()
    if action not in ("list", "register", "unregister"):
        return "Ошибка: action должен быть list, register или unregister."
    CLI_ANYTHING_STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        registry = (
            json.loads(CLI_ANYTHING_REGISTRY_FILE.read_text(encoding="utf-8"))
            if CLI_ANYTHING_REGISTRY_FILE.exists()
            else {"version": 1, "tools": {}}
        )
    except Exception as e:
        return f"Ошибка чтения локального реестра: {e}"
    entries = registry.setdefault("tools", {})

    if action == "list":
        if not entries:
            return "Локальный реестр CLI-Anything пуст."
        return json.dumps({"tools": list(entries.values()), "total": len(entries)}, ensure_ascii=False, indent=2)

    key = str(software or "").strip().lower().replace(" ", "-").replace("_", "-")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", key):
        return "Ошибка: укажи корректное имя software."

    if action == "unregister":
        if key not in entries:
            return f"Harness '{key}' отсутствует в локальном реестре."
        del entries[key]
        write_json_atomic(CLI_ANYTHING_REGISTRY_FILE, registry)
        return f"Harness '{key}' удалён из локального реестра. Файлы и пакет не удалялись."

    if not target:
        return "Ошибка: для register укажи путь к agent-harness."
    harness = Path(target).expanduser()
    if not harness.is_absolute():
        harness = WORKSPACE / harness
    try:
        harness = harness.resolve(strict=True)
        harness.relative_to(HOME_DIR.resolve())
    except (OSError, ValueError):
        return "Ошибка безопасности: путь Harness должен существовать внутри домашней директории."
    if is_protected_secret(harness):
        return "Ошибка безопасности: регистрация из защищённого каталога запрещена."
    package_name = key.replace("-", "_")
    package = harness / "cli_anything" / package_name
    required = [
        harness / "setup.py",
        package / "__init__.py",
        package / f"{package_name}_cli.py",
        package / "README.md",
        package / "tests" / "TEST.md",
    ]
    missing = [str(x) for x in required if not x.is_file()]
    if missing:
        return "Регистрация отклонена: отсутствуют обязательные файлы:\n" + "\n".join(missing)

    progress_file = harness / ".cli-anything-progress.json"
    if not progress_file.is_file():
        return "Регистрация отклонена: отсутствует .cli-anything-progress.json. Сначала заверши фазы CLI-Anything 0–7."
    try:
        progress = json.loads(progress_file.read_text(encoding="utf-8"))
    except Exception as e:
        return f"Регистрация отклонена: не удалось прочитать прогресс: {e}"
    if progress.get("software") != key or progress.get("terminal_status") != "completed" or not progress.get("terminal"):
        return "Регистрация отклонена: генерация не отмечена как полностью завершённая."
    if any(progress.get("phases", {}).get(str(i), {}).get("status") != "completed" for i in range(8)):
        return "Регистрация отклонена: не все фазы 0–7 имеют статус completed."
    test_report = (package / "tests" / "TEST.md").read_text(encoding="utf-8", errors="replace")
    if "## Test Results" not in test_report or not re.search(r"\b\d+\s+passed\b", test_report):
        return "Регистрация отклонена: TEST.md не содержит подтверждённого pytest-результата с количеством passed."
    hub = find_cli_hub()
    installed_cli = (hub.parent / f"cli-anything-{key}") if hub is not None else None
    if installed_cli is None or not installed_cli.is_file():
        return f"Регистрация отклонена: установленная команда cli-anything-{key} не найдена в venv CLI-Hub."

    entry = {
        "name": key,
        "version": "unknown",
        "status": "generated",
        "harness_path": str(harness),
        "cli_path": str(package / f"{package_name}_cli.py"),
        "executable": str(installed_cli),
        "registered_at": datetime.now().astimezone().isoformat(),
    }
    # Версию извлекаем безопасно из AST, не исполняя setup.py.
    try:
        tree = ast.parse((harness / "setup.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "version" and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    entry["version"] = node.value.value
                    break
    except Exception:
        pass
    entries[key] = entry
    write_json_atomic(CLI_ANYTHING_REGISTRY_FILE, registry)
    return f"Harness '{key}' зарегистрирован локально.\n{json.dumps(entry, ensure_ascii=False, indent=2)}"


# =========================
# Промпт, схемы и диспетчер CLI-Anything
# =========================

CLI_ANYTHING_PROMPT = f"""РЕЖИМ CLI-ANYTHING И CLI-HUB (АКТИВЕН):
- Для поиска готовых интеграций используй `cli_hub(action="list")` или `cli_hub(action="search", query=...)`; для проверки конкретной интеграции — `cli_hub(action="info", name=...)`.
- Установка стороннего Harness выполняется только через `cli_hub(action="install", name=...)`. Этот вызов требует подтверждения пользователя. Не обходи отказ установкой через pip, git или bash.
- Для создания новой интеграции используй методологию из `{CLI_ANYTHING_REPO}/cli-anything-plugin/HARNESS.md` и командных инструкций в `{CLI_ANYTHING_REPO}/cli-anything-plugin/commands/`. Если репозиторий отсутствует, найди его или попроси пользователя указать путь; не выдумывай содержимое инструкций.
- Генератор CLI-Anything — это пошаговая методология для тебя, а не отдельная команда, которая сама пишет Harness. Реализацию выполняй существующими инструментами `bash`, `read_file`, `write_file`, `edit_file`.
- До начала генерации вызови `cli_anything_progress(action="init", ...)`. При восстановлении используй `action="status"`; не начинай уже завершённые фазы и не пропускай незавершённые. Фазы build: 0 получение исходников, 1 анализ, 2 проектирование, 3 реализация, 4 план тестов, 5 тесты, 6 результаты тестов и SKILL.md, 7 упаковка/установка.
- На каждой фазе сначала отметь `start`, после фактического завершения — `complete`; при блокирующей ошибке — `fail` с причиной. Не отмечай фазу завершённой, если её критерии реально не выполнены.
- Перед генерацией прочитай HARNESS.md и инструкции соответствующей команды. Создавай Harness в `agent-harness/cli_anything/<software>/`, используй реальный backend приложения, Click CLI, REPL, `--json`, TEST.md, unit/E2E/subprocess tests и SKILL.md. Не заменяй функциональность настоящего приложения игрушечной реализацией.
- Сначала представь пользователю результаты анализа и архитектурный план, затем реализуй согласованный объём. Если пользователь уже прямо поручил создание интеграции, не спрашивай повторное разрешение на каждый обычный этап.
- Не устанавливай системные зависимости приложения автоматически. Сначала проверь наличие; для системной установки используй `privileged_system` с подтверждением.
- Для установки созданного Harness используй `cli_anything_install(target=..., software=...)`. Он ставит пакет в отдельный venv CLI-Hub и требует подтверждения, поскольку выполняет setup.py. Не запускай `pip install` через обычный bash.
- Регистрируй созданный Harness через `cli_anything_registry(action="register", ...)` только после успешного завершения всех фаз 0–7, наличия обязательных файлов и подтверждённых тестов.
- Для локального реестра используй `cli_anything_registry(action="list")`. `unregister` удаляет только запись, не файлы и не пакет."""

CLI_ANYTHING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "cli_hub",
            "description": (
                "Поиск и управление готовыми CLI-Anything Harness через CLI-Hub. "
                "list показывает каталог, search фильтрует каталог, info показывает сведения о Harness, "
                "install устанавливает выбранный Harness и требует отдельного подтверждения пользователя."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "search", "info", "install"]},
                    "name": {"type": "string", "description": "Имя Harness для info/install, например obs-studio."},
                    "query": {"type": "string", "description": "Текст для фильтрации каталога при action=search."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cli_anything_progress",
            "description": (
                "Сохранение прогресса генерации CLI-Anything в agent-harness/.cli-anything-progress.json. "
                "Используй init один раз, status для восстановления, start/complete/fail для фаз 0–7. "
                "Фазы нельзя пропускать; предыдущая должна быть completed."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["init", "status", "start", "complete", "fail"]},
                    "target": {"type": "string", "description": "Абсолютный путь к локальным исходникам приложения."},
                    "software": {"type": "string", "description": "Имя приложения в нижнем регистре, например gimp."},
                    "phase": {"type": "integer", "minimum": 0, "maximum": 7},
                    "note": {"type": "string", "description": "Краткий результат или причина ошибки фазы."},
                    "mode": {"type": "string", "enum": ["build"]},
                },
                "required": ["action", "target", "software"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cli_anything_install",
            "description": (
                "Установить созданный локальный CLI-Anything Harness в отдельное Python-окружение CLI-Hub. "
                "Выполняет pip install -e и требует подтверждения пользователя, так как исполняет setup.py."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Путь к каталогу agent-harness."},
                    "software": {"type": "string", "description": "Имя Harness, например obs-studio."},
                },
                "required": ["target", "software"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cli_anything_registry",
            "description": (
                "Локальный реестр Harness, созданных PGN. list показывает зарегистрированные интеграции; "
                "register добавляет только Harness с завершёнными фазами 0–7 и обязательными файлами; "
                "unregister удаляет только запись, не удаляя файлы или пакет."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "register", "unregister"]},
                    "software": {"type": "string", "description": "Имя Harness."},
                    "target": {"type": "string", "description": "Путь к каталогу agent-harness для регистрации."},
                },
                "required": ["action"],
            },
        },
    },
]

CLI_ANYTHING_DISPATCH: dict[str, Callable[[dict], str]] = {
    "cli_hub": lambda a: cli_hub(a["action"], a.get("name"), a.get("query")),
    "cli_anything_progress": lambda a: cli_anything_progress(
        a["action"], a["target"], a["software"], a.get("phase"), a.get("note", ""), a.get("mode", "build")
    ),
    "cli_anything_install": lambda a: cli_anything_install(a["target"], a["software"]),
    "cli_anything_registry": lambda a: cli_anything_registry(a["action"], a.get("software"), a.get("target")),
}