"""Sign-in with Ory Kratos and the short-lived Kivi token made from its session."""
import asyncio
import base64
import json
import time
from dataclasses import asdict, dataclass
from secrets import token_urlsafe
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import web

from . import __version__

USER_AGENT = f"kivi-linux/{__version__}"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=12)
TOKEN_LIFETIME = 900
REFRESH_MARGIN = 180
MINT_RETRY_DELAYS = (0.3, 0.7)
GOOGLE_TIMEOUT = 300
SESSION, TOKEN, ACCOUNT = "session", "token", "account"

SIGNED_OUT = "You are signed out. Sign in to Kivi again."
OFFLINE = "Can't reach Kivi. Check your internet connection."
TIMEOUT = "Kivi took too long to answer. Try again."
TROUBLE = "Kivi is having trouble right now. Try again in a moment."


class ServiceError(Exception):
    """`message` is fit to show to the user."""

    def __init__(self, code, message):
        super().__init__(code, message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Account:
    email: str
    name: str
    user_id: str


def is_safe_url(url):
    """TLS everywhere, except towards this computer."""
    parts = urlsplit(url)
    return parts.scheme in ("https", "wss") or (
        parts.scheme in ("http", "ws") and parts.hostname == "127.0.0.1")


async def request(http, method, url, *, headers=None, body=None):
    """Return (status, decoded JSON or {}).

    aiohttp's exceptions carry the request headers, so none of them may leave this function,
    not even as the context of another exception.
    """
    try:
        async with http.request(method, url, headers=headers, json=body, timeout=REQUEST_TIMEOUT,
                                allow_redirects=False) as response:
            raw = await response.read()
            status = response.status
    except asyncio.TimeoutError:
        failure = ServiceError("timeout", TIMEOUT)
    except aiohttp.ClientSSLError:
        failure = ServiceError("offline", "Couldn't make a secure connection to Kivi.")
    except aiohttp.ClientError:
        failure = ServiceError("offline", OFFLINE)
    else:
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {}
    raise failure


def _token_expiry(token):
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return time.time() + TOKEN_LIFETIME


def _error_messages(flow):
    ui = flow.get("ui") or {}
    groups = [ui.get("messages")] + [node.get("messages") for node in ui.get("nodes") or []]
    return [message["text"] for group in groups for message in group or [] if message.get("type") == "error"]


def _kratos_error(status, answer, fallback):
    if status >= 500:
        return ServiceError("server", "Kivi sign-in is having trouble right now. Try again in a moment.")
    if status == 429:
        return ServiceError("rejected", "Too many sign-in attempts. Wait a minute, then try again.")
    error = answer.get("error") or {}
    if error.get("id") == "session_verified_address_required":
        return ServiceError("rejected", "Verify your email address with Sarvam first, then sign in again.")
    if error.get("id") == "self_service_flow_return_to_forbidden":
        return ServiceError(
            "rejected", "Google sign-in isn't available in this app. Sign in with an email code or your password.")
    return ServiceError("rejected", " ".join(_error_messages(answer)) or fallback)


class Auth:
    """Everything here runs on the service's event loop."""

    def __init__(self, http, secrets, endpoints):
        self._http = http
        self._secrets = secrets
        self._endpoints = endpoints
        self._session = None
        self._token = None
        self._expiry = 0.0
        self._mint_lock = asyncio.Lock()
        self._code_flow = None
        self._google_callback = None
        self.account = None

    async def _secret(self, method, *args):
        try:
            return await asyncio.to_thread(getattr(self._secrets, method), *args)
        except OSError:
            raise ServiceError(
                "rejected", "Couldn't use the login keyring. Unlock it, then try again.") from None

    # Session

    async def restore(self):
        session = await self._secret("get", SESSION)
        if not session:
            return None
        stored = await self._secret("get", ACCOUNT)
        token = await self._secret("get", TOKEN)
        self._session = session
        self.account = Account(**json.loads(stored)) if stored else None
        if token:
            self._token, self._expiry = token, _token_expiry(token)
        try:
            await self._refresh_account()
        except ServiceError as error:
            # Offline at login: keep the stored account, the token is checked again when it is needed.
            if error.code == "signed_out":
                return None
            if self.account is None:
                raise
        return self.account

    async def _refresh_account(self):
        session = self._session
        status, answer = await self._whoami(session)
        if self._session != session:
            return
        if status == 401:
            await self._forget()
            raise ServiceError("signed_out", SIGNED_OUT)
        if status != 200:
            raise _kratos_error(status, answer, TROUBLE)
        self.account = self._account_of(answer)

    async def _whoami(self, session):
        return await request(self._http, "GET", self._endpoints.login + "sessions/whoami",
                             headers={"X-Session-Token": session})

    @staticmethod
    def _account_of(session):
        identity = session["identity"]
        traits = identity.get("traits") or {}
        email = traits.get("email") or ""
        return Account(email=email, name=traits.get("name") or email, user_id=identity["id"])

    async def _complete(self, answer):
        """Finish any sign-in: check the identity, make a first token, then store both."""
        session = answer.get("session_token")
        if not session:
            raise ServiceError("server", TROUBLE)
        status, who = await self._whoami(session)
        if status != 200:
            raise _kratos_error(status, who, TROUBLE)
        account = self._account_of(who)
        token = await self._mint(session)
        await self._secret("set", SESSION, session)
        await self._secret("set", TOKEN, token)
        await self._secret("set", ACCOUNT, json.dumps(asdict(account)))
        self._session, self._token, self._expiry = session, token, _token_expiry(token)
        self._code_flow = None
        self.account = account
        return account

    async def _forget(self):
        self._session = self._token = self.account = None
        self._expiry = 0.0
        for key in (SESSION, TOKEN, ACCOUNT):
            await self._secret("delete", key)

    async def sign_out(self):
        self._abandon_google()
        session = self._session or await self._secret("get", SESSION)
        await self._forget()
        if session:
            try:
                async with asyncio.timeout(5):
                    await request(self._http, "DELETE", self._endpoints.login + "self-service/logout/api",
                                  body={"session_token": session})
            except (ServiceError, TimeoutError):
                pass  # signed out on this computer either way

    # Kivi token

    async def token(self, rejected=None):
        """A token good for at least REFRESH_MARGIN seconds and different from `rejected`."""
        async with self._mint_lock:
            session = self._session
            if session is None:
                raise ServiceError("signed_out", SIGNED_OUT)
            if self._token and self._token != rejected and time.time() < self._expiry - REFRESH_MARGIN:
                return self._token
            try:
                token = await self._mint(session)
            except ServiceError as error:
                if error.code == "signed_out":
                    # The token service's 401 alone doesn't prove that the session is gone.
                    await self._refresh_account()
                raise
            if self._session != session:
                raise ServiceError("signed_out", SIGNED_OUT)
            self._token, self._expiry = token, _token_expiry(token)
            await self._secret("set", TOKEN, token)
            if self._session != session:  # signed out while the keyring was written
                await self._secret("delete", TOKEN)
                raise ServiceError("signed_out", SIGNED_OUT)
            return token

    async def _mint(self, session):
        for delay in (*MINT_RETRY_DELAYS, None):
            try:
                status, answer = await request(
                    self._http, "POST", self._endpoints.org + "api/v2/auth/jwt",
                    headers={"X-Session-Token": session}, body={})
            except ServiceError as error:
                if error.code != "offline" or delay is None:
                    raise
            else:
                # A new account is an organization member only after a moment.
                if status != 403 or answer.get("error") != "NOT_AN_ORG_MEMBER" or delay is None:
                    break
            await asyncio.sleep(delay)
        if status == 200 and answer.get("token"):
            return answer["token"]
        if status == 401:
            raise ServiceError("signed_out", "Kivi didn't accept your sign-in. Sign out, then sign in again.")
        if status == 429:
            raise ServiceError("rejected", "Too many sign-in attempts. Wait a minute, then try again.")
        if status >= 500:
            raise ServiceError("server", TROUBLE)
        raise ServiceError("rejected", {
            "EMAIL_NOT_VERIFIED": "Verify your email address with Sarvam first, then sign in again.",
            "NOT_AN_ORG_MEMBER": "Your account is still being set up. Try again in a moment.",
            "IP_NOT_ALLOWED": "Your organization doesn't allow Kivi on this network.",
        }.get(answer.get("error"), "Kivi couldn't open your account. Sign out, then sign in again."))

    # Ways to sign in

    async def _start_flow(self, **query):
        url = self._endpoints.login + "self-service/login/api"
        if query:
            url += "?" + urlencode(query)
        status, flow = await request(self._http, "GET", url)
        if status != 200:
            raise _kratos_error(status, flow, TROUBLE)
        # The password goes to this address, so it must be the sign-in server itself.
        if urlsplit(flow["ui"]["action"])[:2] != urlsplit(self._endpoints.login)[:2]:
            raise ServiceError("server", TROUBLE)
        return flow

    async def sign_in_password(self, email, password):
        flow = await self._start_flow()
        status, answer = await request(
            self._http, "POST", flow["ui"]["action"],
            body={"method": "password", "identifier": email, "password": password})
        if status != 200:
            raise _kratos_error(status, answer, "The email or password is wrong.")
        return await self._complete(answer)

    async def request_code(self, email):
        flow = await self._start_flow()
        action = flow["ui"]["action"]
        status, answer = await request(self._http, "POST", action, body={"method": "code", "identifier": email})
        # Kratos answers an API flow with 400 also when it did send the code.
        if status != 200 and (answer.get("state") != "sent_email" or _error_messages(answer)):
            raise _kratos_error(status, answer, "Couldn't send a code to this address.")
        self._code_flow = action, email

    async def submit_code(self, code):
        if self._code_flow is None:
            raise ServiceError("rejected", "Ask for a new code first.")
        action, email = self._code_flow
        status, answer = await request(
            self._http, "POST", action, body={"method": "code", "identifier": email, "code": code.strip()})
        if status == 410:
            self._code_flow = None
            raise ServiceError("rejected", "This code has expired. Ask for a new one.")
        if status != 200:
            raise _kratos_error(status, answer, "This code is wrong. Check it and try again.")
        return await self._complete(answer)

    def _abandon_google(self):
        if self._google_callback and not self._google_callback.done():
            self._google_callback.set_exception(ServiceError("rejected", "Google sign-in was cancelled."))

    async def sign_in_google(self, open_url):
        self._abandon_google()
        callback = self._google_callback = asyncio.get_running_loop().create_future()
        async with Loopback(callback, self._endpoints.google_port) as loopback:
            flow = await self._start_flow(
                return_to=self._endpoints.google_return_to or loopback.url,
                return_session_token_exchange_code="true")
            status, answer = await request(
                self._http, "POST", flow["ui"]["action"], body={"method": "oidc", "provider": "google"})
            browser_url = answer.get("redirect_browser_to")
            if status != 422 or not browser_url or not is_safe_url(browser_url):
                raise _kratos_error(status, answer, "Couldn't start Google sign-in.")
            open_url(browser_url + ("&" if "?" in browser_url else "?") + "prompt=select_account")
            try:
                async with asyncio.timeout(GOOGLE_TIMEOUT):
                    query = await callback
            except TimeoutError:
                raise ServiceError("timeout", "Google sign-in wasn't finished in the browser.") from None
        if query.get("error"):
            raise ServiceError("rejected", "Google sign-in was cancelled.")
        if not query.get("code"):
            raise ServiceError(
                "rejected", "This email already has a Sarvam account without Google. "
                            "Sign in with an email code or your password.")
        # The code is only good together with this flow's own secret half, so one that was
        # planted from another flow is refused here.
        status, answer = await request(
            self._http, "GET", self._endpoints.login + "sessions/token-exchange?" + urlencode(
                {"init_code": flow["session_token_exchange_code"], "return_to_code": query["code"]}))
        if status != 200:
            raise _kratos_error(status, {}, "Couldn't finish Google sign-in. Try again.")
        return await self._complete(answer)


class Loopback:
    """Waits on 127.0.0.1 for the browser to come back, for one sign-in only."""

    def __init__(self, callback, port):
        self._callback = callback
        self._port = port
        # The hosted landing page has a fixed address, so there the check is left to the token
        # exchange, which only takes a code that belongs to our own flow.
        self._state = None if port else token_urlsafe(16)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/callback", self._handle, allow_head=False)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self._port)
        try:
            await site.start()
        except OSError:
            await self._runner.cleanup()
            raise ServiceError(
                "rejected", f"Google sign-in needs port {self._port}, which another program is using. "
                            "Sign in with an email code or your password instead.") from None
        self._host = "127.0.0.1:%d" % self._runner.addresses[0][1]
        self.url = f"http://{self._host}/callback" + (f"?state={self._state}" if self._state else "")
        return self

    async def __aexit__(self, *_):
        await self._runner.cleanup()

    async def _handle(self, request):
        if request.host != self._host or (self._state and request.query.get("state") != self._state):
            raise web.HTTPNotFound
        if not self._callback.done():
            self._callback.set_result(dict(request.query))
        return web.Response(
            content_type="text/html", headers={"Referrer-Policy": "no-referrer", "Connection": "close"},
            text="<!doctype html><title>Kivi</title><p>You can close this tab and go back to Kivi.")
