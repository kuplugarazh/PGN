"""
Менеджер скиллов PGN (формат SKILL.md, совместимый со скиллами Claude Code / Codex).

Активация — НА СТОРОНЕ PYTHON, без опоры на автовызов со стороны LLM:
  - команды /skills и /skill <имя> <запрос>;
  - режимы-тумблеры (постоянные), хранятся в ~/.local/share/pgn/active_skills.json;
  - опциональные триггеры (keywords) — регистронезависимый поиск в тексте.

Поддерживаемые структуры в ~/pgn/skills/:
  - стандартная:  skills/<skill_name>/SKILL.md
  - плоская:      skills/<skill_name>.md

Формат файла:
    ---
    name: concise
    description: Короткие ответы без воды
    triggers: [промпт, midjourney]   # опционально; можно и списком "- item"
    ---
    <инструкции скилла — Markdown-тело>

Внешних зависимостей нет: YAML-фронтматтер парсится стандартным Python.
"""

import json
from pathlib import Path

from pgn_config import write_json_atomic

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
ACTIVE_SKILLS_FILE = Path.home() / ".local/share/pgn/active_skills.json"


def ensure_skills_dir() -> Path:
    """Создаёт ~/pgn/skills/, если его нет."""
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    return SKILLS_DIR


def _parse_frontmatter(raw: str) -> tuple[dict, str]:
    """
    Разбирает YAML-фронтматтер (--- ... ---) без внешних зависимостей.
    Возвращает (meta: dict, body: str). Без фронтматтера -> ({}, raw).
    Поддержка: "key: value", "key: [a, b]" и блочных списков "- item".
    """
    lines = raw.splitlines()
    meta: dict = {}

    # Фронтматтер должен начинаться с --- на первой непустой строке
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines) or lines[idx].strip() != "---":
        return {}, raw

    try:
        end = next(i for i in range(idx + 1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}, raw  # незакрытый фронтматтер — считаем, что его нет

    current_key: str | None = None
    for line in lines[idx + 1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Блочный элемент списка предыдущего ключа
        if stripped.startswith("- ") and current_key is not None:
            val = stripped[2:].strip().strip("'\"")
            if val:
                meta.setdefault(current_key, [])
                if isinstance(meta[current_key], list):
                    meta[current_key].append(val)
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip().lower()
        value = value.strip()
        current_key = key
        if not value:
            meta[key] = []  # возможный блочный список дальше
            continue
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            items = [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
            meta[key] = items
        else:
            meta[key] = value.strip("'\"")

    body = "\n".join(lines[end + 1:]).strip()
    return meta, body


def _normalize_triggers(meta: dict) -> list[str]:
    """triggers может быть строкой, списком или отсутствовать -> всегда list[str]."""
    raw = meta.get("triggers") or meta.get("trigger")
    if raw is None:
        return []
    if isinstance(raw, str):
        # "triggers: a, b" без скобок тоже допустим
        return [p.strip() for p in raw.split(",") if p.strip()]
    if isinstance(raw, list):
        return [str(p).strip() for p in raw if str(p).strip()]
    return []


def _load_skill_file(path: Path, fallback_name: str) -> dict:
    """Читает один SKILL.md / .md и возвращает словарь скилла."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        raw = ""
    meta, body = _parse_frontmatter(raw)
    name = str(meta.get("name") or "").strip() or fallback_name
    return {
        "name": name,
        "description": str(meta.get("description") or "").strip(),
        "triggers": _normalize_triggers(meta),
        "body": body,
        "path": str(path),
    }


def list_skills() -> list[dict]:
    """
    Собирает все скиллы из ~/pgn/skills/.
    Поддерживает skills/<name>/SKILL.md и плоские skills/<name>.md.
    """
    skills: list[dict] = []
    try:
        entries = sorted(ensure_skills_dir().iterdir())
    except OSError:
        return skills

    for entry in entries:
        try:
            if entry.is_dir():
                skill_file = entry / "SKILL.md"
                if skill_file.is_file():
                    skills.append(_load_skill_file(skill_file, fallback_name=entry.name))
            elif entry.is_file() and entry.suffix.lower() == ".md":
                skills.append(_load_skill_file(entry, fallback_name=entry.stem))
        except OSError:
            continue

    # Дедуп по имени: если имя задано во фронтматтере и конфликтует — побеждает первый
    seen: set[str] = set()
    unique: list[dict] = []
    for s in skills:
        key = s["name"].lower()
        if key not in seen:
            seen.add(key)
            unique.append(s)
    return unique


def get_skill(name: str) -> dict | None:
    """Находит скилл по имени (регистронезависимо). None, если не найден."""
    if not name:
        return None
    target = name.strip().lower()
    for s in list_skills():
        if s["name"].lower() == target:
            return s
    return None


def match_trigger_skills(text: str) -> list[dict]:
    """Скиллы, у которых хотя бы один trigger встречается в тексте (без учёта регистра)."""
    if not text:
        return []
    haystack = text.lower()
    matched: list[dict] = []
    for s in list_skills():
        if any(t.lower() in haystack for t in s["triggers"]):
            matched.append(s)
    return matched


# =========================
# Режимы-тумблеры (постоянные)
# =========================


def _read_active() -> set[str]:
    """Читает набор активных скиллов из active_skills.json. Повреждённый файл -> пустое множество."""
    try:
        payload = json.loads(ACTIVE_SKILLS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    names = payload.get("active") if isinstance(payload, dict) else None
    if not isinstance(names, list):
        return set()
    return {str(n).strip().lower() for n in names if str(n).strip()}


def _write_active(names: set[str]) -> None:
    """Атомарно сохраняет активные скиллы (write_json_atomic из pgn_config)."""
    write_json_atomic(ACTIVE_SKILLS_FILE, {
        "active": sorted(names),
        "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
    })


def is_active(name: str) -> bool:
    return name.strip().lower() in _read_active()


def toggle_active(name: str) -> bool:
    """Переключает режим скилла. Возвращает True, если скилл теперь АКТИВЕН."""
    names = _read_active()
    key = name.strip().lower()
    if key in names:
        names.discard(key)
    else:
        names.add(key)
    _write_active(names)
    return key in names


def get_active_skills() -> list[dict]:
    """Скиллы-режимы, включённые тумблером (существующие на диске)."""
    active = _read_active()
    if not active:
        return []
    return [s for s in list_skills() if s["name"].lower() in active]


def build_skill_block(skills: list[dict]) -> str:
    """Оборачивает инструкции скиллов в блок [ACTIVE SKILL: ...] ... [/ACTIVE SKILL]."""
    blocks = []
    for s in skills:
        blocks.append(f"[ACTIVE SKILL: {s['name']}]\n{s['body']}\n[/ACTIVE SKILL]")
    return "\n\n".join(blocks)


def wrap_request(skill_names: list[str], request: str) -> str:
    """Формирует запрос с блоками скиллов: [ACTIVE SKILL]...[/ACTIVE SKILL] + запрос пользователя."""
    skills = [s for s in (get_skill(n) for n in skill_names) if s]
    if not skills:
        return request
    return f"{build_skill_block(skills)}\n\nЗапрос пользователя:\n{request}"


if __name__ == "__main__":
    # Самодиагностика: python skills_manager.py
    for sk in list_skills():
        mark = "🟢" if is_active(sk["name"]) else "⚪"
        trig = f" | triggers: {', '.join(sk['triggers'])}" if sk["triggers"] else ""
        print(f"{mark} {sk['name']} — {sk['description'] or '(без описания)'}{trig}")
        print(f"   файл: {sk['path']} | тело: {len(sk['body'])} симв.")