"""Backend reale: parla con i server Blink tramite la libreria non ufficiale blinkpy."""

import datetime as dt
import json
import logging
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


class BlinkBackend:
    def __init__(self, data_dir: Path):
        self.cred_file = data_dir / "blink_credentials.json"
        self.cache_dir = data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.blink: Blink | None = None
        self.session: ClientSession | None = None
        self.state = "logged_out"  # logged_out | need_2fa | ready
        self.clip_index: dict[str, dict] = {}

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
        now = dt.datetime.now(dt.timezone.utc)
        cutoff = now - dt.timedelta(days=days)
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

        for sync in self.blink.sync.values():
            if not sync.local_storage:
                continue
            # blinkpy aggiunge soltanto: si svuota l'elenco per non mostrare clip già eliminate
            manifest = sync._local_storage["manifest"]
            previous = set(manifest)
            manifest.clear()
            if not await sync.update_local_storage_manifest():
                manifest.update(previous)
                raise BackendError(
                    "Il Sync Module è occupato o non risponde (gestisce una richiesta "
                    "alla volta). Riprova tra qualche secondo.",
                    503,
                )
            for item in manifest:
                created = item.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=dt.timezone.utc)
                if created < cutoff:
                    continue
                cid = f"l{sync.network_id}-{item.id}"
                self.clip_index[cid] = {"kind": "local", "item": item, "sync": sync}
                out.append(
                    {
                        "id": cid,
                        "source": "local",
                        "camera": item.name,
                        "created_at": created.isoformat(),
                        "has_thumb": False,
                    }
                )

        out.sort(key=lambda c: c["created_at"] or "", reverse=True)
        return out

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

    async def clip_file(self, clip_id: str) -> Path:
        """Scarica la clip nella cache locale (serve per poter scorrere il video)."""
        clip = self._clip(clip_id)
        path = self.cache_dir / f"{clip_id}.mp4"
        if path.exists() and path.stat().st_size > 0:
            return path
        if clip["kind"] == "cloud":
            url = self.blink.urls.base_url + clip["entry"]["media"]
            resp = await api.http_get(self.blink, url, stream=True, json=False)
            if resp is None or resp.status != 200:
                raise BackendError("Download della clip non riuscito.")
            path.write_bytes(await resp.read())
        else:
            item = clip["item"]
            # il Sync Module deve prima caricare la clip sui server Blink
            await item.prepare_download(self.blink)
            if not await item.download_video(self.blink, str(path)):
                path.unlink(missing_ok=True)
                raise BackendError("Download dal Sync Module non riuscito.")
        return path

    async def delete_clips(self, ids: list[str]):
        deleted, failed = [], []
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

        for cid in local:
            clip = self.clip_index[cid]
            if await clip["item"].delete_video(self.blink):
                clip["sync"]._local_storage["manifest"].discard(clip["item"])
                deleted.append(cid)
            else:
                failed.append(cid)

        for cid in deleted:
            self.clip_index.pop(cid, None)
            (self.cache_dir / f"{cid}.mp4").unlink(missing_ok=True)
        return {"deleted": deleted, "failed": failed}
