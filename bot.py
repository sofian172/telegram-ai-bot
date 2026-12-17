"""Telegram AI chat bot using a free OpenRouter model.

Uses Telegram long polling (getUpdates), so it needs no public server.
Runs for a limited time (just under 6 hours) and is restarted by GitHub Actions.
"""

import logging
import os
import sys
import time
from collections import defaultdict, deque

import requests

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Free OpenRouter models (IDs end with ":free"). Tried in order.
MODELS = [
    "z-ai/glm-5.3:free",
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "recursive/flint-v1.1:free",
]

MAX_HISTORY = 10  # last ~10 messages (user + assistant) per chat
POLL_TIMEOUT = 30  # seconds for Telegram long polling
RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", str(6 * 3600 - 300)))  # ~5h55m

SYSTEM_PROMPT = (
    "\u0623\u0646\u062a \u0645\u0633\u0627\u0639\u062f \u0630\u0643\u064a \u0648\u0648\u062f\u0648\u062f. \u0623\u062c\u0628 \u0639\u0644\u0649 \u0631\u0633\u0627\u0626\u0644 \u0627\u0644\u0645\u0633\u062a\u062e\u062f\u0645 \u0628\u0625\u064a\u062c\u0627\u0632 \u0648\u0648\u0636\u0648\u062d\u060c "
    "\u0648\u0628\u0646\u0641\u0633 \u0644\u063a\u0629 \u0631\u0633\u0627\u0644\u062a\u0647."
)

WELCOME_AR = (
    "\u0623\u0647\u0644\u0627\u064b \u0628\u0643! \ud83d\udc4b\n"
    "\u0623\u0646\u0627 \u0628\u0648\u062a \u0630\u0643\u064a. \u0623\u0631\u0633\u0644 \u0644\u064a \u0623\u064a \u0631\u0633\u0627\u0644\u0629 \u0648\u0633\u0623\u0631\u062f \u0639\u0644\u064a\u0643.\n\n"
    "\u0627\u0644\u0623\u0648\u0627\u0645\u0631:\n"
    "/reset \u2014 \u0644\u0645\u0633\u062d \u0627\u0644\u0645\u062d\u0627\u062f\u062b\u0629 \u0648\u0627\u0644\u0628\u062f\u0621 \u0645\u0646 \u062c\u062f\u064a\u062f."
)
RESET_AR = "\u062a\u0645 \u0645\u0633\u062d \u0627\u0644\u0645\u062d\u0627\u062f\u062b\u0629. \u2705 \u064a\u0645\u0643\u0646\u0643 \u0627\u0644\u0628\u062f\u0621 \u0645\u0646 \u062c\u062f\u064a\u062f."
ERROR_AR = "\u0639\u0630\u0631\u0627\u064b\u060c \u062d\u062f\u062b \u062e\u0637\u0623 \u0645\u0624\u0642\u062a. \u062d\u0627\u0648\u0644 \u0645\u0631\u0629 \u0623\u062e\u0631\u0649 \u0628\u0639\u062f \u0642\u0644\u064a\u0644. \ud83d\ude4f"
TEXT_ONLY_AR = "\u0623\u0631\u0633\u0644 \u0631\u0633\u0627\u0644\u0629 \u0646\u0635\u064a\u0629 \u0645\u0646 \u0641\u0636\u0644\u0643. \ud83d\ude42"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("telegram-bot")


class Config:
    def __init__(self) -> None:
        self.telegram_token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.openrouter_key = os.environ["OPENROUTER_API_KEY"]

    @property
    def telegram_base(self) -> str:
        return f"https://api.telegram.org/bot{self.telegram_token}"


