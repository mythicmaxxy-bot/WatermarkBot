import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pyrogram import Client, filters
from pyrogram.types import Message

# Credentials must be configured as Botkeep environment variables.
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")

# Conservative limits for the 512 MB RAM / 0.5 vCore / 1 GB storage plan.
MAX_VIDEO_BYTES = 80 * 1024 * 1024       # 80 MB per video
MIN_FREE_DISK_BYTES = 220 * 1024 * 1024  # keep disk headroom
MAX_QUEUE_ITEMS = 60
MAX_WIDTH = 1920
MAX_HEIGHT = 1080

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
LOGO_PATH = DATA_DIR / "watermark.png"
COVER_PATH = DATA_DIR / "cover.png"
SETTINGS_PATH = DATA_DIR / "settings.json"
BATCH_PATH = DATA_DIR / "batch.json"

DEFAULT_SETTINGS = {"position": "bottom_right", "size": 180, "opacity": 0.80}
POSITIONS = {
    "top_left": "20:20",
    "top_right": "W-w-20:20",
    "center": "(W-w)/2:(H-h)/2",
    "bottom_left": "20:H-h-20",
    "bottom_right": "W-w-20:H-h-20",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("batch-watermark-bot")

if not (API_ID and API_HASH and BOT_TOKEN and OWNER_ID):
    raise SystemExit("Set API_ID, API_HASH, BOT_TOKEN and OWNER_ID in Botkeep Environment.")

app = Client("batch_watermark_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)
state_lock = asyncio.Lock()
processing_lock = asyncio.Lock()
pause_event = asyncio.Event()
pause_event.set()
stop_event = asyncio.Event()
worker_task = None


def is_owner(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id == OWNER_ID)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, value):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def get_settings():
    data = DEFAULT_SETTINGS.copy()
    data.update(load_json(SETTINGS_PATH, {}))
    if data.get("position") not in POSITIONS:
        data["position"] = DEFAULT_SETTINGS["position"]
    return data


def get_batch():
    return load_json(BATCH_PATH, {"active": False, "chat_id": None, "start_episode": 1, "items": [], "next_index": 0, "status": "idle"})


def set_batch(batch):
    save_json(BATCH_PATH, batch)


def media_details(message: Message):
    if message.video:
        return int(message.video.file_size or 0), message.video.file_name or "video.mp4"
    if message.document and (message.document.mime_type or "").startswith("video/"):
        return int(message.document.file_size or 0), message.document.file_name or "video.mp4"
    return 0, "video.mp4"


def probe_resolution(path: Path):
    result = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)],
        capture_output=True, text=True, timeout=20
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("FFprobe could not read this video.")
    w, h = result.stdout.strip().split("x")[:2]
    return int(w), int(h)


async def add_watermark(input_path: Path, output_path: Path, settings: dict):
    pos = POSITIONS[settings["position"]]
    size = int(settings["size"])
    opacity = float(settings["opacity"])
    graph = f"[1:v]scale={size}:-1,format=rgba,colorchannelmixer=aa={opacity}[wm];[0:v][wm]overlay={pos}:format=auto[v]"
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "1", "-filter_complex_threads", "1",
        "-i", str(input_path), "-i", str(LOGO_PATH),
        "-filter_complex", graph,
        "-map", "[v]", "-map", "0:a?", "-map_metadata", "0",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
        "-threads", "1", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(output_path)
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(stderr.decode("utf-8", errors="ignore")[-1800:] or "FFmpeg failed.")


def make_episode_thumbnail(episode: int, output_path: Path):
    # Telegram video thumbnail: JPEG, 320x180, kept comfortably below 200 KB.
    with Image.open(COVER_PATH) as source:
        image = source.convert("RGB")
        target_ratio = 16 / 9
        ratio = image.width / image.height
        if ratio > target_ratio:
            new_w = int(image.height * target_ratio)
            left = (image.width - new_w) // 2
            image = image.crop((left, 0, left + new_w, image.height))
        else:
            new_h = int(image.width / target_ratio)
            top = (image.height - new_h) // 2
            image = image.crop((0, top, image.width, top + new_h))
        image = image.resize((320, 180), Image.Resampling.LANCZOS)

    draw = ImageDraw.Draw(image)
    label = f"EPISODE {episode:02d}"
    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    font = ImageFont.load_default()
    for candidate in font_candidates:
        if Path(candidate).exists():
            font = ImageFont.truetype(candidate, 25)
            break
    bbox = draw.textbbox((0, 0), label, font=font, stroke_width=1)
    text_w = bbox[2] - bbox[0]
    x = max(8, 320 - text_w - 12)
    y = 8
    draw.rounded_rectangle((x - 7, y - 4, min(316, x + text_w + 7), y + 34), radius=5, fill=(0, 0, 0))
    draw.text((x, y), label, font=font, fill=(255, 255, 255), stroke_width=1, stroke_fill=(0, 0, 0))
    image.save(output_path, "JPEG", quality=88, optimize=True)


