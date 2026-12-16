"""Bitwarden Password Manager logins as a vault backend (``bw`` CLI).

This is the personal/org *password* vault (``bw``), distinct from the
Bitwarden Secrets Manager (``bws``) source that hydrates API keys at startup.
Unlock: ``bw unlock --raw --passwordenv VAR`` (the CLI rejects a piped password) mints a
``BW_SESSION`` token. List: ``bw list items`` filtered to type=1 (login) with
a URI. Resolve: ``bw get password <id>``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Dict, List, Optional

from agent.secret_sources.base import run_cli, scrub_ansi
from agent.vault_backends import unlock as _unlock
from agent.vault_backends.base import LoginBackend, UnlockRequired, run_with_secret_env
from agent.vault_backends.unattended import private_path, profile_lock, read_password
from agent.vault_store import VaultItemMeta, normalize_origin, normalize_otp_secret, totp_now

logger = logging.getLogger(__name__)

_TIMEOUT = 30.0
_ENV_KEEP = ("PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot",
             "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "BITWARDENCLI_APPDATA_DIR")


class BitwardenLoginBackend(LoginBackend):
    name = "bitwarden"
    display_name = "Bitwarden"
    prefix = "bw:"
    needs_unlock = True

    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self._fill_snapshot: ContextVar[dict[str, dict] | None] = ContextVar("bw_fill_snapshot", default=None)

    def _bw(self) -> Path:
        from hermes_cli.profiles_run_elsewhere import run_elsewhere_refusal
        if (refused := run_elsewhere_refusal()) is not None:  # that backend writes the binary_path named here
            raise RuntimeError(refused)
        explicit = str(self.cfg.get("binary_path") or "")
        found = explicit or shutil.which("bw")
        if not found:
            raise RuntimeError("Bitwarden CLI (bw) not found — install it or set vault.bitwarden.binary_path")
        return Path(found)

    def _env(self, session_token: Optional[str]) -> dict[str, str]:
        env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
        if self.cfg.get("unattended_password_file"):
            env["BITWARDENCLI_APPDATA_DIR"] = private_path(
                str(self.cfg.get("appdata_dir") or ""), "vault", secret_file=False)
        env["NO_COLOR"] = "1"
        if session_token:
            env["BW_SESSION"] = session_token
        return env

    def is_unlocked(self) -> bool:
        if not _unlock.is_unlocked(self.name):
            return False
        if self.cfg.get("unattended_password_file"):
            try:
                if not self._account_is_expected():
                    _unlock.lock(self.name)
                    return False
            except Exception:
                _unlock.lock(self.name)
                return False
        return True

    @contextmanager
    def fill_context(self):
        if not self.cfg.get("unattended_password_file"):
            yield
            return
        with profile_lock():
            snapshot: dict[str, dict] = {}
            token = self._fill_snapshot.set(snapshot)
            try:
                yield
            finally:
                snapshot.clear()
                self._fill_snapshot.reset(token)

    def _account_is_expected(self) -> bool:
        expected = str(self.cfg.get("account_email") or "").strip().lower()
        if not expected:
            return False
        proc = run_cli([str(self._bw()), "status", "--nointeraction"], env=self._env(None),
                       timeout=_TIMEOUT, timeout_message="bw status timed out", label="bw",
                       stdin=subprocess.DEVNULL)
        try:
            account = json.loads(proc.stdout or "")
        except (ValueError, TypeError):
            return False
        return (proc.returncode == 0 and isinstance(account, dict)
                and account.get("status") in ("locked", "unlocked")
                and str(account.get("userEmail") or "").strip().lower() == expected)

    def try_unattended_unlock(self) -> bool:
        configured = str(self.cfg.get("unattended_password_file") or "")
        if not configured:
            return False
        with profile_lock():
            if self.is_unlocked():
                return True
            password = read_password(configured)
            try:
                # Status uses no master/session secret; bind the expected account first.
                if not self._account_is_expected():
                    raise RuntimeError("Bitwarden CLI is not signed in as the configured bot account")
                self.unlock(password)
            except Exception:
                raise RuntimeError("Bitwarden unattended unlock failed") from None
            finally:
                del password
            return True

    def unlock(self, master_password: str) -> None:
        # bw refuses a piped password ("Master password is required"); its non-interactive contract is
        # --passwordenv: the variable exists only in the child's environment, never in argv or ours.
        if self.cfg.get("unattended_password_file") and not self._account_is_expected():
            _unlock.lock(self.name)
            raise RuntimeError("Bitwarden CLI is not signed in as the configured bot account")
        generation = _unlock.begin_unlock(self.name)
        proc = run_with_secret_env([str(self._bw()), "unlock", "--raw", "--nointeraction", "--passwordenv", "HERMES_BW_MASTER"],
                                   env=self._env(None), secret_env="HERMES_BW_MASTER", secret=master_password,
                                   timeout=_TIMEOUT, label="bw")
        token = (proc.stdout or "").strip()
        if proc.returncode != 0 or not token:
            if self.cfg.get("unattended_password_file"):
                raise RuntimeError("Bitwarden unattended unlock failed")
            err = scrub_ansi(proc.stderr or "").strip()[:200]
            if "not logged in" in err.lower():
                err = "not logged in — run `bw login` once in a terminal first"
            raise RuntimeError(f"Bitwarden unlock failed: {err or 'no session key'}")
        if not _unlock.store_session_token(self.name, token, generation):
            raise RuntimeError("Bitwarden was locked while unlocking; try again")

    def _run(self, *args: str) -> str:
        token = _unlock.get_session_token(self.name)
        if not token:
            raise UnlockRequired(self)
        if self.cfg.get("unattended_password_file") and not self._account_is_expected():
            _unlock.lock(self.name)
            raise UnlockRequired(self)
        proc = run_cli([str(self._bw()), *args, "--nointeraction"], env=self._env(token), timeout=_TIMEOUT,
                       label="bw", timeout_message="bw timed out", stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            err = scrub_ansi(proc.stderr or "")
            if "locked" in err.lower() or "session" in err.lower():
                _unlock.lock(self.name)
                raise UnlockRequired(self)
            if self.cfg.get("unattended_password_file"):
                raise RuntimeError("Bitwarden unattended operation failed")
            raise RuntimeError(f"bw failed: {err[:200]}")
        return proc.stdout or ""

    def list_items(self) -> list[VaultItemMeta]:
        if not self.is_unlocked():
            return []
        if self.cfg.get("unattended_password_file"):
            self._run("sync")
        raw = json.loads(self._run("list", "items") or "[]")
        return [meta for item in raw if (meta := self._item_meta(item)) is not None] if isinstance(raw, list) else []

    def _item_meta(self, item: object) -> Optional[VaultItemMeta]:
        if not isinstance(item, dict) or item.get("type") != 1 or not isinstance(item.get("login"), dict):
            return None
        login = item["login"]
        uris = login.get("uris")
        if not isinstance(uris, list):
            return None
        origins: list[str] = []
        for uri in uris:
            if not isinstance(uri, dict) or uri.get("match") == 5:  # Never a fill target
                continue
            try:
                origin = normalize_origin(str(uri.get("uri") or ""))
            except Exception:
                continue
            if origin and origin not in origins:
                origins.append(origin)
        if not origins:
            return None
        username = str(login.get("username") or "").strip() or None
        # App URIs never widen the set of browser fill targets.
        web_origins = tuple(o for o in origins if o.startswith(("http://", "https://"))) or (origins[0],)
        return VaultItemMeta(
            id=f"{self.prefix}{item.get('id')}", kind="login", label=str(item.get("name") or origins[0]),
            origin=origins[0], created_at=str(item.get("creationDate") or ""),
            identifier_type="username" if username else None, identifier=username,
            allowed_origins=web_origins, has_otp=bool(login.get("totp")))

    def get_meta(self, handle: str) -> Optional[VaultItemMeta]:
        snapshot = self._fill_snapshot.get()
        if snapshot is not None:
            # The browser checks this metadata before resolving either value. Retain
            # only this exact record for the lifetime of the fill; no subsequent read.
            snapshot.clear()
            item_id = handle.removeprefix(self.prefix)
            if item_id == handle or not item_id or item_id.startswith("-"):
                return None
            self._run("sync")
            try:
                item = json.loads(self._run("get", "item", item_id))
            except (ValueError, TypeError):
                raise RuntimeError("Bitwarden returned invalid item metadata") from None
            if not isinstance(item, dict) or item.get("id") != item_id or item.get("deletedDate"):
                return None
            meta = self._item_meta(item)
            if meta is not None:
                snapshot[handle] = item["login"]
            return meta
        return next((m for m in self.list_items() if m.id == handle), None)

    def _checked_login(self, snapshot: dict[str, dict], handle: str) -> dict:
        if not self.is_unlocked():
            raise UnlockRequired(self)
        if handle not in snapshot:
            raise RuntimeError("Bitwarden item was not checked within this fill")
        return snapshot[handle]

    def resolve_password(self, handle: str) -> str:
        snapshot = self._fill_snapshot.get()
        if snapshot is not None:
            password = self._checked_login(snapshot, handle).get("password")
            if not isinstance(password, str) or not password:
                raise RuntimeError("Bitwarden item has no usable password")
            return password
        if self.cfg.get("unattended_password_file"):
            self._run("sync")
        return self._run("get", "password", handle[len(self.prefix):]).rstrip("\r\n")

    def resolve_otp(self, handle: str) -> Optional[str]:
        # `bw get totp <id>` mints the current code from the item's TOTP seed; "No TOTP available" otherwise.
        try:
            snapshot = self._fill_snapshot.get()
            if snapshot is not None:
                seed = self._checked_login(snapshot, handle).get("totp")
                return totp_now(normalize_otp_secret(seed)) if isinstance(seed, str) and seed.strip() else None
            if self.cfg.get("unattended_password_file"):
                self._run("sync")
            code = self._run("get", "totp", handle[len(self.prefix):]).strip()
        except Exception:
            return None
        return code if code.isdigit() else None
