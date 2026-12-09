"""A store that could not be read is kept, never overwritten.

HA moves a corrupt JSON file aside by itself, so what reaches a store's
load error is an OS read error or a file written by a newer version (after a
downgrade).  The store then runs on an empty in-memory state for reads, and
every save is refused with :class:`StorageReadOnlyError` -- the first edit
must not write that empty state over the user's file.
"""

from __future__ import annotations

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
