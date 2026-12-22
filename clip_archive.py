"""Archivio persistente delle clip USB e fotogrammi di anteprima."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

from blink_backend import BackendError

log = logging.getLogger("blink-ui")


async def run_process(*args, **kwargs):
    proc = await asyncio.create_subprocess_exec(*args, **kwargs)
    try:
        stdout, stderr = await proc.communicate()
        return proc.returncode, stdout, stderr
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise


class ClipArchive:
    def __init__(self, data_dir: Path, ffmpeg: str | None):
        self.dir = data_dir / "usb"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = data_dir / "cache" / "frames"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = ffmpeg
        self.ffprobe = shutil.which("ffprobe")
        self.frame_locks: dict[str, asyncio.Lock] = {}

    def key(self, clip_id: str) -> str:
        return hashlib.sha256(clip_id.encode()).hexdigest()

    def video(self, clip_id: str) -> Path:
        return self.dir / f"{self.key(clip_id)}.mp4"

    def metadata(self, clip_id: str) -> Path:
        return self.dir / f"{self.key(clip_id)}.json"

    def save_metadata(self, clip: dict):
        path = self.metadata(clip["id"])
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".json.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clip, f, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def entries(self):
        for path in self.dir.glob("*.json"):
            try:
                clip = json.loads(path.read_text(encoding="utf-8"))
                if path == self.metadata(clip["id"]) and self.video(clip["id"]).is_file():
                    yield clip
            except (OSError, ValueError, KeyError, TypeError):
                log.exception("Metadati archivio USB non leggibili: %s", path)

    def frame(self, clip_id: str, index: int) -> Path:
        directory = self.dir if clip_id.startswith("l") else self.cache_dir
        return directory / f"{self.key(clip_id)}-{index}.jpg"

    def frames_ready(self, clip_id: str) -> bool:
        return all(self.frame(clip_id, i).is_file() and self.frame(clip_id, i).stat().st_size
                   for i in range(4))

    def local_info(self, clip_id: str, video: Path) -> dict:
        def size(path: Path) -> int:
            try:
                return path.stat().st_size
            except FileNotFoundError:
                return 0

        video_size = size(video)
        frame_sizes = [size(self.frame(clip_id, i)) for i in range(4)]
        metadata_size = size(self.metadata(clip_id)) if clip_id.startswith("l") else 0
        return {
            "downloaded": video_size > 0,
            "local_bytes": video_size + sum(frame_sizes) + metadata_size,
            "frames_ready": all(frame_sizes),
        }

    async def delete(self, clip_id: str):
        async with self.frame_locks.setdefault(clip_id, asyncio.Lock()):
            for index in range(4):
                self.frame(clip_id, index).unlink(missing_ok=True)
            self.video(clip_id).unlink(missing_ok=True)
            self.metadata(clip_id).unlink(missing_ok=True)

    async def frames(self, clip_id: str, video: Path):
        if not self.ffmpeg or not self.ffprobe:
            raise BackendError("ffmpeg e ffprobe sono necessari per le anteprime.", 501)
        async with self.frame_locks.setdefault(clip_id, asyncio.Lock()):
            paths = [self.frame(clip_id, i) for i in range(4)]
            if all(p.is_file() and p.stat().st_size for p in paths):
                return paths
            code, stdout, stderr = await run_process(
                self.ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(video),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                duration = float(stdout.strip())
                if code or not 0 < duration < float("inf"):
                    raise ValueError
            except ValueError as err:
                log.error("Durata clip non disponibile: %s", stderr.decode(errors="replace"))
                raise BackendError("Impossibile generare le anteprime della clip.") from err
            for i, path in enumerate(paths):
                if path.is_file() and path.stat().st_size:
                    continue
                fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".jpg")
                os.close(fd)
                try:
                    code, _, stderr = await run_process(
                        self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", str(duration * (i + 1) / 5), "-i", str(video),
                        "-frames:v", "1", "-vf", "scale=320:-2", tmp,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                    )
                    if code or not Path(tmp).stat().st_size:
                        log.error("Anteprima clip non riuscita: %s", stderr.decode(errors="replace"))
                        raise BackendError("Impossibile generare le anteprime della clip.")
                    os.replace(tmp, path)
                finally:
                    Path(tmp).unlink(missing_ok=True)
            return paths
