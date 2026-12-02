"""Firebase Cloud Messaging, HTTP v1 API, without the Firebase SDK.

Why not firebase-admin / google-auth
------------------------------------
Both are large dependency trees for two HTTP calls. The v1 API needs an
OAuth2 access token obtained with a JWT signed by the service account's
private key (RS256) -- PyJWT already does that (with `cryptography`) --
and then one POST per message. ~150 lines here instead of a new
dependency family in the image.

Trust model
-----------
A push is a WAKE-UP HINT, never an authority. The phone acts only on a
command it then fetches over its own authenticated API session
(GET /api/v1/my/force-track/active). So a forged, replayed or misrouted
push cannot start tracking, and nothing secret is put in a payload
(FCM payloads transit Google's infrastructure).

Credentials
-----------
``FMS_FCM_SERVICE_ACCOUNT_FILE`` (see app/config.py): the JSON key file
downloaded from Firebase console > Project settings > Service accounts.
Mounted read-only into the container; never a System Parameter.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
HTTP_TIMEOUT_SECONDS = 10
#: Refresh the OAuth token this long before Google says it expires.
_TOKEN_MARGIN_SECONDS = 300


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


#: (method, url, headers, body) -> HttpResponse. Injected in tests.
Transport = Callable[[str, str, dict, bytes], HttpResponse]


def urllib_transport(method: str, url: str, headers: dict,
                     body: bytes) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as r:
            return HttpResponse(r.status, r.read())
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read() or b"")


@dataclass(frozen=True)
class PushResult:
    """Outcome of one send.

    ok             FCM accepted the message (not proof the phone got it:
                   the phone reports that itself).
    invalid_token  the token is dead (app uninstalled, data cleared,
                   token rotated) -- stop using it.
    error          a short reason, for the event log.
    """
    ok: bool
    invalid_token: bool = False
    error: str | None = None
    message_id: str | None = None


class PushNotConfigured(RuntimeError):
    """No (readable) service-account file on this server."""


class FcmClient:
    """Sends data messages to registration tokens.

    One instance per process is enough; the OAuth token is cached on the
    instance and shared across threads (gunicorn workers each get their
    own -- that is fine, Google issues as many as asked for).
    """

    def __init__(self, service_account: dict, *,
                 transport: Transport | None = None,
                 clock: Callable[[], float] = time.time):
        for key in ("project_id", "client_email", "private_key"):
            if not service_account.get(key):
                raise PushNotConfigured(
                    f"FCM service account is missing '{key}'.")
        self._sa = service_account
        self._transport = transport or urllib_transport
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_expires_at = 0.0

    @classmethod
    def from_file(cls, path: str | None, **kwargs) -> "FcmClient":
        if not path:
            raise PushNotConfigured("FMS_FCM_SERVICE_ACCOUNT_FILE is not set.")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise PushNotConfigured(
                f"FCM service account file could not be read: {exc}") from exc
        return cls(data, **kwargs)

    @property
    def project_id(self) -> str:
        return self._sa["project_id"]

    # ── OAuth2 (service-account JWT bearer grant) ──────────────────────

    def _access_token(self, force: bool = False) -> str:
        with self._lock:
            now = self._clock()
            if (not force and self._token
                    and now < self._token_expires_at - _TOKEN_MARGIN_SECONDS):
                return self._token
            import jwt  # PyJWT; RS256 needs `cryptography`
            token_uri = self._sa.get("token_uri") or DEFAULT_TOKEN_URI
            assertion = jwt.encode(
                {"iss": self._sa["client_email"], "scope": SCOPE,
                 "aud": token_uri, "iat": int(now), "exp": int(now) + 3600},
                self._sa["private_key"], algorithm="RS256",
                headers={"kid": self._sa.get("private_key_id", "")})
            body = urllib.parse.urlencode({
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion}).encode()
            resp = self._transport(
                "POST", token_uri,
                {"Content-Type": "application/x-www-form-urlencoded"}, body)
            if resp.status != 200:
                raise PushNotConfigured(
                    f"Google refused the FCM service account "
                    f"(HTTP {resp.status}).")
            data = json.loads(resp.body or b"{}")
            self._token = data["access_token"]
            self._token_expires_at = now + int(data.get("expires_in", 3600))
            return self._token

    # ── sending ────────────────────────────────────────────────────────

    def send(self, token: str, *, data: dict[str, str],
             ttl_seconds: int = 3600, collapse_key: str | None = None,
             apns_alert: dict[str, str] | None = None) -> PushResult:
        """One message to one registration token.

        ``data`` must be str -> str (an FCM rule). Android gets a
        HIGH-priority data-only message: it wakes the app (unless the user
        force-stopped it) and the app decides what to show. iOS gets the
        same data plus a visible alert (``apns_alert``), because iOS does
        not reliably deliver silent pushes -- see the design doc.
        """
        message: dict = {
            "token": token,
            "data": {str(k): str(v) for k, v in data.items()},
            "android": {"priority": "HIGH",
                        "ttl": f"{max(0, int(ttl_seconds))}s"},
        }
        if collapse_key:
            message["android"]["collapse_key"] = collapse_key
        if apns_alert:
            message["apns"] = {
                "headers": {"apns-priority": "10", "apns-push-type": "alert",
                            "apns-expiration": str(
                                int(self._clock()) + int(ttl_seconds))},
                "payload": {"aps": {"alert": apns_alert, "sound": "default",
                                    "content-available": 1}},
            }
        body = json.dumps({"message": message}).encode()
        url = SEND_URL.format(project=self.project_id)
        resp = None
        for attempt in (1, 2):
            try:
                headers = {
                    "Authorization": f"Bearer {self._access_token(attempt == 2)}",
                    "Content-Type": "application/json; charset=UTF-8"}
            except PushNotConfigured as exc:
                return PushResult(ok=False, error=str(exc))
            except Exception as exc:  # network / malformed key
                return PushResult(ok=False, error=f"FCM sign-in failed: {exc}")
            try:
                resp = self._transport("POST", url, headers, body)
            except Exception as exc:
                return PushResult(ok=False, error=f"FCM unreachable: {exc}")
            if resp.status != 401:
                break  # a 401 means a stale OAuth token: retry once fresh
        return self._result(resp)

    @staticmethod
    def _result(resp: HttpResponse) -> PushResult:
        try:
            payload = json.loads(resp.body or b"{}")
        except ValueError:
            payload = {}
        if 200 <= resp.status < 300:
            return PushResult(ok=True, message_id=payload.get("name"))
        err = payload.get("error") or {}
        status = err.get("status", "")
        codes = {d.get("errorCode") for d in err.get("details", [])
                 if isinstance(d, dict)}
        # UNREGISTERED (404) and an invalid token (400 INVALID_ARGUMENT
        # naming the token) mean this token will never work again.
        dead = (resp.status == 404 or "UNREGISTERED" in codes
                or (resp.status == 400 and "INVALID_ARGUMENT" in codes
                    and "token" in (err.get("message") or "").lower()))
        reason = (err.get("message") or status
                  or f"HTTP {resp.status}")[:240]
        return PushResult(ok=False, invalid_token=dead,
                          error=f"FCM HTTP {resp.status}: {reason}")


_client_cache: dict[str, FcmClient] = {}
_cache_lock = threading.Lock()


def get_client() -> FcmClient:
    """The process's client for the configured service account.

    Raises PushNotConfigured when push is off on this server. Tests set
    ``app.config["FMS_FCM_CLIENT"]`` to a fake instead.
    """
    from flask import current_app
    injected = current_app.config.get("FMS_FCM_CLIENT")
    if injected is not None:
        return injected
    path = current_app.config.get("FMS_FCM_SERVICE_ACCOUNT_FILE")
    if not path:
        raise PushNotConfigured("Push is not configured on this server "
                                "(FMS_FCM_SERVICE_ACCOUNT_FILE).")
    with _cache_lock:
        client = _client_cache.get(path)
        if client is None:
            client = FcmClient.from_file(path)
            _client_cache[path] = client
        return client
