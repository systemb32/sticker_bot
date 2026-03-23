#!/usr/bin/env python3
"""
Telegram Sticker & GIF Bot
----------------------------
  • Фото → стикер (обычный / без фона / обрезка) или GIF (3 качества)
  • Видео → видео-стикер или GIF (3 качества)
  • Выбор эмодзи для стикера
  • Управление паками: создание, удаление, переименование
  • Удаление отдельных стикеров из пака
  • Очередь обработки (семафор)
"""

import io
import os
import json
import uuid
import asyncio
import logging
import tempfile
import subprocess
import functools
from datetime import datetime
from pathlib import Path
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Optional

from dotenv import load_dotenv
import imageio_ffmpeg

load_dotenv()
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

from PIL import Image
from telegram import (
    Update, InputSticker,
    InlineKeyboardButton, InlineKeyboardMarkup,
    BotCommand, BotCommandScopeDefault, BotCommandScopeChat,
    MenuButtonCommands,
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes,
)
from telegram.constants import StickerFormat
from telegram.error import TelegramError

try:
    from rembg import remove as _rembg_remove
    REMBG_AVAILABLE = True
except ImportError:
    REMBG_AVAILABLE = False

# ─── Конфигурация ─────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN    = os.environ.get("BOT_TOKEN", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")
ADMIN_ID     = int(os.environ.get("ADMIN_ID", "8032137849"))
DATA_FILE    = Path("data.json")

MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
_processing_sem: asyncio.Semaphore | None = None  # создаётся в main()

EMOJI_LIST = [
    "😀", "😂", "😍", "🤔", "😎", "👍",
    "❤️", "🔥", "💯", "🎨", "⭐", "🎉",
    "😢", "😡", "🥳", "💀", "🤡", "👀",
]

GIF_PRESETS = {
    "s": {"photo_size": 240, "photo_frames": 15,
          "vid_size": 240, "vid_fps": 8, "vid_dur": 4},
    "m": {"photo_size": 480, "photo_frames": 20,
          "vid_size": 320, "vid_fps": 12, "vid_dur": 6},
    "l": {"photo_size": 640, "photo_frames": 30,
          "vid_size": 480, "vid_fps": 15, "vid_dur": 6},
}

# ─── Очередь обработки ────────────────────────────────────────────────────────

async def _process(func, *args, **kwargs):
    """Запускает тяжёлую функцию в executor с ограничением параллелизма."""
    async with _processing_sem:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: func(*args, **kwargs))

# ─── База данных ──────────────────────────────────────────────────────────────

def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"users": {}, "stats": {"total_stickers": 0, "total_gifs": 0}}

