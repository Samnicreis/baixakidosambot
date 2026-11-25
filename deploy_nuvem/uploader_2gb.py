import asyncio
import hashlib
import logging
import math
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from dotenv import load_dotenv
from telegram import Bot, ReplyParameters

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger(__name__)

# Limites dinâmicos conforme ativação do MTProto 2GB
BYTES_LIMITE_2GB = int(1990 * 1024 * 1024)  # ~1.99 GB (margem segura dentro dos 2000 MB do Telegram)
BYTES_LIMITE_PADRAO = int(49.0 * 1024 * 1024)  # 49 MB caso API_ID/API_HASH ainda não estejam no .env

_CLIENTE_MTPROTO = None
_LOCK_MTPROTO = asyncio.Lock()


def obter_credenciais_mtproto() -> tuple[int | None, str | None]:
    raw_id = (os.getenv("TELEGRAM_API_ID") or "").strip()
    raw_hash = (os.getenv("TELEGRAM_API_HASH") or "").strip()
    if raw_id.isdigit() and len(raw_hash) >= 16:
        return int(raw_id), raw_hash
    return None, None


def modo_2gb_ativo() -> bool:
    api_id, api_hash = obter_credenciais_mtproto()
    return bool(api_id and api_hash)


def limite_upload_bytes() -> int:
    return BYTES_LIMITE_2GB if modo_2gb_ativo() else BYTES_LIMITE_PADRAO


def limite_zip_bytes() -> int:
    # Em modo 2GB, cada pacote .ZIP comporta até 1.90 GB (~300 músicas num único ZIP!) antes de criar Parte 2
    return int(1900 * 1024 * 1024) if modo_2gb_ativo() else int(47.5 * 1024 * 1024)


async def obter_cliente_mtproto(token_bot: str):
    """Inicializa e mantém ativa uma conexão MTProto de alta velocidade com cryptg nativo."""
    global _CLIENTE_MTPROTO
    api_id, api_hash = obter_credenciais_mtproto()
    if not api_id or not api_hash:
        return None

    async with _LOCK_MTPROTO:
        if _CLIENTE_MTPROTO is not None and _CLIENTE_MTPROTO.is_connected():
            return _CLIENTE_MTPROTO

        from telethon import TelegramClient

        sufixo = hashlib.sha256(token_bot.encode()).hexdigest()[:10]
        caminho_sessao = str(CACHE_DIR / f"mtproto_bot_{sufixo}")

        cliente = TelegramClient(
            caminho_sessao,
            api_id,
            api_hash,
            receive_updates=True,
            flood_sleep_threshold=60,
            connection_retries=5,
        )
        await cliente.start(bot_token=token_bot)
        _CLIENTE_MTPROTO = cliente
        logger.info("⚡ Motor MTProto 2GB Turbo conectado com sucesso (cryptg ativo)!")
        return _CLIENTE_MTPROTO


async def _upload_turbo_paralelo(cliente, arquivo: Path, progresso_cb=None, conexoes_paralelas: int = 8):
    """
    Envia arquivos grandes (> 10 MB até 2 GB) usando 8 blocos de 512 KB em paralelo (pipelining MTProto),
    multiplicando a velocidade de upload em até 6x-8x comparado ao envio sequencial tradicional!
    """
    tamanho_total = arquivo.stat().st_size
    if tamanho_total <= 10 * 1024 * 1024:
        return await cliente.upload_file(str(arquivo), part_size_kb=512, progress_callback=progresso_cb)

    from telethon.tl.functions.upload import SaveBigFilePartRequest
    from telethon.tl.types import InputFileBig

    part_size = 512 * 1024  # 512 KB (máximo permitido pelo protocolo MTProto)
    total_parts = math.ceil(tamanho_total / part_size)
    file_id = secrets.randbits(63) or 1
    semaforo = asyncio.Semaphore(conexoes_paralelas)
    bytes_concluidos = 0

    def _ler_bloco(indice_parte: int) -> bytes:
        with open(arquivo, "rb") as f:
            f.seek(indice_parte * part_size)
            return f.read(part_size)

    async def _enviar_parte(indice_parte: int) -> None:
        nonlocal bytes_concluidos
        async with semaforo:
            dados = await asyncio.to_thread(_ler_bloco, indice_parte)
            await cliente(
                SaveBigFilePartRequest(
                    file_id=file_id,
                    file_part=indice_parte,
                    file_total_parts=total_parts,
                    bytes=dados,
                )
            )
            bytes_concluidos += len(dados)
            if progresso_cb:
                await progresso_cb(bytes_concluidos, tamanho_total)

    # Executa em janelas de 32 partes (16 MB por janela) para manter uso de RAM mínimo e velocidade máxima
    janela = 32
    for base in range(0, total_parts, janela):
        fim = min(base + janela, total_parts)
        await asyncio.gather(*(_enviar_parte(i) for i in range(base, fim)))

    return InputFileBig(id=file_id, parts=total_parts, name=arquivo.name)


