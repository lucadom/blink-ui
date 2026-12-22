"""Blink Web: interfaccia web locale per le telecamere Amazon Blink.

Avvio:  .venv\\Scripts\\python server.py [--host 127.0.0.1] [--port 8765] [--open] [--demo]
Ambiente: BLINK_UI_PASSWORD, BLINK_UI_HOST, BLINK_UI_PORT, BLINK_UI_DATA,
BLINK_UI_SYNC_INTERVAL (minuti, 0 disabilita la sincronizzazione automatica),
BLINK_UI_WEBAUTHN_ORIGIN (origine HTTPS dell'app),
BLINK_UI_CLIPS_PAGE_SIZE (numero di clip mostrate per volta)
"""

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import shutil
import sys
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from blink_backend import BackendError, BlinkBackend
from clip_archive import ClipArchive
from demo_backend import DemoBackend
from passkeys import PasskeyStore
from sync_progress import SyncProgress

ROOT = Path(__file__).parent
DATA_DIR = Path(os.environ.get("BLINK_UI_DATA") or ROOT / "data")
CACHE_MAX_AGE = 7 * 24 * 3600
FFMPEG = shutil.which("ffmpeg")
DEMO = False

# Password dell'app (non quella di Blink): obbligatoria se il server è raggiungibile in rete.
PASSWORD = os.environ.get("BLINK_UI_PASSWORD") or None
COOKIE = "blink_ui_session"
SESSION_DAYS = 30
MAX_FAILURES = 8  # tentativi errati ammessi in FAILURE_WINDOW secondi
FAILURE_WINDOW = 600

log = logging.getLogger("blink-ui")
backend: BlinkBackend | DemoBackend = None
live_errors: dict[str, str] = {}
session_key = b""
failures: list[float] = []
sync_wakeup = asyncio.Event()
archive: ClipArchive = None
sync_progress: SyncProgress = None
passkeys: PasskeyStore | None = None
PASSKEY_CHALLENGE = "blink_webauthn_challenge"


def sync_interval_minutes() -> int:
    value = os.environ.get("BLINK_UI_SYNC_INTERVAL", "15")
    try:
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError
        minutes = int(value)
        if minutes > sys.maxsize // 60:
            raise ValueError
    except ValueError:
        raise ValueError(
            "BLINK_UI_SYNC_INTERVAL deve essere un numero intero non negativo di minuti."
        ) from None
    return minutes


def clips_page_size() -> int:
    value = os.environ.get("BLINK_UI_CLIPS_PAGE_SIZE", "50")
    try:
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError
        size = int(value)
        if not 1 <= size <= 9007199254740991:
            raise ValueError
    except ValueError:
        raise ValueError("BLINK_UI_CLIPS_PAGE_SIZE deve essere un numero intero positivo.") from None
    return size


async def sync_loop(interval_minutes: int):
    while True:
        started = time.monotonic()
        if backend.state == "ready":
            log.info("Sincronizzazione USB avviata.")
            if sync_progress:
                sync_progress.start()
            try:
                completed = await backend.sync_usb()
            except asyncio.CancelledError:
                log.info("Sincronizzazione USB interrotta per arresto del server.")
                if sync_progress:
                    sync_progress.finish("interrupted")
                raise
            except Exception:
                log.exception("Sincronizzazione USB non riuscita")
                if sync_progress:
                    sync_progress.finish("error")
            else:
                if sync_progress:
                    phase = "interrupted" if completed is False else (
                        "error" if sync_progress.failed or sync_progress.manifest_errors else "done"
                    )
                    sync_progress.finish(phase)
                log.info("Sincronizzazione USB terminata in %.1f secondi.", time.monotonic() - started)
        else:
            log.info("Sincronizzazione USB rinviata: account Blink non collegato.")
        try:
            await asyncio.wait_for(
                sync_wakeup.wait(),
                timeout=max(0, interval_minutes * 60 - (time.monotonic() - started)),
            )
            sync_wakeup.clear()
        except asyncio.TimeoutError:
            pass


def sign(expiry: int) -> str:
    return hmac.new(session_key, str(expiry).encode(), hashlib.sha256).hexdigest()