def save_data(data: dict) -> None:
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def register_user(user) -> None:
    data = load_data()
    uid = str(user.id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if uid not in data["users"]:
        data["users"][uid] = {
            "id": user.id, "first_name": user.first_name or "",
            "username": user.username or "",
            "first_seen": now, "last_seen": now,
            "stickers_created": 0, "gifs_created": 0,
            "banned": False, "ban_reason": "",
            "packs": [], "next_pack_id": 0,
        }
    else:
        data["users"][uid]["last_seen"] = now
        data["users"][uid]["first_name"] = user.first_name or ""
        data["users"][uid]["username"] = user.username or ""
        if "packs" not in data["users"][uid]:
            data["users"][uid]["packs"] = []
            data["users"][uid]["next_pack_id"] = 0
    save_data(data)

def is_banned(user_id: int) -> tuple[bool, str]:
    data = load_data()
    u = data["users"].get(str(user_id), {})
    return u.get("banned", False), u.get("ban_reason", "")

def increment_stat(user_id: int, stickers: int = 0, gifs: int = 0) -> None:
    data = load_data()
    uid = str(user_id)
    if uid in data["users"]:
        data["users"][uid]["stickers_created"] += stickers
        data["users"][uid]["gifs_created"]     += gifs
    data["stats"]["total_stickers"] += stickers
    data["stats"]["total_gifs"]     += gifs
    save_data(data)

# ─── Управление стикерпаками ──────────────────────────────────────────────────

def _make_pack_tg_name(user_id: int, pack_id: int) -> str:
    return f"u{user_id}p{pack_id}_by_{BOT_USERNAME}".lower()[:64]

def get_user_packs(user_id: int) -> list:
    data = load_data()
    return data["users"].get(str(user_id), {}).get("packs", [])

def find_user_pack(user_id: int, pack_id: int) -> Optional[dict]:
    for p in get_user_packs(user_id):
        if p["id"] == pack_id:
            return p
    return None

def create_user_pack(user_id: int, title: str) -> dict:
    data = load_data()
    uid = str(user_id)
    if "packs" not in data["users"][uid]:
        data["users"][uid]["packs"] = []
        data["users"][uid]["next_pack_id"] = 0
    pack_id = data["users"][uid]["next_pack_id"]
    tg_name = _make_pack_tg_name(user_id, pack_id)
    pack = {"id": pack_id, "tg_name": tg_name, "title": title}
    data["users"][uid]["packs"].append(pack)
    data["users"][uid]["next_pack_id"] = pack_id + 1
    save_data(data)
    return pack

def delete_user_pack(user_id: int, pack_id: int) -> Optional[dict]:
    data = load_data()
    uid = str(user_id)
    packs = data["users"].get(uid, {}).get("packs", [])
    for i, p in enumerate(packs):
        if p["id"] == pack_id:
            removed = packs.pop(i)
            save_data(data)
            return removed
    return None

def rename_user_pack(user_id: int, pack_id: int, new_title: str) -> bool:
    data = load_data()
    uid = str(user_id)
    for p in data["users"].get(uid, {}).get("packs", []):
        if p["id"] == pack_id:
            p["title"] = new_title
            save_data(data)
            return True
    return False

# ─── Проверка прав ────────────────────────────────────────────────────────────

def admin_only(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            await update.message.reply_text("⛔ Нет доступа.")
            return
        return await func(update, context)
    return wrapper

# ─── Обработка изображений ────────────────────────────────────────────────────

def _crop_center_square(image_data: bytes) -> bytes:
    """Обрезка по центру в квадрат."""
    img = Image.open(io.BytesIO(image_data))
    w, h = img.size
    side = min(w, h)
    left, top = (w - side) // 2, (h - side) // 2
    img = img.crop((left, top, left + side, top + side))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.read()

def _remove_background(image_data: bytes) -> bytes:
    """Удаление фона через rembg."""
    return _rembg_remove(image_data)

def photo_to_sticker(image_data: bytes) -> bytes:
    img = Image.open(io.BytesIO(image_data))
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    img.thumbnail((512, 512), Image.LANCZOS)
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    canvas.paste(img, ((512 - img.width) // 2, (512 - img.height) // 2), img)
    buf = io.BytesIO()
    canvas.save(buf, format="WEBP", quality=95)
    buf.seek(0)
    return buf.read()

def photo_to_gif(image_data: bytes, size: int = 480, frames: int = 20) -> bytes:
    img = Image.open(io.BytesIO(image_data)).convert("RGB")
    img.thumbnail((size, size), Image.LANCZOS)
    w, h = img.size
    result = []
    for i in range(frames):
        t = i / frames
        scale = 1.0 + 0.08 * abs(t * 2 - 1)
        fw, fh = int(w * scale), int(h * scale)
        frame = img.resize((fw, fh), Image.LANCZOS)
        x, y = (fw - w) // 2, (fh - h) // 2
        frame = frame.crop((x, y, x + w, y + h))
        result.append(frame.quantize(colors=256, method=Image.Quantize.MEDIANCUT))
    buf = io.BytesIO()
    dur = max(30, 1100 // frames)
    result[0].save(buf, format="GIF", save_all=True, append_images=result[1:],
                   loop=0, duration=dur, optimize=True)
    buf.seek(0)
    return buf.read()

# ─── Обработка видео ──────────────────────────────────────────────────────────

def ffmpeg_available() -> bool:
    try:
        subprocess.run([FFMPEG, "-version"], capture_output=True, timeout=5)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False

def video_to_sticker(input_path: str) -> Optional[bytes]:
    fd, out = tempfile.mkstemp(suffix=".webm")
    os.close(fd)
    try:
        r = subprocess.run([
            FFMPEG, "-y", "-i", input_path, "-t", "3",
            "-vf", ("scale=512:512:force_original_aspect_ratio=decrease,"
                    "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0,fps=30"),
            "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "30",
            "-pix_fmt", "yuva420p", "-an", out,
        ], capture_output=True, timeout=120)
        if r.returncode == 0:
            return Path(out).read_bytes()
        logger.error("FFmpeg sticker: %s", r.stderr.decode(errors="ignore"))
    except Exception as exc:
        logger.error("video_to_sticker: %s", exc)
    finally:
        Path(out).unlink(missing_ok=True)
    return None

def video_to_gif(input_path: str, size: int = 320,
                 fps: int = 12, duration: int = 6) -> Optional[bytes]:
    fd_pal, palette = tempfile.mkstemp(suffix="_pal.png")
    os.close(fd_pal)
    fd_out, out = tempfile.mkstemp(suffix=".gif")
    os.close(fd_out)
    try:
        r1 = subprocess.run([
            FFMPEG, "-y", "-i", input_path, "-t", str(duration),
            "-vf", f"fps={fps},scale={size}:-1:flags=lanczos,"
                   f"palettegen=max_colors=128", palette,
        ], capture_output=True, timeout=60)
        if r1.returncode != 0:
            return None
        r2 = subprocess.run([
            FFMPEG, "-y", "-i", input_path, "-i", palette,
            "-t", str(duration),
            "-lavfi", f"fps={fps},scale={size}:-1:flags=lanczos[x];"
                      f"[x][1:v]paletteuse=dither=bayer", out,
        ], capture_output=True, timeout=60)
        if r2.returncode == 0:
            return Path(out).read_bytes()
    except Exception as exc:
        logger.error("video_to_gif: %s", exc)
    finally:
        Path(palette).unlink(missing_ok=True)
        Path(out).unlink(missing_ok=True)
    return None

# ─── Стикерпаки: добавление стикера ──────────────────────────────────────────

async def add_sticker_to_pack(bot, user_id: int, file_id: str,
                               fmt: StickerFormat, pack_tg_name: str,
                               pack_title: str, emoji: str = "🎨") -> str:
    sticker = InputSticker(sticker=file_id, emoji_list=[emoji], format=fmt)
    pack_exists = False
    try:
        await bot.get_sticker_set(pack_tg_name)
        pack_exists = True
    except TelegramError:
        pass
    if pack_exists:
        await bot.add_sticker_to_set(user_id=user_id, name=pack_tg_name,
                                      sticker=sticker)
    else:
        await bot.create_new_sticker_set(user_id=user_id, name=pack_tg_name,
                                          title=pack_title, stickers=[sticker])
    return f"https://t.me/addstickers/{pack_tg_name}"

# ─── Утилиты ─────────────────────────────────────────────────────────────────

def _cleanup_old_media(context: ContextTypes.DEFAULT_TYPE) -> None:
    keys = [k for k in context.user_data if k.startswith("media:")]
    for k in keys:
        info = context.user_data[k]
        if info.get("type") == "video" and info.get("path"):
            Path(info["path"]).unlink(missing_ok=True)
        del context.user_data[k]

def _emoji_kb(sticker_key: str) -> InlineKeyboardMarkup:
    """Клавиатура выбора эмодзи."""
    rows = []
    for i in range(0, len(EMOJI_LIST), 6):
        row = [InlineKeyboardButton(e, callback_data=f"em:{sticker_key}:{j}")
               for j, e in enumerate(EMOJI_LIST[i:i+6], start=i)]
        rows.append(row)
    return InlineKeyboardMarkup(rows)

def _pack_list_text_and_buttons(packs, context_bot=None, sticker_sets=None):
    """Формирует текст и кнопки для списка паков (sync часть)."""
    lines = ["📦 *Твои стикерпаки:*\n"]
    buttons = []
    for i, p in enumerate(packs):
        ss = sticker_sets[i] if sticker_sets else None
        if ss:
            safe = p["tg_name"].replace("_", "\\_")
            lines.append(f"📦 [{p['title']}](https://t.me/addstickers/{safe}) — "
                         f"{len(ss.stickers)} шт.")
        else:
            lines.append(f"📦 {p['title']} — пуст (добавь стикер)")
        buttons.append([
            InlineKeyboardButton("✏️ Переименовать", callback_data=f"rp:{p['id']}"),
            InlineKeyboardButton("📋 Стикеры", callback_data=f"ms:{p['id']}"),
            InlineKeyboardButton("🗑 Удалить", callback_data=f"dp:{p['id']}"),
        ])
    return "\n".join(lines), buttons

# ─── Команды ──────────────────────────────────────────────────────────────────

async def post_init(application: Application) -> None:
    global BOT_USERNAME
    me = await application.bot.get_me()
    BOT_USERNAME = me.username
    logger.info("Bot username: @%s", BOT_USERNAME)

    user_commands = [
        BotCommand("start",   "🏠 Главное меню"),
        BotCommand("help",    "❓ Помощь"),
        BotCommand("invite",  "👫 Пригласите друга"),
        BotCommand("mypack",  "📦 Мои стикерпаки"),
        BotCommand("newpack", "➕ Создать стикерпак"),
    ]
    admin_commands = user_commands + [
        BotCommand("admin",     "🔧 Панель администратора"),
        BotCommand("userpacks", "👁 Стикеры пользователя"),
        BotCommand("ban",       "🚫 Забанить"),
        BotCommand("unban",     "✅ Разбанить"),
        BotCommand("stats",     "📊 Статистика"),
    ]
    await application.bot.set_my_commands(user_commands,
                                           scope=BotCommandScopeDefault())
    if ADMIN_ID:
        await application.bot.set_my_commands(
            admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update.effective_user)
    banned, reason = is_banned(update.effective_user.id)
    if banned:
        await update.message.reply_text(f"🚫 Заблокирован.\nПричина: {reason}")
        return
    await update.message.reply_text(
        "👋 Привет! Отправь *фото* или *видео* — я создам стикер или GIF.\n\n"
        "🖼 *Стикер* — обычный, без фона или с обрезкой\n"
        "🎬 *GIF* — выбирай качество\n"
        "😀 *Эмодзи* — выбирай для каждого стикера\n\n"
        "📦 /mypack — управление паками\n"
        "➕ /newpack — создать стикерпак\n"
        "❓ /help — справка",
        parse_mode="Markdown",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rembg_line = "  • 🪄 Без фона — удаление фона (rembg)\n" if REMBG_AVAILABLE else ""
    await update.message.reply_text(
        "ℹ️ *Справка*\n\n"
        "*1.* Отправь фото или видео\n"
        "*2.* Выбери: Стикер или GIF\n"
        "*3.* Для стикера — выбери обработку:\n"
        "  • 📐 Обычный — стикер как есть\n"
        "  • 🔲 Обрезка — квадрат по центру\n"
        f"{rembg_line}"
        "*4.* Выбери эмодзи для стикера\n"
        "*5.* Добавь в стикерпак\n\n"
        "*GIF — три качества:*\n"
        "  • 📱 Маленький — быстро, лёгкий\n"
        "  • 💻 Средний — баланс\n"
        "  • 🖥 Большой — HD, тяжёлый\n\n"
        "*Управление паками:*\n"
        "  • /newpack — создать пак\n"
        "  • /mypack — список, переименование, удаление\n"
        "  • 📋 Стикеры — удаление отдельных стикеров",
        parse_mode="Markdown",
    )


async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bot_un = context.bot.username
    uid = update.effective_user.id
    await update.message.reply_text(
        f"👫 *Пригласите друга*\n\nhttps://t.me/{bot_un}?start={uid}",
        parse_mode="Markdown", disable_web_page_preview=True,
    )


async def cmd_mypack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    packs = get_user_packs(user_id)
    if not packs:
        await update.message.reply_text(
            "📦 У тебя нет стикерпаков.\n"
            "Используй /newpack или отправь медиа!")
        return

    sticker_sets = []
    for p in packs:
        try:
            sticker_sets.append(await context.bot.get_sticker_set(p["tg_name"]))
        except TelegramError:
            sticker_sets.append(None)

    text, buttons = _pack_list_text_and_buttons(packs, sticker_sets=sticker_sets)
    await update.message.reply_text(
        text, parse_mode="Markdown", disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


async def cmd_newpack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update.effective_user)
    banned, reason = is_banned(update.effective_user.id)
    if banned:
        await update.message.reply_text(f"🚫 Заблокирован.\nПричина: {reason}")
        return
    context.user_data["awaiting_input"] = {"action": "newpack_name"}
    await update.message.reply_text(
        "➕ *Создание стикерпака*\n\n✏️ Введи название:",
        parse_mode="Markdown",
    )

# ─── Обработчики медиа ────────────────────────────────────────────────────────

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    register_user(user)
    banned, reason = is_banned(user.id)
    if banned:
        await update.message.reply_text(f"🚫 Заблокирован. Причина: {reason}")
        return

    _cleanup_old_media(context)
    context.user_data.pop("awaiting_input", None)

    photo = update.message.photo[-1]
    tg_file = await context.bot.get_file(photo.file_id)
    raw = io.BytesIO()
    await tg_file.download_to_memory(raw)

    key = uuid.uuid4().hex[:16]
    context.user_data[f"media:{key}"] = {"type": "photo", "data": raw.getvalue()}

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🖼 Стикер", callback_data=f"cs:{key}"),
        InlineKeyboardButton("🎬 GIF", callback_data=f"cg:{key}"),
    ]])
    await update.message.reply_text("Что создать?", reply_markup=kb)


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    register_user(user)
    banned, reason = is_banned(user.id)
    if banned:
        await update.message.reply_text(f"🚫 Заблокирован. Причина: {reason}")
        return
    if not ffmpeg_available():
        await update.message.reply_text("❌ FFmpeg не найден.")
        return

    _cleanup_old_media(context)
    context.user_data.pop("awaiting_input", None)

    media = update.message.video or update.message.animation or update.message.document
    fd, tmp = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    tg_file = await context.bot.get_file(media.file_id)
    await tg_file.download_to_drive(tmp)

    key = uuid.uuid4().hex[:16]
    context.user_data[f"media:{key}"] = {"type": "video", "path": tmp}

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🖼 Стикер", callback_data=f"cs:{key}"),
        InlineKeyboardButton("🎬 GIF", callback_data=f"cg:{key}"),
    ]])
    await update.message.reply_text("Что создать?", reply_markup=kb)

