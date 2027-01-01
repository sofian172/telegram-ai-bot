FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
# Infinite polling: the bot runs 24/7 and never stops on its own.
ENV MAX_RUN_SECONDS=0

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "-u", "bot.py"]
