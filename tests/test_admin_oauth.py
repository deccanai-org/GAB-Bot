"""Signing in to the admin app with Work OS (OAuth code + PKCE + client secret), against a fake
Work OS: the whole login, every refusal, the session cookie and the audit trail."""

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, unused_port

from gab_faq.admin import app as admin_app
from gab_faq.knowledge_store import SqliteKnowledgeStore

SECRET, TOKEN = "client-secret-for-tests", "access-token-for-tests"
INFO = {
    "sub": "u-1",
    "name": "Asha Rao",
    "email": "asha@example.com",
    "picture": "",
    "role": "pm",
    "allowed": True,
    "projects": [],
}


class FakeWorkOS:
    """/oauth/token and /oauth/userinfo as Work OS answers them; records what it was sent."""

    def __init__(self):
        self.challenge = ""
        self.token_status, self.info, self.info_status = 200, dict(INFO), 200
        self.token_forms: list[dict] = []
        self.userinfo_auth: list[str] = []

    async def token(self, request):
        form = dict(await request.post())
        self.token_forms.append(form)
        verifier = form.get("code_verifier", "")
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        pkce_ok = digest.rstrip(b"=").decode() == self.challenge
        if self.token_status != 200 or form.get("client_secret") != SECRET or not pkce_ok:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response(
            {
                "access_token": TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "openid profile email",
            }
        )

    async def userinfo(self, request):
        auth = request.headers.get("Authorization", "")
        self.userinfo_auth.append(auth)
        if auth != f"Bearer {TOKEN}":
            return web.json_response({"error": "invalid_token"}, status=401)
        return web.json_response(self.info, status=self.info_status)

    def app(self):
        app = web.Application()
        app.router.add_post("/oauth/token", self.token)
        app.router.add_get("/oauth/userinfo", self.userinfo)
        return app


class Admin:
    def __init__(self, client, workos, store, oauth):
        self.client, self.workos, self.store, self.oauth = client, workos, store, oauth
        self.origin = f"http://127.0.0.1:{client.server.port}"

    def get(self, path, cookies=None):
        return self.client.get(path, headers=cookies or {}, allow_redirects=False)

    async def start_login(self):
        """GET /login: the authorize redirect, the state, and the sign-in cookie."""
        response = await self.get("/login")
        assert response.status == 303
        location = response.headers["Location"]
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        self.workos.challenge = query["code_challenge"]
        cookie = response.cookies[admin_app.FLOW_COOKIE]
        return location, query, cookie

    async def callback(self, state, cookie_value, code="the-code"):
        headers = {"Cookie": f"{admin_app.FLOW_COOKIE}={cookie_value}"}
        path = f"/auth/callback?code={code}&state={state}"
        return await self.client.get(path, headers=headers, allow_redirects=False)

    async def sign_in(self):
        _, query, cookie = await self.start_login()
        return await self.callback(query["state"], cookie.value)


def run_admin(tmp_path, scenario, prefix=""):
    async def main():
        workos = FakeWorkOS()
        async with TestServer(workos.app()) as fake:
            oauth = admin_app.OAuthConfig(
                client_id="gab-admin",
                client_secret=SECRET,
                signing_key="k" * 40,
                public_url=f"http://127.0.0.1:{(port := unused_port())}{prefix}",
                api_base=f"http://127.0.0.1:{fake.port}",
                app_base="https://app.workos.example",
            )
            store = SqliteKnowledgeStore(tmp_path / "k.sqlite3")
            app = admin_app.create_app(store, oauth, prefix=prefix)
            root = web.Application()
            if prefix:
                root.add_subapp(prefix, app)
            else:
                root = app
            async with TestClient(TestServer(root, port=port)) as client:
                await scenario(Admin(client, workos, store, oauth))

    asyncio.run(main())


def session_of(response):
    return response.cookies[admin_app.SESSION_COOKIE]


