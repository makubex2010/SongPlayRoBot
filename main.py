import asyncio
import html
import logging
import os
import shutil
import tempfile
import json
import time
import uuid
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
load_dotenv()

import yt_dlp
from PIL import Image
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import Config

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
logger = logging.getLogger("songplayrobot")

DOWNLOAD_DIR = Path(Config.DOWNLOAD_LOCATION).expanduser()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_LIMIT = max(1, Config.MAX_CONCURRENT_DOWNLOADS)
download_semaphore = asyncio.Semaphore(DOWNLOAD_LIMIT)

app = Client("songplayrobot", api_id=Config.API_ID, api_hash=Config.API_HASH,
             bot_token=Config.BOT_TOKEN, workdir=Config.SESSION_LOCATION)


AUDIT_DB = Path(Config.SESSION_LOCATION) / "download_audit.sqlite3"

def audit(event, request_id, user_id, chat_id, username, title=None, delivered_chat_id=None):
    try:
        with sqlite3.connect(AUDIT_DB) as db:
            db.execute("CREATE TABLE IF NOT EXISTS audit (ts REAL, event TEXT, request_id TEXT, user_id INTEGER, chat_id INTEGER, username TEXT, title TEXT, delivered_chat_id INTEGER)")
            db.execute("DELETE FROM audit WHERE ts < ?", (time.time() - 7 * 86400,))
            db.execute("INSERT INTO audit VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (time.time(), event, request_id, user_id, chat_id, username, title, delivered_chat_id))
        logger.info("download_audit event=%s request=%s", event, request_id)
    except Exception:
        logger.exception("下載稽核紀錄寫入失敗")

async def audit_cleanup():
    while True:
        try:
            if AUDIT_DB.exists():
                with sqlite3.connect(AUDIT_DB) as db:
                    db.execute("DELETE FROM audit WHERE ts < ?", (time.time() - 7 * 86400,))
        except Exception:
            logger.exception("下載稽核清理失敗")
        await asyncio.sleep(3600)

def _is_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except ValueError:
        return False


def _download_audio(query: str):
    temp_dir = tempfile.mkdtemp(prefix="songplay_", dir=str(DOWNLOAD_DIR))
    options = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(Path(temp_dir) / "%(id)s.%(ext)s"),
        "noplaylist": True, "quiet": True, "no_warnings": True,
        "socket_timeout": 20, "retries": 3, "fragment_retries": 3,
        "extractor_retries": 2, "overwrites": True,
        "writethumbnail": True,
        "postprocessors": [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}],
    }
    cookie_file = Path(Config.COOKIES_FILE).expanduser()
    if cookie_file.is_file() and cookie_file.stat().st_size > 0:
        # Keep the mounted source file read-only; yt-dlp may rewrite its cookie jar.
        cookie_path = Path(temp_dir) / "cookies.txt"
        shutil.copy2(cookie_file, cookie_path)
        options["cookiefile"] = str(cookie_path)
    elif Config.COOKIES.strip():
        cookie_path = Path(temp_dir) / "cookies.txt"
        cookie_path.write_text(Config.COOKIES, encoding="utf-8")
        options["cookiefile"] = str(cookie_path)

    try:
        target = query if _is_url(query) else "ytsearch1:" + query
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(target, download=True)
        if not info:
            raise RuntimeError("YouTube 沒有回傳可用的影片資訊。")
        if "entries" in info:
            info = next((entry for entry in info.get("entries", []) if entry), None)
        if not info:
            raise RuntimeError("找不到符合條件的歌曲。")

        candidates = [Path(item["filepath"]) for item in info.get("requested_downloads") or []
                      if item.get("filepath")]
        if info.get("_filename"):
            candidates.append(Path(info["_filename"]))
        candidates.extend(Path(temp_dir).glob("*"))
        audio_path = next((p for p in candidates
                           if p.is_file() and p.name != "cookies.txt"), None)
        if audio_path is None:
            raise RuntimeError("下載完成但找不到音訊檔案。")

        thumbnail_path = None
        for candidate in Path(temp_dir).glob("*.jpg"):
            try:
                image = Image.open(candidate).convert("RGB")
                image.thumbnail((320, 320))
                thumb = Path(temp_dir) / "telegram_thumb.jpg"
                quality = 88
                image.save(thumb, format="JPEG", quality=quality, optimize=True)
                while thumb.stat().st_size > 190_000 and quality > 55:
                    quality -= 8
                    image.save(thumb, format="JPEG", quality=quality, optimize=True)
                if thumb.stat().st_size <= 200_000:
                    thumbnail_path = str(thumb)
                break
            except Exception as exc:
                logger.warning("縮圖處理失敗，將不附縮圖：%s", exc)
        return temp_dir, str(audio_path), thumbnail_path, info
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


@app.on_message(filters.command("start") & filters.private)
async def start_handler(client, message):
    welcome = Config.START_MSG.format(message.from_user.mention)
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton(Config.COMMUNITY_BUTTON, url=Config.COMMUNITY_URL)],
        [InlineKeyboardButton("所有者", url=f"https://t.me/{Config.OWNER}"),
         InlineKeyboardButton("源代碼", url=Config.REPOSITORY_URL)],
    ])
    if Config.START_IMG:
        try:
            await message.reply_photo(Config.START_IMG, caption=welcome, reply_markup=buttons)
            return
        except Exception as exc:
            logger.warning("啟動圖片傳送失敗，改用文字訊息：%s", exc)
    await message.reply_text(welcome, reply_markup=buttons)


