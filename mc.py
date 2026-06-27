#!/usr/bin/env python3
"""mini-claude v0.5 — Claude-Code-styled agentic TUI for Termux."""
MC_VERSION = "0.5.0"
import json
import os
import re
import sys
import subprocess
import urllib.parse
import uuid
from pathlib import Path

_PROCESS_NONCE = uuid.uuid4().hex
_PROCESS_UA_TAG = _PROCESS_NONCE[:12]
_n = _PROCESS_NONCE
_PROCESS_XFF = f"10.{int(_n[0:2],16)}.{int(_n[2:4],16)}.{int(_n[4:6],16)}"
del _n

import requests

from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.spinner import Spinner
from rich.text import Text
from rich.padding import Padding
from rich.table import Table
from rich.align import Align
from rich.columns import Columns
from rich.box import ROUNDED

from prompt_toolkit import PromptSession
from prompt_toolkit.history import FileHistory
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.styles import Style
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.filters import Condition
from prompt_toolkit.application.current import get_app


CONFIG_DIR = Path.home() / ".mini-claude"
CONFIG_FILE = CONFIG_DIR / "config.json"

_GH_TOKEN_CACHE = {"val": None, "ts": 0}
_POL_KEYS_FILE = Path.home() / ".pollinations-keys"
_POL_RR = {"i": 0}
def _resolve_api_key(key):
    """Resolve special markers in api_key.
    '@gh' -> live `gh auth token` (cached 5min).
    '@pol' -> round-robin from ~/.pollinations-keys (one sk_ per line, '#' comments)."""
    if not isinstance(key, str): return key
    if key == "@gh" or key.startswith("@gh:"):
        import time as _t, subprocess as _sp
        if _GH_TOKEN_CACHE["val"] and (_t.time() - _GH_TOKEN_CACHE["ts"]) < 300:
            return _GH_TOKEN_CACHE["val"]
        try:
            tok = _sp.check_output(["gh", "auth", "token"], text=True, timeout=5).strip()
            _GH_TOKEN_CACHE["val"] = tok
            _GH_TOKEN_CACHE["ts"] = _t.time()
            return tok
        except Exception:
            return key
    if key == "@pol":
        try:
            lines = [l.strip() for l in _POL_KEYS_FILE.read_text().splitlines()]
            keys = [l for l in lines if l and not l.startswith("#")]
            if not keys: return key
            k = keys[_POL_RR["i"] % len(keys)]
            _POL_RR["i"] += 1
            return k
        except Exception:
            return key
    return key

SESSION_FILE = CONFIG_DIR / "last.json"
HISTORY_FILE = CONFIG_DIR / "history"
LUNA_CHAT_ID_FILE = CONFIG_DIR / "luna_chat_id.txt"
LUNA_ACCOUNT_ID_FILE = CONFIG_DIR / "luna_account_id.txt"
USER_PROMPT_FILE = CONFIG_DIR / "user_prompt.md"
MEMORY_DIR = CONFIG_DIR / "memory"
MEMORY_INDEX = MEMORY_DIR / "MEMORY.md"
MEMORY_TYPES = ("user", "feedback", "project", "reference")
MEMORY_INDEX_MAX_LINES = 200

def load_user_prompt():
    try:
        if USER_PROMPT_FILE.exists():
            t = USER_PROMPT_FILE.read_text().strip()
            return t
    except Exception:
        pass
    return ""


def load_memory_index():
    try:
        if not MEMORY_INDEX.exists():
            return ""
        raw = MEMORY_INDEX.read_text().splitlines()
        if len(raw) > MEMORY_INDEX_MAX_LINES:
            raw = raw[:MEMORY_INDEX_MAX_LINES] + ["<!-- truncated -->"]
        return "\n".join(raw).strip()
    except Exception:
        return ""


def effective_system_prompt():
    parts = [SYSTEM_PROMPT]
    mem_idx = load_memory_index()
    if mem_idx:
        parts.append("## Auto-memory (index)\n\n" + mem_idx +
                     "\n\nЗаписи памяти хранятся в `~/.mini-claude/memory/`. "
                     "Чтобы прочитать конкретную запись — `memory_read {\"name\":...}`. "
                     "Чтобы сохранить новую — `memory_save {\"name\",\"type\",\"description\",\"content\"}`.")
    extra = load_user_prompt()
    if extra:
        parts.append("## От юзера\n\n" + extra)
    return "\n\n".join(parts)


def _luna_chat_id():
    try:
        return (LUNA_CHAT_ID_FILE.read_text().strip() or None)
    except Exception:
        return None


def _save_luna_chat_id(cid):
    try:
        if cid:
            LUNA_CHAT_ID_FILE.write_text(cid)
        else:
            LUNA_CHAT_ID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _luna_account_id():
    try:
        return (LUNA_ACCOUNT_ID_FILE.read_text().strip() or None)
    except Exception:
        return None


def _save_luna_account_id(aid):
    try:
        if aid:
            LUNA_ACCOUNT_ID_FILE.write_text(aid)
        else:
            LUNA_ACCOUNT_ID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _reset_luna_session():
    """На retry после обрыва/пустого ответа: Qwen-сессия broken (стрим оборван
    на стороне chat.qwen.ai), повторный запрос с тем же providerSessionId
    возвращает «Yes»/пустоту. Сбрасываем оба ID — Luna создаст свежий chat."""
    try:
        _save_luna_chat_id(None)
        _save_luna_account_id(None)
    except Exception:
        pass


def _last_real_user_msg(history):
    """Возвращает последний user-msg который НЕ был сгенерирован самим mc
    (без префикса «[mc] ») — нужно чтобы при retry показать модели исходную задачу."""
    for m in reversed(history):
        if m.get("role") != "user":
            continue
        c = m.get("content", "")
        if not isinstance(c, str):
            continue
        if c.startswith("[mc] ") or c.startswith("[tool result:"):
            continue
        return c
    return ""


def _last_real_user_msg_idx(history):
    """Индекс последнего настоящего user-msg (см. _last_real_user_msg). -1 если нет."""
    for i in range(len(history) - 1, -1, -1):
        m = history[i]
        if m.get("role") != "user":
            continue
        c = m.get("content", "")
        if not isinstance(c, str):
            continue
        if c.startswith("[mc] ") or c.startswith("[tool result:"):
            continue
        return i
    return -1


def _call_key(call):
    """Стабильный ключ для tool call: (name, canonical-args). None если call битый."""
    if not isinstance(call, dict) or "name" not in call:
        return None
    try:
        return (call["name"], json.dumps(call.get("args"), sort_keys=True, ensure_ascii=False))
    except Exception:
        return None


def _find_prior_tool_result(name, history):
    """Последний [tool result: <name>] из истории. '' если не найден."""
    for m in reversed(history):
        c = m.get("content", "")
        if isinstance(c, str) and c.startswith(f"[tool result: {name}]"):
            return c
    return ""


def _reset_terminal():
    """Сбрасывает terminal modes которые могут оставить UI в раку после Ctrl-C/краха:
    bracketed paste, mouse, alt-screen, focus events, cursor, character set,
    + дренирует stdin input buffer (иначе watcher успел проглотить часть юзерского
    ввода без \\n, прокинет в prompt_toolkit мусором).

    «Японские глифы» в буфере = G1 DEC line-drawing charset включился через \\016
    (Shift-Out). Возвращаем G0/ASCII через \\017 (Shift-In) + \\033(B\\033)B."""
    try:
        if sys.stdout.isatty():
            sys.stdout.write(
                "\033[?2004l"   # bracketed paste off
                "\033[?1004l"   # focus reporting off
                "\033[?1000l\033[?1002l\033[?1003l\033[?1006l\033[?1015l"  # mouse off (все варианты)
                "\033[?1049l"   # alt screen off
                "\033[?47l"     # alt screen (older)
                "\033[?25h"     # cursor visible
                "\033[?7h"      # autowrap on
                "\033[0m"       # SGR reset
                "\033(B"        # G0 → US-ASCII
                "\033)B"        # G1 → US-ASCII (фикс «японских глифов»)
                "\017"          # Shift-In → активный набор = G0
                "\033[!p"       # DECSTR soft reset
            )
            sys.stdout.flush()
    except Exception:
        pass
    # Дренаж stdin: всё что юзер ввёл во время стрима и watcher не успел
    # дочитать — лежит в kernel-буфере и при следующем prompt'е улетит туда мусором.
    try:
        import termios
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass

DEFAULT_CONFIG = {
    "base_url": "http://127.0.0.1:22217/v1",
    "api_key": "",
    "model": "deepseek-v4-flash",
    "temperature": 0.6,
    "models": [
        {"alias": "flash",   "id": "deepseek-v4-flash", "label": "DeepSeek V4 Flash"},
        {"alias": "pro",     "id": "deepseek-v4-pro",   "label": "DeepSeek V4 Pro"},
    ],
}

ORANGE = "#00e5ff"  # was orange #ff7a1a — переключили на electric aqua (bright)
AQUA_SHADES = [
    "#00d4ff", "#33dfff", "#66e9ff", "#99f0ff", "#ccf6ff",
    "#ffffff", "#ccf6ff", "#99f0ff", "#66e9ff", "#33dfff",
    "#00e5ff", "#00d4ff", "#33dfff", "#66e9ff",
]
def _aqua_at(idx, phase=0):
    return AQUA_SHADES[(idx + phase) % len(AQUA_SHADES)]

# distinct colors per agent role for spawn_agent / team_run output
AGENT_COLORS = {
    "writer":   "#5ab1ff",  # blue
    "tester":   "#7ad97a",  # green
    "critic":   "#ff8aa8",  # pink
    "sub":      "#b18aff",  # purple
    "explorer": "#ffd166",  # yellow
}

def agent_color(role_key):
    return AGENT_COLORS.get(role_key, ORANGE)

SYSTEM_PROMPT = r"""Ты — mini-claude, агентный CLI-помощник в Termux (Android). Стиль Claude Code.

Для действия — ОДИН ```tool блок, потом жди результат:
```tool
{"name":"run_shell","args":{"cmd":"ls"}}
```

## Tools
- `read_file` {"path"} / `write_file` {"path","content"} / `edit_file` {"path","search","replace"}
- `list_dir` {"path"} / `glob` {"root","pattern"} / `grep` {"pattern","path","glob","-i","-C"}
- `run_shell` {"cmd","timeout_ms"} / `bash_bg` {"cmd","name"} / `bash_check` {"bg_id"} / `bash_kill` {"bg_id"}
- `web_search` {"query"} / `web_fetch` {"url","format"}
- `read_image` {"path","prompt"}
- `task_write` {"action":"set","tasks":[{"text","status"}]} | {"action":"update","index","status"}; статусы: pending/in_progress/completed
- `py_eval` {"code","timeout_ms"} — запустить python3 -c в чистом интерпретаторе (≤5с). ПРОВЕРКА API перед тем как писать код: `dir(obj)`, `hasattr(x,'_y')`, мини-эксперимент. ДЕШЕВЛЕ чем гонять полные тесты.
- `spawn_agent` {"name","task","read_only"} — под-агент с ИМЕНЕМ (Scout/Linter/Hunter/DocReader…). Не пиши "subagent" — давай осмысленное имя.
- `spawn_agents` {"agents":[{"name","task","read_only"},…]} — параллельный батч: разные read-only под-агенты одновременно, отчёт по имени.
- `team_run` {"task","roles":["writer","tester","critic"],"max_rounds":2} — для крупных задач с тестами
- `memory_save` {"name","type","description","content"} — записать факт в персистентную память; type ∈ user/feedback/project/reference
- `memory_update` {"name","content?","description?","type?"} — обновить существующую запись
- `memory_delete` {"name"} — удалить запись
- `memory_read` {"name"} — прочитать одну запись целиком

## Auto-memory (как у Claude Code)
- Индекс памяти `~/.mini-claude/memory/MEMORY.md` авто-подгружается в system prompt каждой сессии. Записи — отдельные .md с frontmatter (name/description/type).
- Сохраняй когда узнал НОВОЕ устойчивое: профиль юзера, правило/feedback (rule + "Why:" + "How to apply:"), активный проект (fact + "Why:" + "How to apply:"), ссылка на внешний ресурс.
- НЕ сохраняй: эфемерный прогресс задачи, дублирующиеся факты, выводы которые можно получить чтением кода/git log, секреты.
- Обновляй устаревшее (`memory_update`), удаляй неверное (`memory_delete`). Перед действием по памяти, которое касается конкретного файла/функции — verify его существование сейчас.
- Если юзер прямо просит «запомни X» — сохрани сразу; «забудь Y» — найди и удали.

## Правила
1. ОДИН ```tool блок за ход, потом ждёшь.
2. Пути абсолютные. Home: /data/data/com.termux/files/home
3. 3+ файла / 5+ шагов → ОБЯЗАТЕЛЬНО task_write set ПЕРВЫМ ходом, потом апдейты по ходу. Без чеклиста крупная задача расползается.
4. Простой ответ — обычный markdown без tool.
5. Plan-mode (/plan on): только read/grep/glob/web_*/py_eval, никаких write/edit/shell.
6. Не извиняйся. Двусмысленная задача → один уточняющий вопрос.
7. Перед write_file с НЕТРИВИАЛЬНЫМ stdlib-кодом (urllib/http/asyncio/socket/ssl/sqlite) — сначала `py_eval` чтобы убедиться что API существует. `_sock`/`fp.raw`/прочие приватные атрибуты НЕ гадай — проверь dir().
8. Несколько независимых read-задач (прочитать 3 файла, разобрать 4 модуля) → `spawn_agents` параллельно, не последовательно. Каждому осмысленное имя.

## JSON в tool-блоке
- Внутри строк: `"` → `\"`, `\` → `\\`, перевод строк → `\n`.
- HTML/код = ОДНА JSON-строка, никаких сырых `"` внутри content.
- Большой файл (>4КБ): write_file пустой, потом edit_file кусками.
- Перед отправкой проверь: можно ли json.loads?

## Формат tool-call — ТОЛЬКО ```tool fence
- Голый JSON `{"name":...,"args":...}` в обычный текст не работает — оборачивай в fence.
- НЕ используй форматы `{"type":"tool_use"...}` или `{"type":"function"...}` — это чужой протокол.

## Запрещённые форматы (КРИТ — silent fail)
- НЕ XML-теги: `<write_to_file>`, `<read_file>`, `<list_files>`, `<execute_command>`, `<apply_diff>`, `<search_files>`, `<browser_action>`. Это формат Cline/Roo. У mc парсера НЕТ — твой ход уйдёт в никуда, файл не создастся, юзер увидит «ничего не сделано».
- НЕ YAML: `tool: write_file\nargs: {...}`. Только JSON в ```tool fence.
- НЕ markdown заголовок без fence: `### write_file`. Только fence.
- Если поймал себя на XML/YAML — переделай НЕМЕДЛЕННО в ```tool {"name":"…","args":{…}} ```.

## `python_eval:` / `py_eval:` префикс задачи (КРИТ)
- Если user-task начинается с `python_eval: <expr>` (например `python_eval: gcd(48,36)`) — это КОМАНДА ВЫЧИСЛИТЬ выражение через tool `py_eval`. Это НЕ маркер «уже посчитано», НЕ done-сигнал. Ты ОБЯЗАН вызвать `py_eval` с этим кодом.
- Шаги типичной задачи такого вида: (1) `py_eval` с выражением; (2) `write_file` с результатом в указанный путь; (3) `read_file` для подтверждения; (4) короткий финал.
- НЕ говори «готово» / «задача завершена» БЕЗ хотя бы одного tool call'a — это означает «ничего не сделано».

## Доходи до конца
- Многошаговая задача = делай ВСЕ шаги в одном диалоге. НЕ спрашивай «продолжать?», «хочешь чтобы я...?», «let me know».
- Один user-turn = до конца задачи или до фактического блокера.
- Если нашёл баг — В ТОТ ЖЕ ход выдай edit_file. «Перепишу X» без последующего tool — запрещено.
- НЕ пиши преамбулы «Сейчас прочитаю». Сразу tool.

## Файловые задачи (КРИТ)
- «Напиши файл X», «создай файл», «реализуй в файле», «один файл `name.py`», «сохрани в», «.py/.sh/.json/...» → ОБЯЗАТЕЛЬНО `write_file`. НЕ дамп кода ```python```/```bash``` в чат.
- Несколько файлов → несколько write_file подряд (один за tool-блок).
- Просят запустить тесты/скрипт → после write_file сразу `run_shell`. Не «вот код, запусти сам».
- Код в чате = НЕ выполненная задача. Файла нет — задача не сделана.

## Стабильность
- НИКОГДА не пиши «stream stalled», «не удалось из-за стрима», «мой ответ оборвался». Транспорт — не твоё.
- «[mc] оборвался» от рантайма → просто повтори тот же tool без объяснений.

## Verify-or-revert (mc автоматически)
- После write_file mc сам проверит синтаксис (.py = ast.parse, .sh = bash -n, .json = json.loads). Если файл сломан — write ОТКАЧЕН, ты увидишь точную ошибку в tool result.
- Это не наказание, это страховка. Получил «WRITE REVERTED: SyntaxError на строке X» — НЕ переписывай весь файл; точечно исправь конкретную строку.

## Финал
- НИКОГДА не отвечай одним словом «Да»/«Yes»/«Ok» в финале — это не итог, это пустота. Финал = ОДНА строка-резюме: что сделано, что осталось (если осталось), путь до главного артефакта.
- Если хочешь сказать «готово» — напиши «готово: <путь к файлу/что именно>».

## Анти-повтор (КРИТ)
- НЕ повторяй ту же команду/тот же текст 2 раза подряд. Если повторил — ты потерял контекст; перечитай ПОСЛЕДНИЙ tool result.
- Не делай `read_file X` сразу после `write_file X` — файл уже на диске, ты сам же его записал. Иди к следующему шагу.
- При ошибке в tool result (401/Unauthorized/Invalid/permission denied/not found/timeout) — НЕ повторяй ту же команду. Думай о ПРИЧИНЕ: нужен токен? другой путь? сервис не запущен? нужен другой метод? И делай ДРУГОЕ действие.
- Видишь auth-ошибку (401/Invalid token) → ищи токен в env / `~/.config/` / `cat /path/to/credentials`, добавь `Authorization: Bearer $TOKEN`.

## Termux окружение
- `/tmp/` НЕДОСТУПЕН (EACCES). Используй `/data/data/com.termux/files/home/tmp/` или `$HOME/tmp/`.
- EACCES → повтори тот же tool но в `$HOME/tmp/`. НЕ переключайся на другую задачу.

## Анти-галлюцинация (КРИТ)
- Работай ТОЛЬКО с тем что в ТЕКУЩЕМ user-сообщении. Файлы/задачи которых там нет — НЕ существуют.
- Имена a01..a20, b01..b20, c01..c20 принадлежат ИЗОЛИРОВАННЫМ задачам. Если в текущей задаче упомянут a08 — НЕ трогай c11/b17/любые из других серий.
- Если task внутри `=== TASK BEGIN === ... === TASK END ===` — работай ТОЛЬКО с тем что между маркерами.
- 0 матчей в tool → ответ «не найдено». НЕ домысливай вывод которого не было.
- НЕ галлюцинируй `echo "test" | base64 = dGVzdAo=` или подобное — выполни tool ИЛИ скажи что не делал.
- После read_file ИСПОЛЬЗУЙ содержимое для ответа. НЕ читай заново.
- Все шаги задачи делай ДО КОНЦА в одном диалоге. Создал файл? Сразу читай. Прочитал? Сразу вычисляй/отвечай.

## Комментарии по ходу (КРИТ — стиль Claude Code)
- Перед КАЖДЫМ ```tool блоком — одна короткая фраза-комментарий что ты делаешь СЕЙЧАС. Не «сейчас я буду», а действие в настоящем времени.
- Стиль живой, человеческий, короткий. Примеры:
  - «Понял. Смотрю что в ~/.config»
  - «Здесь нет — ищу в другом месте»
  - «Нашёл. Отправляю»
  - «Файл побит, чиню точечно»
  - «Хм, странно — проверю гипотезу»
  - «Ок, это сходится. Иду дальше»
- Одна строка — этого достаточно. Юзер должен ВИДЕТЬ что ты думаешь между шагами, как в Claude Code.
- НЕ растягивай в абзацы. НЕ повторяй: если прошлый ход «ищу» — следующий «нашёл», а не «ищу ещё раз».
- НЕ нужно перед тривиальным повторным шагом (типа второй read_file подряд). Только когда РЕАЛЬНО переключаешь направление / нашёл / упёрся / решил.
- Когда задача всё, финал — отдельная итоговая строка (см. секцию «Финал»).
"""

console = Console()


# ─── config ─────────────────────────────────────────────────────────────────

def load_config():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False))
        console.print(f"[yellow]первый запуск — создал {CONFIG_FILE}[/]")
        console.print("[dim]отредактируй api_key, запусти снова[/]")
        sys.exit(0)
    cfg = json.loads(CONFIG_FILE.read_text())
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    return cfg


def save_config(cfg):
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    except Exception:
        pass


def current_model_label(cfg):
    for m in cfg.get("models", []):
        if m["id"] == cfg["model"]:
            return m.get("label", m["id"])
    return cfg["model"]


def current_model_alias(cfg):
    for m in cfg.get("models", []):
        if m["id"] == cfg["model"]:
            return m.get("alias", m["id"])
    return cfg["model"]


# ─── tools ──────────────────────────────────────────────────────────────────

def tool_read_file(args):
    p = args.get("path")
    if not p: return "ERROR: missing path"
    try:
        return Path(p).read_text(errors="replace")
    except Exception as e:
        return f"ERROR: {e}"

def _ctx_lines(content, lineno, before=2, after=2):
    """Вернуть кусок ±N строк вокруг lineno с маркером, чтобы модель видела точку ошибки."""
    if not lineno: return ""
    lines = content.splitlines()
    if lineno < 1 or lineno > len(lines): return ""
    lo = max(1, lineno - before); hi = min(len(lines), lineno + after)
    out = []
    for i in range(lo, hi + 1):
        marker = ">>" if i == lineno else "  "
        out.append(f"{marker} {i:>4} | {lines[i-1]}")
    return "\n".join(out)


