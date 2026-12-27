import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

HOME_DIR = Path.home()
PGN_STATE_DIR = HOME_DIR / ".local/share/pgn"
MEMORY_DB_PATH = Path(
    os.environ.get("PGN_MEMORY_DB", str(PGN_STATE_DIR / "memory.db"))
).expanduser()

VALID_CATEGORIES = ("fact", "playbook", "preference")

# Стоп-слова, чтобы авто-поиск памяти не срабатывал на «шум» из обычных фраз
_STOP_WORDS = {
    "как", "что", "где", "кто", "куда", "когда", "почему", "зачем", "какой",
    "мне", "мой", "моя", "моё", "мои", "тебя", "тебе", "твой", "наш", "ваш",
    "для", "это", "или", "при", "под", "над", "без", "про", "через", "после",
    "перед", "между", "если", "тоже", "также", "очень", "просто", "сейчас",
    "пожалуйста", "сделай", "сделать", "открой", "открыть", "покажи", "показать",
    "расскажи", "найди", "найти", "посмотри", "проверь", "запусти", "привет",
    "the", "and", "for", "with", "that", "this", "from", "have", "what", "how",
}


def _connect() -> sqlite3.Connection:
    MEMORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(MEMORY_DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_memory_db() -> None:
    """Инициализирует таблицы SQLite и полнотекстовый индекс FTS5."""
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL CHECK(category IN ('fact', 'playbook', 'preference')),
                content TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                content,
                tags,
                category,
                content='memories',
                content_rowid='id',
                tokenize='unicode61 remove_diacritics 0'
            );

            CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, content, tags, category)
                VALUES (new.id, new.content, new.tags, new.category);
            END;

            CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content, tags, category)
                VALUES ('delete', old.id, old.content, old.tags, old.category);
            END;

            CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content, tags, category)
                VALUES ('delete', old.id, old.content, old.tags, old.category);
                INSERT INTO memories_fts(rowid, content, tags, category)
                VALUES (new.id, new.content, new.tags, new.category);
            END;
            """
        )


def _extract_tokens(text: str, min_len: int = 3) -> list[str]:
    raw_tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9_]+", text.lower())
    seen: set[str] = set()
    result: list[str] = []
    for tok in raw_tokens:
        if len(tok) < min_len or tok in _STOP_WORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result[:12]


def _build_fts_query(tokens: list[str]) -> str:
    # Префиксный поиск сглаживает окончания в русском языке («скрипт» найдёт «скрипты»)
    parts: list[str] = []
    for tok in tokens:
        safe = tok.replace('"', "")
        if not safe:
            continue
        if len(safe) >= 5:
            # Срезаем 1 символ с конца для мягкого совпадения падежей
            parts.append(f'"{safe[:-1]}"*')
        else:
            parts.append(f'"{safe}"*')
    return " OR ".join(parts)


def memory_save(content: str, category: str = "fact", tags: str = "") -> str:
    """
    Сохраняет запись в долговременную память.
    Должна вызываться с PermissionLevel.HIGH (подтверждение через Telegram).
    """
    init_memory_db()
    clean_content = str(content or "").strip()
    if not clean_content:
        return "Ошибка: текст для сохранения в память пуст."
    if len(clean_content) > 2000:
        return "Ошибка: запись слишком длинная (максимум 2000 символов). Сожми её до сути."

    clean_category = str(category or "fact").strip().lower()
    if clean_category not in VALID_CATEGORIES:
        clean_category = "fact"

    clean_tags = ", ".join(
        t.strip().lower() for t in str(tags or "").split(",") if t.strip()
    )[:300]

    now = datetime.now().astimezone().isoformat(timespec="seconds")

    with _connect() as conn:
        existing = conn.execute(
            "SELECT id, category FROM memories WHERE lower(trim(content)) = lower(?)",
            (clean_content,),
        ).fetchone()
        if existing:
            return f"Такая запись уже есть в памяти: #{existing['id']} [{existing['category']}]."

        cursor = conn.execute(
            """
            INSERT INTO memories (category, content, tags, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_category, clean_content, clean_tags, now, now),
        )
        new_id = cursor.lastrowid

    return f"Сохранено в память #{new_id} [{clean_category}]: {clean_content}"


def memory_search(
    query: str,
    category: str | None = None,
    limit: int = 5,
) -> str:
    """Ищет записи в памяти через FTS5 с ранжированием BM25."""
    init_memory_db()
    clean_query = str(query or "").strip()
    if not clean_query:
        return memory_list(category=category, limit=limit)

    try:
        limit = max(1, min(20, int(limit)))
    except (TypeError, ValueError):
        limit = 5

    cat_filter = None
    if category and str(category).strip().lower() in VALID_CATEGORIES:
        cat_filter = str(category).strip().lower()

    tokens = _extract_tokens(clean_query, min_len=2)
    if not tokens:
        return "В памяти ничего не найдено (запрос слишком короткий)."

    fts_query = _build_fts_query(tokens)
    rows = _query_fts(fts_query, cat_filter, limit)

    if not rows:
        return f"По запросу '{clean_query}' в памяти ничего не найдено."

    return _format_rows(rows)