# ─── Обработчик текста ────────────────────────────────────────────────────────

async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    register_user(user)
    banned, reason = is_banned(user.id)
    if banned:
        await update.message.reply_text(f"🚫 Заблокирован. Причина: {reason}")
        return

    awaiting = context.user_data.get("awaiting_input")
    if not awaiting:
        await update.message.reply_text(
            "📸 Отправь фото или видео, чтобы создать стикер или GIF.")
        return

    text = update.message.text.strip()
    if not text or len(text) > 64:
        await update.message.reply_text("❌ Название: 1–64 символа. Попробуй ещё раз:")
        return

    action = awaiting["action"]

    if action == "new_pack_name":
        skey = awaiting["sticker_key"]
        si = context.user_data.get(f"sticker:{skey}")
        if not si:
            await update.message.reply_text("❌ Стикер не найден. Отправь медиа заново.")
            context.user_data.pop("awaiting_input", None)
            return
        pack = create_user_pack(user.id, text)
        fmt = StickerFormat.VIDEO if si["format"] == "VIDEO" else StickerFormat.STATIC
        emoji = si.get("emoji", "🎨")
        try:
            url = await add_sticker_to_pack(
                context.bot, user.id, si["file_id"],
                fmt, pack["tg_name"], pack["title"], emoji=emoji)
            safe = url.replace("_", "\\_")
            await update.message.reply_text(
                f"✅ Пак *{text}* создан!\n📦 {safe}",
                parse_mode="Markdown", disable_web_page_preview=False)
            context.user_data.pop(f"sticker:{skey}", None)
        except TelegramError as exc:
            delete_user_pack(user.id, pack["id"])
            await update.message.reply_text(f"❌ Ошибка: {exc}")
        context.user_data.pop("awaiting_input", None)
        return

    if action == "rename_pack":
        pack_id = awaiting["pack_id"]
        pack = find_user_pack(user.id, pack_id)
        if not pack:
            await update.message.reply_text("❌ Пак не найден.")
            context.user_data.pop("awaiting_input", None)
            return
        old = pack["title"]
        rename_user_pack(user.id, pack_id, text)
        try:
            await context.bot.set_sticker_set_title(name=pack["tg_name"], title=text)
        except TelegramError:
            pass
        await update.message.reply_text(
            f"✅ Переименован: *{old}* → *{text}*", parse_mode="Markdown")
        context.user_data.pop("awaiting_input", None)
        return

    if action == "newpack_name":
        create_user_pack(user.id, text)
        await update.message.reply_text(
            f"✅ Пак *{text}* создан!\n"
            f"Отправь медиа и добавь стикер в этот пак.",
            parse_mode="Markdown")
        context.user_data.pop("awaiting_input", None)
        return

    context.user_data.pop("awaiting_input", None)