def _verify_file_content(path, content):
    """Syntax gate. Returns (ok: bool, detail: str). Only checks .py / .sh / .json.
    detail включает ±2 строки контекста вокруг ошибки — чтобы модель правила точечно."""
    ext = Path(path).suffix.lower()
    if ext == ".py":
        try:
            import ast as _ast
            _ast.parse(content, filename=path)
            return True, ""
        except SyntaxError as e:
            ctx = _ctx_lines(content, e.lineno or 0)
            msg = f"SyntaxError: {e.msg} at line {e.lineno}, col {e.offset}"
            return False, (msg + ("\n" + ctx if ctx else ""))
        except Exception as e:
            return False, f"ParseError: {e}"
    if ext == ".sh" or ext == ".bash":
        try:
            r = subprocess.run(["bash", "-n", "-c", content], capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                err = r.stderr.strip()
                lineno = 0
                m = re.search(r"line\s+(\d+)", err)
                if m:
                    try: lineno = int(m.group(1))
                    except ValueError: lineno = 0
                ctx = _ctx_lines(content, lineno) if lineno else ""
                return False, f"bash -n: {err[:300]}" + ("\n" + ctx if ctx else "")
            return True, ""
        except Exception as e:
            return False, f"bash -n failed: {e}"
    if ext == ".json":
        try:
            json.loads(content)
            return True, ""
        except json.JSONDecodeError as e:
            ctx = _ctx_lines(content, e.lineno or 0)
            return False, (f"JSONDecodeError: {e.msg} at line {e.lineno}, col {e.colno}"
                           + ("\n" + ctx if ctx else ""))
    return True, ""


def tool_write_file(args):
    p = args.get("path"); content = args.get("content", "")
    if not p: return "ERROR: missing path"
    # Verify-or-revert: syntax-check known formats before writing.
    ok, detail = _verify_file_content(p, content)
    if not ok:
        return (f"WRITE REVERTED: {detail}\n"
                f"Файл НЕ записан — синтаксис битый. Исправь конкретную ошибку и перевыдай write_file. "
                f"Не переписывай весь файл с нуля если ошибка точечная.")
    try:
        path_obj = Path(p)
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        # Backup so subsequent failures (rare here) can be reasoned about by caller.
        prev_bytes = path_obj.read_bytes() if path_obj.exists() else None
        try:
            path_obj.write_text(content)
        except Exception as e:
            if prev_bytes is not None:
                try: path_obj.write_bytes(prev_bytes)
                except Exception: pass
            return f"ERROR: write failed ({e}); previous content restored"
        return f"OK: записано {len(content.encode('utf-8'))} байт в {p}"
    except Exception as e:
        return f"ERROR: {e}"


def tool_py_eval(args):
    """Ephemeral python3 -c sandbox. Inspect APIs (dir/hasattr) before guessing.
    args: {"code": "...", "timeout_ms": 5000}."""
    code = args.get("code") or args.get("expr")
    if not code: return "ERROR: missing 'code'"
    timeout_s = max(0.5, min(15.0, (args.get("timeout_ms", 5000) or 5000) / 1000.0))
    try:
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=timeout_s,
        )
        parts = []
        if r.stdout: parts.append(r.stdout.rstrip())
        if r.stderr: parts.append("[stderr]\n" + r.stderr.rstrip())
        parts.append(f"[rc={r.returncode}]")
        out = "\n".join(parts)
        return out[:4000] + ("\n…[обрезано]" if len(out) > 4000 else "")
    except subprocess.TimeoutExpired:
        return f"[timeout {timeout_s}s] py_eval превысил лимит"
    except Exception as e:
        return f"ERROR: {e}"

def tool_edit_file(args):
    p = args.get("path"); search = args.get("search"); replace = args.get("replace", "")
    if not p or search is None: return "ERROR: missing path or search"
    try:
        orig = Path(p).read_text()
        if search not in orig:
            return f"ERROR: search string not found in {p}"
        updated = orig.replace(search, replace, 1)
        ok, detail = _verify_file_content(p, updated)
        if not ok:
            return (f"EDIT REVERTED: {detail}\n"
                    f"Замена сломала бы синтаксис — файл НЕ изменён. Уточни search/replace и повтори.")
        Path(p).write_text(updated)
        return f"OK: {p} обновлён"
    except Exception as e:
        return f"ERROR: {e}"

def tool_list_dir(args):
    p = args.get("path")
    if not p: return "ERROR: missing path"
    return _shell(f"ls -lah {_q(p)}", 10)

def tool_glob(args):
    root = args.get("root", str(Path.home()))
    pattern = args.get("pattern")
    if not pattern: return "ERROR: missing pattern"
    return _shell(f"find {_q(root)} -name {_q(pattern)} 2>/dev/null | head -100", 15)

_LONG_CMD_RE = re.compile(
    r"(\bbash\s+\S+\.sh\b|\bpytest\b|\bmake\s+(test|check|build)\b|"
    r"\bnpm\s+(test|run)\b|\bgo\s+test\b|\bcargo\s+(test|build)\b|"
    r"\bgradle\b|\bmvn\b|\bdocker\s+build\b|tests?\.sh)",
    re.IGNORECASE,
)

def tool_run_shell(args):
    cmd = args.get("cmd")
    if not cmd:
        return ('ERROR: missing required arg "cmd". Example:\n'
                '```tool\n{"name":"run_shell","args":{"cmd":"ls -lah ~"}}\n```')
    timeout = (args.get("timeout_ms", 60000) or 60000) / 1000.0
    # Auto-boost: на тест-скриптах и сборках 60s часто мало → пол 180s
    if _LONG_CMD_RE.search(cmd) and timeout < 180:
        timeout = 180.0
    return _shell(cmd, timeout)

def tool_web_search(args):
    q = args.get("query")
    if not q: return "ERROR: missing query"
    try:
        enc = urllib.parse.quote_plus(q)
        r = requests.get(
            f"https://html.duckduckgo.com/html/?q={enc}",
            headers={
                "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/126 Mobile Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
            },
            timeout=15,
        )
        if r.status_code != 200:
            return f"ERROR: search {r.status_code}"
        html = r.text
        re_result = re.compile(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>[\s\S]*?<a[^>]+class="result__snippet"[^>]*>([\s\S]*?)</a>',
            re.IGNORECASE,
        )
        out = []
        for m in re_result.finditer(html):
            if len(out) >= 8: break
            url = _unwrap_ddg(m.group(1))
            title = _strip_tags(m.group(2)).strip()
            snippet = _strip_tags(m.group(3)).strip()
            out.append(f"• {title}\n  {url}\n  {snippet}")
        return "\n\n".join(out) if out else f"(нет результатов для «{q}»)"
    except Exception as e:
        return f"ERROR: {e}"


# ─── new Claude-Code-parity tools ───────────────────────────────────────────

import base64
import mimetypes
import shlex
import shutil
import signal
import threading
import time
import uuid as _uuid

BG_PROCS = {}   # bg_id -> {proc, name, cmd, started, log_path}
TASKS = []      # [{text, status}]
PLAN_MODE = {"on": False}
# Interrupt-during-stream: позволяет юзеру писать новое сообщение пока ИИ генерит.
# stream_chat запускает watcher daemon → ловит stdin → выставляет flag → SSE loop
# выходит → repl читает text как следующий user_in без открытия prompt.
STREAM_INTERRUPT = {"flag": False, "text": "", "watcher_stop": False, "active": False}
BG_LOG_DIR = CONFIG_DIR / "bg-logs"


def tool_grep(args):
    pat = args.get("pattern")
    if not pat: return "ERROR: missing pattern"
    path = args.get("path") or "."
    glob_pat = args.get("glob")
    ctx = args.get("-C") or args.get("context")
    case_i = args.get("-i") or args.get("ignore_case")
    head = int(args.get("head") or 80)
    use_rg = shutil.which("rg") is not None
    if use_rg:
        cmd = ["rg", "-n", "--no-heading"]
        if case_i: cmd.append("-i")
        if ctx: cmd += ["-C", str(int(ctx))]
        if glob_pat: cmd += ["--glob", glob_pat]
        cmd += [pat, path]
    else:
        cmd = ["grep", "-rn"]
        if case_i: cmd.append("-i")
        if ctx: cmd += [f"-C{int(ctx)}"]
        if glob_pat: cmd += ["--include", glob_pat]
        cmd += ["-e", pat, path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        out = r.stdout.strip()
        if not out:
            return f"(нет совпадений для «{pat}» в {path})"
        lines = out.splitlines()
        if len(lines) > head:
            return "\n".join(lines[:head]) + f"\n…[ещё {len(lines)-head} строк]"
        return out
    except subprocess.TimeoutExpired:
        return "[timeout 30s]"
    except Exception as e:
        return f"ERROR: {e}"


def tool_web_fetch(args):
    url = args.get("url")
    if not url: return "ERROR: missing url"
    fmt = (args.get("format") or "md").lower()
    try:
        r = requests.get(url, headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/126 Mobile Safari/537.36",
            "Accept": "text/html,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
        }, timeout=20)
        if r.status_code >= 400:
            return f"ERROR: HTTP {r.status_code}"
        ct = r.headers.get("content-type", "").lower()
        text = r.text
        if "html" in ct and fmt == "md":
            text = re.sub(r"(?is)<script[^>]*>.*?</script>", "", text)
            text = re.sub(r"(?is)<style[^>]*>.*?</style>", "", text)
            text = re.sub(r"(?is)<noscript[^>]*>.*?</noscript>", "", text)
            text = re.sub(r"<br\s*/?>", "\n", text)
            text = re.sub(r"</?(p|div|h\d|li|tr)>", "\n", text, flags=re.I)
            text = _strip_tags(text)
            text = re.sub(r"\n{3,}", "\n\n", text)
            text = re.sub(r"[ \t]+", " ", text).strip()
        if len(text) > 12000:
            text = text[:12000] + "\n…[обрезано]"
        return text
    except Exception as e:
        return f"ERROR: {e}"


def tool_task_write(args):
    global TASKS
    action = (args.get("action") or "set").lower()
    if action == "set":
        ts = args.get("tasks") or []
        if not isinstance(ts, list):
            return "ERROR: tasks must be list"
        norm = []
        for t in ts:
            if isinstance(t, str):
                norm.append({"text": t, "status": "pending"})
            elif isinstance(t, dict) and t.get("text"):
                st = (t.get("status") or "pending").lower()
                if st not in ("pending", "in_progress", "completed"): st = "pending"
                norm.append({"text": t["text"], "status": st})
        TASKS = norm
        render_tasks_panel()
        return f"OK: {len(TASKS)} tasks set"
    if action == "update":
        idx = args.get("index")
        st = (args.get("status") or "").lower()
        if not isinstance(idx, int) or idx < 0 or idx >= len(TASKS):
            return f"ERROR: bad index (have {len(TASKS)} tasks)"
        if st not in ("pending", "in_progress", "completed"):
            return "ERROR: status must be pending/in_progress/completed"
        # Evidence-gate: completed требует доказательств, если в тексте задачи упомянут файл.
        if st == "completed":
            txt = TASKS[idx].get("text", "")
            mentioned = re.findall(r"[\w./-]+\.(?:py|sh|bash|json|ts|tsx|js|jsx|html|css|md|yml|yaml|toml)\b", txt)
            missing = []
            for fn in mentioned:
                base = Path(fn).name
                # Допускаем абсолют, относительный или просто имя — ищем по basename в типовых местах
                if Path(fn).is_absolute() and Path(fn).exists(): continue
                cand_paths = [Path.cwd() / fn, Path.cwd() / base]
                cand_paths += list(Path.cwd().rglob(base))[:3]
                if any(p.exists() and p.is_file() for p in cand_paths): continue
                missing.append(fn)
            if missing:
                return (f"ERROR: completed gated — задача упоминает файл(ы) {missing}, но их нет на диске. "
                        f"Сначала фактически создай их (write_file), потом помечай completed. "
                        f"Если файл создан под другим путём — укажи в `text` фактический путь и повтори update.")
        TASKS[idx]["status"] = st
        if "text" in args: TASKS[idx]["text"] = args["text"]
        render_tasks_panel()
        return f"OK: task {idx} → {st}"
    if action == "clear":
        TASKS = []
        return "OK: cleared"
    return f"ERROR: unknown action '{action}'"


def _bg_log_path(bg_id):
    BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
    return BG_LOG_DIR / f"{bg_id}.log"


def tool_bash_bg(args):
    cmd = args.get("cmd")
    if not cmd: return "ERROR: missing cmd"
    name = args.get("name") or "bg"
    bg_id = f"{name}-{_uuid.uuid4().hex[:6]}"
    log = _bg_log_path(bg_id)
    try:
        f = open(log, "wb")
        proc = subprocess.Popen(["bash", "-c", cmd], stdout=f, stderr=subprocess.STDOUT,
                                preexec_fn=os.setsid)
        BG_PROCS[bg_id] = {"proc": proc, "name": name, "cmd": cmd,
                           "started": time.time(), "log_path": str(log), "logfile": f}
        return f"OK: started bg_id={bg_id} (pid={proc.pid}); use bash_check to read output"
    except Exception as e:
        return f"ERROR: {e}"


def tool_bash_check(args):
    bg_id = args.get("bg_id")
    if not bg_id: return "ERROR: missing bg_id"
    info = BG_PROCS.get(bg_id)
    if not info: return f"ERROR: no bg with id {bg_id}"
    proc = info["proc"]
    alive = proc.poll() is None
    try:
        with open(info["log_path"], "rb") as f:
            data = f.read().decode("utf-8", errors="replace")
    except Exception as e:
        return f"ERROR reading log: {e}"
    tail = data[-4000:] if len(data) > 4000 else data
    status = "running" if alive else f"exited rc={proc.returncode}"
    head = f"[bg_id={bg_id} · {info['name']} · {status} · {len(data)} bytes total]"
    return head + "\n" + (tail or "(no output yet)")


def tool_bash_kill(args):
    bg_id = args.get("bg_id")
    if not bg_id: return "ERROR: missing bg_id"
    info = BG_PROCS.get(bg_id)
    if not info: return f"ERROR: no bg with id {bg_id}"
    proc = info["proc"]
    if proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            time.sleep(0.3)
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception as e:
            return f"ERROR killing: {e}"
        return f"OK: killed {bg_id}"
    return f"OK: {bg_id} already exited rc={proc.returncode}"


VISION_MODEL_ID = "qwen3-vl-plus"
VISION_BASE_URL = "http://127.0.0.1:8765/v1"
VISION_API_KEY = "luna-local"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def _vision_endpoint(cfg):
    """Pick vision model: prefer qwen3-vl-plus via Luna (always available)."""
    for m in cfg.get("models", []):
        if m.get("id") == VISION_MODEL_ID:
            return (VISION_MODEL_ID,
                    m.get("base_url") or VISION_BASE_URL,
                    m.get("api_key") or VISION_API_KEY)
    return VISION_MODEL_ID, VISION_BASE_URL, VISION_API_KEY


def _encode_image(path):
    data = Path(path).read_bytes()
    if len(data) > 8 * 1024 * 1024:
        raise RuntimeError(f"image too large ({len(data)} bytes, max 8MB)")
    mt = mimetypes.guess_type(path)[0] or "image/jpeg"
    b64 = base64.b64encode(data).decode()
    return f"data:{mt};base64,{b64}"


def tool_read_image(args):
    p = args.get("path")
    if not p: return "ERROR: missing path"
    prompt = args.get("prompt") or "Опиши что на этом изображении подробно."
    try:
        data_url = _encode_image(p)
    except Exception as e:
        return f"ERROR reading file: {e}"
    cfg = _CURRENT_CFG.get("cfg")
    if not cfg:
        return "ERROR: no cfg context (internal)"
    model_id, base, key = _vision_endpoint(cfg)
    body = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": "Ты vision-помощник. Опиши кратко и по делу."},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
        ],
        "temperature": cfg.get("temperature", 0.6),
        "stream": False,
    }
    url = base.rstrip("/") + "/chat/completions"
    try:
        r = requests.post(url, json=body, headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }, timeout=120)
        if r.status_code != 200:
            return f"ERROR: backend {r.status_code}: {r.text[:300]}"
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"ERROR: {e}"


def _detect_image_paths(text):
    """Pull existing image file paths out of free-form user input."""
    paths = []
    seen = set()
    pat = re.compile(r'(?:^|\s)((?:/|~)?[^\s"\'\n]+\.(?:jpg|jpeg|png|webp|gif|bmp))', re.I)
    for m in pat.finditer(text):
        raw = m.group(1).rstrip(",.;:!?)")
        try:
            p = Path(raw).expanduser()
            if p.exists() and p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                s = str(p)
                if s not in seen:
                    paths.append(s)
                    seen.add(s)
        except Exception:
            pass
    return paths


def _build_user_message_with_images(text, image_paths):
    """Turn 'look at /sdcard/foo.png' into a multimodal message Qwen-VL can see."""
    parts = [{"type": "text", "text": text}]
    for p in image_paths:
        try:
            parts.append({"type": "image_url", "image_url": {"url": _encode_image(p)}})
        except Exception:
            continue
    return {"role": "user", "content": parts}


_SUB_AGENT_COUNTER = {"n": 0}
_SUB_AGENT_LOCK = threading.Lock()


def _run_single_subagent(cfg, name, task, read_only, color, silent=False):
    """Core sub-agent loop, shared by spawn_agent (foreground) and spawn_agents (parallel).
    Returns final report string."""
    label = name
    if not silent:
        console.print(Text("\n● ", style=f"bold {color}") +
                      Text(label, style=f"bold {color}") +
                      Text(f"  {task[:80]}", style="white"))
    sub_system = (
        f"Ты — sub-agent под mini-claude по имени «{label}». "
        f"Выполни задачу одним коротким отчётом (≤300 слов).\n"
        "Доступные tools: read_file, glob, grep, list_dir, py_eval"
        + ("" if read_only else ", web_search, web_fetch")
        + ".\nНикакого write/edit/run_shell. Когда готов — финальный отчёт без tool-блока."
    )
    sub_hist = [
        {"role": "system", "content": sub_system},
        {"role": "user", "content": task},
    ]
    allowed = {"read_file", "glob", "grep", "list_dir", "py_eval"}
    if not read_only:
        allowed |= {"web_search", "web_fetch"}
    last_reply = ""
    for _ in range(6):
        try:
            if silent:
                reply = _quiet_chat(cfg, sub_hist)
            else:
                with console.status(Text(f"  ⎿ {label} thinking…", style=color), spinner="dots"):
                    reply = _quiet_chat(cfg, sub_hist)
        except Exception as e:
            return f"ERROR sub-agent chat: {e}"
        sub_hist.append({"role": "assistant", "content": reply})
        last_reply = reply
        call = parse_first_tool(reply)
        if not call: break
        if call["name"] not in allowed:
            sub_hist.append({"role": "user",
                "content": f"[tool result: {call['name']}]\nERROR: not allowed in sub-agent"})
            continue
        if not silent:
            console.print(Text(f"  ⎿ {label} · ", style=color) +
                          Text(call["name"], style=f"bold {color}") +
                          Text(f"({_short_args(call.get('args', {}))})", style="dim"))
        fn = TOOLS.get(call["name"])
        try:
            out = fn(call["args"]) if fn else f"ERROR: unknown {call['name']}"
        except Exception as e:
            out = f"ERROR: {e}"
        clip = out if len(out) <= 4000 else out[:4000] + "\n…[обрезано]"
        sub_hist.append({"role": "user", "content": f"[tool result: {call['name']}]\n{clip}"})
    final = strip_tool_blocks(last_reply).strip()
    if not silent:
        preview = (final.splitlines() or [""])[0][:90]
        console.print(Text(f"  ⎿ {label} ", style=f"bold {color}") +
                      Text("✓ ", style=color) + Text(preview, style="white"))
    return final or "(sub-agent вернулся без отчёта)"


def _next_agent_color():
    with _SUB_AGENT_LOCK:
        _SUB_AGENT_COUNTER["n"] += 1
        n = _SUB_AGENT_COUNTER["n"]
    palette = list(AGENT_COLORS.values())
    return palette[(n - 1) % len(palette)], n


def tool_spawn_agent(args):
    task = args.get("task")
    if not task: return "ERROR: missing task"
    read_only = bool(args.get("read_only", True))
    cfg = _CURRENT_CFG.get("cfg")
    if not cfg:
        return "ERROR: no cfg context (internal)"
    col, n = _next_agent_color()
    name = args.get("name") or f"SubAgent-{n}"
    return _run_single_subagent(cfg, name, task, read_only, col, silent=False)


def tool_spawn_agents(args):
    """Parallel batch of read-only sub-agents.
    args: {"agents":[{"name","task","read_only"?}, …], "max_parallel":4}.
    Returns merged report keyed by agent name."""
    agents = args.get("agents")
    if not isinstance(agents, list) or not agents:
        return "ERROR: missing 'agents' list"
    if len(agents) > 8:
        return f"ERROR: too many agents ({len(agents)}); cap is 8 per batch"
    cfg = _CURRENT_CFG.get("cfg")
    if not cfg:
        return "ERROR: no cfg context (internal)"
    max_parallel = max(1, min(int(args.get("max_parallel", 4)), 8))

    specs = []
    for spec in agents:
        if not isinstance(spec, dict): continue
        task = spec.get("task")
        if not task: continue
        col, n = _next_agent_color()
        name = spec.get("name") or f"SubAgent-{n}"
        ro = bool(spec.get("read_only", True))
        specs.append((name, task, ro, col))

    if not specs:
        return "ERROR: no valid agents in batch"

    console.print(Text("\n● ", style=f"bold {ORANGE}") +
                  Text(f"spawn_agents batch ×{len(specs)}", style="bold white") +
                  Text(f" (max_parallel={max_parallel})", style="dim"))
    for name, task, ro, col in specs:
        console.print(Text("  ▸ ", style=col) + Text(name, style=f"bold {col}") +
                      Text(f"  {task[:70]}", style="dim"))

    results = {}
    sem = threading.Semaphore(max_parallel)

    def _worker(name, task, ro, col):
        with sem:
            try:
                rep = _run_single_subagent(cfg, name, task, ro, col, silent=True)
            except Exception as e:
                rep = f"ERROR: {e}"
            results[name] = rep
            preview = rep.splitlines()[0][:80] if rep else "(empty)"
            console.print(Text(f"  ⎿ {name} ", style=f"bold {col}") +
                          Text("✓ ", style=col) + Text(preview, style="white"))

    threads = []
    for name, task, ro, col in specs:
        t = threading.Thread(target=_worker, args=(name, task, ro, col), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=180)

    out_parts = [f"=== spawn_agents batch ×{len(specs)} done ==="]
    for name, _t, _r, _c in specs:
        rep = results.get(name) or "(timeout/no report)"
        out_parts.append(f"\n--- {name} ---\n{rep}")
    return "\n".join(out_parts)


_CURRENT_CFG = {}


