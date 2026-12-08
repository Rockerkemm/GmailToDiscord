"""Gmail OAuth: loading and refreshing the saved token, and the /connect sign-in flow.

The sign-in flow needs no open ports. Google redirects the browser to REDIRECT_URI, a
localhost port where nothing is listening. The page fails to load, but the address bar
holds the authorisation code, and the user pastes that address back into Discord.
"""

import json
import logging
import os
import threading
import time
from typing import Callable
from urllib.parse import parse_qs, urlparse

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

import storage

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
# Any localhost port works for Desktop-app clients. Avoid ports browsers block (e.g. 1, 21, 25).
REDIRECT_URI = "http://localhost:47615/"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FLOW_TTL = 600  # seconds a /connect link stays usable
MAX_CLIENT_SECRET_BYTES = 16 * 1024
CLIENT_FIELDS = ("client_id", "client_secret", "auth_uri", "token_uri")


class AuthRequired(Exception):
    """No usable Gmail token: someone with Manage Server needs to run /connect."""


class AuthFlowError(Exception):
    """A /connect attempt failed. The message is safe to show to the user."""


def parse_pasted_response(text: str) -> tuple[str | None, str | None, str | None]:
    """Extract (code, state, error) from what the user pasted.

    Accepts the full redirect URL, just its query string, or a bare code.
    """
    text = text.strip()
    if not text:
        return None, None, None
    if "://" in text:
        query = urlparse(text).query
    elif "code=" in text or "error=" in text:
        query = text.lstrip("?")
    else:
        return text, None, None
    params = parse_qs(query)

    def first(name: str) -> str | None:
        values = params.get(name)
        return values[0] if values else None

    return first("code"), first("state"), first("error")


def validate_client_config(config: object) -> str:
    """Check a parsed client_secret.json is a Desktop-app OAuth client. Returns the client ID."""
    if not isinstance(config, dict):
        raise AuthFlowError("That file isn't a Google `client_secret.json`.")
    if "installed" not in config:
        if "web" in config:
            raise AuthFlowError(
                "That's a *Web application* client. In Google Cloud Console, create an OAuth client "
                "of type **Desktop app** and upload its JSON instead."
            )
        raise AuthFlowError("That file isn't a Google `client_secret.json` (no `installed` section).")
    installed = config["installed"]
    missing = [f for f in CLIENT_FIELDS if not isinstance(installed, dict) or not installed.get(f)]
    if missing:
        raise AuthFlowError(f"`client_secret.json` is missing: {', '.join(missing)}.")
    if not str(installed["client_id"]).endswith(".apps.googleusercontent.com"):
        raise AuthFlowError("The client ID in that file doesn't look like a Google OAuth client ID.")
    return str(installed["client_id"])


