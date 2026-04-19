import asyncio
import hashlib
import json
import logging
import logging.handlers
import math
import os
import shutil
import signal
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from dotenv import load_dotenv
from pyrogram import Client
from pyrogram.errors import FloodWait, RPCError

DEFAULT_POLL_SECONDS = 3
DEFAULT_RETRY_LIMIT = 5
DEFAULT_RETRY_DELAY = 10
DEFAULT_STABLE_SECONDS = 8
DEFAULT_KEEP_FREE_GB = 15
DEFAULT_MAX_FILE_GB = 50
DEFAULT_SCAN_DEPTH = 8
DEFAULT_PART_SIZE_GB = 2
DEFAULT_UPLOAD_WORKERS = 1
STATE_FLUSH_SECONDS = 5

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
ZIP_EXTENSIONS = {".zip"}
PARTIAL_SUFFIXES = (".part", ".aria2", ".tmp", ".crdownload")


@dataclass
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    chat_id: str
    watch_dir: Path
    state_file: Path
    log_file: Path
    temp_dir: Path
    poll_seconds: int
    retry_limit: int
    retry_delay: int
    stable_seconds: int
    keep_free_gb: int
    max_file_gb: int
    part_size_gb: int
    scan_depth: int
    upload_workers: int
    session_name: str


@dataclass
class UploadItem:
    source_path: Path
    upload_path: Path
    cleanup_paths: List[Path]
    origin_label: str
    delete_source_when_done: bool = True


class GracefulStop(Exception):
    pass


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value not in (None, "") else default


def load_config() -> Config:
    load_dotenv()
    missing = [
        name
        for name in ["API_ID", "API_HASH", "BOT_TOKEN", "CHAT_ID", "WATCH_DIR"]
        if not os.getenv(name)
    ]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

    watch_dir = Path(os.environ["WATCH_DIR"]).expanduser().resolve()
    temp_dir = Path(os.getenv("TEMP_DIR", str(watch_dir / ".work_tmp"))).expanduser().resolve()
    state_file = Path(os.getenv("STATE_FILE", str(watch_dir / ".uploader_state.json"))).expanduser().resolve()
    log_file = Path(os.getenv("LOG_FILE", str(watch_dir / "uploader.log"))).expanduser().resolve()

    return Config(
        api_id=int(os.environ["API_ID"]),
        api_hash=os.environ["API_HASH"],
        bot_token=os.environ["BOT_TOKEN"],
        chat_id=os.environ["CHAT_ID"],
        watch_dir=watch_dir,
        state_file=state_file,
        log_file=log_file,
        temp_dir=temp_dir,
        poll_seconds=env_int("POLL_SECONDS", DEFAULT_POLL_SECONDS),
        retry_limit=env_int("RETRY_LIMIT", DEFAULT_RETRY_LIMIT),
        retry_delay=env_int("RETRY_DELAY", DEFAULT_RETRY_DELAY),
        stable_seconds=env_int("STABLE_SECONDS", DEFAULT_STABLE_SECONDS),
        keep_free_gb=env_int("KEEP_FREE_GB", DEFAULT_KEEP_FREE_GB),
        max_file_gb=env_int("MAX_FILE_GB", DEFAULT_MAX_FILE_GB),
        part_size_gb=max(1, env_int("PART_SIZE_GB", DEFAULT_PART_SIZE_GB)),
        scan_depth=env_int("SCAN_DEPTH", DEFAULT_SCAN_DEPTH),
        upload_workers=max(1, env_int("UPLOAD_WORKERS", DEFAULT_UPLOAD_WORKERS)),
        session_name=os.getenv("SESSION_NAME", "folder_uploader_session"),
    )


def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("folder_telegram_uploader")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