def _extrair_metadados_video_ffmpeg(arquivo: Path, ffmpeg_path: str | None) -> tuple[int, int, int, bytes | None]:
    duracao, largura, altura = 0, 1280, 720
    thumb_bytes = None
    if not ffmpeg_path or not arquivo.exists():
        return duracao, largura, altura, thumb_bytes

    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-i", str(arquivo)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
        if m_dur:
            duracao = int(
                int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
            )
        m_res = re.search(r"Stream #.*Video:.*?,\s*(\d{2,5})x(\d{2,5})", proc.stderr)
        if m_res:
            largura, altura = int(m_res.group(1)), int(m_res.group(2))

        thumb_path = arquivo.parent / f"{arquivo.stem}_thumb.jpg"
        t_frame = "1.0" if duracao >= 2 else "0.0"
        subprocess.run(
            [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                t_frame,
                "-i",
                str(arquivo),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(320,iw)':-1",
                "-q:v",
                "5",
                str(thumb_path),
            ],
            check=False,
            creationflags=flags,
        )
        if thumb_path.exists() and thumb_path.stat().st_size > 0:
            thumb_bytes = thumb_path.read_bytes()
        thumb_path.unlink(missing_ok=True)
    except Exception:
        pass

    return duracao, largura, altura, thumb_bytes


async def enviar_video_inteligente(
    bot: Bot,
    token_bot: str,
    chat_id: int,
    reply_id: int | None,
    status_id: int | None,
    arquivo: Path,
    legenda: str,
    ffmpeg_path: str | None = None,
) -> None:
    tamanho = arquivo.stat().st_size
    cliente = await obter_cliente_mtproto(token_bot) if modo_2gb_ativo() else None

    if cliente and tamanho > 5 * 1024 * 1024:
        from telethon.tl.types import DocumentAttributeVideo

        duracao, largura, altura, thumb_bytes = await asyncio.to_thread(
            _extrair_metadados_video_ffmpeg, arquivo, ffmpeg_path
        )
        t_inicio = time.monotonic()
        ultimo_update = 0.0

        async def _progresso(enviado: int, total: int) -> None:
            nonlocal ultimo_update
            agora = time.monotonic()
            if not status_id or (agora - ultimo_update) < 3.0:
                return
            ultimo_update = agora
            pct = int((enviado / max(total, 1)) * 100)
            vel = (enviado / (1024 * 1024)) / max(agora - t_inicio, 0.1)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_id,
                    text=(
                        f"🚀 Enviando vídeo (Turbo 2GB): {pct}%\n"
                        f"📦 {enviado / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB  •  ⚡ {vel:.1f} MB/s"
                    ),
                )
            except Exception:
                pass

        input_file = await _upload_turbo_paralelo(cliente, arquivo, progresso_cb=_progresso)
        input_thumb = await cliente.upload_file(thumb_bytes, file_name="thumb.jpg") if thumb_bytes else None

        try:
            await cliente.send_file(
                entity=chat_id,
                file=input_file,
                thumb=input_thumb,
                caption=legenda[:1024],
                reply_to=reply_id,
                supports_streaming=True,
                attributes=[
                    DocumentAttributeVideo(
                        duration=duracao,
                        w=largura,
                        h=altura,
                        supports_streaming=True,
                    )
                ],
            )
            return
        except ValueError:
            if tamanho > BYTES_LIMITE_PADRAO:
                raise
            logger.info("Cache de sessão MTProto novo; usando fallback HTTP nesta 1ª mensagem.")

    parametros_resposta = (
        ReplyParameters(message_id=reply_id, allow_sending_without_reply=True) if reply_id else None
    )
    with open(arquivo, "rb") as midia:
        await bot.send_video(
            chat_id=chat_id,
            video=midia,
            caption=legenda[:1024],
            supports_streaming=True,
            reply_parameters=parametros_resposta,
            read_timeout=300,
            write_timeout=300,
        )


