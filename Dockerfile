FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/app/data

WORKDIR /app

# Run as an unprivileged user (uid 1000 matches the first user on most Linux hosts)
RUN useradd --create-home --uid 1000 bot

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
RUN mkdir -p /app/data && chown bot:bot /app/data

USER bot

CMD ["python", "bot.py"]