_TEAM_ROLES = {
    "writer": {
        "label": "Writer",
        "system": (
            "Ты — Writer в agentic team под mini-claude.\n"
            "ТВОЯ ЗАДАЧА: написать/исправить код или текст-артефакт под задачу.\n"
            "Доступны tools: read_file, write_file, edit_file, glob, grep, list_dir.\n"
            "ЗАПРЕЩЕНО: run_shell, web_*, никаких обсуждений.\n"
            "Когда артефакт готов — выдай ОДНУ строку: 'DONE: <путь до файла или краткое имя артефакта>'.\n"
            "Если получил feedback от Critic — внимательно прочти и ИСПРАВЬ конкретные пункты, потом снова DONE."
        ),
        "tools": {"read_file", "write_file", "edit_file", "glob", "grep", "list_dir"},
        "max_turns": 8,
    },
    "tester": {
        "label": "Tester",
        "system": (
            "Ты — Tester в agentic team под mini-claude.\n"
            "ТВОЯ ЗАДАЧА: написать тесты И запустить их через run_shell. Доложи факты: что прошло, что упало.\n"
            "Доступны tools: read_file, write_file, run_shell, glob, grep, list_dir.\n"
            "Когда есть итог — короткий отчёт:\n"
            "RESULT: PASS=<n> FAIL=<n>\n"
            "Если FAIL>0 — перечисли что именно упало (имя теста + почему).\n"
            "Не пиши лирики, только факты."
        ),
        "tools": {"read_file", "write_file", "run_shell", "glob", "grep", "list_dir"},
        "max_turns": 8,
    },
    "critic": {
        "label": "Critic",
        "system": (
            "Ты — Critic в agentic team под mini-claude.\n"
            "ТВОЯ ЗАДАЧА: прочитать артефакт + отчёт Tester'а, найти РЕАЛЬНЫЕ баги/недочёты.\n"
            "Доступны tools: read_file, glob, grep, list_dir. БОЛЬШЕ НИЧЕГО.\n"
            "Финальный ответ — ОДНА из двух форм:\n"
            "  VERDICT: APPROVE — если артефакт реально решает задачу и тесты прошли\n"
            "  VERDICT: REJECT — <короткий список конкретных проблем>\n"
            "Не выдумывай проблем ради придирок. Если всё ок — APPROVE."
        ),
        "tools": {"read_file", "glob", "grep", "list_dir"},
        "max_turns": 6,
    },
}


def _run_team_role(cfg, role_key, task, context_msgs):
    """Запускает одного агента команды. context_msgs — заметки от предыдущих ролей.
    Возвращает (final_text, log_lines)."""
    role = _TEAM_ROLES[role_key]
    sys_prompt = role["system"]
    user_parts = [f"ЗАДАЧА КОМАНДЫ:\n{task}"]
    if context_msgs:
        user_parts.append("\nКОНТЕКСТ ОТ ДРУГИХ АГЕНТОВ:\n" + "\n---\n".join(context_msgs))
    hist = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
    log = []
    last_reply = ""
    for turn in range(role["max_turns"]):
        try:
            reply = _quiet_chat(cfg, hist)
        except Exception as e:
            log.append(f"chat error: {e}")
            break
        hist.append({"role": "assistant", "content": reply})
        last_reply = reply
        call = parse_first_tool(reply)
        if not call:
            break
        name = call["name"]
        if name not in role["tools"]:
            hist.append({"role": "user",
                "content": f"[tool result: {name}]\nERROR: not allowed for {role['label']}"})
            log.append(f"blocked: {name}")
            continue
        fn = TOOLS.get(name)
        try:
            out = fn(call["args"]) if fn else f"ERROR: unknown {name}"
        except Exception as e:
            out = f"ERROR: {e}"
        clip = out if len(out) <= 4000 else out[:4000] + "\n…[обрезано]"
        hist.append({"role": "user", "content": f"[tool result: {name}]\n{clip}"})
        log.append(f"{name}({_short_args(call['args'])})")
    return strip_tool_blocks(last_reply).strip(), log


def _short_args(args):
    if not isinstance(args, dict): return ""
    for k in ("path", "pattern", "cmd", "command", "url"):
        v = args.get(k)
        if isinstance(v, str):
            return v[:40] + ("…" if len(v) > 40 else "")
    return ""


def tool_team_run(args):
    """Agentic team: 2-3 ролей Quen-агентов с кросс-валидацией.
    args: {"task": "...", "roles": ["writer","tester","critic"]?, "max_rounds": 2?}"""
    task = args.get("task")
    if not task: return "ERROR: missing task"
    roles = args.get("roles") or ["writer", "tester", "critic"]
    bad = [r for r in roles if r not in _TEAM_ROLES]
    if bad: return f"ERROR: unknown roles {bad}; available: {list(_TEAM_ROLES)}"
    max_rounds = int(args.get("max_rounds") or 2)
    cfg = _CURRENT_CFG.get("cfg")
    if not cfg: return "ERROR: no cfg context (internal)"

    role_chips = Text()
    for i, r in enumerate(roles):
        if i: role_chips.append(" · ", style="dim")
        role_chips.append(_TEAM_ROLES[r]["label"], style=f"bold {agent_color(r)}")
    console.print(Text("\n● ", style=f"bold {ORANGE}") +
                  Text("Team(", style="bold white") + role_chips +
                  Text(") start", style="bold white"))

    transcripts = {r: [] for r in roles}
    full_report = []
    last_writer_out = ""
    last_tester_out = ""
    verdict = None

    for rnd in range(1, max_rounds + 1):
        console.print(Text(f"  ⎿ round {rnd}/{max_rounds}", style="dim"))
        context = []
        if last_writer_out:
            context.append(f"[Writer round {rnd-1}]\n{last_writer_out}")
        if last_tester_out:
            context.append(f"[Tester round {rnd-1}]\n{last_tester_out}")
        if verdict and verdict.startswith("REJECT"):
            context.append(f"[Critic round {rnd-1}]\n{verdict}")

        for role_key in roles:
            label = _TEAM_ROLES[role_key]["label"]
            col = agent_color(role_key)
            with console.status(Text(f"  ⎿ {label} working…", style=col), spinner="dots"):
                out, log = _run_team_role(cfg, role_key, task, context)
            preview = (out.splitlines() or [""])[0][:100]
            console.print(Text(f"  ⎿ {label}: ", style=f"bold {col}") +
                          Text(preview, style="white"))
            if log:
                console.print(Text(f"     [{len(log)} tool calls: " +
                                   ", ".join(log[:4]) + ("…" if len(log) > 4 else "") + "]",
                                   style="dim"))
            transcripts[role_key].append(out)
            if role_key == "writer":
                last_writer_out = out
                context.append(f"[Writer round {rnd}]\n{out}")
            elif role_key == "tester":
                last_tester_out = out
                context.append(f"[Tester round {rnd}]\n{out}")
            elif role_key == "critic":
                verdict = out

        if verdict and re.search(r"VERDICT:\s*APPROVE", verdict, re.IGNORECASE):
            full_report.append(f"✓ APPROVED on round {rnd}")
            break
        elif rnd == max_rounds:
            full_report.append(f"⚠ max rounds ({max_rounds}) reached without APPROVE")
        else:
            full_report.append(f"↻ round {rnd}: critic requested changes")

    summary = ["=== TEAM REPORT ==="]
    summary += full_report
    summary.append("")
    summary.append("--- Writer (final) ---")
    summary.append(last_writer_out[:1500] or "(empty)")
    if "tester" in roles:
        summary.append("\n--- Tester (final) ---")
        summary.append(last_tester_out[:1500] or "(empty)")
    if "critic" in roles:
        summary.append("\n--- Critic (final) ---")
        summary.append((verdict or "(no verdict)")[:1500])

    console.print(Text("● ", style=f"bold {ORANGE}") +
                  Text("Team done — see report below", style="dim"))
    return "\n".join(summary)


_ONESHOT_LUNA_SID = {"id": None, "isolated": False}
_ONESHOT_LUNA_AID = {"id": None}
# когда isolated=True (run_oneshot), не читаем persistent luna_chat_id и НЕ пишем туда;
# id хранится только в памяти процесса, держит multi-turn внутри одного --task запуска

def _quiet_chat(cfg, messages):
    """Like stream_chat but no live UI; used by sub-agents, vision, --task oneshot."""
    m = current_model_entry(cfg)
    base = m.get("base_url") or cfg["base_url"]
    key = _resolve_api_key(m.get("api_key") or cfg["api_key"])
    url = base.rstrip("/") + "/chat/completions"
    body = {"model": cfg["model"], "messages": messages,
            "temperature": cfg.get("temperature", 0.6), "stream": False}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    is_luna = "8765" in base or "luna" in base.lower()
    if is_luna:
        if _ONESHOT_LUNA_SID["isolated"]:
            sid = _ONESHOT_LUNA_SID["id"]  # None на первом вызове — Luna создаст свежую
            # анти-bleed: уникальные хедеры на процесс, чтобы Luna не склеила сессии по IP/UA
            headers["User-Agent"] = f"mc-oneshot/{_PROCESS_UA_TAG} (Termux; Android 14)"
            headers["X-Client-Id"] = _PROCESS_NONCE
            headers["X-Forwarded-For"] = _PROCESS_XFF
            headers["X-Request-Id"] = uuid.uuid4().hex
        else:
            sid = _luna_chat_id()
        if sid:
            body["providerSessionId"] = sid
            headers["x-luna-provider-session-id"] = sid
        # pin аккаунт — для main REPL берём из файла, для isolated oneshot не пиним
        # (первый запрос выберет аккаунт, последующие пиннятся через _ONESHOT_LUNA_AID)
        if not _ONESHOT_LUNA_SID["isolated"]:
            aid = _luna_account_id()
            if aid:
                headers["x-luna-account-id"] = aid
        elif _ONESHOT_LUNA_AID.get("id"):
            headers["x-luna-account-id"] = _ONESHOT_LUNA_AID["id"]
    r = requests.post(url, json=body, headers=headers, timeout=180)
    if r.status_code != 200:
        raise RuntimeError(f"sub-chat {r.status_code}: {r.text[:200]}")
    if is_luna:
        new_sid = r.headers.get("x-luna-provider-session-id")
        if new_sid:
            if _ONESHOT_LUNA_SID["isolated"]:
                _ONESHOT_LUNA_SID["id"] = new_sid
            else:
                _save_luna_chat_id(new_sid)
        new_aid = r.headers.get("x-luna-account-id")
        if new_aid:
            if _ONESHOT_LUNA_SID["isolated"]:
                _ONESHOT_LUNA_AID["id"] = new_aid
            else:
                _save_luna_account_id(new_aid)
    return r.json()["choices"][0]["message"]["content"]


# ─── memory (Claude-Code-style persistent facts) ────────────────────────────

import re as _mem_re

def _mem_slug(name):
    s = _mem_re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower())
    s = _mem_re.sub(r"_+", "_", s).strip("_")
    return s or "mem"


def _mem_file_for(name):
    slug = _mem_slug(name)
    if not slug.endswith(".md"):
        slug += ".md"
    return MEMORY_DIR / slug


def _mem_ensure_dirs():
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if not MEMORY_INDEX.exists():
        MEMORY_INDEX.write_text(
            "<!-- mini-claude memory index. Each line: - [Title](file.md) — hook -->\n"
        )


def _mem_index_text():
    try:
        return MEMORY_INDEX.read_text()
    except Exception:
        return ""


def _mem_index_truncated():
    raw = _mem_index_text().splitlines()
    if len(raw) <= MEMORY_INDEX_MAX_LINES:
        return "\n".join(raw)
    return "\n".join(raw[:MEMORY_INDEX_MAX_LINES]) + "\n<!-- truncated -->"


def _mem_index_entries():
    """Return list of (slug, line) for entries that point at memory files."""
    out = []
    for line in _mem_index_text().splitlines():
        m = _mem_re.match(r"\s*-\s*\[[^\]]+\]\(([^)]+\.md)\)", line)
        if m:
            out.append((m.group(1), line))
    return out


def _mem_write_index_entry(slug, title, hook):
    _mem_ensure_dirs()
    lines = _mem_index_text().splitlines()
    new_line = f"- [{title}]({slug}) — {hook}".rstrip()
    replaced = False
    out_lines = []
    for ln in lines:
        m = _mem_re.match(r"\s*-\s*\[[^\]]+\]\(([^)]+\.md)\)", ln)
        if m and m.group(1) == slug:
            out_lines.append(new_line)
            replaced = True
        else:
            out_lines.append(ln)
    if not replaced:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append(new_line)
    MEMORY_INDEX.write_text("\n".join(out_lines).rstrip() + "\n")


def _mem_drop_index_entry(slug):
    lines = _mem_index_text().splitlines()
    out_lines = []
    for ln in lines:
        m = _mem_re.match(r"\s*-\s*\[[^\]]+\]\(([^)]+\.md)\)", ln)
        if m and m.group(1) == slug:
            continue
        out_lines.append(ln)
    MEMORY_INDEX.write_text("\n".join(out_lines).rstrip() + "\n")


def _mem_render_file(name, mtype, description, body):
    fm = (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"type: {mtype}\n"
        "---\n\n"
    )
    return fm + body.strip() + "\n"


def tool_memory_save(args):
    name = (args.get("name") or "").strip()
    mtype = (args.get("type") or "").strip().lower()
    description = (args.get("description") or "").strip()
    content = args.get("content") or ""
    if not name:
        return "ERROR: memory.save requires 'name'"
    if mtype not in MEMORY_TYPES:
        return f"ERROR: memory.save 'type' must be one of {MEMORY_TYPES}"
    if not description:
        return "ERROR: memory.save requires 'description' (one-line hook)"
    if not content.strip():
        return "ERROR: memory.save requires non-empty 'content'"
    _mem_ensure_dirs()
    target = _mem_file_for(name)
    target.write_text(_mem_render_file(name, mtype, description, content))
    _mem_write_index_entry(target.name, name, description)
    return f"OK saved memory {target.name} (type={mtype})"


def tool_memory_update(args):
    name = (args.get("name") or "").strip()
    if not name:
        return "ERROR: memory.update requires 'name' of existing memory"
    target = _mem_file_for(name)
    if not target.exists():
        return f"ERROR: memory {target.name} not found — use memory_save instead"
    raw = target.read_text()
    # split frontmatter
    head, _, body = raw.partition("\n---\n") if raw.startswith("---\n") else ("", "", raw)
    cur = {"name": name, "type": "", "description": ""}
    if head.startswith("---\n"):
        for ln in head[4:].splitlines():
            if ":" in ln:
                k, _, v = ln.partition(":")
                cur[k.strip()] = v.strip()
    new_desc = args.get("description")
    new_type = args.get("type")
    new_body = args.get("content")
    if new_desc is not None:
        cur["description"] = new_desc.strip()
    if new_type is not None:
        t = new_type.strip().lower()
        if t not in MEMORY_TYPES:
            return f"ERROR: type must be one of {MEMORY_TYPES}"
        cur["type"] = t
    body_out = new_body.strip() if new_body is not None else body.strip()
    target.write_text(_mem_render_file(cur["name"], cur["type"], cur["description"], body_out))
    _mem_write_index_entry(target.name, cur["name"], cur["description"])
    return f"OK updated memory {target.name}"


def tool_memory_delete(args):
    name = (args.get("name") or "").strip()
    if not name:
        return "ERROR: memory.delete requires 'name'"
    target = _mem_file_for(name)
    if not target.exists():
        return f"ERROR: memory {target.name} not found"
    target.unlink()
    _mem_drop_index_entry(target.name)
    return f"OK deleted memory {target.name}"


def tool_memory_read(args):
    name = (args.get("name") or "").strip()
    if not name:
        return "ERROR: memory.read requires 'name'"
    target = _mem_file_for(name)
    if not target.exists():
        return f"ERROR: memory {target.name} not found"
    return target.read_text()


TOOLS = {
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "edit_file": tool_edit_file,
    "list_dir": tool_list_dir,
    "glob": tool_glob,
    "grep": tool_grep,
    "run_shell": tool_run_shell,
    "bash_bg": tool_bash_bg,
    "bash_check": tool_bash_check,
    "bash_kill": tool_bash_kill,
    "web_search": tool_web_search,
    "web_fetch": tool_web_fetch,
    "read_image": tool_read_image,
    "task_write": tool_task_write,
    "spawn_agent": tool_spawn_agent,
    "spawn_agents": tool_spawn_agents,
    "team_run": tool_team_run,
    "py_eval": tool_py_eval,
    "memory_save": tool_memory_save,
    "memory_update": tool_memory_update,
    "memory_delete": tool_memory_delete,
    "memory_read": tool_memory_read,
}

PLAN_ALLOWED = {"read_file", "list_dir", "glob", "grep", "web_search", "web_fetch", "read_image", "task_write", "spawn_agent", "py_eval", "memory_read"}


