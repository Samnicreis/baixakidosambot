import asyncio
import ctypes
import hashlib
import hmac
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Diretório base do projeto
BASE_DIR = Path(__file__).resolve().parent
TEMP_DIR = BASE_DIR / "temp"
CACHE_DIR = BASE_DIR / "cache"
LOGS_DIR = BASE_DIR / "logs"
DOWNLOADS_DIR = BASE_DIR / "downloads"

# Garante pastas temporárias e cache isolados
TEMP_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = str(TEMP_DIR)
os.environ["TMP"] = str(TEMP_DIR)
tempfile.tempdir = str(TEMP_DIR)

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters, Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import yt_dlp

from playlists import (
    _converter_para_mp3_com_tags,
    extrair_dados_spotify_sync,
    extrair_playlist_youtube_sync,
    identificar_tipo_link,
    processar_colecao_audio,
)
from uploader_2gb import (
    enviar_audio_inteligente,
    enviar_video_inteligente,
    limite_upload_bytes,
    modo_2gb_ativo,
)

# Carrega variáveis do arquivo .env (se existir localmente; na nuvem vêm do painel)
load_dotenv(BASE_DIR / ".env")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SALVAR_COPIA_LOCAL = os.getenv("SALVAR_COPIA_LOCAL", "false").strip().lower() in ("true", "1", "sim", "yes")
if SALVAR_COPIA_LOCAL:
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

# Segredo criptográfico compartilhado automaticamente entre a Nuvem e o PC Auxiliar
WORKER_SECRET = hmac.new((TOKEN or "").encode(), b"baixaki-hybrid-v1", hashlib.sha256).hexdigest()

# Detecta automaticamente variáveis de ambiente de provedores Cloud (Render, Koyeb, Railway, etc.)
PORTA_CLOUD = os.getenv("PORT")
KOYEB_DOMAIN = os.getenv("KOYEB_PUBLIC_DOMAIN")
RAILWAY_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN")
WEBHOOK_URL = (
    os.getenv("WEBHOOK_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or (f"https://{KOYEB_DOMAIN}" if KOYEB_DOMAIN else None)
    or (f"https://{RAILWAY_DOMAIN}" if RAILWAY_DOMAIN else None)
)

# Suporte opcional a cookies
COOKIES_TXT_CONTEUDO = os.getenv("COOKIES_TXT", "").strip()
ARQUIVO_COOKIES = BASE_DIR / "cookies.txt"
if COOKIES_TXT_CONTEUDO:
    ARQUIVO_COOKIES.write_text(COOKIES_TXT_CONTEUDO, encoding="utf-8")

# Configuração de logs rotativos (máx ~4 MB no total)
handlers_log: list[logging.Handler] = [
    RotatingFileHandler(
        LOGS_DIR / "bot.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=1,
        encoding="utf-8",
    )
]
if sys.stderr is not None:
    handlers_log.append(logging.StreamHandler())

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=handlers_log,
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

# Limites de tamanho
MAX_TELEGRAM_BYTES = int(49.0 * 1024 * 1024)  # 49 MB por envio ao Telegram
MAX_DOWNLOAD_TOTAL_BYTES = 450 * 1024 * 1024  # 450 MB na nuvem; no PC auxiliar esse limite é maior

# Expressão regular para encontrar links em qualquer texto enviado
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")

# Cache leve em memória dos links recém-consultados
CACHE_LINKS: dict[str, dict] = {}
MAX_ITENS_CACHE = 500

# Estado da Central Híbrida (Nuvem <-> PC Residencial)
FILA_TAREFAS_PC: asyncio.Queue | None = None
FUTUROS_ANALISE: dict[str, asyncio.Future] = {}
ULTIMO_SINAL_PC: float = 0.0
WORKERS_CONECTADOS: int = 0

FAIXAS_QUALIDADE = [
    (2160, "🔥 4K (2160p)"),
    (1440, "🔥 2K (1440p)"),
    (1080, "🌟 1080p Full HD"),
    (720, "📺 720p HD"),
    (480, "📱 480p Médio"),
    (360, "⚡ 360p Leve"),
]

FAIXAS_PADRAO_FALLBACK = [
    ("max", "🌟 Qualidade Máxima"),
    ("2160", "🔥 4K (2160p)"),
    ("1080", "🌟 1080p Full HD"),
    ("720", "📺 720p HD"),
    ("480", "📱 480p Médio"),
    ("360", "⚡ 360p Leve"),
]

NOMES_ESCOLHA = {
    "max": "Máxima Qualidade",
    "2160": "4K (2160p)",
    "1440": "2K (1440p)",
    "1080": "1080p Full HD",
    "720": "720p HD",
    "480": "480p",
    "360": "360p",
    "mp3": "Áudio MP3 (320 kbps)",
    "pl_mp3": "Playlist Completa em MP3",
    "pl_zip": "Playlist Completa em .ZIP",
    "sp_track": "Música Spotify em MP3 (320 kbps)",
}

_MUTEX_HANDLE = None


def pc_esta_online() -> bool:
    """Indica se o PC auxiliar residencial está conectado à central da nuvem neste instante."""
    return WORKERS_CONECTADOS > 0 or (
        ULTIMO_SINAL_PC > 0 and (time.monotonic() - ULTIMO_SINAL_PC) < 40.0
    )


def eh_youtube(url: str) -> bool:
    u = url.lower()
    return any(d in u for d in ("youtube.com", "youtu.be", "youtube-nocookie.com", "music.youtube.com"))


def garantir_instancia_unica(nome_mutex: str = "Local\\TelegramVideoBot_Baixaki_Mutex") -> bool:
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    kernel32 = ctypes.windll.kernel32
    _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, nome_mutex)
    if kernel32.GetLastError() == 183:
        return False
    return True