# ─── Обработчик кнопок ────────────────────────────────────────────────────────

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = update.effective_user.id

    # ── cs: выбор «Стикер» ──
    if data.startswith("cs:"):
        key = data[3:]
        mi = context.user_data.get(f"media:{key}")
        if not mi:
            await query.edit_message_text("❌ Медиа не найдено. Отправь ещё раз.")
            return
        if mi["type"] == "photo":
            # Показываем варианты обработки фото
            rows = [
                [InlineKeyboardButton("📐 Обычный", callback_data=f"so:{key}:n"),
                 InlineKeyboardButton("🔲 Обрезка", callback_data=f"so:{key}:c")],
            ]
            if REMBG_AVAILABLE:
                rows.append([InlineKeyboardButton("🪄 Без фона", callback_data=f"so:{key}:b")])
            await query.edit_message_text(
                "Как обработать фото?",
                reply_markup=InlineKeyboardMarkup(rows))
        else:
            # Видео — сразу создаём стикер
            await query.edit_message_text("⏳ Создаю видео-стикер…")
            try:
                sticker_bytes = await _process(video_to_sticker, mi["path"])
                if not sticker_bytes:
                    await query.edit_message_text("❌ Не удалось создать видео-стикер.")
                    return
                buf = io.BytesIO(sticker_bytes); buf.name = "sticker.webm"
                sent = await query.message.reply_sticker(buf)
                await query.edit_message_text("✅ Стикер создан!")
                increment_stat(user_id, stickers=1)
                skey = uuid.uuid4().hex[:16]
                context.user_data[f"sticker:{skey}"] = {
                    "file_id": sent.sticker.file_id, "format": "VIDEO"}
                await query.message.reply_text(
                    "Выбери эмодзи для стикера:",
                    reply_markup=_emoji_kb(skey))
            except Exception as exc:
                logger.exception("video sticker error")
                try: await query.edit_message_text(f"❌ Ошибка: {exc}")
                except Exception: pass
            finally:
                if mi.get("path"):
                    Path(mi["path"]).unlink(missing_ok=True)
                context.user_data.pop(f"media:{key}", None)
        return

    # ── so: вариант обработки фото-стикера ──
    if data.startswith("so:"):
        parts = data[3:].split(":")
        key, opt = parts[0], parts[1]
        mi = context.user_data.get(f"media:{key}")
        if not mi:
            await query.edit_message_text("❌ Медиа не найдено.")
            return
        await query.edit_message_text("⏳ Обрабатываю…")
        try:
            img_data = mi["data"]
            if opt == "c":
                img_data = await _process(_crop_center_square, img_data)
            elif opt == "b" and REMBG_AVAILABLE:
                img_data = await _process(_remove_background, img_data)
            sticker_bytes = await _process(photo_to_sticker, img_data)
            buf = io.BytesIO(sticker_bytes); buf.name = "sticker.webp"
            sent = await query.message.reply_sticker(buf)
            await query.edit_message_text("✅ Стикер создан!")
            increment_stat(user_id, stickers=1)
            skey = uuid.uuid4().hex[:16]
            context.user_data[f"sticker:{skey}"] = {
                "file_id": sent.sticker.file_id, "format": "STATIC"}
            await query.message.reply_text(
                "Выбери эмодзи для стикера:",
                reply_markup=_emoji_kb(skey))
        except Exception as exc:
            logger.exception("photo sticker error")
            try: await query.edit_message_text(f"❌ Ошибка: {exc}")
            except Exception: pass
        finally:
            context.user_data.pop(f"media:{key}", None)
        return

    # ── em: выбор эмодзи ──
    if data.startswith("em:"):
        parts = data[3:].split(":")
        skey, idx = parts[0], int(parts[1])
        si = context.user_data.get(f"sticker:{skey}")
        if not si:
            await query.edit_message_text("❌ Стикер не найден.")
            return
        emoji = EMOJI_LIST[idx] if idx < len(EMOJI_LIST) else "🎨"
        si["emoji"] = emoji
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("📦 В стикерпак", callback_data=f"add:{skey}"),
        ]])
        await query.edit_message_text(
            f"Эмодзи: {emoji}  — Добавить стикер в пак?", reply_markup=kb)
        return

    # ── cg: выбор «GIF» — показать качества ──
    if data.startswith("cg:"):
        key = data[3:]
        mi = context.user_data.get(f"media:{key}")
        if not mi:
            await query.edit_message_text("❌ Медиа не найдено.")
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("📱 Маленький", callback_data=f"gq:{key}:s"),
            InlineKeyboardButton("💻 Средний", callback_data=f"gq:{key}:m"),
            InlineKeyboardButton("🖥 Большой", callback_data=f"gq:{key}:l"),
        ]])
        await query.edit_message_text("Выбери качество GIF:", reply_markup=kb)
        return

    # ── gq: создание GIF с выбранным качеством ──
    if data.startswith("gq:"):
        parts = data[3:].split(":")
        key, quality = parts[0], parts[1]
        mi = context.user_data.get(f"media:{key}")
        if not mi:
            await query.edit_message_text("❌ Медиа не найдено.")
            return
        preset = GIF_PRESETS.get(quality, GIF_PRESETS["m"])
        await query.edit_message_text("⏳ Создаю GIF…")
        try:
            if mi["type"] == "photo":
                gif_bytes = await _process(
                    photo_to_gif, mi["data"],
                    preset["photo_size"], preset["photo_frames"])
            else:
                gif_bytes = await _process(
                    video_to_gif, mi["path"],
                    preset["vid_size"], preset["vid_fps"], preset["vid_dur"])
            if not gif_bytes:
                await query.edit_message_text("❌ Не удалось создать GIF.")
                return
            buf = io.BytesIO(gif_bytes); buf.name = "animation.gif"
            await query.message.reply_animation(buf, caption="🎬 GIF")
            await query.edit_message_text("✅ GIF создан!")
            increment_stat(user_id, gifs=1)
        except Exception as exc:
            logger.exception("gif error")
            try: await query.edit_message_text(f"❌ Ошибка: {exc}")
            except Exception: pass
        finally:
            if mi.get("type") == "video" and mi.get("path"):
                Path(mi["path"]).unlink(missing_ok=True)
            context.user_data.pop(f"media:{key}", None)
        return

    # ── add: показать список паков ──
    if data.startswith("add:"):
        skey = data[4:]
        si = context.user_data.get(f"sticker:{skey}")
        if not si:
            await query.edit_message_text("❌ Стикер не найден.")
            return
        packs = get_user_packs(user_id)
        buttons = [[InlineKeyboardButton(f"📦 {p['title']}",
                     callback_data=f"tp:{skey}:{p['id']}")] for p in packs]
        buttons.append([InlineKeyboardButton(
            "➕ Создать новый пак", callback_data=f"np:{skey}")])
        await query.edit_message_text(
            "Выбери стикерпак:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    # ── tp: добавить в конкретный пак ──
    if data.startswith("tp:"):
        parts = data[3:].split(":", 1)
        skey, pack_id = parts[0], int(parts[1])
        si = context.user_data.get(f"sticker:{skey}")
        if not si:
            await query.edit_message_text("❌ Стикер не найден.")
            return
        pack = find_user_pack(user_id, pack_id)
        if not pack:
            packs = get_user_packs(user_id)
            buttons = [[InlineKeyboardButton(f"📦 {p['title']}",
                         callback_data=f"tp:{skey}:{p['id']}")] for p in packs]
            buttons.append([InlineKeyboardButton(
                "➕ Создать новый", callback_data=f"np:{skey}")])
            await query.edit_message_text(
                "⚠️ Пак не найден. Выбери другой:",
                reply_markup=InlineKeyboardMarkup(buttons))
            return
        fmt = StickerFormat.VIDEO if si["format"] == "VIDEO" else StickerFormat.STATIC
        emoji = si.get("emoji", "🎨")
        try:
            url = await add_sticker_to_pack(
                context.bot, user_id, si["file_id"],
                fmt, pack["tg_name"], pack["title"], emoji=emoji)
            safe = url.replace("_", "\\_")
            await query.edit_message_text(
                f"✅ Добавлен в *{pack['title']}*!\n📦 {safe}",
                parse_mode="Markdown", disable_web_page_preview=False)
            context.user_data.pop(f"sticker:{skey}", None)
        except TelegramError as exc:
            await query.edit_message_text(f"❌ Ошибка: {exc}")
        return

    # ── np: новый пак — запросить название ──
    if data.startswith("np:"):
        skey = data[3:]
        if not context.user_data.get(f"sticker:{skey}"):
            await query.edit_message_text("❌ Стикер не найден.")
            return
        context.user_data["awaiting_input"] = {
            "action": "new_pack_name", "sticker_key": skey}
        await query.edit_message_text("✏️ Введи название для нового пака:")
        return

    # ── ms: управление стикерами в паке ──
    if data.startswith("ms:"):
        pack_id = int(data[3:])
        pack = find_user_pack(user_id, pack_id)
        if not pack:
            await query.edit_message_text("❌ Пак не найден.")
            return
        try:
            ss = await context.bot.get_sticker_set(pack["tg_name"])
        except TelegramError:
            await query.edit_message_text(
                "Пак пуст. Сначала добавь стикер!",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("◀️ Назад", callback_data="mp:back")]]))
            return
        if not ss.stickers:
            await query.edit_message_text(
                "Пак пуст.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("◀️ Назад", callback_data="mp:back")]]))
            return
        # сохраняем file_id стикеров для удаления
        for i, s in enumerate(ss.stickers):
            context.user_data[f"sdel:{pack_id}:{i}"] = s.file_id
        buttons = []
        for i, s in enumerate(ss.stickers):
            e = s.emoji or "🎨"
            buttons.append([InlineKeyboardButton(
                f"🗑 {e} Стикер #{i+1}", callback_data=f"ds:{pack_id}:{i}")])
        buttons.append([InlineKeyboardButton("◀️ Назад", callback_data="mp:back")])
        await query.edit_message_text(
            f"📋 *{pack['title']}* — {len(ss.stickers)} шт.\n"
            f"Нажми чтобы удалить стикер:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons))
        return

    # ── ds: подтверждение удаления стикера ──
    if data.startswith("ds:"):
        parts = data[3:].split(":")
        pack_id, idx = int(parts[0]), int(parts[1])
        pack = find_user_pack(user_id, pack_id)
        if not pack:
            await query.edit_message_text("❌ Пак не найден.")
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Да, удалить",
                                   callback_data=f"dsc:{pack_id}:{idx}")],
            [InlineKeyboardButton("❌ Отмена",
                                   callback_data=f"ms:{pack_id}")],
        ])
        await query.edit_message_text(
            f"Удалить стикер #{idx+1} из *{pack['title']}*?",
            parse_mode="Markdown", reply_markup=kb)
        return

    # ── dsc: удаление стикера подтверждено ──
    if data.startswith("dsc:"):
        parts = data[4:].split(":")
        pack_id, idx = int(parts[0]), int(parts[1])
        file_id = context.user_data.get(f"sdel:{pack_id}:{idx}")
        if not file_id:
            await query.edit_message_text("❌ Стикер не найден.")
            return
        try:
            await context.bot.delete_sticker_from_set(sticker=file_id)
            await query.edit_message_text("✅ Стикер удалён!")
        except TelegramError as exc:
            await query.edit_message_text(f"❌ Ошибка: {exc}")
        # очищаем кеш
        keys = [k for k in context.user_data if k.startswith(f"sdel:{pack_id}:")]
        for k in keys:
            context.user_data.pop(k, None)
        return

    # ── dp: удалить пак — подтверждение ──
    if data.startswith("dp:"):
        pack_id = int(data[3:])
        pack = find_user_pack(user_id, pack_id)
        if not pack:
            await query.edit_message_text("❌ Пак не найден.")
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Да, удалить",
                                   callback_data=f"dpy:{pack_id}")],
            [InlineKeyboardButton("❌ Отмена", callback_data="mp:back")],
        ])
        await query.edit_message_text(
            f"Удалить пак *{pack['title']}*?\n⚠️ Нельзя отменить!",
            parse_mode="Markdown", reply_markup=kb)
        return

    # ── dpy: удалить пак подтверждено ──
    if data.startswith("dpy:"):
        pack_id = int(data[4:])
        pack = delete_user_pack(user_id, pack_id)
        if not pack:
            await query.edit_message_text("❌ Пак не найден.")
            return
        try:
            await context.bot.delete_sticker_set(name=pack["tg_name"])
        except TelegramError:
            pass
        await query.edit_message_text(
            f"🗑 Пак *{pack['title']}* удалён.", parse_mode="Markdown")
        return

    # ── rp: переименовать пак ──
    if data.startswith("rp:"):
        pack_id = int(data[3:])
        pack = find_user_pack(user_id, pack_id)
        if not pack:
            await query.edit_message_text("❌ Пак не найден.")
            return
        context.user_data["awaiting_input"] = {
            "action": "rename_pack", "pack_id": pack_id}
        await query.edit_message_text(
            f"✏️ Новое название для *{pack['title']}*:",
            parse_mode="Markdown")
        return

    # ── mp:back — назад к списку паков ──
    if data == "mp:back":
        packs = get_user_packs(user_id)
        if not packs:
            await query.edit_message_text("📦 Нет стикерпаков.")
            return
        sticker_sets = []
        for p in packs:
            try:
                sticker_sets.append(await context.bot.get_sticker_set(p["tg_name"]))
            except TelegramError:
                sticker_sets.append(None)
        text, buttons = _pack_list_text_and_buttons(packs, sticker_sets=sticker_sets)
        await query.edit_message_text(
            text, parse_mode="Markdown", disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)
        return

    # ── Админ ──
    if data == "admin:users":
        if update.effective_user.id != ADMIN_ID: return
        d = load_data()
        users = list(d["users"].values())
        if not users:
            await query.edit_message_text("Нет пользователей.", reply_markup=_back_kb())
            return
        lines = []
        buttons = []
        for u in users[-20:]:
            ic = "🚫" if u["banned"] else "✅"
            un = f" @{u['username']}" if u["username"] else ""
            pcount = len(u.get('packs', []))
            lines.append(f"{ic} {u['first_name']}{un} | {u['id']} | "
                         f"🖼{u['stickers_created']} 📦{pcount}")
            if pcount > 0:
                buttons.append([InlineKeyboardButton(
                    f"📦 {u['first_name']}{un} — паки",
                    callback_data=f"admin:up:{u['id']}")])
        buttons.append([InlineKeyboardButton("◀️ Назад", callback_data="admin:back")])
        await query.edit_message_text(
            "👥 *Пользователи:*\n\n" + "\n".join(lines),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data == "admin:stats":
        if update.effective_user.id != ADMIN_ID: return
        d = load_data()
        s = d["stats"]
        tp = sum(len(u.get("packs", [])) for u in d["users"].values())
        bc = sum(1 for u in d["users"].values() if u["banned"])
        await query.edit_message_text(
            f"📊 *Статистика*\n\n"
            f"👥 Пользователей: {len(d['users'])}\n"
            f"🚫 Забанено: {bc}\n📦 Паков: {tp}\n"
            f"🖼 Стикеров: {s['total_stickers']}\n🎬 GIF: {s['total_gifs']}",
            parse_mode="Markdown", reply_markup=_back_kb())
        return

    if data == "admin:banned":
        if update.effective_user.id != ADMIN_ID: return
        d = load_data()
        bl = [u for u in d["users"].values() if u["banned"]]
        if not bl:
            await query.edit_message_text("Нет забаненных.", reply_markup=_back_kb())
            return
        lines = [f"🚫 {u['first_name']} | {u['id']}\n   {u['ban_reason']}" for u in bl]
        await query.edit_message_text(
            "🚫 *Забаненные:*\n\n" + "\n\n".join(lines),
            parse_mode="Markdown", reply_markup=_back_kb())
        return

    if data.startswith("admin:up:"):
        if update.effective_user.id != ADMIN_ID: return
        tid = int(data[len("admin:up:"):])
        d = load_data()
        user_info = d["users"].get(str(tid))
        if not user_info:
            await query.edit_message_text("❌ Пользователь не найден.",
                                           reply_markup=_back_kb())
            return
        packs = user_info.get("packs", [])
        if not packs:
            await query.edit_message_text(
                f"📦 У {user_info.get('first_name','?')} нет паков.",
                reply_markup=_back_kb())
            return
        name = user_info.get("first_name", "?")
        un = f" @{user_info['username']}" if user_info.get("username") else ""
        await query.edit_message_text(
            f"📦 Паки *{name}*{un} (`{tid}`):\nОтправляю стикеры…",
            parse_mode="Markdown")
        for p in packs:
            try:
                ss = await context.bot.get_sticker_set(p["tg_name"])
            except TelegramError:
                await query.message.reply_text(
                    f"📦 *{p['title']}* — пуст",
                    parse_mode="Markdown")
                continue
            safe = p["tg_name"].replace("_", "\\_")
            await query.message.reply_text(
                f"📦 *{p['title']}* — {len(ss.stickers)} шт.\n"
                f"🔗 [Открыть](https://t.me/addstickers/{safe})",
                parse_mode="Markdown", disable_web_page_preview=True)
            for s in ss.stickers:
                try:
                    await query.message.reply_sticker(s.file_id)
                except TelegramError:
                    pass
        await query.message.reply_text(
            "🔧 *Админ-панель*", parse_mode="Markdown", reply_markup=_admin_kb())
        return

    if data == "admin:back":
        if update.effective_user.id != ADMIN_ID: return
        await query.edit_message_text(
            "🔧 *Админ-панель*", parse_mode="Markdown", reply_markup=_admin_kb())
        return

# ─── Клавиатуры ───────────────────────────────────────────────────────────────

def _admin_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Статистика", callback_data="admin:stats")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="admin:users")],
        [InlineKeyboardButton("🚫 Забаненные", callback_data="admin:banned")],
    ])

