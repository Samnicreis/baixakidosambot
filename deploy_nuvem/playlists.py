import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from urllib.parse import parse_qs, urlparse
import zipfile
from pathlib import Path

import httpx
from telegram import Bot, ReplyParameters
from telegram.constants import ChatAction
from telegram.error import RetryAfter
import yt_dlp

logger = logging.getLogger(__name__)

MAX_FAIXAS_PLAYLIST = 500
SPOTIFY_URL_REGEX = re.compile(
    r"open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?(playlist|album|track)/([A-Za-z0-9]+)"
)
USER_AGENT_PADRAO = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def limpar_nome(nome: str, max_tam: int = 100) -> str:
    limpo = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nome).strip(" .")
    return limpo[:max_tam] or "faixa"


def identificar_tipo_link(url: str) -> tuple[str, str | None]:
    """
    Classifica o link enviado:
    - ('spotify', None) -> faixa, álbum ou playlist do Spotify
    - ('yt_playlist', playlist_url) -> link direto de playlist do YouTube / YouTube Music
    - ('yt_video_com_playlist', playlist_url) -> vídeo do YouTube que faz parte de uma playlist real (PL... / OLAK...)
    - ('video_comum', None) -> vídeo comum de qualquer site
    """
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

        # Ignora mixes automáticos infinitos do YouTube (começam com RD)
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
    """
    Extrai metadados públicos de playlist, álbum ou faixa única do Spotify (sem precisar de chaves de API).
    """
    with httpx.Client(follow_redirects=True, timeout=20.0, headers={"User-Agent": USER_AGENT_PADRAO}) as client:
        match = SPOTIFY_URL_REGEX.search(url)
        if not match:
            # Resolve links curtos como spotify.link/...
            resp_redir = client.get(url)
            match = SPOTIFY_URL_REGEX.search(str(resp_redir.url))
            if not match:
                raise ValueError("Link do Spotify inválido ou não reconhecido.")

        tipo, item_id = match.group(1), match.group(2)
        embed_url = f"https://open.spotify.com/embed/{tipo}/{item_id}"
        resp = client.get(embed_url)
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

    # Playlist ou Álbum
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
    """Lê rapidamente todas as faixas de uma playlist do YouTube / YouTube Music."""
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


def _buscar_capa_faixa_spotify(spotify_uri: str, capa_atual: str | None) -> bytes | None:
    """Baixa a capa oficial da faixa (640x640) para embutir no MP3 e exibir no player do Telegram."""
    url_capa = capa_atual
    try:
        with httpx.Client(follow_redirects=True, timeout=8.0, headers={"User-Agent": USER_AGENT_PADRAO}) as client:
            if not url_capa and spotify_uri.startswith("spotify:track:"):
                track_id = spotify_uri.split(":")[-1]
                r_emb = client.get(f"https://open.spotify.com/embed/track/{track_id}")
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r_emb.text, re.S)
                if m:
                    ent = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
                    url_capa = _extrair_capa_entidade_spotify(ent)
            if url_capa:
                r_img = client.get(url_capa)
                if r_img.status_code == 200 and r_img.content:
                    return r_img.content
    except Exception:
        pass
    return None