def limpar_temp_antigo() -> None:
    for padrao in ("tg_dl_*", "tg_pl_*"):
        for item in TEMP_DIR.glob(padrao):
            shutil.rmtree(item, ignore_errors=True)


def localizar_ffmpeg() -> str | None:
    ffmpeg_venv = BASE_DIR / ".venv" / "Scripts" / "ffmpeg.exe"
    if ffmpeg_venv.exists():
        return str(ffmpeg_venv)

    ffmpeg_sistema = shutil.which("ffmpeg")
    if ffmpeg_sistema:
        return ffmpeg_sistema

    try:
        import imageio_ffmpeg

        origem = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if ffmpeg_venv.parent.exists():
            shutil.copy2(origem, ffmpeg_venv)
            return str(ffmpeg_venv)
        return str(origem)
    except Exception:
        return None


FFMPEG_PATH = localizar_ffmpeg()


def salvar_link_cache(dados: dict) -> str:
    if len(CACHE_LINKS) >= MAX_ITENS_CACHE:
        chave_antiga = next(iter(CACHE_LINKS))
        CACHE_LINKS.pop(chave_antiga, None)
    id_curto = secrets.token_hex(4)
    CACHE_LINKS[id_curto] = dados
    return id_curto


def formatar_duracao(segundos: float | int | None) -> str:
    if not segundos:
        return ""
    total = int(segundos)
    horas, resto = divmod(total, 3600)
    minutos, segs = divmod(resto, 60)
    if horas > 0:
        return f"{horas:02d}:{minutos:02d}:{segs:02d}"
    return f"{minutos:02d}:{segs:02d}"


def limpar_nome_arquivo(nome: str) -> str:
    limpo = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nome).strip(" .")
    return limpo[:120] or "midia"


def _preparar_cookies_gravavel(pasta_destino: str | Path) -> str | None:
    candidatos = [
        Path("/etc/secrets/cookies.txt"),
        ARQUIVO_COOKIES,
    ]
    for origem in candidatos:
        try:
            if origem.exists() and origem.stat().st_size > 0:
                destino = Path(pasta_destino) / "cookies_runtime.txt"
                shutil.copy2(origem, destino)
                return str(destino)
        except Exception:
            continue
    return None


def _opcoes_comuns_ydl(pasta_cookies: str | Path = TEMP_DIR, usar_cookies: bool = True) -> dict:
    deno_venv = BASE_DIR / ".venv" / "Scripts" / "deno.exe"
    if deno_venv.exists():
        runtimes_js: dict[str, dict] = {"deno": {"path": str(deno_venv)}}
    else:
        runtimes_js = {"deno": {}}
    if shutil.which("node") or shutil.which("nodejs"):
        runtimes_js["node"] = {}

    opcoes: dict = {
        "cachedir": str(CACHE_DIR),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "js_runtimes": runtimes_js,
        "remote_components": ["ejs:github"],
        "concurrent_fragment_downloads": 8,
    }
    if FFMPEG_PATH:
        opcoes["ffmpeg_location"] = FFMPEG_PATH

    if usar_cookies:
        caminho_cookies = _preparar_cookies_gravavel(pasta_cookies)
        if caminho_cookies:
            opcoes["cookiefile"] = caminho_cookies
    return opcoes


def _analisar_link_sync(url: str, usar_cookies: bool = True) -> dict:
    opcoes = {**_opcoes_comuns_ydl(usar_cookies=usar_cookies), "format": "bestvideo*+bestaudio/best"}
    with yt_dlp.YoutubeDL(opcoes) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((item for item in info["entries"] if item), info)

    titulo = info.get("title") or "Vídeo"
    autor = info.get("uploader") or info.get("channel") or ""
    duracao = info.get("duration")

    resolucoes_encontradas: set[int] = set()
    for f in info.get("formats") or []:
        if f.get("vcodec") == "none":
            continue
        largura = f.get("width")
        altura = f.get("height")
        if largura and altura:
            menor_lado = min(int(largura), int(altura))
        elif altura:
            menor_lado = int(altura)
        else:
            continue
        if menor_lado >= 144:
            resolucoes_encontradas.add(menor_lado)

    faixas_disponiveis: list[tuple[str, str]] = []
    if resolucoes_encontradas:
        maior_res = max(resolucoes_encontradas)
        for alvo, rotulo in FAIXAS_QUALIDADE:
            tem_proxima = any(abs(r - alvo) <= 140 for r in resolucoes_encontradas)
            if tem_proxima or (alvo in (1080, 720, 480, 360) and maior_res >= alvo):
                if alvo <= maior_res + 80:
                    faixas_disponiveis.append((str(alvo), rotulo))

    if len(faixas_disponiveis) <= 1:
        faixas_disponiveis = [
            ("max", "🌟 Qualidade Máxima (Original)"),
            ("720", "📺 720p HD"),
            ("480", "📱 480p Leve"),
        ]

    return {
        "url": url,
        "titulo": titulo,
        "autor": autor,
        "duracao": duracao,
        "faixas": faixas_disponiveis,
    }


