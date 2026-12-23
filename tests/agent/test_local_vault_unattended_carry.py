"""Unattended Bitwarden stays off unless the profile opts in, and the password file stays private."""
import pytest

from agent.vault_backends.unattended import private_path, read_password


def _home(tmp_path, monkeypatch):
    home = tmp_path / "bot-home"
    home.mkdir(mode=0o700)
    (home / "secrets").mkdir(mode=0o700)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_password_file_must_be_one_private_assignment(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    path = home / "secrets" / "master.env"
    path.write_text("BW_PASSWORD=toy-only\n")
    path.chmod(0o600)
    assert read_password(str(path)) == "toy-only"


def test_password_file_outside_the_profile_is_refused(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    outside = tmp_path / "elsewhere.env"
    outside.write_text("BW_PASSWORD=nope\n")
    outside.chmod(0o600)
    with pytest.raises(RuntimeError, match="inside this profile"):
        private_path(str(outside), "secrets", secret_file=True)


def test_unattended_unlock_is_off_when_the_file_is_not_configured():
    from agent.vault_backends.bitwarden import BitwardenLoginBackend

    backend = BitwardenLoginBackend.__new__(BitwardenLoginBackend)
    backend.cfg = {}
    assert backend.try_unattended_unlock() is False


def test_unattended_fill_uses_one_item_read_for_password_and_otp():
    from agent.vault_backends.bitwarden import BitwardenLoginBackend

    backend = BitwardenLoginBackend({"unattended_password_file": "/unused"})
    item = {
        "id": "item-1", "type": 1, "login": {
            "username": "bot", "password": "from-item", "totp": "JBSWY3DPEHPK3PXP",
            "uris": [{"uri": "https://example.test/login"}],
        },
    }
    calls = []

    def fake_run(*args):
        calls.append(args)
        if args == ("get", "item", "item-1"):
            return __import__("json").dumps(item)
        if args == ("sync",):
            return ""
        raise AssertionError(args)

    backend._run = fake_run
    backend.is_unlocked = lambda: True
    with backend.fill_context():
        meta = backend.get_meta("bw:item-1")
        assert meta is not None
        assert backend.resolve_password("bw:item-1") == "from-item"
        assert backend.resolve_otp("bw:item-1")
    assert ("get", "password", "item-1") not in calls
    assert ("get", "totp", "item-1") not in calls
