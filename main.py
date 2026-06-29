import os
import re
import logging
import asyncio
import pathlib
import shutil
import html
import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, FSInputFile
from aiogram.client.default import DefaultBotProperties

# -------------------------------------------------------------
# Configuration & Setup
# -------------------------------------------------------------
# Setup Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise ValueError("Error: BOT_TOKEN is not set in the .env file.")

# Define local archiving directory
VAULT_DIR = pathlib.Path(__file__).parent / "downloads_vault"
VAULT_DIR.mkdir(parents=True, exist_ok=True)
logger.info(f"Downloads vault verified/created at: {VAULT_DIR.resolve()}")

# Define cookies file path
COOKIES_PATH = pathlib.Path(__file__).parent / "cookies.txt"

# Native Telegram bot limit for uploading files is 50 MB
MAX_TG_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB in bytes

# Regex to intercept links (HTTP/HTTPS)
URL_REGEX = re.compile(r'(https?://[^\s]+)')

# Initialize aiogram bot and dispatcher (aiogram 3.x syntax)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# -------------------------------------------------------------
# Core Video Downloader Logic
# -------------------------------------------------------------
def progress_hook(d):
    """
    Hook to log yt-dlp progress to the console/logs in real-time.
    """
    if d['status'] == 'downloading':
        percent = d.get('_percent_str', 'N/A').strip()
        speed = d.get('_speed_str', 'N/A').strip()
        eta = d.get('_eta_str', 'N/A').strip()
        filename = os.path.basename(d.get('filename', 'video'))
        print(f"[Downloading] {filename}: {percent} | Speed: {speed} | ETA: {eta}", flush=True)
    elif d['status'] == 'finished':
        print(f"[Finished] {os.path.basename(d.get('filename', 'video'))}. Processing post-downloads/merges...", flush=True)


def download_video_sync(url: str) -> dict:
    """
    Synchronous yt-dlp downloader execution. 
    This runs inside a background thread pool via asyncio.to_thread.
    """
    outtmpl = str(VAULT_DIR / "%(title)s_%(id)s.%(ext)s")
    
    ydl_opts = {
        'format': 'bestvideo+bestaudio/best',
        'merge_output_format': 'mp4',
        'outtmpl': outtmpl,
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'logger': logging.getLogger('yt_dlp'),
        'progress_hooks': [progress_hook],
        'impersonate': ImpersonateTarget.from_str('chrome'),
        'extractor_args': {
            'generic': ['impersonate']
        },
    }

    # High-Speed Downloading: check for aria2c on the system path
    aria2_path = shutil.which("aria2c")
    if aria2_path:
        logger.info(f"aria2c downloader found at: {aria2_path}. Activating multi-threaded accelerator.")
        ydl_opts['external_downloader'] = aria2_path
        ydl_opts['external_downloader_args'] = {
            'default': ['-j', '16', '-x', '16', '-s', '16', '-k', '1M']
        }
    else:
        # Maximize concurrent fragment downloads using internal downloader options
        logger.info("aria2c downloader not found. Using yt-dlp internal multi-threaded configuration (10 chunks).")
        ydl_opts['concurrent_fragment_downloads'] = 10

    # Cookie Authentication
    if COOKIES_PATH.exists():
        logger.info(f"Integrating session cookies from: {COOKIES_PATH.resolve()}")
        ydl_opts['cookiefile'] = str(COOKIES_PATH)
    else:
        logger.warning("cookies.txt not found in the project root. Bypassing authenticated platform configurations.")

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            # Extract metadata and download
            info_dict = ydl.extract_info(url, download=True)
            if not info_dict:
                return {"success": False, "error": "Failed to extract media information."}
            
            # Predict filepath using the default yt-dlp algorithm
            expected_filepath = ydl.prepare_filename(info_dict)
            actual_filepath = expected_filepath

            # If formats are merged/converted to mp4, the extension might have changed to .mp4
            if not os.path.exists(actual_filepath):
                downloads = info_dict.get('requested_downloads', [])
                if downloads and os.path.exists(downloads[0].get('filepath', '')):
                    actual_filepath = downloads[0]['filepath']
                else:
                    path_obj = pathlib.Path(expected_filepath)
                    mp4_filepath = str(path_obj.with_suffix('.mp4'))
                    if os.path.exists(mp4_filepath):
                        actual_filepath = mp4_filepath
                    else:
                        # Fallback: scan downloads_vault directory for any file matching the video id
                        video_id = info_dict.get('id', '')
                        matched_file = None
                        for file_name in os.listdir(str(VAULT_DIR)):
                            if video_id in file_name:
                                matched_file = str(VAULT_DIR / file_name)
                                break
                        if matched_file:
                            actual_filepath = matched_file
                        else:
                            return {"success": False, "error": "Could not locate the final downloaded file."}

            return {
                "success": True,
                "filepath": actual_filepath,
                "title": info_dict.get('title', 'Video File'),
                "duration": info_dict.get('duration', 0)
            }
    except Exception as e:
        logger.error(f"Download exception for {url}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


# -------------------------------------------------------------
# Bot File Upload Handlers
# -------------------------------------------------------------
async def upload_media_to_tg(chat_id: int, filepath: str, title: str):
    """
    Uploads the file to Telegram. Falls back if sending as a native video fails.
    Respects the 50MB bot upload limit.
    """
    file_size = os.path.getsize(filepath)
    file_size_mb = file_size / (1024 * 1024)

    # Verify if file exceeds Telegram's 50MB upload limit
    if file_size > MAX_TG_UPLOAD_SIZE:
        logger.error(f"File '{filepath}' is too large ({file_size_mb:.2f} MB) for standard Telegram bot API uploads.")
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⚠️ <b>Fayl o'lchami 50MB dan oshib ketdi!</b>\n\n"
                f"📥 <b>Nomi:</b> <code>{html.escape(title)}</code>\n"
                f"⚖️ <b>O'lchami:</b> <code>{file_size_mb:.2f} MB</code>\n\n"
                f"Telegram botlari uchun 50MB dan katta fayllarni yuklash cheklangan.\n"
                f"Fayl serverdagi <code>downloads_vault/</code> papkasida muvaffaqiyatli saqlandi va arxivlandi."
            ),
            parse_mode=ParseMode.HTML
        )
        return

    # Attempt to upload as native video for playback in the app
    caption_text = f"🎥 <b>{html.escape(title)}</b>\n\n⚖️ {file_size_mb:.2f} MB"
    try:
        logger.info(f"Attempting to upload '{filepath}' to Chat ID {chat_id} as video.")
        video_input = FSInputFile(filepath)
        await bot.send_video(
            chat_id=chat_id,
            video=video_input,
            caption=caption_text,
            parse_mode=ParseMode.HTML
        )
        logger.info(f"Successfully uploaded '{filepath}' as video.")
    except Exception as video_err:
        logger.warning(f"Failed to upload as video: {video_err}. Retrying upload as document fallback...")
        
        # Fallback to document upload (e.g. if code/container is unsupported)
        try:
            doc_input = FSInputFile(filepath)
            await bot.send_document(
                chat_id=chat_id,
                document=doc_input,
                caption=caption_text,
                parse_mode=ParseMode.HTML
            )
            logger.info(f"Successfully uploaded '{filepath}' as document.")
        except Exception as doc_err:
            logger.error(f"Failed to upload as document: {doc_err}")
            await bot.send_message(
                chat_id=chat_id,
                text=f"❌ Faylni Telegramga yuklashda muammo yuzaga keldi:\n<code>{html.escape(str(doc_err))}</code>"
            )


