"""A store that could not be read is kept, never overwritten.

HA moves a corrupt JSON file aside by itself, so what reaches a store's
load error is an OS read error or a file written by a newer version (after a
downgrade).  The store then runs on an empty in-memory state for reads, and
every save is refused with :class:`StorageReadOnlyError` -- the first edit
must not write that empty state over the user's file.
"""

from __future__ import annotations

from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN


class StorageReadOnlyError(HomeAssistantError):
    """A save to a store whose file could not be read was refused."""

    def __init__(self, storage_key: str) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key="storage_read_only",
            translation_placeholders={"storage_key": storage_key},
        )
        self.storage_key = storage_key

    def api_detail(self) -> str:
        """``detail`` of an API answer: the English message, the key outside HA.

        The message needs the running HA instance (``async_get_hass``); the
        frontend shows its own translated text for the ``storage_read_only``
        code and uses this only as a fallback.  Never holds data.
        """
        try:
            return str(self)
        except HomeAssistantError:
            return self.storage_key


def check_writable(store: Any) -> None:
    """Raise :class:`StorageReadOnlyError` before a change ``store`` would refuse.

    Checked before anything is edited: callers change the cached state in
    place and save afterwards.  A store without the check is writable.
    """
    check = getattr(store, "check_writable", None)
    if check is not None:
        check()
