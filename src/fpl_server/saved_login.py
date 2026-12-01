"""Opt-in, owner-only local credentials. Secrets never leave the MCP auth process.

One automatic attempt per file version after a failure prevents browser polling
from hammering a locked account. Editing the file allows a fresh attempt.
"""

import asyncio
import json
import os
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .auth import FPLAutomation
from .client import FPLClient

DEFAULT_CREDENTIALS_FILE = Path(__file__).resolve().parents[2] / ".local" / "fpl-credentials.json"
SAFE_FAILURE = (
    "Saved FPL sign-in did not complete. Check the local credentials file or use manual sign-in. "
    "Account verification may require your attention. Automatic retries are paused until the file changes."
)


class CredentialsFileError(ValueError):
    pass


@dataclass(frozen=True)
class SavedCredentials:
    email: str = field(repr=False)
    password: str = field(repr=False)
    version: tuple = field(repr=False)


def load_saved_credentials(path: Path | None = None) -> SavedCredentials | None:
    """Return nothing for an absent/empty template; refuse unsafe/malformed files.

    Open without following a final symlink, then check the actual open descriptor
    rather than trusting a path's earlier stat. Errors contain no file contents.
    """
    path = path or Path(os.environ.get("FPL_CREDENTIALS_FILE", str(DEFAULT_CREDENTIALS_FILE)))
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise CredentialsFileError("Cannot safely open the local FPL credentials file.") from None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 65536
            ):
                raise CredentialsFileError(
                    "FPL credentials must be an owner-only regular file (chmod 600), owned by the MCP user."
                )
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise CredentialsFileError("The local FPL credentials file is too large.")
        payload = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError, OSError):
        raise CredentialsFileError(
            "The local FPL credentials file is not valid readable JSON."
        ) from None
    if not isinstance(payload, dict) or set(payload) != {"email", "password"}:
        raise CredentialsFileError("FPL credentials JSON must contain only email and password.")
    email, password = payload["email"], payload["password"]
    if not isinstance(email, str) or not isinstance(password, str):
        raise CredentialsFileError("FPL credential fields must be text.")
    if not email.strip() and not password:
        return None
    if not email.strip() or "@" not in email or not password:
        raise CredentialsFileError(
            "Complete both email and password in the local credentials file."
        )
    version = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
    return SavedCredentials(email.strip(), password, version)


class SavedLoginCoordinator:
    """Single-flight helper used only on the MCP event loop, not its web thread."""

    def __init__(self, store, path: Path | None = None):
        self.store = store
        self.path = path
        self.task: asyncio.Task | None = None
        self.request_id: str | None = None
        self.failed_version: tuple | None = None

    def completed_session_id(self) -> str | None:
        request = self.store.pending_logins.get(self.request_id)
        if request and request.status == "success":
            return request.session_id
        return None

    def forget_session(self) -> None:
        """Drop a finished login whose token FPL no longer accepts, so start() signs in again."""
        if self.task is None or self.task.done():
            self.request_id = None

    def start(self) -> str | None:
        if self.task is not None and not self.task.done():
            return self.request_id
        credentials = load_saved_credentials(self.path)
        if credentials is None:
            return None
        if credentials.version == self.failed_version:
            return self.request_id
        request_id = str(uuid.uuid4())
        self.request_id = request_id
        self.store.create_login_request(request_id)
        self.task = asyncio.create_task(self._login(request_id, credentials))
        return request_id

    async def _login(self, request_id: str, credentials: SavedCredentials) -> None:
        client = None
        succeeded = False
        try:
            auth = FPLAutomation(credentials.email, credentials.password)
            token = await asyncio.wait_for(auth.login_and_get_token(), timeout=180)
            if not token:
                raise ValueError("authentication_incomplete")
            client = FPLClient(store=self.store)
            client.set_api_token(token)
            # Do not mark connected just because a token was returned: /me must
            # establish that it is a usable FPL account with a manager entry.
            user = await client.get_me()
            entry = (user.get("player") or {}).get("entry")
            if not entry or int(entry) < 1:
                raise ValueError("fpl_entry_unavailable")
            await self.store.set_login_success(request_id, str(uuid.uuid4()), client)
            succeeded = True
            self.failed_version = None
        except asyncio.CancelledError:
            self.store.set_login_failure(request_id, "Local saved sign-in was interrupted.")
            raise
        except Exception:  # noqa: BLE001 - deliberately redact all authentication exceptions
            # Browser errors can include form values or token-bearing URLs.
            # Never interpolate their text into MCP responses or logs.
            self.failed_version = credentials.version
            self.store.set_login_failure(request_id, SAFE_FAILURE)
        finally:
            if client is not None and not succeeded:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001, S110 - cleanup must not leak authentication details
                    pass
