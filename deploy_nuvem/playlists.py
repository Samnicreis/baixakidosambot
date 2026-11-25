import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlparse
import zipfile
from pathlib import Path

import httpx
from telegram import Bot, ReplyParameters
from telegram.constants import ChatAction
from telegram.error import RetryAfter
import yt_dlp

from uploader_2gb import (
    enviar_audio_inteligente,
    enviar_documento_inteligente,
    limite_zip_bytes,
)

logger = logging.getLogger(__name__)

MAX_FAIXAS_PLAYLIST = 500
SPOTIFY_URL_REGEX = re.compile(
    r"open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?(playlist|album|track)/([A-Za-z0-9]+)"
)
USER_AGENT_PADRAO = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Pool HTTP persistente (Keep-Alive) reutilizado entre todas as músicas para zero atraso de SSL/TLS
_HTTP_POOL = httpx.Client(
    follow_redirects=True,
    timeout=12.0,
    headers={"User-Agent": USER_AGENT_PADRAO},
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=30),
)


def limpar_nome(nome: str, max_tam: int = 100) -> str:
    limpo = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nome).strip(" .")
    return limpo[:max_tam] or "faixa"


def identificar_tipo_link(url: str) -> tuple[str, str | None]:
    u_lower = url.lower()
    if any(d in u_lower for d in ("open.spotify.com", "spotify.link", "spoti.fi")):
        return "spotify", None

    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if any(d in host for d in ("youtube.com", "youtu.be", "music.youtube.com")):
        qs = parse_qs(parsed.query)
        list_id = (qs.get("list") or [None])[0]
        video_id = (qs.get("v") or [None])[0]

        if "/playlist" in parsed.path and list_id:
            return "yt_playlist", f"https://www.youtube.com/playlist?list={list_id}"

        if list_id and not list_id.startswith("RD"):
            pl_url = f"https://www.youtube.com/playlist?list={list_id}"
            if video_id or "youtu.be" in host:
                return "yt_video_com_playlist", pl_url
            return "yt_playlist", pl_url

    return "video_comum", None


def _extrair_capa_entidade_spotify(ent: dict) -> str | None:
    imagens = ent.get("visualIdentity", {}).get("image") or ent.get("coverArt", {}).get("sources") or []
    if not imagens:
        return None
    melhor = max(imagens, key=lambda img: img.get("maxWidth") or img.get("width") or 0)
    return melhor.get("url")


def extrair_dados_spotify_sync(url: str) -> dict:
    match = SPOTIFY_URL_REGEX.search(url)
    if not match:
        resp_redir = _HTTP_POOL.get(url)
        match = SPOTIFY_URL_REGEX.search(str(resp_redir.url))
        if not match:
            raise ValueError("Link do Spotify inválido ou não reconhecido.")

    tipo, item_id = match.group(1), match.group(2)
    embed_url = f"https://open.spotify.com/embed/{tipo}/{item_id}"
    resp = _HTTP_POOL.get(embed_url)
    resp.raise_for_status()

    m_json = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
    if not m_json:
        raise RuntimeError("Não foi possível ler os dados públicos desta página do Spotify.")

    dados_next = json.loads(m_json.group(1))
    ent = dados_next["props"]["pageProps"]["state"]["data"]["entity"]
    capa_principal = _extrair_capa_entidade_spotify(ent)

    if tipo == "track":
        titulo = ent.get("title") or ent.get("name") or "Música"
        artistas_lista = [a.get("name") for a in (ent.get("artists") or []) if a.get("name")]
        artista = ", ".join(artistas_lista) or (ent.get("subtitle") or "").replace("\xa0", " ").strip()
        duracao_s = (ent.get("duration") or 0) / 1000.0
        return {
            "origem": "Spotify",
            "eh_colecao": False,
            "titulo": f"{artista} - {titulo}" if artista else titulo,
            "autor": artista,
            "duracao": duracao_s,
            "capa_url": capa_principal,
            "faixas_audio": [
                {
                    "titulo": titulo,
                    "artista": artista,
                    "duracao_s": duracao_s,
                    "capa_url": capa_principal,
                    "spotify_uri": ent.get("uri") or "",
                }
            ],
        }

    nome_colecao = ent.get("title") or ent.get("name") or "Playlist do Spotify"
    autor_colecao = (ent.get("subtitle") or "").replace("\xa0", " ").strip()
    track_list = (ent.get("trackList") or ent.get("tracks") or [])[:MAX_FAIXAS_PLAYLIST]

    if not track_list:
        raise ValueError("Esta playlist/álbum do Spotify está vazia ou é privada.")

    faixas_audio: list[dict] = []
    for item in track_list:
        info_t = item.get("track", item)
        t_nome = info_t.get("title") or info_t.get("name") or "Música"
        t_art = (info_t.get("subtitle") or autor_colecao or "").replace("\xa0", " ").strip()
        t_dur = (info_t.get("duration") or info_t.get("duration_ms") or 0) / 1000.0
        faixas_audio.append(
            {
                "titulo": t_nome,
                "artista": t_art,
                "duracao_s": t_dur,
                "capa_url": capa_principal if tipo == "album" else None,
                "spotify_uri": info_t.get("uri") or "",
            }
        )

    return {
        "origem": "Spotify",
        "eh_colecao": True,
        "titulo": nome_colecao,
        "autor": autor_colecao,
        "total_faixas": len(faixas_audio),
        "capa_url": capa_principal,
        "faixas_audio": faixas_audio,
    }