def _obter_duracao_ffmpeg(arquivo: Path) -> float | None:
    if not FFMPEG_PATH:
        return None
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [FFMPEG_PATH, "-hide_banner", "-i", str(arquivo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not match:
        return None
    h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return h * 3600 + m * 60 + s


def _dividir_arquivo_sem_perda(arquivo: Path, duracao_total: float | None) -> list[Path]:
    tamanho = arquivo.stat().st_size
    max_bytes = limite_upload_bytes()
    if tamanho <= max_bytes:
        return [arquivo]

    limite_mb = int(max_bytes / (1024 * 1024))
    if not FFMPEG_PATH:
        raise ValueError(
            f"O arquivo tem {tamanho / (1024 * 1024):.1f} MB (acima do limite de {limite_mb} MB)."
        )

    duracao = duracao_total or _obter_duracao_ffmpeg(arquivo)
    if not duracao or duracao <= 1:
        raise ValueError(
            f"O arquivo ficou com {tamanho / (1024 * 1024):.1f} MB (acima de {limite_mb} MB). Tente uma resolução menor!"
        )

    alvo_bytes = int(max_bytes * 0.80)
    num_partes = max(2, math.ceil(tamanho / alvo_bytes))
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    for _tentativa in range(3):
        duracao_fatia = duracao / num_partes
        partes_geradas: list[Path] = []
        estourou = False

        for i in range(num_partes):
            inicio = i * duracao_fatia
            saida = arquivo.parent / f"parte_{i + 1:02d}{arquivo.suffix}"
            saida.unlink(missing_ok=True)

            cmd = [
                FFMPEG_PATH,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{inicio:.2f}",
                "-i",
                str(arquivo),
                "-t",
                f"{duracao_fatia + 0.5:.2f}",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-avoid_negative_ts",
                "make_zero",
                str(saida),
            ]
            subprocess.run(cmd, check=True, creationflags=flags)

            if saida.exists() and saida.stat().st_size > 0:
                if saida.stat().st_size > max_bytes:
                    estourou = True
                    break
                partes_geradas.append(saida)

        if not estourou and partes_geradas:
            arquivo.unlink(missing_ok=True)
            return partes_geradas

        for p in partes_geradas:
            p.unlink(missing_ok=True)
        num_partes += 2

    raise ValueError(
        f"O vídeo ficou muito pesado ({tamanho / (1024 * 1024):.1f} MB). Escolha uma qualidade menor como 720p ou 480p."
    )


def _baixar_midia_sync(
    url: str,
    pasta_destino: str,
    escolha: str,
    limite_bytes: int = MAX_DOWNLOAD_TOTAL_BYTES,
    usar_cookies: bool = True,
) -> tuple[list[Path], str, str, float | None]:
    opcoes = {
        **_opcoes_comuns_ydl(pasta_destino, usar_cookies=usar_cookies),
        "outtmpl": os.path.join(pasta_destino, "midia.%(ext)s"),
        "paths": {"temp": pasta_destino, "home": pasta_destino},
        "max_filesize": limite_bytes,
    }

    if escolha == "mp3":
        opcoes["format"] = "bestaudio/best"
    else:
        opcoes["format"] = "bestvideo*+bestaudio/best"
        opcoes["merge_output_format"] = "mp4"
        opcoes["postprocessor_args"] = {"merger": ["-movflags", "+faststart"]}

        if escolha == "max":
            opcoes["format_sort"] = ["res", "vcodec:h264", "acodec:m4a"]
        else:
            opcoes["format_sort"] = [f"res:{escolha}", "vcodec:h264", "acodec:m4a"]

    with yt_dlp.YoutubeDL(opcoes) as ydl:
        info = ydl.extract_info(url, download=True)

    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((item for item in info["entries"] if item), info)

    titulo = info.get("title") or "Mídia baixada"
    autor = info.get("uploader") or info.get("channel") or ""
    duracao = info.get("duration")

    arquivos = [p for p in Path(pasta_destino).iterdir() if p.is_file() and p.name != "cookies_runtime.txt"]
    if not arquivos:
        raise RuntimeError("Nenhum arquivo foi gerado pelo download.")

    bruto = max(arquivos, key=lambda p: p.stat().st_size)

    if escolha == "mp3":
        saida_mp3 = Path(pasta_destino) / f"{limpar_nome_arquivo(titulo)}.mp3"
        arquivo_principal = _converter_para_mp3_com_tags(
            arquivo_entrada=bruto,
            arquivo_mp3_saida=saida_mp3,
            titulo=titulo,
            artista=autor,
            numero_faixa=None,
            capa_bytes=None,
            ffmpeg_path=FFMPEG_PATH,
            qualidade_kbps="320",
        )
    else:
        arquivos_video = [p for p in arquivos if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
        arquivo_principal = max(arquivos_video or arquivos, key=lambda p: p.stat().st_size)

    if SALVAR_COPIA_LOCAL:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        sufixo_q = f"_{escolha}p" if escolha.isdigit() else f"_{escolha}"
        destino_local = DOWNLOADS_DIR / f"{limpar_nome_arquivo(titulo)}{sufixo_q}{arquivo_principal.suffix}"
        shutil.copy2(arquivo_principal, destino_local)

    partes = _dividir_arquivo_sem_perda(arquivo_principal, duracao)
    return partes, titulo, autor, duracao


def montar_teclado_qualidades(
    id_curto: str,
    faixas: list[tuple[str, str]],
    tem_playlist_extra: bool = False,
) -> InlineKeyboardMarkup:
    linhas: list[list[InlineKeyboardButton]] = []
    linha_atual: list[InlineKeyboardButton] = []

    for codigo, rotulo in faixas:
        linha_atual.append(
            InlineKeyboardButton(text=rotulo, callback_data=f"dl|{codigo}|{id_curto}")
        )
        if len(linha_atual) == 2:
            linhas.append(linha_atual)
            linha_atual = []

    if linha_atual:
        linhas.append(linha_atual)

    linhas.append(
        [
            InlineKeyboardButton(
                text="🎵 Extrair Áudio MP3 (320 kbps)",
                callback_data=f"dl|mp3|{id_curto}",
            )
        ]
    )

    if tem_playlist_extra:
        linhas.append(
            [
                InlineKeyboardButton(
                    text="🎶 Playlist toda: MP3 no chat",
                    callback_data=f"dl|pl_mp3|{id_curto}",
                ),
                InlineKeyboardButton(
                    text="📦 Playlist toda: .ZIP",
                    callback_data=f"dl|pl_zip|{id_curto}",
                ),
            ]
        )

    linhas.append(
        [
            InlineKeyboardButton(
                text="❌ Cancelar",
                callback_data=f"dl|cancelar|{id_curto}",
            )
        ]
    )
    return InlineKeyboardMarkup(linhas)


def montar_teclado_playlist(id_curto: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="🎵 Baixar todas em MP3 no chat (separadas)",
                    callback_data=f"dl|pl_mp3|{id_curto}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📦 Baixar todas juntas em .ZIP",
                    callback_data=f"dl|pl_zip|{id_curto}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=f"dl|cancelar|{id_curto}",
                )
            ],
        ]
    )