async def process_batch(chat_id: int):
    global worker_task
    async with processing_lock:
        batch = get_batch()
        batch["status"] = "processing"
        set_batch(batch)
        try:
            while batch["next_index"] < len(batch["items"]):
                await pause_event.wait()
                if stop_event.is_set():
                    break
                item = batch["items"][batch["next_index"]]
                episode = int(batch["start_episode"]) + int(batch["next_index"])
                source_message_id = int(item["message_id"])
                status_msg = await app.send_message(chat_id, f"Episode {episode}: downloading video {batch['next_index'] + 1}/{len(batch['items'])}...")
                try:
                    message = await app.get_messages(chat_id, source_message_id)
                    size, filename = media_details(message)
                    if not size:
                        raise RuntimeError("The queued Telegram message is no longer a video/document.")
                    if size > MAX_VIDEO_BYTES:
                        raise RuntimeError(f"Video exceeds the {MAX_VIDEO_BYTES // (1024*1024)} MB limit.")
                    free = shutil.disk_usage(BASE_DIR).free
                    if free < max(MIN_FREE_DISK_BYTES, size * 3):
                        raise RuntimeError("Not enough free disk space for safe processing.")

                    with tempfile.TemporaryDirectory(prefix="batchjob_", dir=str(DATA_DIR)) as temp:
                        folder = Path(temp)
                        suffix = Path(filename).suffix or ".mp4"
                        input_path = folder / ("input" + suffix)
                        output_path = folder / "watermarked.mp4"
                        thumb_path = folder / "episode_thumb.jpg"

                        await status_msg.edit_text(f"Episode {episode}: downloading...")
                        downloaded = await app.download_media(message, file_name=str(input_path))
                        if not downloaded:
                            raise RuntimeError("Telegram download failed.")
                        input_path = Path(downloaded)
                        width, height = probe_resolution(input_path)
                        if width > MAX_WIDTH or height > MAX_HEIGHT:
                            raise RuntimeError("For VPS safety, maximum accepted resolution is 1080p.")

                        await status_msg.edit_text(f"Episode {episode}: adding watermark...")
                        await add_watermark(input_path, output_path, get_settings())
                        make_episode_thumbnail(episode, thumb_path)

                        await status_msg.edit_text(f"Episode {episode}: uploading...")
                        await app.send_video(
                            chat_id=chat_id,
                            video=str(output_path),
                            thumb=str(thumb_path),
                            caption=f"Episode {episode}",
                            supports_streaming=True
                        )

                    batch = get_batch()
                    batch["next_index"] += 1
                    batch["status"] = "processing"
                    set_batch(batch)
                    await status_msg.edit_text(f"Episode {episode}: completed and temporary files deleted.")
                except Exception as exc:
                    log.exception("Batch item failed: episode %s", episode)
                    batch = get_batch()
                    batch["next_index"] += 1  # continue to the next item; failed item is reported
                    set_batch(batch)
                    await status_msg.edit_text(f"Episode {episode}: FAILED\n{str(exc)[:900]}\nMoving to next video.")

                batch = get_batch()

            batch = get_batch()
            if stop_event.is_set():
                batch["status"] = "cancelled"
                batch["active"] = False
                await app.send_message(chat_id, "Batch cancelled. Remaining videos were not processed.")
            else:
                batch["status"] = "completed"
                batch["active"] = False
                await app.send_message(chat_id, f"Batch finished. Processed {batch['next_index']} of {len(batch['items'])} videos. You can now set a new cover and start another batch.")
            set_batch(batch)
        finally:
            stop_event.clear()
            worker_task = None


