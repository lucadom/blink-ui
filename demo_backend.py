"""Backend dimostrativo: dati finti e video generati con ffmpeg, per provare l'interfaccia
senza un account Blink (avvio con --demo)."""

import asyncio
import datetime as dt
import logging
import os
import tempfile
from pathlib import Path

from blink_backend import BackendError, sync_usb_clips
from clip_archive import run_process

log = logging.getLogger("blink-ui")

CAMS = [
    ("101", "Ingresso", "catalina", "red"),
    ("102", "Giardino", "catalina", "green"),
    ("103", "Salotto", "owl", "blue"),
]


async def _ffmpeg(ffmpeg, *args):
    code, _, _ = await run_process(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    if code != 0:
        raise BackendError("ffmpeg non è riuscito a generare il contenuto demo.")


class DemoBackend:
    def __init__(self, data_dir: Path, ffmpeg: str, archive, progress=None):
        self.dir = data_dir / "cache" / "demo"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = ffmpeg
        self.archive = archive
        self.progress = progress
        self.download_locks: dict[str, asyncio.Lock] = {}
        self.state = "logged_out"
        self.armed = True
        self.motion = {c[0]: True for c in CAMS}
        now = dt.datetime.now(dt.timezone.utc)
        self.clip_list = [
            {
                "id": f"c{9000 + i}",
                "source": "cloud",
                "camera": CAMS[i % 3][1],
                "created_at": (now - dt.timedelta(hours=5 * i + 1)).isoformat(),
                "has_thumb": True,
            }
            for i in range(9)
        ]
        self.clip_list.extend(
            {
                "id": f"l1-{i}", "source": "local", "camera": CAMS[i % 3][1],
                "created_at": (now - dt.timedelta(hours=3 * i + 1)).isoformat(),
                "has_thumb": False,
            }
            for i in range(3)
        )

    async def startup(self):
        pass

    async def close(self):
        pass

    async def login(self, email, password):
        self.state = "need_2fa"

    async def verify(self, code):
        self.state = "ready"

    async def logout(self):
        self.state = "logged_out"

    def _color(self, cam_id):
        for cid, _, _, color in CAMS:
            if cid == cam_id:
                return color
        raise BackendError("Telecamera non trovata.", 404)

    async def overview(self, refresh):
        return {
            "networks": [
                {"id": "1", "name": "Casa (demo)", "armed": self.armed, "local_storage": True}
            ],
            "cameras": [
                {
                    "id": cid,
                    "name": name,
                    "type": typ,
                    "network_id": "1",
                    "motion_enabled": self.motion[cid],
                    "battery": "ok",
                    "temperature_c": 19.5,
                    "wifi": 4,
                    "thumb_key": "demo",
                }
                for cid, name, typ, _ in CAMS
            ],
        }

    async def thumbnail(self, cam_id):
        path = self.dir / f"thumb-{cam_id}.jpg"
        if not path.exists():
            src = f"color=c={self._color(cam_id)}:size=640x360,drawgrid=w=80:h=80:c=white@0.3"
            await _ffmpeg(self.ffmpeg, "-f", "lavfi", "-i", src, "-frames:v", "1", str(path))
        return path.read_bytes()

    async def snapshot(self, cam_id):
        await asyncio.sleep(1)

    async def set_motion(self, cam_id, enabled):
        self._color(cam_id)
        self.motion[cam_id] = enabled

    async def set_armed(self, network_id, armed):
        self.armed = armed

    async def open_live(self, cam_id):
        self._color(cam_id)
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-re",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
            "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "60", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-g", "30", "-c:a", "aac", "-f", "mpegts", "pipe:1",
            stdout=asyncio.subprocess.PIPE,
        )  # fmt: skip

        async def packets():
            try:
                while chunk := await proc.stdout.read(188 * 64):
                    yield chunk
            finally:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()

        return packets()

    async def clips(self, days):
        return sorted(await self.cloud_clips(days) + await self.usb_clips_filtered(days),
                      key=lambda c: c["created_at"], reverse=True)

    def filter_clips(self, clips, days):
        cutoff = ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days))
                  if days else dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)).isoformat()
        return [clip for clip in clips if clip["created_at"] >= cutoff]

    async def archived_clips(self, days):
        return self.filter_clips(
            [{**c, "synced": True, "remote": None} for c in self.archive.entries()], days)

    async def cloud_clips(self, days):
        return self.filter_clips([c for c in self.clip_list if c["source"] == "cloud"], days)

    async def usb_clips_filtered(self, days):
        if self.progress:
            self.progress.usb_manifest_errors = 0
        archived = {c["id"]: c for c in self.archive.entries()}
        clips = [
            {**c, "synced": c["id"] in archived, "remote": True}
            for c in self.clip_list if c["source"] == "local"
        ]
        remote_ids = {c["id"] for c in clips}
        clips.extend({**c, "synced": True, "remote": False}
                     for c in archived.values() if c["id"] not in remote_ids)
        return self.filter_clips(clips, days)

    async def sync_usb(self):
        if self.progress:
            self.progress.usb_manifest_errors = 0
        clips = [{**c, "synced": self.archive.video(c["id"]).is_file(), "remote": True}
                 for c in self.clip_list if c["source"] == "local"]
        return await sync_usb_clips(self, clips)

    def _clip(self, clip_id):
        for clip in self.clip_list:
            if clip["id"] == clip_id:
                return clip
        raise BackendError("Clip non trovata: ricarica l'elenco.", 404)

    async def clip_thumbnail(self, clip_id):
        name = self._clip(clip_id)["camera"]
        return await self.thumbnail(next(c[0] for c in CAMS if c[1] == name))

    def local_video(self, clip_id):
        return self.archive.video(clip_id) if clip_id.startswith("l") else self.dir / f"{clip_id}.mp4"

    async def clip_file(self, clip_id):
        async with self.download_locks.setdefault(clip_id, asyncio.Lock()):
            archived = self.archive.video(clip_id)
            if archived.is_file() and archived.stat().st_size:
                return archived
            clip = self._clip(clip_id)
            path = archived if clip["source"] == "local" else self.dir / f"{clip_id}.mp4"
            if not path.exists():
                fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".mp4")
                os.close(fd)
                try:
                    await _ffmpeg(
                        self.ffmpeg,
                        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
                        "-f", "lavfi", "-i", "sine=frequency=330",
                        "-t", "8", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                        "-movflags", "+faststart", tmp,
                    )  # fmt: skip
                    if clip["source"] == "local":
                        self.archive.save_metadata(clip)
                    os.replace(tmp, path)
                finally:
                    Path(tmp).unlink(missing_ok=True)
            return path

    async def delete_clips(self, ids):
        deleted = [c["id"] for c in self.clip_list if c["id"] in ids]
        self.clip_list = [c for c in self.clip_list if c["id"] not in ids]
        warnings = {}
        for cid in deleted:
            if cid.startswith("c"):
                async with self.download_locks.setdefault(cid, asyncio.Lock()):
                    try:
                        (self.dir / f"{cid}.mp4").unlink(missing_ok=True)
                        await self.archive.delete(cid)
                    except OSError:
                        log.exception("Eliminazione della cache demo non riuscita per %s", cid)
                        warnings[cid] = "Clip cloud eliminata, ma alcuni file locali non sono stati rimossi."
        return {"deleted": deleted, "failed": [i for i in ids if i not in deleted], "warnings": warnings}

    async def delete_usb_copies(self, ids):
        deleted, failed, errors = [], [], {}
        for cid in dict.fromkeys(ids):
            async with self.download_locks.setdefault(cid, asyncio.Lock()):
                remote = next((c for c in self.clip_list
                               if c["id"] == cid and c["source"] == "local"), None)
                archived = any(c["id"] == cid for c in self.archive.entries())
                if not remote and not archived:
                    failed.append(cid)
                    errors[cid] = "Clip USB non trovata."
                    continue
                if remote:
                    self.clip_list.remove(remote)
                try:
                    await self.archive.delete(cid)
                except OSError:
                    log.exception("Eliminazione dei file demo non riuscita per %s", cid)
                    failed.append(cid)
                    errors[cid] = "Eliminazione dei file locali non riuscita; verifica i log."
                    continue
                deleted.append(cid)
        return {"deleted": deleted, "failed": failed, "errors": errors}
