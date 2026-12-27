import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable

AI_MEMORY_DIR = Path(
    os.environ.get("PGN_AI_MEMORY_DIR", str(Path.home() / "PGNWorkspace/AI-Memory"))
).expanduser()
INBOX_DIR = AI_MEMORY_DIR / "03_ВХОДЯЩИЕ"
ARCHIVE_DIR = INBOX_DIR / "_архив"

IGNORED_FILES = {"README.txt", ".gitkeep"}


def _ensure_dirs() -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)


def _iter_inbox_files(include_archive: bool = False) -> list[Path]:
    _ensure_dirs()
    files = [
        p for p in sorted(INBOX_DIR.iterdir())
        if p.is_file() and p.name not in IGNORED_FILES and p.suffix.lower() in {".md", ".txt"}
    ]
    if include_archive:
        archived = [
            p for p in sorted(ARCHIVE_DIR.iterdir(), reverse=True)
            if p.is_file() and p.name not in IGNORED_FILES and p.suffix.lower() in {".md", ".txt"}
        ]
        files.extend(archived)
    return files


def note_add(content: str, tags: str = "") -> str:
    """Сохраняет быструю мысль/заметку в 03_ВХОДЯЩИЕ/ для ночного разбора и сводки."""
    _ensure_dirs()
    clean_content = str(content or "").strip()
    if not clean_content:
        return "Ошибка: текст заметки пуст."
    if len(clean_content) > 4000:
        return "Ошибка: заметка слишком длинная (максимум 4000 символов)."

    clean_tags = ", ".join(
        t.strip().lower() for t in str(tags or "").split(",") if t.strip()
    )[:200]
    now = datetime.now()
    base_name = now.strftime('%Y-%m-%d_%H%M%S')
    filepath = INBOX_DIR / f"tg_{base_name}.md"
    # Защита от перезаписи при двух заметках за одну секунду
    suffix = 1
    while filepath.exists():
        filepath = INBOX_DIR / f"tg_{base_name}_{suffix}.md"
        suffix += 1
    filename = filepath.name

    header = f"# Заметка от {now.strftime('%Y-%m-%d %H:%M')}\n"
    if clean_tags:
        header += f"Теги: {clean_tags}\n"
    filepath.write_text(f"{header}\n{clean_content}\n", encoding="utf-8")

    return f"Заметка сохранена в 03_ВХОДЯЩИЕ/{filename} и попадёт в ночной разбор."


def note_list(include_digested: bool = False, limit: int = 20) -> str:
    """Возвращает список неразобранных (или архивных) заметок из AI-Memory."""
    try:
        limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        limit = 20

    files = _iter_inbox_files(include_archive=include_digested)[:limit]
    if not files:
        return "Во входящих пока пусто." if not include_digested else "Заметок нет."

    lines = []
    for p in files:
        is_archived = p.parent == ARCHIVE_DIR
        status = "✅" if is_archived else "📝"
        text = p.read_text(encoding="utf-8", errors="replace").strip()
        preview = text[:300] + ("..." if len(text) > 300 else "")
        lines.append(f"{status} {p.name}:\n{preview}")
    return "\n\n".join(lines)


def get_undigested_notes() -> list[dict]:
    """Возвращает все файлы из 03_ВХОДЯЩИЕ/ (кроме _архив/ и README.txt)."""
    notes = []
    for p in _iter_inbox_files(include_archive=False):
        notes.append({
            "id": p.name,
            "content": p.read_text(encoding="utf-8", errors="replace").strip(),
            "tags": "",
            "created_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"),
        })
    return notes


def mark_notes_digested(note_ids: list[str]) -> None:
    """Переносит обработанные заметки в 03_ВХОДЯЩИЕ/_архив/."""
    if not note_ids:
        return
    _ensure_dirs()
    for name in note_ids:
        if Path(name).name != str(name):  # защита от path traversal / вложенных путей
            continue
        src = INBOX_DIR / str(name)
        if src.is_file():
            try:
                shutil.move(str(src), str(ARCHIVE_DIR / src.name))
            except FileNotFoundError:
                continue


NOTES_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "note_add",
            "description": (
                "Записать быструю мысль, идею или задачу в AI-Memory (03_ВХОДЯЩИЕ/) "
                "для ночного разбора и утренней сводки."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "Текст заметки."},
                    "tags": {"type": "string", "description": "Теги через запятую (опционально)."},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "note_list",
            "description": "Показать текущие заметки в 03_ВХОДЯЩИЕ/ (или вместе с архивом).",
            "parameters": {
                "type": "object",
                "properties": {
                    "include_digested": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
            },
        },
    },
]

NOTES_DISPATCH: dict[str, Callable[[dict], str]] = {
    "note_add": lambda a: note_add(a["content"], a.get("tags", "")),
    "note_list": lambda a: note_list(a.get("include_digested", False), a.get("limit", 20)),
}