def test_login_redirects_to_work_os_with_pkce_and_state(tmp_path):
    async def scenario(admin):
        location, query, cookie = await admin.start_login()
        assert location.startswith("https://app.workos.example/oauth/authorize?")
        assert query["response_type"] == "code" and query["client_id"] == "gab-admin"
        assert query["redirect_uri"] == admin.oauth.redirect_uri
        assert query["redirect_uri"].endswith("/auth/callback")
        assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
        assert query["scope"] == "openid profile email" and "scope=openid%20profile%20email" in (
            location
        )
        assert cookie["httponly"] and cookie["samesite"] == "Lax" and cookie["max-age"] == "600"
        assert SECRET not in location

    run_admin(tmp_path, scenario)


def test_full_login_gives_a_session_and_shows_who_is_signed_in(tmp_path):
    async def scenario(admin):
        done = await admin.sign_in()
        assert done.status == 303 and done.headers["Location"] == "/"
        cookie = session_of(done)
        assert cookie["httponly"] and cookie["samesite"] == "Lax"
        assert cookie["max-age"] == str(8 * 3600) and not cookie["secure"]  # http = local
        [form] = admin.workos.token_forms
        assert form["grant_type"] == "authorization_code" and form["code"] == "the-code"
        assert form["redirect_uri"] == admin.oauth.redirect_uri
        assert form["client_id"] == "gab-admin" and form["client_secret"] == SECRET
        assert admin.workos.userinfo_auth == [f"Bearer {TOKEN}"]
        assert TOKEN not in cookie.value and SECRET not in cookie.value
        page = await admin.get("/", {"Cookie": f"{admin_app.SESSION_COOKIE}={cookie.value}"})
        text = await page.text()
        assert page.status == 200
        assert "Signed in as Asha Rao &lt;asha@example.com&gt;" in text
        assert '<form method=post action="/logout"' in text and ">Sign out</button>" in text

    run_admin(tmp_path, scenario)


def test_the_session_cookie_is_secure_when_the_public_address_is_https(tmp_path):
    async def scenario(admin):
        object.__setattr__(admin.oauth, "public_url", "https://admin.example.com")
        done = await admin.sign_in()
        assert done.status == 303 and session_of(done)["secure"]

    run_admin(tmp_path, scenario)


def test_a_wrong_state_is_refused_and_repeated_ones_never_lock_anyone_out(tmp_path):
    async def scenario(admin):
        _, _, cookie = await admin.start_login()
        bad = await admin.callback("not-the-state", cookie.value)
        assert bad.status == 400 and admin_app.SESSION_COOKIE not in bad.cookies
        assert admin.workos.token_forms == []  # never reached Work OS
        nothing = await admin.get("/auth/callback?code=x&state=y")  # no sign-in cookie at all
        assert nothing.status == 400
        for _ in range(10):  # no lockout: anyone failing must not lock the admins out
            assert (await admin.callback("nope", cookie.value)).status == 400
        assert (await admin.get("/login")).status == 303

    run_admin(tmp_path, scenario)


def test_a_sign_in_cookie_cannot_be_used_as_a_session(tmp_path):
    async def scenario(admin):
        _, _, cookie = await admin.start_login()
        forged = {"Cookie": f"{admin_app.SESSION_COOKIE}={cookie.value}"}
        assert (await admin.get("/", forged)).status == 303

    run_admin(tmp_path, scenario)


def test_a_token_error_from_work_os_signs_nobody_in(tmp_path):
    async def scenario(admin):
        admin.workos.token_status = 400
        done = await admin.sign_in()
        text = await done.text()
        assert done.status == 400 and "Sign-in failed" in text
        assert admin_app.SESSION_COOKIE not in done.cookies
        assert admin.workos.userinfo_auth == []
        assert "invalid_grant" not in text and SECRET not in text

    run_admin(tmp_path, scenario)


def test_a_rejected_userinfo_signs_nobody_in(tmp_path):
    async def scenario(admin):
        admin.workos.info_status = 401
        done = await admin.sign_in()
        assert done.status == 400 and admin_app.SESSION_COOKIE not in done.cookies

    run_admin(tmp_path, scenario)


def test_an_account_that_is_not_allowed_is_refused(tmp_path):
    async def scenario(admin):
        admin.workos.info["allowed"] = False
        done = await admin.sign_in()
        assert done.status == 403
        assert "Your Work OS account cannot manage this bot" in await done.text()
        assert admin_app.SESSION_COOKIE not in done.cookies

    run_admin(tmp_path, scenario)


