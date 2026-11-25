# 🎬 Baixaki do Sam — Bot 24/7 Híbrido + 2 GB Multi-Conexão (`D:\TelegramVideoBot`)

Bot do Telegram (@baixaki_do_sam_bot) com suporte a:
- **Vídeos em até 4K / 2K / 1080p Full HD** de mais de 1.000 sites.
- **Playlists e Álbuns completos (YouTube e Spotify)** em MP3 separadas no chat ou em pacote `.ZIP`.
- **Modo 2 GB Multi-Conexão (16 Sockets TCP MTProto + `cryptg`):** envia arquivos únicos de até **2.000 MB (2 GB)** em alta velocidade.
- **Modo Híbrido Automático:** nuvem 24h no Render + Turbo Residencial invisível no Windows (`D:\TelegramVideoBot`).

## Arquivos Principais
- `bot.py` — Central principal (Webhook na nuvem + Menus interativos).
- `playlists.py` — Extrator paralelo (8 downloads simultâneos) de Spotify e YouTube + empacotador `.ZIP`.
- `uploader_2gb.py` — Motor de upload paralelo de 16 conexões TCP independentes (até 2 GB por arquivo).
- `auxiliar_pc.py` — Agente invisível residencial iniciado automaticamente com o Windows.