# -------------------------------------------------------------
# Bot Command & Handler Operations
# -------------------------------------------------------------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    """
    Handler for /start command.
    """
    first_name = message.from_user.first_name if message.from_user else "User"
    welcome_text = (
        f"Assalomu alaykum, <b>{html.escape(first_name)}</b>!\n\n"
        f"Men video yuklovchi Telegram botman.\n"
        f"Menga istalgan video havolasini (YouTube, Instagram, Coursera, Mohirdev va b.) yuboring.\n\n"
        f"🔐 <b>Cookies holati:</b> {'Mavjud ✅' if COOKIES_PATH.exists() else 'Mavjud emas ❌'}\n"
        f"📂 Barcha yuklangan fayllar <code>downloads_vault/</code> papkasida saqlanadi."
    )
    await message.reply(welcome_text, parse_mode=ParseMode.HTML)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    """
    Handler for /help command.
    """
    help_text = (
        "💡 <b>Botdan foydalanish:</b>\n"
        "1. Istalgan video linkini to'g'ridan-to'g'ri botga yuboring.\n"
        "2. Bot videoni serverga yuklaydi va Telegram cheklovlariga muvofiq sizga jo'natadi.\n\n"
        "⚙️ <b>Qoidalari va Cheklovlari:</b>\n"
        "- Agar video hajmi <b>50 MB dan kichik</b> bo'lsa, u sizga yuboriladi.\n"
        "- Agar video hajmi <b>50 MB dan katta</b> bo'lsa, u serverning <code>downloads_vault/</code> papkasida saqlanadi, ammo Telegram cheklovi tufayli bot orqali yuborilmaydi.\n"
        "- Maxfiy/pullik saytlar uchun <code>cookies.txt</code> loyiha ildiz papkasiga yuklangan bo'lishi lozim."
    )
    await message.reply(help_text, parse_mode=ParseMode.HTML)


@dp.message(F.text)
async def handle_video_links(message: Message):
    """
    Intercepts any link, processes it asynchronously, downloads and sends/archives it.
    """
    urls = URL_REGEX.findall(message.text)
    if not urls:
        await message.reply("⚠️ Iltimos, faqat to'g'ri video havolasini yuboring!")
        return

    # Use the first URL matched in the text message
    target_url = urls[0]
    logger.info(f"URL received from chat_id {message.chat.id}: {target_url}")

    # Step 1: Send initial status update
    status_msg = await message.reply("🔍 Analyzing and downloading stream... Please wait.")

    # Step 2: Download asynchronously in loop thread executor
    logger.info(f"Delegating download task for {target_url} to thread executor.")
    download_res = await asyncio.to_thread(download_video_sync, target_url)

    if not download_res.get("success"):
        error_msg = download_res.get("error", "Unknown error occurred.")
        logger.error(f"Download failed for {target_url}: {error_msg}")
        await status_msg.edit_text(f"❌ Yuklab olishda xatolik yuz berdi:\n<code>{html.escape(error_msg)}</code>")
        return

    filepath = download_res["filepath"]
    title = download_res["title"]

    # Step 3: Edit text to upload notification
    logger.info(f"Download completed. Editing message and beginning Telegram upload for '{filepath}'.")
    await status_msg.edit_text("📤 Uploading to Telegram...")

    # Step 4: Perform upload/handling
    await upload_media_to_tg(
        chat_id=message.chat.id,
        filepath=filepath,
        title=title
    )

    # Step 5: Clean up status message
    try:
        await status_msg.delete()
    except Exception as delete_err:
        logger.warning(f"Failed to delete status message: {delete_err}")


# -------------------------------------------------------------
# Main Application Entrypoint
# -------------------------------------------------------------
async def main():
    logger.info("Initializing Telegram Bot dispatcher polling...")
    try:
        # Start polling
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot execution stopped.")
