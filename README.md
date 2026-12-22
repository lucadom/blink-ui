# Blink Web

Interfaccia web locale per le telecamere Amazon Blink: diretta, clip salvate (riproduzione,
download, eliminazione), foto di anteprima, attivazione/disattivazione del sistema e del
rilevamento movimento.

Blink non offre API pubbliche: l'app usa la libreria non ufficiale
[blinkpy](https://github.com/fronzbot/blinkpy), che imita l'app mobile. Può smettere di
funzionare se Amazon cambia i propri server (in quel caso: `pip install -U blinkpy`).

## Avvio

Su Windows, doppio clic su `start.cmd`, oppure:

```powershell
.venv\Scripts\python.exe server.py --open
```

Su Linux:

```sh
./start.sh
```

Al primo avvio viene creato `.venv` e vengono installate le dipendenze. Entrambi gli
script accettano le opzioni indicate sotto, ad esempio `./start.sh --demo`.

Poi apri <http://127.0.0.1:8765>. Al primo accesso servono email, password e il codice di
verifica che Blink invia via SMS/email; dopo, la sessione viene ripristinata da sola.

Opzioni: `--host 127.0.0.1`, `--port 8765`, `--open` (apre il browser), `--demo` (dati finti,
senza account).

L'intervallo della sincronizzazione USB si imposta con `BLINK_UI_SYNC_INTERVAL`, in minuti:
il valore predefinito è `15`, mentre `0` disabilita il job automatico. Ad esempio, su Linux:

```sh
BLINK_UI_SYNC_INTERVAL=30 ./start.sh
```

Le clip USB restano comunque visibili e possono essere scaricate aprendole.

La pagina Clip mostra inizialmente 50 video e ne aggiunge altri scorrendo verso il
basso. Il numero per caricamento si configura con `BLINK_UI_CLIPS_PAGE_SIZE`,
un intero positivo; ad esempio `BLINK_UI_CLIPS_PAGE_SIZE=100 ./start.sh`.
In Docker imposta la variabile nel file `.env` e ricrea il container.
Le sezioni hanno indirizzi dedicati (`/cameras` e `/clips`), utilizzabili anche
per ricaricare la pagina o navigare avanti e indietro nel browser. La PWA riapre
l'ultima sezione visitata su quel dispositivo; i filtri vengono reimpostati.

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
Per modificare l'intervallo USB, imposta `BLINK_UI_SYNC_INTERVAL` nel file `.env` e
ricrea il container con `docker compose up -d`.
L'attività del job è visibile nel terminale o, con Docker, tramite `docker compose logs -f blink-ui`.

- **Password dell'app** (`BLINK_UI_PASSWORD`): il server tiene un'unica sessione Blink condivisa,
  quindi senza password chiunque raggiunga l'indirizzo vedrebbe le telecamere. Fuori da
  `127.0.0.1` il server si rifiuta di partire se non è impostata. Dopo 8 tentativi errati in
  10 minuti l'accesso si blocca temporaneamente. Cambiandola, le sessioni aperte decadono.
- "Esci" chiude la sessione del browser; "Scollega Blink" rimuove dal server i token dell'account.
- La diretta è una risposta HTTP lunga: l'app invia `X-Accel-Buffering: no`, che nginx rispetta,
  quindi sul proxy non servono impostazioni particolari (nemmeno i WebSocket).
- Per costruire l'immagine in locale invece di scaricarla: `docker build -t blink-ui .`

## App installabile e sblocco con passkey

L'interfaccia può essere installata come app: su Android usa «Installa app» o
«Aggiungi a schermata Home» dal browser; su iPhone/iPad aprila in Safari e scegli
«Condividi» → «Aggiungi alla schermata Home». L'installazione richiede HTTPS
(oppure `localhost` per lo sviluppo) e il supporto del browser. L'app conserva
solo l'interfaccia per mostrare un messaggio offline: clip, telecamere e API
richiedono comunque la connessione al server.

Per abilitare lo sblocco con passkey, imposta sia `BLINK_UI_PASSWORD` sia
`BLINK_UI_WEBAUTHN_ORIGIN` sull'origine HTTPS esatta usata dal dispositivo, ad
esempio nel `.env` di Docker:

```sh
BLINK_UI_PASSWORD=una-password-lunga-e-unica
BLINK_UI_WEBAUTHN_ORIGIN=https://blink.example.com
```

Ricrea poi il container con `docker compose up -d`. Usa un dominio stabile e un
certificato HTTPS valido: la porta, se non standard, fa parte dell'origine.
La configurazione non accetta indirizzi IP. Per provare sullo stesso PC:

```sh
BLINK_UI_PASSWORD=una-password-di-prova BLINK_UI_WEBAUTHN_ORIGIN=http://localhost:8765 ./start.sh
```

In questo caso apri **http://localhost:8765**, non l'indirizzo `127.0.0.1`
eventualmente aperto automaticamente. Senza la variabile dell'origine le passkey
sono disabilitate; senza password il server rifiuta di abilitarle.

Accedi con la password dell'app, apri «Passkey», inserisci un nome e conferma
nuovamente la password. Il dispositivo chiederà volto, impronta o PIN, secondo
le sue impostazioni. Alla successiva sessione bloccata o scaduta potrai usare
«Sblocca con passkey»; la sessione dura 30 giorni e la password rimane disponibile
come alternativa. La passkey può essere sincronizzata dal gestore del dispositivo.
Lo sblocco dell'app non sostituisce l'eventuale accesso all'account Blink.

La gestione «Passkey» consente anche di revocare ogni dispositivo, confermando
la password. Cambiare la password invalida le sessioni ma **non revoca le passkey**:
in caso di dispositivo perso o compromesso rimuovile esplicitamente dalla gestione
e, se necessario, anche dal gestore passkey. Le chiavi pubbliche sono conservate
in `data/passkeys.json` (nel volume `/data` in Docker): conserva il volume per
mantenere le registrazioni.

## Requisiti

- Python 3.12 (`py -3.12 -m venv .venv` + `pip install -r requirements.txt`; `start.cmd` lo fa da solo)
- `ffmpeg` e `ffprobe` nel PATH, per la diretta e le anteprime delle clip

## Note

- In locale il server ascolta solo su `127.0.0.1` e non chiede password.
- `data/blink_credentials.json` contiene i token di accesso (non la password). "Scollega Blink" lo cancella.
- `data/cache/` contiene le clip aperte di recente; viene ripulita dopo 7 giorni.
- Quando il job è abilitato e l'account Blink è collegato, le clip USB vengono copiate
  ogni `BLINK_UI_SYNC_INTERVAL` minuti in `data/usb/` insieme ai metadati e a quattro
  fotogrammi, partendo dalle più recenti. La prima sincronizzazione parte anche all'accesso
  e può richiedere tempo e spazio su disco.
  Le copie non vengono eliminate automaticamente, nemmeno quando la clip sparisce dal
  Sync Module o viene eliminata dall'app con "Elimina da Blink". Per eliminarle
  definitivamente usa "Elimina USB e copie locali": rimuove anche la clip dal Sync Module,
  se ancora presente, e le relative anteprime. Se il Sync Module non risponde, la copia
  locale viene conservata. Le clip non ancora copiate restano visibili;
  scegli il periodo "Tutte" per vedere anche quelle più vecchie di un anno.
  La pagina Clip mostra l'avanzamento e aggiorna automaticamente video e anteprime
  durante il job, senza ricaricare la pagina. L'archivio locale viene mostrato subito,
  mentre gli elenchi cloud e USB vengono aggiornati separatamente in background.
  I conteggi sono indicati come parziali finché tutte le fonti non hanno risposto.
  La selezione riguarda prima le clip mostrate; un secondo pulsante permette di
  selezionare esplicitamente tutte quelle corrispondenti ai filtri.
  La paginazione alleggerisce la pagina, ma per calcolare i totali il server
  continua a leggere i metadati delle clip filtrate.
  I conteggi cloud/USB e lo spazio occupato
  si riferiscono alle clip caricate con i filtri selezionati; per il cloud vengono
  richieste fino a 19 pagine a Blink. Lo spazio comprende video, anteprime e metadati
  locali, ma non i download temporanei in corso.
  Le anteprime cloud vengono generate alla visualizzazione dell'elenco; senza ffmpeg e
  ffprobe le clip restano riproducibili ma non hanno i quattro fotogrammi.
- Conserva il volume `blink-ui-data` (o la directory `BLINK_UI_DATA`) per mantenere l'archivio.
- La diretta non funziona dietro proxy aziendali che ispezionano il TLS (es. Zscaler): usa un
  protocollo proprietario sulla porta 443 che il proxy scarta. Clip e anteprime funzionano comunque.
- Le sessioni di diretta hanno una durata limitata da Blink e consumano batteria.

## Struttura

- `server.py`: API HTTP (FastAPI) e conversione della diretta con ffmpeg
- `blink_backend.py`: dialogo con Blink tramite blinkpy
- `clip_archive.py`: archivio USB persistente e anteprime
- `passkeys.py`: registrazione e verifica delle passkey WebAuthn
- `demo_backend.py`: dati finti per `--demo`
- `static/`: interfaccia (HTML/CSS/JS senza build)