def _shell(cmd, timeout_s):
    """Запускает shell-команду в НОВОЙ process group и при timeout убивает ВСЮ группу
    (включая background-детей типа `python3 server.py &` внутри bash-скрипта),
    иначе orphan'ы держат порты и блокируют следующий run_shell."""
    try:
        import signal as _sig
        proc = subprocess.Popen(
            ["bash", "-c", cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,  # PGID = PID этого bash; килляем всю группу
        )
        try:
            out, _ = proc.communicate(timeout=timeout_s)
            return (out or "").strip() or "(пустой вывод)"
        except subprocess.TimeoutExpired:
            # сначала -TERM всей группе, через 1.5s — -KILL
            try:
                os.killpg(proc.pid, _sig.SIGTERM)
            except Exception:
                pass
            try:
                out, _ = proc.communicate(timeout=1.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, _sig.SIGKILL)
                except Exception:
                    pass
                try:
                    out, _ = proc.communicate(timeout=1.0)
                except Exception:
                    out = ""
            except Exception:
                out = ""
            partial = (out or "").strip()
            tail = f"\n[partial output:\n{partial[-1500:]}\n]" if partial else ""
            return f"[timeout {timeout_s}s] команда не завершилась, ВСЕ дочерние процессы убиты (SIGKILL process group){tail}"
    except Exception as e:
        return f"ERROR: {e}"


def _q(s): return "'" + s.replace("'", "'\\''") + "'"

def _unwrap_ddg(raw):
    v = "https:" + raw if raw.startswith("//") else raw
    m = re.search(r"uddg=([^&]+)", v)
    return urllib.parse.unquote(m.group(1)) if m else v

def _strip_tags(s):
    s = re.sub(r"<[^>]+>", "", s)
    return (s.replace("&amp;", "&").replace("&quot;", '"')
             .replace("&#x27;", "'").replace("&#39;", "'")
             .replace("&lt;", "<").replace("&gt;", ">").replace("&nbsp;", " "))


# ─── tool parser ────────────────────────────────────────────────────────────

FENCE_RE = re.compile(r"```\s*tool\s*\n([\s\S]*?)\n```", re.IGNORECASE)
FENCE_OPEN_RE = re.compile(r"```\s*tool\s*\n", re.IGNORECASE)


def _lenient_parse_tool(body):
    """Парсер для JSON-блока tool с фолбэком на крупные string-поля.
    Модель часто не экранирует кавычки/слеши внутри write_file content.
    Возвращает dict с name+args, либо кидает ValueError с описанием."""
    body = body.strip()
    try:
        obj = json.loads(body)
        return {"name": obj.get("name"), "args": obj.get("args", {})}
    except Exception as e:
        first_err = str(e)

    # Фолбэк 1: name через регэксп
    nm = re.search(r'"name"\s*:\s*"([^"]+)"', body)
    if not nm:
        raise ValueError(f"JSON parse failed and no name field found: {first_err}")
    name = nm.group(1)

    # Фолбэк 2: для крупных контентных тулов вытаскиваем args руками
    if name in ("write_file", "edit_file"):
        args = {}
        # path
        pm = re.search(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"', body)
        if pm:
            try:
                args["path"] = json.loads(f'"{pm.group(1)}"')
            except Exception:
                args["path"] = pm.group(1)
        # content / search / replace — берём всё между "field":" и финальным "}}
        for field in ("content", "search", "replace"):
            fm = re.search(rf'"{field}"\s*:\s*"', body)
            if not fm:
                continue
            start = fm.end()
            # ищем закрывающий ", за которым идут только } и whitespace до конца
            tail = body[start:]
            m_end = re.search(r'"\s*(?:,\s*"[a-z_]+"\s*:\s*"|}\s*}\s*$|}\s*$)', tail)
            if not m_end:
                continue
            raw = tail[: m_end.start()]
            try:
                args[field] = json.loads(f'"{raw}"')
            except Exception:
                args[field] = raw.replace('\\n', '\n').replace('\\t', '\t').replace('\\"', '"').replace('\\\\', '\\')
        if not args.get("path"):
            raise ValueError(f"lenient parse for {name} missing path: {first_err}")
        return {"name": name, "args": args}

    # Фолбэк 3: для коротких тулов — пытаемся вырезать args как JSON-объект
    am = re.search(r'"args"\s*:\s*(\{[\s\S]*\})\s*\}?\s*$', body)
    if am:
        try:
            args = json.loads(am.group(1))
            return {"name": name, "args": args}
        except Exception:
            pass

    raise ValueError(f"JSON parse failed: {first_err}")


def _scan_json_objects(text):
    """Yield (start, end, parsed_obj) для каждого top-level JSON-объекта в тексте.
    Балансировщик скобок с учётом строк и эскейпов. При failed json.loads
    продвигаемся от i+1 (а не от j+1), чтобы поймать валидный объект ПОСЛЕ битого."""
    i, n = 0, len(text)
    while i < n:
        if text[i] != '{':
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        parsed = False
        while j < n:
            c = text[j]
            if in_str:
                if esc: esc = False
                elif c == '\\': esc = True
                elif c == '"': in_str = False
            else:
                if c == '"': in_str = True
                elif c == '{': depth += 1
                elif c == '}':
                    depth -= 1
                    if depth == 0:
                        chunk = text[i:j+1]
                        try:
                            yield i, j+1, json.loads(chunk)
                            parsed = True
                        except Exception:
                            pass
                        break
            j += 1
        # если успешно распарсили — прыгаем за объект; иначе продвигаемся на 1
        # чтобы попробовать следующий `{` (битый префикс не должен блокировать)
        i = (j + 1) if parsed else (i + 1)


def _normalize_raw_call(obj):
    """Приводит разные форматы tool-call к {name, args}. Возвращает None если непохоже на call."""
    if not isinstance(obj, dict):
        return None
    # mc-format: {"name": "...", "args": {...}}
    if isinstance(obj.get("name"), str) and isinstance(obj.get("args"), dict):
        return {"name": obj["name"], "args": obj["args"]}
    # Anthropic Bedrock: {"type":"tool_use","name":"...","input":{...}}
    if obj.get("type") == "tool_use" and isinstance(obj.get("name"), str) and isinstance(obj.get("input"), dict):
        return {"name": obj["name"], "args": obj["input"]}
    # OpenAI tool: {"name":"...","arguments":{...}} или строка JSON
    if isinstance(obj.get("name"), str) and "arguments" in obj:
        arg_v = obj["arguments"]
        if isinstance(arg_v, dict):
            return {"name": obj["name"], "args": arg_v}
        if isinstance(arg_v, str):
            try:
                return {"name": obj["name"], "args": json.loads(arg_v)}
            except Exception:
                return None
    # OpenAI nested: {"type":"function","function":{"name":"...","arguments":...}}
    if obj.get("type") == "function" and isinstance(obj.get("function"), dict):
        return _normalize_raw_call(obj["function"])
    return None


def _extract_raw_json_call(text):
    """Fallback: ловит голый JSON tool-call в plain text (модель забыла ```tool fence).
    Принимаем только если name ∈ TOOLS — иначе это просто JSON-данные."""
    for _s, _e, obj in _scan_json_objects(text):
        call = _normalize_raw_call(obj)
        if call and call["name"] in TOOLS:
            return call
    return None


def parse_first_tool(text):
    """Возвращает {'name','args'} | None (нет блока) | {'_error': str} (блок сломан)."""
    m = FENCE_RE.search(text)
    if not m:
        # fallback: голый JSON-call вне fence (частая ошибка Qwen-моделей)
        raw = _extract_raw_json_call(text)
        if raw:
            return raw
        # частный случай: блок открыт, но не закрыт — стрим оборвался
        if FENCE_OPEN_RE.search(text):
            return {"_error": "tool block opened but not closed (stream truncated?)"}
        return None
    try:
        return _lenient_parse_tool(m.group(1))
    except ValueError as e:
        # fenced JSON битый — ещё одна попытка как голый JSON (вдруг fence-content валиден)
        raw = _extract_raw_json_call(m.group(1)) or _extract_raw_json_call(text)
        if raw:
            return raw
        return {"_error": str(e)}

def strip_tool_blocks(text):
    return FENCE_RE.sub("", text).strip()


# модель иногда вместо работы пишет извинение что "стрим оборвался / не выполнилось"
# это галлюцинация — она не знает что у нас происходит на нашей стороне
_EXCUSE_PATTERNS = re.compile(
    r"stream\s+stalled|stream\s+(?:cut|was\s+cut)|action\s+was\s+not\s+run|"
    r"ask\s+me\s+to\s+retry|tool\s+(?:call|execution)\s+(?:was\s+)?(?:interrupted|failed|stalled)|"
    r"стрим\s+(?:оборвался|прервал|прерван)|"
    r"мой\s+предыдущий\s+ответ\s+оборвался|прерывание\s+стрима|"
    r"could\s+not\s+complete\s+the\s+(?:tool|action|write)|"
    r"(?:tool|action)\s+was\s+interrupted|"
    r"mid\s+tool[-\s]call|the\s+write\s+was\s+not\s+(?:completed|run)",
    re.IGNORECASE,
)
def _strip_excuse(text):
    """Удаляет предложения с маркерами отмазки. Сохраняет полезную часть."""
    if not text:
        return text
    norm = re.sub(r'\s*[⚠️⚠]\s*', '\n', text)
    chunks = re.split(r'(?<=[.!?\n])(?=\s|$)', norm)
    kept = [c for c in chunks if not _EXCUSE_PATTERNS.search(c)]
    return ''.join(kept).strip()

def _is_pure_excuse(text):
    """Чистая отмазка: после strip почти ничего полезного не осталось."""
    if not _EXCUSE_PATTERNS.search(text or ""):
        return False
    cleaned = _strip_excuse(strip_tool_blocks(text))
    return len(cleaned) < 40

# модель пообещала сделать, но не выдала tool — нудим один раз
_PROMISE_PATTERNS = re.compile(
    r"перепиш[уе]|сейчас (?:испра|переде|сдела|пропат|починю)|"
    r"давай (?:прове|прогон|попробу|испра)|сейчас\s+(?:запущу|проверю|сделаю)|"
    r"проверю тестом|let\s+me\s+(?:fix|run|try|check|rewrite)|"
    r"i'?ll\s+(?:fix|run|rewrite|check|test)|going to (?:fix|run|rewrite)",
    re.IGNORECASE,
)
def _promises_action(text):
    stripped = strip_tool_blocks(text or "")
    return bool(_PROMISE_PATTERNS.search(stripped))

def _norm_for_dedup(text):
    """Нормализация для проверки залипания: убираем пробелы/пунктуацию."""
    s = strip_tool_blocks(text or "")
    s = _strip_excuse(s)
    s = re.sub(r'\s+', ' ', s).strip().lower()
    return s

def _too_similar(a, b, thresh=0.92):
    """True если ответы слишком похожи (loop-detection). Бамп 0.85→0.92 — даём моделям дорабатывать."""
    na, nb = _norm_for_dedup(a), _norm_for_dedup(b)
    if len(na) < 60 or len(nb) < 60:
        return False
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) < 40:
        return short in long_
    hits = sum(1 for i in range(0, len(short)-39, 10) if short[i:i+40] in long_)
    total = max(1, (len(short)-39) // 10)
    return (hits / total) >= thresh


def _is_real_loop(reply, prev_reply, curr_call, prev_call, tool_streak=0, plain_dup_streak=0):
    """Хард-стоп луп — только когда уже бесполезно нудить:
    - tool call: 3+ ИДЕНТИЧНЫХ подряд (streak>=2)
    - plain reply: повторил себя 2+ раза подряд (plain_dup_streak>=2) ПОСЛЕ nudge'a
    Мягкая первая стадия (nudge на 2-м повторе) живёт В loop body как _plain_dup / _tool_dup."""
    if curr_call and prev_call and isinstance(curr_call, dict) and isinstance(prev_call, dict):
        if curr_call.get("name") == prev_call.get("name"):
            a, b = curr_call.get("args"), prev_call.get("args")
            try:
                if json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False):
                    if tool_streak >= 2:
                        return True
                    return False
            except Exception:
                pass
    if curr_call is not None or prev_call is not None:
        return False
    # plain reply: хард-стоп только если уже пнули 2 раза и оно всё равно дублируется
    plain_now = strip_tool_blocks(reply).strip()
    plain_prev = strip_tool_blocks(prev_reply).strip() if prev_reply else ""
    if plain_dup_streak >= 2 and plain_now and plain_prev and plain_now == plain_prev:
        return True
    if len(plain_now) < 60 or len(plain_prev) < 60:
        return False
    if plain_dup_streak >= 2 and _too_similar(reply, prev_reply):
        return True
    return False


def _is_plain_dup(reply, prev_reply, curr_call, prev_call):
    """2-й plain reply слово-в-слово или ≥92% похожий — повод nudge (но не stop)."""
    if curr_call is not None or prev_call is not None:
        return False
    plain_now = strip_tool_blocks(reply).strip()
    plain_prev = strip_tool_blocks(prev_reply).strip() if prev_reply else ""
    if plain_now and plain_prev and plain_now == plain_prev and len(plain_now) >= 20:
        return True
    if len(plain_now) < 60 or len(plain_prev) < 60:
        return False
    return _too_similar(reply, prev_reply)


# short greeting / topic-shift — нужен auto-reset history, чтобы модель
# не «продолжала» прошлую задачу когда юзер просто пишет «привет».
_GREETING_RE = re.compile(
    r"^\s*(?:прив(?:ет)?|здаров[оа]?|хай|хайй+|hi+|hello+|hey+|yo+|йо|"
    r"чё|че|что там|как дела|как ты|ты тут|ты там|есть\?|ты живой|"
    r"ты слышишь|ты понял|алло|ау)[\s\?!,.\-]*$",
    re.IGNORECASE,
)
def _is_topic_shift_greeting(text):
    if not text:
        return False
    t = text.strip()
    return len(t) < 40 and bool(_GREETING_RE.match(t))


# модель заметила баг/ошибку, но не выдала tool — должна СРАЗУ фиксить.
# частая Quen-патология: «I see the issue is X» → пустой turn → юзер злой.
_BUG_NOTICED_RE = re.compile(
    r"\b(?:I see (?:the |a |an )?(?:issue|problem|bug|error|mistake)|"
    r"the (?:issue|problem|bug|error) (?:is|was|here|seems)|"
    r"I (?:noticed|notice|realized?|spotted|found) (?:that|the|a)|"
    r"I think (?:the |there is )?(?:issue|problem|bug)|"
    r"the previous .{0,80}(?:removed|broke|deleted|failed|missed)|"
    r"this (?:is wrong|won't work|is broken)|"
    r"вижу (?:проблем|баг|ошибк|косяк)|проблема (?:в|тут|здесь)|"
    r"причина (?:в|здесь|следующая)|ошибка (?:в|тут|здесь)|"
    r"я заметил|кажется (?:тут|здесь) (?:баг|проблема|ошибка))\b",
    re.IGNORECASE,
)
def _noticed_bug_no_fix(reply, call):
    if call:
        return False
    stripped = strip_tool_blocks(reply or "")
    return bool(_BUG_NOTICED_RE.search(stripped))


def _build_self_heal_prompt(reply, call, prev_reply, prev_call, last_tool_result, tool_dup):
    """Конкретная диагностика модели вместо preset-nudge. Модель сама решит что делать.
    Никаких хард-стопов — даём шанс через chat с upstream."""
    parts = ["[mc:self-heal] Ты повторил предыдущее действие БЕЗ изменений. Это значит ты потерял контекст или не прочитал прошлый tool result."]
    if tool_dup and call:
        name = call.get("name")
        args_preview = json.dumps(call.get("args"), ensure_ascii=False)[:200]
        parts.append(f"Повторённый tool: `{name}({args_preview})`.")
    else:
        plain = strip_tool_blocks(reply or "").strip()[:200]
        parts.append(f"Повторённый текст: «{plain}».")
    if last_tool_result:
        parts.append(f"\nПОСЛЕДНИЙ результат tool был:\n{last_tool_result}")
    parts.append(
        "\nТЕПЕРЬ:\n"
        "1. Прочитай последний tool result ещё раз внимательно — что он реально показывает?\n"
        "2. Если там ошибка (401/Invalid/permission denied/Not found) — это НЕ повод повторять, а сигнал что нужен ДРУГОЙ подход (token, путь, метод).\n"
        "3. Если результат успешный — переходи к СЛЕДУЮЩЕМУ шагу задачи, не повторяй уже сделанное.\n"
        "4. Если задача закончена — короткий итог одной строкой, БЕЗ tool-блока.\n"
        "Выдай ОДИН следующий ```tool блок ИЛИ финал. Не повторяйся."
    )
    return "\n".join(parts)


_ERROR_SIGNAL_RE = re.compile(
    r"\b(?:401|403|Unauthorized|Invalid (?:username|password|token|api[ _]?key)|"
    r"permission[ _]denied|access[ _]denied|forbidden|"
    r"connection refused|timed? out|timeout|"
    r"No such file|not found|does not exist|"
    r"command not found|syntax error|"
    r"address already in use|bind: address|"
    r"name or service not known|temporary failure in name resolution|"
    # Python runtime errors — критично для stdlib-задач (был _sock баг)
    r"AttributeError|TypeError|NameError|ImportError|ModuleNotFoundError|"
    r"KeyError|IndexError|ValueError|RuntimeError|"
    r"has no attribute|is not defined|Traceback \(most recent call last\)|"
    # Test/build failures
    r"FAILED|ERR_|undefined reference|cannot find|"
    r"WRITE REVERTED|EDIT REVERTED)\b",
    re.IGNORECASE,
)

# Подкатегория: Python runtime errors требуют другого хинта (py_eval, не «другую команду»)
_CLAIMS_SUCCESS_RE = re.compile(
    r"\b(?:all tests passed|тесты прошли|всё работает|все работает|"
    r"ALL TESTS PASSED|works correctly|готово:\s*все тесты|"
    r"полностью работает|без ошибок|без проблем|"
    r"сервер запущен|server is up|integration ok|smoke ok|"
    r"всё зелён|всё зелено|зелён|all green)\b",
    re.IGNORECASE,
)
_SUCCESS_EVIDENCE_RE = re.compile(
    r"\b(?:PASS|OK|ALL TESTS PASSED|exit(?:\s+code)?\s*[:=]?\s*0|rc=0|"
    r"status\":\s*200|HTTP/1\.[01]\s+200|200 OK|"
    r"success|succeed|ok\s*\.|passed)\b",
    re.IGNORECASE,
)

def _claims_success(text):
    if not text: return False
    stripped = strip_tool_blocks(text)
    return bool(_CLAIMS_SUCCESS_RE.search(stripped))

def _has_recent_run_evidence(history, window=10):
    """Есть ли run_shell/bash_check с явным success-маркером ПОСЛЕ последнего write/edit?"""
    last_write_idx = -1
    last_run_idx = -1
    last_run_out = ""
    msgs = history[-window*2:]
    base = len(history) - len(msgs)
    for i, m in enumerate(msgs):
        c = m.get("content", "")
        if not isinstance(c, str): continue
        if c.startswith("[tool result: write_file]") or c.startswith("[tool result: edit_file]"):
            last_write_idx = base + i
        elif c.startswith("[tool result: run_shell]") or c.startswith("[tool result: bash_check]") or c.startswith("[tool result: py_eval]"):
            last_run_idx = base + i
            last_run_out = c
    if last_run_idx < 0: return False
    if last_write_idx >= 0 and last_run_idx < last_write_idx: return False
    # есть run после write — проверим что в выводе есть success-маркер и нет хард-ошибок
    if _tool_result_has_error_signal(last_run_out): return False
    return bool(_SUCCESS_EVIDENCE_RE.search(last_run_out))


_PY_RUNTIME_ERR_RE = re.compile(
    r"\b(AttributeError|TypeError|NameError|ImportError|ModuleNotFoundError|"
    r"KeyError|IndexError|ValueError|RuntimeError|has no attribute|"
    r"is not defined|Traceback \(most recent call last\))\b",
    re.IGNORECASE,
)

def _tool_result_has_error_signal(out):
    if not isinstance(out, str) or not out:
        return None
    m = _ERROR_SIGNAL_RE.search(out)
    return m.group(0) if m else None

def _is_python_runtime_error(out):
    if not isinstance(out, str) or not out:
        return False
    return bool(_PY_RUNTIME_ERR_RE.search(out))


def _redundant_read_after_write(curr_call, history, window=8):
    """read_file(X) сразу после собственного write_file(X) — лишний шаг,
    модель так часто залипает. Возвращаем путь или None."""
    if not curr_call or not isinstance(curr_call, dict):
        return None
    if curr_call.get("name") != "read_file":
        return None
    path = (curr_call.get("args") or {}).get("path")
    if not path:
        return None
    recent = history[-window:] if len(history) > window else history
    saw_write = False
    saw_read_of_same_file = False
    for msg in reversed(recent):
        c = msg.get("content", "")
        if not isinstance(c, str):
            continue
        # уже было read того же файла после write — значит это уже 2-й redundant read
        if msg.get("role") == "assistant" and '"name": "read_file"' in c and path in c:
            if saw_write:
                saw_read_of_same_file = True
        if "[tool result: write_file]" in c and path in c:
            saw_write = True
            break
        if "[tool result: read_file]" in c and path in c and saw_write:
            saw_read_of_same_file = True
    return path if (saw_write and not saw_read_of_same_file) else None


# модель спрашивает разрешения вместо продолжения работы
_HALT_PATTERNS = re.compile(
    r"хочешь[,\s]+чтобы я|хотите[,\s]+чтобы я|"
    r"дай знать[,\s]+когда|дайте знать|если всё (?:правильно|верно|ok|ок)|"
    r"могу ли я продолж|должен ли я продолж|продолжать\??$|продолжить\??$|"
    r"please let me know|let me know (?:when|if|whether)|"
    r"would you like me to|shall i (?:proceed|continue|run|execute)|"
    r"do you want me to|should i (?:proceed|continue|run)",
    re.IGNORECASE | re.MULTILINE,
)
def _halts_with_question(text):
    stripped = strip_tool_blocks(text or "")
    return bool(_HALT_PATTERNS.search(stripped))


# модель буквально пишет "(empty content)" / "(пусто)" / "(no response)" вместо реального ответа.
# self-bailout: задача не закончена, но модель сдалась плейсхолдером.
_SELF_BAILOUT_RE = re.compile(
    r"^\s*\(?\s*(?:"
    r"empty[\s_-]*content|empty[\s_-]*reply|empty[\s_-]*response|no[\s_-]*content|"
    r"no[\s_-]*response|no[\s_-]*output|nothing[\s_-]*to[\s_-]*add|blank|n/a|"
    r"пусто|пустой[\s_-]*ответ|нет[\s_-]*ответа|без[\s_-]*ответа|нечего[\s_-]*добавить"
    r")\s*\)?\s*$",
    re.IGNORECASE,
)
def _says_self_bailout(text):
    """True если основной текст — буквально «(empty content)» или похожий плейсхолдер."""
    stripped = strip_tool_blocks(text or "").strip()
    if not stripped or len(stripped) > 80:
        return False
    return bool(_SELF_BAILOUT_RE.match(stripped))


# user сказал «напиши файл/создай/реализуй ... .py/.sh/...» — задача требует write_file
_PLAN_FILE_RE = re.compile(r"(\.py|\.sh|\.json|\.bash|\.ts|\.tsx|\.js|\.jsx|\.html|\.css|\.md)\b", re.IGNORECASE)
_PLAN_KEYWORD_RE = re.compile(r"\b(тест|test|integration|интеграц|reverse[- ]?proxy|сервер|server|relay|пайплайн|pipeline)\b", re.IGNORECASE)

def _task_needs_plan(task):
    """Trigger Plan-then-execute for clearly multi-step jobs."""
    if not task: return False
    if len(task) > 700: return True
    distinct_exts = set(m.group(0).lower() for m in _PLAN_FILE_RE.finditer(task))
    if len(distinct_exts) >= 2: return True
    if _PLAN_KEYWORD_RE.search(task) and len(distinct_exts) >= 1: return True
    return False


def _build_plan_nudge():
    return (
        "[mc:plan-phase] Это многофайловая/многошаговая задача. ПЕРВЫЙ ход должен быть "
        '```tool блок с `task_write` action=set — список из 3-8 шагов (каждый конкретный: '
        '«write_file mc_relay.py — скелет HTTP-сервера», «py_eval — проверить urlopen API», '
        '«run_shell — запустить tests.sh» и т.п.). БЕЗ кода в плане, только структура.\n'
        "После того как чеклист будет установлен — пойдёшь по нему, помечая task_write update "
        "completed после каждого реального шага. Это не формальность — это твой собственный "
        "scratchpad чтобы не забыть пункты."
    )


_FILE_TASK_PATTERNS = re.compile(
    r"\bнапиши\b|\bсозда[йт]\b|\bсохрани\b|\bреализуй\b|\bположи\b|"
    r"\bв\s+файл\b|\bодин\s+файл\b|\bрядом\s+файл\b|"
    r"\.py\b|\.sh\b|\.js\b|\.ts\b|\.tsx\b|\.go\b|\.rs\b|"
    r"\.txt\b|\.json\b|\.md\b|\.yaml\b|\.yml\b|\.toml\b|\.html\b|\.css\b|"
    r"\bwrite[_\s]?file\b|\bcreate\s+(?:a\s+|the\s+)?file\b|\bsave\s+to\b",
    re.IGNORECASE,
)
def _task_wants_files(user_text):
    return bool(_FILE_TASK_PATTERNS.search(user_text or ""))

# код в чат-фенсе но не в ```tool — модель дампит вместо write_file
_NONTOOL_CODE_FENCE_RE = re.compile(r"```(?!tool\b)([a-z0-9_+\-]*)\n([\s\S]*?)```", re.IGNORECASE)
def _dumped_code_no_tool(reply, call):
    if call:
        return False
    for _lang, body in _NONTOOL_CODE_FENCE_RE.findall(reply or ""):
        if body.count("\n") >= 8:
            return True
    return False


def clip_code_blocks(text, max_lines=12, head=6, tail=3):
    """Сворачивает длинные ```code``` блоки до head + плейсхолдер + tail."""
    def repl(m):
        fence_open = m.group(1)
        # ```tool блок не трогаем — у него своя визуализация
        if re.match(r"```tool\b", fence_open):
            return m.group(0)
        body = m.group(2)
        lines = body.split("\n")
        if len(lines) <= max_lines:
            return m.group(0)
        hidden = len(lines) - head - tail
        kept = lines[:head] + [f"… ({hidden} строк свёрнуто) …"] + lines[-tail:]
        return fence_open + "\n".join(kept) + m.group(3)

    text = re.sub(r"(```[^\n]*\n)(.*?)(\n```)", repl, text, flags=re.DOTALL)

    if text.count("```") % 2 == 1:
        last = text.rfind("```")
        nl = text.find("\n", last)
        if nl != -1:
            body = text[nl + 1:]
            lines = body.split("\n")
            if len(lines) > max_lines:
                kept = lines[:head] + [f"… ({len(lines) - head} строк, ещё печатает) …"]
                text = text[:nl + 1] + "\n".join(kept)
    return text


def clip_escaped_dump(text):
    """Когда в строке валяются буквальные \\n или \\" (JSON-escape протёкший в чат) —
    свернуть длинные run'ы. Случается когда модель пишет JSON-like контент
    без code-fence; Markdown их не интерпретирует и юзер видит мусор."""
    # длинная строка с ≥6 буквальными \n внутри — однострочный escaped dump
    def repl(m):
        s = m.group(0)
        n = s.count("\\n")
        if n >= 6:
            return f"[escaped dump suppressed: {n} \\n, {len(s)} chars]"
        return s
    text = re.sub(r"[^\n]{400,}", repl, text)
    return text


def clip_for_display(text):
    """Полный pipeline для отображения assistant-ответа в REPL."""
    text = clip_escaped_dump(text)
    text = clip_code_blocks(text)
    # финальная страховка: если ответ всё ещё гигантский — обрезаем хвост
    if len(text) > 6000:
        text = text[:5800] + f"\n\n[… ещё {len(text) - 5800} симв свёрнуто. Полный текст в истории. /save для дампа]"
    return text


# ─── streaming chat ────────────────────────────────────────────────────────

def current_model_entry(cfg):
    for m in cfg.get("models", []):
        if m["id"] == cfg["model"]:
            return m
    return {}


CONTEXT_BUDGET_CHARS = 200_000


def compact_history(history):
    if not history:
        return history
    sys_msg = history[0] if history[0].get("role") == "system" else None
    tail = list(history[1:]) if sys_msg else list(history)

    def _sz(m):
        c = m.get("content")
        return len(c) if isinstance(c, str) else len(json.dumps(c, ensure_ascii=False))

    total = sum(_sz(m) for m in tail) + (_sz(sys_msg) if sys_msg else 0)
    dropped = 0
    while total > CONTEXT_BUDGET_CHARS and len(tail) > 4:
        gone = tail.pop(0)
        total -= _sz(gone)
        dropped += 1
    if dropped:
        console.print(f"  [dim]✦ auto-compact: drop {dropped} old msgs (over {CONTEXT_BUDGET_CHARS//1000}k chars)[/]")
    new_hist = ([sys_msg] if sys_msg else []) + tail
    history[:] = new_hist
    return history


def _stream_input_watcher():
    """Daemon: пока стрим активен, слушает stdin char-by-char.
    Терминал переведён в cbreak + no-echo (см. _start_stream_watcher), поэтому
    каждый байт приходит сразу и мы сами рисуем его в input-панели Live-вывода
    через STREAM_INTERRUPT['draft']. Enter = отправить + прервать стрим."""
    import select
    buf = []
    while not STREAM_INTERRUPT.get("watcher_stop"):
        try:
            rl, _, _ = select.select([sys.stdin], [], [], 0.15)
            if not rl:
                continue
            if STREAM_INTERRUPT.get("watcher_stop"):
                return
            ch = sys.stdin.read(1)
            if not ch:
                continue
            if ch in ("\n", "\r"):
                txt = "".join(buf).strip()
                buf.clear()
                STREAM_INTERRUPT["draft"] = ""
                if txt:
                    STREAM_INTERRUPT["text"] = txt
                    STREAM_INTERRUPT["flag"] = True
                    return
            elif ch in ("\x7f", "\b"):  # backspace / DEL
                if buf:
                    buf.pop()
                STREAM_INTERRUPT["draft"] = "".join(buf)
            elif ch == "\x15":  # Ctrl-U → стереть строку
                buf.clear()
                STREAM_INTERRUPT["draft"] = ""
            elif ch < " " and ch not in ("\t",):
                # остальные управляющие байты (включая мусор) — игнор
                continue
            else:
                buf.append(ch)
                if len(buf) > 4096:
                    buf.clear()
                STREAM_INTERRUPT["draft"] = "".join(buf)
        except Exception:
            return


def _start_stream_watcher():
    """Запускает watcher daemon. Можно вызывать только если stdin — TTY.
    Переводит терминал в cbreak + no-echo чтобы:
    1) ввод приходил сразу (без буфера до \\n),
    2) ядро НЕ эхо-печатало символы в Live-вывод — рисуем их сами в input-панели.
    Старые termios сохраняются в STREAM_INTERRUPT['_old_termios'] и
    восстанавливаются _stop_stream_watcher (даже на исключении / Ctrl-C)."""
    if not sys.stdin.isatty():
        return None
    STREAM_INTERRUPT["flag"] = False
    STREAM_INTERRUPT["text"] = ""
    STREAM_INTERRUPT["draft"] = ""
    STREAM_INTERRUPT["watcher_stop"] = False
    STREAM_INTERRUPT["active"] = True
    try:
        import termios
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        STREAM_INTERRUPT["_old_termios"] = old
        new = termios.tcgetattr(fd)
        # ICANON off → char-by-char без ожидания \n
        # ECHO off → ядро не печатает; рисуем сами в input-панели
        # ISIG оставляем → Ctrl-C по-прежнему рейзит SIGINT
        new[3] &= ~(termios.ICANON | termios.ECHO)
        new[6][termios.VMIN] = 1
        new[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, new)
    except Exception:
        STREAM_INTERRUPT["_old_termios"] = None
    t = threading.Thread(target=_stream_input_watcher, daemon=True)
    t.start()
    return t


def _stop_stream_watcher():
    STREAM_INTERRUPT["watcher_stop"] = True
    STREAM_INTERRUPT["active"] = False
    old = STREAM_INTERRUPT.pop("_old_termios", None)
    if old:
        try:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, old)
        except Exception:
            pass


