# Copyright (c) 2019-2026
# SPDX-License-Identifier: MIT
"""Tests for how a refused or failed API read is reported."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.proxmoxve_custom import DOMAIN
from custom_components.proxmoxve_custom._vendor.aioproxmox.exceptions import (
    ProxmoxAuthError,
)
from custom_components.proxmoxve_custom.api import ProxmoxClient
from custom_components.proxmoxve_custom.const import ProxmoxType
from custom_components.proxmoxve_custom.coordinator import (
    ProxmoxHAResourcesCoordinator,
    ProxmoxTaskCoordinator,
    poll_api,
)

from .const import USER_INPUT_OK
from .fake_api import api_error, connection_refused

FORBIDDEN = api_error(403, "Forbidden", "Permission check failed")


def _api(*answers: object) -> MagicMock:
    """Return an API object whose requests answer, or raise, in turn."""
    proxmox = MagicMock()
    proxmox.request = AsyncMock(side_effect=list(answers))
    return proxmox


@pytest.mark.parametrize(
    ("api_path", "api_category", "resource_id", "expected_resource"),
    [
        ("nodes/pve/status", ProxmoxType.Node, "pve", "Node pve"),
        ("nodes/pve/apt/update", ProxmoxType.Update, "Update pve", "Update pve"),
        # The cluster-wide reads pass no resource id at all. This used to
        # raise AttributeError on `None.replace` instead of a repair issue.
        ("cluster/resources", ProxmoxType.Resources, None, "Resources"),
    ],
)
async def test_a_refused_read_raises_a_repair(
    hass: HomeAssistant,
    api_path: str,
    api_category: ProxmoxType,
    resource_id: str | None,
    expected_resource: str,
) -> None:
    """Test a 403 yields None and a repair naming the resource and privilege."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)

    result = await poll_api(
        hass, entry, _api(FORBIDDEN), api_path, api_category, resource_id
    )

    assert result is None
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_forbidden")
    assert issue is not None
    assert issue.translation_placeholders["count"] == "1"
    assert issue.translation_placeholders["items"].startswith(
        f"* `{expected_resource}` — `['perm'"
    )


async def test_a_read_allowed_again_clears_the_repair(hass: HomeAssistant) -> None:
    """Test the line goes off the repair once the read works."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    proxmox = _api(FORBIDDEN, {"status": "online"})

    await poll_api(hass, entry, proxmox, "nodes/pve/status", ProxmoxType.Node, "pve")
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_forbidden")

    result = await poll_api(
        hass, entry, proxmox, "nodes/pve/status", ProxmoxType.Node, "pve"
    )

    assert result == {"status": "online"}
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_forbidden")
        is None
    )


async def test_other_errors_fail_the_update(hass: HomeAssistant) -> None:
    """Test anything but a 403 is an update failure, not a repair."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    proxmox = _api(api_error(500, "Internal Server Error", "boom"))

    with pytest.raises(UpdateFailed):
        await poll_api(hass, entry, proxmox, "nodes", ProxmoxType.Node, "pve")


async def test_a_host_that_is_gone_fails_the_update(hass: HomeAssistant) -> None:
    """Test a connection error is an update failure, to be retried next time."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)

    with pytest.raises(UpdateFailed):
        await poll_api(
            hass, entry, _api(connection_refused()), "nodes", ProxmoxType.Node, "pve"
        )
    with pytest.raises(UpdateFailed):
        await poll_api(
            hass, entry, _api(TimeoutError()), "nodes", ProxmoxType.Node, "pve"
        )


async def test_a_refused_ticket_is_renewed_and_the_read_repeated(
    hass: HomeAssistant,
) -> None:
    """
    Test the reported problem: a host off for a night demanded new credentials.

    A ticket renews itself with the ticket, and once that has expired the
    renewal is refused exactly like a wrong password. The library keeps the
    password and logs in again with it before giving up - and here that
    works, so the read is simply repeated.
    """
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    client = ProxmoxClient(
        hass,
        host="node.example.invalid",
        user="homeassistant",
        password="secret",  # noqa: S106 - invented
        realm="pve",
        verify_ssl=False,
    )
    with (
        patch(
            "custom_components.proxmoxve_custom._vendor.aioproxmox.ProxmoxHTTPAuth._get_new_tokens",
            new=AsyncMock(),
        ) as login,
        patch(
            "custom_components.proxmoxve_custom._vendor.aioproxmox.ProxmoxVE._request_once",
            new=AsyncMock(
                side_effect=[api_error(401, "Unauthorized", ""), {"status": "online"}]
            ),
        ) as request,
    ):
        await client.build_client()
        login.reset_mock()

        result = await poll_api(
            hass,
            entry,
            client.get_api_client(),
            "nodes/pve/status",
            ProxmoxType.Node,
            "pve",
        )

    assert result == {"status": "online"}
    assert request.await_count == 2
    # The login after the refusal carries the password, not the dead ticket.
    assert login.await_args.kwargs["password"] == "secret"


async def test_a_password_that_really_is_wrong_still_asks_for_credentials(
    hass: HomeAssistant,
) -> None:
    """Test the fresh login failing too is what reauthentication is for."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    refused = ProxmoxAuthError("Couldn't authenticate user x@pve: Code 401")

    with pytest.raises(ConfigEntryAuthFailed):
        await poll_api(
            hass, entry, _api(refused), "nodes/pve/status", ProxmoxType.Node, "pve"
        )


