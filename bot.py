"""Telegram AI chat bot (agent-style) using free OpenRouter models.

Runs inside GitHub Actions via long polling (getUpdates) - no public server.
Enhanced with inline keyboards (colored buttons), commands, typing indicator,
a thinking spinner with a stop button, and tool calling.
"""

import json
import logging
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Free OpenRouter models (IDs end with ":free"). Tried in order.
MODELS = [
    "nvidia/nemotron-3.5-lightning:free",
    "z-ai/glm-5.3:free",
    "google/gemma-4-31b-it:free",
    "recursive/flint-v1.1:free",
]

MAX_HISTORY = 10  # last ~10 messages (user + assistant) per chat
POLL_TIMEOUT = 30  # seconds for Telegram long polling
RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", str(6 * 3600 - 300)))  # ~5h55m

SYSTEM_PROMPT = (
    "أنت مساعد ذكي وودود (وكيل AI). يمكنك استخدام الأدوات المتاحة عندما تكون مفيدة: "
    "توليد صور، تشغيل كود، حسابات، جلب صفحات، بحث، وقت. "
    "أجب على رسائل المستخدم بإيجاز ووضوح، وبنفس لغة رسالته. "
    "عند استخدام أداة، اشرح brièvement ما تفعل."
)

WELCOME_AR = (
    "أهلاً بك! 👋\n"
    "أنا بوت ذكي (وكيل). أرسل لي أي رسالة أو استخدم الأزرار أدناه.\n\n"
    "الأوامر:\n"
    "/start — ترحيب\n"
    "/menu — القائمة الرئيسية\n"
    "/reset — مسح المحادثة\n"
    "/help — المساعدة\n"
    "/image <وصف> — توليد صورة\n"
    "/code <لغة> — تشغيل كود (أرسل الكود في نفس الرسالة)\n"
    "/search <استعلام> — بحث\n"
    "/cancel — إيقاف العمل الحالي"
)

HELP_AR = (
    "📖 المساعدة\n\n"
    "• أرسل أي نص وسأرد عليك (مع ذاكرة قصيرة).\n"
    "• أزرار ملونة: أزرق (أساسي)، أخضر (نجاح/تأكيد)، أحمر (خطر/إيقاف).\n"
    "• أثناء «التفكير» يظهر مؤشر دوران (⠋⠙⠹...) مع خطوات، وزر ⏹️ إيقاف.\n"
    "• /reset مسح المحادثة، /menu القائمة، /cancel إيقاف.\n"
    "• /image <وصف> توليد صورة (Pollinations).\n"
    "• /code <لغة>\\n<code> تشغيل كود (20 تشغيل/ساعة كحد أقصى).\n"
    "• /search <استعلام> بحث (DuckDuckGo).\n"
    "الأدوات متاحة للنموذج تلقائياً (صور، كود، حساب، وقت، جلب URL، بحث)."
)

RESET_AR = "تم مسح المحادثة. ✅ يمكنك البدء من جديد."
ERROR_AR = "عذراً، حدث خطأ مؤقت. حاول مرة أخرى بعد قليل. 🙏"
TEXT_ONLY_AR = "أرسل رسالة نصية من فضلك. 🙂"
STOPPED_AR = "⏹️ تم إيقاف العمل."
CANCELLED_AR = "⏹️ تم الإلغاء."

BRAILLE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("telegram-bot")


class Config:
    def __init__(self) -> None:
        self.telegram_token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.openrouter_key = os.environ["OPENROUTER_API_KEY"]

    @property
    def telegram_base(self) -> str:
        return f"https://api.telegram.org/bot{self.telegram_token}"


# ---------- helpers ----------

def http_json(url, method="GET", payload=None, headers=None, timeout=30):
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def chunk_text(text, size=4000):
    if not text:
        return [""]
    return [text[i:i + size] for i in range(0, len(text), size)]


def kb(rows):
    """rows: list of list of button dicts (already with text/callback_data/style)."""
    return {"inline_keyboard": rows}


def btn(text, callback_data=None, url=None, style=None):
    b = {"text": text}
    if callback_data is not None:
        b["callback_data"] = callback_data
    if url is not None:
        b["url"] = url
    if style is not None:
        b["style"] = style
    return b


# ---------- bot ----------

