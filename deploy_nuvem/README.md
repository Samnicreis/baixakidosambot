# 🎬 Baixaki do Sam — Telegram Video & MP3 Bot

Bot do Telegram desenvolvido em Python para baixar vídeos de diversas plataformas (YouTube, TikTok, Instagram, X/Twitter, Reddit, Facebook e mais de 1.000 sites) com seleção interativa de qualidade (até **4K / 1080p Full HD**) e extração de áudio em **MP3 (320 kbps)**.

## ✨ Funcionalidades
- 🔍 **Menu interativo de resoluções:** escolha entre 4K, 2K, 1080p Full HD, 720p, 480p ou 360p direto nos botões do chat.
- 🎵 **Extração de MP3 (320 kbps):** converte o áudio em alta qualidade com metadados de título e artista.
- ✂️ **Divisão automática sem perda de qualidade:** vídeos acima do limite de 50 MB do Telegram são divididos via `FFmpeg` mantendo 100% da resolução original.
- ☁️ **Pronto para Nuvem 24/7:** suporte nativo a Docker, Webhook oficial criptografado e rota `/health`.

## 🛠️ Tecnologias
- Python 3.12 • `python-telegram-bot` • `yt-dlp` • `FFmpeg` • `aiohttp` • Docker