def montar_teclado_faixa_spotify(id_curto: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="🎵 Baixar Música em MP3 (320 kbps + Capa)",
                    callback_data=f"dl|sp_track|{id_curto}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=f"dl|cancelar|{id_curto}",
                )
            ],
        ]
    )


async def delegar_analise_ao_pc(url: str, acao: str = "analisar") -> dict | None:
    """Pede ao PC auxiliar residencial (se online) para consultar metadados de vídeo ou playlist."""
    if FILA_TAREFAS_PC is None or not pc_esta_online():
        return None

    job_id = secrets.token_hex(6)
    loop = asyncio.get_running_loop()
    futuro = loop.create_future()
    FUTUROS_ANALISE[job_id] = futuro

    try:
        FILA_TAREFAS_PC.put_nowait({"id": job_id, "acao": acao, "url": url})
        resultado = await asyncio.wait_for(futuro, timeout=20.0)
        if resultado and resultado.get("ok") and resultado.get("dados"):
            return resultado["dados"]
    except Exception as e:
        logger.warning("Análise (%s) via PC auxiliar não respondeu a tempo (%s).", acao, e)
    finally:
        FUTUROS_ANALISE.pop(job_id, None)
    return None


def enfileirar_job_no_pc(job_payload: dict) -> bool:
    if FILA_TAREFAS_PC is None:
        return False
    try:
        FILA_TAREFAS_PC.put_nowait({"id": secrets.token_hex(6), **job_payload})
        return True
    except asyncio.QueueFull:
        return False


async def comando_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    modo_txt = ""
    if PORTA_CLOUD:
        modo_txt = (
            "\n🏠 *Turbo Residencial (PC):* Online ✅"
            if pc_esta_online()
            else "\n☁️ *Modo Nuvem 24h:* Online ✅ *(PC auxiliar desligado)*"
        )
    limite_txt = "\n🚀 *Limite por arquivo:* 2 GB (Turbo MTProto Ativo ✅)" if modo_2gb_ativo() else ""

    texto = (
        "👋 *Olá! Bem-vindo ao Baixaki do Sam!*\n\n"
        "📌 *O que eu baixo para você:*\n"
        "🎬 *Vídeos (YouTube, TikTok, Instagram, X, Reddit, etc.):*\n"
        "• Cole o link e escolha até *4K / 2K / 1080p Full HD* ou *🎵 MP3*!\n\n"
        "🎶 *Playlists e Álbuns (YouTube e Spotify):*\n"
        "• Cole o link da playlist do *Spotify* ou *YouTube* e escolha:\n"
        "  — *🎵 Todas em MP3 separadas no chat*\n"
        "  — *📦 Todas juntas em um arquivo .ZIP*"
        f"{modo_txt}{limite_txt}"
    )
    await update.message.reply_text(texto, parse_mode="Markdown")


async def comando_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    texto = " ".join(context.args) if context.args else ""
    match = URL_REGEX.search(texto)
    if not match:
        await update.message.reply_text(
            "Envie o comando junto com o link!\nExemplo:\n`/mp3 https://youtu.be/...`",
            parse_mode="Markdown",
        )
        return

    msg_status = await update.message.reply_text("🎵 Extraindo áudio MP3 (320 kbps)...")
    await executar_download_e_enviar(
        chat=update.effective_chat,
        msg_referencia=update.message,
        msg_status=msg_status,
        url=match.group(0),
        escolha="mp3",
    )