@app.on_message(filters.private & filters.command("start"))
async def start_cmd(client, message: Message):
    if not is_owner(message):
        return await message.reply_text("This bot is private.")
    await message.reply_text(
        "Batch Watermark Bot ready.\n\n"
        "/setlogo - reply to watermark image\n"
        "/setcover - reply to batch cover image\n"
        "/batch 294 - start collecting videos from Episode 294\n"
        "/finishbatch - finish collecting and process sequentially\n"
        "/status - batch status\n/pause - pause between videos\n/resume - continue\n/cancel - cancel remaining queue\n\n"
        "Settings: /position bottom_right, /size 180, /opacity 0.8, /settings"
    )


@app.on_message(filters.private & filters.command("id"))
async def id_cmd(client, message: Message):
    if message.from_user:
        await message.reply_text(f"Your Telegram ID: {message.from_user.id}")


@app.on_message(filters.private & filters.command("setlogo"))
async def setlogo_cmd(client, message: Message):
    if not is_owner(message): return
    target = message.reply_to_message
    if not target or not (target.photo or target.document):
        return await message.reply_text("Send your watermark image, then reply to it with /setlogo.")
    downloaded = await client.download_media(target, file_name=str(LOGO_PATH))
    if downloaded:
        await message.reply_text("Watermark logo saved.")
    else:
        await message.reply_text("Could not download logo.")


@app.on_message(filters.private & filters.command("setcover"))
async def setcover_cmd(client, message: Message):
    if not is_owner(message): return
    target = message.reply_to_message
    if not target or not (target.photo or target.document):
        return await message.reply_text("Send the batch cover image, then reply to it with /setcover.")
    downloaded = await client.download_media(target, file_name=str(COVER_PATH))
    if downloaded:
        await message.reply_text("Batch cover saved. This cover will be used for every video in the next batch.")
    else:
        await message.reply_text("Could not download cover.")


@app.on_message(filters.private & filters.command("deletecover"))
async def deletecover_cmd(client, message: Message):
    if not is_owner(message): return
    COVER_PATH.unlink(missing_ok=True)
    await message.reply_text("Cover deleted.")


@app.on_message(filters.private & filters.command("batch"))
async def batch_cmd(client, message: Message):
    if not is_owner(message): return
    if not COVER_PATH.exists() or not LOGO_PATH.exists():
        return await message.reply_text("Set both images first: /setcover and /setlogo.")
    parts = (message.text or "").split(maxsplit=1)
    try:
        start_episode = int(parts[1])
        if start_episode < 1: raise ValueError
    except (IndexError, ValueError):
        return await message.reply_text("Usage: /batch 294")
    async with state_lock:
        current = get_batch()
        if current.get("status") in ("collecting", "processing", "paused"):
            return await message.reply_text("A batch is already active. Use /status or /finishbatch.")
        batch = {"active": True, "chat_id": message.chat.id, "start_episode": start_episode, "items": [], "next_index": 0, "status": "collecting"}
        set_batch(batch)
    await message.reply_text(f"Batch opened. Starting episode: {start_episode}. Now send multiple videos. When finished sending, use /finishbatch.")


@app.on_message(filters.private & (filters.video | filters.document))
async def collect_video(client, message: Message):
    if not is_owner(message): return
    size, filename = media_details(message)
    if not size: return
    batch = get_batch()
    if batch.get("status") != "collecting" or batch.get("chat_id") != message.chat.id:
        return await message.reply_text("No batch is collecting. Set cover/logo and start with /batch 1.")
    if size > MAX_VIDEO_BYTES:
        return await message.reply_text(f"This video is over the {MAX_VIDEO_BYTES // (1024*1024)} MB limit and was not queued.")
    if len(batch["items"]) >= MAX_QUEUE_ITEMS:
        return await message.reply_text(f"Queue limit is {MAX_QUEUE_ITEMS} videos per batch. Finish this batch first.")
    batch["items"].append({"message_id": message.id, "file_name": filename, "size": size})
    set_batch(batch)
    await message.reply_text(f"Queued video {len(batch['items'])}. Episode will be {int(batch['start_episode']) + len(batch['items']) - 1}.")


