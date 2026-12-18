"""Telegram AI chat bot (agent-style) using free OpenRouter models.

Runs inside GitHub Actions via long polling (getUpdates) - no public server.
Navigation uses ReplyKeyboardMarkup. Settings/tasks/personas persisted per user
in a JSON file committed to the repo (state.json) via the GitHub Contents API.
"""
import base64
import html
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
import zoneinfo
from collections import defaultdict, deque
from datetime import datetime, timezone

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

MODELS = [
    ("nvidia/nemotron-3.5-lightning:free", "سريع"),
    ("z-ai/glm-5.3:free", "ذكي"),
    ("google/gemma-4-31b-it:free", "متوازن"),
    ("recursive/flint-v1.1:free", "تفكير عميق"),
]
MODEL_IDS = [m[0] for m in MODELS]
MODEL_DESC = {m[0]: m[1] for m in MODELS}

MAX_HISTORY = 10
POLL_TIMEOUT = 30
RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", str(6 * 3600 - 300)))

PERSONAS = {
    "general": ("مساعد عام", "أنت مساعد عام وودود. أجب بوضوح."),
    "coder": ("مبرمج", "أنت مبرمج خبير. قدم أكواد نظيفة وشروحات تقنية دقيقة."),
    "writer": ("كاتب", "أنت كاتب مبدع. ساعد في التأليف والتحرير والأسلوب."),
    "teacher": ("معلّم", "أنت معلّم صبور. اشرح ببساطة مع أمثلة."),
    "translator": ("مترجم", "أنت مترجم دقيق. ترجم مع الحفاظ على المعنى والأسلوب."),
}

LANGUAGES = [("ar", "العربية"), ("en", "English")]

REPLY_LENGTHS = [("short", "قصير"), ("normal", "عادي"), ("detailed", "مفصّل")]

AUTO_APPROVAL = [("always", "🔒 اسألني دائما"), ("safe", "✅ الآمن فقط"), ("all", "⚡ كل شيء")]

SAFE_TOOLS = {"get_current_time", "calculate", "fetch_url", "web_search", "generate_image"}
DANGEROUS_TOOLS = set()

SYSTEM_PROMPT_BASE = (
    "أنت وكيل AI (مساعد). możesz استخدم الأدوات المتاحة عندما تكون مفيدة: "
    "توليد صور، تشغيل كود، حسابات، جلب صفحات، بحث، وقت، جدولة مهام/تذكيرات. "
    "أجب بوضوح وبنفس لغة المستخدم. "
    "إذا رفض المستخدم إجراءً، احترم ذلك وأجب بديلًا مفيدًا. "
    "عند جدولة مهمة/تذكير، استخدم أداة schedule_task مع وقت ISO 8601 (مع المنطقة الزمنية). "
    "فرّق بين reminder (تذكير: تنبيه فقط) و task (مهمة: تنفيذ تلقائي)."
)

WELCOME_AR = (
    "أهلاً بك! 👋\n"
    "أنا بوت ذكي (وكيل). استخدم الأزرار أدناه.\n\n"
    "القائمة الرئيسية:\n"
    "🎭 الشخصية — اختيار شخصية\n"
    "🧠 النموذج — اختيار نموذج\n"
    "⏰ المهام والتذكيرات — إدارة المهام\n"
    "⚙️ الإعدادات — إعدادات البوت"
)

HELP_AR = (
    "📖 المساعدة\n\n"
    "• أرسل أي نص وسأرد عليك (مع ذاكرة قصيرة).\n"
    "• الأزرار ملونة: أزرق (أساسي)، أخضر (نجاح/تأكيد)، أحمر (خطر/إيقاف).\n"
    "• القائمة = أزرار اختيار.\n"
    "• قبل تنفيذ إجراء (صورة/كود/جلب/بحث) أطلب موافقتك حسب الإعداد.\n"
    "• أثناء «التفكير» يظهر مؤشر دوران (⠋⠙⠹...) مع خطوات، وزر ⏹ إيقاف.\n"
    "• المهام/التذكيرات تُحفظ وتنفذ حتى بعد إعادة التشغيل.\n"
    "• اطلب مني جدولة شيء في المحادثة، مثلاً: ذكرني بكرة الساعة 9 أكلم أحمد."
)

RESET_AR = "تم مسح المحادثة. ✅ يمكنك البدء من جديد."
ERROR_AR = "عذراً، حدث خطأ مؤقت. حاول مرة أخرى بعد قليل. 🙏"
TEXT_ONLY_AR = "أرسل رسالة نصية من فضلك. 🙂"
STOPPED_AR = "⏹️ تم إيقاف العمل."
CANCELLED_AR = "⏹️ تم الإلغاء."
TIMEOUT_AR = "⌛ انتهت مهلة الموافقة. تم الإلغاء."