def _back_kb():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("◀️ Назад", callback_data="admin:back")]])

# ─── Админ команды ────────────────────────────────────────────────────────────

@admin_only
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🔧 *Админ-панель*", parse_mode="Markdown", reply_markup=_admin_kb())

@admin_only
async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args
    if not args:
        await update.message.reply_text("Использование: /ban <user\\_id> [причина]",
                                         parse_mode="Markdown")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await update.message.reply_text("❌ ID — число.")
        return
    reason = " ".join(args[1:]) or "Без причины"
    data = load_data()
    uid = str(tid)
    if uid not in data["users"]:
        data["users"][uid] = {
            "id": tid, "first_name": "?", "username": "",
            "first_seen": "—", "last_seen": "—",
            "stickers_created": 0, "gifs_created": 0,
            "banned": False, "ban_reason": "",
            "packs": [], "next_pack_id": 0,
        }
    data["users"][uid]["banned"] = True
    data["users"][uid]["ban_reason"] = reason
    save_data(data)
    await update.message.reply_text(f"🚫 {tid} забанен. Причина: {reason}")
    try:
        await context.bot.send_message(tid, f"🚫 Заблокирован.\nПричина: {reason}")
    except Exception: pass

@admin_only
async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args
    if not args:
        await update.message.reply_text("Использование: /unban <user\\_id>",
                                         parse_mode="Markdown")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await update.message.reply_text("❌ ID — число.")
        return
    data = load_data()
    uid = str(tid)
    if uid not in data["users"] or not data["users"][uid].get("banned"):
        await update.message.reply_text("Не забанен.")
        return
    data["users"][uid]["banned"] = False
    data["users"][uid]["ban_reason"] = ""
    save_data(data)
    await update.message.reply_text(f"✅ {tid} разбанен.")
    try:
        await context.bot.send_message(tid, "✅ Разблокирован.")
    except Exception: pass