async def receber_mensagem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    match = URL_REGEX.search(update.message.text)
    if not match:
        await update.message.reply_text(
            "🔗 Me envie o link de um vídeo ou de uma playlist (YouTube / Spotify)!",
            parse_mode="Markdown",
        )
        return

    url = match.group(0)
    tipo_link, playlist_url_extra = identificar_tipo_link(url)

    msg_analise = await update.message.reply_text(
        "🔍 Analisando link...",
        reply_parameters=ReplyParameters(
            message_id=update.message.message_id,
            allow_sending_without_reply=True,
        ),
    )

    # 1) Links do Spotify (Playlist, Álbum ou Música única)
    if tipo_link == "spotify":
        try:
            dados_sp = await asyncio.to_thread(extrair_dados_spotify_sync, url)
            dados_sp["url"] = url
            id_curto = salvar_link_cache(dados_sp)

            if dados_sp.get("eh_colecao"):
                total_f = dados_sp.get("total_faixas") or len(dados_sp.get("faixas_audio") or [])
                autor_txt = f"\n👤 {dados_sp['autor']}" if dados_sp.get("autor") else ""
                texto_pl = (
                    f"🎶 Playlist/Álbum Spotify: {dados_sp['titulo'][:180]}"
                    f"{autor_txt}  •  🎵 {total_f} músicas\n\n"
                    "👇 Como você quer receber todas as músicas em MP3?"
                )
                await msg_analise.edit_text(texto_pl, reply_markup=montar_teclado_playlist(id_curto))
            else:
                dur_str = formatar_duracao(dados_sp.get("duracao"))
                det = f"\n⏱️ {dur_str}" if dur_str else ""
                texto_tr = (
                    f"🎵 Música Spotify: {dados_sp['titulo'][:180]}"
                    f"{det}\n\n"
                    "👇 Clique para converter e baixar em MP3 com capa oficial:"
                )
                await msg_analise.edit_text(texto_tr, reply_markup=montar_teclado_faixa_spotify(id_curto))
            return
        except Exception as erro_sp:
            logger.exception("Erro ao ler link do Spotify %s", url)
            await msg_analise.edit_text(f"❌ Não consegui ler esse link do Spotify ({erro_sp}). Verifique se a playlist é pública!")
            return

    # 2) Playlist direta do YouTube / YouTube Music
    if tipo_link == "yt_playlist":
        pl_url = playlist_url_extra or url
        dados_pl = None
        if PORTA_CLOUD and pc_esta_online():
            dados_pl = await delegar_analise_ao_pc(pl_url, acao="analisar_playlist")

        if not dados_pl:
            try:
                dados_pl = await asyncio.to_thread(
                    extrair_playlist_youtube_sync, pl_url, _opcoes_comuns_ydl()
                )
            except Exception as e:
                logger.warning("Pré-leitura da playlist YouTube indisponível na nuvem (%s).", e)
                dados_pl = {
                    "origem": "YouTube",
                    "eh_colecao": True,
                    "titulo": "Playlist do YouTube",
                    "autor": "",
                    "faixas_audio": [],
                }

        dados_pl["url"] = pl_url
        dados_pl["playlist_url"] = pl_url
        id_curto = salvar_link_cache(dados_pl)

        qtd = dados_pl.get("total_faixas") or len(dados_pl.get("faixas_audio") or [])
        qtd_str = f"  •  🎵 {qtd} músicas" if qtd else ""
        autor_txt = f"\n👤 {dados_pl['autor']}" if dados_pl.get("autor") else ""
        texto_pl = (
            f"🎶 Playlist YouTube: {dados_pl['titulo'][:180]}"
            f"{autor_txt}{qtd_str}\n\n"
            "👇 Como você quer baixar todas as músicas em MP3?"
        )
        await msg_analise.edit_text(texto_pl, reply_markup=montar_teclado_playlist(id_curto))
        return

    # 3) Vídeo comum (ou vídeo do YouTube que também possui &list=PL...)
    dados = None
    if PORTA_CLOUD and eh_youtube(url) and pc_esta_online():
        dados = await delegar_analise_ao_pc(url, acao="analisar")

    if not dados:
        try:
            dados = await asyncio.to_thread(_analisar_link_sync, url)
        except Exception:
            if PORTA_CLOUD and pc_esta_online():
                dados = await delegar_analise_ao_pc(url, acao="analisar")

    if not dados:
        dados = {
            "url": url,
            "titulo": "Vídeo detectado",
            "autor": "",
            "duracao": None,
            "faixas": FAIXAS_PADRAO_FALLBACK,
        }

    if playlist_url_extra:
        dados["playlist_url"] = playlist_url_extra

    faixas_norm = [(str(item[0]), str(item[1])) for item in dados.get("faixas", FAIXAS_PADRAO_FALLBACK)]
    dados["faixas"] = faixas_norm

    id_curto = salvar_link_cache(dados)
    teclado = montar_teclado_qualidades(
        id_curto,
        faixas_norm,
        tem_playlist_extra=bool(playlist_url_extra),
    )

    detalhes = []
    if dados.get("autor"):
        detalhes.append(f"👤 {dados['autor']}")
    dur_str = formatar_duracao(dados.get("duracao"))
    if dur_str:
        detalhes.append(f"⏱️ {dur_str}")
    linha_detalhes = f"\n{'  •  '.join(detalhes)}" if detalhes else ""

    texto_menu = (
        f"🎬 {dados['titulo'][:200]}"
        f"{linha_detalhes}\n\n"
        "👇 Escolha a qualidade do vídeo ou extraia o MP3:"
    )

    await msg_analise.edit_text(texto_menu, reply_markup=teclado)


