"""Config, reauth and options flows."""

from __future__ import annotations

import base64
import hashlib
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.skylight.const import (
    CONF_ACCESS_TOKEN,
    CONF_FRAME_ID,
    CONF_LISTS_INTERVAL,
    DOMAIN,
)
from custom_components.skylight.password_login import (
    SkylightInvalidCredentials,
    SkylightLoginError,
    SkylightLoginUnreachable,
)

from .conftest import FRAME_ID, FakeSkylight

pytestmark = pytest.mark.usefixtures("patch_session")

CALLBACK = "https://ourskylight.com/welcome?code=good-code&state=x"


async def _browser(hass: HomeAssistant, result=None):
    """Start a sign-in (or continue a reauth) and pick the browser step."""
    if result is None:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["password", "browser"]
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "browser"}
    )


async def test_sign_in_creates_entry(hass: HomeAssistant, skylight: FakeSkylight) -> None:
    result = await _browser(hass)
    assert result["type"] is FlowResultType.FORM
    url = result["description_placeholders"]["auth_url"]
    assert url.startswith("https://app.ourskylight.com/oauth/authorize?")
    assert "code_challenge_method=S256" in url
    # No forced login, so an existing Skylight browser session can skip the form.
    assert "prompt=" not in url
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CALLBACK})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Test Home"
    assert result["data"][CONF_FRAME_ID] == FRAME_ID
    assert result["data"][CONF_ACCESS_TOKEN] == skylight.access_token
    form = skylight.calls_to("POST", r"^/oauth/token$")[0].kwargs["data"]
    assert form["code"] == "good-code"
    assert len(form["code_verifier"]) >= 43


async def test_rejected_code(hass: HomeAssistant) -> None:
    result = await _browser(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "bad-code"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "  "})
    assert result["errors"] == {"code": "invalid_code"}


async def test_network_failure_is_cannot_connect(hass: HomeAssistant, skylight: FakeSkylight) -> None:
    skylight.fail("POST", r"^/oauth/token$", TimeoutError())
    result = await _browser(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "good-code"})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate_frame_aborts(hass: HomeAssistant, entry_data) -> None:
    MockConfigEntry(domain=DOMAIN, data=entry_data, unique_id=f"skylight_frame_{FRAME_ID}").add_to_hass(hass)
    result = await _browser(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "good-code"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_tokens(hass: HomeAssistant, skylight: FakeSkylight, entry_data) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data, unique_id=f"skylight_frame_{FRAME_ID}", version=2)
    entry.add_to_hass(hass)
    result = await _browser(hass, await entry.start_reauth_flow(hass))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "good-code"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == skylight.access_token
    assert entry.data[CONF_FRAME_ID] == FRAME_ID


async def test_reauth_with_other_account_is_refused(hass: HomeAssistant, entry_data) -> None:
    entry_data[CONF_FRAME_ID] = "9999"
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data, unique_id="skylight_frame_9999", version=2)
    entry.add_to_hass(hass)
    result = await _browser(hass, await entry.start_reauth_flow(hass))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "good-code"})
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_ACCESS_TOKEN] == entry_data[CONF_ACCESS_TOKEN]


async def test_options_flow(hass: HomeAssistant, entry_data) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data, unique_id=f"skylight_frame_{FRAME_ID}", version=2)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LISTS_INTERVAL: 300}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_LISTS_INTERVAL] == 300
    assert entry.runtime_data.options[CONF_LISTS_INTERVAL] == 300
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {CONF_LISTS_INTERVAL: 5})


PASSWORD = "correct horse battery staple"
SIGN_IN = "custom_components.skylight.config_flow.async_fetch_authorization_code"


async def _password(hass: HomeAssistant, result=None):
    if result is None:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "password"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    return result


async def _submit(hass: HomeAssistant, result, sign_in):
    with patch(SIGN_IN, sign_in):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: " parent@example.com ", CONF_PASSWORD: PASSWORD}
        )


async def test_password_sign_in_creates_entry(
    hass: HomeAssistant, skylight: FakeSkylight, caplog: pytest.LogCaptureFixture
) -> None:
    sign_in = AsyncMock(return_value="good-code")
    result = await _submit(hass, await _password(hass), sign_in)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ACCESS_TOKEN] == skylight.access_token
    assert CONF_EMAIL not in result["data"]
    assert PASSWORD not in repr(result["data"])
    kwargs = sign_in.await_args.kwargs
    assert kwargs["email"] == "parent@example.com"
    assert kwargs["authorize_url"].startswith("https://app.ourskylight.com/oauth/authorize?")
    # The code is exchanged with the verifier of the challenge it was issued for.
    challenge = parse_qs(urlparse(kwargs["authorize_url"]).query)["code_challenge"][0]
    verifier = skylight.calls_to("POST", r"^/oauth/token$")[0].kwargs["data"]["code_verifier"]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") == challenge
    assert PASSWORD not in caplog.text


async def test_password_wrong(hass: HomeAssistant) -> None:
    result = await _submit(
        hass, await _password(hass), AsyncMock(side_effect=SkylightInvalidCredentials("x"))
    )
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "wrong_password"}


async def test_password_unexpected_page_falls_back_to_browser(hass: HomeAssistant) -> None:
    result = await _submit(
        hass, await _password(hass), AsyncMock(side_effect=SkylightLoginError("x"))
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "browser"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CALLBACK})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_password_network_failure_is_cannot_connect(hass: HomeAssistant) -> None:
    result = await _submit(
        hass, await _password(hass), AsyncMock(side_effect=SkylightLoginUnreachable("x"))
    )
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_password_reauth_with_other_account_is_refused(hass: HomeAssistant, entry_data) -> None:
    entry_data[CONF_FRAME_ID] = "9999"
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data, unique_id="skylight_frame_9999", version=2)
    entry.add_to_hass(hass)
    result = await _password(hass, await entry.start_reauth_flow(hass))
    result = await _submit(hass, result, AsyncMock(return_value="good-code"))
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_ACCESS_TOKEN] == entry_data[CONF_ACCESS_TOKEN]