def authed(request: Request) -> bool:
    """Vero se non serve password o se il cookie di sessione è valido e non scaduto."""
    if not PASSWORD:
        return True
    expiry, _, signature = request.cookies.get(COOKIE, "").partition(".")
    if not expiry.isdigit() or int(expiry) < time.time():
        return False
    return hmac.compare_digest(signature, sign(int(expiry)))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global backend, session_key, archive, sync_progress, passkeys
    interval_minutes = sync_interval_minutes()
    clips_page_size()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if PASSWORD:
        key_file = DATA_DIR / "session.key"
        if not key_file.exists():
            key_file.write_bytes(secrets.token_bytes(32))
        # la chiave dipende dalla password: cambiandola, le sessioni aperte decadono
        session_key = hashlib.sha256(key_file.read_bytes() + PASSWORD.encode()).digest()
    origin = os.environ.get("BLINK_UI_WEBAUTHN_ORIGIN", "").strip()
    if origin and not PASSWORD:
        raise ValueError("BLINK_UI_WEBAUTHN_ORIGIN richiede BLINK_UI_PASSWORD.")
    passkeys = PasskeyStore(DATA_DIR, origin) if origin else None
    archive = ClipArchive(DATA_DIR, FFMPEG)
    sync_progress = SyncProgress(interval_minutes)
    backend = (DemoBackend(DATA_DIR, FFMPEG, archive, sync_progress) if DEMO
               else BlinkBackend(DATA_DIR, archive, sync_progress))
    for f in (DATA_DIR / "cache").glob("*.mp4"):
        if time.time() - f.stat().st_mtime > CACHE_MAX_AGE:
            f.unlink(missing_ok=True)
    for f in (DATA_DIR / "cache" / "frames").glob("*.jpg"):
        if time.time() - f.stat().st_mtime > CACHE_MAX_AGE:
            f.unlink(missing_ok=True)
    await backend.startup()
    sync_wakeup.clear()
    if interval_minutes:
        log.info("Job USB abilitato: intervallo %d minuti.", interval_minutes)
    else:
        log.info("Job USB disabilitato (BLINK_UI_SYNC_INTERVAL=0).")
    task = asyncio.create_task(sync_loop(interval_minutes)) if interval_minutes else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await backend.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.exception_handler(BackendError)
async def backend_error(request: Request, err: BackendError):
    return JSONResponse({"error": err.message}, status_code=err.status)


@app.middleware("http")
async def guard(request: Request, call_next):
    """Le API richiedono prima la password dell'app, poi una sessione Blink attiva."""
    path = request.url.path
    if path.startswith("/api/"):
        open_app = ("/api/status", "/api/unlock", "/api/lock",
                    "/api/passkeys/auth/options", "/api/passkeys/auth/verify")
        if path not in open_app and not authed(request):
            return JSONResponse(
                {"error": "Password dell'app richiesta.", "locked": True}, status_code=401
            )
        blink_open = ("/api/status", "/api/unlock", "/api/lock", "/api/login", "/api/2fa", "/api/logout")
        if path not in blink_open and not path.startswith("/api/passkeys") and backend.state != "ready":
            return JSONResponse({"error": "Accesso a Blink richiesto."}, status_code=401)
    try:
        return await call_next(request)
    except BackendError:
        raise
    except Exception:
        log.exception("Errore non gestito su %s", path)
        return JSONResponse(
            {"error": "Errore inatteso nel dialogo con Blink (vedi log del server)."},
            status_code=502,
        )


# ---------- accesso ----------


class Login(BaseModel):
    email: str
    password: str


class Code(BaseModel):
    code: str


class Flag(BaseModel):
    enabled: bool


class Ids(BaseModel):
    ids: list[str]


class Password(BaseModel):
    password: str


class PasskeyRegistration(BaseModel):
    password: str
    name: str = Field(min_length=1, max_length=60)


class PasskeyCredential(BaseModel):
    credential: dict[str, Any]


class PasskeyDeletion(BaseModel):
    password: str
    id: str = Field(min_length=1, max_length=2048)


@app.get("/api/status")
async def status(request: Request):
    if not authed(request):
        return {"locked": True, "demo": DEMO, "protected": bool(PASSWORD), "passkeys": bool(passkeys)}
    return {
        "locked": False,
        "protected": bool(PASSWORD),
        "state": backend.state,
        "demo": DEMO,
        "live": bool(FFMPEG),
        "frames": bool(FFMPEG and archive.ffprobe),
        "passkeys": bool(passkeys),
        "clips_page_size": clips_page_size(),
    }


