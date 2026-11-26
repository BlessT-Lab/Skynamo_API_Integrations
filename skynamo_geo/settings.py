"""Local persistence for non-secret settings only.

Config lives at %APPDATA%/SkynamoGeo/config.json (or ~/.skynamo_geo on
non-Windows). API keys are deliberately NOT persisted anywhere - the user
re-enters them each session. purge_saved_credentials() removes any keys that
earlier versions of the app stored in the OS keyring.

Nor is the instance name: it says whose data this PC works with. Things that
must still be told apart per instance (each rep's remembered start point, the
visit-history cache) are keyed by instance_key(), a salted one-way fingerprint.
scrub_instance_names() removes what older versions saved in the clear.
"""

import hashlib
import json
import os
import re
import secrets

try:
    import keyring
    from keyring.errors import NoKeyringError, PasswordDeleteError
except ImportError:
    keyring = None
    NoKeyringError = PasswordDeleteError = ()   # catches nothing

APP_NAME = "SkynamoGeo"
KEYRING_SERVICE = "SkynamoGeo"


def _config_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP_NAME)


def app_data_dir(*parts):
    """A folder under the app's data directory, created if missing.

    For things the app keeps between sessions that are not settings - route
    plan records, the visit-history cache. Never credentials.
    """
    path = os.path.join(_config_dir(), *parts)
    os.makedirs(path, exist_ok=True)
    return path


def data_file(name):
    """Path of a file in the app's data folder. Creates nothing - for a
    caller that handles a missing or unwritable folder itself."""
    return os.path.join(_config_dir(), name)


def _config_path():
    return os.path.join(_config_dir(), "config.json")


def load_config():
    """Return the saved non-secret config dict (empty dict if none)."""
    try:
        with open(_config_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_config(config):
    """Persist the non-secret config dict. Returns the path written."""
    os.makedirs(_config_dir(), exist_ok=True)
    path = _config_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
    return path


# --- Instance names --------------------------------------------------------
# Never stored. A fingerprint keys what must stay separate per instance.
#
# Nothing here may raise on a write: these run at GUI startup and on Connect,
# where an unhandled OSError (a read-only, locked or OneDrive-held file, a full
# disk) would kill the app or make a button silently do nothing. A failed write
# is retried next time; a failed salt write costs only a cache miss.

INSTANCE_KEY_PREFIX = "i-"
_INSTANCE_KEY_RE = re.compile(r"^i-[0-9a-f]{16}$")
SALT_FILE = "install_salt"
# Startups on which purging a legacy keyring entry may fail before the
# instance name it needs is dropped anyway - it must not stay on disk forever.
LEGACY_PURGE_ATTEMPTS = 3
_session_salts = {}         # data folder -> salt, when it could not be saved


def install_salt():
    """This install's random salt, from its own file, created on first use.

    Salted so the same instance does not fingerprint identically on every PC.
    An instance name is guessable, so this is a fingerprint and not secrecy:
    it keeps the name from being read or listed off the disk, which is the aim.

    Its own file, not a config.json key: minting a salt then never rewrites
    config.json - which, when unreadable, load_config() reports as {} and a
    save would replace with nothing but the salt - and needs no "remember
    settings" consent, being install state rather than a preference. A salt
    an earlier build kept in config.json is adopted, so its keys still match.
    """
    folder = _config_dir()
    path = os.path.join(folder, SALT_FILE)
    try:
        with open(path, "r", encoding="ascii") as f:
            salt = f.read().strip()
        if salt:
            return salt
    except (OSError, ValueError):
        pass
    if folder in _session_salts:
        return _session_salts[folder]
    legacy = load_config().get("install_salt")
    salt = legacy if isinstance(legacy, str) and legacy else secrets.token_hex(16)
    try:
        os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="ascii") as f:
            f.write(salt)
    except OSError:
        _session_salts[folder] = salt   # consistent for this session at least
    return salt


def instance_key(instance):
    """A stable, one-way key for an instance name ("i-" + 16 hex digits).

    Case- and whitespace-insensitive, like the instance name itself.
    """
    name = (instance or "").strip().lower()
    digest = hashlib.sha256(
        f"{install_salt()}:{name}".encode("utf-8")).hexdigest()
    return INSTANCE_KEY_PREFIX + digest[:16]


def is_instance_key(text):
    return bool(_INSTANCE_KEY_RE.match(str(text)))


def _named_after_instance(entry):
    """Whether a route_history/ entry is a cache file named in the clear.

    The cache is written as <key>.json via <key>.json.tmp, and an interrupted
    write leaves the .tmp behind - so both count.
    """
    for suffix in (".json.tmp", ".json"):
        if entry.endswith(suffix):
            return not is_instance_key(entry[:-len(suffix)])
    return False


def scrub_instance_names():
    """Remove instance names an older version saved. Never raises.

    - config.json: re-keys `route_reps` from the plain name to its fingerprint,
      so remembered start points survive; drops `instance_name` once the
      keyring entry an even older version stored under that name is purged
      (it is the only way to find the entry). A purge that fails is retried
      on the next startups, LEGACY_PURGE_ATTEMPTS in all, then the name goes
      regardless.
    - route_history/: deletes cache files named after an instance (only a
      cache - the next connect rebuilds it under the fingerprint).
    Safe every startup: a no-op once clean, and a write that fails is simply
    tried again next time.
    """
    config = load_config()
    changed = False
    legacy = config.get("instance_name")
    if "instance_name" in config:
        attempts = int(config.get("legacy_purge_attempts") or 0) + 1
        if (not legacy or purge_saved_credentials(legacy)
                or attempts >= LEGACY_PURGE_ATTEMPTS):
            config.pop("instance_name", None)
            config.pop("legacy_purge_attempts", None)
        else:
            config["legacy_purge_attempts"] = attempts
        changed = True
    reps = config.get("route_reps")
    if isinstance(reps, dict):
        for name in [k for k in reps if not is_instance_key(k)]:
            remembered = reps.pop(name)
            reps.setdefault(instance_key(name), remembered)
            changed = True
    if changed:
        try:
            save_config(config)
        except OSError:
            pass
    history = os.path.join(_config_dir(), "route_history")
    if os.path.isdir(history):          # never created just to look
        for entry in os.listdir(history):
            if _named_after_instance(entry):
                try:
                    os.remove(os.path.join(history, entry))
                except OSError:
                    pass


# --- Credential cleanup --------------------------------------------------
# API keys are intentionally NOT persisted. These names are kept only so we
# can delete keys that older versions of the app stored in the OS keyring.

GOOGLE_KEY_NAME = "google"


def skynamo_key_name(instance):
    """Keyring name an older version used for the Skynamo API key."""
    return f"skynamo:{instance}" if instance else "skynamo"


def purge_saved_credentials(instance=None):
    """Delete any API keys a previous version stored in the OS keyring.

    Clears the Google key, the generic Skynamo key, and (if known) the
    per-instance Skynamo key. Never raises. Returns True when every entry is
    known to be gone - deleted, never there, or no keyring to hold one - and
    False when the keyring could not be asked (locked, unavailable), so a
    caller can try again rather than forget what it needed to ask about.
    """
    if not keyring:
        return True
    names = {GOOGLE_KEY_NAME, skynamo_key_name(None), skynamo_key_name(instance)}
    clean = True
    for name in names:
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except (PasswordDeleteError, NoKeyringError):
            pass            # not there, or no backend that could hold it
        except Exception:
            clean = False
    return clean