async def ao_clicar_botao(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer()
    partes_cb = query.data.split("|")
    if len(partes_cb) != 3:
        return

    _, escolha, id_curto = partes_cb

    if escolha == "cancelar":
        CACHE_LINKS.pop(id_curto, None)
        await query.message.delete()
        return

    dados = CACHE_LINKS.get(id_curto)
    url = dados.get("url") if dados else None

    if not url and query.message and query.message.reply_to_message and query.message.reply_to_message.text:
        match = URL_REGEX.search(query.message.reply_to_message.text)
        if match:
            url = match.group(0)

    if not url:
        await query.edit_message_text("⚠️ Este menu expirou. Envie o link novamente!")
        return

    msg_referencia = query.message.reply_to_message or query.message

    # Fluxo de Playlists (MP3 separadas ou .ZIP) e Músicas do Spotify
    if escolha in ("pl_mp3", "pl_zip", "sp_track"):
        url_alvo = (dados or {}).get("playlist_url") or url
        if escolha == "pl_mp3":
            await query.edit_message_text("🎶 Preparando download de todas as músicas em MP3 no chat...")
        elif escolha == "pl_zip":
            await query.edit_message_text("📦 Preparando download e compactação da playlist em .ZIP...")
        else:
            await query.edit_message_text("🎵 Convertendo música do Spotify para MP3 (320 kbps)...")

        await executar_colecao_hibrida(
            bot=context.bot,
            chat=query.message.chat,
            msg_referencia=msg_referencia,
            msg_status=query.message,
            modo=escolha,
            url_alvo=url_alvo,
            dados_colecao=dados if dados and dados.get("faixas_audio") else None,
        )
        return

    # Fluxo de Vídeo único / MP3 único
    nome_q = NOMES_ESCOLHA.get(escolha, f"{escolha}p")
    titulo_previo = f"\n🎬 {dados['titulo'][:120]}" if dados and dados.get("titulo") else ""
    icone = "🎵 Extraindo" if escolha == "mp3" else "⬇️ Baixando em"

    await query.edit_message_text(f"{icone} {nome_q}...{titulo_previo}")

    await executar_download_e_enviar(
        chat=query.message.chat,
        msg_referencia=msg_referencia,
        msg_status=query.message,
        url=url,
        escolha=escolha,
    )


async def executar_colecao_hibrida(
    bot,
    chat,
    msg_referencia,
    msg_status,
    modo: str,
    url_alvo: str,
    dados_colecao: dict | None,
) -> None:
    """Roteia o download de playlists/Spotify para o PC residencial (quando online) ou enfileira."""
    nome_modo = NOMES_ESCOLHA.get(modo, modo)

    if PORTA_CLOUD:
        if pc_esta_online():
            if enfileirar_job_no_pc(
                {
                    "acao": "baixar_colecao",
                    "modo": modo,
                    "url": url_alvo,
                    "dados_colecao": dados_colecao,
                    "chat_id": chat.id,
                    "reply_to_message_id": msg_referencia.message_id,
                    "status_message_id": msg_status.message_id,
                }
            ):
                return

        # Se o PC estiver desligado, tenta na nuvem; se o YouTube bloquear o IP da nuvem, guarda na fila!
        try:
            await processar_colecao_audio(
                bot=bot,
                token_bot=TOKEN,
                chat_id=chat.id,
                reply_id=msg_referencia.message_id,
                status_id=msg_status.message_id,
                modo=modo,
                url_original=url_alvo,
                dados_colecao=dados_colecao,
                temp_dir=TEMP_DIR,
                opcoes_base=_opcoes_comuns_ydl(),
                ffmpeg_path=FFMPEG_PATH,
                workers_download=3,
            )
            return
        except Exception as erro_nuvem:
            logger.warning("Playlist falhou na nuvem (%s); enfileirando para o PC auxiliar.", erro_nuvem)
            if enfileirar_job_no_pc(
                {
                    "acao": "baixar_colecao",
                    "modo": modo,
                    "url": url_alvo,
                    "dados_colecao": dados_colecao,
                    "chat_id": chat.id,
                    "reply_to_message_id": msg_referencia.message_id,
                    "status_message_id": msg_status.message_id,
                }
            ):
                await msg_status.edit_text(
                    f"☁️ *Seu PC auxiliar está desligado e o YouTube bloqueou o IP da nuvem.*\n\n"
                    f"📥 Deixei sua *{nome_modo}* salva na fila — assim que você ligar o PC, ele converte todas as músicas e te envia aqui automaticamente!",
                    parse_mode="Markdown",
                )
                return

    # Execução local direta
    try:
        await processar_colecao_audio(
            bot=bot,
            token_bot=TOKEN,
            chat_id=chat.id,
            reply_id=msg_referencia.message_id,
            status_id=msg_status.message_id,
            modo=modo,
            url_original=url_alvo,
            dados_colecao=dados_colecao,
            temp_dir=TEMP_DIR,
            opcoes_base=_opcoes_comuns_ydl(usar_cookies=False),
            ffmpeg_path=FFMPEG_PATH,
            workers_download=8,
        )
    except Exception as erro:
        logger.exception("Erro ao processar coleção %s", url_alvo)
        await msg_status.edit_text(f"❌ Erro ao baixar playlist: {str(erro)[:250]}")


async def executar_download_e_enviar(chat, msg_referencia, msg_status, url: str, escolha: str) -> None:
    apenas_audio = escolha == "mp3"
    nome_q = NOMES_ESCOLHA.get(escolha, f"{escolha}p")

    if PORTA_CLOUD and eh_youtube(url) and pc_esta_online():
        if enfileirar_job_no_pc(
            {
                "acao": "baixar",
                "url": url,
                "escolha": escolha,
                "chat_id": chat.id,
                "reply_to_message_id": msg_referencia.message_id,
                "status_message_id": msg_status.message_id,
            }
        ):
            return

    limite_dl = int(2000 * 1024 * 1024) if modo_2gb_ativo() else MAX_DOWNLOAD_TOTAL_BYTES

    try:
        with tempfile.TemporaryDirectory(prefix="tg_dl_", dir=TEMP_DIR) as pasta_temp:
            partes, titulo, autor, duracao = await asyncio.to_thread(
                _baixar_midia_sync, url, pasta_temp, escolha, limite_dl
            )

            total_partes = len(partes)
            for idx, arquivo in enumerate(partes, start=1):
                sufixo_parte = f" (Parte {idx}/{total_partes})" if total_partes > 1 else ""
                await msg_status.edit_text(f"📤 Enviando para o Telegram{sufixo_parte}...")

                acao = ChatAction.UPLOAD_VOICE if apenas_audio else ChatAction.UPLOAD_VIDEO
                await chat.send_action(action=acao)

                if apenas_audio:
                    await enviar_audio_inteligente(
                        bot=msg_status.get_bot(),
                        token_bot=TOKEN,
                        chat_id=chat.id,
                        reply_id=msg_referencia.message_id,
                        arquivo=arquivo,
                        titulo=f"{titulo[:90]}{sufixo_parte}",
                        artista=autor[:64] if autor else None,
                        capa_bytes=None,
                        legenda=f"🎵 {titulo}{sufixo_parte}"[:1024],
                        duracao=int(duracao or 0),
                    )
                else:
                    legenda = f"🎬 {titulo} [{nome_q}]{sufixo_parte}"[:1024]
                    await enviar_video_inteligente(
                        bot=msg_status.get_bot(),
                        token_bot=TOKEN,
                        chat_id=chat.id,
                        reply_id=msg_referencia.message_id,
                        status_id=msg_status.message_id,
                        arquivo=arquivo,
                        legenda=legenda,
                        ffmpeg_path=FFMPEG_PATH,
                    )

        await msg_status.delete()

    except ValueError as erro_tamanho:
        await msg_status.edit_text(f"⚠️ {erro_tamanho}")
    except Exception as erro:
        if PORTA_CLOUD:
            if pc_esta_online():
                logger.info("Download na nuvem falhou (%s); repassando para o PC auxiliar!", erro)
                await msg_status.edit_text(f"🏠 Transferindo download ({nome_q}) para sua internet residencial...")
                if enfileirar_job_no_pc(
                    {
                        "acao": "baixar",
                        "url": url,
                        "escolha": escolha,
                        "chat_id": chat.id,
                        "reply_to_message_id": msg_referencia.message_id,
                        "status_message_id": msg_status.message_id,
                    }
                ):
                    return
            elif eh_youtube(url):
                if enfileirar_job_no_pc(
                    {
                        "acao": "baixar",
                        "url": url,
                        "escolha": escolha,
                        "chat_id": chat.id,
                        "reply_to_message_id": msg_referencia.message_id,
                        "status_message_id": msg_status.message_id,
                    }
                ):
                    await msg_status.edit_text(
                        f"☁️ *O YouTube bloqueou o IP da nuvem para este vídeo e seu PC está desligado no momento.*\n\n"
                        f"📥 Deixei seu pedido salvo na fila (*{nome_q}*)! Assim que você ligar o PC, ele baixa e te envia aqui automaticamente!",
                        parse_mode="Markdown",
                    )
                    return

        logger.exception("Erro ao baixar URL %s (escolha=%s)", url, escolha)
        detalhe = str(erro).splitlines()[-1][:250] if str(erro) else "Erro desconhecido"
        if "File is larger than max-filesize" in detalhe:
            await msg_status.edit_text(
                "⚠️ Esse vídeo nessa resolução ultrapassa o limite do servidor. Escolha uma resolução menor (como 720p ou 480p)!"
            )
            return
        await msg_status.edit_text(
            "❌ *Não consegui baixar esse link.*\n\n"
            "Verifique se o vídeo é público e não exige login.\n"
            f"`Detalhe: {detalhe}`",
            parse_mode="Markdown",
        )


async def tratar_erro(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, (NetworkError, TimedOut)):
        logger.warning("Oscilação temporária de rede com o Telegram: %s", context.error)
        return
    logger.error("Erro inesperado no bot:", exc_info=context.error)


def criar_aplicacao() -> Application:
    app = ApplicationBuilder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler(["start", "ajuda", "help"], comando_start))
    app.add_handler(CommandHandler(["audio", "mp3"], comando_audio))
    app.add_handler(CallbackQueryHandler(ao_clicar_botao, pattern=r"^dl\|"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receber_mensagem))
    app.add_error_handler(tratar_erro)
    return app


