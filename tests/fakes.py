"""In-memory stand-ins for HA Store / credential manager (no hass needed)."""

from __future__ import annotations

import copy
from unittest.mock import MagicMock

from cryptography.fernet import Fernet, MultiFernet


class FakeStore:
    """Plain HA-Store substitute."""

    def __init__(self, *args, **kwargs):
        self._data = None
        self.removed = False

    async def async_load(self):
        return copy.deepcopy(self._data)

    async def async_save(self, data):
        self._data = copy.deepcopy(data)

    async def async_remove(self):
        self._data = None
        self.removed = True


class FakeEncryptedStore(FakeStore):
    """EncryptedStore substitute holding plaintext in memory."""


class FakeCred:
    """Credential-manager subset needed by the data layer, with real Fernet."""

    def __init__(self):
        self._fernet = MultiFernet([Fernet(Fernet.generate_key())])

    def encrypt_bytes(self, data):
        return self._fernet.encrypt(data)

    def decrypt_bytes(self, token):
        return self._fernet.decrypt(token)

    def encrypt_json(self, payload):
        import json

        return self._fernet.encrypt(json.dumps(payload).encode()).decode()

    def decrypt_json(self, token):
        import json

        return json.loads(self._fernet.decrypt(token.encode()))


class FakeHass(MagicMock):
    """MagicMock hass whose executor jobs run inline and are recorded.

    A MagicMock underneath, so HA's ``Store`` constructor finds what it
    reads from ``hass`` (``data``, ``config``) as before.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executor_calls: list[tuple] = []

    async def async_add_executor_job(self, fn, *args):
        self.executor_calls.append((fn, args))
        return fn(*args)