async def enviar_audio_inteligente(
    bot: Bot,
    token_bot: str,
    chat_id: int,
    reply_id: int | None,
    arquivo: Path,
    titulo: str,
    artista: str | None,
    capa_bytes: bytes | None,
    legenda: str,
    duracao: int = 0,
) -> None:
    tamanho = arquivo.stat().st_size
    cliente = await obter_cliente_mtproto(token_bot) if modo_2gb_ativo() else None

    # Se o MTProto 2GB estiver ativo, usa também para áudios (muito mais rápido que HTTP Bot API!)
    if cliente:
        from telethon.tl.types import DocumentAttributeAudio

        try:
            input_file = await _upload_turbo_paralelo(cliente, arquivo, conexoes_paralelas=4)
            input_thumb = await cliente.upload_file(capa_bytes, file_name="cover.jpg") if capa_bytes else None
            await cliente.send_file(
                entity=chat_id,
                file=input_file,
                thumb=input_thumb,
                caption=legenda[:1024],
                reply_to=reply_id,
                attributes=[
                    DocumentAttributeAudio(
                        duration=int(duracao or 0),
                        title=titulo[:100],
                        performer=(artista or "")[:64],
                    )
                ],
            )
            return
        except ValueError:
            if tamanho > BYTES_LIMITE_PADRAO:
                raise

    parametros_resposta = (
        ReplyParameters(message_id=reply_id, allow_sending_without_reply=True) if reply_id else None
    )
    with open(arquivo, "rb") as f_audio:
        await bot.send_audio(
            chat_id=chat_id,
            audio=f_audio,
            title=titulo[:100],
            performer=artista[:64] if artista else None,
            thumbnail=capa_bytes,
            caption=legenda[:1024],
            reply_parameters=parametros_resposta,
            read_timeout=300,
            write_timeout=300,
        )


async def enviar_documento_inteligente(
    bot: Bot,
    token_bot: str,
    chat_id: int,
    reply_id: int | None,
    status_id: int | None,
    arquivo: Path,
    legenda: str,
) -> None:
    cliente = await obter_cliente_mtproto(token_bot) if modo_2gb_ativo() else None

    if cliente:
        t_inicio = time.monotonic()
        ultimo_update = 0.0

        async def _progresso(enviado: int, total: int) -> None:
            nonlocal ultimo_update
            agora = time.monotonic()
            if not status_id or (agora - ultimo_update) < 3.0:
                return
            ultimo_update = agora
            pct = int((enviado / max(total, 1)) * 100)
            vel = (enviado / (1024 * 1024)) / max(agora - t_inicio, 0.1)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_id,
                    text=(
                        f"🚀 Enviando .ZIP (Turbo 2GB): {pct}%\n"
                        f"📦 {enviado / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB  •  ⚡ {vel:.1f} MB/s"
                    ),
                )
            except Exception:
                pass

        try:
            input_file = await _upload_turbo_paralelo(cliente, arquivo, progresso_cb=_progresso)
            await cliente.send_file(
                entity=chat_id,
                file=input_file,
                caption=legenda[:1024],
                parse_mode="md",
                reply_to=reply_id,
                force_document=True,
            )
            return
        except ValueError:
            if tamanho > BYTES_LIMITE_PADRAO:
                raise

    parametros_resposta = (
        ReplyParameters(message_id=reply_id, allow_sending_without_reply=True) if reply_id else None
    )
    with open(arquivo, "rb") as f_doc:
        await bot.send_document(
            chat_id=chat_id,
            document=f_doc,
            caption=legenda[:1024],
            parse_mode="Markdown",
            reply_parameters=parametros_resposta,
            read_timeout=300,
            write_timeout=300,
        )