def test_the_session_ends_after_eight_hours(tmp_path, monkeypatch):
    async def scenario(admin):
        cookies = {
            "Cookie": f"{admin_app.SESSION_COOKIE}={session_of(await admin.sign_in()).value}"
        }
        assert (await admin.get("/", cookies)).status == 200
        now = admin_app._now()
        monkeypatch.setattr(admin_app, "_now", lambda: now + 8 * 3600 - 60)
        assert (await admin.get("/", cookies)).status == 200
        monkeypatch.setattr(admin_app, "_now", lambda: now + 8 * 3600 + 60)
        expired = await admin.get("/", cookies)
        assert expired.status == 303 and expired.headers["Location"] == "/login"

    run_admin(tmp_path, scenario)


def test_logout_clears_the_cookie_and_returns_to_the_login(tmp_path):
    async def scenario(admin):
        token = session_of(await admin.sign_in()).value
        cookie = {"Cookie": f"{admin_app.SESSION_COOKIE}={token}"}
        assert (await admin.get("/logout", cookie)).status == 405  # a link cannot sign anyone out
        cross = await admin.client.post(
            "/logout", headers={**cookie, "Origin": "https://evil.example"}, allow_redirects=False
        )
        assert cross.status == 403
        assert (await admin.get("/", cookie)).status == 200  # still signed in
        done = await admin.client.post(
            "/logout", headers={**cookie, "Origin": admin.origin}, allow_redirects=False
        )
        assert done.status == 303 and done.headers["Location"] == "/login"
        cleared = session_of(done)
        assert cleared.value == "" and cleared["max-age"] == "0"

    run_admin(tmp_path, scenario)


def test_a_copied_cookie_stops_working_after_sign_out(tmp_path):
    async def scenario(admin):
        first = session_of(await admin.sign_in()).value
        other = session_of(await admin.sign_in()).value  # e.g. a second browser
        cookie = {"Cookie": f"{admin_app.SESSION_COOKIE}={first}"}
        assert (await admin.get("/", cookie)).status == 200
        await admin.client.post(
            "/logout", headers={**cookie, "Origin": admin.origin}, allow_redirects=False
        )
        for token in (first, other):  # sign-out ends every session of this person
            page = await admin.get("/", {"Cookie": f"{admin_app.SESSION_COOKIE}={token}"})
            assert page.status == 303 and page.headers["Location"] == "/login"
        again = session_of(await admin.sign_in()).value
        page = await admin.get("/", {"Cookie": f"{admin_app.SESSION_COOKIE}={again}"})
        assert page.status == 200
        assert admin.store.session_version("u-1") == 1

    run_admin(tmp_path, scenario)


def test_the_audit_log_records_the_person_not_a_shared_name(tmp_path):
    async def scenario(admin):
        admin.store.create_draft("a.md", "---\ntitle: A\n---\nA1. Q?\nAnswer.\n", "import")
        token = session_of(await admin.sign_in()).value
        headers = {"Cookie": f"{admin_app.SESSION_COOKIE}={token}", "Origin": admin.origin}
        text = "---\ntitle: A\n---\nA1. Q?\nA new answer.\n"
        saved = await admin.client.post(
            "/doc/a.md/save", data={"text": text}, headers=headers, allow_redirects=False
        )
        assert saved.status == 303
        actors = {row["actor"] for row in admin.store.audit_log() if row["action"] == "edit"}
        assert actors == {"Asha Rao <asha@example.com>"}
        activity = await admin.get("/audit", {"Cookie": headers["Cookie"]})
        assert "Asha Rao &lt;asha@example.com&gt;" in await activity.text()

    run_admin(tmp_path, scenario)


def test_an_unauthenticated_page_request_goes_to_the_login(tmp_path):
    async def scenario(admin):
        for path in ("/", "/upload", "/audit", "/doc/a.md"):
            response = await admin.get(path)
            assert response.status == 303 and response.headers["Location"] == "/login"
        post = await admin.client.post(
            "/seed", headers={"Origin": admin.origin}, allow_redirects=False
        )
        assert post.status == 303 and post.headers["Location"] == "/login"
        assert admin.store.list_documents() == []

    run_admin(tmp_path, scenario)