class Bot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.history = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
        self.offset = 0
        self.chat_locks = defaultdict(threading.Lock)
        self.cancel_events = {}  # chat_id -> threading.Event
        self.processing = set()

    # ---------- Telegram ----------

    def tg(self, method, payload=None, timeout=None):
        url = f"{self.config.telegram_base}/{method}"
        if timeout is None:
            timeout = POLL_TIMEOUT + 20
        try:
            if payload is None:
                with urllib.request.urlopen(url, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            else:
                status, data = http_json(url, method="POST", payload=payload, timeout=timeout)
                if status is None or not isinstance(data, dict):
                    log.warning("Telegram %s request failed", method)
                    return None
            if not (isinstance(data, dict) and data.get("ok")):
                log.warning("Telegram %s error: %s", method, (data or {}).get("description", "unknown"))
                return None
            return data
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram %s request failed (%s)", method, type(e).__name__)
            return None

    def send_message(self, chat_id, text, reply_markup=None, parse_mode=None):
        payload = {"chat_id": chat_id, "text": text or ""}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        for chunk in chunk_text(text or "", 4000):
            p = dict(payload)
            p["text"] = chunk
            self.tg("sendMessage", p)

    def send_message_id(self, chat_id, text, reply_markup=None, parse_mode=None):
        payload = {"chat_id": chat_id, "text": text or ""}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        data = self.tg("sendMessage", payload)
        if data:
            return data.get("result", {}).get("message_id")
        return None

    def edit_message(self, chat_id, message_id, text, reply_markup=None, parse_mode=None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text or ""}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        self.tg("editMessageText", payload)

    def delete_message(self, chat_id, message_id):
        self.tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def answer_callback(self, callback_query_id, text=None, show_alert=False):
        payload = {"callback_query_id": callback_query_id, "show_alert": show_alert}
        if text:
            payload["text"] = text
        self.tg("answerCallbackQuery", payload)

    def send_chat_action(self, chat_id, action="typing"):
        self.tg("sendChatAction", {"chat_id": chat_id, "action": action})

    def send_photo(self, chat_id, photo_url, caption=None, reply_markup=None):
        payload = {"chat_id": chat_id, "photo": photo_url}
        if caption:
            payload["caption"] = caption[:1024]
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self.tg("sendPhoto", payload)

    def get_updates(self):
        data = self.tg("getUpdates", {
            "offset": self.offset,
            "timeout": POLL_TIMEOUT,
            "allowed_updates": ["message", "callback_query"],
        }, timeout=POLL_TIMEOUT + 20)
        if not data:
            return []
        return data.get("result", [])

    # ---------- OpenRouter ----------

    def _openrouter_call(self, messages, tools=None):
        headers = {
            "Authorization": f"Bearer {self.config.openrouter_key}",
            "Content-Type": "application/json",
            "X-Title": "Telegram AI Bot",
        }
        for model in MODELS:
            payload = {
                "model": model,
                "messages": messages,
                "max_tokens": 2048,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            try:
                status, data = http_json(OPENROUTER_URL, method="POST", payload=payload, headers=headers, timeout=90)
            except Exception as e:  # noqa: BLE001
                log.warning("OpenRouter %s request failed (%s)", model, type(e).__name__)
                continue
            if status != 200 or not isinstance(data, dict):
                log.warning("OpenRouter %s returned HTTP %s, trying next model", model, status)
                continue
            try:
                choice = data["choices"][0]["message"]
            except (KeyError, IndexError, TypeError):
                log.warning("OpenRouter %s returned unexpected body", model)
                continue
            log.info("Reply from %s", model)
            return choice
        log.error("All OpenRouter models failed")
        return None

    # ---------- Tools ----------

    def tool_get_time(self, args):
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    def tool_calculate(self, args):
        expr = str(args.get("expression", "")).strip()
        if not expr:
            return "لا توجد عبارة."
        # safe eval: only math
        import math
        allowed = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
        allowed.update({"abs": abs, "round": round, "min": min, "max": max, "pow": pow})
        try:
            val = eval(expr, {"__builtins__": {}}, allowed)  # noqa: S307
            return f"{expr} = {val}"
        except Exception as e:  # noqa: BLE001
            return f"خطأ في الحساب: {e}"

    def tool_generate_image(self, args, chat_id, status):
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return "لا يوجد وصف."
        w = int(args.get("width") or 1024)
        h = int(args.get("height") or 1024)
        w = max(256, min(w, 1024))
        h = max(256, min(h, 1024))
        status["step"] = "توليد صورة..."
        url = "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt) + f"?width={w}&height={h}&nologo=true"
        # verify
        try:
            urllib.request.urlopen(url, timeout=40).read(1)
        except Exception as e:  # noqa: BLE001
            return f"فشل توليد الصورة: {e}"
        self.send_photo(chat_id, url, caption=prompt[:200])
        return f"تم توليد وإرسال الصورة. URL: {url}"

    def tool_run_code(self, args, status):
        lang = str(args.get("language", "")).lower().strip()
        code = str(args.get("code", ""))
        if not code.strip():
            return "لا يوجد كود."
        compiler_map = {
            "python": "python-3.14", "py": "python-3.14",
            "javascript": "nodejs-24", "js": "nodejs-24", "node": "nodejs-24",
            "typescript": "typescript-deno", "ts": "typescript-deno",
            "bash": "bash-5.2", "sh": "bash-5.2",
            "go": "go-1.26", "golang": "go-1.26",
            "rust": "rust-1.93", "rs": "rust-1.93",
            "java": "openjdk-25",
            "c": "gcc-15", "cpp": "g++-15", "c++": "g++-15",
            "ruby": "ruby-4.0", "rb": "ruby-4.0",
            "php": "php-8.5",
            "r": "r-4.6",
            "kotlin": "kotlin-2.4", "kt": "kotlin-2.4",
            "swift": "swift-6.4",
            "lua": "lua-5.5",
            "perl": "perl-5.44",
            "sql": "sqlite-3",
            "powershell": "powershell-7.6", "ps1": "powershell-7.6",
            "zig": "zig-0.17",
        }
        compiler = compiler_map.get(lang)
        if not compiler:
            return f"لغة غير مدعومة: {lang}. المدعومة: {', '.join(sorted(set(compiler_map.values())))}"
        status["step"] = f"تشغيل كود ({lang})..."
        payload = {"compiler": compiler, "code": code}
        stdin = args.get("stdin")
        if stdin is not None:
            payload["stdin"] = str(stdin)
        status_code, data = http_json(
            "https://api.onlinecompiler.io/api/guest/run-code/",
            method="POST", payload=payload, timeout=30,
        )
        if status_code != 200 or not isinstance(data, dict):
            return f"فشل تشغيل الكود (HTTP {status_code}): {data}"
        out = data.get("output", "")
        err = data.get("error", "")
        ec = data.get("exit_code", "?")
        text = f"exit_code={ec}\n"
        if out:
            text += f"stdout:\n{out}\n"
        if err:
            text += f"stderr:\n{err}\n"
        if not out and not err:
            text += "(لا يوجد إخراج)"
        # truncate
        if len(text) > 3000:
            text = text[:3000] + "\n... (truncated)"
        return text

    def tool_fetch_url(self, args, status):
        url = str(args.get("url", "")).strip()
        if not url:
            return "لا يوجد رابط."
        status["step"] = "جلب صفحة..."
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            return f"فشل جلب الرابط: {e}"
        # strip tags roughly
        import re
        text = re.sub(r"<script.*?</script>", " ", raw, flags=re.S | re.I)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > 3000:
            text = text[:3000] + "..."
        return text or "(صفحة فارغة)"

    def tool_web_search(self, args, status):
        q = str(args.get("query", "")).strip()
        if not q:
            return "لا يوجد استعلام."
        status["step"] = "بحث..."
        url = "https://api.duckduckgo.com/?q=" + urllib.parse.quote(q) + "&format=json&no_html=1"
        sc, data = http_json(url, timeout=20)
        if sc != 200 or not isinstance(data, dict):
            return f"فشل البحث: {data}"
        parts = []
        if data.get("AbstractText"):
            parts.append("ملخص: " + data["AbstractText"])
            if data.get("AbstractURL"):
                parts.append("المصدر: " + data["AbstractURL"])
        for t in (data.get("RelatedTopics") or [])[:8]:
            if isinstance(t, dict):
                txt = t.get("Text")
                u = t.get("FirstURL")
                if txt:
                    parts.append(f"- {txt}" + (f" ({u})" if u else ""))
        if not parts:
            # try topics nested
            for t in (data.get("Results") or [])[:8]:
                if isinstance(t, dict) and t.get("Text"):
                    parts.append(f"- {t['Text']} ({t.get('FirstURL','')})")
        return "\n".join(parts) if parts else "لا توجد نتائج فورية. جرّب استعلاماً آخر."

    def execute_tool(self, name, args, chat_id, status, cancel):
        if cancel.is_set():
            return "تم الإيقاف."
        if name == "get_current_time":
            return self.tool_get_time(args)
        if name == "calculate":
            return self.tool_calculate(args)
        if name == "generate_image":
            return self.tool_generate_image(args, chat_id, status)
        if name == "run_code":
            return self.tool_run_code(args, status)
        if name == "fetch_url":
            return self.tool_fetch_url(args, status)
        if name == "web_search":
            return self.tool_web_search(args, status)
        return f"أداة غير معروفة: {name}"

    # ---------- ask AI with tools ----------

    TOOLS_SPEC = [
        {"type": "function", "function": {
            "name": "get_current_time",
            "description": "Get the current UTC date and time.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        }},
        {"type": "function", "function": {
            "name": "calculate",
            "description": "Evaluate a mathematical expression safely.",
            "parameters": {"type": "object", "properties": {
                "expression": {"type": "string", "description": "Math expression, e.g. 2+2 or sqrt(16)."},
            }, "required": ["expression"]},
        }},
        {"type": "function", "function": {
            "name": "generate_image",
            "description": "Generate an image from a text prompt and send it to the user.",
            "parameters": {"type": "object", "properties": {
                "prompt": {"type": "string", "description": "Image description in English for best results."},
                "width": {"type": "integer", "description": "Width in px (256-1024)."},
                "height": {"type": "integer", "description": "Height in px (256-1024)."},
            }, "required": ["prompt"]},
        }},
        {"type": "function", "function": {
            "name": "run_code",
            "description": "Run code in a sandbox and return stdout/stderr/exit code. Supports many languages.",
            "parameters": {"type": "object", "properties": {
                "language": {"type": "string", "description": "Language name, e.g. python, javascript, bash, go, rust, java, c, cpp, ruby, php, r, swift, lua, perl, sql, powershell, zig."},
                "code": {"type": "string", "description": "Source code to execute."},
                "stdin": {"type": "string", "description": "Optional stdin input."},
            }, "required": ["language", "code"]},
        }},
        {"type": "function", "function": {
            "name": "fetch_url",
            "description": "Fetch a web page and return its text content (truncated).",
            "parameters": {"type": "object", "properties": {
                "url": {"type": "string", "description": "Full URL including https://."},
            }, "required": ["url"]},
        }},
        {"type": "function", "function": {
            "name": "web_search",
            "description": "Search the web (DuckDuckGo instant answer) for a query.",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "Search query."},
            }, "required": ["query"]},
        }},
    ]

    def ask_ai(self, chat_id, user_text, cancel, status):
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        with self.chat_locks[chat_id]:
            messages.extend(list(self.history[chat_id]))
        messages.append({"role": "user", "content": user_text})

        status["step"] = "أفكر..."
        max_iters = 6
        for _ in range(max_iters):
            if cancel.is_set():
                return None
            choice = self._openrouter_call(messages, tools=self.TOOLS_SPEC)
            if choice is None:
                return None
            tool_calls = choice.get("tool_calls")
            content = choice.get("content")
            if tool_calls:
                # append assistant message with tool_calls
                messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
                for tc in tool_calls:
                    if cancel.is_set():
                        return None
                    fn = tc.get("function", {})
                    name = fn.get("name")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    status["step"] = f"استخدام أداة: {name}..."
                    result = self.execute_tool(name, args, chat_id, status, cancel)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id"),
                        "content": str(result)[:4000],
                    })
                status["step"] = "أفكر..."
                continue
            # final text
            if content and str(content).strip():
                return str(content).strip()
            return None
        return None

    # ---------- Message handling ----------

    def _typing_loop(self, chat_id, stop_event):
        while not stop_event.is_set():
            self.send_chat_action(chat_id, "typing")
            stop_event.wait(4)

    def handle_message(self, message):
        chat_id = message.get("chat", {}).get("id")
        if chat_id is None:
            return
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            # handle photo/document? keep simple
            self.send_message(chat_id, TEXT_ONLY_AR)
            return
        text = text.strip()
        log.info("Message from chat %s", chat_id)

        command = text.split()[0].split("@")[0].lower()
        if command == "/start":
            self.send_message(chat_id, WELCOME_AR, reply_markup=self.main_menu_kb())
            return
        if command == "/help":
            self.send_message(chat_id, HELP_AR, reply_markup=self.main_menu_kb())
            return
        if command == "/menu":
            self.send_message(chat_id, "📋 القائمة الرئيسية:", reply_markup=self.main_menu_kb())
            return
        if command == "/reset":
            with self.chat_locks[chat_id]:
                self.history[chat_id].clear()
            self.send_message(chat_id, RESET_AR, reply_markup=self.main_menu_kb())
            return
        if command == "/cancel":
            ev = self.cancel_events.get(chat_id)
            if ev is not None:
                ev.set()
            self.send_message(chat_id, CANCELLED_AR)
            return
        if command == "/image":
            args = text[len("/image"):].strip()
            if not args:
                self.send_message(chat_id, "استخدم: /image <وصف الصورة>")
                return
            # route as a synthetic user message asking to generate image
            text = f"Generate an image of: {args}"
        if command == "/code":
            # /code <lang>\n<code>
            rest = text[len("/code"):].strip()
            if not rest:
                self.send_message(chat_id, "استخدم: /code <لغة>\n<الكود>")
                return
            lines = rest.split("\n", 1)
            lang = lines[0].strip()
            code = lines[1] if len(lines) > 1 else ""
            if not code.strip():
                self.send_message(chat_id, "أرسل الكود بعد سطر اللغة. مثال:\n/code python\nprint('hi')")
                return
            text = f"Run this {lang} code and show the output:\n```{lang}\n{code}\n```"
        if command == "/search":
            q = text[len("/search"):].strip()
            if not q:
                self.send_message(chat_id, "استخدم: /search <استعلام>")
                return
            text = f"Search the web for: {q}"

        # process with thinking UX
        self.process_chat(chat_id, text)

    def process_chat(self, chat_id, text):
        lock = self.chat_locks[chat_id]
        cancel = threading.Event()
        self.cancel_events[chat_id] = cancel
        self.processing.add(chat_id)

        # typing indicator
        typing_stop = threading.Event()
        typing_thread = threading.Thread(target=self._typing_loop, args=(chat_id, typing_stop), daemon=True)
        typing_thread.start()

        # thinking message
        stop_kb = kb([[btn("⏹️ إيقاف", callback_data=f"stop:{chat_id}", style="danger")]])
        thinking_id = self.send_message_id(chat_id, "⠋ أفكر...", reply_markup=stop_kb)

        status = {"step": "أفكر..."}
        result = {"reply": None, "error": None}

        def worker():
            try:
                with lock:
                    reply = self.ask_ai(chat_id, text, cancel, status)
                result["reply"] = reply
            except Exception as e:  # noqa: BLE001
                log.exception("handle error")
                result["error"] = e

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        frames = BRAILLE
        i = 0
        while t.is_alive():
            if cancel.is_set():
                break
            frame = frames[i % len(frames)]
            step = status.get("step", "أ thinker...")
            try:
                self.edit_message(chat_id, thinking_id, f"{frame} {step}", reply_markup=stop_kb)
            except Exception:  # noqa: BLE001
                pass
            i += 1
            t.join(timeout=1.5)

        typing_stop.set()

        if cancel.is_set():
            try:
                self.edit_message(chat_id, thinking_id, STOPPED_AR)
            except Exception:  # noqa: BLE001
                pass
            self.processing.discard(chat_id)
            return

        if result["error"] is not None:
            try:
                self.edit_message(chat_id, thinking_id, ERROR_AR)
            except Exception:  # noqa: BLE001
                pass
            self.send_message(chat_id, ERROR_AR, reply_markup=self.main_menu_kb())
            self.processing.discard(chat_id)
            return

        reply = result["reply"]
        if not reply:
            try:
                self.edit_message(chat_id, thinking_id, ERROR_AR)
            except Exception:  # noqa: BLE001
                pass
            self.send_message(chat_id, ERROR_AR, reply_markup=self.main_menu_kb())
            self.processing.discard(chat_id)
            return

        # delete thinking message, send reply
        try:
            self.delete_message(chat_id, thinking_id)
        except Exception:  # noqa: BLE001
            pass

        with lock:
            self.history[chat_id].append({"role": "user", "content": text})
            self.history[chat_id].append({"role": "assistant", "content": reply})

        self.send_message(chat_id, reply, reply_markup=self.main_menu_kb())
        self.processing.discard(chat_id)

    def main_menu_kb(self):
        return kb([
            [btn("💬 محادثة جديدة", callback_data="menu:new", style="primary"),
             btn("🔄 إعادة تعيين", callback_data="menu:reset", style="danger")],
            [btn("🖼️ توليد صورة", callback_data="menu:image", style="success"),
             btn("💻 تشغيل كود", callback_data="menu:code", style="primary")],
            [btn("🔍 بحث", callback_data="menu:search", style="primary"),
             btn("⚙️ إعدادات", callback_data="menu:settings", style="primary")],
            [btn("❓ مساعدة", callback_data="menu:help", style="primary")],
        ])

    # ---------- Callback handling ----------

    def handle_callback(self, cq):
        cq_id = cq.get("id")
        data = cq.get("data", "")
        msg = cq.get("message", {}) or {}
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")
        if chat_id is None:
            self.answer_callback(cq_id)
            return

        if data.startswith("stop:"):
            ev = self.cancel_events.get(chat_id)
            if ev is not None:
                ev.set()
            self.answer_callback(cq_id, "تم الإيقاف")
            try:
                self.edit_message(chat_id, message_id, STOPPED_AR)
            except Exception:  # noqa: BLE001
                pass
            return

        if data == "menu:new":
            with self.chat_locks[chat_id]:
                self.history[chat_id].clear()
            self.answer_callback(cq_id, "محادثة جديدة")
            self.send_message(chat_id, "✨ محادثة جديدة. أرسل رسالتك.", reply_markup=self.main_menu_kb())
            return
        if data == "menu:reset":
            with self.chat_locks[chat_id]:
                self.history[chat_id].clear()
            self.answer_callback(cq_id, "تم المسح")
            self.edit_message(chat_id, message_id, RESET_AR, reply_markup=self.main_menu_kb())
            return
        if data == "menu:help":
            self.answer_callback(cq_id)
            self.send_message(chat_id, HELP_AR, reply_markup=self.main_menu_kb())
            return
        if data == "menu:image":
            self.answer_callback(cq_id)
            self.send_message(chat_id, "أرسل: /image <وصف الصورة>")
            return
        if data == "menu:code":
            self.answer_callback(cq_id)
            self.send_message(chat_id, "أرسل:\n/code <لغة>\n<الكود>")
            return
        if data == "menu:search":
            self.answer_callback(cq_id)
            self.send_message(chat_id, "أرسل: /search <استعلام>")
            return
        if data == "menu:settings":
            self.answer_callback(cq_id)
            info = (
                "⚙️ الإعدادات\n\n"
                f"الذاكرة: آخر {MAX_HISTORY} رسائل\n"
                f"النماذج: {', '.join(MODELS)}\n"
                "الأزرار ملونة (Bot API 9.4+)."
            )
            self.send_message(chat_id, info, reply_markup=self.main_menu_kb())
            return

        self.answer_callback(cq_id)

    # ---------- Main loop ----------

    def run(self):
        started = time.monotonic()
        # register commands
        self.tg("setMyCommands", {"commands": [
            {"command": "start", "description": "ترحيب"},
            {"command": "menu", "description": "القائمة الرئيسية"},
            {"command": "help", "description": "مساعدة"},
            {"command": "reset", "description": "مسح المحادثة"},
            {"command": "cancel", "description": "إيقاف العمل"},
            {"command": "image", "description": "توليد صورة"},
            {"command": "code", "description": "تشغيل كود"},
            {"command": "search", "description": "بحث"},
        ]})
        log.info("Bot started. Polling for %d seconds (about %.1f hours).", RUN_SECONDS, RUN_SECONDS / 3600)

        while time.monotonic() - started < RUN_SECONDS:
            updates = self.get_updates()
            if not updates:
                time.sleep(1)
                continue
            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    self.offset = update_id + 1
                try:
                    if "callback_query" in update:
                        threading.Thread(target=self.handle_callback, args=(update["callback_query"],), daemon=True).start()
                    elif "message" in update:
                        threading.Thread(target=self.handle_message, args=(update["message"],), daemon=True).start()
                except Exception:  # noqa: BLE001
                    log.exception("Failed to dispatch update %s", update_id)

        log.info("Run window finished. Exiting so the workflow can restart.")


def main() -> int:
    try:
        config = Config()
    except KeyError as exc:
        log.error("Missing environment variable: %s", exc.args[0])
        return 1
    Bot(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
