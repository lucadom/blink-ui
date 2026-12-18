"""Blink Web: interfaccia web locale per le telecamere Amazon Blink.

Avvio:  .venv\\Scripts\\python server.py [--host 127.0.0.1] [--port 8765] [--open] [--demo]
Ambiente: BLINK_UI_PASSWORD (password dell'app), BLINK_UI_HOST, BLINK_UI_PORT, BLINK_UI_DATA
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

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from blink_backend import BackendError, BlinkBackend
from demo_backend import DemoBackend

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
    global backend, session_key
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if PASSWORD:
        key_file = DATA_DIR / "session.key"
        if not key_file.exists():
            key_file.write_bytes(secrets.token_bytes(32))
        # la chiave dipende dalla password: cambiandola, le sessioni aperte decadono
        session_key = hashlib.sha256(key_file.read_bytes() + PASSWORD.encode()).digest()
    backend = DemoBackend(DATA_DIR, FFMPEG) if DEMO else BlinkBackend(DATA_DIR)
    for f in (DATA_DIR / "cache").glob("*.mp4"):
        if time.time() - f.stat().st_mtime > CACHE_MAX_AGE:
            f.unlink(missing_ok=True)
    await backend.startup()
    yield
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
        if path not in ("/api/status", "/api/unlock", "/api/lock") and not authed(request):
            return JSONResponse(
                {"error": "Password dell'app richiesta.", "locked": True}, status_code=401
            )
        blink_open = ("/api/status", "/api/unlock", "/api/lock", "/api/login", "/api/2fa", "/api/logout")
        if path not in blink_open and backend.state != "ready":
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


@app.get("/api/status")
async def status(request: Request):
    if not authed(request):
        return {"locked": True, "demo": DEMO}
    return {
        "locked": False,
        "protected": bool(PASSWORD),
        "state": backend.state,
        "demo": DEMO,
        "live": bool(FFMPEG),
    }


@app.post("/api/unlock")
async def unlock(body: Password, request: Request):
    now = time.time()
    failures[:] = [t for t in failures if now - t < FAILURE_WINDOW]
    if len(failures) >= MAX_FAILURES:
        raise BackendError("Troppi tentativi errati: riprova tra qualche minuto.", 429)
    if not PASSWORD or not hmac.compare_digest(body.password.encode(), PASSWORD.encode()):
        failures.append(now)
        log.warning("Password dell'app errata da %s", request.client.host if request.client else "?")
        raise BackendError("Password errata.", 401)
    expiry = int(now) + SESSION_DAYS * 86400
    response = JSONResponse({"ok": True})
    response.set_cookie(
        COOKIE,
        f"{expiry}.{sign(expiry)}",
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@app.post("/api/lock")
async def lock():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE)
    return response


@app.post("/api/login")
async def login(body: Login):
    await backend.login(body.email.strip(), body.password)
    return {"state": backend.state}


@app.post("/api/2fa")
async def twofa(body: Code):
    await backend.verify(body.code.strip())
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


@app.get("/api/clips")
async def clips(days: int = 7):
    return await backend.clips(max(1, min(days, 365)))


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
    filename = re.sub(r"[^\w.-]+", "_", name) + ".mp4" if name else None
    return FileResponse(path, media_type="video/mp4", filename=filename)


@app.post("/api/clips/delete")
async def delete_clips(body: Ids):
    return await backend.delete_clips(body.ids)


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