class Bot:
    def __init__(self, config: Config) -> None:
        self.config = config
        # chat_id -> deque of {"role": ..., "content": ...}
        self.history = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
        self.offset = 0

    # ---------- Telegram ----------

    def call_telegram(self, method: str, payload: dict) -> dict | None:
        try:
            resp = requests.post(
                f"{self.config.telegram_base}/{method}",
                json=payload,
                timeout=POLL_TIMEOUT + 20,
            )
        except requests.RequestException as exc:
            # Do not log the exception text: it can contain the token in the URL.
            log.warning("Telegram %s request failed (%s)", method, type(exc).__name__)
            return None

        try:
            data = resp.json()
        except ValueError:
            log.warning("Telegram %s returned HTTP %s", method, resp.status_code)
            return None

        if not data.get("ok"):
            log.warning(
                "Telegram %s error: %s",
                method,
                data.get("description", "unknown"),
            )
            return None
        return data

    def send_message(self, chat_id: int, text: str) -> None:
        # Telegram messages are limited to 4096 characters.
        chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)] or [""]
        for chunk in chunks:
            self.call_telegram(
                "sendMessage",
                {"chat_id": chat_id, "text": chunk},
            )

    def get_updates(self) -> list[dict]:
        data = self.call_telegram(
            "getUpdates",
            {
                "offset": self.offset,
                "timeout": POLL_TIMEOUT,
                "allowed_updates": ["message"],
            },
        )
        if not data:
            return []
        return data.get("result", [])

    # ---------- OpenRouter ----------

    def ask_ai(self, chat_id: int, user_text: str) -> str | None:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(self.history[chat_id])
        messages.append({"role": "user", "content": user_text})

        headers = {
            "Authorization": f"Bearer {self.config.openrouter_key}",
            "Content-Type": "application/json",
            "X-Title": "Telegram AI Bot",
        }

        for model in MODELS:
            payload = {
                "model": model,
                "messages": messages,
                "max_tokens": 1024,
            }
            try:
                resp = requests.post(
                    OPENROUTER_URL, headers=headers, json=payload, timeout=90
                )
            except requests.RequestException as exc:
                log.warning("OpenRouter %s request failed (%s)", model, type(exc).__name__)
                continue

            if resp.status_code != 200:
                log.warning(
                    "OpenRouter %s returned HTTP %s, trying next model",
                    model,
                    resp.status_code,
                )
                continue

            try:
                content = resp.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError):
                log.warning("OpenRouter %s returned an unexpected body", model)
                continue

            if not content or not content.strip():
                log.warning("OpenRouter %s returned empty content", model)
                continue

            log.info("Reply from %s for chat %s", model, chat_id)
            return content.strip()

        log.error("All OpenRouter models failed for chat %s", chat_id)
        return None

    # ---------- Message handling ----------

    def handle_message(self, message: dict) -> None:
        chat_id = message.get("chat", {}).get("id")
        if chat_id is None:
            return

        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            self.send_message(chat_id, TEXT_ONLY_AR)
            return

        text = text.strip()
        log.info("Message from chat %s", chat_id)

        command = text.split()[0].split("@")[0].lower()
        if command == "/start":
            self.send_message(chat_id, WELCOME_AR)
            return
        if command == "/reset":
            self.history[chat_id].clear()
            self.send_message(chat_id, RESET_AR)
            return

        reply = self.ask_ai(chat_id, text)
        if reply is None:
            self.send_message(chat_id, ERROR_AR)
            return

        self.history[chat_id].append({"role": "user", "content": text})
        self.history[chat_id].append({"role": "assistant", "content": reply})
        self.send_message(chat_id, reply)

    # ---------- Main loop ----------

    def run(self) -> None:
        started = time.monotonic()
        log.info(
            "Bot started. Polling for %d seconds (about %.1f hours).",
            RUN_SECONDS,
            RUN_SECONDS / 3600,
        )

        while time.monotonic() - started < RUN_SECONDS:
            updates = self.get_updates()
            if not updates:
                # Brief pause when the long poll returned quickly or failed.
                time.sleep(1)
                continue

            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    self.offset = update_id + 1
                message = update.get("message")
                if message:
                    try:
                        self.handle_message(message)
                    except Exception:  # never let one message stop the bot
                        log.exception("Failed to handle update %s", update_id)
                        chat_id = message.get("chat", {}).get("id")
                        if chat_id is not None:
                            self.send_message(chat_id, ERROR_AR)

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
