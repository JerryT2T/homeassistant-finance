"""The credentials repairs of older versions go: the reauth flow replaced them."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.repairs import clear_credentials_issues


def test_clear_credentials_issues_deletes_both_kinds():
    hass = MagicMock()
    with patch("homeassistant.helpers.issue_registry.async_delete_issue") as delete:
        clear_credentials_issues(hass)
    assert [c.args for c in delete.call_args_list] == [
        (hass, DOMAIN, "credentials_missing"),
        (hass, DOMAIN, "credentials_invalid_pem"),
    ]
