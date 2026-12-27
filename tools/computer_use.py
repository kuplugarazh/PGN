import json
import subprocess
import time
from typing import Any, Callable

# Linux evdev keycodes (input-event-codes.h)
KEYCODES: dict[str, int] = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "enter": 28, "return": 28, "ctrl": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "shift": 42,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "alt": 56, "space": 57,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64, "f7": 65, "f8": 66, "f9": 67, "f10": 68,
    "f11": 87, "f12": 88,
    "up": 103, "left": 105, "right": 106, "down": 108,
    "delete": 111, "del": 111,
    "super": 125, "meta": 125, "win": 125,
}

LAST_CURSOR_NORM: tuple[int, int] | None = None
LAST_OCR_ELEMENTS: dict[int, dict[str, Any]] = {}
_OCR_ENGINE: Any = None
_OCR_INIT_FAILED: bool = False


def _get_ocr_engine() -> Any:
    global _OCR_ENGINE, _OCR_INIT_FAILED
    if _OCR_INIT_FAILED:
        return None
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR()
        except Exception:
            _OCR_INIT_FAILED = True
            return None
    return _OCR_ENGINE


def _load_font(size: int = 16) -> Any:
    from PIL import ImageFont

    for path in (
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _get_screen_size() -> tuple[int, int]:
    try:
        out = subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, timeout=2)
        monitors = json.loads(out)
        focused = next((m for m in monitors if m.get("focused")), monitors[0])
        scale = float(focused.get("scale", 1.0) or 1.0)
        return int(focused["width"] / scale), int(focused["height"] / scale)
    except Exception:
        return 1920, 1080