def check_unlock_rate():
    now = time.time()
    failures[:] = [t for t in failures if now - t < FAILURE_WINDOW]
    if len(failures) >= MAX_FAILURES:
        raise BackendError("Troppi tentativi errati: riprova tra qualche minuto.", 429)


def check_app_password(password: str, request: Request):
    check_unlock_rate()
    if not PASSWORD or not hmac.compare_digest(password.encode(), PASSWORD.encode()):
        failures.append(time.time())
        log.warning("Password dell'app errata da %s", request.client.host if request.client else "?")
        raise BackendError("Password errata.", 401)


def session_response(request: Request, secure: bool | None = None):
    expiry = int(time.time()) + SESSION_DAYS * 86400
    response = JSONResponse({"ok": True})
    response.set_cookie(
        COOKIE,
        f"{expiry}.{sign(expiry)}",
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https" if secure is None else secure,
    )
    return response


@app.post("/api/unlock")
async def unlock(body: Password, request: Request):
    check_app_password(body.password, request)
    return session_response(request)


@app.post("/api/lock")
async def lock():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE)
    return response


def require_passkeys(request: Request, check_origin: bool = True) -> PasskeyStore:
    if passkeys is None:
        raise BackendError("Passkey non configurate sul server.", 404)
    if check_origin and request.headers.get("origin") != passkeys.origin:
        raise BackendError("Origine non autorizzata per le passkey.", 403)
    return passkeys


def challenge_response(options: dict, token: str, store: PasskeyStore):
    response = JSONResponse(options, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        PASSKEY_CHALLENGE, token, max_age=120, httponly=True, samesite="strict",
        secure=store.origin.startswith("https://"), path="/api/passkeys",
    )
    return response


def clear_passkey_challenge(response: JSONResponse, store: PasskeyStore):
    response.delete_cookie(
        PASSKEY_CHALLENGE, path="/api/passkeys", httponly=True, samesite="strict",
        secure=store.origin.startswith("https://"),
    )


@app.get("/api/passkeys")
async def list_passkeys(request: Request):
    store = require_passkeys(request, check_origin=False)
    return JSONResponse({"credentials": store.listed_credentials()}, headers={"Cache-Control": "no-store"})


@app.post("/api/passkeys/register/options")
async def passkey_register_options(body: PasskeyRegistration, request: Request):
    store = require_passkeys(request)
    check_app_password(body.password, request)
    name = body.name.strip()
    if not name:
        raise BackendError("Inserisci un nome per la passkey.", 400)
    options, token = store.registration_options(name, request.cookies.get(COOKIE, ""))
    return challenge_response(options, token, store)


@app.post("/api/passkeys/register/verify")
async def passkey_register_verify(body: PasskeyCredential, request: Request):
    store = require_passkeys(request)
    store.register(request.cookies.get(PASSKEY_CHALLENGE, ""),
                   request.cookies.get(COOKIE, ""), body.credential)
    log.info("Passkey registrata.")
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    clear_passkey_challenge(response, store)
    return response


@app.post("/api/passkeys/auth/options")
async def passkey_auth_options(request: Request):
    store = require_passkeys(request)
    check_unlock_rate()
    options, token = store.authentication_options()
    return challenge_response(options, token, store)


@app.post("/api/passkeys/auth/verify")
async def passkey_auth_verify(body: PasskeyCredential, request: Request):
    store = require_passkeys(request)
    check_unlock_rate()
    try:
        store.authenticate(request.cookies.get(PASSKEY_CHALLENGE, ""), body.credential)
    except BackendError as err:
        if err.status == 401:
            failures.append(time.time())
        raise
    response = session_response(request, secure=store.origin.startswith("https://"))
    response.headers["Cache-Control"] = "no-store"
    clear_passkey_challenge(response, store)
    return response


@app.post("/api/passkeys/delete")
async def delete_passkey(body: PasskeyDeletion, request: Request):
    store = require_passkeys(request)
    check_app_password(body.password, request)
    store.delete(body.id)
    log.info("Passkey rimossa.")
    return {"ok": True}


@app.post("/api/login")
async def login(body: Login):
    await backend.login(body.email.strip(), body.password)
    if backend.state == "ready":
        sync_wakeup.set()
    return {"state": backend.state}