async def test_a_host_not_issuing_tickets_is_not_a_wrong_password(
    hass: HomeAssistant,
) -> None:
    """Test a login refused with anything but 401 fails the update instead."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    not_yet = ProxmoxAuthError("Couldn't authenticate user x@pve: Code 595")

    with pytest.raises(UpdateFailed):
        await poll_api(
            hass, entry, _api(not_yet), "nodes/pve/status", ProxmoxType.Node, "pve"
        )


async def test_a_refused_token_asks_for_credentials(hass: HomeAssistant) -> None:
    """Test a token has no login to repeat; its 401 goes straight to reauthentication."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    proxmox = _api(api_error(401, "Unauthorized", ""))

    with pytest.raises(ConfigEntryAuthFailed):
        await poll_api(
            hass, entry, proxmox, "nodes/pve/status", ProxmoxType.Node, "pve"
        )
    assert proxmox.request.await_count == 1


@pytest.mark.parametrize(
    "path",
    [
        "cluster/ha/resources",
        "cluster/ha/status/current",
        "cluster/status",
        "cluster/ceph/status",
    ],
)
async def test_forbidden_cluster_read_creates_permission_repair(
    hass: HomeAssistant, path: str
) -> None:
    """The optional credential label can be built for any cluster read."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={**USER_INPUT_OK, "ha_admin_username": "audit-user"}
    )
    entry.add_to_hass(hass)
    assert (
        await poll_api(hass, entry, _api(FORBIDDEN), path, ProxmoxType.Proxmox, path)
        is None
    )
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_forbidden")
    assert issue is not None
    assert "audit-user" in issue.translation_placeholders["items"]


async def test_forbidden_ha_membership_does_not_become_an_empty_set(
    hass: HomeAssistant,
) -> None:
    """Unreadable HA membership fails the refresh rather than unmanaging guests."""
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT_OK)
    entry.add_to_hass(hass)
    coordinator = ProxmoxHAResourcesCoordinator(
        hass=hass, proxmox=_api(FORBIDDEN), config_entry=entry
    )
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)


@pytest.mark.parametrize(
    "error", [api_error(401, "Unauthorized", "revoked"), ProxmoxAuthError("Code 401")]
)
async def test_admin_auth_failure_creates_repair_without_primary_reauth(
    hass: HomeAssistant, current_entry: MockConfigEntry, error: Exception
) -> None:
    """Refused optional credentials must not start primary reauthentication."""
    proxmox = _api(error, [])
    proxmox.is_ha_admin = True
    with pytest.raises(UpdateFailed, match="Optional cluster credentials"):
        await poll_api(
            hass, current_entry, proxmox, "cluster/ha/resources", ProxmoxType.Proxmox
        )
    assert not hass.config_entries.flow.async_progress()
    issue_id = f"{current_entry.entry_id}_cluster_auth"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    await poll_api(
        hass, current_entry, proxmox, "cluster/ha/resources", ProxmoxType.Proxmox
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_tasks_paginate_the_entire_day(
    hass: HomeAssistant, current_entry: MockConfigEntry
) -> None:
    """Count failures beyond the first page while bounding the attribute list."""
    now = 1800000000
    tasks = [{"status": "OK", "starttime": now - 100, "endtime": now - 50}] * 500
    failures = [{"status": "ERROR", "starttime": now - 200, "endtime": now - 150}] * 12
    proxmox = _api(tasks, failures)
    coordinator = ProxmoxTaskCoordinator(
        hass=hass,
        proxmox=proxmox,
        config_entry=current_entry,
        api_category="tasks",
        node_name="pve",
    )
    with patch(
        "custom_components.proxmoxve_custom.coordinator.time.time", return_value=now
    ):
        await coordinator.async_refresh()
    assert coordinator.data.failed_count == 12
    assert len(coordinator.data.recent_failures) == 10
    assert [call.kwargs["params"] for call in proxmox.request.await_args_list] == [
        {"since": now - 86400, "limit": 500, "start": 0},
        {"since": now - 86400, "limit": 500, "start": 500},
    ]