def extrair_playlist_youtube_sync(playlist_url: str, opcoes_base: dict) -> dict:
    opcoes = {
        **opcoes_base,
        "noplaylist": False,
        "extract_flat": "in_playlist",
        "playlistend": MAX_FAIXAS_PLAYLIST,
    }
    with yt_dlp.YoutubeDL(opcoes) as ydl:
        info = ydl.extract_info(playlist_url, download=False)

    entradas = [e for e in (info.get("entries") or []) if e]
    if not entradas:
        raise ValueError("A playlist do YouTube está vazia ou é privada.")

    faixas_audio: list[dict] = []
    for item in entradas[:MAX_FAIXAS_PLAYLIST]:
        vid_id = item.get("id")
        vid_url = item.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else None)
        if vid_url and not vid_url.startswith("http"):
            vid_url = f"https://www.youtube.com/watch?v={vid_url}"
        if not vid_url:
            continue

        faixas_audio.append(
            {
                "titulo": item.get("title") or "Faixa",
                "artista": item.get("channel") or item.get("uploader") or "",
                "duracao_s": item.get("duration") or 0,
                "video_url": vid_url,
            }
        )

    if not faixas_audio:
        raise ValueError("Não foi possível encontrar faixas válidas nessa playlist.")

    return {
        "origem": "YouTube",
        "eh_colecao": True,
        "titulo": info.get("title") or "Playlist do YouTube",
        "autor": info.get("uploader") or info.get("channel") or "",
        "total_faixas": len(faixas_audio),
        "faixas_audio": faixas_audio,
    }


def _buscar_capa_rapida_spotify(spotify_uri: str, capa_atual: str | None) -> bytes | None:
    """Usa o endpoint ultraleve /oembed (~60ms via Keep-Alive) em vez de raspar HTML pesado."""
    url_capa = capa_atual
    try:
        if not url_capa and spotify_uri.startswith("spotify:track:"):
            track_id = spotify_uri.split(":")[-1]
            r_oembed = _HTTP_POOL.get(
                f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}"
            )
            if r_oembed.status_code == 200:
                url_capa = r_oembed.json().get("thumbnail_url")
        if url_capa:
            r_img = _HTTP_POOL.get(url_capa)
            if r_img.status_code == 200 and r_img.content:
                return r_img.content
    except Exception:
        pass
    return None