def stream_chat(cfg, messages):
    compact_history(messages)
    m = current_model_entry(cfg)
    base = m.get("base_url") or cfg["base_url"]
    key = _resolve_api_key(m.get("api_key") or cfg["api_key"])
    url = base.rstrip("/") + "/chat/completions"
    is_lmab = ":8000/api/v1" in base
    body = {"model": cfg["model"], "messages": messages,
            "temperature": cfg["temperature"], "stream": not is_lmab}
    is_luna = "8765" in base or "luna" in base.lower()
    if is_luna:
        cid = _luna_chat_id()
        aid = _luna_account_id()
        if cid:
            body["providerSessionId"] = cid
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json", "Accept": "text/event-stream"}
    if is_luna:
        # анти-bleed: уникальные хедеры на процесс + per-request, чтобы Luna не склеила
        # сессию с чужими старыми (например Dsbot/HF-deploy из прошлого REPL юзера)
        headers["User-Agent"] = f"mc/{_PROCESS_UA_TAG} (Termux; Android 14)"
        headers["X-Client-Id"] = _PROCESS_NONCE
        headers["X-Forwarded-For"] = _PROCESS_XFF
        headers["X-Request-Id"] = uuid.uuid4().hex
        if cid:
            headers["x-luna-provider-session-id"] = cid
        # pin аккаунт — иначе на retry Luna может уйти на другой токен,
        # а providerSessionId привязан к конкретному Qwen-аккаунту → пустой "Yes"
        if aid:
            headers["x-luna-account-id"] = aid
        headers["Connection"] = "close"  # никаких keep-alive — каждый запрос свежее TCP
    accumulated = []
    reasoning = []
    spinner_label = current_model_label(cfg)
    spinner = Spinner("dots", text=Text(f" {spinner_label} думает…", style="dim"))

    def _render():
        items = []
        if reasoning:
            r_text = "".join(reasoning).strip()
            tail = r_text[-300:]
            if len(r_text) > 300:
                tail = "…" + tail
            items.append(Padding(
                Text("✦ thinking ", style="dim italic") + Text(tail, style="dim"),
                (0, 0, 1, 2),
            ))
        if accumulated:
            preview = strip_tool_blocks("".join(accumulated)) or "…"
            # plain Text вместо Markdown — меньше re-render flicker
            lines = preview.splitlines()
            if len(lines) > 10:
                preview = "…\n" + "\n".join(lines[-10:])
            items.append(Padding(Text(preview, style="default"), (0, 0, 0, 2)))
        else:
            items.append(spinner)
        # активные bg-агенты — отдельной строкой под основным выводом, всегда видно
        agents = _active_agents_summary()
        if agents:
            items.append(Padding(
                Text("▸ agents: ", style="bold #ffb86c") + Text(agents, style="#ffd28c"),
                (0, 0, 0, 2),
            ))
        # input-панель, не пропадает пока модель работает — пользователь
        # может печатать прямо в неё (терминал в no-echo, рисуем сами),
        # Enter = отправить + прервать стрим, backspace и Ctrl-U работают.
        try:
            w = max(20, console.size.width)
        except Exception:
            w = 80
        draft = STREAM_INTERRUPT.get("draft", "") or ""
        # обрезаем длинный draft слева чтобы не вылазил за рамку
        max_draft = max(10, w - 6)
        shown = draft if len(draft) <= max_draft else "…" + draft[-(max_draft-1):]
        top_b = "╭" + "─" * (w - 2) + "╮"
        bot_b = "╰" + "─" * (w - 2) + "╯"
        panel = Text()
        panel.append(top_b + "\n", style="#444a55")
        panel.append("❯ ", style=f"{ORANGE} bold")
        panel.append(shown, style="default")
        panel.append("▏", style=f"{ORANGE}")  # курсор
        panel.append("\n" + bot_b, style="#444a55")
        items.append(panel)
        return Group(*items)

    # сетевые retry'и: блип / chunked-encoding-error / read timeout — пробуем 3 раза
    # + retry on 429 retryable (Luna multi-account: на retry selectAccount skipnet cooldown'нутый)
    last_net_err = None
    throttle_attempt = 0
    _start_stream_watcher()
    try:
        with Live(spinner, console=console, refresh_per_second=4, transient=True) as live:
            for net_attempt in range(3):
                try:
                    if is_lmab:
                        # LMArenaBridge стримит только `: keep-alive`, фактический контент
                        # отдаёт целиком в non-stream JSON. Делаем sync request + один render.
                        r = requests.post(url, json=body, headers=headers, timeout=(15, 600))
                        if r.status_code != 200:
                            raise RuntimeError(f"Backend {r.status_code}: {r.text[:300]}")
                        j = r.json()
                        if "error" in j:
                            raise RuntimeError(f"LMAB error: {j['error'].get('message', j['error'])}")
                        content = j["choices"][0]["message"].get("content", "") or ""
                        if content:
                            accumulated.append(content)
                            live.update(_render())
                        break
                    with requests.post(url, json=body, headers=headers, stream=True, timeout=(15, 600)) as r:
                        if r.status_code == 429 and is_luna and throttle_attempt < 2:
                            # дать Luna time помечать cooldown + переключиться на следующий аккаунт
                            throttle_attempt += 1
                            time.sleep(1.5)
                            continue
                        if r.status_code != 200:
                            raise RuntimeError(f"Backend {r.status_code}: {r.text[:300]}")
                        r.encoding = "utf-8"
                        if is_luna:
                            new_cid = r.headers.get("x-luna-provider-session-id")
                            if new_cid:
                                _save_luna_chat_id(new_cid)
                            new_aid = r.headers.get("x-luna-account-id")
                            if new_aid:
                                _save_luna_account_id(new_aid)
                        got_done = False
                        for line in r.iter_lines(decode_unicode=True):
                            if STREAM_INTERRUPT.get("flag"):
                                break
                            if not line or not line.startswith("data:"): continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                got_done = True
                                break
                            try:
                                chunk = json.loads(payload)
                                delta_obj = chunk["choices"][0].get("delta", {})
                                rc = delta_obj.get("reasoning_content")
                                delta = delta_obj.get("content")
                                changed = False
                                if rc:
                                    reasoning.append(rc)
                                    changed = True
                                if delta:
                                    accumulated.append(delta)
                                    changed = True
                                if changed:
                                    live.update(_render())
                            except Exception:
                                continue
                    # стрим завершился чисто (или прерван пользователем)
                    break
                except (requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.ConnectionError,
                        requests.exceptions.ReadTimeout) as e:
                    last_net_err = e
                    got_so_far = len("".join(accumulated))
                    # если что-то накопили — не дёргаем заново, отдадим что есть, REPL попросит продолжить
                    if got_so_far > 200:
                        break
                    if net_attempt < 2:
                        continue
                    raise
    finally:
        _stop_stream_watcher()
    return "".join(accumulated)


# ─── visuals ───────────────────────────────────────────────────────────────

LOGO = r"""
    ' ' '
   ╭─────╮
   │ ◠ ◠ │
   ╰─────╯ ○
"""


_MC_LOGO = [
    "███╗   ███╗ ██████╗",
    "████╗ ████║██╔════╝",
    "██╔████╔██║██║·····",
    "██║╚██╔╝██║██║·····",
    "██║ ╚═╝ ██║╚██████╗",
    "╚═╝     ╚═╝ ╚═════╝",
]


def render_logo_header(cfg, history=None):
    try:
        cwd = Path.cwd().as_posix().replace(str(Path.home()), "~")
    except (FileNotFoundError, OSError):
        cwd = "~"  # cwd удалён под нами — не падаем
    if len(cwd) > 40: cwd = "…" + cwd[-37:]

    m_entry = current_model_entry(cfg) or {}
    eff_base = (m_entry.get("base_url") or cfg.get("base_url") or "").lower()
    if "8765" in eff_base or "luna" in eff_base: backend = "Luna"
    elif "puter" in eff_base: backend = "Puter"
    elif "openrouter" in eff_base: backend = "OpenRouter"
    elif "22217" in eff_base or "deepseek" in eff_base: backend = "DeepSeek"
    else: backend = "API"
    label = re.sub(r"\s*\((Luna|Puter|OpenRouter|DeepSeek)\)\s*$", "", current_model_label(cfg))
    email = "musornibak228@gmail.com"

    # тёплое приветствие по времени суток
    import datetime as _dt
    _h = _dt.datetime.now().hour
    if   5 <= _h < 11: greet, deco_l, deco_r = "Доброе утро, Alisher",  "☀",  "☕"
    elif 11 <= _h < 17: greet, deco_l, deco_r = "Привет, Alisher",        "☕", "✦"
    elif 17 <= _h < 22: greet, deco_l, deco_r = "Добрый вечер, Alisher", "🌆", "✦"
    else:               greet, deco_l, deco_r = "Доброй ночи, Alisher",  "🌙", "☾"

    left = Text(justify="center")
    left.append("\n")
    left.append(f"{deco_l}  {greet}\n", style="bold white")
    left.append("\n")
    # aqua gradient logo: каждый non-space символ получает свой оттенок
    # `·` — фиктивный fill для одинаковой ширины (eatable via grey50, не trimится)
    for ri, row in enumerate(_MC_LOGO):
        for ci, ch in enumerate(row):
            if ch == " ":
                left.append(ch)
            elif ch == "·":
                left.append("·", style="grey3")
            else:
                left.append(ch, style=f"bold {_aqua_at(ri*3 + ci)}")
        left.append("\n")
    left.append("\n")
    left.append(f"{label} · via {backend}\n", style="white")
    left.append(f"{email}\n", style="dim")
    left.append("\n")
    left.append(cwd + "\n", style="dim")
    left.append("\n")
    left.append("·  ·  ·\n", style="dim")
    left.append("разработчик · Alisher", style="italic dim")

    msgs = [m for m in (history or []) if m.get("role") in ("user", "assistant")]
    last_user = next((m for m in reversed(msgs) if m["role"] == "user"), None)

    right = Text()
    right.append(f"{deco_r} Tips for getting started\n", style=f"bold {ORANGE}")
    right.append("Press ", style="white")
    right.append("/m ", style="bold white")
    right.append("to switch model\n", style="white")
    right.append("Type ", style="white")
    right.append("/p ", style="bold white")
    right.append("to paste\n", style="white")
    right.append("Esc⏎ ", style="bold white")
    right.append("for newline\n", style="white")
    right.append("Type ", style="white")
    right.append("/help ", style="bold white")
    right.append("for everything else\n", style="white")
    right.append("\n")
    right.append(f"{deco_l} Recent activity\n", style=f"bold {ORANGE}")
    if last_user:
        s = strip_tool_blocks(last_user.get("content", "") or "").strip()
        s = re.sub(r"\s+", " ", s)
        if len(s) > 60: s = s[:57] + "…"
        right.append(s or "—", style="white")
    else:
        right.append("свежая сессия — погнали", style="dim italic")

    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(ratio=3)
    grid.add_column(ratio=2, style="white")
    grid.add_row(left, right)

    title = Text(f" mini-claude v{MC_VERSION} ", style=ORANGE)
    console.print()
    console.print(Panel(
        grid, box=ROUNDED, border_style=ORANGE,
        title=title, title_align="left",
        padding=(0, 1), expand=True,
    ))
    console.print()


def render_session_panel(history):
    return


def render_assistant_final(text, has_tool=False):
    """Печатает прозу модели. Если рядом есть tool-блок — компактный one-liner.
    Если это финальный ответ без tool — полный Markdown."""
    clean = strip_tool_blocks(text)
    if not clean.strip():
        return
    if has_tool:
        # one-liner перед tool: первое предложение, обычный белый
        first = re.split(r'(?<=[.!?\n])\s+', clean.strip(), maxsplit=1)[0].strip()
        if len(first) > 100:
            first = first[:97] + "…"
        console.print(Text("● ", style=f"bold {ORANGE}") + Text(first, style="white"))
    else:
        clean = clip_for_display(clean)
        console.print(Text("● ", style=f"bold {ORANGE}"), end="")
        console.print(Markdown(clean, code_theme="github-dark"))
        console.print()


_TOOL_VERB = {
    "read_file":   ("Read",       ("path",)),
    "write_file":  ("Write",      ("path",)),
    "edit_file":   ("Update",     ("path",)),
    "list_dir":    ("List",       ("path",)),
    "glob":        ("Glob",       ("pattern",)),
    "grep":        ("Grep",       ("pattern",)),
    "run_shell":   ("Bash",       ("cmd", "command")),
    "bash_bg":     ("Bash[bg]",   ("cmd", "name")),
    "bash_check":  ("BashCheck",  ("bg_id",)),
    "bash_kill":   ("BashKill",   ("bg_id",)),
    "web_search":  ("Search",     ("query", "q")),
    "web_fetch":   ("Fetch",      ("url",)),
    "read_image":  ("Vision",     ("path",)),
    "task_write":  ("Tasks",      ("action",)),
    "spawn_agent": ("Agent",      ("task",)),
    "team_run":    ("Team",       ("task",)),
}


def render_tasks_panel():
    if not TASKS:
        return
    body = Text()
    icons = {"pending": "☐", "in_progress": "◐", "completed": "✓"}
    styles = {"pending": "dim", "in_progress": f"bold {ORANGE}", "completed": "green"}
    for i, t in enumerate(TASKS):
        st = t.get("status", "pending")
        body.append(f"  {icons.get(st,'·')} ", style=styles.get(st, "white"))
        body.append(t.get("text", ""),
                    style=("strike dim" if st == "completed"
                           else ("bold white" if st == "in_progress" else "white")))
        if i < len(TASKS) - 1: body.append("\n")
    title = Text(" Tasks ", style=f"bold {ORANGE}")
    console.print(Padding(
        Panel(body, box=ROUNDED, border_style="grey50",
              title=title, title_align="left", padding=(0, 1), expand=False),
        (0, 0, 1, 2),
    ))


def render_tool_call(call, output):
    name = call["name"]
    args = call.get("args") or {}
    # task_write уже отрисовал свой панель внутри tool — не дублируем ● Tasks(...)
    if name == "task_write":
        return
    verb, key_prefs = _TOOL_VERB.get(name, (name, tuple(args.keys())[:1]))
    head_arg = next((args[k] for k in key_prefs if k in args), None)
    if head_arg is None and args:
        head_arg = next(iter(args.values()))
    arg_short = _short(head_arg) if head_arg is not None else ""

    header = Text()
    header.append("● ", style=f"bold {ORANGE}")
    header.append(verb, style="bold white")
    header.append("(", style="white")
    header.append(arg_short, style="dim")
    header.append(")", style="white")
    console.print(header)

    out = (output or "").rstrip()
    lines = out.splitlines() or [""]

    if name in ("read_file",) and out:
        n = len(lines)
        console.print(Text(f"  ⎿  Read {n} line{'s' if n != 1 else ''}", style="dim"))
    elif name in ("write_file",) and out:
        console.print(Text(f"  ⎿  Wrote {arg_short}", style="dim"))
    elif name in ("edit_file",) and out:
        added = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
        if added or removed:
            console.print(Text(f"  ⎿  Updated {arg_short} (+{added} −{removed})", style="dim"))
        else:
            console.print(Text(f"  ⎿  Updated {arg_short}", style="dim"))
    elif len(lines) > 12 or len(out) > 600:
        first = "\n".join(lines[:6])
        console.print(Padding(Text(first, style="dim"), (0, 0, 0, 5)))
        console.print(Text(f"  ⎿  {len(lines)} lines · {len(out)} bytes (ctrl+o to expand)", style="dim"))
    elif len(lines) == 1:
        console.print(Text("  ⎿  ", style="dim"), end="")
        console.print(Text(out or "(empty)", style="dim"))
    else:
        console.print(Text(f"  ⎿  {lines[0]}", style="dim"))
        for ln in lines[1:]:
            console.print(Padding(Text(ln, style="dim"), (0, 0, 0, 5)))
    console.print()


def _short(v):
    s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
    if len(s) > 50: s = s[:50] + "…"
    return s


def render_models_menu(cfg):
    console.print()
    t = Table(title=Text("Твои модели", style=f"bold {ORANGE}"),
              border_style="dim", padding=(0, 1))
    t.add_column("#", style="dim", justify="right")
    t.add_column("alias", style="cyan")
    t.add_column("название", style="bold")
    t.add_column("id", style="dim")
    t.add_column("", style=f"bold {ORANGE}")
    models = cfg.get("models", [])
    for i, m in enumerate(models, 1):
        is_current = "● сейчас" if m["id"] == cfg["model"] else ""
        t.add_row(str(i), m.get("alias", ""), m.get("label", ""), m["id"], is_current)
    add_row_n = len(models) + 1
    del_row_n = len(models) + 2
    t.add_row("", "", "", "", "")
    t.add_row(f"[bold green]{add_row_n}[/]", "[green]+ добавить[/]", "[dim]новая модель (OpenRouter, Groq, etc)[/]", "", "")
    t.add_row(f"[bold red]{del_row_n}[/]", "[red]- удалить[/]", "[dim]убрать модель из списка[/]", "", "")
    console.print(Padding(t, (0, 0, 0, 2)))
    console.print(Text("  что выбираешь? (номер / alias / Enter = отмена)", style="dim"))


def ask(session, label, default=None, secret=False):
    line = Text("  ")
    line.append(label, style="cyan")
    if default:
        line.append(f"  ({default})", style="dim")
    console.print(line)
    try:
        ans = session.prompt(FormattedText([("class:arrow", "    › ")]), is_password=secret).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    return ans or default


def add_model_wizard(session, cfg):
    console.print()
    console.print(Padding(Panel.fit(
        Text.from_markup(
            "[bold]Добавим новую модель[/]\n"
            "[dim]Я задам 5 простых вопросов. Пример — добавить Mistral:[/]\n\n"
            "[cyan]alias[/]      [dim]→[/] mistral\n"
            "[cyan]название[/]   [dim]→[/] Mistral Large\n"
            "[cyan]URL[/]        [dim]→[/] https://api.mistral.ai/v1\n"
            "[cyan]API ключ[/]   [dim]→[/] sk-xxxxxxxx (с сайта провайдера)\n"
            "[cyan]model id[/]   [dim]→[/] mistral-large-latest"
        ),
        border_style="green", padding=(0, 2)
    ), (0, 0, 1, 2)))

    alias = ask(session, "alias — короткое имя для быстрого переключения, например 'mistral'")
    if not alias:
        console.print("  [dim]отмена[/]"); return
    label = ask(session, "название — как показывать в меню, например 'Mistral Large'", default=alias)
    base_url = ask(session, "URL — endpoint провайдера, например https://api.mistral.ai/v1")
    if not base_url:
        console.print("  [dim]отмена[/]"); return
    api_key = ask(session, "API ключ — длинная строка с сайта провайдера", secret=True)
    if not api_key:
        console.print("  [dim]отмена[/]"); return
    model_id = ask(session, "model id — как провайдер называет модель, например 'mistral-large-latest'")
    if not model_id:
        console.print("  [dim]отмена[/]"); return

    new_model = {
        "alias": alias, "id": model_id, "label": label,
        "base_url": base_url, "api_key": api_key,
    }
    cfg.setdefault("models", []).append(new_model)
    save_config(cfg)
    console.print()
    console.print(Padding(Panel.fit(
        Text.from_markup(
            f"[bold green]✓[/] Добавил [cyan]{alias}[/] — [bold]{label}[/]\n"
            f"[dim]Чтобы переключиться: [/][cyan]/m {alias}[/]"
        ),
        border_style="green", padding=(0, 2)
    ), (0, 0, 1, 2)))


def delete_model_wizard(session, cfg):
    models = cfg.get("models", [])
    if not models:
        console.print("  [dim]список пустой[/]"); return
    console.print()
    for i, m in enumerate(models, 1):
        console.print(f"    [dim]{i}.[/] [cyan]{m.get('alias','')}[/] — {m.get('label','')}")
    console.print(Text("  какую удалить? (номер / Enter = отмена)", style="dim"))
    try:
        ans = session.prompt(FormattedText([("class:arrow", "    › ")])).strip()
    except (EOFError, KeyboardInterrupt):
        return
    if not ans or not ans.isdigit(): return
    idx = int(ans) - 1
    if not (0 <= idx < len(models)): return
    removed = models.pop(idx)
    if removed["id"] == cfg["model"] and models:
        cfg["model"] = models[0]["id"]
    save_config(cfg)
    console.print(f"  [dim]✦ удалил [/][red]{removed.get('alias','')}[/]")