def _escolher_melhor_video_youtube(faixa: dict, opcoes_base: dict) -> str:
    """
    Converte uma faixa do Spotify no link oficial equivalente do YouTube Music / YouTube,
    comparando título e duração para evitar vídeos errados, cortes curtos ou versões de 1 hora.
    """
    titulo = faixa.get("titulo") or ""
    artista = faixa.get("artista") or ""
    dur_alvo = float(faixa.get("duracao_s") or 0)

    termo_busca = f"{artista} - {titulo} official audio".strip(" -")
    opcoes_busca = {
        **opcoes_base,
        "extract_flat": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(opcoes_busca) as ydl:
        res = ydl.extract_info(f"ytsearch4:{termo_busca}", download=False)

    candidatos = [e for e in (res.get("entries") or []) if e and (e.get("url") or e.get("id"))]
    if not candidatos:
        raise RuntimeError(f"Não encontrei áudio equivalente para: {artista} - {titulo}")

    titulo_lower = titulo.lower()
    melhor_url = None
    menor_penalidade = float("inf")

    for idx, cand in enumerate(candidatos):
        c_url = cand.get("url") or f"https://www.youtube.com/watch?v={cand['id']}"
        if not c_url.startswith("http"):
            c_url = f"https://www.youtube.com/watch?v={c_url}"

        c_dur = float(cand.get("duration") or 0)
        c_titulo = (cand.get("title") or "").lower()

        # Penaliza diferença de duração para acertar a gravação de estúdio exata
        penalidade = idx * 3.0
        if dur_alvo > 0 and c_dur > 0:
            penalidade += abs(c_dur - dur_alvo)
        elif dur_alvo > 0 and c_dur == 0:
            penalidade += 30.0

        # Evita versões "slowed", "1 hour", "karaoke" se a música original não pedir isso
        for palavra_indesejada in ("1 hour", "10 hours", "slowed", "karaoke", "8d audio", "nightcore"):
            if palavra_indesejada in c_titulo and palavra_indesejada not in titulo_lower:
                penalidade += 120.0

        if penalidade < menor_penalidade:
            menor_penalidade = penalidade
            melhor_url = c_url

    return melhor_url or candidatos[0].get("url")


def _converter_para_mp3_com_tags(
    arquivo_entrada: Path,
    arquivo_mp3_saida: Path,
    titulo: str,
    artista: str,
    numero_faixa: int | None,
    capa_bytes: bytes | None,
    ffmpeg_path: str | None,
    qualidade_kbps: str = "256",
) -> Path:
    """
    Converte qualquer áudio/vídeo para MP3 de alta qualidade (libmp3lame) e já grava
    título, artista e capa oficial do álbum (ID3v2.3) em uma única passada rápida do FFmpeg!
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

        cmd.extend(
            [
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{qualidade_kbps}k",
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
    qualidade_kbps: str = "256",
) -> dict:
    """
    Baixa uma única faixa da playlist (YouTube ou Spotify), converte para MP3 com tags + capa
    e retorna {'arquivo': Path, 'titulo': str, 'artista': str, 'capa_bytes': bytes | None}.
    """
    subpasta = pasta_destino / f"item_{indice:03d}"
    subpasta.mkdir(parents=True, exist_ok=True)

    url_video = faixa.get("video_url") or _escolher_melhor_video_youtube(faixa, opcoes_base)
    capa_bytes = _buscar_capa_faixa_spotify(
        faixa.get("spotify_uri") or "",
        faixa.get("capa_url"),
    )

    opcoes_dl = {
        **opcoes_base,
        "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": str(subpasta / "raw.%(ext)s"),
    }
    if ffmpeg_path:
        opcoes_dl["ffmpeg_location"] = ffmpeg_path

    with yt_dlp.YoutubeDL(opcoes_dl) as ydl:
        info = ydl.extract_info(url_video, download=True)

    titulo = faixa.get("titulo") or info.get("title") or f"Faixa {indice}"
    artista = faixa.get("artista") or info.get("uploader") or info.get("channel") or ""

    candidatos = [p for p in subpasta.iterdir() if p.is_file()]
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
        "arquivo": arquivo_final,
        "titulo": titulo,
        "artista": artista,
        "capa_bytes": capa_bytes,
    }


def empacotar_zips_ate_limite(
    arquivos_mp3: list[Path],
    nome_playlist: str,
    pasta_destino: Path,
    max_bytes_por_zip: int = int(47.5 * 1024 * 1024),
) -> list[Path]:
    """
    Empacota todas as músicas em .ZIP.
    - Se tudo couber em 47.5 MB, gera 1 único arquivo 'Nome_da_Playlist.zip'.
    - Se passar de 47.5 MB (limite de 50 MB do Telegram), divide em pacotes independentes
      ('Nome_Parte_1.zip', 'Nome_Parte_2.zip'...) fáceis de abrir no celular ou PC!
    """
    nome_base = limpar_nome(nome_playlist, max_tam=60) or "Playlist_MP3"
    grupos: list[list[Path]] = []
    grupo_atual: list[Path] = []
    bytes_atual = 0

    for arq in arquivos_mp3:
        tam = arq.stat().st_size + 1024  # margem para cabeçalho ZIP
        if grupo_atual and (bytes_atual + tam) > max_bytes_por_zip:
            grupos.append(grupo_atual)
            grupo_atual = [arq]
            bytes_atual = tam
        else:
            grupo_atual.append(arq)
            bytes_atual += tam

    if grupo_atual:
        grupos.append(grupo_atual)

    zips_gerados: list[Path] = []
    total_grupos = len(grupos)

    for i, grupo in enumerate(grupos, start=1):
        sufixo = f"_Parte_{i}_de_{total_grupos}" if total_grupos > 1 else ""
        caminho_zip = pasta_destino / f"{nome_base}{sufixo}.zip"
        # ZIP_STORED é instantâneo pois arquivos MP3 já possuem compressão máxima
        with zipfile.ZipFile(caminho_zip, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for mp3 in grupo:
                zf.write(mp3, arcname=mp3.name)
        zips_gerados.append(caminho_zip)

    return zips_gerados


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
    """Executa envio ao Telegram respeitando automaticamente eventuais limites de flood (RetryAfter)."""
    for _ in range(4):
        try:
            await coro_fn()
            return
        except RetryAfter as flood:
            espera = float(getattr(flood, "retry_after", 5)) + 1.5
            logger.info("Aguardando %.1fs solicitados pelo Telegram (anti-spam)...", espera)
            await asyncio.sleep(espera)
    await coro_fn()


async def processar_colecao_audio(
    bot: Bot,
    chat_id: int,
    reply_id: int,
    status_id: int,
    modo: str,
    url_original: str,
    dados_colecao: dict | None,
    temp_dir: Path,
    opcoes_base: dict,
    ffmpeg_path: str | None,
) -> None:
    """
    Executa o download completo de uma Playlist (YouTube / Spotify) ou Faixa Spotify:
    - modo == 'pl_mp3' ou 'sp_track': envia todas as músicas separadas em MP3 direto no chat.
    - modo == 'pl_zip': baixa todas em MP3, junta em .ZIP (dividindo automaticamente se > 48 MB) e envia.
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

    qualidade_kbps = "320" if total == 1 else "256"
    parametros_resposta = ReplyParameters(message_id=reply_id, allow_sending_without_reply=True)

    with tempfile.TemporaryDirectory(prefix="tg_pl_", dir=temp_dir) as pasta_temp_str:
        pasta_temp = Path(pasta_temp_str)
        enviadas = 0
        falhas = 0

        # Estado do empacotador contínuo de múltiplos .ZIP (até 47.5 MB por parte)
        limite_parte_zip = int(47.5 * 1024 * 1024)
        nome_base_zip = limpar_nome(titulo_colecao, max_tam=55) or "Playlist_MP3"
        buffer_zip: list[Path] = []
        bytes_buffer_zip = 0
        parte_zip_num = 1
        total_musicas_zipadas = 0

        async def _despachar_parte_zip(eh_ultima_parte: bool) -> None:
            nonlocal buffer_zip, bytes_buffer_zip, parte_zip_num, total_musicas_zipadas
            if not buffer_zip:
                return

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
                    + ("\n⏳ Já vou continuar baixando a próxima parte em seguida!" if not eh_ultima_parte else "")
                )
                titulo_parte = f" — Parte {parte_zip_num}" + (" (Final)" if eh_ultima_parte else "")
            else:
                status_envio = "📤 Enviando arquivo .ZIP completo para o Telegram..."
                titulo_parte = ""

            await _editar_msg_seguro(bot, chat_id, status_id, status_envio)
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            except Exception:
                pass

            qtd_nesta_parte = len(buffer_zip)
            total_musicas_zipadas += qtd_nesta_parte
            legenda_zip = (
                f"📦 *{titulo_colecao}*{titulo_parte}\n"
                f"🎵 {qtd_nesta_parte} músicas neste pacote ({total_musicas_zipadas}/{total} processadas • {origem})"
            )[:1024]

            async def _enviar_zip_atual(caminho_z=caminho_zip, leg_z=legenda_zip):
                with open(caminho_z, "rb") as f_zip:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=f_zip,
                        caption=leg_z,
                        parse_mode="Markdown",
                        reply_parameters=parametros_resposta,
                        read_timeout=300,
                        write_timeout=300,
                    )

            await _enviar_com_retry(_enviar_zip_atual)

            # Limpa imediatamente do disco todas as músicas que já foram nesta parte do ZIP!
            caminho_zip.unlink(missing_ok=True)
            for mp3 in buffer_zip:
                mp3.unlink(missing_ok=True)

            buffer_zip = []
            bytes_buffer_zip = 0
            parte_zip_num += 1
            if not eh_ultima_parte:
                await asyncio.sleep(1.0)

        # Baixa em pequenos lotes de 3 em paralelo para ser até 3x mais rápido mantendo a ordem!
        tamanho_lote = 3
        for inicio_lote in range(0, total, tamanho_lote):
            fatia = faixas[inicio_lote : inicio_lote + tamanho_lote]

            if modo == "pl_zip":
                info_parte = f" (montando Parte {parte_zip_num})" if parte_zip_num > 1 else ""
                await _editar_msg_seguro(
                    bot,
                    chat_id,
                    status_id,
                    f"📦 Convertendo músicas para o .ZIP{info_parte}: {inicio_lote}/{total}...\n"
                    f"🎶 {titulo_colecao[:100]}",
                )
            else:
                await _editar_msg_seguro(
                    bot,
                    chat_id,
                    status_id,
                    f"🎵 Baixando e enviando MP3 ({origem}): {enviadas}/{total} enviadas...\n"
                    f"🎶 {titulo_colecao[:100]}",
                )

            tarefas_lote = [
                asyncio.to_thread(
                    baixar_faixa_mp3_sync,
                    faixa,
                    inicio_lote + offset + 1,
                    pasta_temp,
                    opcoes_base,
                    ffmpeg_path,
                    qualidade_kbps,
                )
                for offset, faixa in enumerate(fatia)
            ]
            resultados = await asyncio.gather(*tarefas_lote, return_exceptions=True)

            for res in resultados:
                if isinstance(res, Exception):
                    logger.warning("Faixa ignorada por erro na playlist: %s", res)
                    falhas += 1
                    continue

                arq_mp3: Path = res["arquivo"]
                t_musica: str = res["titulo"]
                t_artista: str = res["artista"]
                capa_bytes: bytes | None = res["capa_bytes"]

                if modo == "pl_zip":
                    tam_mp3 = arq_mp3.stat().st_size + 1024
                    # Se adicionar esta música passar de ~47.5 MB, envia já a Parte atual e abre a próxima!
                    if buffer_zip and (bytes_buffer_zip + tam_mp3) > limite_parte_zip:
                        await _despachar_parte_zip(eh_ultima_parte=False)
                    buffer_zip.append(arq_mp3)
                    bytes_buffer_zip += tam_mp3
                else:
                    try:
                        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                    except Exception:
                        pass

                    legenda = (
                        f"🎵 {t_artista} - {t_musica}"
                        if t_artista and t_artista.lower() not in t_musica.lower()
                        else f"🎵 {t_musica}"
                    )
                    if total > 1:
                        legenda = f"[{enviadas + 1}/{total}] {legenda}"

                    async def _enviar_faixa_atual(
                        caminho=arq_mp3,
                        tit=t_musica,
                        art=t_artista,
                        cap=capa_bytes,
                        leg=legenda[:1024],
                    ):
                        with open(caminho, "rb") as f_audio:
                            await bot.send_audio(
                                chat_id=chat_id,
                                audio=f_audio,
                                title=tit[:100],
                                performer=art[:64] if art else None,
                                thumbnail=cap,
                                caption=leg,
                                reply_parameters=parametros_resposta,
                                read_timeout=240,
                                write_timeout=240,
                            )

                    await _enviar_com_retry(_enviar_faixa_atual)
                    arq_mp3.unlink(missing_ok=True)
                    enviadas += 1
                    if total > 1:
                        await asyncio.sleep(1.0)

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