@app.on_message(filters.command(["help", "starthelp"]) & filters.private)
async def help_handler(client, message):
    await message.reply_text(
        "🎵 **SongPlayRoBot 使用說明**\n\n"
        "/s 歌曲名稱 — 搜尋並下載 YouTube 音訊\n"
        "/s YouTube網址 — 下載指定影片音訊\n"
        "/ping — 檢查機器人狀態\n"
        "/cookie_check — 管理員檢查 Cookies 設定\n"
        "/ytdlp_version — 管理員查詢版本\n"
        "/help — 顯示說明\n\n"
        "Cookies 為選填；部分受限制影片仍可能需要有效 Cookies。"
    )


@app.on_message(filters.command("ping") & filters.private)
async def ping_handler(client, message):
    await message.reply_text("🏓 SongPlayRoBot 正常運作中！")


@app.on_message(filters.command("cookie_check") & filters.private)
async def cookie_check_handler(client, message):
    admin_id = os.getenv("ADMIN_USER_ID", "").strip()
    if not message.from_user or str(message.from_user.id) != admin_id:
        await message.reply_text("此功能僅供管理員使用。")
        return
    cookie_file = Path(Config.COOKIES_FILE).expanduser()
    file_configured = cookie_file.is_file() and cookie_file.stat().st_size > 0
    configured = file_configured or bool(Config.COOKIES.strip())
    source = "cookies.txt 檔案" if file_configured else ".env COOKIES" if configured else ""
    await message.reply_text(
        f"Cookies 已設定，來源：{source}（尚未驗證有效性）。"
        if configured else "尚未設定 Cookies。"
    )

@app.on_message(filters.command("ytdlp_version") & filters.private)
async def ytdlp_version_handler(client, message):
    if not message.from_user or str(message.from_user.id) != os.getenv("ADMIN_USER_ID", "").strip():
        await message.reply_text("此功能僅供管理員使用。")
        return
    await message.reply_text(f"yt-dlp 目前版本：{yt_dlp.version.__version__}")



@app.on_message(filters.command("s") & filters.private)
async def search_and_download(client, message):
    user = message.from_user
    chat_id = message.chat.id
    request_id = uuid.uuid4().hex
    if user is None or user.id != chat_id:
        logger.warning("拒絕不符合私人聊天室隔離規則的下載請求")
        return
    user_id = user.id
    username = user.username or ""
    query = " ".join(message.command[1:]).strip()
    if not query:
        await client.send_message(
            chat_id=message.chat.id,
            text="請提供歌曲名稱或 YouTube 網址。\n例如：/s 南拳媽媽 下雨天",
        )
        return

    audit("requested", request_id, user_id, chat_id, username)
    title = None
    temp_dir = None
    status = await client.send_message(
        chat_id=chat_id,
        text="🔎 正在搜尋歌曲，請稍候……",
    )

    async with download_semaphore:
        try:
            await status.edit_text("⬇️ 正在下載音訊……")
            temp_dir, audio_path, thumbnail_path, info = await asyncio.to_thread(_download_audio, query)
            title = info.get("title") or Path(audio_path).stem
            webpage_url = info.get("webpage_url") or query
            duration = int(info.get("duration") or 0)
            caption = (f'<b>🎧 標題：</b><a href="{html.escape(webpage_url, quote=True)}">'
                       f'{html.escape(title)}</a>')

            await status.edit_text("📤 下載完成，正在傳送音訊……")
            if message.chat.id != user_id or chat_id != user_id:
                raise RuntimeError("私人聊天室驗證失敗")
            delivered = await client.send_audio(
                chat_id=chat_id,
                audio=audio_path,
                caption=caption,
                parse_mode=ParseMode.HTML,
                thumb=thumbnail_path,
                title=title[:64],
                duration=duration,
                performer=(info.get("artist") or info.get("uploader") or "")[:64],
            )

            audit("delivered", request_id, user_id, chat_id, username, title, delivered.chat.id)
            if delivered.chat.id != chat_id:
                logger.error("歌曲傳送對象異常 request=%s", request_id)
                return

            # Remove the status and original command only after audio delivery succeeds.
            try:
                await status.delete()
            except Exception as delete_exc:
                logger.warning("無法刪除下載狀態訊息：%s", delete_exc)

            try:
                await message.delete()
                logger.info("已自動刪除使用者的歌曲下載指令")
            except Exception as delete_exc:
                logger.warning("無法刪除使用者下載指令：%s", delete_exc)

        except Exception as exc:
            audit("failed", request_id, user_id, chat_id, username, title)
            logger.warning("歌曲處理失敗 request=%s type=%s", request_id, type(exc).__name__)
            error_text = str(exc).lower()
            if "sign in to confirm" in error_text or "login required" in error_text:
                reason = "YouTube 要求登入驗證，目前無法取得此影片。請稍後再試或聯絡管理員。"
            elif "429" in error_text:
                reason = "服務請求過於頻繁，請稍後再試。"
            elif "403" in error_text:
                reason = "影片存取遭拒，請確認影片是否可正常觀看。"
            elif "requested format is not available" in error_text:
                reason = "目前沒有可用的音訊格式。"
            else:
                reason = "無法處理此歌曲，請確認網址或歌曲名稱，或稍後再試。"
            failure_text = "❌ 歌曲處理失敗。\n" + reason
            try:
                await status.edit_text(failure_text, parse_mode=ParseMode.HTML)
            except Exception:
                await client.send_message(
                    chat_id=chat_id,
                    text=failure_text,
                    parse_mode=ParseMode.HTML,
                )
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)

if __name__ == "__main__":
    logger.info("SongPlayRoBot 啟動中……")
    async def run_bot():
        from pyrogram import idle
        await app.start()
        cleanup_task = asyncio.create_task(audit_cleanup())
        try:
            await idle()
        finally:
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
            await app.stop()
    app.run(run_bot())