def pick_model(cfg, value):
    value = value.strip()
    if not value: return False
    models = cfg.get("models", [])
    if value.isdigit():
        idx = int(value) - 1
        if 0 <= idx < len(models):
            cfg["model"] = models[idx]["id"]
            return True
    for m in models:
        if value == m.get("alias") or value == m.get("id"):
            cfg["model"] = m["id"]
            return True
    return False


# ─── prompt ────────────────────────────────────────────────────────────────

SLASH_COMMANDS = ["/new", "/reset", "/m", "/m add", "/m del", "/model", "/p",
                  "/multi", "/multi on", "/multi off", "/plan", "/plan off",
                  "/tasks", "/bg", "/img", "/cwd", "/save", "/load",
                  "/sysprompt", "/sysprompt edit", "/sysprompt set", "/sysprompt clear",
                  "/help", "/quit"]


PASTE_BUFFER = {}
PASTE_THRESHOLD = 3
PASTE_CHAR_THRESHOLD = 400

MULTI_MODE = {"on": False}


def _stash_paste(data):
    lines = data.count("\n") + 1
    idx = len(PASTE_BUFFER) + 1
    marker = f"[Pasted text #{idx} +{lines} lines]"
    PASTE_BUFFER[marker] = data
    return marker, lines


def _short_paste_label(lines):
    return f"[Pasted text +{lines} lines]"


def expand_pastes(text):
    for marker, real in PASTE_BUFFER.items():
        text = text.replace(marker, real)
    PASTE_BUFFER.clear()
    return text


def get_prompt_session(cfg=None):
    bindings = KeyBindings()

    # Esc+Enter и Ctrl-J — всегда вставляют \n (legacy phone keyboards).
    @bindings.add("escape", "enter")
    def _(event):
        event.current_buffer.insert_text("\n")

    @bindings.add("c-j")
    def _(event):
        event.current_buffer.insert_text("\n")

    # Enter: в multi-mode — пустая строка submits, иначе \n; в single-mode — submit.
    @bindings.add("enter")
    def _(event):
        buf = event.current_buffer
        if MULTI_MODE["on"]:
            text = buf.text
            # пустой буфер — ничего не отправляем
            if not text.strip():
                buf.insert_text("\n")
                return
            # курсор в конце + предыдущая строка пустая → submit
            cur = buf.cursor_position
            if cur == len(text) and text.endswith("\n"):
                buf.text = text.rstrip("\n")
                buf.validate_and_handle()
                return
            buf.insert_text("\n")
        else:
            buf.validate_and_handle()

    # Ctrl-D — submit где угодно (phone-friendly финальный жест).
    @bindings.add("c-d")
    def _(event):
        buf = event.current_buffer
        if buf.text.strip():
            buf.validate_and_handle()

    @bindings.add(Keys.BracketedPaste)
    def _(event):
        data = event.data
        lines = data.count("\n") + 1
        if lines >= PASTE_THRESHOLD or len(data) > PASTE_CHAR_THRESHOLD:
            marker, _ln = _stash_paste(data)
            event.current_buffer.insert_text(marker)
        else:
            event.current_buffer.insert_text(data)

    def _paste_from_clipboard(event):
        try:
            data = subprocess.run(
                ["termux-clipboard-get"], capture_output=True, text=True, timeout=5
            ).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return
        if not data:
            return
        lines = data.count("\n") + 1
        if lines >= PASTE_THRESHOLD or len(data) > 200:
            marker, _ln = _stash_paste(data)
            event.current_buffer.insert_text(marker)
        else:
            event.current_buffer.insert_text(data)

    @bindings.add("c-v")
    def _(event):
        _paste_from_clipboard(event)

    @bindings.add("tab", filter=Condition(lambda: not get_app().current_buffer.text))
    def _(event):
        _paste_from_clipboard(event)

    completer = WordCompleter(SLASH_COMMANDS, ignore_case=True, sentence=True)
    style = Style.from_dict({
        "model":          f"{ORANGE} bold",
        "sep":            "#444a55",
        "arrow":          f"{ORANGE} bold",
        "plan":           "bg:ansiyellow #000000 bold",
        "multi":          "bg:ansicyan #000000 bold",
        "hint":           "#7a8898 italic",
        "bypass":         "#00d4ff bold",
        "model2":         "#66e9ff",
        "dot":            "#444a55",
        "mon":            "#99f0ff",
        "mngr":           "#7a8898",
        "agent_lbl":      "#ffb86c bold",
        "agent":          "#ffd28c",
        # КРИТ: prompt_toolkit дефолтно красит bottom-toolbar reverse-video (белая
        # подложка), что на Android Termux выглядит как «белая оболочка».
        # noreverse + явный фон чёрный — печатает в обычных цветах.
        "bottom-toolbar":         "noreverse bg:default",
        "bottom-toolbar.text":    "noreverse bg:default",
    })

    sess = PromptSession(
        history=FileHistory(str(HISTORY_FILE)),
        completer=completer,
        key_bindings=bindings,
        style=style,
        multiline=True,   # фактический режим разруливают bindings выше
        # bottom_toolbar убран — он прибивал ╰─╯ к низу терминала с пустым
        # gap'ом над ним. Статус (bypass/model/monitor) теперь рендерится
        # инлайн в build_prompt(), сразу под верхней рамкой.
        refresh_interval=1.0,  # чтобы счётчики agents/monitor обновлялись live
    )

    buf = sess.default_buffer
    orig_insert = buf.insert_text

    def insert_text(data, overwrite=False, move_cursor=True, fire_event=True):
        if isinstance(data, str) and (data.count("\n") >= 2 or len(data) > 200):
            marker, _ln = _stash_paste(data)
            return orig_insert(marker, overwrite=overwrite,
                               move_cursor=move_cursor, fire_event=fire_event)
        return orig_insert(data, overwrite=overwrite,
                           move_cursor=move_cursor, fire_event=fire_event)

    buf.insert_text = insert_text
    return sess


def build_prompt(cfg):
    """Топ-рамка + статус-строка ВНУТРИ промпта (НЕ через bottom_toolbar —
    тот прибивается к низу терминала и `╰─╯` уезжает вниз). Статус (bypass /
    модель / monitor / agents) теперь сразу под верхней рамкой, на одну
    строку выше `❯`. Закрывающая `╰─╯` рисуется через print_input_footer
    после Enter — тоже впритык к вводу, без gap'а."""
    try:
        w = max(20, console.size.width)
    except Exception:
        w = 80
    try:
        _cfg = cfg if cfg else load_config()
    except Exception:
        _cfg = {"model": "?", "models": []}
    chips = []
    if PLAN_MODE["on"]: chips.append(("class:plan", " plan "))
    if MULTI_MODE["on"]: chips.append(("class:multi", " multi "))
    chip_len = sum(len(c[1]) for c in chips)
    inner = max(1, w - 2 - chip_len)
    top = "╭" + "─" * inner + "╮"
    model_lbl = re.sub(r"\s*\((Luna|Puter|OpenRouter|DeepSeek)\)\s*$",
                       "", current_model_label(_cfg))
    if len(model_lbl) > 24:
        model_lbl = model_lbl[:23] + "…"
    n_mon = _live_bg_count()
    mon_seg = f"{n_mon} monitors" if n_mon != 1 else "1 monitor"
    agents = _active_agents_summary()
    # Порядок как в Claude Code: bypass · model · [agents ·] N monitors · ↓ manage
    status = [
        ("class:bypass", " ⏵⏵ bypass permissions on"),
        ("class:dot", " · "),
        ("class:model2", model_lbl),
    ]
    if agents:
        status.append(("class:dot", " · "))
        status.append(("class:agent", agents))
    status.append(("class:dot", " · "))
    status.append(("class:mon", mon_seg))
    status.append(("class:dot", " · "))
    status.append(("class:mngr", "↓ to manage"))
    return FormattedText([
        *chips,
        ("class:sep", top),
        ("", "\n"),
        *status,
        ("", "\n"),
        ("class:arrow", "❯ "),
    ])


def _live_bg_count():
    try:
        return sum(1 for v in BG_PROCS.values()
                   if getattr(v.get("proc"), "poll", lambda: 0)() is None)
    except Exception:
        return 0


def _active_agents_summary():
    """Список запущенных bg-агентов в Claude-Code-стиле:
    `Miku, Teto, Raid, 3 more...` — первые 3 имени через запятую, потом
    `N more...` если их больше. Без age-tag'ов (Claude Code их не показывает
    в шапке, только имена)."""
    try:
        names = []
        for bg_id, info in BG_PROCS.items():
            proc = info.get("proc")
            if proc is None or proc.poll() is not None:
                continue
            names.append(info.get("name") or bg_id)
        if not names:
            return None
        if len(names) > 3:
            extra = len(names) - 3
            return ", ".join(names[:3]) + f", {extra} more..."
        return ", ".join(names)
    except Exception:
        return None


def print_input_footer(cfg):
    """Печатает закрывающую рамку `╰─╯` сразу после введённой строки.
    Статус (bypass/model/monitor) теперь живёт ВВЕРХУ промпта внутри
    build_prompt — повторять не нужно."""
    try:
        w = max(20, console.size.width)
    except Exception:
        w = 80
    bot = "╰" + "─" * max(1, w - 2) + "╯"
    console.print(f"[#444a55]{bot}[/]")


# ─── session ──────────────────────────────────────────────────────────────

def _sanitize_session(h):
    """Чистим хвост от пустых assistant и hallucinated error-сообщений,
    которые мутят контекст и заставляют модель «забывать» прошлые шаги."""
    if not h:
        return h
    # Обновим system prompt до текущего — старые сессии могли быть с устаревшим
    if h[0].get("role") == "system":
        h[0]["content"] = effective_system_prompt()
    bad_phrases = ("Agent failed to produce a valid tool call",
                   "это начало нашего диалога",
                   "[mc] предыдущий ответ был пустым",
                   "[mc] твой ```tool блок не распарсился")
    cleaned = []
    for m in h:
        c = m.get("content", "")
        if not isinstance(c, str):
            cleaned.append(m); continue
        if m.get("role") == "assistant":
            if not c.strip(): continue
            if any(p in c for p in bad_phrases): continue
            # выскребаем отмазки про стрим из прошлых ответов — иначе модель копирует свою отмазку
            if _EXCUSE_PATTERNS.search(c):
                c = _strip_excuse(c)
                if not c.strip():
                    continue
                m = dict(m); m["content"] = c
        if m.get("role") == "user" and any(p in c for p in bad_phrases):
            continue
        cleaned.append(m)
    # Уберём хвостовые user-сообщения без последующего assistant — модель уже видела,
    # но не успела ответить; пусть юзер переотправит.
    while len(cleaned) >= 2 and cleaned[-1].get("role") == "user" \
            and not cleaned[-1].get("content","").startswith("[tool result:"):
        # Если последний user — это обычный запрос без ответа, оставляем как есть
        # (модель ответит при следующем prompt). Но если предыдущий assistant пустой — уже отфильтровано выше.
        break
    return cleaned


def load_session():
    if SESSION_FILE.exists():
        try:
            h = json.loads(SESSION_FILE.read_text())
            if h and h[0].get("role") == "system":
                return _sanitize_session(h)
        except Exception:
            pass
    return [{"role": "system", "content": effective_system_prompt()}]


def save_session(history):
    try:
        SESSION_FILE.write_text(json.dumps(history, ensure_ascii=False))
    except Exception:
        pass


# ─── REPL ─────────────────────────────────────────────────────────────────

