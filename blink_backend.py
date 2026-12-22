"""Backend reale: parla con i server Blink tramite la libreria non ufficiale blinkpy."""

import asyncio
import datetime as dt
import json
import logging
import os
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

from aiohttp import ClientSession
from blinkpy import api
from blinkpy.auth import Auth, BlinkTwoFARequiredError
from blinkpy.blinkpy import Blink

log = logging.getLogger("blink-ui")


class BackendError(Exception):
    """Errore da mostrare all'utente (con codice HTTP)."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


def usb_clip_created_at(clip: dict) -> dt.datetime:
    try:
        created = dt.datetime.fromisoformat(clip["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=dt.timezone.utc)
        return created.astimezone(dt.timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError):
        log.warning("Data non valida per la clip USB %s: verrà elaborata per ultima.", clip.get("id"))
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


async def sync_usb_clips(backend, clips: list[dict]):
    clips = sorted(clips, key=usb_clip_created_at, reverse=True)
    total = len(clips)
    downloaded = cached = failed = 0
    interrupted = False
    progress = backend.progress
    if progress:
        progress.total = total
        for clip in clips:
            info = backend.archive.local_info(clip["id"], backend.local_video(clip["id"]))
            data = {**clip, **info, "frame_error": False}
            progress.emit("upsert", clip["id"], clip=data)
    log.info("Sincronizzazione USB: %d clip da esaminare.", total)
    for index, clip in enumerate(clips, 1):
        if backend.state != "ready":
            log.warning("Sincronizzazione USB interrotta: account Blink non collegato.")
            interrupted = True
            break
        cid = clip["id"]
        if progress:
            progress.current = {"id": cid, "camera": clip["camera"]}
        try:
            local_path = backend.archive.video(cid)
            already_cached = local_path.is_file() and local_path.stat().st_size > 0
            if progress:
                progress.phase = "checking" if already_cached else "download"
            if not already_cached:
                log.info("Clip USB %s (%d/%d): download avviato.", cid, index, total)
            path = await backend.clip_file(cid)
            if already_cached:
                cached += 1
            else:
                downloaded += 1
                log.info("Clip USB %s (%d/%d): download completato.", cid, index, total)
                if progress:
                    progress.downloaded += 1
                    info = backend.archive.local_info(cid, path)
                    progress.emit("patch", cid, fields={**info, "synced": True, "frame_error": False})
            if backend.archive.ffmpeg and backend.archive.ffprobe:
                if progress:
                    progress.phase = "frames"
                had_frames = backend.archive.frames_ready(cid)
                await backend.archive.frames(cid, path)
                if progress and not had_frames and path.is_file():
                    info = backend.archive.local_info(cid, path)
                    progress.emit("patch", cid, fields={**info, "frame_error": False})
        except Exception:
            failed += 1
            log.exception("Sincronizzazione USB non riuscita per %s", cid)
            if progress:
                progress.failed += 1
                try:
                    info = backend.archive.local_info(cid, backend.local_video(cid))
                except OSError:
                    log.exception("Impossibile leggere le dimensioni locali della clip %s", cid)
                else:
                    if progress.phase == "frames":
                        info["frame_error"] = True
                    progress.emit("patch", cid, fields=info)
        if progress:
            progress.completed += 1
    log.info(
        "Riepilogo USB: %d nuove copie, %d già presenti, %d clip con errori, %d totali.",
        downloaded, cached, failed, total,
    )
    return not interrupted


class BlinkBackend:
    def __init__(self, data_dir: Path, archive, progress=None):
        self.cred_file = data_dir / "blink_credentials.json"
        self.cache_dir = data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.blink: Blink | None = None
        self.session: ClientSession | None = None
        self.state = "logged_out"  # logged_out | need_2fa | ready
        self.clip_index: dict[str, dict] = {}
        self.archive = archive
        self.progress = progress
        self.manifest_errors = 0
        self.usb_lock = asyncio.Lock()
        self.download_locks: dict[str, asyncio.Lock] = {}

    # ---------- sessione ----------

    async def _new_blink(self, login_data: dict):
        await self.close()
        self.session = ClientSession()
        blink = Blink(session=self.session)
        blink.auth = Auth(
            login_data, no_prompt=True, session=self.session, callback=self._save
        )
        self.blink = blink

    def _save(self):
        """Salva i token (mai la password) per non rifare il login a ogni avvio."""
        data = dict(self.blink.auth.login_attributes)
        data.pop("password", None)
        self.cred_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    async def startup(self):
        if not self.cred_file.exists():
            return
        try:
            data = json.loads(self.cred_file.read_text(encoding="utf-8"))
            await self._new_blink(data)
            if await self.blink.start():
                self.state = "ready"
                self._save()
                return
        except Exception:
            log.exception("Ripristino della sessione salvata non riuscito")
        self.state = "logged_out"

    async def login(self, email: str, password: str):
        await self._new_blink({"username": email, "password": password})
        try:
            ok = await self.blink.start()
        except BlinkTwoFARequiredError:
            self.state = "need_2fa"
            return
        if not ok:
            self.state = "logged_out"
            raise BackendError("Accesso rifiutato: controlla email e password.", 401)
        self.state = "ready"
        self._save()

    async def verify(self, code: str):
        if self.state != "need_2fa" or not self.blink:
            raise BackendError("Nessun accesso in corso.", 400)
        if not await self.blink.send_2fa_code(code):
            raise BackendError("Codice non valido o scaduto. Riprova l'accesso.", 401)
        self.state = "ready"
        self._save()

    async def logout(self):
        self.cred_file.unlink(missing_ok=True)
        await self.close()
        self.state = "logged_out"
        self.clip_index.clear()

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None
        self.blink = None

    # ---------- telecamere ----------

    def _cam(self, cam_id: str):
        for cam in self.blink.cameras.values():
            if str(cam.camera_id) == cam_id:
                return cam
        raise BackendError("Telecamera non trovata.", 404)

    def _sync(self, network_id: str):
        for sync in self.blink.sync.values():
            if str(sync.network_id) == network_id:
                return sync
        raise BackendError("Sistema non trovato.", 404)

    async def overview(self, refresh: bool):
        if refresh:
            # blinkpy ignora la richiesta se l'ultimo aggiornamento è troppo recente
            await self.blink.refresh()
        networks = [
            {
                "id": str(sync.network_id),
                "name": name,
                "armed": bool(sync.arm),
                "local_storage": bool(sync.local_storage),
            }
            for name, sync in self.blink.sync.items()
        ]
        cameras = [
            {
                "id": str(cam.camera_id),
                "name": name,
                "type": cam.product_type or cam.camera_type or "",
                "network_id": str(cam.sync.network_id),
                "motion_enabled": cam.motion_enabled is True,
                "battery": cam.battery,
                "temperature_c": cam.temperature_c,
                "wifi": cam.wifi_strength,
                "thumb_key": str(abs(hash(cam.thumbnail))),
            }
            for name, cam in self.blink.cameras.items()
        ]
        return {"networks": networks, "cameras": cameras}

    async def thumbnail(self, cam_id: str) -> bytes:
        cam = self._cam(cam_id)
        if cam.image_from_cache:
            return cam.image_from_cache
        resp = await cam.get_thumbnail()
        if resp is None or resp.status != 200:
            raise BackendError("Anteprima non disponibile.", 404)
        return await resp.read()

    async def snapshot(self, cam_id: str):
        cam = self._cam(cam_id)
        resp = await api.request_new_image(
            self.blink, cam.network_id, cam.camera_id, camera_type=cam.camera_type
        )
        if not resp:
            raise BackendError("La telecamera non ha risposto.")
        await api.wait_for_command(self.blink, resp)
        await self.blink.refresh(force=True)

    async def set_motion(self, cam_id: str, enabled: bool):
        cam = self._cam(cam_id)
        resp = await cam.async_arm(enabled)
        if resp is None:
            raise BackendError("Impossibile cambiare il rilevamento movimento.")
        await api.wait_for_command(self.blink, resp)
        cam.motion_enabled = enabled

    async def set_armed(self, network_id: str, armed: bool):
        sync = self._sync(network_id)
        resp = await sync.async_arm(armed)
        if resp is None:
            raise BackendError("Impossibile cambiare lo stato del sistema.")
        await api.wait_for_command(self.blink, resp)
        await sync.get_network_info()

    async def open_live(self, cam_id: str):
        """Avvia la sessione live e restituisce un generatore di pacchetti MPEG-TS."""
        cam = self._cam(cam_id)
        try:
            stream = await cam.init_livestream()
        except Exception as err:
            log.exception("Avvio live non riuscito")
            raise BackendError(
                "Impossibile avviare la diretta (telecamera occupata, offline o "
                f"non supportata): {err!r}"
            ) from err

        async def packets():
            async with stream:
                async for chunk in stream.iter_mpegts():
                    yield chunk

        return packets()

    # ---------- clip ----------

    async def clips(self, days: int):
        out = await self.cloud_clips(days)
        out.extend(self.filter_clips(await self.usb_clips(), days))
        out.sort(key=lambda c: c["created_at"] or "", reverse=True)
        return out

    @staticmethod
    def filter_clips(clips, days: int):
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
                  if days else dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc))
        return [clip for clip in clips if dt.datetime.fromisoformat(clip["created_at"]) >= cutoff]

    async def archived_clips(self, days: int):
        clips = []
        for clip in self.archive.entries():
            self.clip_index.setdefault(clip["id"], {"kind": "archived"})
            clips.append({**clip, "synced": True, "remote": None})
        return self.filter_clips(clips, days)

    async def cloud_clips(self, days: int):
        now = dt.datetime.now(dt.timezone.utc)
        cutoff = now - dt.timedelta(days=days) if days else dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        since = cutoff.astimezone().strftime("%Y/%m/%d %H:%M:%S")
        out = []

        for entry in await self.blink.get_videos_metadata(since=since, stop=20):
            if entry.get("deleted") or "id" not in entry:
                continue
            cid = f"c{entry['id']}"
            self.clip_index[cid] = {"kind": "cloud", "entry": entry}
            out.append(
                {
                    "id": cid,
                    "source": "cloud",
                    "camera": entry.get("device_name") or "?",
                    "created_at": entry.get("created_at"),
                    "has_thumb": bool(entry.get("thumbnail")),
                }
            )

        out.sort(key=lambda c: c["created_at"] or "", reverse=True)
        return out

    async def usb_clips(self):
        async with self.usb_lock:
            return await self._usb_clips()

    async def usb_clips_filtered(self, days: int):
        return self.filter_clips(await self.usb_clips(), days)

    async def _usb_clips(self):
        self.manifest_errors = 0
        archived = {clip["id"]: clip for clip in self.archive.entries()}
        out = {}
        for cid, clip in archived.items():
            self.clip_index[cid] = {"kind": "archived"}
            out[cid] = {**clip, "synced": True, "remote": None}
        for sync in self.blink.sync.values():
            if not sync.local_storage:
                continue
            # blinkpy aggiunge soltanto: si svuota l'elenco per non mostrare clip già eliminate
            manifest = sync._local_storage["manifest"]
            previous = set(manifest)
            manifest.clear()
            try:
                updated = await sync.update_local_storage_manifest()
            except Exception:
                log.exception("Aggiornamento manifest USB non riuscito")
                updated = False
            if updated:
                for cid in out:
                    if cid.startswith(f"l{sync.network_id}-"):
                        out[cid]["remote"] = False
            else:
                self.manifest_errors += 1
                manifest.clear()
                manifest.update(previous)
                log.warning("Sync Module occupato o non raggiungibile: manifest USB non aggiornato")
                for cid in out:
                    if cid.startswith(f"l{sync.network_id}-"):
                        out[cid]["remote"] = None
            for item in manifest:
                created = item.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=dt.timezone.utc)
                cid = f"l{sync.network_id}-{item.id}"
                self.clip_index[cid] = {"kind": "local", "item": item, "sync": sync}
                out[cid] = {
                    "id": cid,
                    "source": "local",
                    "camera": item.name,
                    "created_at": created.isoformat(),
                    "has_thumb": False,
                    "synced": cid in archived,
                    "remote": True if updated else None,
                }
        if self.progress:
            self.progress.usb_manifest_errors = self.manifest_errors
        return list(out.values())

    async def sync_usb(self):
        clips = await self.usb_clips()
        if self.progress:
            self.progress.manifest_errors = self.manifest_errors
        return await sync_usb_clips(self, clips)

    def _clip(self, clip_id: str):
        try:
            return self.clip_index[clip_id]
        except KeyError:
            raise BackendError("Clip non trovata: ricarica l'elenco.", 404) from None

    async def clip_thumbnail(self, clip_id: str) -> bytes:
        clip = self._clip(clip_id)
        path = clip.get("entry", {}).get("thumbnail")
        if not path:
            raise BackendError("Anteprima non disponibile.", 404)
        resp = await api.http_get(
            self.blink, self.blink.urls.base_url + path, stream=True, json=False
        )
        if resp is None or resp.status != 200:
            raise BackendError("Anteprima non disponibile.", 404)
        return await resp.read()

    def local_video(self, clip_id: str) -> Path:
        return self.archive.video(clip_id) if clip_id.startswith("l") else self.cache_dir / f"{clip_id}.mp4"

    async def clip_file(self, clip_id: str) -> Path:
        """Scarica la clip nella cache locale (serve per poter scorrere il video)."""
        async with self.download_locks.setdefault(clip_id, asyncio.Lock()):
            clip = self._clip(clip_id)
            if clip["kind"] in ("local", "archived"):
                path = self.archive.video(clip_id)
                if path.is_file() and path.stat().st_size:
                    return path
                if clip["kind"] == "archived":
                    raise BackendError("Copia locale non disponibile.", 404)
                async with self.usb_lock:
                    clip = self._clip(clip_id)
                    if clip["kind"] != "local":
                        raise BackendError("Clip USB non più disponibile.", 404)
                    item = clip["item"]
                    fd, tmp = tempfile.mkstemp(dir=self.archive.dir, suffix=".mp4")
                    os.close(fd)
                    try:
                        if not await item.prepare_download(self.blink):
                            raise BackendError("Preparazione della clip USB non riuscita.")
                        if not await item.download_video(self.blink, tmp) or not Path(tmp).stat().st_size:
                            raise BackendError("Download dal Sync Module non riuscito.")
                        created = item.created_at
                        if created.tzinfo is None:
                            created = created.replace(tzinfo=dt.timezone.utc)
                        self.archive.save_metadata({
                            "id": clip_id, "source": "local", "camera": item.name,
                            "created_at": created.isoformat(), "has_thumb": False,
                        })
                        os.replace(tmp, path)
                    finally:
                        Path(tmp).unlink(missing_ok=True)
                return path
            path = self.cache_dir / f"{clip_id}.mp4"
            if path.exists() and path.stat().st_size > 0:
                return path
            url = self.blink.urls.base_url + clip["entry"]["media"]
            resp = await api.http_get(self.blink, url, stream=True, json=False)
            if resp is None or resp.status != 200:
                raise BackendError("Download della clip non riuscito.")
            fd, tmp = tempfile.mkstemp(dir=self.cache_dir, suffix=".mp4")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(await resp.read())
                if not Path(tmp).stat().st_size:
                    raise BackendError("Download della clip vuoto.")
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
            return path

    async def delete_clips(self, ids: list[str]):
        deleted, failed, warnings = [], [], {}
        cloud = [i for i in ids if self.clip_index.get(i, {}).get("kind") == "cloud"]
        local = [i for i in ids if self.clip_index.get(i, {}).get("kind") == "local"]
        failed += [i for i in ids if i not in cloud and i not in local]

        if cloud:
            url = (
                f"{self.blink.urls.base_url}/api/v1/accounts/"
                f"{self.blink.account_id}/media/delete"
            )
            body = json.dumps(
                {"media_list": [self.clip_index[i]["entry"]["id"] for i in cloud]}
            )
            resp = await api.http_post(self.blink, url, data=body, json=False)
            if resp is not None and resp.status == 200:
                deleted += cloud
            else:
                log.error("Eliminazione cloud fallita: %s", getattr(resp, "status", resp))
                failed += cloud

        async with self.usb_lock:
            for cid in local:
                clip = self.clip_index.get(cid, {})
                if clip.get("kind") != "local":
                    failed.append(cid)
                    continue
                if await clip["item"].delete_video(self.blink):
                    clip["sync"]._local_storage["manifest"].discard(clip["item"])
                    deleted.append(cid)
                else:
                    failed.append(cid)

        for cid in deleted:
            self.clip_index.pop(cid, None)
            if cid in cloud:
                async with self.download_locks.setdefault(cid, asyncio.Lock()):
                    try:
                        (self.cache_dir / f"{cid}.mp4").unlink(missing_ok=True)
                        await self.archive.delete(cid)
                    except OSError:
                        log.exception("Eliminazione della cache cloud non riuscita per %s", cid)
                        warnings[cid] = "Clip cloud eliminata, ma alcuni file locali non sono stati rimossi."
        return {"deleted": deleted, "failed": failed, "warnings": warnings}

    async def delete_usb_copies(self, ids: list[str]):
        ids = list(dict.fromkeys(ids))
        deleted, failed, errors = [], [], {}
        async with AsyncExitStack() as stack:
            for cid in sorted(ids):
                await stack.enter_async_context(self.download_locks.setdefault(cid, asyncio.Lock()))
            await stack.enter_async_context(self.usb_lock)
            clips = {clip["id"]: clip for clip in await self._usb_clips()}
            for cid in ids:
                info = clips.get(cid)
                if not info or info["source"] != "local":
                    failed.append(cid)
                    errors[cid] = "Clip USB non trovata."
                    continue
                if info["remote"] is None:
                    failed.append(cid)
                    errors[cid] = "Sync Module non raggiungibile: copia locale conservata."
                    continue
                if info["remote"]:
                    clip = self.clip_index[cid]
                    try:
                        removed = await clip["item"].delete_video(self.blink)
                    except Exception:
                        log.exception("Eliminazione USB remota non riuscita per %s", cid)
                        removed = False
                    if not removed:
                        failed.append(cid)
                        errors[cid] = "Eliminazione dal Sync Module non riuscita: copia locale conservata."
                        continue
                    clip["sync"]._local_storage["manifest"].discard(clip["item"])
                    self.clip_index.pop(cid, None)
                try:
                    await self.archive.delete(cid)
                except OSError:
                    log.exception("Eliminazione dei file locali non riuscita per %s", cid)
                    failed.append(cid)
                    errors[cid] = "Eliminazione dei file locali non riuscita; verifica i log."
                    continue
                self.clip_index.pop(cid, None)
                deleted.append(cid)
        return {"deleted": deleted, "failed": failed, "errors": errors}
