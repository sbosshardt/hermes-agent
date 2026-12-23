"""Aligned DKIM temperror is retained; a UIDVALIDITY change is not an empty queue."""
from email.message import EmailMessage

from plugins.platforms.email.auth_retry import AuthRetryMixin, _has_temporary_aligned_dkim_failure


def _message(results: str, sender: str = "sam@example.com") -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"Sam <{sender}>"
    msg["Authentication-Results"] = results
    return msg


def test_aligned_temperror_is_temporary_and_a_mismatch_is_not():
    aligned = "mx.bot.test; dkim=temperror header.d=example.com"
    assert _has_temporary_aligned_dkim_failure(
        _message(aligned), "sam@example.com", authserv_id="mx.bot.test")
    assert not _has_temporary_aligned_dkim_failure(
        _message("mx.bot.test; dkim=fail header.d=example.com"), "sam@example.com", authserv_id="mx.bot.test")
    assert not _has_temporary_aligned_dkim_failure(
        _message("other.mx; dkim=temperror header.d=example.com"), "sam@example.com", authserv_id="mx.bot.test")
    assert not _has_temporary_aligned_dkim_failure(
        _message("mx.bot.test; dkim=temperror header.d=attacker.test"), "sam@example.com", authserv_id="mx.bot.test")


def test_uidvalidity_change_refuses_to_treat_pending_mail_as_absent(tmp_path):
    class Probe(AuthRetryMixin):
        def __init__(self):
            self._address = "bot@example.com"
            self._imap_host = "imap.example.com"
            self._imap_port = 993
            self._auth_retry_state_path = tmp_path / "email_auth_retries-test.json"
            self._auth_retry_guard_path = tmp_path / "email_auth_retries-test.guard"
            self._auth_retry_uidvalidity = ""
            self._auth_retry_generation = 0
            self._pending_auth_retries = set()
            self._auth_retry_state_error = ""
            self._uidvalidity = "11"

        def _imap_uidvalidity(self, imap):
            return self._uidvalidity

    adapter = Probe()
    adapter._sync_auth_retry_state(object())
    assert adapter._initialize_auth_retry_state()
    adapter._pending_auth_retries.add(b"7")
    assert adapter._save_auth_retry_state()
    adapter._uidvalidity = "12"
    adapter._sync_auth_retry_state(object())
    assert adapter._auth_retry_state_error
    assert adapter._initialize_auth_retry_state() is False
    assert b"7" not in adapter._pending_auth_retries
