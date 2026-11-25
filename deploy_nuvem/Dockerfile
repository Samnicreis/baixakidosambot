FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Copia o binário oficial do Deno 2.x (exigido pelo yt-dlp para decodificar YouTube em 1080p/4K)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Instala FFmpeg (para juntar áudio/vídeo em MP4 e converter/taguear MP3)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py playlists.py uploader_2gb.py ./

# Cria usuário não-root por segurança e compatibilidade em qualquer nuvem
RUN useradd -m -u 1000 botuser && chown -R botuser:botuser /app
USER botuser

EXPOSE 10000

CMD ["python", "bot.py"]