@app.on_message(filters.private & filters.command("finishbatch"))
async def finishbatch_cmd(client, message: Message):
    global worker_task
    if not is_owner(message): return
    batch = get_batch()
    if batch.get("status") != "collecting":
        return await message.reply_text("No batch is currently collecting videos.")
    if not batch.get("items"):
        batch["status"] = "completed"
        batch["active"] = False
        set_batch(batch)
        return await message.reply_text("No videos were added to this batch.")
    batch["status"] = "processing"
    set_batch(batch)
    if worker_task and not worker_task.done():
        return await message.reply_text("Batch worker is already running.")
    worker_task = asyncio.create_task(process_batch(message.chat.id))
    await message.reply_text(f"Batch sealed: {len(batch['items'])} videos. Processing one by one.")


@app.on_message(filters.private & filters.command("status"))
async def status_cmd(client, message: Message):
    if not is_owner(message): return
    b = get_batch()
    total = len(b.get("items", []))
    done = int(b.get("next_index", 0))
    await message.reply_text(f"Batch status: {b.get('status', 'idle')}\nStart episode: {b.get('start_episode', 1)}\nQueued: {total}\nFinished/Skipped: {done}\nRemaining: {max(0, total-done)}")


@app.on_message(filters.private & filters.command("pause"))
async def pause_cmd(client, message: Message):
    if not is_owner(message): return
    pause_event.clear()
    await message.reply_text("Pause requested. Current video will finish; the bot will pause before the next video.")


@app.on_message(filters.private & filters.command("resume"))
async def resume_cmd(client, message: Message):
    if not is_owner(message): return
    pause_event.set()
    b = get_batch()
    if b.get("status") == "paused" and b.get("items"):
        b["status"] = "processing"
        set_batch(b)
        global worker_task
        if not worker_task or worker_task.done():
            worker_task = asyncio.create_task(process_batch(message.chat.id))
    await message.reply_text("Resume signal sent.")


@app.on_message(filters.private & filters.command("cancel"))
async def cancel_cmd(client, message: Message):
    if not is_owner(message): return
    stop_event.set()
    pause_event.set()
    b = get_batch()
    if b.get("status") == "collecting":
        b["status"] = "cancelled"
        b["active"] = False
        set_batch(b)
        await message.reply_text("Batch collection cancelled.")
    else:
        await message.reply_text("Cancellation requested. The current video may finish first; remaining videos will be skipped.")


@app.on_message(filters.private & filters.command("position"))
async def position_cmd(client, message: Message):
    if not is_owner(message): return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or parts[1].lower() not in POSITIONS:
        return await message.reply_text("Use /position top_left, top_right, center, bottom_left or bottom_right")
    s = get_settings(); s["position"] = parts[1].lower(); save_json(SETTINGS_PATH, s)
    await message.reply_text(f"Watermark position: {s['position']}")


@app.on_message(filters.private & filters.command("size"))
async def size_cmd(client, message: Message):
    if not is_owner(message): return
    try:
        v = int((message.text or "").split(maxsplit=1)[1])
        if not 40 <= v <= 500: raise ValueError
    except (IndexError, ValueError):
        return await message.reply_text("Use /size 180 (40-500 px)")
    s = get_settings(); s["size"] = v; save_json(SETTINGS_PATH, s)
    await message.reply_text(f"Watermark width: {v}px")


@app.on_message(filters.private & filters.command("opacity"))
async def opacity_cmd(client, message: Message):
    if not is_owner(message): return
    try:
        v = float((message.text or "").split(maxsplit=1)[1])
        if not 0.1 <= v <= 1.0: raise ValueError
    except (IndexError, ValueError):
        return await message.reply_text("Use /opacity 0.8 (0.1-1.0)")
    s = get_settings(); s["opacity"] = v; save_json(SETTINGS_PATH, s)
    await message.reply_text(f"Watermark opacity: {v}")


@app.on_message(filters.private & filters.command("settings"))
async def settings_cmd(client, message: Message):
    if not is_owner(message): return
    s = get_settings()
    await message.reply_text(f"Position: {s['position']}\nSize: {s['size']}px\nOpacity: {s['opacity']}\nLogo: {'set' if LOGO_PATH.exists() else 'missing'}\nCover: {'set' if COVER_PATH.exists() else 'missing'}\nMax video: 80 MB\nQueue max: {MAX_QUEUE_ITEMS}")


if __name__ == "__main__":
    if not shutil.which(FFMPEG) or not shutil.which(FFPROBE):
        raise SystemExit("FFmpeg and FFprobe must be available in PATH on this hosting plan.")
    app.run()
