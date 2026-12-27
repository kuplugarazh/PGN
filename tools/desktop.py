import configparser
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable

from pgn_config import APP_ALIASES, HOME_DIR

LAST_SCREENSHOT_PATH: str | None = None


# =========================
# 1. Hyprland & Desktop Control
# =========================


class HyprlandBackend:
    """Адаптер для управления Hyprland (JSON IPC и Lua-диспатч hyprctl)."""

    def _require_session(self) -> str | None:
        if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            return "Ошибка: PGN не запущен внутри активной Hyprland-сессии."
        return None

    def _query(self, subject: str) -> tuple[object | None, str | None]:
        err = self._require_session()
        if err:
            return None, err
        try:
            proc = subprocess.run(
                ["hyprctl", "-j", subject],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception as e:
            return None, f"Ошибка запуска hyprctl: {e}"
        if proc.returncode != 0:
            return None, f"Ошибка hyprctl {subject}: {proc.stderr.strip() or proc.stdout.strip()}"
        try:
            return json.loads(proc.stdout), None
        except json.JSONDecodeError as e:
            return None, f"Некорректный JSON от hyprctl: {e}"

    def _dispatch(self, expr: str) -> tuple[bool, str]:
        err = self._require_session()
        if err:
            return False, err
        try:
            proc = subprocess.run(
                ["hyprctl", "dispatch", expr],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception as e:
            return False, f"Ошибка hyprctl dispatch: {e}"
        if proc.returncode != 0:
            return False, f"Ошибка Hyprland ({expr}): {proc.stderr.strip() or proc.stdout.strip()}"
        return True, proc.stdout.strip()

    def get_clients(self) -> str:
        payload, error = self._query("clients")
        if error:
            return error
        if not isinstance(payload, list):
            return "Ошибка: hyprctl clients вернул не список."
        simplified = [
            {
                "address": c.get("address"),
                "class": c.get("class"),
                "title": c.get("title"),
                "workspace": c.get("workspace"),
                "pid": c.get("pid"),
                "focused": c.get("focused"),
            }
            for c in payload
            if isinstance(c, dict)
        ]
        return json.dumps(simplified, ensure_ascii=False)

    def get_workspaces(self) -> str:
        payload, error = self._query("workspaces")
        if error:
            return error
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def validate_workspace(workspace: object) -> tuple[str | None, str | None]:
        if isinstance(workspace, int) and not isinstance(workspace, bool) and workspace > 0:
            return str(workspace), None
        if isinstance(workspace, str):
            val = workspace.strip()
            if val.isdecimal() and int(val) > 0:
                return val, None
            if re.fullmatch(r"[A-Za-z0-9_.:-]+", val):
                return val, None
        return None, "Ошибка: некорректный идентификатор рабочего стола."

    def switch_workspace(self, workspace: object) -> str:
        target, err = self.validate_workspace(workspace)
        if err:
            return err
        ok, detail = self._dispatch(f'hl.dsp.focus({{ workspace = "{target}" }})')
        return f"Переключено на рабочий стол {target}." if ok else detail

    def exec_command(self, command: str, workspace: int | str | None = None) -> str:
        err = self._require_session()
        if err:
            return err
        if workspace is not None:
            ws_target, ws_err = self.validate_workspace(workspace)
            if not ws_err:
                self._dispatch(f'hl.dsp.focus({{ workspace = "{ws_target}" }})')
        lua_cmd = json.dumps(command, ensure_ascii=False)
        ok, detail = self._dispatch(f"hl.dsp.exec_cmd({lua_cmd})")
        if not ok:
            return f"Ошибка запуска в Hyprland: {detail}"
        return f"Запущено в Hyprland (workspace={workspace}): {command}"

    def find_client(self, target: str | None) -> tuple[dict | None, str | None]:
        payload, error = self._query("clients")
        if error:
            return None, error
        if not isinstance(payload, list) or not payload:
            return None, "Ошибка: нет открытых окон в Hyprland."
        if not target:
            for c in payload:
                if isinstance(c, dict) and c.get("focused"):
                    return c, None
            return payload[0], None

        q = target.strip().lower()
        search_terms = [q] + APP_ALIASES.get(q, [])
        for term in search_terms:
            for c in payload:
                if not isinstance(c, dict):
                    continue
                cls = str(c.get("class") or "").lower()
                title = str(c.get("title") or "").lower()
                if term == cls or term in cls or term in title:
                    return c, None
        return None, f"Ошибка: окно '{target}' не найдено."

    def control_window(
        self,
        action: str,
        target: str | None = None,
        workspace: int | str | None = None,
    ) -> str:
        client_obj, error = self.find_client(target)
        if error:
            return error

        cls_name = client_obj.get("class") or "unknown"
        title_name = client_obj.get("title") or ""
        addr = client_obj.get("address")
        ws_info = client_obj.get("workspace")
        current_ws = ws_info.get("name") or ws_info.get("id") if isinstance(ws_info, dict) else ws_info

        if target and not client_obj.get("focused"):
            if addr:
                self._dispatch(f"focuswindow address:{addr}")
                time.sleep(0.05)
            elif current_ws:
                self._dispatch(f'hl.dsp.focus({{ workspace = "{current_ws}" }})')
                time.sleep(0.1)

        if action == "focus":
            return f"Фокус переключён на окно {cls_name} ('{title_name}', стол {current_ws})."
        if action == "close":
            ok, detail = self._dispatch("hl.dsp.window.close()")
            return f"Окно {cls_name} ('{title_name}') закрыто." if ok else detail
        if action == "fullscreen":
            ok, detail = self._dispatch("hl.dsp.window.fullscreen()")
            return f"Переключён полноэкранный режим для {cls_name}." if ok else detail
        if action == "minimize":
            ok, detail = self._dispatch('hl.dsp.window.move({ workspace = "special:minimized" })')
            return f"Окно {cls_name} свёрнуто в special:minimized." if ok else detail
        if action == "move":
            if workspace is None:
                return "Ошибка: для перемещения окна укажи параметр workspace."
            valid_ws, ws_err = self.validate_workspace(workspace)
            if ws_err:
                return ws_err
            ws_arg = valid_ws if valid_ws.isdecimal() else f'"{valid_ws}"'
            ok, detail = self._dispatch(f"hl.dsp.window.move({{ workspace = {ws_arg} }})")
            return f"Окно {cls_name} перемещено на рабочий стол {valid_ws}." if ok else detail

        return f"Ошибка: неизвестное действие окна: {action}"


hyprland_backend = HyprlandBackend()


def app_launcher(app_name: str, workspace: int | str | None = None) -> str:
    """Умный запуск приложения по .desktop файлам и русским алиасам."""
    query = app_name.strip().lower()
    if not query:
        return "Ошибка: название приложения не может быть пустым."

    if query in ("яндекс музыка", "yandex music", "yandex-music", "yandexmusic"):
        ws_int = int(workspace) if isinstance(workspace, str) and workspace.isdecimal() else workspace
        return yandex_music_control(action="open_only", workspace=ws_int if isinstance(ws_int, int) else None)

    search_terms = [query] + APP_ALIASES.get(query, [])
    desktop_dirs = [
        HOME_DIR / ".local/share/applications",
        Path("/usr/share/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
        HOME_DIR / ".local/share/flatpak/exports/share/applications",
    ]

    candidates: list[tuple[int, str, str]] = []
    for d_dir in desktop_dirs:
        if not d_dir.exists():
            continue
        for desktop_file in d_dir.glob("*.desktop"):
            try:
                cp = configparser.ConfigParser(interpolation=None, strict=False)
                cp.read(desktop_file, encoding="utf-8")
                if "Desktop Entry" not in cp:
                    continue
                entry = cp["Desktop Entry"]
                if entry.get("NoDisplay", "").lower() == "true":
                    continue
                raw_exec = entry.get("Exec", "").strip()
                if not raw_exec:
                    continue

                name_en = entry.get("Name", "").strip()
                name_ru = entry.get("Name[ru]", "").strip()
                generic = entry.get("GenericName", "").strip()
                generic_ru = entry.get("GenericName[ru]", "").strip()
                keywords = entry.get("Keywords", "").strip()
                stem = desktop_file.stem.lower()

                primary = [name_en.lower(), name_ru.lower(), stem]
                secondary = [generic.lower(), generic_ru.lower(), keywords.lower(), raw_exec.lower()]

                best_score = 0
                for term in search_terms:
                    for val in primary:
                        if not val:
                            continue
                        if val == term:
                            best_score = max(best_score, 100)
                        elif val.startswith(term):
                            best_score = max(best_score, 80)
                        elif term in val:
                            best_score = max(best_score, 60)
                    for val in secondary:
                        if val and term in val:
                            best_score = max(best_score, 40)

                if best_score > 0:
                    clean_exec = re.sub(r"\s+%[fFuUdDnNickvm]", "", raw_exec).strip()
                    display = name_ru or name_en or desktop_file.stem
                    candidates.append((best_score, display, clean_exec))
            except Exception:
                continue

    if not candidates:
        return f"Ошибка: приложение '{app_name}' не найдено в .desktop файлах."

    candidates.sort(key=lambda item: (-item[0], len(item[1])))
    _, best_name, best_exec = candidates[0]
    res = hyprland_backend.exec_command(best_exec, workspace)
    return f"Найдено приложение '{best_name}' (команда: {best_exec}). {res}"


def desktop_control(
    action: str,
    target: str | None = None,
    workspace: int | str | None = None,
) -> str:
    """Единая точка управления графической средой Hyprland и запуском приложений."""
    if action == "launch_app":
        if not target:
            return "Ошибка: для launch_app укажи название приложения в target."
        return app_launcher(target, workspace)
    if action == "exec_gui":
        if not target:
            return "Ошибка: для exec_gui укажи команду в target."
        return hyprland_backend.exec_command(target, workspace)
    if action == "list_windows":
        return hyprland_backend.get_clients()
    if action == "list_workspaces":
        return hyprland_backend.get_workspaces()
    if action == "switch_workspace":
        if workspace is None and target is not None:
            workspace = target
        return hyprland_backend.switch_workspace(workspace)
    if action in ("focus", "close", "move", "fullscreen", "minimize"):
        return hyprland_backend.control_window(action, target, workspace)
    return f"Ошибка: неизвестное действие desktop_control: {action}"


# =========================
# 2. Скриншоты и Яндекс Музыка
# =========================


def take_screenshot(
    filename: str = "pgn_screenshot.png",
    send_photo_callback: Callable[[str, str], bool] | None = None,
    send_to_user: bool = True,
) -> str:
    """Делает скриншот экрана через grim и отправляет его в Telegram."""
    global LAST_SCREENSHOT_PATH

    safe_name = Path(filename).name
    if not safe_name.endswith(".png"):
        safe_name += ".png"
    target_path = Path("/tmp") / safe_name

    try:
        proc = subprocess.run(
            ["grim", str(target_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return "Ошибка: утилита 'grim' не установлена."
    except Exception as e:
        return f"Ошибка создания скриншота: {e}"

    if proc.returncode != 0 or not target_path.exists():
        return f"Ошибка grim: {proc.stderr.strip() or proc.stdout.strip()}"

    LAST_SCREENSHOT_PATH = str(target_path)

    if send_to_user and send_photo_callback is not None:
        try:
            if send_photo_callback(str(target_path), f"📸 Скриншот ({safe_name})"):
                return f"Скриншот сохранён в {target_path} и отправлен в Telegram."
        except Exception as e:
            return f"Скриншот сохранён в {target_path}, но отправка не удалась: {e}"

    return f"Скриншот сохранён в {target_path}."

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("CHAT_ID")
    if bot_token and chat_id:
        try:
            curl_proc = subprocess.run(
                [
                    "curl", "-sS", "-X", "POST",
                    f"https://api.telegram.org/bot{bot_token}/sendPhoto",
                    "-F", f"chat_id={chat_id}",
                    "-F", f"photo=@{target_path}",
                    "-F", "caption=📸 Скриншот рабочего стола",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if curl_proc.returncode == 0 and '"ok":true' in curl_proc.stdout:
                return f"Скриншот сохранён ({target_path}) и отправлен в Telegram."
        except Exception:
            pass

    return f"Скриншот сохранён: {target_path}"


def yandex_music_control(action: str = "play_pause", workspace: int | None = None) -> str:
    """Управление Яндекс Музыкой через CDP WebSocket на порту 9222 в фоновом режиме."""
    import websocket

    def get_ym_ws_url() -> str | None:
        try:
            data = urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=1).read()
            for t in json.loads(data):
                if t.get("type") == "page" and "music-application" in t.get("url", ""):
                    return t.get("webSocketDebuggerUrl")
        except Exception:
            return None
        return None

    ws_url = get_ym_ws_url()
    launched_now = False

    if not ws_url:
        cmd = "/opt/yandex-music/yandexmusic --gtk-version=3 --remote-debugging-port=9222"
        hyprland_backend.exec_command(cmd, workspace)
        launched_now = True
        for _ in range(20):
            time.sleep(0.5)
            ws_url = get_ym_ws_url()
            if ws_url:
                break
        if not ws_url:
            return "Яндекс Музыка запущена, но порт 9222 не ответил."
        time.sleep(3.0)

    if action == "open_only":
        return "Яндекс Музыка открыта."

    key_map = {
        "play": ("k", "KeyK", 75),
        "pause": ("k", "KeyK", 75),
        "play_pause": ("k", "KeyK", 75),
        "next": ("n", "KeyN", 78),
        "prev": ("p", "KeyP", 80),
        "like": ("l", "KeyL", 76),
    }
    key, code_str, vk = key_map.get(action, ("k", "KeyK", 75))

    try:
        ws = websocket.create_connection(ws_url, suppress_origin=True, timeout=3)
        for ev_type in ("keyDown", "keyUp"):
            ws.send(json.dumps({
                "id": 1,
                "method": "Input.dispatchKeyEvent",
                "params": {
                    "type": ev_type,
                    "key": key,
                    "code": code_str,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            }))
            ws.recv()
        ws.close()
        status = "запущена и " if launched_now else ""
        return f"Яндекс Музыка {status}выполнила действие: {action}."
    except Exception as e:
        return f"Ошибка WebSocket Яндекс Музыки: {e}"


# =========================
# Схемы и диспетчер инструментов рабочего стола
# =========================

DESKTOP_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop_control",
            "description": (
                "Управление графической средой Hyprland и приложениями: "
                "launch_app (умный запуск по названию на русском/английском через .desktop, например 'телеграм', 'браузер', 'стим'), "
                "exec_gui (запуск кастомной GUI-команды или терминала, например 'kitty --hold fish -c fastfetch'), "
                "list_windows, list_workspaces, switch_workspace, "
                "focus, close, move, fullscreen, minimize (управление открытыми окнами)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "launch_app", "exec_gui", "list_windows", "list_workspaces",
                            "switch_workspace", "focus", "close", "move", "fullscreen", "minimize",
                        ],
                    },
                    "target": {
                        "type": "string",
                        "description": "Имя приложения/окна или команда для exec_gui.",
                    },
                    "workspace": {
                        "anyOf": [{"type": "integer", "minimum": 1}, {"type": "string", "minLength": 1}],
                        "description": "Номер или имя рабочего стола Hyprland (опционально).",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "take_screenshot",
            "description": (
                "Сделать скриншот экрана (через grim). Может отправить его пользователю в Telegram "
                "и/или передать изображение тебе для визуального анализа экрана."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Имя файла (по умолчанию pgn_screenshot.png)."},
                    "send_to_user": {
                        "type": "boolean",
                        "description": "Отправить скриншот пользователю в Telegram (по умолчанию false). Ставь true, если нужно просто посмотреть экран самому.",
                    },
                    "analyze": {
                        "type": "boolean",
                        "description": "Передать скриншот тебе для анализа содержимого экрана (по умолчанию true).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "yandex_music_control",
            "description": (
                "Специализированный инструмент управления Яндекс Музыкой через WebSocket (порт 9222) в фоне: "
                "play_pause, play, pause, next, prev, like, open_only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["play_pause", "play", "pause", "next", "prev", "like", "open_only"],
                    },
                    "workspace": {"type": "integer", "description": "Рабочий стол при первом открытии."},
                },
                "required": ["action"],
            },
        },
    },
]

DESKTOP_DISPATCH: dict[str, Callable[[dict], str]] = {
    "desktop_control": lambda a: desktop_control(a["action"], a.get("target"), a.get("workspace")),
    "take_screenshot": lambda a: take_screenshot(a.get("filename", "pgn_screenshot.png")),
    "yandex_music_control": lambda a: yandex_music_control(a.get("action", "play_pause"), a.get("workspace")),
}
