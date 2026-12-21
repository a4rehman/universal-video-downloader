# yt-dlp 2026.x requires Python 3.11 or newer; 3.9 can no longer install it.
FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium
COPY . .
# A container is a server, so visitors get the safe web rules. For private use on
# your own machine, run it with:  -e OMNISTREAM_MODE=pc
ENV OMNISTREAM_MODE=web
EXPOSE 8501
CMD ["streamlit", "run", "app.py", "--server.port", "8501", "--server.address", "0.0.0.0"]
