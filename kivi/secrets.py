"""Secrets in the GNOME keyring (libsecret)."""
import gi

gi.require_version("Secret", "1")
from gi.repository import GLib, Secret  # noqa: E402

SCHEMA = Secret.Schema.new(
    "io.github.kivi_linux.Secret", Secret.SchemaFlags.NONE, {"key": Secret.SchemaAttributeType.STRING})


class Secrets:
    """get, set and delete raise OSError when the keyring is missing or stays locked."""

    def get(self, key):
        return self._call(Secret.password_lookup_sync, SCHEMA, {"key": key}, None)

    def set(self, key, value):
        self._call(Secret.password_store_sync, SCHEMA, {"key": key}, Secret.COLLECTION_DEFAULT,
                   f"Kivi: {key}", value, None)

    def delete(self, key):
        self._call(Secret.password_clear_sync, SCHEMA, {"key": key}, None)

    @staticmethod
    def _call(function, *args):
        try:
            return function(*args)
        except GLib.Error as error:
            raise OSError(f"keyring: {error.message}") from None