@admin_only
async def cmd_userpacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args
    if not args:
        await update.message.reply_text(
            "Использование: /userpacks <user\\_id>", parse_mode="Markdown")
        return
    try:
        tid = int(args[0])
    except ValueError:
        await update.message.reply_text("❌ ID — число.")
        return
    data = load_data()
    uid = str(tid)
    user_info = data["users"].get(uid)
    if not user_info:
        await update.message.reply_text("❌ Пользователь не найден.")
        return
    packs = user_info.get("packs", [])
    if not packs:
        name = user_info.get("first_name", "?")
        await update.message.reply_text(f"📦 У {name} ({tid}) нет стикерпаков.")
        return
    name = user_info.get("first_name", "?")
    un = f" @{user_info['username']}" if user_info.get("username") else ""
    await update.message.reply_text(
        f"📦 Стикерпаки *{name}*{un} (`{tid}`):",
        parse_mode="Markdown")
    for p in packs:
        try:
            ss = await context.bot.get_sticker_set(p["tg_name"])
        except TelegramError:
            await update.message.reply_text(
                f"📦 *{p['title']}* — пуст (не создан в Telegram)",
                parse_mode="Markdown")
            continue
        safe = p["tg_name"].replace("_", "\\_")
        await update.message.reply_text(
            f"📦 *{p['title']}* — {len(ss.stickers)} шт.\n"
            f"🔗 [Открыть](https://t.me/addstickers/{safe})",
            parse_mode="Markdown", disable_web_page_preview=True)
        for s in ss.stickers:
            try:
                await update.message.reply_sticker(s.file_id)
            except TelegramError:
                pass

