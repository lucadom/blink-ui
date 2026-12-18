# Blink Web

Interfaccia web locale per le telecamere Amazon Blink: diretta, clip salvate (riproduzione,
download, eliminazione), foto di anteprima, attivazione/disattivazione del sistema e del
rilevamento movimento.

Blink non offre API pubbliche: l'app usa la libreria non ufficiale
[blinkpy](https://github.com/fronzbot/blinkpy), che imita l'app mobile. Può smettere di
funzionare se Amazon cambia i propri server (in quel caso: `pip install -U blinkpy`).

## Avvio

Doppio clic su `start.cmd`, oppure:

```powershell
.venv\Scripts\python.exe server.py --open
```

Poi apri <http://127.0.0.1:8765>. Al primo accesso servono email, password e il codice di
verifica che Blink invia via SMS/email; dopo, la sessione viene ripristinata da sola.

Opzioni: `--host 127.0.0.1`, `--port 8765`, `--open` (apre il browser), `--demo` (dati finti,
senza account).

## Hosting su un server (Docker)

A ogni push su `main` la GitHub Action `.github/workflows/docker.yml` pubblica l'immagine
`ghcr.io/<utente>/<repository>:latest-dev`; a ogni release pubblica `latest` e i tag di versione.
Il nome dell'immagine in `docker-compose.yml` va adattato se il repository non si chiama `blink-ui`.

```sh
cp .env.example .env      # poi compila BLINK_UI_PASSWORD
docker compose up -d
```

Il container pubblica la porta 8765 (modificabile con `BLINK_UI_PORT`): il reverse proxy
(es. NPMplus) deve inoltrare lì il sottodominio, in HTTPS. Aprendo l'indirizzo viene chiesta
prima la password dell'app, poi (solo la prima volta) l'accesso all'account Blink con codice
di verifica. I token Blink restano nel volume `blink-ui-data`.

- **Password dell'app** (`BLINK_UI_PASSWORD`): il server tiene un'unica sessione Blink condivisa,
  quindi senza password chiunque raggiunga l'indirizzo vedrebbe le telecamere. Fuori da
  `127.0.0.1` il server si rifiuta di partire se non è impostata. Dopo 8 tentativi errati in
  10 minuti l'accesso si blocca temporaneamente. Cambiandola, le sessioni aperte decadono.
- "Esci" chiude la sessione del browser; "Scollega Blink" rimuove dal server i token dell'account.
- La diretta è una risposta HTTP lunga: l'app invia `X-Accel-Buffering: no`, che nginx rispetta,
  quindi sul proxy non servono impostazioni particolari (nemmeno i WebSocket).
- Per costruire l'immagine in locale invece di scaricarla: `docker build -t blink-ui .`

## Requisiti

- Python 3.12 (`py -3.12 -m venv .venv` + `pip install -r requirements.txt`; `start.cmd` lo fa da solo)
- `ffmpeg` nel PATH, solo per la diretta

## Note

- In locale il server ascolta solo su `127.0.0.1` e non chiede password.
- `data/blink_credentials.json` contiene i token di accesso (non la password). "Scollega Blink" lo cancella.
- `data/cache/` contiene le clip aperte di recente; viene ripulita dopo 7 giorni.
- La diretta non funziona dietro proxy aziendali che ispezionano il TLS (es. Zscaler): usa un
  protocollo proprietario sulla porta 443 che il proxy scarta. Clip e anteprime funzionano comunque.
- Le sessioni di diretta hanno una durata limitata da Blink e consumano batteria.

## Struttura

- `server.py`: API HTTP (FastAPI) e conversione della diretta con ffmpeg
- `blink_backend.py`: dialogo con Blink tramite blinkpy
- `demo_backend.py`: dati finti per `--demo`
- `static/`: interfaccia (HTML/CSS/JS senza build)
