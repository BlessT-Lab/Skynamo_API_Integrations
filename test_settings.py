"""Offline tests for settings: the instance name is never kept on disk.

Runs against a temporary data folder and a fake keyring, never the real
%APPDATA% or Windows Credential Manager.
"""

import json
import os
import shutil
import tempfile

from skynamo_geo import settings


class FakeKeyring:
    """Records deletions; `fail` makes every call raise like a locked vault."""

    def __init__(self, stored=(), fail=False):
        self.stored = set(stored)
        self.fail = fail
        self.deleted = []

    def delete_password(self, service, name):
        assert service == settings.KEYRING_SERVICE
        if self.fail:
            raise RuntimeError("the credential store is locked")
        if name not in self.stored:
            raise settings.PasswordDeleteError(name)
        self.stored.discard(name)
        self.deleted.append(name)


def fresh():
    shutil.rmtree(tmp, ignore_errors=True)
    settings._session_salts.clear()


def write_raw(name, text):
    os.makedirs(tmp, exist_ok=True)
    with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
        f.write(text)


def read_raw(name):
    with open(os.path.join(tmp, name), encoding="utf-8") as f:
        return f.read()


tmp = tempfile.mkdtemp(prefix="skynamo_settings_")
real_config_dir = settings._config_dir
real_save_config = settings.save_config
real_keyring = settings.keyring
try:
    settings._config_dir = lambda: tmp

    # --- the fingerprint ------------------------------------------------------
    fresh()
    key = settings.instance_key("Acme")
    assert settings.is_instance_key(key), key
    assert "acme" not in key.lower()
    # the same instance however it is typed; a different one differs
    assert settings.instance_key("  ACME ") == key
    assert settings.instance_key("acme2") != key
    assert not settings.is_instance_key("acme")
    # the salt is kept in its own file, so tomorrow's key matches today's
    assert os.path.exists(os.path.join(tmp, settings.SALT_FILE))
    settings._session_salts.clear()
    assert settings.instance_key("acme") == key
    # ...and minting it never touched config.json
    assert not os.path.exists(os.path.join(tmp, "config.json"))

    # salted: the same name on another install keys differently
    fresh()
    assert settings.instance_key("acme") != key

    # a salt the previous build kept in config.json is adopted, so the keys it
    # filed remembered start points under still match
    fresh()
    settings.save_config({"install_salt": "from-config"})
    adopted = settings.instance_key("acme")
    assert read_raw(settings.SALT_FILE) == "from-config"
    os.remove(os.path.join(tmp, settings.SALT_FILE))
    settings._session_salts.clear()
    assert settings.instance_key("acme") == adopted

    # an unreadable config.json is never replaced just to hold a salt - the
    # user's other settings would be lost with it
    fresh()
    write_raw("config.json", '{"country": "ZA", "field_ro')     # half-written
    settings.instance_key("acme")
    assert read_raw("config.json") == '{"country": "ZA", "field_ro'

    # a salt that cannot be saved still keys consistently for the session
    fresh()
    write_raw(settings.SALT_FILE, "")          # empty: not a salt
    real_open = open
    def no_salt_writes(path, mode="r", *a, **kw):
        if "w" in mode and path.endswith(settings.SALT_FILE):
            raise PermissionError("read-only")
        return real_open(path, mode, *a, **kw)
    settings.open = no_salt_writes
    try:
        first = settings.instance_key("acme")
        assert settings.instance_key("acme") == first
    finally:
        del settings.open

    # --- the scrub of what older versions saved ------------------------------
    def legacy_install():
        fresh()
        history = os.path.join(tmp, "route_history")
        os.makedirs(history)
        for name in ("acme.json", "acme.json.tmp", "i-0123456789abcdef.json",
                     "i-0123456789abcdef.json.tmp", "notes.txt"):
            open(os.path.join(history, name), "w").close()
        settings.save_config({
            "instance_name": "acme",
            "country": "ZA",
            "route_reps": {
                "acme": {"7": {"address": "1 Main Rd", "include": True}},
            },
        })
        return history

    history = legacy_install()
    vault = FakeKeyring(stored={"skynamo:acme"})
    settings.keyring = vault
    settings.scrub_instance_names()
    assert vault.deleted == ["skynamo:acme"], "the per-instance key is purged"
    saved = settings.load_config()
    assert "acme" not in json.dumps(saved), saved
    assert saved["country"] == "ZA", "other settings are untouched"
    # remembered start points survive, under the fingerprint
    assert saved["route_reps"][settings.instance_key("acme")]["7"]["address"] \
        == "1 Main Rd"
    # cache files named after the instance go - including a half-written
    # .tmp, which would otherwise keep the name on disk for good
    assert sorted(os.listdir(history)) == [
        "i-0123456789abcdef.json", "i-0123456789abcdef.json.tmp", "notes.txt"]

    # idempotent: a clean config is not rewritten, and nothing more goes
    before = os.path.getmtime(os.path.join(tmp, "config.json"))
    settings.scrub_instance_names()
    assert os.path.getmtime(os.path.join(tmp, "config.json")) == before
    assert len(os.listdir(history)) == 3

    # a keyring that cannot be asked keeps the name - it is the only way to
    # find that entry - and tries again on the next startups, a bounded number
    # of times, so the name cannot stay on disk for ever either
    legacy_install()
    settings.keyring = FakeKeyring(stored={"skynamo:acme"}, fail=True)
    for attempt in range(1, settings.LEGACY_PURGE_ATTEMPTS):
        settings.scrub_instance_names()
        saved = settings.load_config()
        assert saved.get("instance_name") == "acme", (attempt, saved)
        assert saved["legacy_purge_attempts"] == attempt
        # the start points are re-keyed even while the name waits
        assert "acme" not in saved["route_reps"]
    settings.scrub_instance_names()
    saved = settings.load_config()
    assert "acme" not in json.dumps(saved), "dropped after the last attempt"
    assert "legacy_purge_attempts" not in saved
    # ...and a retry that succeeds drops it at once
    legacy_install()
    vault = FakeKeyring(stored={"skynamo:acme"}, fail=True)
    settings.keyring = vault
    settings.scrub_instance_names()
    vault.fail = False
    settings.scrub_instance_names()
    assert vault.deleted == ["skynamo:acme"]
    assert "acme" not in json.dumps(settings.load_config())

    # an entry that was never there is not a failure; nor is no keyring at all
    assert settings.purge_saved_credentials("acme") is True
    settings.keyring = None
    assert settings.purge_saved_credentials("acme") is True

    # --- nothing here may raise: it runs at startup ---------------------------
    # A read-only, locked or OneDrive-held config.json used to kill the app on
    # every launch until fixed by hand.
    legacy_install()
    def locked(_config):
        raise PermissionError("config.json is locked")
    settings.save_config = locked
    settings.scrub_instance_names()         # must not raise
    settings.save_config = real_save_config
    settings.scrub_instance_names()         # ...and finishes the job next time
    assert "acme" not in json.dumps(settings.load_config())

    # with nothing saved at all, it creates nothing
    fresh()
    settings.scrub_instance_names()
    assert not os.path.exists(tmp), "must not create the data folder to look"
finally:
    settings._config_dir = real_config_dir
    settings.save_config = real_save_config
    settings.keyring = real_keyring
    settings._session_salts.clear()
    shutil.rmtree(tmp, ignore_errors=True)

print("All settings tests passed")