@admin_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    s = data["stats"]
    tp = sum(len(u.get("packs", [])) for u in data["users"].values())
    bc = sum(1 for u in data["users"].values() if u["banned"])
    await update.message.reply_text(
        f"📊 *Статистика*\n\n"
        f"👥 Пользователей: {len(data['users'])}\n🚫 Забанено: {bc}\n"
        f"📦 Паков: {tp}\n🖼 Стикеров: {s['total_stickers']}\n"
        f"🎬 GIF: {s['total_gifs']}", parse_mode="Markdown")

# ─── Keep-alive ───────────────────────────────────────────────────────────────

class _PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
    def do_HEAD(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass

def _start_ping_server():
    port = int(os.environ.get("PORT", 8080))
    HTTPServer(("0.0.0.0", port), _PingHandler).serve_forever()

# ─── Запуск ───────────────────────────────────────────────────────────────────

def main() -> None:
    global _processing_sem
    if not BOT_TOKEN:
        raise SystemExit("❌ BOT_TOKEN не задан!")
    # BOT_USERNAME заполняется автоматически в post_init через get_me()

    _processing_sem = asyncio.Semaphore(MAX_CONCURRENT)

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("help",    cmd_help))
    app.add_handler(CommandHandler("mypack",  cmd_mypack))
    app.add_handler(CommandHandler("newpack", cmd_newpack))
    app.add_handler(CommandHandler("invite",  cmd_invite))
    app.add_handler(CommandHandler("admin",   cmd_admin))
    app.add_handler(CommandHandler("ban",     cmd_ban))
    app.add_handler(CommandHandler("unban",     cmd_unban))
    app.add_handler(CommandHandler("userpacks", cmd_userpacks))
    app.add_handler(CommandHandler("stats",     cmd_stats))

    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.ANIMATION | filters.Document.VIDEO, handle_video))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, handle_text_input))
    app.add_handler(CallbackQueryHandler(handle_callback))

    Thread(target=_start_ping_server, daemon=True).start()
    logger.info("Бот запущен.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    import asyncio as _aio
    _aio.set_event_loop(_aio.new_event_loop())
    main()