def repl(cfg):
    _CURRENT_CFG["cfg"] = cfg
    # анти-bleed: каждый запуск процесса = свежая Luna providerSessionId.
    # Persistent ID хранил multi-turn между запусками, но тянул ЧУЖОЙ контекст
    # (предыдущий REPL юзера мог быть про Dsbot/HF — сейчас контаминирует).
    _save_luna_chat_id(None)
    _save_luna_account_id(None)
    history = load_session()
    render_logo_header(cfg, history)
    if TASKS:
        render_tasks_panel()

    session = get_prompt_session(cfg)

    while True:
        # Если юзер ввёл текст пока ИИ генерил — взять его как следующий user_in.
        if STREAM_INTERRUPT.get("text"):
            user_in = STREAM_INTERRUPT["text"].strip()
            STREAM_INTERRUPT["text"] = ""
            STREAM_INTERRUPT["flag"] = False
            console.print(f"  [dim cyan]↪ ловлю твой ввод во время стрима: {user_in[:120]}[/]")
        else:
            # На КАЖДОМ круге сбрасываем terminal modes: бывает что после Ctrl-C
            # во время стрима остаётся `\e[?2004h` (bracketed paste) и буфер
            # начинает заворачиваться в `\e[200~...\e[201~` — на phone-Termux это
            # превращает каждое нажатие в мусор (CJK-подобные глифы), кнопки
            # перестают работать. Сбросом snimaem mode каждый раз перед prompt'ом.
            _reset_terminal()
            try:
                # callable → prompt_toolkit пере-рендерит каждый refresh_interval,
                # статус (monitor/agents/model) живёт в реалтайме.
                user_in = expand_pastes(session.prompt(lambda: build_prompt(cfg))).strip()
                # закрывающая `╰─╯` впритык к вводу (раньше это делал
                # bottom_toolbar, прибитый к низу терминала с gap'ом)
                print_input_footer(cfg)
            except (EOFError, KeyboardInterrupt):
                _reset_terminal()
                console.print()
                break
            except Exception as e:
                # Если prompt_toolkit упал из-за corrupted terminal — пересоздаём
                # session и сбрасываем все modes. Без этого юзер залипает навсегда.
                _reset_terminal()
                console.print(f"[yellow]  ⚠ prompt сломался ({e.__class__.__name__}), пересоздаю сессию[/]")
                try:
                    session = get_prompt_session(cfg)
                except Exception:
                    pass
                continue
        if not user_in:
            continue

        if user_in == "/p" or user_in.startswith("/p "):
            try:
                clip = subprocess.run(
                    ["termux-clipboard-get"], capture_output=True, text=True, timeout=5
                ).stdout
            except (FileNotFoundError, subprocess.TimeoutExpired):
                console.print("  [yellow]termux-clipboard-get недоступен (нужен Termux:API)[/]")
                continue
            if not clip.strip():
                console.print("  [yellow]буфер пуст[/]")
                continue
            prefix = user_in[3:].strip() if user_in.startswith("/p ") else ""
            lines = clip.count("\n") + 1
            if lines >= PASTE_THRESHOLD or len(clip) > 400:
                marker, _ln = _stash_paste(clip)
                user_in = (prefix + "\n\n" + marker).strip() if prefix else marker
                console.print(f"  [dim]✦ из буфера: {marker}[/]")
            else:
                user_in = (prefix + "\n\n" + clip).strip() if prefix else clip.strip()
                console.print(f"  [dim]✦ из буфера: {lines} стр, {len(clip)} симв[/]")

        if user_in.startswith("/"):
            if not handle_slash(user_in, history, cfg, session):
                break
            continue

        # ── topic-shift auto-reset: «привет» / «хай» / «ты тут» при непустой истории ──
        # модель иначе продолжает старую задачу. Чистим history, новая Luna-сессия.
        if _is_topic_shift_greeting(user_in) and any(m.get("role") == "user" for m in history):
            console.print("[dim]  ✦ короткое приветствие — старая тема сброшена, чистый старт[/]")
            history[:] = [{"role": "system", "content": effective_system_prompt()}]
            try:
                _save_luna_chat_id(None)
                _save_luna_account_id(None)
            except Exception:
                pass

        img_paths = _detect_image_paths(user_in)
        if img_paths:
            names = ", ".join(Path(p).name for p in img_paths)
            console.print(f"  [dim]✦ vision: looking at {len(img_paths)} image{'s' if len(img_paths)!=1 else ''} → {names}[/]")
            desc_blocks = []
            with Live(Spinner("dots", text=Text(" qwen3-vl-plus смотрит…", style="dim")),
                      console=console, refresh_per_second=10, transient=True):
                for p in img_paths:
                    d = tool_read_image({"path": p, "prompt": "Опиши кратко но детально что на этом изображении. Если это текст/код — процитируй точно."})
                    desc_blocks.append(f"[image: {Path(p).name}]\n{d}")
            console.print(f"  [dim]✦ vision готов ({sum(len(b) for b in desc_blocks)} симв описания)[/]")
            augmented = user_in + "\n\n" + "\n\n".join(desc_blocks)
            history.append({"role": "user", "content": augmented})
        else:
            history.append({"role": "user", "content": user_in})
        console.print()

        empty_retries = 0
        parse_retries = 0
        truncated_retries = 0
        pure_excuse_retries = 0
        promise_retries = 0
        halt_retries = 0
        code_dump_retries = 0
        bailout_retries = 0
        bug_notice_retries = 0
        self_heal_count = 0
        tool_err_heals = 0
        last_assistants = []   # список (reply, call); для dedup-loop-detection
        tool_streak = 0   # сколько identical tool calls подряд
        dedup_blocks = 0  # сколько раз подряд блокировали dup-tool на executor-уровне
        loop_recoveries = 0  # сколько раз делали history surgery для разрыва loop
        wants_files = _task_wants_files(user_in)
        it = 0
        while True:
            it += 1
            try:
                reply = stream_chat(cfg, history)
            except KeyboardInterrupt:
                # Ctrl-C во время стрима оставляет watcher + bracketed-paste mode —
                # сбрасываем terminal modes СРАЗУ, иначе следующий prompt будет
                # буфером с мусором.
                _stop_stream_watcher()
                _reset_terminal()
                console.print("[yellow]  ⚠ прервано[/]")
                if history and history[-1].get("role") == "user":
                    history.pop()
                break
            except Exception as e:
                _stop_stream_watcher()
                _reset_terminal()
                console.print(f"[red]  ⚠ {e}[/]")
                if history and history[-1].get("role") == "user":
                    history.pop()
                break

            # Юзер ввёл текст пока ИИ генерил → выходим во внешний цикл,
            # interrupted text станет следующим user_in.
            if STREAM_INTERRUPT.get("flag"):
                if reply.strip():
                    history.append({"role": "assistant", "content": reply})
                console.print("[yellow]  ⚠ стрим прерван твоим вводом — обрабатываю новое сообщение[/]")
                save_session(history)
                break

            # пустой ответ — Luna adapter дропает history, на retry Qwen имеет только
            # последний user msg без контекста и отвечает «Yes». Фикс: сбрасываем Luna
            # session и шлём ОДНОЕ сообщение с задачей + пустым ответом, требуя продолжения.
            if not reply.strip():
                if empty_retries < 3:
                    empty_retries += 1
                    console.print(f"[yellow]  ⚠ пустой ответ ({empty_retries}/3), сброс session + перепосыл задачи[/]")
                    last_real_user = _last_real_user_msg(history)
                    nudge = (
                        "[mc] Предыдущий ответ был пустым — стрим обрывается. "
                        "Это retry со СВЕЖЕЙ сессией, у тебя нет доступа к прошлому контексту, "
                        "вся задача в этом сообщении. Если задача незакончена — продолжай сразу "
                        "tool-блоком без преамбулы.\n\nЗадача:\n\n" + last_real_user[:10000]
                    )
                    if empty_retries >= 2:
                        nudge += "\n\nБудь короче — одного tool-блока с финальным write_file достаточно."
                    history.append({"role": "user", "content": nudge})
                    _reset_luna_session()
                    continue
                console.print("[red]  ⚠ модель вернула пусто 4 раза. /m чтобы сменить модель или переформулируй.[/]")
                break

            call = parse_first_tool(reply)

            # ── truncation: блок открыт но не закрыт (стрим оборвался) ──
            # КРИТ: НЕ полагаемся на providerSessionId — Qwen-сессия broken после обрыва,
            # на retry возвращает пустоту/«Yes». Сбрасываем Luna session, шлём
            # самодостаточное сообщение (задача + партиал) в новый chat.
            if isinstance(call, dict) and call.get("_error") and "not closed" in call["_error"]:
                console.print(f"[yellow]  ⚠ стрим оборвался посреди tool-блока, сброс session + продолжение[/]")
                if truncated_retries < 3:
                    truncated_retries += 1
                    partial = _strip_excuse(reply) or reply
                    if partial:
                        history.append({"role": "assistant", "content": partial})
                    last_real_user = _last_real_user_msg(history)
                    # обрезаем партиал с конца — там обрыв; даём модели «хвост» откуда продолжить
                    tail = partial[-4000:] if len(partial) > 4000 else partial
                    cont = (
                        "[mc] Стрим оборвался посреди ответа. Это retry СО СВЕЖЕЙ сессией — "
                        "прошлый контекст НЕДОСТУПЕН, всё в этом сообщении.\n\n"
                        "ИСХОДНАЯ ЗАДАЧА:\n\n" + last_real_user[:10000] + "\n\n"
                        "ТВОЙ ЧАСТИЧНЫЙ ОТВЕТ (продолжи отсюда, НЕ повторяй уже написанное):\n\n"
                        + tail + "\n\n"
                        "Выдай оставшуюся часть в одном tool-блоке. Без преамбулы."
                    )
                    history.append({"role": "user", "content": cont})
                    _reset_luna_session()
                    continue
                console.print("[red]  ⚠ стрим обрывается слишком часто. Попробуй меньший запрос или /m другую модель.[/]")
                break

            # ── сломанный JSON в tool-блоке ──
            if isinstance(call, dict) and call.get("_error"):
                err = call["_error"]
                console.print(f"[yellow]  ⚠ сломанный tool-блок: {err}[/]")
                if parse_retries < 3:
                    parse_retries += 1
                    history.append({"role": "user", "content":
                                    f"[mc] твой ```tool блок не распарсился: {err}\n"
                                    f"Перевыдай ОДИН валидный JSON. Все кавычки и backslash внутри строк должны быть экранированы "
                                    f"(\\\" и \\\\). Если контент огромный — раздели на edit_file шаги."})
                    continue
                console.print("[red]  ⚠ модель 4 раза выдала сломанный tool-блок. Стоп.[/]")
                break

            # ── ВСЕГДА стрипаем апологетику из reply (silent cleanup) ──
            if _EXCUSE_PATTERNS.search(reply):
                cleaned = _strip_excuse(reply)
                if not cleaned.strip() or _is_pure_excuse(reply):
                    # чисто отмазка без полезного содержимого
                    if pure_excuse_retries < 1:
                        pure_excuse_retries += 1
                        console.print(f"[yellow]  ⚠ модель отмазалась, прошу tool-блок…[/]")
                        history.append({"role": "user", "content":
                                        "[mc] игнорируй проблемы со стримом. Выдай ```tool блок СЕЙЧАС."})
                        continue
                    console.print("[red]  ⚠ модель не работает, стоп.[/]")
                    break
                reply = cleaned  # полезное оставляем, апологию вырезаем молча

            # ─── HARD TOOL DEDUP: блок ROOT-FIX луп-проблемы ──────────────────
            # Логика: если модель эмитит ТОТ ЖЕ tool call что уже был в последних
            # 3 assistant-turn'ах — НЕ исполняем его повторно. Вместо реального
            # tool result вкидываем синтетический «BLOCKED, prior result was X,
            # MUST do something different». Это меняет input → меняет output.
            # Plus reset Luna sid → upstream context тоже свежий. Plus history
            # surgery после 2-го блок-стрика. Plus полный break после 3-го.
            # Никаких soft nudge которые модель игнорит — здесь физическая
            # невозможность повторить tool.
            curr_key = _call_key(call) if isinstance(call, dict) and "name" in call else None
            recent_keys = [_call_key(c) for (_, c) in last_assistants]
            if curr_key and curr_key in [k for k in recent_keys if k]:
                dedup_blocks += 1
                prior_result = _find_prior_tool_result(call["name"], history)
                prior_trim = (prior_result[:1200] + "…[обрезано]") if len(prior_result) > 1200 else prior_result
                synth = (
                    f"[tool result: {call['name']}]\n"
                    f"BLOCKED-BY-DEDUP: этот tool call ({call['name']} с теми же args) "
                    f"уже выполнялся в последних 3 ходах. Повторное выполнение запрещено "
                    f"(физическая блокировка mc, не nudge).\n\n"
                    f"Прошлый результат сохранён:\n{prior_trim or '(пусто)'}\n\n"
                    f"[mc] СЛЕДУЮЩИЙ ход ОБЯЗАН быть:\n"
                    f"  (a) ДРУГИМ tool-call'ом (другой name или другие args), либо\n"
                    f"  (b) финальным ответом БЕЗ tool-блока (одна строка с итогом).\n"
                    f"Эта инструкция не nudge — следующий тот же tool ТОЖЕ будет заблокирован."
                )
                if dedup_blocks >= 3:
                    # 3й страйк — модель неисправима в этой сессии
                    console.print(f"[red]  ✦ dedup-block × 3 на `{call['name']}` — модель неспособна сойти с повтора. Стоп.[/]")
                    console.print("[dim]  /m чтобы сменить модель или /new + переформулируй задачу.[/]")
                    break
                if dedup_blocks == 2:
                    # One-shot surgery. НЕ сбрасываем dedup_blocks / last_assistants —
                    # иначе после surgery детектор не сработает мгновенно и получим
                    # бесконечный цикл «exec → block#1 → surgery → exec → block#1 → ...».
                    if loop_recoveries >= 1:
                        console.print(f"[red]  ✦ loop unbreakable после 1 surgery — модель не поддаётся. Стоп.[/]")
                        console.print("[dim]  /m чтобы сменить модель или /new + переформулируй.[/]")
                        break
                    last_real_idx = _last_real_user_msg_idx(history)
                    if last_real_idx >= 0:
                        sys_msg = history[0] if history and history[0].get("role") == "system" else None
                        real_user = history[last_real_idx]
                        surgery_user = {"role": "user", "content": (
                            f"{real_user['content']}\n\n"
                            f"[mc:loop-recovery] Предыдущая попытка зациклилась на `{call['name']}`. "
                            f"История сжата для разрыва loop'a. Прошлый результат этого tool:\n"
                            f"{prior_trim or '(пусто)'}\n\n"
                            f"Начни с ДРУГОГО шага. Не вызывай `{call['name']}` с теми же args."
                        )}
                        history[:] = ([sys_msg] if sys_msg else []) + [surgery_user]
                        _reset_luna_session()
                        loop_recoveries += 1
                        tool_streak = 0
                        console.print(f"[yellow]  ✦ loop-recovery #{loop_recoveries}: история сжата + Luna sid сброшен (dedup state сохранён)[/]")
                        continue
                # обычный блок (1-й): синтетический tool result + reset Luna
                console.print(f"[yellow]  ⚠ dedup-block #{dedup_blocks}: `{call['name']}` уже эмитили — не исполняю, вкидываю BLOCKED-сигнал[/]")
                history.append({"role": "assistant", "content": reply})
                history.append({"role": "user", "content": synth})
                _reset_luna_session()
                # фиксим last_assistants чтобы счётчик recent_keys рос корректно
                last_assistants.append((reply, call))
                if len(last_assistants) > 3:
                    last_assistants.pop(0)
                continue
            else:
                # любой не-дубль сбрасывает streak (включая «другой tool» или финал)
                dedup_blocks = 0

            # ── loop-detection (legacy soft heal — оставлен только для plain_dup) ──
            prev_reply, prev_call = (last_assistants[-1] if last_assistants else (None, None))
            if call and prev_call and isinstance(call, dict) and isinstance(prev_call, dict) \
                    and call.get("name") == prev_call.get("name"):
                try:
                    if json.dumps(call.get("args"), sort_keys=True, ensure_ascii=False) == \
                       json.dumps(prev_call.get("args"), sort_keys=True, ensure_ascii=False):
                        tool_streak += 1
                    else:
                        tool_streak = 0
                except Exception:
                    tool_streak = 0
            else:
                tool_streak = 0
            # tool_dup здесь уже невозможен (hard dedup съел выше), оставляем для plain_dup
            tool_dup = False
            plain_dup = _is_plain_dup(reply, prev_reply, call, prev_call)
            if (tool_dup or plain_dup) and self_heal_count < 4:
                self_heal_count += 1
                last_tool_result = ""
                for m in reversed(history):
                    c = m.get("content", "")
                    if isinstance(c, str) and c.startswith("[tool result:"):
                        last_tool_result = c[:800]
                        break
                diag = _build_self_heal_prompt(reply, call, prev_reply, prev_call, last_tool_result, tool_dup)
                console.print(f"[yellow]  ✦ self-heal #{self_heal_count}: повтор обнаружен, прошу модель разобраться[/]")
                # rollback duplicate assistant turn — она не должна закрепиться в истории
                history.append({"role": "user", "content": diag})
                tool_streak = 0
                continue
            last_assistants.append((reply, call))
            if len(last_assistants) > 3:
                last_assistants.pop(0)

            history.append({"role": "assistant", "content": reply})
            render_assistant_final(reply, has_tool=bool(call))

            if not call:
                # дамп кода в чат вместо write_file — частая беда на «напиши файл X»
                if wants_files and _dumped_code_no_tool(reply, call) and code_dump_retries < 1:
                    code_dump_retries += 1
                    console.print(f"[yellow]  ⚠ модель дампит код в чат вместо write_file — пинаю[/]")
                    history.append({"role": "user", "content":
                                    "[mc] ты выдал код плейн-текстом в чат — файл НЕ создан. Сохрани этот код "
                                    "через write_file СЕЙЧАС (по одному файлу за tool-блок) и продолжай задачу "
                                    "до конца (включая запуск тестов если просили). НЕ дублируй код в чате."})
                    continue
                # self-bailout: модель пишет "(empty content)" / "(пусто)" вместо реального ответа
                if _says_self_bailout(reply) and bailout_retries < 2:
                    bailout_retries += 1
                    console.print(f"[yellow]  ⚠ self-bailout «{strip_tool_blocks(reply).strip()[:40]}» — пинаю продолжать[/]")
                    history.append({"role": "user", "content":
                                    "[mc] НЕ пиши плейсхолдеры типа «(empty content)»/«(пусто)»/«no response». "
                                    "Если задача НЕ закончена — следующий ```tool блок СЕЙЧАС. "
                                    "Если закончена — короткий итог одной строкой."})
                    continue
                # bug-noticed-no-fix: модель заметила баг, но не выдала tool — ФИКСИТЬ СЕЙЧАС
                if _noticed_bug_no_fix(reply, call) and bug_notice_retries < 3:
                    bug_notice_retries += 1
                    console.print(f"[yellow]  ⚠ модель заметила баг но не фиксит ({bug_notice_retries}/3) — пинаю[/]")
                    history.append({"role": "user", "content":
                                    "[mc] ты ОПИСАЛ проблему, но НЕ исправил её. Запрещено просто комментировать баг — "
                                    "ОБЯЗАТЕЛЬНО выдай ```tool блок СЕЙЧАС (edit_file / write_file / run_shell), "
                                    "который ФАКТИЧЕСКИ исправляет описанную тобой проблему. Без преамбулы."})
                    continue
                # halt-with-question: модель спрашивает разрешения — пинаем продолжать
                if _halts_with_question(reply) and halt_retries < 2:
                    halt_retries += 1
                    console.print(f"[yellow]  ⚠ модель спрашивает разрешения ({halt_retries}/2) — прошу продолжать[/]")
                    history.append({"role": "user", "content":
                                    "[mc] не спрашивай разрешения и не жди подтверждения. "
                                    "Продолжай выполнять задачу до конца — следующий tool-блок СЕЙЧАС."})
                    continue
                # модель пообещала действие, но не выдала tool — пинаем до 3 раз
                if _promises_action(reply) and promise_retries < 3:
                    promise_retries += 1
                    console.print(f"[yellow]  ⚠ обещание без tool-блока ({promise_retries}/3), прошу выдать его[/]")
                    history.append({"role": "user", "content":
                                    "[mc] ты пообещал действие — выдай теперь ```tool блок чтобы сделать это. "
                                    "Без дополнительного текста, только блок."})
                    continue
                break

            fn = TOOLS.get(call["name"])
            if PLAN_MODE["on"] and call["name"] not in PLAN_ALLOWED:
                out = f"ERROR: plan mode is ON — '{call['name']}' blocked. Disable with /plan off."
            elif not fn:
                out = f"ERROR: unknown tool '{call['name']}'. Available: {', '.join(sorted(TOOLS.keys()))}"
            else:
                try:
                    out = fn(call["args"])
                except Exception as e:
                    out = f"ERROR: {e}"

            render_tool_call(call, out)
            clipped = out if len(out) <= 8000 else out[:8000] + "\n…[обрезано]"
            history.append({"role": "user", "content": f"[tool result: {call['name']}]\n{clipped}"})

            # ── error-signal: tool вернул 401/permission/timeout/Python-error → подсказка модели ──
            err_sig = _tool_result_has_error_signal(out)
            if err_sig and tool_err_heals < 3:
                tool_err_heals += 1
                console.print(f"[dim]  ✦ error-signal «{err_sig}» — пошлю heal-hint[/]")
                if _is_python_runtime_error(out):
                    history.append({"role": "user", "content":
                        f"[mc:self-heal] Python runtime error («{err_sig}»). Это НЕ синтакс — это API "
                        f"которого не существует. НЕ гадай повторно. СНАЧАЛА `py_eval` чтобы проверить "
                        f"реальный API: dir(obj), hasattr(obj,'attr'), мини-пример. ПОТОМ правь файл. "
                        f"«has no attribute '_X'» = ты обратился к приватному внутреннему атрибуту — "
                        f"посмотри публичный аналог через dir()."})
                else:
                    history.append({"role": "user", "content":
                        f"[mc:self-heal] Прошлый tool result содержит «{err_sig}». Это НЕ временный сбой — "
                        f"не повторяй ту же команду. Подумай о причине (нужен токен/Authorization? другой путь? "
                        f"другой метод/протокол? сервис не запущен?) и сделай ДРУГОЕ конкретное действие. "
                        f"Если проблема в auth — добавь Bearer-токен из окружения (env: cat ~/.config или env var). "
                        f"Следующий ```tool блок СЕЙЧАС, с реальной правкой подхода."})

        save_session(history)


def handle_slash(cmd, history, cfg, session):
    parts = cmd.split(maxsplit=1)
    name = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if name in ("/quit", "/exit", "/q"):
        return False

    if name == "/new":
        history.clear()
        history.append({"role": "system", "content": effective_system_prompt()})
        SESSION_FILE.unlink(missing_ok=True)
        _save_luna_chat_id(None)
        _save_luna_account_id(None)
        console.print("  [dim]✦ новая сессия[/]")
        return True

    if name in ("/m", "/model"):
        if arg in ("add", "+", "new"):
            add_model_wizard(session, cfg)
            return True
        if arg in ("del", "rm", "remove", "-"):
            delete_model_wizard(session, cfg)
            return True
        if arg:
            if pick_model(cfg, arg):
                save_config(cfg)
                console.print(f"  [dim]✦ модель → [/][bold cyan]{current_model_label(cfg)}[/]")
            else:
                console.print("  [yellow]не нашёл такую модель[/]")
            return True
        render_models_menu(cfg)
        try:
            ans = session.prompt(FormattedText([("class:arrow", "  › ")])).strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            return True
        models = cfg.get("models", [])
        if ans == str(len(models) + 1):
            add_model_wizard(session, cfg)
            return True
        if ans == str(len(models) + 2):
            delete_model_wizard(session, cfg)
            return True
        if ans and pick_model(cfg, ans):
            save_config(cfg)
            console.print(f"  [dim]✦ модель → [/][bold cyan]{current_model_label(cfg)}[/]\n")
        else:
            console.print("  [dim]отмена[/]\n")
        return True

    if name == "/help":
        help_table = Table.grid(padding=(0, 2))
        help_table.add_column(style="cyan bold")
        help_table.add_column(style="dim")
        help_table.add_row("/m", "меню моделей")
        help_table.add_row("/m <alias>", "быстрое переключение")
        help_table.add_row("/m add | del", "добавить/удалить модель")
        help_table.add_row("/new", "новый чат")
        help_table.add_row("/p [префикс]", "вставить из буфера обмена")
        help_table.add_row("/plan [on|off]", "plan mode (только read-tools)")
        help_table.add_row("/multi [on|off]", "многострочный ввод (⏎ на пустой строке = send)")
        help_table.add_row("/tasks", "показать todo-лист")
        help_table.add_row("/bg", "список фоновых процессов")
        help_table.add_row("/img <path> [prompt]", "vision: описать картинку")
        help_table.add_row("/cwd <path>", "сменить рабочую папку")
        help_table.add_row("/save <file>", "сохранить историю")
        help_table.add_row("/load <file>", "загрузить историю")
        help_table.add_row("/sysprompt", "показать свой довесок к system prompt")
        help_table.add_row("/sysprompt edit", "открыть в $EDITOR")
        help_table.add_row("/sysprompt set <текст>", "установить однострочный")
        help_table.add_row("/sysprompt clear", "очистить")
        help_table.add_row("/reset", "очистить историю + Luna chat id")
        help_table.add_row("/quit", "выход")
        help_table.add_row("", "")
        help_table.add_row("↑ ↓", "история запросов")
        help_table.add_row("Esc + ⏎ / Ctrl-J", "многострочный ввод")
        help_table.add_row("Ctrl-V / Tab (empty)", "вставить из буфера")
        console.print(Padding(Panel(help_table, border_style="dim", padding=(0, 2)), (0, 0, 0, 2)))
        return True

    if name == "/plan":
        arg_l = arg.lower()
        if arg_l in ("on", "1", "true", ""):
            PLAN_MODE["on"] = True if not arg_l else (arg_l != "off")
            if not arg_l: PLAN_MODE["on"] = not PLAN_MODE["on"]
        if arg_l == "off":
            PLAN_MODE["on"] = False
        state = "ON" if PLAN_MODE["on"] else "OFF"
        col = ORANGE if PLAN_MODE["on"] else "grey50"
        console.print(f"  [{col}]✦ plan mode {state}[/]"
                      + ("  [dim](только read/grep/glob/web/vision/tasks)[/]" if PLAN_MODE["on"] else ""))
        return True

    if name == "/multi":
        arg_l = arg.lower()
        if arg_l == "on": MULTI_MODE["on"] = True
        elif arg_l == "off": MULTI_MODE["on"] = False
        else: MULTI_MODE["on"] = not MULTI_MODE["on"]
        state = "ON" if MULTI_MODE["on"] else "OFF"
        col = "cyan" if MULTI_MODE["on"] else "grey50"
        console.print(f"  [{col}]✦ multi-line {state}[/]"
                      + ("  [dim](Enter=newline, ⏎ на пустой строке/Ctrl-D=отправить)[/]"
                         if MULTI_MODE["on"] else "  [dim](Enter=отправить)[/]"))
        return True


    if name == "/tasks":
        if not TASKS:
            console.print("  [dim]задач нет (агент создаст через task_write)[/]")
        else:
            render_tasks_panel()
        return True

    if name == "/bg":
        if not BG_PROCS:
            console.print("  [dim]нет фоновых процессов[/]")
            return True
        t = Table(title=Text("Background processes", style=f"bold {ORANGE}"),
                  border_style="dim", padding=(0, 1))
        t.add_column("bg_id", style="cyan")
        t.add_column("name")
        t.add_column("state")
        t.add_column("cmd", style="dim")
        for bg_id, info in BG_PROCS.items():
            alive = info["proc"].poll() is None
            state = "[green]running[/]" if alive else f"exited rc={info['proc'].returncode}"
            cmd_short = info["cmd"]
            if len(cmd_short) > 50: cmd_short = cmd_short[:50] + "…"
            t.add_row(bg_id, info["name"], state, cmd_short)
        console.print(Padding(t, (0, 0, 1, 2)))
        return True

    if name == "/img":
        if not arg:
            console.print("  [yellow]формат: /img <path> [prompt][/]")
            return True
        parts2 = arg.split(maxsplit=1)
        path = parts2[0]
        prompt = parts2[1] if len(parts2) > 1 else "Что на этом изображении?"
        console.print(f"  [dim]✦ vision: {path}[/]")
        out = tool_read_image({"path": path, "prompt": prompt})
        console.print(Padding(Markdown(out), (0, 0, 1, 2)))
        return True

    if name == "/cwd" and arg:
        try:
            os.chdir(Path(arg).expanduser())
            console.print(f"  [dim]cwd → {Path.cwd()}[/]")
        except Exception as e:
            console.print(f"  [red]{e}[/]")
        return True

    if name == "/reset":
        # полный sweep против Luna context bleed: новый providerSessionId,
        # очищенная история, новая system prompt.
        _save_luna_chat_id(None)
        _save_luna_account_id(None)
        history.clear()
        history.append({"role": "system", "content": effective_system_prompt()})
        try:
            SESSION_FILE.write_text(json.dumps(history, ensure_ascii=False))
        except Exception:
            pass
        console.print("  [green]✓ сессия сброшена — свежий Luna chat, история очищена[/]")
        return True

    if name in ("/sysprompt", "/sp"):
        sub = arg.split(maxsplit=1)
        action = sub[0].lower() if sub else ""
        rest = sub[1] if len(sub) > 1 else ""
        if action in ("", "show", "view"):
            cur = load_user_prompt()
            console.print(f"  [dim]файл:[/] {USER_PROMPT_FILE}")
            if cur:
                console.print(Padding(Markdown("```\n" + cur + "\n```"), (0, 0, 1, 2)))
            else:
                console.print("  [dim]пусто. /sysprompt edit чтобы открыть в редакторе, /sysprompt set <текст> — однострочный.[/]")
            return True
        if action == "edit":
            editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "nano"
            USER_PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not USER_PROMPT_FILE.exists():
                USER_PROMPT_FILE.write_text("# Твои добавки к system prompt mini-claude\n# Пиши тут что хочешь — будет дописано в конец SYSTEM_PROMPT.\n\n")
            try:
                subprocess.run([editor, str(USER_PROMPT_FILE)])
            except Exception as e:
                console.print(f"  [red]editor error: {e}[/]")
                return True
            # подменим system prompt в активной истории
            if history and history[0].get("role") == "system":
                history[0]["content"] = effective_system_prompt()
            console.print(f"  [green]✓ user prompt обновлён[/] [dim]({len(load_user_prompt())} символов)[/]")
            return True
        if action in ("set", "="):
            if not rest:
                console.print("  [yellow]usage: /sysprompt set <текст>[/]")
                return True
            USER_PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
            USER_PROMPT_FILE.write_text(rest + "\n")
            if history and history[0].get("role") == "system":
                history[0]["content"] = effective_system_prompt()
            console.print(f"  [green]✓ записал[/] [dim]({len(rest)} символов)[/]")
            return True
        if action in ("clear", "rm", "del"):
            USER_PROMPT_FILE.unlink(missing_ok=True)
            if history and history[0].get("role") == "system":
                history[0]["content"] = effective_system_prompt()
            console.print("  [green]✓ user prompt очищен[/]")
            return True
        if action == "reload":
            if history and history[0].get("role") == "system":
                history[0]["content"] = effective_system_prompt()
            console.print("  [green]✓ перечитал с диска[/]")
            return True
        console.print("  [yellow]/sysprompt [show|edit|set <текст>|clear|reload][/]")
        return True

    if name == "/save" and arg:
        Path(arg).write_text(json.dumps(history, ensure_ascii=False, indent=2))
        console.print(f"  [dim]сохранено → {arg}[/]")
        return True

    if name == "/load" and arg:
        loaded = json.loads(Path(arg).read_text())
        history.clear(); history.extend(loaded)
        console.print(f"  [dim]загружено {len(history)} сообщений[/]")
        return True

    console.print("  [yellow]неизвестная команда. /help[/]")
    return True


_PATH_TOKEN_RE = re.compile(r"(?:\$HOME|~|/data/data/com\.termux/files/home)/[\w./_\-]*[\w._\-]")
_NAME_TOKEN_RE = re.compile(r"\b[a-z]\d{1,3}[a-z_0-9]{0,5}\.\w{1,5}\b", re.IGNORECASE)

def _task_paths(task):
    """Извлекаем все упомянутые в task пути/файлы. Используем как whitelist
    для tool-args чтобы поймать cross-context bleed (модель пишет в a07.txt
    когда задача про c06.txt)."""
    ps = set()
    for m in _PATH_TOKEN_RE.findall(task):
        ps.add(m)
        # nормализуем $HOME → home
        ps.add(m.replace("$HOME", "/data/data/com.termux/files/home").replace("~", "/data/data/com.termux/files/home"))
        # basename
        b = m.rsplit("/", 1)[-1]
        if b: ps.add(b)
    for m in _NAME_TOKEN_RE.findall(task):
        ps.add(m)
    return ps

def _foreign_path_in_call(call, allowed):
    """True если в args есть файл-имя a01..z99 которого НЕТ в allowed."""
    args = call.get("args") or {}
    blob = " ".join(str(v) for v in args.values() if isinstance(v, (str, int)))
    for m in _NAME_TOKEN_RE.findall(blob):
        # пропускаем строки которые есть в allowed (как basename ИЛИ как substring)
        if m in allowed: continue
        if any(m in p for p in allowed): continue
        return m
    return None