BRAILLE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

APPROVAL_REQUIRED = {"run_code", "generate_image", "fetch_url", "web_search"}

APPROVAL_LABELS = {
    "run_code": ("تشغيل الكود", "✅ تشغيل", "💻"),
    "generate_image": ("توليد الصورة", "✅ توليد", "🖼️"),
    "fetch_url": ("جلب الرابط", "✅ جلب", "🌐"),
    "web_search": ("البحث", "✅ بحث", "🔍"),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("telegram-bot")


def esc(s):
    return html.escape(str(s), quote=False)


def now_utc():
    return datetime.now(timezone.utc)


# ---------- State store ----------

class StateStore:
    def __init__(self):
        self.token = os.environ.get("GITHUB_TOKEN")
        self.repo = os.environ.get("GITHUB_REPOSITORY")
        self.sha = None
        self.data = {"users": {}, "offset": 0}
        self.dirty = False
        self.enabled = bool(self.token and self.repo)
        self._lock = threading.Lock()

    def load(self):
        if not self.enabled:
            return
        url = f"https://api.github.com/repos/{self.repo}/contents/state.json?ref=main"
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}
        status, data = http_json(url, headers=headers, timeout=30)
        if status == 200 and isinstance(data, dict) and data.get("content"):
            try:
                raw = base64.b64decode(data["content"]).decode("utf-8")
                self.data = json.loads(raw)
                self.sha = data.get("sha")
                log.info("State loaded from repo (sha=%s)", (self.sha or "")[:8])
            except Exception as e:  # noqa: BLE001
                log.warning("State parse failed: %s", e)
        elif status == 404:
            self.data = {"users": {}, "offset": 0}
            self.sha = None
        else:
            log.warning("State load HTTP %s", status)

    def save(self):
        if not self.enabled:
            return
        with self._lock:
            try:
                content = base64.b64encode(json.dumps(self.data, ensure_ascii=False).encode()).decode()
                url = f"https://api.github.com/repos/{self.repo}/contents/state.json"
                headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}
                payload = {"message": "Update bot state", "content": content, "branch": "main"}
                if self.sha:
                    payload["sha"] = self.sha
                status, data = http_json(url, method="PUT", payload=payload, headers=headers, timeout=30)
                if isinstance(data, dict) and data.get("content", {}).get("sha"):
                    self.sha = data["content"]["sha"]
                    self.dirty = False
                else:
                    log.warning("State save failed HTTP %s: %s", status, (data or {}).get("message") if isinstance(data, dict) else data)
            except Exception as e:  # noqa: BLE001
                log.warning("State save exception: %s", e)

    def save_if_needed(self, force=False):
        if force or self.dirty:
            self.save()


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


def chunk_text(text, size=3800):
    if not text:
        return [""]
    return [text[i:i + size] for i in range(0, len(text), size)]


def kb_reply(rows, is_persistent=True, resize=True):
    return {"keyboard": rows, "is_persistent": is_persistent, "resize_keyboard": resize}


def btn_reply(text, style=None):
    b = {"text": text}
    if style is not None:
        b["style"] = style
    return b


def kb_inline(rows):
    return {"inline_keyboard": rows}


def btn_inline(text, callback_data=None, url=None, style=None):
    b = {"text": text}
    if callback_data is not None:
        b["callback_data"] = callback_data
    if url is not None:
        b["url"] = url
    if style is not None:
        b["style"] = style
    return b


class Config:
    def __init__(self) -> None:
        self.telegram_token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.openrouter_key = os.environ["OPENROUTER_API_KEY"]

    @property
    def telegram_base(self) -> str:
        return f"https://api.telegram.org/bot{self.telegram_token}"


# ---------- bot ----------