def memory_list(category: str | None = None, limit: int = 20) -> str:
    """Возвращает последние сохранённые записи из памяти."""
    init_memory_db()
    try:
        limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        limit = 20

    cat_filter = None
    if category and str(category).strip().lower() in VALID_CATEGORIES:
        cat_filter = str(category).strip().lower()

    with _connect() as conn:
        if cat_filter:
            rows = conn.execute(
                """
                SELECT id, category, content, tags, updated_at
                FROM memories
                WHERE category = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (cat_filter, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, category, content, tags, updated_at
                FROM memories
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    if not rows:
        return "Долговременная память пока пуста."
    return _format_rows(rows)


def memory_delete(memory_id: int) -> str:
    """Удаляет запись из памяти по ID (требует PermissionLevel.HIGH)."""
    init_memory_db()
    try:
        mid = int(memory_id)
    except (TypeError, ValueError):
        return "Ошибка: memory_id должен быть целым числом."

    with _connect() as conn:
        row = conn.execute(
            "SELECT id, category, content FROM memories WHERE id = ?",
            (mid,),
        ).fetchone()
        if not row:
            return f"Запись #{mid} не найдена в памяти."
        conn.execute("DELETE FROM memories WHERE id = ?", (mid,))

    return f"Удалена запись #{mid} [{row['category']}]: {row['content']}"


def get_relevant_memory_block(user_text: str, limit: int = 3) -> str:
    """
    Быстрый авто-поиск для незаметного подмешивания топ-N записей в контекст LLM.
    Возвращает пустую строку, если релевантных записей нет.
    """
    if not MEMORY_DB_PATH.exists():
        return ""
    init_memory_db()

    tokens = _extract_tokens(str(user_text or ""), min_len=3)
    if not tokens:
        return ""

    fts_query = _build_fts_query(tokens)
    rows = _query_fts(fts_query, category=None, limit=limit)
    if not rows:
        return ""

    lines = ["[ДОЛГОВРЕМЕННАЯ ПАМЯТЬ PGN — релевантные записи для текущего запроса]:"]
    for row in rows:
        tags_part = f" (теги: {row['tags']})" if row["tags"] else ""
        lines.append(f"- [#{row['id']} | {row['category']}] {row['content']}{tags_part}")
    return "\n".join(lines)


def _query_fts(
    fts_query: str,
    category: str | None,
    limit: int,
) -> list[sqlite3.Row]:
    if not fts_query:
        return []
    try:
        with _connect() as conn:
            if category:
                return conn.execute(
                    """
                    SELECT m.id, m.category, m.content, m.tags, m.updated_at
                    FROM memories_fts f
                    JOIN memories m ON m.id = f.rowid
                    WHERE memories_fts MATCH ? AND m.category = ?
                    ORDER BY bm25(memories_fts)
                    LIMIT ?
                    """,
                    (fts_query, category, limit),
                ).fetchall()
            return conn.execute(
                """
                SELECT m.id, m.category, m.content, m.tags, m.updated_at
                FROM memories_fts f
                JOIN memories m ON m.id = f.rowid
                WHERE memories_fts MATCH ?
                ORDER BY bm25(memories_fts)
                LIMIT ?
                """,
                (fts_query, limit),
            ).fetchall()
    except sqlite3.OperationalError:
        return []


def _format_rows(rows: list[sqlite3.Row]) -> str:
    lines = []
    for row in rows:
        tags_part = f" | теги: {row['tags']}" if row["tags"] else ""
        lines.append(
            f"#{row['id']} [{row['category']}{tags_part}] ({row['updated_at']}):\n{row['content']}"
        )
    return "\n\n".join(lines)


# Готовые схемы инструментов для подключения в pgn_cli_anything.py
MEMORY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "memory_search",
            "description": (
                "Поиск по долговременной памяти PGN (факты о пользователе и системе, "
                "сохранённые рабочие рецепты/команды, предпочтения). Используй перед тем, "
                "как угадывать пути к проектам, настройки или прошлые договорённости."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Ключевые слова для поиска. Оставь пустым, чтобы вывести последние записи.",
                    },
                    "category": {
                        "type": ["string", "null"],
                        "enum": ["fact", "playbook", "preference", None],
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_save",
            "description": (
                "Сохранить важную информацию в долговременную память (требует подтверждения пользователя). "
                "Категории: 'fact' — пути, железо, проекты, факты о пользователе; "
                "'playbook' — проверенная рабочая команда или рецепт для ОС/CLI-Anything; "
                "'preference' — привычки и стиль ответов. Сохраняй кратко и только проверенные вещи."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Краткая, самодостаточная формулировка факта или рабочего рецепта.",
                    },
                    "category": {
                        "type": "string",
                        "enum": ["fact", "playbook", "preference"],
                    },
                    "tags": {
                        "type": "string",
                        "description": "Ключевые слова через запятую для быстрого поиска, например 'hyprland, монитор, конфиг'.",
                    },
                },
                "required": ["content", "category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_delete",
            "description": "Удалить устаревшую или неверную запись из памяти по её числовому ID (требует подтверждения).",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "integer", "description": "ID записи (например, 12)."},
                },
                "required": ["memory_id"],
            },
        },
    },
]