def _run_ydotool(*args: str) -> tuple[bool, str]:
    try:
        res = subprocess.run(["ydotool", *args], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return False, (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return True, "ok"
    except Exception as e:
        return False, str(e)


def _move_norm(x: int, y: int) -> tuple[bool, str]:
    w, h = _get_screen_size()
    px = max(0, min(w - 1, int(round((x / 1000.0) * w)))) * 2
    py = max(0, min(h - 1, int(round((y / 1000.0) * h)))) * 2
    global LAST_CURSOR_NORM
    LAST_CURSOR_NORM = (x, y)
    return _run_ydotool("mousemove", "--absolute", "-x", str(px), "-y", str(py))


def _press_hotkey(keys_str: str) -> tuple[bool, str]:
    parts = [p.strip().lower() for p in keys_str.split("+") if p.strip()]
    if not parts:
        return False, "Не указаны клавиши"
    codes = []
    for p in parts:
        if p not in KEYCODES:
            return False, f"Неизвестная клавиша: {p}"
        codes.append(KEYCODES[p])
    seq = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
    return _run_ydotool("key", *seq)


def computer_use(args: dict[str, Any]) -> str:
    action = str(args.get("action") or "").strip().lower()

    if action in ("click_id", "double_click_id"):
        if "id" not in args:
            return "Ошибка: для click_id/double_click_id нужно указать параметр id."
        try:
            elem_id = int(args["id"])
        except (TypeError, ValueError):
            return f"Ошибка: некорректный id: {args.get('id')}"
        elem = LAST_OCR_ELEMENTS.get(elem_id)
        if not elem:
            return f"Ошибка: элемент [{elem_id}] не найден на последнем скриншоте."
        x, y = int(elem["x"]), int(elem["y"])
        ok, err = _move_norm(x, y)
        if not ok:
            return f"Ошибка перемещения мыши: {err}"
        time.sleep(0.05)
        if action == "double_click_id":
            ok, err = _run_ydotool("click", "--repeat", "2", "--next-delay", "50", "0xC0")
        else:
            ok, err = _run_ydotool("click", "0xC0")
        return (
            f"Выполнено {action} по [{elem_id}] «{elem['text']}» ({x}, {y})."
            if ok
            else f"Ошибка клика: {err}"
        )

    if action in ("move", "click", "double_click", "right_click"):
        try:
            x = int(args.get("x", 500))
            y = int(args.get("y", 500))
        except (TypeError, ValueError):
            return f"Ошибка: некорректные координаты x={args.get('x')!r}, y={args.get('y')!r} — нужны числа."
        ok, err = _move_norm(x, y)
        if not ok:
            return f"Ошибка перемещения мыши: {err}"
        if action == "move":
            return f"Курсор перемещён в ({x}, {y})."
        time.sleep(0.05)
        if action == "click":
            ok, err = _run_ydotool("click", "0xC0")
        elif action == "double_click":
            ok, err = _run_ydotool("click", "--repeat", "2", "--next-delay", "50", "0xC0")
        else:
            ok, err = _run_ydotool("click", "0xC1")
        return f"Выполнено {action} в ({x}, {y})." if ok else f"Ошибка клика: {err}"

    if action == "scroll":
        try:
            amount = int(args.get("amount", -3))  # отрицательное = вниз, положительное = вверх
        except (TypeError, ValueError):
            return f"Ошибка: некорректный amount={args.get('amount')!r} — нужно целое число."
        if "x" in args and "y" in args:
            try:
                _move_norm(int(args["x"]), int(args["y"]))
            except (TypeError, ValueError):
                return f"Ошибка: некорректные координаты x={args.get('x')!r}, y={args.get('y')!r} — нужны числа."
        ok, err = _run_ydotool("mousemove", "--wheel", "--", "0", str(amount))
        return f"Скролл на {amount} выполнен." if ok else f"Ошибка скролла: {err}"

    if action == "type":
        text = str(args.get("text") or "")
        if not text:
            return "Ошибка: пустой текст для ввода."
        if text.isascii():
            ok, err = _run_ydotool("type", "--key-delay", "12", "--", text)
            return f"Введён текст ({len(text)} симв.)." if ok else f"Ошибка ввода: {err}"
        # Кириллица / Unicode -> через wl-copy + Ctrl+V
        try:
            subprocess.run(["wl-copy"], input=text, text=True, check=True, timeout=3)
            time.sleep(0.05)
            ok, err = _press_hotkey("ctrl+v")
            return f"Вставлен текст ({len(text)} симв.)." if ok else f"Ошибка вставки Ctrl+V: {err}"
        except Exception as e:
            return f"Ошибка wl-copy: {e}"

    if action == "hotkey":
        keys = str(args.get("keys") or "")
        ok, err = _press_hotkey(keys)
        return f"Нажата комбинация {keys}." if ok else f"Ошибка hotkey: {err}"

    if action == "wait":
        try:
            sec = max(0.5, min(10.0, float(args.get("seconds", 2.0))))
        except (TypeError, ValueError):
            return f"Ошибка: некорректное значение seconds={args.get('seconds')!r} — нужно число."
        time.sleep(sec)
        return f"Ожидание {sec} сек. завершено."

    return f"Ошибка: неизвестное действие computer_use: {action}"


def draw_cu_overlay(image_path: str) -> str:
    """Запускает OCR, рисует сетку 0..1000, бирки [id] и красный прицел. Возвращает список OCR-элементов."""
    global LAST_OCR_ELEMENTS
    from PIL import Image, ImageDraw

    LAST_OCR_ELEMENTS = {}
    ocr_lines: list[str] = []

    with Image.open(image_path) as img:
        img = img.convert("RGB")
        w, h = img.size

        # 1. Прогоняем OCR по чистому скриншоту (до рисования сетки)
        ocr_items: list[tuple[int, int, int, int, str]] = []
        engine = _get_ocr_engine()
        if engine is not None:
            try:
                result, _ = engine(image_path)
                if result:
                    for item in result:
                        box, text, score = item[0], str(item[1]).strip(), float(item[2])
                        if not text or score < 0.5:
                            continue
                        xs = [p[0] for p in box]
                        ys = [p[1] for p in box]
                        cx_px = int((min(xs) + max(xs)) / 2)
                        cy_px = int((min(ys) + max(ys)) / 2)
                        x0_px = int(min(xs))
                        y0_px = int(min(ys))
                        ocr_items.append((x0_px, y0_px, cx_px, cy_px, text))
            except Exception:
                pass

        draw = ImageDraw.Draw(img)
        grid_font = _load_font(16)
        badge_font = _load_font(14)

        # 2. Сетка каждые 50 единиц с чёрной подложкой под цифрами
        for step in range(50, 1000, 50):
            x = int(w * step / 1000)
            y = int(h * step / 1000)
            is_major = (step % 100 == 0)
            color = (255, 255, 0) if is_major else (130, 130, 130)
            draw.line([(x, 0), (x, h)], fill=color, width=1)
            draw.line([(0, y), (w, y)], fill=color, width=1)
            if is_major or step == 50:
                label = str(step)
                draw.rectangle([(x + 2, 2), (x + 36, 22)], fill=(0, 0, 0))
                draw.text((x + 4, 3), label, fill=color, font=grid_font)
                draw.rectangle([(2, y + 2), (36, y + 22)], fill=(0, 0, 0))
                draw.text((4, y + 3), label, fill=color, font=grid_font)

        # 3. Бирки [1], [2]... для найденных текстовых элементов (до 80 шт.)
        for idx, (x0_px, y0_px, cx_px, cy_px, text) in enumerate(ocr_items[:80], start=1):
            nx = max(0, min(1000, int(round(cx_px * 1000 / w))))
            ny = max(0, min(1000, int(round(cy_px * 1000 / h))))
            LAST_OCR_ELEMENTS[idx] = {"text": text, "x": nx, "y": ny}
            ocr_lines.append(f"[{idx}] {text[:40]}")

            tag = str(idx)
            bw = 10 + 9 * len(tag)
            bh = 18
            bx = max(0, min(w - bw, x0_px))
            by = max(0, y0_px - bh)
            draw.rectangle([(bx, by), (bx + bw, by + bh)], fill=(0, 180, 255), outline=(0, 0, 0), width=1)
            draw.text((bx + 4, by + 1), tag, fill=(0, 0, 0), font=badge_font)

        # 4. Красный прицел последнего положения курсора
        if LAST_CURSOR_NORM is not None:
            cx = int(w * LAST_CURSOR_NORM[0] / 1000)
            cy = int(h * LAST_CURSOR_NORM[1] / 1000)
            r = 12
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=(255, 0, 0), width=3)
            draw.line([(cx - r - 6, cy), (cx + r + 6, cy)], fill=(255, 0, 0), width=2)
            draw.line([(cx, cy - r - 6), (cx, cy + r + 6)], fill=(255, 0, 0), width=2)

        img.save(image_path)

    return " | ".join(ocr_lines)


COMPUTER_USE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "computer_use",
            "description": (
                "Управление мышью и клавиатурой на экране (Wayland/Hyprland). "
                "На скриншоте текстовые элементы помечены голубыми бирками [1], [2]... и перечислены в списке OCR. "
                "ВСЕГДА предпочитай action='click_id' (или 'double_click_id') с номером бирки id вместо ручного подбора x, y — это гарантирует точное попадание в центр текста. "
                "Координаты x, y (0..1000) используй только для элементов без текста (иконки, пустые поля, скролл). "
                "Для отправки сообщений, форм и поиска всегда предпочитай hotkey с enter вместо клика по мелкой иконке. "
                "Если страница или окно ещё грузится, используй action='wait' вместо повторного клика. "
                "Не вызывай take_screenshot вручную после computer_use — актуальный скриншот с сеткой и бирками уже прикрепляется автоматически. "
                "Если поверх нужного окна вылезло всплывающее окно/реклама, сначала закрой его (hotkey: escape или клик по крестику). "
                "Перед скроллом всегда передавай x, y внутри нужного окна."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "thought": {
                        "type": "string",
                        "description": (
                            "ОБЯЗАТЕЛЬНО перед действием кратко опиши: "
                            "1) сработал ли прошлый шаг (посмотри на красный прицел); "
                            "2) где ты сейчас находишься (вкладка/окно); "
                            "3) какой именно элемент [id] или координаты и зачем ты сейчас нажмёшь."
                        ),
                    },
                    "action": {
                        "type": "string",
                        "enum": [
                            "click_id",
                            "double_click_id",
                            "click",
                            "double_click",
                            "right_click",
                            "move",
                            "scroll",
                            "type",
                            "hotkey",
                            "wait",
                        ],
                        "description": "Тип действия.",
                    },
                    "id": {"type": "integer", "description": "Номер бирки [id] для click_id / double_click_id."},
                    "x": {"type": "integer", "description": "Координата X (0..1000) для click/move/scroll."},
                    "y": {"type": "integer", "description": "Координата Y (0..1000) для click/move/scroll."},
                    "amount": {"type": "integer", "description": "Величина скролла (<0 вниз, >0 вверх)."},
                    "text": {"type": "string", "description": "Текст для ввода (для action='type')."},
                    "keys": {"type": "string", "description": "Комбинация клавиш, напр. 'ctrl+l', 'enter', 'escape'."},
                    "seconds": {"type": "number", "description": "Секунды ожидания (0.5..10) для action='wait'."},
                },
                "required": ["thought", "action"],
            },
        },
    }
]

COMPUTER_USE_DISPATCH: dict[str, Callable[[dict], str]] = {
    "computer_use": computer_use,
}