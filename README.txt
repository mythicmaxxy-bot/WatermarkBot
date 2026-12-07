BOTKEEP BATCH WATERMARK + TELEGRAM THUMBNAIL BOT

TARGET PLAN (from user's screenshot): 512 MB RAM, 0.5 shared vCore, 1 GB storage.
This is a conservative configuration, not a guarantee that a shared VPS cannot crash.

FEATURES
- Owner-only private Telegram bot.
- Set one watermark image with /setlogo.
- Set one cover image for the current batch with /setcover.
- Start a batch and choose its first episode number: /batch 294
- Send multiple videos/documents; the bot stores only Telegram message IDs in its queue.
- Finish collection with /finishbatch.
- Processes videos sequentially: download one -> watermark -> create episode-numbered JPEG thumbnail -> upload -> delete temporary files -> next video.
- The cover is used as Telegram's video thumbnail, NOT inserted into the video itself.
- Thumbnail labels are generated as EPISODE 294, EPISODE 295, etc.
- Queue metadata is saved in data/batch.json. Cover/logo/settings persist in data/.
- Pause/resume/status/cancel commands.

BOTKEEP ENVIRONMENT VARIABLES
Set these in Botkeep -> Application -> Environment (do not paste secrets into public files):
API_ID       Telegram API ID from https://my.telegram.org
API_HASH     Telegram API Hash
BOT_TOKEN    NEW token generated using @BotFather after revoking the exposed token
OWNER_ID     Your numeric Telegram user ID
See .env.example for the variable names. The bot reads these from the environment.

INSTALL
pip install -r requirements.txt

START
python bot.py

COMMANDS
/start
/id
/setlogo        (reply to watermark image)
/setcover       (reply to cover image)
/deletecover
/batch 294      (start collecting from Episode 294)
/finishbatch    (seal queue and process in order)
/status
/pause          (current video finishes, then pauses)
/resume
/cancel         (skip remaining items after current item; collection cancels immediately)
/position bottom_right
/size 180
/opacity 0.8
/settings

WORKFLOW
1. Set watermark: send logo image, reply /setlogo.
2. Set batch cover: send cover image, reply /setcover.
3. Start: /batch 294 (replace 294 with desired first episode).
4. Send multiple video files in order. Wait for each bot "Queued video N" confirmation.
5. Send /finishbatch.
6. Bot processes the queued Telegram messages sequentially. Episode number increments from the start number.
7. When completed, /setcover can replace the cover for the next batch; start next batch with a new /batch number.

RESOURCE SAFETY
- One video at a time; no parallel downloads or encodes.
- Maximum input size: 80 MB per video.
- Maximum resolution: 1920x1080.
- Maximum queue length: 60 videos (only message IDs are stored in memory/disk, not video bytes).
- Requires at least max(220 MB, 3x input size) free disk before processing.
- FFmpeg uses one thread and ultrafast preset, CRF 20. This favors lower CPU time; output size/quality can vary and output may be larger than input.
- Temporary files are deleted after each video.
- Telegram's thumbnail API constraints apply; JPEG thumbnail is created at 320x180.
- The episode number is rendered in English as EPISODE NNN to ensure font availability. To render Tamil words, install a Tamil font (e.g. Noto Sans Tamil) and update the font path in bot.py.

IMPORTANT LIMITATIONS
- Botkeep must provide ffmpeg AND ffprobe binaries in PATH. If unavailable, ask Botkeep support whether FFmpeg can be enabled. Python package installation alone does not install FFmpeg.
- Bot API/hosting upload size and time limits may vary. Test with a small clip first.
- The bot must remain running while collecting/processing. A host restart may interrupt a current video. Queue state is persisted, but automatic recovery/retry of a partially processed video is not guaranteed; check /status after restart.
- A 512 MB / 0.5 vCore shared plan is very limited. 1080p video processing may be slow or be killed by host resource limits. For long or larger files, use a larger VPS or process locally.
- SECURITY: The previously shared BOT_TOKEN must be revoked immediately in @BotFather using /revoke, then generate a new token. Do not put real credentials in ZIP files, source code, screenshots, or chats. Update Botkeep environment variables with the new token. Consider creating a new Telegram API application at https://my.telegram.org and replacing API_ID/API_HASH too, since the API_HASH was also shared.