async def rodar_na_nuvem(porta: int, url_webhook_base: str | None) -> None:
    global FILA_TAREFAS_PC, ULTIMO_SINAL_PC, WORKERS_CONECTADOS
    from aiohttp import web

    FILA_TAREFAS_PC = asyncio.Queue(maxsize=200)
    app = criar_aplicacao()
    segredo_tg = hashlib.sha256((TOKEN or "").encode()).hexdigest()[:32]
    caminho_webhook = "/telegram"

    async def healthcheck(_request: web.Request) -> web.Response:
        modo = "webhook" if url_webhook_base else "polling"
        return web.json_response(
            {
                "status": "online",
                "mode": modo,
                "hybrid_pc_online": pc_esta_online(),
                "queued_jobs": FILA_TAREFAS_PC.qsize() if FILA_TAREFAS_PC else 0,
            }
        )

    async def receber_webhook(request: web.Request) -> web.Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != segredo_tg:
            return web.Response(status=403, text="Forbidden")
        dados = await request.json()
        update = Update.de_json(dados, app.bot)
        if update:
            await app.update_queue.put(update)
        return web.Response(status=200, text="OK")

    async def worker_poll(request: web.Request) -> web.Response:
        global ULTIMO_SINAL_PC, WORKERS_CONECTADOS
        if request.headers.get("X-Worker-Secret", "") != WORKER_SECRET:
            return web.Response(status=403, text="Forbidden")

        ULTIMO_SINAL_PC = time.monotonic()
        WORKERS_CONECTADOS += 1
        try:
            tarefa = await asyncio.wait_for(FILA_TAREFAS_PC.get(), timeout=25.0)
            return web.json_response({"job": tarefa})
        except asyncio.TimeoutError:
            return web.json_response({"job": None})
        finally:
            WORKERS_CONECTADOS = max(0, WORKERS_CONECTADOS - 1)
            ULTIMO_SINAL_PC = time.monotonic()

    async def worker_result(request: web.Request) -> web.Response:
        global ULTIMO_SINAL_PC
        if request.headers.get("X-Worker-Secret", "") != WORKER_SECRET:
            return web.Response(status=403, text="Forbidden")

        ULTIMO_SINAL_PC = time.monotonic()
        payload = await request.json()
        job_id = payload.get("id")
        futuro = FUTUROS_ANALISE.get(job_id) if job_id else None
        if futuro and not futuro.done():
            futuro.set_result(payload)
        return web.json_response({"received": True})

    servidor = web.Application()
    servidor.router.add_get("/", healthcheck)
    servidor.router.add_get("/health", healthcheck)
    servidor.router.add_get("/worker/poll", worker_poll)
    servidor.router.add_post("/worker/result", worker_result)
    if url_webhook_base:
        servidor.router.add_post(caminho_webhook, receber_webhook)

    runner = web.AppRunner(servidor)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=porta)
    await site.start()
    logger.info("🌐 Central Híbrida ativa na porta %d (/health e /worker/poll)", porta)

    async with app:
        await app.start()
        info_bot = await app.bot.get_me()

        if url_webhook_base:
            url_completa = f"{url_webhook_base.rstrip('/')}{caminho_webhook}"
            await app.bot.set_webhook(
                url=url_completa,
                secret_token=segredo_tg,
                drop_pending_updates=False,
            )
            logger.info(
                "✅ Bot Híbrido ONLINE 24/7 via Webhook (%s) -> https://t.me/%s",
                url_completa,
                info_bot.username,
            )
        else:
            await app.bot.delete_webhook(drop_pending_updates=False)
            await app.updater.start_polling(drop_pending_updates=False, bootstrap_retries=-1)
            logger.info(
                "✅ Bot Híbrido ONLINE 24/7 via Polling na nuvem -> https://t.me/%s",
                info_bot.username,
            )

        try:
            await asyncio.Event().wait()
        finally:
            if not url_webhook_base and app.updater.running:
                await app.updater.stop()
            await app.stop()
            await runner.cleanup()


