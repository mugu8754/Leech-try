# Folder Telegram Uploader

Ubuntu-ready folder watcher that uploads finished media files to Telegram, then deletes local copies after successful upload.

## What this rewrite does

- watches a folder continuously
- uploads direct media files like `mp4`, `mkv`, `jpg`, `png`, `webp`
- if a `.zip` appears, opens it and extracts **only** image/video files
- ignores non-media files inside zip archives
- if a video is bigger than `PART_SIZE_GB` it splits it into numbered parts before upload
- logs to both Linux terminal and rotating log file
- saves upload state using SHA-256 so duplicates are skipped
- deletes uploaded source files after success

## Supported file types

### Videos
`mp4`, `mkv`, `mov`, `avi`, `webm`, `m4v`

### Images
`jpg`, `jpeg`, `png`, `webp`, `gif`, `bmp`

### Archives
`zip`

## Example flow

### Direct video
1. `movie.mp4` finishes downloading in the watch folder
2. app waits until file is stable
3. if the file is under `PART_SIZE_GB`, it uploads directly
4. if upload succeeds, local file is deleted

### Large video over 2 GB
1. `movie.mp4` is detected
2. app splits it into:
   - `movie.part001.mp4`
   - `movie.part002.mp4`
   - ...
3. sends each part to Telegram in order
4. deletes the original and temporary split files after success

### Zip file
1. `pack.zip` is detected
2. app opens the zip
3. extracts only media files such as `mp4`, `jpg`, `png`
4. uploads only those extracted media files
5. if an extracted video is over the part limit, it is split first
6. after success, both the zip and temporary extracted files are removed

## Example log output

```text
SYSTEM | free=182.10 GB | keep_free=15.00 GB | queued=2 | temp_dir=/home/ubuntu/watch/.work_tmp | watch_dir=/home/ubuntu/watch
QUEUE | added=pack.zip | size=6.40 GB | queued=1
WORKER 1 | START | pack.zip | size=6.40 GB | free_before=181.40 GB
ZIP | pack.zip | entries=12
ZIP | extracted=clip.mp4 from=pack.zip | size=3.80 GB
SPLIT | clip.mp4 | size=3.80 GB | part_size=2.00 GB | parts=2
SPLIT | created=clip.part001.mp4 | size=2.00 GB | source=clip.mp4
SPLIT | created=clip.part002.mp4 | size=1.80 GB | source=clip.mp4
UPLOAD | clip.part001.mp4 | 50% | 1.00 GB / 2.00 GB | 8.50 MB/s
WORKER 1 | SUCCESS | clip.part001.mp4 | origin=pack.zip::clip.mp4 [part 1/2]
WORKER 1 | DELETE SOURCE | pack.zip
WORKER 1 | CLEANUP DONE | pack.zip | free_after=183.18 GB
```

## Quick start

```bash
cp .env.example .env
nano .env
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m folder_telegram_uploader.app
```

## Important environment variables

- `WATCH_DIR`: folder to monitor
- `TEMP_DIR`: temp folder used for zip extraction and file splitting
- `PART_SIZE_GB`: max size for one uploaded video part
- `KEEP_FREE_GB`: minimum free disk warning threshold
- `MAX_FILE_GB`: hard skip limit for incoming source files
- `UPLOAD_WORKERS`: keep `1` for safest sequential uploads
- `LOG_FILE`: terminal + rotating log file path

## Default behavior

- `PART_SIZE_GB=2`
- files bigger than 2 GB are split into parts
- only media from zip archives is uploaded
- unsupported files are skipped

## systemd

```bash
sudo cp deploy/folder-telegram-uploader.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable folder-telegram-uploader
sudo systemctl start folder-telegram-uploader
sudo journalctl -u folder-telegram-uploader -f
```