class AuthManager:
    def __init__(self, client_secret_path: str, token_path: str, clock: Callable[[], float] = time.time):
        self.client_secret_path = client_secret_path
        self.token_path = token_path
        self._clock = clock
        self._lock = threading.Lock()
        self._creds: Credentials | None = None
        self._flows: dict[int, tuple[Flow, str, float]] = {}
        self._flows_lock = threading.Lock()

    # ----- saved token -------------------------------------------------------------

    def get_credentials(self) -> Credentials:
        """Return valid credentials, refreshing (and saving) them if needed. Blocking.

        Raises AuthRequired when there is no token or Google has rejected it.
        Transient failures (network, Google 5xx) are re-raised unchanged.
        """
        with self._lock:
            creds = self._creds
            if creds is None:
                creds = self._load()
            if not creds.valid:
                if not creds.refresh_token:
                    raise AuthRequired("The saved Gmail token has no refresh token.")
                try:
                    creds.refresh(Request())
                except RefreshError as e:
                    if getattr(e, "retryable", False):
                        raise
                    self._creds = None
                    raise AuthRequired(
                        f"Google rejected the saved Gmail token ({e}). It was probably revoked, "
                        "or it expired because the Google Cloud app is still in 'Testing' mode."
                    ) from e
                self._save(creds)
            self._creds = creds
            return creds

    def _load(self) -> Credentials:
        if not os.path.exists(self.token_path):
            raise AuthRequired("Gmail isn't connected yet.")
        try:
            return Credentials.from_authorized_user_file(self.token_path, SCOPES)
        except (ValueError, KeyError, OSError) as e:
            raise AuthRequired(f"The saved Gmail token couldn't be read ({e}).") from e

    def _save(self, creds: Credentials) -> None:
        storage.write_json(self.token_path, json.loads(creds.to_json()))
        log.info("Saved Gmail token to %s", self.token_path)

    def invalidate(self) -> None:
        """Forget the cached credentials so the next check re-reads token.json."""
        with self._lock:
            self._creds = None

    def disconnect(self) -> bool:
        """Revoke the Gmail sign-in at Google and delete token.json. Blocking.

        Returns True if Google confirmed the revocation (or there was nothing to revoke).
        """
        with self._lock:
            token = None
            if self._creds is not None:
                token = self._creds.refresh_token or self._creds.token
            if token is None:
                saved = storage.read_json(self.token_path, {})
                if isinstance(saved, dict):
                    token = saved.get("refresh_token") or saved.get("token")
            self._creds = None
            revoked = token is None
            if token:
                try:
                    resp = requests.post(REVOKE_URL, params={"token": token}, timeout=15)
                    # 400 means the token was already invalid, which is as good as revoked.
                    revoked = resp.status_code in (200, 400)
                except requests.RequestException as e:
                    log.warning("Couldn't revoke the Gmail token at Google: %s", e)
            try:
                os.remove(self.token_path)
            except FileNotFoundError:
                pass
        with self._flows_lock:
            self._flows.clear()
        log.info("Gmail disconnected (revoked at Google: %s)", revoked)
        return revoked

    def remove_client_secret(self) -> None:
        try:
            os.remove(self.client_secret_path)
        except FileNotFoundError:
            pass
        with self._flows_lock:
            self._flows.clear()

    # ----- /connect flow -----------------------------------------------------------

    def has_client_secret(self) -> bool:
        return os.path.exists(self.client_secret_path)

    def save_client_secret(self, raw: bytes) -> str:
        """Validate an uploaded client_secret.json and save it. Returns its client ID. Blocking.

        The saved Gmail sign-in (token.json) carries its own copy of the client details, so
        replacing this file doesn't disconnect Gmail; it's used for the next sign-in.
        """
        if len(raw) > MAX_CLIENT_SECRET_BYTES:
            raise AuthFlowError("That file is too big to be a `client_secret.json` (they're under 1 KB).")
        try:
            client_config = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            raise AuthFlowError("That file isn't valid JSON. Upload the `client_secret.json` downloaded from Google Cloud.")
        client_id = validate_client_config(client_config)
        storage.write_json(self.client_secret_path, {"installed": client_config["installed"]})
        with self._flows_lock:
            self._flows.clear()  # links made with the old client would no longer work
        log.info("Saved new client_secret.json")
        return client_id

    def start_flow(self, user_id: int) -> str:
        """Start a sign-in for ``user_id`` and return the Google URL to open. Blocking."""
        if not self.has_client_secret():
            raise AuthFlowError(
                "The bot doesn't have a Google client file yet. Run `/connect` again and attach the "
                "`client_secret.json` you downloaded from Google Cloud (OAuth client of type *Desktop app*) "
                "in the **client_secret** option."
            )
        try:
            with open(self.client_secret_path, encoding="utf-8") as f:
                client_config = json.load(f)
        except (OSError, ValueError) as e:
            raise AuthFlowError(
                f"The saved `client_secret.json` couldn't be read ({e}). Run `/connect` and attach it again."
            ) from e
        validate_client_config(client_config)

        flow = Flow.from_client_config(client_config, scopes=SCOPES, redirect_uri=REDIRECT_URI)
        url, state = flow.authorization_url(access_type="offline", prompt="consent")
        with self._flows_lock:
            self._prune_flows()
            self._flows[user_id] = (flow, state, self._clock())
        return url

    def finish_flow(self, user_id: int, pasted: str) -> Credentials:
        """Exchange the pasted redirect URL for a token and save it. Blocking."""
        with self._flows_lock:
            entry = self._flows.get(user_id)
            if entry is None or self._clock() - entry[2] > FLOW_TTL:
                self._flows.pop(user_id, None)
                raise AuthFlowError("This sign-in link has expired. Run `/connect` again.")
        flow, expected_state, _ = entry

        code, state, error = parse_pasted_response(pasted)
        if error:
            raise AuthFlowError(f"Google returned an error: `{error}`. Run `/connect` to try again.")
        if not code:
            raise AuthFlowError(
                "Couldn't find a code in what you pasted. Copy the whole address from the browser bar; "
                f"it starts with `{REDIRECT_URI}?`."
            )
        if state and state != expected_state:
            raise AuthFlowError(
                "That address came from an older `/connect` link. Use the most recent link, or run `/connect` again."
            )

        try:
            flow.fetch_token(code=code)
        except Warning as e:  # oauthlib raises this when the user unticks the Gmail permission
            raise AuthFlowError(
                "Gmail read access wasn't granted. Run `/connect` again and leave the "
                "*Read your email* box ticked on Google's consent screen."
            ) from e
        except Exception as e:
            raise AuthFlowError(
                f"Google didn't accept that code ({e}). Codes work once and expire after a few minutes; "
                "run `/connect` again."
            ) from e

        creds = flow.credentials
        if not creds.refresh_token:
            raise AuthFlowError("Google didn't return a refresh token. Run `/connect` again.")

        with self._lock:
            self._save(creds)
            self._creds = creds
        with self._flows_lock:
            self._flows.pop(user_id, None)
        return creds

    def has_flow(self, user_id: int) -> bool:
        """True if ``user_id`` has a /connect sign-in that hasn't expired."""
        with self._flows_lock:
            entry = self._flows.get(user_id)
            return entry is not None and self._clock() - entry[2] <= FLOW_TTL

    def _prune_flows(self) -> None:
        """Drop expired sign-ins. Call with ``_flows_lock`` held."""
        now = self._clock()
        for uid in [u for u, (_, _, t) in self._flows.items() if now - t > FLOW_TTL]:
            del self._flows[uid]