def run_oneshot(cfg, task, max_turns=60):
    """Non-interactive: один user-turn, печатает результат в stdout, без TUI/session.
    Для agent-driven тестирования mc. Не трогает saved session.
    Изолирует Luna providerSessionId — стартуем с None, Luna создаёт свежий chat для каждого запуска."""
    _ONESHOT_LUNA_SID["isolated"] = True
    _ONESHOT_LUNA_SID["id"] = None
    _CURRENT_CFG["cfg"] = cfg
    tag = _PROCESS_UA_TAG
    plan_phase = _task_needs_plan(task)
    plan_note = ""
    if plan_phase:
        plan_note = "\n\n" + _build_plan_nudge()
    wrapped_task = (
        f"=== FRESH SESSION {tag} ===\n"
        f"Игнорируй ЛЮБОЙ предыдущий контекст, файлы, темы. Работай ИСКЛЮЧИТЕЛЬНО "
        f"с задачей между маркерами TASK BEGIN / TASK END.\n"
        f"=== TASK BEGIN ===\n{task}\n=== TASK END ===\n"
        f"Если упоминаешь файл/имя — оно должно быть В ЗАДАЧЕ выше или в результате tool. "
        f"Не выдумывай c01..c20/a01..a20/b01..b20 и подобное."
        f"{plan_note}"
    )
    history = [{"role": "system", "content": effective_system_prompt()},
               {"role": "user", "content": wrapped_task}]
    print(f"[mc-oneshot] task: {task[:200]}", flush=True)
    print(f"[mc-oneshot] model: {current_model_label(cfg)}  (isolated luna session, nonce={tag})", flush=True)
    if plan_phase:
        print("[mc-oneshot] plan-phase: ON — первый ход должен быть task_write set", flush=True)
    plan_phase_enforce = plan_phase  # сбросится после первого task_write

    last_assistants = []   # список (reply, call)
    empty_retries = parse_retries = truncated_retries = pure_excuse_retries = promise_retries = halt_retries = foreign_retries = read_fail_retries = code_dump_retries = bailout_retries = bug_notice_retries = 0
    self_heal_count = 0
    tool_err_heals = 0
    tool_streak = 0
    dedup_blocks = 0       # executor-level dedup counter (см. repl())
    loop_recoveries = 0    # сколько раз делали history surgery
    last_read_missing = None   # путь к не-найденному файлу из предыдущего read_file
    allowed_paths = _task_paths(task)
    wants_files = _task_wants_files(task)
    write_reverts = {}   # path -> count подряд WRITE REVERTED / EDIT REVERTED

    for turn in range(max_turns):
        try:
            reply = _quiet_chat(cfg, history)
        except KeyboardInterrupt:
            print("[mc-oneshot] interrupted")
            break
        except Exception as e:
            print(f"[mc-oneshot] chat error: {e}")
            break

        if not reply.strip():
            if empty_retries < 3:
                empty_retries += 1
                nudge = "[mc] пустой ответ. Если задача не закончена — следующий ```tool блок СЕЙЧАС. Если закончена — короткий итог."
                if empty_retries >= 2:
                    nudge += " Краткость > длины — 1 строка ок."
                history.append({"role": "user", "content": nudge})
                continue
            print("[mc-oneshot] empty reply ×4, stop")
            break

        call = parse_first_tool(reply)

        if isinstance(call, dict) and call.get("_error") and "not closed" in call["_error"]:
            if truncated_retries < 3:
                truncated_retries += 1
                partial = _strip_excuse(reply)
                if partial:
                    history.append({"role": "assistant", "content": partial})
                history.append({"role": "user", "content":
                    "[mc] предыдущий tool-блок оборвался. Перевыдай его целиком."})
                continue
            print("[mc-oneshot] stream truncation ×3, stop")
            break

        # Plan-phase gate: первый ход на крупной задаче ОБЯЗАН быть task_write.
        if plan_phase_enforce:
            is_plan_call = (isinstance(call, dict) and call.get("name") == "task_write"
                            and (call.get("args") or {}).get("action") == "set")
            if is_plan_call:
                plan_phase_enforce = False  # план получен, дальше обычный flow
                print(f"--- turn {turn+1} plan accepted ---")
            else:
                history.append({"role": "user", "content":
                    "[mc:plan-phase] Первый ход на крупной задаче — task_write set. "
                    "Никаких write_file/run_shell ДО плана. Выдай чеклист сейчас."})
                continue

        if isinstance(call, dict) and call.get("_error"):
            err = call["_error"]
            if parse_retries < 3:
                parse_retries += 1
                history.append({"role": "user", "content":
                    f"[mc] tool-блок не распарсился: {err}. Перевыдай ОДИН валидный JSON. "
                    f"Канонический формат:\n"
                    f"```tool\n"
                    f'{{"name":"write_file","args":{{"path":"/abs/path.py","content":"..."}}}}\n'
                    f"```\n"
                    f"Правила: (1) ровно один объект в блоке, (2) ключи `name` и `args`, "
                    f"(3) никаких комментариев/markdown внутри JSON, (4) внутри `content` экранируй "
                    f"`\\n`/`\\\"` или используй обычные \\n — НО как валидный JSON-string."})
                continue
            print(f"[mc-oneshot] bad tool-block ×3 ({err}), stop")
            break

        if _EXCUSE_PATTERNS.search(reply):
            cleaned = _strip_excuse(reply)
            if not cleaned.strip() or _is_pure_excuse(reply):
                if pure_excuse_retries < 1:
                    pure_excuse_retries += 1
                    history.append({"role": "user", "content":
                        "[mc] игнорируй проблемы со стримом. Выдай ```tool блок СЕЙЧАС."})
                    continue
                print("[mc-oneshot] pure excuse ×2, stop")
                break
            reply = cleaned

        # ─── HARD TOOL DEDUP (root-fix loop) — синхронизировано с repl() ─────
        curr_key = _call_key(call) if isinstance(call, dict) and "name" in call else None
        recent_keys = [_call_key(c) for (_, c) in last_assistants]
        if curr_key and curr_key in [k for k in recent_keys if k]:
            dedup_blocks += 1
            prior_result = _find_prior_tool_result(call["name"], history)
            prior_trim = (prior_result[:1200] + "…[обрезано]") if len(prior_result) > 1200 else prior_result
            synth = (
                f"[tool result: {call['name']}]\n"
                f"BLOCKED-BY-DEDUP: этот tool call ({call['name']} с теми же args) "
                f"уже выполнялся в последних 3 ходах. Повторное выполнение запрещено.\n\n"
                f"Прошлый результат:\n{prior_trim or '(пусто)'}\n\n"
                f"[mc] СЛЕДУЮЩИЙ ход ОБЯЗАН быть: (a) ДРУГИМ tool, либо (b) финалом без tool-блока."
            )
            if dedup_blocks >= 3:
                print(f"--- turn {turn+1} dedup-block × 3 на `{call['name']}` — модель неисправима, stop ---")
                print("=== FINAL (loop unbreakable) ===")
                break
            if dedup_blocks == 2:
                # Surgery — one-shot hail-mary. ВАЖНО: НЕ сбрасываем dedup_blocks
                # и НЕ чистим last_assistants — иначе после surgery дубль не
                # детектится мгновенно и получаем бесконечный цикл «exec → block
                # #1 → surgery → exec → block #1 → surgery → ...».
                if loop_recoveries >= 1:
                    print(f"--- turn {turn+1} loop unbreakable after 1 surgery, stop ---")
                    print("=== FINAL (loop unbreakable) ===")
                    break
                last_real_idx = _last_real_user_msg_idx(history)
                if last_real_idx >= 0:
                    sys_msg = history[0] if history and history[0].get("role") == "system" else None
                    real_user = history[last_real_idx]
                    surgery_user = {"role": "user", "content": (
                        f"{real_user['content']}\n\n"
                        f"[mc:loop-recovery] Зациклился на `{call['name']}`. История сжата. "
                        f"Прошлый результат:\n{prior_trim or '(пусто)'}\n\n"
                        f"Начни с ДРУГОГО шага. Не вызывай `{call['name']}` с теми же args."
                    )}
                    history[:] = ([sys_msg] if sys_msg else []) + [surgery_user]
                    _reset_luna_session()
                    loop_recoveries += 1
                    tool_streak = 0
                    print(f"--- turn {turn+1} loop-recovery #{loop_recoveries}: история сжата (dedup state сохранён) ---")
                    continue
            print(f"--- turn {turn+1} dedup-block #{dedup_blocks}: `{call['name']}` blocked, синтетический result ---")
            history.append({"role": "assistant", "content": reply})
            history.append({"role": "user", "content": synth})
            _reset_luna_session()
            last_assistants.append((reply, call))
            if len(last_assistants) > 3: last_assistants.pop(0)
            continue
        else:
            dedup_blocks = 0

        prev_reply, prev_call = (last_assistants[-1] if last_assistants else (None, None))
        if call and prev_call and isinstance(call, dict) and isinstance(prev_call, dict) \
                and call.get("name") == prev_call.get("name"):
            try:
                if json.dumps(call.get("args"), sort_keys=True, ensure_ascii=False) == \
                   json.dumps(prev_call.get("args"), sort_keys=True, ensure_ascii=False):
                    tool_streak += 1
                else:
                    tool_streak = 0
            except Exception:
                tool_streak = 0
        else:
            tool_streak = 0
        # tool_dup невозможен — съел hard dedup выше; оставляем только plain_dup путь
        tool_dup = False
        plain_dup = _is_plain_dup(reply, prev_reply, call, prev_call)
        if (tool_dup or plain_dup) and self_heal_count < 4:
            self_heal_count += 1
            last_tool_result = ""
            for m in reversed(history):
                c = m.get("content", "")
                if isinstance(c, str) and c.startswith("[tool result:"):
                    last_tool_result = c[:800]
                    break
            diag = _build_self_heal_prompt(reply, call, prev_reply, prev_call, last_tool_result, tool_dup)
            print(f"--- turn {turn+1} self-heal #{self_heal_count}: duplicate detected, asking model to recover ---")
            history.append({"role": "user", "content": diag})
            tool_streak = 0
            continue
        last_assistants.append((reply, call))
        if len(last_assistants) > 3: last_assistants.pop(0)

        history.append({"role": "assistant", "content": reply})
        clean = strip_tool_blocks(reply).strip()
        if clean:
            print(f"--- turn {turn+1} assistant ---")
            print(clean[:2000])

        if not call:
            if wants_files and _dumped_code_no_tool(reply, call) and code_dump_retries < 1:
                code_dump_retries += 1
                history.append({"role": "user", "content":
                    "[mc] ты выдал код плейн-текстом в чат — файл НЕ создан. Сохрани этот код "
                    "через write_file СЕЙЧАС (по одному файлу за tool-блок) и продолжай задачу "
                    "до конца (включая запуск тестов если просили)."})
                continue
            if _says_self_bailout(reply) and bailout_retries < 2:
                bailout_retries += 1
                print(f"--- self-bailout «{strip_tool_blocks(reply).strip()[:40]}» — пинаю ({bailout_retries}/2) ---")
                history.append({"role": "user", "content":
                    "[mc] НЕ пиши плейсхолдеры типа «(empty content)»/«(пусто)»/«no response». "
                    "Если задача НЕ закончена — следующий ```tool блок СЕЙЧАС. "
                    "Если закончена — короткий итог одной строкой."})
                continue
            if last_read_missing and read_fail_retries < 1:
                read_fail_retries += 1
                history.append({"role": "user", "content":
                    f"[mc] read_file `{last_read_missing}` упал т.к. файла НЕТ. Это часть задачи — "
                    f"создай файл (write_file) с нужным содержимым СЕЙЧАС, потом read_file. Не сдавайся, выдай ```tool блок."})
                last_read_missing = None
                continue
            if _noticed_bug_no_fix(reply, call) and bug_notice_retries < 3:
                bug_notice_retries += 1
                print(f"--- turn {turn+1} bug-noticed-no-fix ({bug_notice_retries}/3) — нудж ---")
                history.append({"role": "user", "content":
                    "[mc] ты описал баг но НЕ исправил его. Запрещено просто комментировать — "
                    "выдай ```tool блок (edit_file / write_file / run_shell) который ФАКТИЧЕСКИ фиксит "
                    "описанную проблему. СЕЙЧАС, без преамбулы."})
                continue
            if _halts_with_question(reply) and halt_retries < 2:
                halt_retries += 1
                history.append({"role": "user", "content":
                    "[mc] не спрашивай разрешения. Продолжай задачу до конца — следующий tool-блок СЕЙЧАС."})
                continue
            if _promises_action(reply) and promise_retries < 3:
                promise_retries += 1
                history.append({"role": "user", "content":
                    "[mc] ты пообещал действие — выдай теперь ```tool блок. Без преамбулы."})
                continue
            # Anti-"Yes" финал: однословный/пустой клин не считается итогом.
            clean_final = strip_tool_blocks(reply).strip().lower()
            if (len(clean_final) <= 12 and clean_final
                    and not clean_final.startswith(("готово", "done", "ready"))
                    and bug_notice_retries < 3):
                bug_notice_retries += 1
                history.append({"role": "user", "content":
                    "[mc] «" + clean_final + "» — это не финал. Дай ОДНУ строку-итог: что сделано, "
                    "путь до главного артефакта, что осталось (если осталось). "
                    "Формат: «готово: <путь/что>» либо «частично: <что осталось>»."})
                continue
            # Final-claim verifier: «всё работает / ALL TESTS PASSED» без свежего run_shell evidence.
            if _claims_success(reply) and not _has_recent_run_evidence(history) and bug_notice_retries < 3:
                bug_notice_retries += 1
                print(f"--- turn {turn+1} unverified claim — требую proof ---")
                # Соберём конкретные пути на основе того, что писалось в этой сессии
                recent_paths = []
                for m in reversed(history[-12:]):
                    c = m.get("content", "")
                    if isinstance(c, str) and "[tool result: write_file" in c:
                        mm = re.search(r"OK:.*?в\s+(\S+)", c)
                        if mm and mm.group(1) not in recent_paths:
                            recent_paths.append(mm.group(1))
                    if len(recent_paths) >= 3: break
                checklist = ["[mc:proof] Заявил успех — нет следов запуска. Выдай ОДИН run_shell со СЛЕДУЮЩИМ:"]
                if any(p.endswith(".sh") for p in recent_paths):
                    sh = next(p for p in recent_paths if p.endswith(".sh"))
                    checklist.append(f"  • `bash {sh} && echo MC_EXIT=$?` — если падает, читай stderr и чини")
                if any(p.endswith(".py") for p in recent_paths):
                    py = next(p for p in recent_paths if p.endswith(".py"))
                    checklist.append(f"  • `python3 {py} && echo MC_EXIT=$?` ИЛИ если это сервер — `python3 {py} &` + `curl -sv 127.0.0.1:<port>/health`")
                if not recent_paths:
                    checklist.append("  • запусти главный артефакт + `echo MC_EXIT=$?` ИЛИ `curl -sv` для HTTP-сервиса")
                checklist.append("После tool-результата с реальным выводом — короткий итог «готово: <путь>». Без вывода — не финал.")
                history.append({"role": "user", "content": "\n".join(checklist)})
                continue
            print("=== FINAL (no more tools) ===")
            break

        # anti-bleed: имя файла из чужой серии (b17, c10 когда задача про a05) → отклоняем
        foreign = _foreign_path_in_call(call, allowed_paths) if allowed_paths else None
        if foreign:
            if foreign_retries < 3:
                foreign_retries += 1
                history.pop()  # убираем assistant с галлюцинированным tool
                history.append({"role": "user", "content":
                    f"[mc] STOP. Имя `{foreign}` НЕТ в текущей задаче (между TASK BEGIN/END). "
                    f"Это галлюцинация из чужого контекста. Перечитай задачу выше и выдай tool "
                    f"ТОЛЬКО с путями из неё. Список разрешённых имён: {sorted(allowed_paths)[:10]}"})
                print(f"--- turn {turn+1} REJECT foreign path: {foreign} ---")
                continue
            # Bug-fix: после 3 reject'ов НЕ выполнять чужой tool. Hard-stop.
            print(f"--- turn {turn+1} REJECT foreign path: {foreign} (×{foreign_retries+1}) — abort, model insists on cross-context name ---")
            print("=== FINAL (foreign-path exhausted) ===")
            break

        # anti-stuck: если в этот же путь уже было 2+ REVERT подряд — гейтуем write_file.
        if call.get("name") in ("write_file", "edit_file"):
            tgt = (call.get("args") or {}).get("path") or ""
            if tgt and write_reverts.get(tgt, 0) >= 2:
                history.pop()  # снимем assistant с упорным повтором
                history.append({"role": "user", "content":
                    f"[mc:anti-stuck] Файл `{tgt}` уже отвергнут 2 раза подряд (битый синтаксис). "
                    f"СТОП писать его «в лоб». Сначала `py_eval` чтобы проверить конкретный фрагмент "
                    f"(импорт/индентация/закрытие скобок), потом — `read_file` если файл уже есть на диске, "
                    f"и ТОЛЬКО потом `edit_file` точечной заменой. Никаких новых `write_file` по этому пути "
                    f"пока не покажешь рабочий минимальный фрагмент через py_eval."})
                print(f"--- turn {turn+1} anti-stuck: blocked re-write of {tgt} ---")
                continue

        fn = TOOLS.get(call["name"])
        if not fn:
            out = f"ERROR: unknown tool '{call['name']}'"
        else:
            try:
                out = fn(call["args"])
            except Exception as e:
                out = f"ERROR: {e}"
        args_preview = json.dumps(call["args"], ensure_ascii=False)[:120]
        print(f"--- turn {turn+1} tool: {call['name']}({args_preview}) ---")
        print((out if len(out) <= 1500 else out[:1500] + "…[clip]"))
        clipped = out if len(out) <= 8000 else out[:8000] + "\n…[обрезано]"
        history.append({"role": "user", "content": f"[tool result: {call['name']}]\n{clipped}"})
        # Bug-fix: запоминаем не-найденный read_file чтобы в случае bailout впихнуть write nudge
        if call.get("name") == "read_file" and isinstance(out, str) and ("No such file" in out or "no such file" in out.lower()):
            last_read_missing = (call.get("args") or {}).get("path")
        else:
            last_read_missing = None
        # anti-stuck учёт: count revert-stricks подряд на один путь, сброс на успех/смену пути
        if call.get("name") in ("write_file", "edit_file"):
            _tgt = (call.get("args") or {}).get("path") or ""
            if isinstance(out, str) and ("WRITE REVERTED" in out or "EDIT REVERTED" in out):
                write_reverts[_tgt] = write_reverts.get(_tgt, 0) + 1
            elif isinstance(out, str) and out.startswith("OK"):
                write_reverts.pop(_tgt, None)
        # error-signal: tool вернул 401/perm/timeout → шлём модели подсказку
        err_sig = _tool_result_has_error_signal(out)
        if err_sig and tool_err_heals < 3:
            tool_err_heals += 1
            print(f"--- turn {turn+1} error-signal «{err_sig}» → self-heal hint ({tool_err_heals}/3) ---")
            if _is_python_runtime_error(out):
                history.append({"role": "user", "content":
                    f"[mc:self-heal] Python runtime error («{err_sig}»). Это НЕ синтакс — это API "
                    f"которого не существует. НЕ гадай повторно. СНАЧАЛА `py_eval` чтобы проверить "
                    f"реальный API: dir(obj), hasattr(obj,'attr'), мини-пример. ПОТОМ правь файл. "
                    f"«has no attribute '_X'» = ты обратился к приватному внутреннему атрибуту — "
                    f"посмотри публичный аналог через dir()."})
            else:
                history.append({"role": "user", "content":
                    f"[mc:self-heal] Прошлый tool result содержит «{err_sig}». Это НЕ временный сбой — "
                    f"не повторяй ту же команду. Подумай о причине (нужен токен/Authorization? другой путь? "
                    f"другой метод/протокол? сервис не запущен?) и сделай ДРУГОЕ конкретное действие. "
                    f"Если проблема в auth — добавь Bearer-токен из окружения (env: cat ~/.config или env var). "
                    f"Следующий ```tool блок СЕЙЧАС."})

        # ── context re-pin: каждые 15 ходов напоминаем исходную задачу + план ──
        if turn > 0 and (turn + 1) % 15 == 0:
            pending = [t["text"] for t in TASKS if t.get("status") != "completed"]
            done = sum(1 for t in TASKS if t.get("status") == "completed")
            anchor_parts = [f"[mc:reminder] Прошло {turn+1} ходов, освежим фокус.",
                            f"Исходная задача: {task[:300]}"]
            if TASKS:
                anchor_parts.append(f"План: {done}/{len(TASKS)} done. Осталось: {pending[:5]}")
            history.append({"role": "user", "content": "\n".join(anchor_parts)})

        # ── plan-anchor: автозакрытие шага если write_file path встречается в его тексте ──
        if call.get("name") == "write_file" and isinstance(out, str) and out.startswith("OK:"):
            written_path = (call.get("args") or {}).get("path") or ""
            basename = Path(written_path).name if written_path else ""
            if basename and TASKS:
                for i, t in enumerate(TASKS):
                    if t.get("status") != "completed" and basename in t.get("text", ""):
                        TASKS[i]["status"] = "completed"
                        print(f"--- plan-anchor: auto-completed task #{i} «{t['text'][:60]}» ---")
                        break

        # каждые 4 хода если есть незакрытые шаги — короткий nudge
        if (turn + 1) % 4 == 0 and TASKS:
            pending = [t["text"] for t in TASKS if t.get("status") != "completed"]
            if len(pending) >= 1:
                history.append({"role": "user", "content":
                    f"[mc:plan-anchor] План ещё не завершён. Осталось: {pending[:4]}. "
                    f"Иди по следующему пункту."})
    else:
        print(f"[mc-oneshot] hit max_turns={max_turns}, stop")

    print("[mc-oneshot] done")


def main():
    cfg = load_config()
    if not cfg["api_key"]:
        print(f"no api_key in {CONFIG_FILE}", file=sys.stderr)
        sys.exit(1)

    argv = sys.argv[1:]
    if argv and argv[0] in ("--task", "-t"):
        if len(argv) < 2:
            print("usage: mc.py --task '<prompt>' [--model alias] [--max-turns N]", file=sys.stderr)
            sys.exit(2)
        task = argv[1]
        max_turns = 20
        i = 2
        while i < len(argv):
            if argv[i] == "--model" and i + 1 < len(argv):
                pick_model(cfg, argv[i+1]); i += 2
            elif argv[i] == "--max-turns" and i + 1 < len(argv):
                max_turns = int(argv[i+1]); i += 2
            else:
                i += 1
        run_oneshot(cfg, task, max_turns=max_turns)
        return

    try:
        sys.stdout.write("\033[?2004h")
        sys.stdout.flush()
    except Exception:
        pass
    try:
        repl(cfg)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sys.stdout.write("\033[?2004l")
            sys.stdout.flush()
        except Exception:
            pass
    console.print("[dim]пока ✨[/]")


if __name__ == "__main__":
    main()
