"""Парсинг документов, присланных в Telegram (PGN).

Поддерживаемые форматы:
- текст и код: .txt .md .py .js .ts .json .csv .log .yaml .yml .toml .ini .sh .html .css .xml .sql .lua
- .pdf  — извлечение текста через pymupdf; если текста почти нет (скан),
          рендер первых 2 страниц в PNG рядом с файлом (preview_images)
- .docx — абзацы и таблицы через python-docx
- .xlsx — листы через openpyxl (data_only) в компактный CSV-текст

extract_file_content(file_path) -> {
    "text": str,                  # извлечённый текст (пустой, если его нет)
    "is_scanned_pdf": bool,       # True для PDF без извлекаемого текста
    "preview_images": [Path, ...],# PNG страниц скана (или [])
    "error": str | None,          # человекочитаемая ошибка, если формат не поддержан
}
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

TEXT_EXTENSIONS = {
    ".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".log",
    ".yaml", ".yml", ".toml", ".ini", ".sh", ".html", ".css", ".xml", ".sql", ".lua",
}
DOCX_EXTENSION = ".docx"
XLSX_EXTENSION = ".xlsx"
PDF_EXTENSION = ".pdf"

SUPPORTED_FILE_EXTS = TEXT_EXTENSIONS | {DOCX_EXTENSION, XLSX_EXTENSION, PDF_EXTENSION}

# Если из PDF извлечено меньше этого числа символов — считаем, что это скан.
SCAN_CHAR_THRESHOLD = 50
# Сколько первых страниц рендерить для сканов.
SCAN_PREVIEW_PAGES = 2


def _parse_text(file_path: Path) -> dict:
    """Текст/код: UTF-8 с заменой некорректных байтов."""
    text = file_path.read_text(encoding="utf-8", errors="replace")
    return {"text": text, "is_scanned_pdf": False, "preview_images": [], "error": None}


def _parse_pdf(file_path: Path) -> dict:
    """PDF: текст через pymupdf. Скан (< SCAN_CHAR_THRESHOLD символов) -> PNG превью."""
    import pymupdf

    text_parts: list[str] = []
    preview_images: list[Path] = []
    is_scanned = False

    with pymupdf.open(file_path) as doc:
        for page in doc:
            text_parts.append(page.get_text())
        total_text = "\n\n".join(part.strip() for part in text_parts if part.strip())

        if len(total_text) < SCAN_CHAR_THRESHOLD and doc.page_count > 0:
            # Похоже на скан: рендерим первые страницы в PNG рядом с файлом.
            is_scanned = True
            for idx in range(min(SCAN_PREVIEW_PAGES, doc.page_count)):
                png_path = file_path.with_name(f"{file_path.stem}_scan_page{idx + 1}.png")
                pix = doc[idx].get_pixmap(matrix=pymupdf.Matrix(2, 2))
                pix.save(png_path)
                preview_images.append(png_path)

    return {
        "text": total_text,
        "is_scanned_pdf": is_scanned,
        "preview_images": preview_images,
        "error": None,
    }


def _parse_docx(file_path: Path) -> dict:
    """DOCX: текст абзацев + таблицы (строки через ' | ')."""
    from docx import Document

    document = Document(str(file_path))
    blocks: list[str] = []

    for para in document.paragraphs:
        if para.text.strip():
            blocks.append(para.text.strip())

    for table in document.tables:
        rows: list[str] = []
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            rows.append(" | ".join(cells))
        if rows:
            blocks.append("[Таблица]\n" + "\n".join(rows))

    return {"text": "\n\n".join(blocks), "is_scanned_pdf": False, "preview_images": [], "error": None}


def _parse_xlsx(file_path: Path) -> dict:
    """XLSX: каждый лист -> компактный CSV-текст с заголовком [Лист: имя]."""
    from openpyxl import load_workbook

    wb = load_workbook(str(file_path), data_only=True, read_only=True)
    blocks: list[str] = []

    for sheet in wb.worksheets:
        buf = io.StringIO()
        writer = csv.writer(buf)
        empty_rows = 0
        for row in sheet.iter_rows(values_only=True):
            values = ["" if v is None else str(v) for v in row]
            if not any(v.strip() for v in values):
                empty_rows += 1
                if empty_rows > 1:
                    continue
            empty_rows = 0
            writer.writerow(values)
        blocks.append(f"[Лист: {sheet.title}]\n{buf.getvalue().rstrip()}")

    wb.close()
    return {"text": "\n\n".join(blocks), "is_scanned_pdf": False, "preview_images": [], "error": None}


def extract_file_content(file_path: Path) -> dict:
    """Извлекает содержимое файла. Никогда не бросает исключений — ошибки в result['error']."""
    result = {"text": "", "is_scanned_pdf": False, "preview_images": []}
    try:
        file_path = Path(file_path)
        if not file_path.is_file():
            result["error"] = f"Файл не найден: {file_path.name}"
            return result

        ext = file_path.suffix.lower()
        if ext in TEXT_EXTENSIONS:
            result.update(_parse_text(file_path))
        elif ext == PDF_EXTENSION:
            result.update(_parse_pdf(file_path))
        elif ext == DOCX_EXTENSION:
            result.update(_parse_docx(file_path))
        elif ext == XLSX_EXTENSION:
            result.update(_parse_xlsx(file_path))
        else:
            result["error"] = (
                f"Формат «{ext or 'без расширения'}» не поддерживается. "
                "Поддерживаются: текст/код, PDF, DOCX, XLSX."
            )
    except Exception as e:
        result["error"] = f"Не удалось разобрать файл {Path(file_path).name}: {e}"
    return result