@app.post("/api/2fa")
async def twofa(body: Code):
    await backend.verify(body.code.strip())
    if backend.state == "ready":
        sync_wakeup.set()
    return {"state": backend.state}


@app.post("/api/logout")
async def logout():
    await backend.logout()
    return {"state": backend.state}


# ---------- telecamere ----------


@app.get("/api/overview")
async def overview(refresh: bool = False):
    return await backend.overview(refresh)


@app.get("/api/cameras/{cam_id}/thumbnail")
async def thumbnail(cam_id: str):
    return Response(await backend.thumbnail(cam_id), media_type="image/jpeg")


@app.post("/api/cameras/{cam_id}/snapshot")
async def snapshot(cam_id: str):
    await backend.snapshot(cam_id)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/motion")
async def motion(cam_id: str, body: Flag):
    await backend.set_motion(cam_id, body.enabled)
    return {"ok": True}


@app.post("/api/networks/{network_id}/arm")
async def arm(network_id: str, body: Flag):
    await backend.set_armed(network_id, body.enabled)
    return {"ok": True}


async def remux(packets):
    """MPEG-TS di Blink -> MP4 frammentato che il tag <video> riproduce in streaming."""
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-fflags", "nobuffer", "-probesize", "1000000", "-analyzeduration", "1000000",
        "-f", "mpegts", "-i", "pipe:0",
        "-c:v", "copy", "-c:a", "aac",
        "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration", "200000", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip

    async def feed():
        try:
            async for chunk in packets:
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            await packets.aclose()  # chiude la sessione live su Blink
            try:
                proc.stdin.close()
            except Exception:
                pass

    feeder = asyncio.create_task(feed())
    try:
        while data := await proc.stdout.read(65536):
            yield data
    finally:
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