class Bot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.store = StateStore()
        self.store.load()
        self.history = {}
        self.offset = self.store.data.get("offset", 0)
        self.chat_locks = defaultdict(threading.Lock)
        self.cancel_events = {}
        self.processing = set()
        self.user_mode = {}
        self.pending_approvals = {}
        self._approval_seq = 0
        self._approval_lock = threading.Lock()
        self.nav_stack = defaultdict(list)
        self.current_menu = {}
        self._compiler_langs = {
            "python", "py", "javascript", "js", "node", "typescript", "ts",
            "bash", "sh", "go", "golang", "rust", "rs", "java", "c", "cpp",
            "c++", "ruby", "rb", "php", "r", "kotlin", "kt", "swift", "lua",
            "perl", "sql", "powershell", "ps1", "zig",
        }
        self._last_save = time.monotonic()

    def udata(self, chat_id):
        uid = str(chat_id)
        u = self.store.data.setdefault("users", {}).setdefault(uid, {})
        u.setdefault("settings", {})
        u.setdefault("history", [])
        u.setdefault("tasks", [])
        s = u["settings"]
        s.setdefault("persona", "general")
        s.setdefault("custom_persona", "")
        s.setdefault("model", MODEL_IDS[0])
        s.setdefault("language", "ar")
        s.setdefault("reply_length", "normal")
        s.setdefault("auto_approval", "safe")
        s.setdefault("timezone", "UTC")
        return u

    def setting(self, chat_id, key):
        return self.udata(chat_id)["settings"].get(key)

    def set_setting(self, chat_id, key, value):
        self.udata(chat_id)["settings"][key] = value
        self.store.dirty = True

    def get_history(self, chat_id):
        if chat_id not in self.history:
            d = deque(self.udata(chat_id).get("history", []), maxlen=MAX_HISTORY)
            self.history[chat_id] = d
        return self.history[chat_id]

    def save_history(self, chat_id):
        self.udata(chat_id)["history"] = list(self.get_history(chat_id))
        self.store.dirty = True

    def tz(self, chat_id):
        try:
            return zoneinfo.ZoneInfo(self.setting(chat_id, "timezone") or "UTC")
        except Exception:  # noqa: BLE001
            return zoneinfo.ZoneInfo("UTC")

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

    def _send_one(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        payload = {"chat_id": chat_id, "text": text if text is not None else ""}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        data = self.tg("sendMessage", payload)
        if data is None and parse_mode:
            payload.pop("parse_mode", None)
            data = self.tg("sendMessage", payload)
        if data:
            return data.get("result", {}).get("message_id")
        return None

    def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        chunks = chunk_text(text or "", 3800)
        last_id = None
        for i, ch in enumerate(chunks):
            rm = reply_markup if (i == len(chunks) - 1) else None
            mid = self._send_one(chat_id, ch, reply_markup=rm, parse_mode=parse_mode)
            if mid is not None:
                last_id = mid
        return last_id

    def send_message_id(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        return self._send_one(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)

    def edit_message(self, chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text or ""}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        res = self.tg("editMessageText", payload)
        if res is None and parse_mode:
            payload.pop("parse_mode", None)
            self.tg("editMessageText", payload)
        return res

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

    def _openrouter_call(self, messages, tools=None):
        headers = {
            "Authorization": f"Bearer {self.config.openrouter_key}",
            "Content-Type": "application/json",
            "X-Title": "Telegram AI Bot",
        }
        for model in MODEL_IDS:
            payload = {"model": model, "messages": messages, "max_tokens": 2048}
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
            tc = choice.get("tool_calls")
            content = choice.get("content")
            if not tc and (not content or not str(content).strip()):
                log.warning("OpenRouter %s returned empty, trying next model", model)
                continue
            log.info("Reply from %s", model)
            return choice
        log.error("All OpenRouter models failed")
        return None

    def build_system_prompt(self, chat_id):
        s = self.udata(chat_id)["settings"]
        persona_key = s.get("persona", "general")
        if persona_key == "custom":
            persona_text = s.get("custom_persona") or "أنت مساعد عام."
        else:
            persona_text = PERSONAS.get(persona_key, PERSONAS["general"])[1]
        lang = s.get("language", "ar")
        length = s.get("reply_length", "normal")
        length_instr = {
            "short": "أجب بإيجاز (1-3 جمل).",
            "normal": "أجب بوضوح وبشكل معتدل.",
            "detailed": "أجب بشكل مفصّل وشامل مع نقاط عند الحاجة.",
        }.get(length, "")
        lang_instr = "Respond in Arabic." if lang == "ar" else "Respond in English."
        tz = s.get("timezone", "UTC")
        now = datetime.now(zoneinfo.ZoneInfo(tz) if tz else zoneinfo.ZoneInfo("UTC"))
        time_instr = f"Current time ({tz}): {now.strftime('%Y-%m-%d %H:%M')}."
        return f"{SYSTEM_PROMPT_BASE}\n{persona_text}\n{length_instr}\n{lang_instr}\n{time_instr}"

    def tool_get_time(self, args):
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    def tool_calculate(self, args):
        expr = str(args.get("expression", "")).strip()
        if not expr:
            return "لا توجد عبارة."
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
            return f"لغة غير مدعومة: {lang}."
        status["step"] = f"تشغيل كود ({lang})..."
        payload = {"compiler": compiler, "code": code}
        stdin = args.get("stdin")
        if stdin is not None:
            payload["stdin"] = str(stdin)
        sc, data = http_json("https://api.onlinecompiler.io/api/guest/run-code/", method="POST", payload=payload, timeout=30)
        if sc != 200 or not isinstance(data, dict):
            return f"فشل تشغيل الكود (HTTP {sc}): {data}"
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
            for t in (data.get("Results") or [])[:8]:
                if isinstance(t, dict) and t.get("Text"):
                    parts.append(f"- {t['Text']} ({t.get('FirstURL','')})")
        return "\n".join(parts) if parts else "لا توجد نتائج فورية. جرّب استعلاماً آخر."

    def tool_schedule_task(self, args, chat_id):
        desc = str(args.get("description", "")).strip()
        when = str(args.get("when", "")).strip()
        ttype = str(args.get("type", "reminder")).strip().lower()
        if ttype not in ("reminder", "task"):
            ttype = "reminder"
        if not desc or not when:
            return "缺少 description/when."
        try:
            iso = when.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self.tz(chat_id))
            run_at = dt.astimezone(timezone.utc).timestamp()
        except Exception as e:  # noqa: BLE001
            return f"وقت غير صالح: {e}"
        task = {
            "id": f"{chat_id}_{int(time.time()*1000)}",
            "chat_id": chat_id,
            "text": desc,
            "type": ttype,
            "run_at": run_at,
            "status": "pending",
            "result": None,
            "created": time.time(),
        }
        self.udata(chat_id)["tasks"].append(task)
        self.store.dirty = True
        local = datetime.fromtimestamp(run_at, tz=self.tz(chat_id))
        kind = "تذكير" if ttype == "reminder" else "مهمة"
        return f"تم جدولة {kind}: {desc}\nالوقت: {local.strftime('%Y-%m-%d %H:%M')} ({self.setting(chat_id,'timezone')})"

    def tool_cancel_task(self, args, chat_id):
        tid = str(args.get("task_id", "")).strip()
        tasks = self.udata(chat_id)["tasks"]
        for t in tasks:
            if t["id"] == tid:
                t["status"] = "cancelled"
                self.store.dirty = True
                return f"تم إلغاء المهمة: {t['text']}"
        return "لم أجد المهمة."

    def tool_list_tasks(self, args, chat_id):
        tasks = [t for t in self.udata(chat_id)["tasks"] if t["status"] in ("pending", "running")]
        if not tasks:
            return "لا توجد مهام قادمة."
        lines = []
        for t in tasks:
            local = datetime.fromtimestamp(t["run_at"], tz=self.tz(chat_id))
            kind = "تذكير" if t["type"] == "reminder" else "مهمة"
            lines.append(f"- [{t['id']}] {t['text']} ({kind}) @ {local.strftime('%Y-%m-%d %H:%M')} [{t['status']}]")
        return "\n".join(lines)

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
        if name == "schedule_task":
            return self.tool_schedule_task(args, chat_id)
        if name == "cancel_task":
            return self.tool_cancel_task(args, chat_id)
        if name == "list_tasks":
            return self.tool_list_tasks(args, chat_id)
        return f"أداة غير معروفة: {name}"

    def auto_approved(self, chat_id, tool_name):
        if tool_name in DANGEROUS_TOOLS:
            return False
        mode = self.setting(chat_id, "auto_approval")
        if mode == "all":
            return True
        if mode == "safe":
            return tool_name in SAFE_TOOLS
        return False

    def _next_approval_id(self, chat_id):
        with self._approval_lock:
            self._approval_seq += 1
            return f"{chat_id}_{self._approval_seq}"

    def _preview_args(self, tool_name, args):
        if tool_name == "run_code":
            lang = args.get("language", "?")
            code = str(args.get("code", ""))
            if len(code) > 400:
                code = code[:400] + "..."
            return f"اللغة: {lang}\nالكود:\n{code}"
        if tool_name == "generate_image":
            return f"الوصف: {args.get('prompt', '')}"
        if tool_name == "fetch_url":
            return f"الرابط: {args.get('url', '')}"
        if tool_name == "web_search":
            return f"الاستعلام: {args.get('query', '')}"
        if tool_name == "schedule_task":
            return f"المهمة: {args.get('description','')}\nالوقت: {args.get('when','')}\nالنوع: {args.get('type','')}"
        try:
            return json.dumps(args, ensure_ascii=False)[:500]
        except Exception:  # noqa: BLE001
            return str(args)[:500]

    def request_approval(self, chat_id, tool_name, args, cancel):
        approval_id = self._next_approval_id(chat_id)
        ev = threading.Event()
        info = {"id": approval_id, "event": ev, "decision": None}
        self.pending_approvals[chat_id] = info

        action, approve_label, emoji = APPROVAL_LABELS.get(tool_name, ("تنفيذ الإجراء", "✅ موافقة", "⚙️"))
        preview = self._preview_args(tool_name, args)
        text = f"{emoji} {esc(action)}\n\n<pre>{esc(preview)}</pre>\n\nهل توافق على التنفيذ؟"
        rows = [
            [btn_inline(approve_label, callback_data=f"appr:{approval_id}:yes", style="success"),
             btn_inline("❌ رفض", callback_data=f"appr:{approval_id}:no", style="danger")],
            [btn_inline("⏹️ إلغاء", callback_data=f"appr:{approval_id}:cancel", style="danger")],
        ]
        msg_id = self.send_message_id(chat_id, text, reply_markup=kb_inline(rows))

        decided = False
        deadline = time.monotonic() + 120
        while not decided and not cancel.is_set() and time.monotonic() < deadline:
            if ev.wait(1.0):
                decided = True
        decision = info.get("decision")
        try:
            if msg_id is not None:
                self.delete_message(chat_id, msg_id)
        except Exception:  # noqa: BLE001
            pass
        self.pending_approvals.pop(chat_id, None)

        if cancel.is_set():
            return False
        if decision is None:
            self.send_message(chat_id, TIMEOUT_AR)
            return False
        return decision == "yes"

    def TOOLS_SPEC_PLACEHOLDER(self):
        pass

    def ask_ai(self, chat_id, user_text, cancel, status):
        messages = [{"role": "system", "content": self.build_system_prompt(chat_id)}]
        messages.extend(list(self.get_history(chat_id)))
        messages.append({"role": "user", "content": user_text})

        status["step"] = "أفكر..."
        max_iters = 8
        use_tools = True
        tools_flipped = False
        for _ in range(max_iters):
            if cancel.is_set():
                return None
            tools_arg = self.TOOLS_SPEC if use_tools else None
            choice = self._openrouter_call(messages, tools=tools_arg)
            if choice is None:
                if use_tools and not tools_flipped:
                    use_tools = False
                    tools_flipped = True
                    continue
                return None
            tool_calls = choice.get("tool_calls")
            content = choice.get("content")
            if tool_calls and use_tools:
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
                    if name in APPROVAL_REQUIRED and not self.auto_approved(chat_id, name):
                        status["step"] = "بانتظار موافقتك..."
                        approved = self.request_approval(chat_id, name, args, cancel)
                        if not approved:
                            result = "تم رفض/إلغاء الإجراء من المستخدم."
                        else:
                            status["step"] = f"استخدام أداة: {name}..."
                            result = self.execute_tool(name, args, chat_id, status, cancel)
                    else:
                        status["step"] = f"استخدام أداة: {name}..."
                        result = self.execute_tool(name, args, chat_id, status, cancel)
                    messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": str(result)[:4000]})
                status["step"] = "أفكر..."
                continue
            if content and str(content).strip():
                return str(content).strip()
            if use_tools and not tools_flipped:
                use_tools = False
                tools_flipped = True
                continue
            return None
        return None

    def _typing_loop(self, chat_id, stop_event):
        while not stop_event.is_set():
            self.send_chat_action(chat_id, "typing")
            stop_event.wait(4)

    def _handle_pending_mode(self, chat_id, text, mode):
        if mode == "image":
            self.user_mode.pop(chat_id, None)
            return f"Generate an image of: {text}"
        if mode == "search":
            self.user_mode.pop(chat_id, None)
            return f"Search the web for: {text}"
        if mode == "code":
            self.user_mode.pop(chat_id, None)
            lines = text.split("\n", 1)
            if len(lines) == 2:
                lang = lines[0].strip().lower()
                code = lines[1]
            else:
                parts = text.split(None, 1)
                if parts and parts[0].lower() in self._compiler_langs:
                    lang = parts[0].lower()
                    code = parts[1] if len(parts) > 1 else ""
                else:
                    lang = "python"
                    code = text
            if not code.strip():
                self.send_message(chat_id, "أرسل الكود بعد سطر اللغة. مثال:\npython\nprint('hi')")
                return None
            return f"Run this {lang} code and show the output:\n```{lang}\n{code}\n```"
        if mode == "task":
            self.user_mode.pop(chat_id, None)
            return f"Schedule a task or reminder from this request: {text}"
        if mode == "custom_persona":
            self.user_mode.pop(chat_id, None)
            self.set_setting(chat_id, "custom_persona", text)
            self.set_setting(chat_id, "persona", "custom")
            self.store.save_if_needed(force=True)
            self.send_message(chat_id, f"✅ تم حفظ الشخصية المخصصة.\n<blockquote>{esc(text)}</blockquote>", reply_markup=self.persona_menu_kb(chat_id))
            return None
        return text

    def main_menu_kb(self, chat_id):
        return kb_reply([
            [btn_reply("🎭 الشخصية", "primary"), btn_reply("🧠 النموذج", "primary")],
            [btn_reply("⏰ المهام والتذكيرات", "primary"), btn_reply("⚙️ الإعدادات", "primary")],
        ])

    def model_menu_kb(self, chat_id):
        selected = self.setting(chat_id, "model")
        rows = []
        for mid, desc in MODELS:
            label = f"{mid.split('/')[1].split(':')[0]} — {desc}"
            if mid == selected:
                rows.append([btn_reply(f"✅ {label}", "success")])
            else:
                rows.append([btn_reply(label)])
        rows.append([btn_reply("↩️ رجوع", "danger")])
        return kb_reply(rows)

    def persona_menu_kb(self, chat_id):
        selected = self.setting(chat_id, "persona")
        rows = []
        for key, (name, _) in PERSONAS.items():
            if key == selected:
                rows.append([btn_reply(f"✅ {name}", "success")])
            else:
                rows.append([btn_reply(name)])
        if selected == "custom":
            cname = self.setting(chat_id, "custom_persona") or "مخصصة"
            short = cname[:30]
            rows.append([btn_reply(f"✅ ➕ شخصية مخصصة: {short}", "success")])
        else:
            rows.append([btn_reply("➕ شخصية مخصصة")])
        rows.append([btn_reply("↩️ رجوع", "danger")])
        return kb_reply(rows)

    def settings_menu_kb(self, chat_id):
        s = self.udata(chat_id)["settings"]
        lang_name = dict(LANGUAGES).get(s.get("language"), s.get("language"))
        length_name = dict(REPLY_LENGTHS).get(s.get("reply_length"), s.get("reply_length"))
        mode_display = {"always": "اسألني دائما", "safe": "الآمن فقط", "all": "كل شيء"}.get(s.get("auto_approval"), "")
        rows = [
            [btn_reply(f"🌍 اللغة: {lang_name}", "primary")],
            [btn_reply(f"✍️ طول الرد: {length_name}", "primary")],
            [btn_reply(f"✅ الموافقة التلقائية: {mode_display}", "primary")],
            [btn_reply("🗑 مسح الذاكرة", "danger")],
            [btn_reply("↩️ رجوع", "danger")],
        ]
        return kb_reply(rows)

    def language_menu_kb(self, chat_id):
        selected = self.setting(chat_id, "language")
        rows = []
        for code, name in LANGUAGES:
            if code == selected:
                rows.append([btn_reply(f"✅ {name}", "success")])
            else:
                rows.append([btn_reply(name)])
        rows.append([btn_reply("↩️ رجوع", "danger")])
        return kb_reply(rows)

    def reply_length_menu_kb(self, chat_id):
        selected = self.setting(chat_id, "reply_length")
        row = []
        for key, name in REPLY_LENGTHS:
            if key == selected:
                row.append(btn_reply(f"✅ {name}", "success"))
            else:
                row.append(btn_reply(name))
        return kb_reply([row, [btn_reply("↩️ رجوع", "danger")]])

    def auto_approval_menu_kb(self, chat_id):
        selected = self.setting(chat_id, "auto_approval")
        rows = []
        for key, label in AUTO_APPROVAL:
            emoji = label.split(" ")[0]
            text = label.split(" ", 1)[1] if " " in label else label
            if key == selected:
                rows.append([btn_reply(f"✅ {text}", "success")])
            else:
                rows.append([btn_reply(f"{emoji} {text}")])
        rows.append([btn_reply("↩️ رجوع", "danger")])
        return kb_reply(rows)

    def tasks_menu_kb(self, chat_id):
        return kb_reply([
            [btn_reply("➕ مهمة أو تذكير جديد", "success"), btn_reply("📋 مهامي القادمة", "primary")],
            [btn_reply("✅ المهام المنتهية", "primary")],
            [btn_reply("↩️ رجوع", "danger")],
        ])

    def show_menu(self, chat_id, menu_key, text=None):
        self.current_menu[chat_id] = menu_key
        if menu_key == "main":
            self.nav_stack[chat_id] = []
            kb = self.main_menu_kb(chat_id)
            msg = text or "📋 القائمة الرئيسية:"
        elif menu_key == "model":
            self.nav_stack[chat_id] = ["main"]
            kb = self.model_menu_kb(chat_id)
            msg = text or "🧠 اختر نموذجاً:"
        elif menu_key == "persona":
            self.nav_stack[chat_id] = ["main"]
            kb = self.persona_menu_kb(chat_id)
            msg = text or "🎭 اختر شخصية:"
        elif menu_key == "settings":
            self.nav_stack[chat_id] = ["main"]
            kb = self.settings_menu_kb(chat_id)
            msg = text or "⚙️ الإعدادات:"
        elif menu_key == "language":
            self.nav_stack[chat_id] = ["main", "settings"]
            kb = self.language_menu_kb(chat_id)
            msg = text or "🌍 اختر لغة الرد:"
        elif menu_key == "reply_length":
            self.nav_stack[chat_id] = ["main", "settings"]
            kb = self.reply_length_menu_kb(chat_id)
            msg = text or "✍️ اختر طول الرد:"
        elif menu_key == "auto_approval":
            self.nav_stack[chat_id] = ["main", "settings"]
            kb = self.auto_approval_menu_kb(chat_id)
            msg = text or "✅ الموافقة التلقائية:"
        elif menu_key == "tasks":
            self.nav_stack[chat_id] = ["main"]
            kb = self.tasks_menu_kb(chat_id)
            msg = text or "⏰ المهام والتذكيرات:"
        else:
            kb = self.main_menu_kb(chat_id)
            msg = text or "📋 القائمة الرئيسية:"
        self.send_message(chat_id, msg, reply_markup=kb)

    def go_back(self, chat_id):
        stack = self.nav_stack.get(chat_id, [])
        if stack:
            prev = stack.pop()
            self.show_menu(chat_id, prev)
        else:
            self.show_menu(chat_id, "main")

    def select_model(self, chat_id, label_text):
        cleaned = label_text.replace("✅ ", "").strip()
        for mid, desc in MODELS:
            short = mid.split("/")[1].split(":")[0]
            if cleaned.startswith(short) or cleaned == f"{short} — {desc}":
                self.set_setting(chat_id, "model", mid)
                self.store.save_if_needed(force=True)
                self.send_message(chat_id, f"✅ تم تغيير النموذج إلى: <code>{esc(mid)}</code> ({esc(desc)})")
                self.show_menu(chat_id, "model")
                return
        self.send_message(chat_id, "هذا النموذج غير متاح حالياً. 🔒")

    def select_persona(self, chat_id, label_text):
        cleaned = label_text.replace("✅ ", "").strip()
        for key, (name, _) in PERSONAS.items():
            if cleaned == name:
                self.set_setting(chat_id, "persona", key)
                self.store.save_if_needed(force=True)
                self.send_message(chat_id, f"✅ تم تغيير الشخصية إلى: <b>{esc(name)}</b>")
                self.show_menu(chat_id, "persona")
                return
        if cleaned.startswith("➕") or "شخصية مخصصة" in cleaned:
            self.user_mode[chat_id] = "custom_persona"
            self.send_message(chat_id, "✍️ اكتب وصف الشخصية المخصصة:")
            return
        self.send_message(chat_id, "خيار غير معروف.")

    def select_language(self, chat_id, label_text):
        cleaned = label_text.replace("✅ ", "").strip()
        for code, name in LANGUAGES:
            if cleaned == name:
                self.set_setting(chat_id, "language", code)
                self.store.save_if_needed(force=True)
                self.send_message(chat_id, f"✅ تم تغيير اللغة إلى: {esc(name)}")
                self.show_menu(chat_id, "language")
                return

    def select_reply_length(self, chat_id, label_text):
        cleaned = label_text.replace("✅ ", "").strip()
        for key, name in REPLY_LENGTHS:
            if cleaned == name:
                self.set_setting(chat_id, "reply_length", key)
                self.store.save_if_needed(force=True)
                self.send_message(chat_id, f"✅ تم تغيير طول الرد إلى: {esc(name)}")
                self.show_menu(chat_id, "reply_length")
                return

    def select_auto_approval(self, chat_id, label_text):
        cleaned = label_text.replace("✅ ", "").strip()
        for key, label in AUTO_APPROVAL:
            emoji = label.split(" ")[0]
            text = label.split(" ", 1)[1] if " " in label else label
            if cleaned == text:
                self.set_setting(chat_id, "auto_approval", key)
                self.store.save_if_needed(force=True)
                self.send_message(chat_id, f"✅ تم تغيير الموافقة التلقائية إلى: {esc(text)}")
                self.show_menu(chat_id, "auto_approval")
                return

    def memory_clear_confirm(self, chat_id):
        rows = [[btn_inline("⚠️ نعم، امسح نهائيا", callback_data="memclear:yes", style="danger"),
                 btn_inline("↩️ إلغاء", callback_data="memclear:no", style="primary")]]
        self.send_message(chat_id, "⚠️ هل أنت متأكد من مسح الذاكرة؟", reply_markup=kb_inline(rows))

    def tasks_list(self, chat_id, status_filter):
        tasks = self.udata(chat_id)["tasks"]
        if status_filter == "pending":
            items = [t for t in tasks if t["status"] in ("pending", "running")]
            title = "📋 المهام القادمة"
        else:
            items = [t for t in tasks if t["status"] in ("done", "failed", "cancelled")]
            title = "✅ المهام المنتهية"
        if not items:
            self.send_message(chat_id, f"{title}\n\n(لا توجد)", reply_markup=self.tasks_menu_kb(chat_id))
            return
        self.send_message(chat_id, f"<b>{esc(title)}</b>")
        for t in items[:20]:
            local = datetime.fromtimestamp(t["run_at"], tz=self.tz(chat_id))
            kind = "تذكير" if t["type"] == "reminder" else "مهمة"
            status_txt = {"pending": "قادمة", "running": "جارية", "done": "منتهية", "failed": "فاشلة", "cancelled": "ملغاة"}.get(t["status"], t["status"])
            line = f"<b>{esc(t['text'])}</b>\n{esc(kind)} • {local.strftime('%Y-%m-%d %H:%M')} • {esc(status_txt)}"
            if t.get("result") and t["status"] == "done":
                line += f"\n<i>{esc(str(t['result'])[:200])}</i>"
            rows = []
            if t["status"] in ("pending", "running"):
                rows.append([btn_inline("❌ إلغاء", callback_data=f"task:cancel:{t['id']}", style="danger")])
            self.send_message(chat_id, line, reply_markup=kb_inline(rows) if rows else None)

    def cancel_task_by_id(self, chat_id, task_id):
        for t in self.udata(chat_id)["tasks"]:
            if t["id"] == task_id:
                t["status"] = "cancelled"
                self.store.dirty = True
                self.store.save_if_needed(force=True)
                return t["text"]
        return None

    def process_due_tasks(self):
        now = time.time()
        due = []
        for uid, u in list(self.store.data.get("users", {}).items()):
            for t in u.get("tasks", []):
                if t.get("status") == "pending" and t.get("run_at", 0) <= now:
                    due.append(t)
        for t in due:
            t["status"] = "running"
            self.store.dirty = True
            threading.Thread(target=self._run_task, args=(t,), daemon=True).start()

    def _run_task(self, task):
        chat_id = task["chat_id"]
        try:
            if task["type"] == "reminder":
                text = f"⏰ تذكير: {esc(task['text'])}"
                self.send_message(chat_id, text, reply_markup=self.main_menu_kb(chat_id))
                task["result"] = "sent"
            else:
                prompt = f"Execute this task and report the result concisely: {task['text']}"
                cancel = threading.Event()
                status = {"step": "تنفيذ المهمة..."}
                lock = self.chat_locks[chat_id]
                with lock:
                    reply = self.ask_ai(chat_id, prompt, cancel, status)
                if reply:
                    self.send_message(chat_id, f"✅ نتيجة المهمة:\n{esc(reply)}", reply_markup=self.main_menu_kb(chat_id))
                    task["result"] = reply
                else:
                    self.send_message(chat_id, "⚠️ لم أتمكن من تنفيذ المهمة.", reply_markup=self.main_menu_kb(chat_id))
                    task["result"] = "no reply"
            task["status"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("task run error")
            task["status"] = "failed"
            task["result"] = str(e)
            try:
                self.send_message(chat_id, f"❌ فشلت المهمة: {esc(task['text'])}", reply_markup=self.main_menu_kb(chat_id))
            except Exception:  # noqa: BLE001
                pass
        self.store.dirty = True
        self.store.save_if_needed(force=True)

    def handle_message(self, chat_id=None, message=None):
        pass

    def handle_message_real(self, message):
        pass

    def run(self):
        started = time.monotonic()
        self.tg("deleteMyCommands", {})
        self.tg("setChatMenuButton", {"menu_button": {"type": "default"}})
        self.tg("setMyCommands", {"commands": []})
        log.info("Bot started. Polling for %d seconds (about %.1f hours).", RUN_SECONDS, RUN_SECONDS / 3600)

        last_task_check = 0
        last_save = time.monotonic()
        try:
            while time.monotonic() - started < RUN_SECONDS:
                updates = self.get_updates()
                if updates:
                    for update in updates:
                        update_id = update.get("update_id")
                        if isinstance(update_id, int):
                            self.offset = update_id + 1
                            self.store.data["offset"] = self.offset
                            self.store.dirty = True
                        try:
                            if "callback_query" in update:
                                threading.Thread(target=self.handle_callback, args=(update["callback_query"],), daemon=True).start()
                            elif "message" in update:
                                threading.Thread(target=self.handle_message, args=(update["message"],), daemon=True).start()
                        except Exception:  # noqa: BLE001
                            log.exception("Failed to dispatch update %s", update_id)
                if time.monotonic() - last_task_check > 15:
                    last_task_check = time.monotonic()
                    try:
                        self.process_due_tasks()
                    except Exception:  # noqa: BLE001
                        log.exception("task check error")
                if self.store.dirty and time.monotonic() - last_save > 30:
                    self.store.save()
                    last_save = time.monotonic()
                if not updates:
                    time.sleep(1)
        finally:
            try:
                self.store.save()
            except Exception:  # noqa: BLE001
                pass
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
