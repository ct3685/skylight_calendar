"""Email/password sign-in (password_login.py) against a fake Skylight.

Runs the real module over real HTTP on 127.0.0.1 against fake_skylight_auth,
which models the sign-in page, its CSRF token and cookie, and the PKCE check
at /oauth/token. Adapted from upstream MegaTheLEGEND/skylight_calendar 9c58ada.
"""

from __future__ import annotations

import aiohttp
import pytest

from custom_components.skylight import password_login as mod

from . import fake_skylight_auth as fake_mod

pytestmark = pytest.mark.usefixtures("socket_enabled")

VERIFIER = "v" * 64


@pytest.fixture
async def server():
    fake = fake_mod.FakeSkylight()
    runner, base = await fake_mod.start(fake)
    session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
    yield fake, base, session
    await session.close()
    await runner.cleanup()


async def _sign_in(base, session, email=fake_mod.EMAIL, password=fake_mod.PASSWORD):
    return await mod.async_fetch_authorization_code(
        session,
        email=email,
        password=password,
        authorize_url=fake_mod.authorize_url(base, fake_mod.challenge_for(VERIFIER)),
        redirect_uri=fake_mod.REDIRECT_URI,
    )


async def test_signs_in_and_returns_a_code_that_exchanges(server) -> None:
    fake, base, session = server
    code = await _sign_in(base, session)
    async with session.post(f"{base}/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": fake_mod.REDIRECT_URI, "code_verifier": VERIFIER,
    }) as resp:
        assert resp.status == 200
        assert (await resp.json())["refresh_token"] == "refresh-1"


async def test_posts_the_form_like_a_browser(server) -> None:
    fake, base, session = server
    await _sign_in(base, session, email="Parent@Example.com")
    (posted,) = fake.posted
    assert set(posted) - {"_origin"} == {"authenticity_token", "email", "password"}
    assert posted["email"] == "Parent@Example.com"
    assert posted["_origin"] == base
    # The redirect URI is only parsed, never requested.
    assert [m + " " + p.split("?")[0] for m, p in fake.log] == [
        "GET /oauth/authorize", "GET /auth/session/new", "POST /auth/session", "GET /oauth/authorize",
    ]


async def test_wrong_password(server) -> None:
    fake, base, session = server
    with pytest.raises(mod.SkylightInvalidCredentials):
        await _sign_in(base, session, password="nope")
    assert fake.codes == {}


async def test_session_without_cookies_cannot_sign_in(server) -> None:
    fake, base, _ = server
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as no_cookies:
        with pytest.raises(mod.SkylightLoginError) as err:
            await _sign_in(base, no_cookies)
    assert not isinstance(err.value, mod.SkylightInvalidCredentials)


@pytest.mark.parametrize("mode", ["no_form", "deny", "consent", "foreign_redirect", "foreign_action"])
async def test_unexpected_pages_raise_login_error_for_fallback(server, mode) -> None:
    fake, base, session = server
    fake.mode = mode
    with pytest.raises(mod.SkylightLoginError) as err:
        await _sign_in(base, session)
    assert not isinstance(err.value, mod.SkylightInvalidCredentials)
    for text in (fake_mod.PASSWORD, "access_denied", "evil.example", "/auth/"):
        assert text not in str(err.value)


@pytest.mark.parametrize("mode", ["foreign_redirect", "foreign_action"])
async def test_password_is_never_sent_off_site(server, mode) -> None:
    fake, base, session = server
    fake.mode = mode
    requested: list[str] = []
    original = session._request

    async def spy(method, url, **kwargs):
        requested.append(str(url))
        return await original(method, url, **kwargs)

    session._request = spy
    with pytest.raises(mod.SkylightLoginError):
        await _sign_in(base, session)
    assert fake.posted == []
    assert all(url.startswith(base) for url in requested)


async def test_unreachable_is_reported_as_such() -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(mod.SkylightLoginUnreachable) as err:
            await _sign_in("http://127.0.0.1:9", session)
    assert "127.0.0.1" not in str(err.value)
    assert err.value.__context__ is None


def test_parser_finds_only_the_password_form() -> None:
    parse = mod._sign_in_form
    form = parse(fake_mod.FORM.format(token="t0k", flash=""))
    assert (form.action, form.method) == ("/auth/session", "post")
    assert form.inputs["authenticity_token"] == "t0k"
    assert parse('<form action="/auth/session" method="post"><input name="email"></form>') is None
    assert parse('<form action="/search"><input type="password" name="p"></form>') is None


def test_code_only_from_the_exact_redirect_uri() -> None:
    uri = fake_mod.REDIRECT_URI
    assert mod._code_from(f"{uri}?code=abc&state=x", uri) == "abc"
    assert mod._code_from("https://ourskylight.com/welcome-not?code=abc", uri) is None
    assert mod._code_from("https://evil.example/welcome?code=abc", uri) is None
    assert mod._code_from("http://ourskylight.com/welcome?code=abc", uri) is None
    with pytest.raises(mod.SkylightLoginError):
        mod._code_from(f"{uri}?error=access_denied", uri)
