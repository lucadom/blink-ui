"""Registrazione e verifica WebAuthn per lo sblocco dell'app."""

import datetime as dt
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    parse_authentication_credential_json,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from blink_backend import BackendError


def parse_origin(value: str) -> tuple[str, str]:
    try:
        url = urlsplit(value)
        hostname = url.hostname
        port = url.port
        if (not hostname or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError
        host = hostname.encode("idna").decode("ascii").lower()
        if (len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )):
            raise ValueError
        if url.scheme != "https" and not (url.scheme == "http" and host == "localhost"):
            raise ValueError
        if re.fullmatch(r"[0-9.]+", host):
            raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        suffix = f":{port}" if port and port != (443 if url.scheme == "https" else 80) else ""
        return f"{url.scheme}://{host}{suffix}", host
    except (ValueError, UnicodeError):
        raise ValueError(
            "BLINK_UI_WEBAUTHN_ORIGIN deve essere un'origine HTTPS senza percorso "
            "(oppure http://localhost per lo sviluppo)."
        ) from None


class PasskeyStore:
    def __init__(self, data_dir: Path, origin: str):
        self.origin, self.rp_id = parse_origin(origin)
        self.path = data_dir / "passkeys.json"
        self.challenges: dict[str, dict] = {}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.data.get("credentials"), list):
                raise ValueError("Archivio passkey non valido.")
            if len(base64url_to_bytes(self.data["user_id"])) != 32:
                raise ValueError("Archivio passkey non valido.")
        else:
            self.data = {"user_id": bytes_to_base64url(secrets.token_bytes(32)), "credentials": []}

    def save(self):
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".passkeys.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(self.data, file, ensure_ascii=False)
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def credentials(self):
        return [c for c in self.data["credentials"] if c["rp_id"] == self.rp_id]

    def listed_credentials(self):
        return [{"id": c["id"], "name": c["name"], "created_at": c["created_at"]}
                for c in self.credentials()]

    def new_challenge(self, kind: str, challenge: bytes, session: str = "", name: str = ""):
        now = time.monotonic()
        self.challenges = {k: v for k, v in self.challenges.items() if v["expires"] > now}
        if len(self.challenges) >= 1024:
            raise BackendError("Troppe richieste passkey in corso. Riprova più tardi.", 429)
        token = secrets.token_urlsafe(32)
        self.challenges[token] = {
            "kind": kind, "challenge": challenge, "expires": now + 120,
            "session": session, "name": name,
        }
        return token

    def take_challenge(self, token: str, kind: str, session: str = ""):
        pending = self.challenges.pop(token, None)
        if (not pending or pending["expires"] <= time.monotonic() or pending["kind"] != kind
                or not secrets.compare_digest(pending["session"].encode(), session.encode())):
            raise BackendError("Richiesta passkey scaduta o non valida. Riprova.", 400)
        return pending

    def registration_options(self, name: str, session: str):
        if len(self.data["credentials"]) >= 50:
            raise BackendError("Limite di passkey raggiunto.", 400)
        options = generate_registration_options(
            rp_id=self.rp_id, rp_name="Blink Web", user_name="blink-web",
            user_display_name="Blink Web",
            user_id=base64url_to_bytes(self.data["user_id"]),
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"]))
                for c in self.credentials()
            ],
        )
        token = self.new_challenge("register", options.challenge, session, name)
        return json.loads(options_to_json(options)), token

    def register(self, token: str, session: str, credential: dict):
        pending = self.take_challenge(token, "register", session)
        try:
            verified = verify_registration_response(
                credential=credential, expected_challenge=pending["challenge"],
                expected_rp_id=self.rp_id, expected_origin=self.origin,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, TypeError, KeyError) as err:
            raise BackendError("Registrazione passkey non valida o non verificata.", 400) from err
        cid = bytes_to_base64url(verified.credential_id)
        if any(c["id"] == cid for c in self.credentials()):
            raise BackendError("Questa passkey è già registrata.", 409)
        self.data["credentials"].append({
            "id": cid, "public_key": bytes_to_base64url(verified.credential_public_key),
            "sign_count": verified.sign_count, "rp_id": self.rp_id, "name": pending["name"],
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        })
        try:
            self.save()
        except OSError:
            self.data["credentials"].pop()
            raise

    def authentication_options(self):
        if not self.credentials():
            raise BackendError("Nessuna passkey registrata: accedi con la password.", 404)
        options = generate_authentication_options(
            rp_id=self.rp_id, user_verification=UserVerificationRequirement.REQUIRED,
        )
        token = self.new_challenge("authenticate", options.challenge)
        return json.loads(options_to_json(options)), token

    def authenticate(self, token: str, credential: dict):
        pending = self.take_challenge(token, "authenticate")
        try:
            parsed = parse_authentication_credential_json(credential)
            cid = bytes_to_base64url(parsed.raw_id)
            stored = next((c for c in self.credentials() if c["id"] == cid), None)
            if stored is None:
                raise ValueError("Credenziale sconosciuta")
            verified = verify_authentication_response(
                credential=parsed, expected_challenge=pending["challenge"],
                expected_rp_id=self.rp_id, expected_origin=self.origin,
                credential_public_key=base64url_to_bytes(stored["public_key"]),
                credential_current_sign_count=stored["sign_count"],
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, TypeError, KeyError) as err:
            raise BackendError("Passkey non valida o verifica del dispositivo non riuscita.", 401) from err
        previous = stored["sign_count"]
        stored["sign_count"] = verified.new_sign_count
        try:
            self.save()
        except OSError:
            stored["sign_count"] = previous
            raise

    def delete(self, credential_id: str):
        credential = next((c for c in self.credentials() if c["id"] == credential_id), None)
        if credential is None:
            raise BackendError("Passkey non trovata.", 404)
        self.data["credentials"].remove(credential)
        try:
            self.save()
        except OSError:
            self.data["credentials"].append(credential)
            raise