@app.get("/api/cameras/{cam_id}/live")
async def live(cam_id: str):
    if not FFMPEG:
        raise BackendError("ffmpeg non trovato nel PATH: la diretta non è disponibile.", 501)
    live_errors.pop(cam_id, None)
    try:
        packets = await backend.open_live(cam_id)
        # aspetta il primo pacchetto video: senza, ffmpeg fallirebbe senza spiegazioni
        try:
            first = await asyncio.wait_for(anext(packets), 30)
        except (StopAsyncIteration, asyncio.TimeoutError, OSError) as err:
            await packets.aclose()
            log.error("Diretta %s: nessun video dalla relay Blink (%r)", cam_id, err)
            raise BackendError(
                "Blink ha accettato la richiesta ma il server video ha chiuso la "
                "connessione senza inviare immagini. Succede tipicamente dietro un "
                "proxy o firewall aziendale che ispeziona il traffico cifrato "
                "(es. Zscaler): la diretta usa un protocollo proprietario che viene "
                "bloccato. Prova da una rete senza ispezione TLS."
            ) from err
    except BackendError as err:
        live_errors[cam_id] = err.message
        raise

    async def with_first():
        try:
            yield first
            async for chunk in packets:
                yield chunk
        finally:
            await packets.aclose()

    return StreamingResponse(
        remux(with_first()),
        media_type="video/mp4",
        # X-Accel-Buffering: chiede a nginx (es. NPMplus) di non accumulare la diretta
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/cameras/{cam_id}/live-error")
async def live_error(cam_id: str):
    """Il tag <video> non mostra il motivo di un errore: il browser lo chiede qui."""
    return {"error": live_errors.get(cam_id)}


# ---------- clip ----------


def enrich_clips(clips):
    for clip in clips:
        clip.update(archive.local_info(clip["id"], backend.local_video(clip["id"])))
        if clip["source"] == "local":
            clip["frame_error"] = False
    return clips


def clip_days(days: int):
    return 0 if days == 0 else max(1, min(days, 365))


@app.get("/api/clips")
async def clips(days: int = 7):
    return enrich_clips(await backend.clips(clip_days(days)))


@app.get("/api/clips/local")
async def local_clips(days: int = 7):
    instance, revision = sync_progress.instance, sync_progress.revision
    result = enrich_clips(await backend.archived_clips(clip_days(days)))
    return JSONResponse({"clips": result, "instance": instance, "revision": revision},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/clips/cloud")
async def cloud_clips(days: int = 7):
    instance, revision = sync_progress.instance, sync_progress.revision
    result = enrich_clips(await backend.cloud_clips(clip_days(days)))
    return JSONResponse({"clips": result, "instance": instance, "revision": revision},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/clips/usb")
async def usb_clips(days: int = 7):
    instance, revision = sync_progress.instance, sync_progress.revision
    result = enrich_clips(await backend.usb_clips_filtered(clip_days(days)))
    return JSONResponse({"clips": result, "instance": instance, "revision": revision},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/sync-progress")
async def get_sync_progress(after: int | None = None, instance: str | None = None):
    return JSONResponse(sync_progress.snapshot(after, instance), headers={"Cache-Control": "no-store"})


@app.get("/api/clips/{clip_id}/thumbnail")
async def clip_thumbnail(clip_id: str):
    return Response(
        await backend.clip_thumbnail(clip_id),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.get("/api/clips/{clip_id}/video")
async def clip_video(clip_id: str, name: str = ""):
    path = await backend.clip_file(clip_id)
    fields = archive.local_info(clip_id, path)
    if path == archive.video(clip_id):
        fields.update(synced=True, frame_error=False)
    sync_progress.emit("patch", clip_id, fields=fields)
    filename = re.sub(r"[^\w.-]+", "_", name) + ".mp4" if name else None
    return FileResponse(path, media_type="video/mp4", filename=filename)


@app.get("/api/clips/{clip_id}/frames/{index}")
async def clip_frame(clip_id: str, index: int):
    if not 0 <= index < 4:
        raise BackendError("Anteprima non trovata.", 404)
    path = await backend.clip_file(clip_id)
    local = path == archive.video(clip_id)
    fields = archive.local_info(clip_id, path)
    if local:
        fields["synced"] = True
    sync_progress.emit("patch", clip_id, fields=fields)
    had_frames = archive.frames_ready(clip_id)
    try:
        frames = await archive.frames(clip_id, path)
    except BackendError:
        fields = archive.local_info(clip_id, path)
        if local:
            fields["frame_error"] = True
        sync_progress.emit("patch", clip_id, fields=fields)
        raise
    if not had_frames and path.is_file():
        fields = archive.local_info(clip_id, path)
        if local:
            fields["frame_error"] = False
        sync_progress.emit("patch", clip_id, fields=fields)
    return FileResponse(frames[index], media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/clips/delete")
async def delete_clips(body: Ids):
    result = await backend.delete_clips(body.ids)
    for cid in result["deleted"]:
        if cid.startswith("l") and archive.video(cid).is_file():
            sync_progress.emit("patch", cid, fields={"remote": False, "synced": True})
        else:
            sync_progress.emit("remove", cid)
    return result


@app.post("/api/clips/delete-usb")
async def delete_usb_copies(body: Ids):
    result = await backend.delete_usb_copies(body.ids)
    for cid in result["deleted"]:
        sync_progress.emit("remove", cid)
    return result


@app.get("/cameras", include_in_schema=False)
@app.get("/cameras/", include_in_schema=False)
@app.get("/clips", include_in_schema=False)
@app.get("/clips/", include_in_schema=False)
async def app_page():
    return FileResponse(ROOT / "static" / "index.html", media_type="text/html")


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Blink Web")
    parser.add_argument("--host", default=os.environ.get("BLINK_UI_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BLINK_UI_PORT", 8765)))
    parser.add_argument("--open", action="store_true", help="apre il browser all'avvio")
    parser.add_argument("--demo", action="store_true", help="dati finti, senza account Blink")
    args = parser.parse_args()
    DEMO = args.demo
    logging.basicConfig(level=logging.INFO)

    try:
        local_only = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        local_only = args.host == "localhost"
    if not local_only and not PASSWORD:
        sys.exit(
            "Rifiuto di avviarmi: con --host diverso da 127.0.0.1 chiunque in rete vedrebbe "
            "le telecamere. Imposta la variabile d'ambiente BLINK_UI_PASSWORD."
        )

    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}"
    print(f"Blink Web{' (DEMO)' if DEMO else ''} in ascolto su {url}", flush=True)
    if args.open:
        webbrowser.open(url)
    # proxy_headers: dietro un reverse proxy HTTPS il cookie di sessione viene marcato Secure
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