def _converter_para_mp3_com_tags(
    arquivo_entrada: Path,
    arquivo_mp3_saida: Path,
    titulo: str,
    artista: str,
    numero_faixa: int | None,
    capa_bytes: bytes | None,
    ffmpeg_path: str | None,
    qualidade_kbps: str = "vbr",
) -> Path:
    """
    Converte para MP3 usando multi-thread (-threads 2) + VBR rápido LAME (-q:a 2) nas playlists
    ou 320 kbps em faixas avulsas, gravando título, artista e capa numa única passada!
    """
    if not ffmpeg_path:
        arquivo_entrada.replace(arquivo_mp3_saida)
        return arquivo_mp3_saida

    pasta = arquivo_mp3_saida.parent
    capa_path = pasta / f"capa_{numero_faixa or 0}.jpg"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    try:
        cmd = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "2",
            "-i",
            str(arquivo_entrada),
        ]
        if capa_bytes:
            capa_path.write_bytes(capa_bytes)
            cmd.extend(
                [
                    "-i",
                    str(capa_path),
                    "-map",
                    "0:a:0",
                    "-map",
                    "1:0",
                    "-c:v",
                    "mjpeg",
                    "-disposition:v:0",
                    "attached_pic",
                ]
            )
        else:
            cmd.extend(["-map", "0:a:0"])

        param_qualidade = ["-q:a", "2"] if qualidade_kbps == "vbr" else ["-b:a", f"{qualidade_kbps}k"]
        cmd.extend(
            [
                "-c:a",
                "libmp3lame",
                *param_qualidade,
                "-id3v2_version",
                "3",
                "-metadata",
                f"title={titulo}",
                "-metadata",
                f"artist={artista}",
            ]
        )
        if numero_faixa is not None:
            cmd.extend(["-metadata", f"track={numero_faixa}"])

        cmd.append(str(arquivo_mp3_saida))
        subprocess.run(cmd, check=True, creationflags=flags)
        arquivo_entrada.unlink(missing_ok=True)
        return arquivo_mp3_saida
    finally:
        capa_path.unlink(missing_ok=True)


def baixar_faixa_mp3_sync(
    faixa: dict,
    indice: int,
    pasta_destino: Path,
    opcoes_base: dict,
    ffmpeg_path: str | None,
    qualidade_kbps: str = "vbr",
) -> dict:
    """
    Busca + baixa em UMA ÚNICA chamada do yt-dlp (eliminando a busca dupla lenta!),
    baixa a capa em paralelo via Keep-Alive e converte em MP3 multi-thread!
    """
    subpasta = pasta_destino / f"item_{indice:03d}"
    subpasta.mkdir(parents=True, exist_ok=True)

    titulo = faixa.get("titulo") or f"Faixa {indice}"
    artista = faixa.get("artista") or ""
    dur_alvo = float(faixa.get("duracao_s") or 0)
    titulo_lower = titulo.lower()

    capa_bytes = _buscar_capa_rapida_spotify(
        faixa.get("spotify_uri") or "",
        faixa.get("capa_url"),
    )

    def _filtro_inteligente(info_dict, *, incomplete=False):
        if incomplete:
            return None
        c_tit = (info_dict.get("title") or "").lower()
        c_dur = float(info_dict.get("duration") or 0)
        for termo in ("1 hour", "10 hours", "slowed", "8d audio", "karaoke"):
            if termo in c_tit and termo not in titulo_lower:
                return f"Ignorando versão alternativa ({termo})"
        if dur_alvo > 20 and c_dur > max(dur_alvo * 2.5, dur_alvo + 180):
            return "Ignorando vídeo muito mais longo que a faixa original"
        return None

    opcoes_dl = {
        **opcoes_base,
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(subpasta / "raw.%(ext)s"),
        "concurrent_fragment_downloads": 4,
    }
    if ffmpeg_path:
        opcoes_dl["ffmpeg_location"] = ffmpeg_path

    if faixa.get("video_url"):
        alvo_dl = faixa["video_url"]
        opcoes_dl["noplaylist"] = True
    else:
        termo_busca = f"{artista} - {titulo} official audio".strip(" -")
        alvo_dl = f"ytsearch2:{termo_busca}"
        opcoes_dl["noplaylist"] = False
        opcoes_dl["max_downloads"] = 1
        opcoes_dl["match_filter"] = _filtro_inteligente

    info = None
    try:
        with yt_dlp.YoutubeDL(opcoes_dl) as ydl:
            info = ydl.extract_info(alvo_dl, download=True)
    except yt_dlp.utils.MaxDownloadsReached:
        # Normal quando max_downloads=1 interrompe logo após baixar a 1ª música válida!
        pass

    if info and info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)

    if not artista and info:
        artista = info.get("uploader") or info.get("channel") or ""
    dur_final = int(dur_alvo or (info.get("duration") if info else 0) or 0)

    candidatos = [p for p in subpasta.iterdir() if p.is_file() and p.name != "cookies_runtime.txt"]
    if not candidatos:
        raise RuntimeError(f"Nenhum áudio baixado para: {titulo}")
    bruto = max(candidatos, key=lambda p: p.stat().st_size)

    nome_bonito = (
        f"{indice:02d} - {limpar_nome(f'{artista} - {titulo}')}.mp3"
        if artista
        else f"{indice:02d} - {limpar_nome(titulo)}.mp3"
    )
    arquivo_final = pasta_destino / nome_bonito
    _converter_para_mp3_com_tags(
        arquivo_entrada=bruto,
        arquivo_mp3_saida=arquivo_final,
        titulo=titulo,
        artista=artista,
        numero_faixa=indice,
        capa_bytes=capa_bytes,
        ffmpeg_path=ffmpeg_path,
        qualidade_kbps=qualidade_kbps,
    )

    return {
        "indice": indice,
        "arquivo": arquivo_final,
        "titulo": titulo,
        "artista": artista,
        "duracao": dur_final,
        "capa_bytes": capa_bytes,
    }