def human_bytes(value: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTENSIONS


def is_zip(path: Path) -> bool:
    return path.suffix.lower() in ZIP_EXTENSIONS


def is_supported_media(path: Path) -> bool:
    return is_video(path) or is_image(path)


class StateStore:
    def __init__(self, path: Path, logger: logging.Logger):
        self.path = path
        self.logger = logger
        self.uploaded_hashes: Set[str] = set()
        self.uploaded_paths: Set[str] = set()
        self.last_save = 0.0
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.uploaded_hashes = set(data.get("uploaded_hashes", []))
            self.uploaded_paths = set(data.get("uploaded_paths", []))
            self.logger.info(
                "Loaded state: %s hashes, %s paths", len(self.uploaded_hashes), len(self.uploaded_paths)
            )
        except Exception as exc:
            self.logger.warning("Could not load state file %s: %s", self.path, exc)

    def save(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_save < STATE_FLUSH_SECONDS:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        payload = {
            "uploaded_hashes": sorted(self.uploaded_hashes),
            "uploaded_paths": sorted(self.uploaded_paths),
        }
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temp.replace(self.path)
        self.last_save = now

    def seen(self, file_hash: str, path: Path) -> bool:
        return file_hash in self.uploaded_hashes or str(path) in self.uploaded_paths

    def mark_uploaded(self, file_hash: str, path: Path) -> None:
        self.uploaded_hashes.add(file_hash)
        self.uploaded_paths.add(str(path))
        self.save()


class FolderScanner:
    def __init__(self, config: Config, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.candidate_times: Dict[str, float] = {}

    def _within_depth(self, path: Path) -> bool:
        try:
            rel = path.relative_to(self.config.watch_dir)
        except ValueError:
            return False
        return len(rel.parts) <= self.config.scan_depth

    def _is_partial_name(self, path: Path) -> bool:
        return path.name.lower().endswith(PARTIAL_SUFFIXES)

    def iter_files(self) -> Iterable[Path]:
        for root, _, files in os.walk(self.config.watch_dir):
            for name in files:
                path = Path(root) / name
                if not self._within_depth(path):
                    continue
                if path == self.config.state_file or path == self.config.log_file:
                    continue
                if str(path).startswith(str(self.config.temp_dir)):
                    continue
                yield path

    def stable_ready_files(self) -> List[Path]:
        ready: List[Path] = []
        now = time.time()
        active_keys: Set[str] = set()
        for path in self.iter_files():
            if self._is_partial_name(path):
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            if stat.st_size <= 0:
                continue
            key = str(path)
            sig = f"{stat.st_size}:{int(stat.st_mtime)}"
            active_key = f"{key}|{sig}"
            active_keys.add(active_key)
            first_seen = self.candidate_times.get(active_key)
            if first_seen is None:
                stale = [k for k in self.candidate_times if k.startswith(f"{key}|") and k != active_key]
                for entry in stale:
                    self.candidate_times.pop(entry, None)
                self.candidate_times[active_key] = now
                continue
            if now - first_seen >= self.config.stable_seconds:
                ready.append(path)
        stale_keys = [k for k in self.candidate_times if k not in active_keys]
        for key in stale_keys:
            self.candidate_times.pop(key, None)
        return ready


class MediaPreparer:
    def __init__(self, config: Config, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.config.temp_dir.mkdir(parents=True, exist_ok=True)

    def build_upload_items(self, source_path: Path) -> List[UploadItem]:
        if is_supported_media(source_path):
            return self._for_media_file(source_path)
        if is_zip(source_path):
            return self._for_zip_file(source_path)
        self.logger.info("SKIP | unsupported file type | %s", source_path.name)
        return []

    def _for_media_file(self, source_path: Path) -> List[UploadItem]:
        if is_video(source_path) and source_path.stat().st_size > self.config.part_size_gb * 1024**3:
            return self._split_large_video(source_path, origin_label=source_path.name)
        return [
            UploadItem(
                source_path=source_path,
                upload_path=source_path,
                cleanup_paths=[],
                origin_label=source_path.name,
                delete_source_when_done=True,
            )
        ]

    def _for_zip_file(self, source_path: Path) -> List[UploadItem]:
        extraction_root = self.config.temp_dir / f"extract_{int(time.time())}_{source_path.stem}"
        extraction_root.mkdir(parents=True, exist_ok=True)
        items: List[UploadItem] = []

        try:
            with zipfile.ZipFile(source_path) as zf:
                members = [m for m in zf.infolist() if not m.is_dir()]
                self.logger.info("ZIP | %s | entries=%s", source_path.name, len(members))
                for info in members:
                    inner_name = Path(info.filename).name
                    if not inner_name:
                        continue
                    inner_path = Path(inner_name)
                    if not is_supported_media(inner_path):
                        continue
                    target = extraction_root / inner_name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    self.logger.info(
                        "ZIP | extracted=%s from=%s | size=%s",
                        target.name,
                        source_path.name,
                        human_bytes(target.stat().st_size),
                    )
                    if is_video(target) and target.stat().st_size > self.config.part_size_gb * 1024**3:
                        items.extend(self._split_large_video(target, origin_label=f"{source_path.name}::{target.name}", delete_source=False))
                    else:
                        items.append(
                            UploadItem(
                                source_path=source_path,
                                upload_path=target,
                                cleanup_paths=[target, extraction_root],
                                origin_label=f"{source_path.name}::{target.name}",
                                delete_source_when_done=True,
                            )
                        )
        except zipfile.BadZipFile:
            self.logger.warning("ZIP | bad zip file | %s", source_path.name)
        except Exception as exc:
            self.logger.warning("ZIP | failed to inspect %s: %s", source_path.name, exc)

        if not items:
            self._safe_remove(extraction_root)
            self.logger.info("ZIP | no supported media found | %s", source_path.name)
        return items

    def _split_large_video(self, path: Path, origin_label: str, delete_source: bool = True) -> List[UploadItem]:
        part_size = self.config.part_size_gb * 1024**3
        total_size = path.stat().st_size
        total_parts = math.ceil(total_size / part_size)
        split_root = self.config.temp_dir / f"split_{int(time.time())}_{path.stem}"
        split_root.mkdir(parents=True, exist_ok=True)
        cleanup_paths: List[Path] = [split_root]
        if not delete_source:
            cleanup_paths.append(path)
            parent = path.parent
            if str(parent).startswith(str(self.config.temp_dir)):
                cleanup_paths.append(parent)

        self.logger.info(
            "SPLIT | %s | size=%s | part_size=%s | parts=%s",
            path.name,
            human_bytes(total_size),
            human_bytes(part_size),
            total_parts,
        )

        items: List[UploadItem] = []
        with path.open("rb") as source:
            index = 1
            while True:
                chunk = source.read(part_size)
                if not chunk:
                    break
                suffix = path.suffix or ".bin"
                part_name = f"{path.stem}.part{index:03d}{suffix}"
                part_path = split_root / part_name
                with part_path.open("wb") as handle:
                    handle.write(chunk)
                cleanup_for_item = list(dict.fromkeys(cleanup_paths + [part_path]))
                items.append(
                    UploadItem(
                        source_path=path,
                        upload_path=part_path,
                        cleanup_paths=cleanup_for_item,
                        origin_label=f"{origin_label} [part {index}/{total_parts}]",
                        delete_source_when_done=delete_source,
                    )
                )
                self.logger.info(
                    "SPLIT | created=%s | size=%s | source=%s",
                    part_path.name,
                    human_bytes(part_path.stat().st_size),
                    path.name,
                )
                index += 1
        return items

    def cleanup_paths(self, paths: Iterable[Path]) -> None:
        for path in sorted(set(paths), key=lambda p: len(str(p)), reverse=True):
            self._safe_remove(path)

    def _safe_remove(self, path: Path) -> None:
        try:
            if not path.exists():
                return
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except Exception as exc:
            self.logger.warning("CLEANUP | failed=%s | %s", path, exc)


class TelegramUploader:
    def __init__(self, config: Config, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.client = Client(
            config.session_name,
            api_id=config.api_id,
            api_hash=config.api_hash,
            bot_token=config.bot_token,
        )

    async def start(self) -> None:
        await self.client.start()
        self.logger.info("Telegram client started")

    async def stop(self) -> None:
        await self.client.stop()
        self.logger.info("Telegram client stopped")

    async def upload_with_retries(self, item: UploadItem) -> bool:
        for attempt in range(1, self.config.retry_limit + 1):
            try:
                ok = await self._upload_once(item)
                if ok:
                    return True
            except FloodWait as exc:
                self.logger.warning(
                    "FloodWait for %s seconds while uploading %s", exc.value, item.upload_path.name
                )
                await asyncio.sleep(exc.value)
            except RPCError as exc:
                self.logger.warning(
                    "Telegram RPC error on attempt %s for %s: %s", attempt, item.upload_path.name, exc
                )
            except Exception as exc:
                self.logger.warning("Upload error on attempt %s for %s: %s", attempt, item.upload_path.name, exc)
            await asyncio.sleep(self.config.retry_delay)
        return False

    async def _upload_once(self, item: UploadItem) -> bool:
        file_size = item.upload_path.stat().st_size
        last_pct = -10
        started = time.time()

        def progress(current: int, total: int) -> None:
            nonlocal last_pct
            if total <= 0:
                return
            pct = int((current / total) * 100)
            if pct >= last_pct + 10 or pct == 100:
                elapsed = max(time.time() - started, 1)
                speed = current / elapsed
                self.logger.info(
                    "UPLOAD | %s | %s%% | %s / %s | %s/s",
                    item.upload_path.name,
                    pct,
                    human_bytes(current),
                    human_bytes(total),
                    human_bytes(int(speed)),
                )
                last_pct = pct

        caption = f"{item.origin_label}\nName: {item.upload_path.name}\nSize: {human_bytes(file_size)}"
        msg = await self.client.send_document(
            chat_id=self.config.chat_id,
            document=str(item.upload_path),
            caption=caption,
            progress=progress,
        )
        return bool(getattr(msg, "id", None))


class App:
    def __init__(self, config: Config, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.state = StateStore(config.state_file, logger)
        self.scanner = FolderScanner(config, logger)
        self.preparer = MediaPreparer(config, logger)
        self.uploader = TelegramUploader(config, logger)
        self.queue: asyncio.Queue[Path] = asyncio.Queue()
        self.enqueued: Set[str] = set()
        self.running = True

    async def log_system_status(self) -> None:
        while self.running:
            free = free_bytes(self.config.watch_dir)
            self.logger.info(
                "SYSTEM | free=%s | keep_free=%s | queued=%s | temp_dir=%s | watch_dir=%s",
                human_bytes(free),
                human_bytes(self.config.keep_free_gb * 1024**3),
                self.queue.qsize(),
                self.config.temp_dir,
                self.config.watch_dir,
            )
            await asyncio.sleep(15)

    async def scanner_loop(self) -> None:
        while self.running:
            try:
                for path in self.scanner.stable_ready_files():
                    if str(path) in self.enqueued:
                        continue
                    try:
                        size = path.stat().st_size
                    except FileNotFoundError:
                        continue
                    limit = self.config.max_file_gb * 1024**3
                    if size > limit:
                        self.logger.warning(
                            "SKIP | %s | size=%s exceeds max_file_gb=%s GB",
                            path.name,
                            human_bytes(size),
                            self.config.max_file_gb,
                        )
                        continue
                    self.enqueued.add(str(path))
                    await self.queue.put(path)
                    self.logger.info(
                        "QUEUE | added=%s | size=%s | queued=%s",
                        path.name,
                        human_bytes(size),
                        self.queue.qsize(),
                    )
            except Exception as exc:
                self.logger.warning("Scanner loop error: %s", exc)
            await asyncio.sleep(self.config.poll_seconds)

    async def worker(self, worker_id: int) -> None:
        while self.running:
            try:
                path = await asyncio.wait_for(self.queue.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            try:
                await self.process_source(path, worker_id)
            finally:
                self.queue.task_done()
                self.enqueued.discard(str(path))

    async def process_source(self, path: Path, worker_id: int) -> None:
        if not path.exists():
            self.logger.warning("WORKER %s | missing file: %s", worker_id, path)
            return

        source_size = path.stat().st_size
        free_before = free_bytes(self.config.watch_dir)
        self.logger.info(
            "WORKER %s | START | %s | size=%s | free_before=%s",
            worker_id,
            path.name,
            human_bytes(source_size),
            human_bytes(free_before),
        )
        if free_before < self.config.keep_free_gb * 1024**3:
            self.logger.warning(
                "WORKER %s | low disk space before processing: %s free",
                worker_id,
                human_bytes(free_before),
            )

        items = self.preparer.build_upload_items(path)
        if not items:
            self.logger.info("WORKER %s | nothing uploadable in %s", worker_id, path.name)
            return

        all_uploaded = True
        uploaded_hashes: List[Tuple[str, Path]] = []
        cleanup_targets: List[Path] = []

        for item in items:
            if not item.upload_path.exists():
                self.logger.warning(
                    "WORKER %s | prepared file missing | source=%s | prepared=%s",
                    worker_id,
                    path.name,
                    item.upload_path,
                )
                all_uploaded = False
                break

            file_hash = sha256_file(item.upload_path)
            self.logger.info(
                "WORKER %s | HASH | %s | sha256=%s",
                worker_id,
                item.upload_path.name,
                file_hash,
            )
            if self.state.seen(file_hash, item.upload_path):
                self.logger.info(
                    "WORKER %s | SKIP duplicate | %s",
                    worker_id,
                    item.upload_path.name,
                )
                uploaded_hashes.append((file_hash, item.upload_path))
                cleanup_targets.extend(item.cleanup_paths)
                continue

            ok = await self.uploader.upload_with_retries(item)
            if not ok:
                self.logger.error("WORKER %s | FAILED | %s", worker_id, item.upload_path.name)
                all_uploaded = False
                break

            uploaded_hashes.append((file_hash, item.upload_path))
            cleanup_targets.extend(item.cleanup_paths)
            self.logger.info(
                "WORKER %s | SUCCESS | %s | origin=%s",
                worker_id,
                item.upload_path.name,
                item.origin_label,
            )

        if not all_uploaded:
            self.logger.warning("WORKER %s | source left in place due to failure | %s", worker_id, path.name)
            return

        for file_hash, uploaded_path in uploaded_hashes:
            self.state.mark_uploaded(file_hash, uploaded_path)

        try:
            if path.exists():
                path.unlink()
                self.logger.info("WORKER %s | DELETE SOURCE | %s", worker_id, path.name)
        except Exception as exc:
            self.logger.warning("WORKER %s | could not delete source %s: %s", worker_id, path.name, exc)

        self.preparer.cleanup_paths(cleanup_targets)
        self.logger.info(
            "WORKER %s | CLEANUP DONE | %s | free_after=%s",
            worker_id,
            path.name,
            human_bytes(free_bytes(self.config.watch_dir)),
        )

    async def run(self) -> None:
        self.config.watch_dir.mkdir(parents=True, exist_ok=True)
        self.config.temp_dir.mkdir(parents=True, exist_ok=True)
        await self.uploader.start()
        tasks = [
            asyncio.create_task(self.scanner_loop()),
            asyncio.create_task(self.log_system_status()),
        ]
        for idx in range(self.config.upload_workers):
            tasks.append(asyncio.create_task(self.worker(idx + 1)))

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except NotImplementedError:
                pass

        try:
            await asyncio.gather(*tasks)
        finally:
            await self.uploader.stop()
            self.state.save(force=True)

    def request_stop(self) -> None:
        self.logger.info("Shutdown requested")
        self.running = False


def main() -> None:
    config = load_config()
    logger = setup_logging(config.log_file)
    logger.info("Starting folder Telegram uploader")
    logger.info(
        "WATCH_DIR=%s | TEMP_DIR=%s | LOG_FILE=%s | STATE_FILE=%s",
        config.watch_dir,
        config.temp_dir,
        config.log_file,
        config.state_file,
    )
    app = App(config, logger)
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
