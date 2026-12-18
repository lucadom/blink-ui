"""Backend dimostrativo: dati finti e video generati con ffmpeg, per provare l'interfaccia
senza un account Blink (avvio con --demo)."""

import asyncio
import datetime as dt
from pathlib import Path

from blink_backend import BackendError

CAMS = [
    ("101", "Ingresso", "catalina", "red"),
    ("102", "Giardino", "catalina", "green"),
    ("103", "Salotto", "owl", "blue"),
]


async def _ffmpeg(ffmpeg, *args):
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args
    )
    if await proc.wait() != 0:
        raise BackendError("ffmpeg non è riuscito a generare il contenuto demo.")


class DemoBackend:
    def __init__(self, data_dir: Path, ffmpeg: str):
        self.dir = data_dir / "cache" / "demo"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = ffmpeg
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
                {"id": "1", "name": "Casa (demo)", "armed": self.armed, "local_storage": False}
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
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
        return [c for c in self.clip_list if c["created_at"] >= cutoff]

    def _clip(self, clip_id):
        for clip in self.clip_list:
            if clip["id"] == clip_id:
                return clip
        raise BackendError("Clip non trovata: ricarica l'elenco.", 404)

    async def clip_thumbnail(self, clip_id):
        name = self._clip(clip_id)["camera"]
        return await self.thumbnail(next(c[0] for c in CAMS if c[1] == name))

    async def clip_file(self, clip_id):
        self._clip(clip_id)
        path = self.dir / f"{clip_id}.mp4"
        if not path.exists():
            await _ffmpeg(
                self.ffmpeg,
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=330",
                "-t", "8", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-movflags", "+faststart", str(path),
            )  # fmt: skip
        return path

    async def delete_clips(self, ids):
        deleted = [c["id"] for c in self.clip_list if c["id"] in ids]
        self.clip_list = [c for c in self.clip_list if c["id"] not in ids]
        return {"deleted": deleted, "failed": [i for i in ids if i not in deleted]}