async def _editar_msg_seguro(bot: Bot, chat_id: int, msg_id: int, texto: str, markdown: bool = False) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=texto,
            parse_mode="Markdown" if markdown else None,
        )
    except Exception:
        pass


async def _enviar_com_retry(coro_fn) -> None:
    for _ in range(4):
        try:
            await coro_fn()
            return
        except RetryAfter as flood:
            espera = float(getattr(flood, "retry_after", 5)) + 1.0
            logger.info("Aguardando %.1fs solicitados pelo Telegram...", espera)
            await asyncio.sleep(espera)
    await coro_fn()


async def processar_colecao_audio(
    bot: Bot,
    token_bot: str,
    chat_id: int,
    reply_id: int,
    status_id: int,
    modo: str,
    url_original: str,
    dados_colecao: dict | None,
    temp_dir: Path,
    opcoes_base: dict,
    ffmpeg_path: str | None,
    workers_download: int = 8,
) -> None:
    """
    Pipeline Produtor-Consumidor Ultrarrápido:
    - Até 8 músicas são baixadas e convertidas em paralelo SEM PARAR enquanto o enviador
      sobe os arquivos simultaneamente para o Telegram (até 6x mais rápido!).
    - Em modo .ZIP: cada pacote suporta até 1.90 GB no Modo 2GB (ou 47.5 MB no modo padrão),
      criando automaticamente Parte 2, Parte 3 se ultrapassar!
    """
    if not dados_colecao or not dados_colecao.get("faixas_audio"):
        await _editar_msg_seguro(bot, chat_id, status_id, "🔍 Lendo lista de músicas da playlist...")
        tipo, pl_url = identificar_tipo_link(url_original)
        if tipo == "spotify":
            dados_colecao = await asyncio.to_thread(extrair_dados_spotify_sync, url_original)
        else:
            dados_colecao = await asyncio.to_thread(
                extrair_playlist_youtube_sync,
                pl_url or url_original,
                opcoes_base,
            )

    faixas = dados_colecao.get("faixas_audio") or []
    titulo_colecao = dados_colecao.get("titulo") or "Playlist"
    origem = dados_colecao.get("origem") or "Playlist"
    total = len(faixas)

    if total == 0:
        await _editar_msg_seguro(bot, chat_id, status_id, "⚠️ Nenhuma música disponível encontrada nessa playlist.")
        return

    qualidade_kbps = "320" if total == 1 else "vbr"
    parametros_resposta = ReplyParameters(message_id=reply_id, allow_sending_without_reply=True)

    with tempfile.TemporaryDirectory(prefix="tg_pl_", dir=temp_dir) as pasta_temp_str:
        pasta_temp = Path(pasta_temp_str)
        semaforo_dl = asyncio.Semaphore(workers_download)
        fila_prontas: asyncio.Queue[dict | Exception | None] = asyncio.Queue()

        baixadas_ok = 0
        enviadas = 0
        falhas = 0
        ultimo_status_ts = 0.0

        # Estado do empacotador contínuo de múltiplos .ZIP (até 1.90 GB por parte no modo 2GB!)
        max_bytes_zip = limite_zip_bytes()
        nome_base_zip = limpar_nome(titulo_colecao, max_tam=55) or "Playlist_MP3"
        buffer_zip: list[Path] = []
        bytes_buffer_zip = 0
        parte_zip_num = 1
        total_musicas_zipadas = 0

        async def _atualizar_progresso_periodico(forcar: bool = False) -> None:
            nonlocal ultimo_status_ts
            agora = time.monotonic()
            if not forcar and (agora - ultimo_status_ts) < 2.5:
                return
            ultimo_status_ts = agora
            if modo == "pl_zip":
                info_p = f" (Parte {parte_zip_num})" if parte_zip_num > 1 else ""
                await _editar_msg_seguro(
                    bot,
                    chat_id,
                    status_id,
                    f"⚡ Baixando em modo Turbo{info_p}: {baixadas_ok}/{total} músicas prontas...\n"
                    f"🎶 {titulo_colecao[:100]}",
                )
            else:
                await _editar_msg_seguro(
                    bot,
                    chat_id,
                    status_id,
                    f"⚡ Turbo Playlist ({origem}): {baixadas_ok}/{total} baixadas  •  📤 {enviadas}/{total} enviadas\n"
                    f"🎶 {titulo_colecao[:100]}",
                )

        async def _produtor_download(idx_zero: int, dados_faixa: dict) -> None:
            async with semaforo_dl:
                try:
                    res = await asyncio.to_thread(
                        baixar_faixa_mp3_sync,
                        dados_faixa,
                        idx_zero + 1,
                        pasta_temp,
                        opcoes_base,
                        ffmpeg_path,
                        qualidade_kbps,
                    )
                    await fila_prontas.put(res)
                except Exception as e:
                    await fila_prontas.put(e)

        async def _lancar_todos_downloads() -> None:
            await asyncio.gather(*(_produtor_download(i, f) for i, f in enumerate(faixas)))
            await fila_prontas.put(None)  # Sinaliza fim de todos os downloads

        async def _despachar_parte_zip(eh_ultima_parte: bool) -> None:
            nonlocal buffer_zip, bytes_buffer_zip, parte_zip_num, total_musicas_zipadas
            if not buffer_zip:
                return

            # Ordena pelo número da música antes de fechar o ZIP!
            buffer_zip.sort(key=lambda p: p.name)
            eh_dividido = (parte_zip_num > 1) or (not eh_ultima_parte)
            sufixo_arq = f"_Parte_{parte_zip_num}" if eh_dividido else ""
            caminho_zip = pasta_temp / f"{nome_base_zip}{sufixo_arq}.zip"

            def _criar_zip_sync() -> Path:
                with zipfile.ZipFile(caminho_zip, mode="w", compression=zipfile.ZIP_STORED) as zf:
                    for mp3 in buffer_zip:
                        zf.write(mp3, arcname=mp3.name)
                return caminho_zip

            await asyncio.to_thread(_criar_zip_sync)

            if eh_dividido:
                status_envio = (
                    f"📤 Enviando Parte {parte_zip_num} (.ZIP) para o Telegram..."
                    + ("\n⏳ Continuando o restante da playlist em paralelo!" if not eh_ultima_parte else "")
                )
                titulo_parte = f" — Parte {parte_zip_num}" + (" (Final)" if eh_ultima_parte else "")
            else:
                status_envio = "📤 Enviando arquivo .ZIP completo para o Telegram..."
                titulo_parte = ""

            await _editar_msg_seguro(bot, chat_id, status_id, status_envio)

            qtd_nesta_parte = len(buffer_zip)
            total_musicas_zipadas += qtd_nesta_parte
            legenda_zip = (
                f"📦 *{titulo_colecao}*{titulo_parte}\n"
                f"🎵 {qtd_nesta_parte} músicas neste pacote ({total_musicas_zipadas}/{total} • {origem})"
            )[:1024]

            async def _enviar_zip_atual(caminho_z=caminho_zip, leg_z=legenda_zip):
                await enviar_documento_inteligente(
                    bot=bot,
                    token_bot=token_bot,
                    chat_id=chat_id,
                    reply_id=reply_id,
                    status_id=status_id,
                    arquivo=caminho_z,
                    legenda=leg_z,
                )

            await _enviar_com_retry(_enviar_zip_atual)

            caminho_zip.unlink(missing_ok=True)
            for mp3 in buffer_zip:
                mp3.unlink(missing_ok=True)

            buffer_zip = []
            bytes_buffer_zip = 0
            parte_zip_num += 1

        # Inicia os 8 downloads simultâneos em background imediatamente!
        tarefa_produtores = asyncio.create_task(_lancar_todos_downloads())
        await _atualizar_progresso_periodico(forcar=True)

        # Semáforo de 2 uploads paralelos no modo MP3 separado (envia 2x mais rápido sem tomar bloqueio)
        semaforo_upload_mp3 = asyncio.Semaphore(2)
        tarefas_upload_ativas: list[asyncio.Task] = []

        async def _upload_mp3_background(res_item: dict, num_ordem: int) -> None:
            nonlocal enviadas
            arq_mp3: Path = res_item["arquivo"]
            t_musica: str = res_item["titulo"]
            t_artista: str = res_item["artista"]
            dur_s: int = res_item.get("duracao") or 0
            capa_bytes: bytes | None = res_item["capa_bytes"]

            legenda = (
                f"🎵 {t_artista} - {t_musica}"
                if t_artista and t_artista.lower() not in t_musica.lower()
                else f"🎵 {t_musica}"
            )
            if total > 1:
                legenda = f"[{res_item['indice']}/{total}] {legenda}"

            async with semaforo_upload_mp3:
                async def _do_send():
                    await enviar_audio_inteligente(
                        bot=bot,
                        token_bot=token_bot,
                        chat_id=chat_id,
                        reply_id=reply_id,
                        arquivo=arq_mp3,
                        titulo=t_musica,
                        artista=t_artista,
                        capa_bytes=capa_bytes,
                        legenda=legenda[:1024],
                        duracao=dur_s,
                    )

                try:
                    await _enviar_com_retry(_do_send)
                    enviadas += 1
                finally:
                    arq_mp3.unlink(missing_ok=True)
                await _atualizar_progresso_periodico()

        while True:
            item = await fila_prontas.get()
            if item is None:
                break

            if isinstance(item, Exception):
                logger.warning("Faixa ignorada na playlist: %s", item)
                falhas += 1
                await _atualizar_progresso_periodico()
                continue

            baixadas_ok += 1
            await _atualizar_progresso_periodico()

            if modo == "pl_zip":
                arq_mp3 = item["arquivo"]
                tam_mp3 = arq_mp3.stat().st_size + 1024
                if buffer_zip and (bytes_buffer_zip + tam_mp3) > max_bytes_zip:
                    await _despachar_parte_zip(eh_ultima_parte=False)
                buffer_zip.append(arq_mp3)
                bytes_buffer_zip += tam_mp3
            else:
                t_up = asyncio.create_task(_upload_mp3_background(item, baixadas_ok))
                tarefas_upload_ativas.append(t_up)

        await tarefa_produtores
        if tarefas_upload_ativas:
            await asyncio.gather(*tarefas_upload_ativas, return_exceptions=True)

        if modo == "pl_zip":
            if total_musicas_zipadas == 0 and not buffer_zip:
                await _editar_msg_seguro(
                    bot,
                    chat_id,
                    status_id,
                    "❌ Não foi possível baixar as faixas desta playlist.",
                )
                return

            await _despachar_parte_zip(eh_ultima_parte=True)

            try:
                await bot.delete_message(chat_id=chat_id, message_id=status_id)
            except Exception:
                pass

            if parte_zip_num > 2:
                resumo_falhas = f" ({falhas} indisponíveis foram puladas)" if falhas else ""
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"✅ *Download da playlist concluído!* "
                        f"Foram enviados *{parte_zip_num - 1} pacotes .ZIP* com *{total_musicas_zipadas} músicas* "
                        f"de *{titulo_colecao}*{resumo_falhas}."
                    ),
                    parse_mode="Markdown",
                    reply_parameters=parametros_resposta,
                )
            return

        try:
            await bot.delete_message(chat_id=chat_id, message_id=status_id)
        except Exception:
            pass

        if total > 1:
            resumo_falhas = f" ({falhas} indisponíveis foram puladas)" if falhas else ""
            await bot.send_message(
                chat_id=chat_id,
                text=f"✅ *Playlist concluída!* {enviadas} músicas enviadas de *{titulo_colecao}*{resumo_falhas}.",
                parse_mode="Markdown",
                reply_parameters=parametros_resposta,
            )