def test_writes_without_an_origin_are_still_refused_when_signed_in(tmp_path):
    async def scenario(admin):
        cookie = f"{admin_app.SESSION_COOKIE}={session_of(await admin.sign_in()).value}"
        headers = {"Cookie": cookie}
        refused = await admin.client.post("/seed", headers=headers, allow_redirects=False)
        assert refused.status == 403
        evil = {**headers, "Origin": "https://evil.example"}
        refused = await admin.client.post("/seed", headers=evil, allow_redirects=False)
        assert refused.status == 403

    run_admin(tmp_path, scenario)


def test_pages_keep_the_security_headers_and_form_action_self(tmp_path):
    async def scenario(admin):
        response = await admin.get("/login")
        csp = response.headers["Content-Security-Policy"]
        assert "form-action 'self'" in csp and "default-src 'none'" in csp
        assert response.headers["Cache-Control"] == "no-store"

    run_admin(tmp_path, scenario)


def test_the_flow_works_under_a_mount_prefix(tmp_path):
    async def scenario(admin):
        response = await admin.get("/admin/login")
        query = parse_qs(urlsplit(response.headers["Location"]).query)
        assert query["redirect_uri"][0].endswith("/admin/auth/callback")
        admin.workos.challenge = query["code_challenge"][0]
        flow = response.cookies[admin_app.FLOW_COOKIE]
        assert flow["path"] == "/admin/auth"
        done = await admin.client.get(
            f"/admin/auth/callback?code=c&state={query['state'][0]}",
            headers={"Cookie": f"{admin_app.FLOW_COOKIE}={flow.value}"},
            allow_redirects=False,
        )
        assert done.status == 303 and done.headers["Location"] == "/admin/"
        assert session_of(done)["path"] == "/admin"

    run_admin(tmp_path, scenario, prefix="/admin")


GOOD = {
    "WORKOS_OAUTH_CLIENT_ID": "gab-admin",
    "WORKOS_OAUTH_CLIENT_SECRET": SECRET,
    "ADMIN_SESSION_SECRET": "s" * 40,
    "ADMIN_PUBLIC_URL": "https://admin.example.com/admin/",
    "WORKOS_API_BASE": "https://api.workos.example/",
    "WORKOS_APP_BASE": "https://app.workos.example",
}


def test_settings_load_and_missing_ones_are_named_without_values():
    config = admin_app.load_oauth_config(GOOD)
    assert config.redirect_uri == "https://admin.example.com/admin/auth/callback"
    assert config.api_base == "https://api.workos.example"
    for name in GOOD:
        env = {k: v for k, v in GOOD.items() if k != name}
        with pytest.raises(ValueError, match=name):
            admin_app.load_oauth_config(env)
    with pytest.raises(ValueError, match="ADMIN_SESSION_SECRET"):
        admin_app.load_oauth_config({**GOOD, "ADMIN_SESSION_SECRET": "short"})
    with pytest.raises(ValueError, match="ADMIN_PUBLIC_URL"):
        admin_app.load_oauth_config({**GOOD, "ADMIN_PUBLIC_URL": "admin.example.com"})


def test_the_server_refuses_to_start_without_the_settings(tmp_path, monkeypatch, capsys):
    from gab_faq.admin.__main__ import main

    for name in GOOD:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GAB_ADMIN_PASSWORD", "a password that is no longer read")
    assert main(["--store", str(tmp_path / "k.sqlite3")]) == 2
    error = capsys.readouterr().err
    assert "WORKOS_OAUTH_CLIENT_SECRET" in error and "ADMIN_SESSION_SECRET" in error


def test_referrer_policy_is_same_origin_so_forms_keep_their_origin(tmp_path):
    async def scenario(admin):
        response = await admin.get("/login")
        assert response.headers["Referrer-Policy"] == "same-origin"

    run_admin(tmp_path, scenario)
