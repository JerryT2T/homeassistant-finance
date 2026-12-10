"""A store that could not be read is kept, never overwritten.

HA moves a corrupt JSON file aside by itself, so what reaches a store's
load error is an OS read error or a file written by a newer version (after a
downgrade).  The store then runs on an empty in-memory state for reads, and
every save is refused with :class:`StorageReadOnlyError` -- the first edit
must not write that empty state over the user's file.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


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


def raise_read_only_issue(hass: Any, storage_key: str, error_class: str) -> None:
    """The persistent ``storage_read_only`` repair for a store loaded outside the manager.

    Same issue id and wording as the manager's (``storage_corrupt_<key>``):
    only the storage key and the exception class, never data.
    """
    try:
        from homeassistant.helpers import issue_registry as ir

        ir.async_create_issue(
            hass,
            DOMAIN,
            f"storage_corrupt_{storage_key}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="storage_read_only",
            translation_placeholders={"storage_key": storage_key, "error_class": error_class},
        )
    except Exception:  # noqa: BLE001 - the store still runs read-only without the notice
        _LOGGER.debug("Could not create storage_read_only repair issue", exc_info=True)


def clear_read_only_issue(hass: Any, storage_key: str) -> None:
    """Drop the repair of a store that loads fine again."""
    try:
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(hass, DOMAIN, f"storage_corrupt_{storage_key}")
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not clear storage_read_only repair issue", exc_info=True)