async def ao_iniciar_local(app: Application) -> None:
    info_bot = await app.bot.get_me()
    logger.info("✅ Bot online localmente! Acesse no Telegram: https://t.me/%s", info_bot.username)


def main() -> None:
    if not TOKEN or TOKEN == "coloque_seu_token_aqui":
        raise RuntimeError(
            "Configure a variável de ambiente TELEGRAM_BOT_TOKEN antes de iniciar o bot!"
        )

    if not garantir_instancia_unica():
        logger.info("O bot já está rodando em segundo plano! Encerrando cópia duplicada.")
        return

    limpar_temp_antigo()
    tem_cookies = Path("/etc/secrets/cookies.txt").exists() or ARQUIVO_COOKIES.exists()
    logger.info("Pasta base: %s", BASE_DIR)
    logger.info("FFmpeg detectado em: %s", FFMPEG_PATH or "Não encontrado (modo básico)")
    logger.info(
        "Deno JS detectado em: %s | Cookies ativos: %s",
        shutil.which("deno") or "Não",
        "Sim" if tem_cookies else "Não",
    )

    if PORTA_CLOUD:
        asyncio.run(rodar_na_nuvem(int(PORTA_CLOUD), WEBHOOK_URL))
        return

    while True:
        try:
            logger.info("Iniciando conexão local com o Telegram...")
            app = criar_aplicacao()
            app.post_init = ao_iniciar_local
            app.run_polling(drop_pending_updates=False, bootstrap_retries=-1)
            break
        except (KeyboardInterrupt, SystemExit):
            logger.info("Bot encerrado pelo usuário.")
            break
        except Exception:
            logger.exception("Queda inesperada detectada. Reconectando em 10 segundos...")
            time.sleep(10)


if __name__ == "__main__":
    main()
