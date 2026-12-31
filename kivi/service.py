"""Kivi's network service: dictation, usage, privacy and sign-in, on an asyncio thread of its own."""
import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp

from . import __version__
from .auth import (OFFLINE, SIGNED_OUT, TIMEOUT, TROUBLE, USER_AGENT, Account, Auth, ServiceError,
                   is_safe_url, request)

__all__ = ["Account", "Endpoints", "PRODUCTION", "Privacy", "Result", "Service", "ServiceError", "Take", "Usage"]

log = logging.getLogger(__name__)

FRAME_BYTES = 3200          # 100 ms
OPEN_BUDGET = 12
OPEN_RETRY_DELAY = 0.5
ACK_TIMEOUT = 4
READY_TIMEOUT = 1           # older servers never send `ready`
PING_INTERVAL = 20
PONG_TIMEOUT = 8
TOKEN_REFRESH_INTERVAL = 720
FINAL_SILENCE = 30          # after the end of speech, without any news from the server
FINAL_CAP = 128
RECOVERY_BUDGET = 10


@dataclass(frozen=True)
class Endpoints:
    kivi: str = "https://kivi.sarvam.ai/"
    login: str = "https://login.sarvam.ai/identity/"
    org: str = "https://auth.sarvam.ai/"
    google_return_to: str | None = None     # None: straight to the loopback listener
    google_port: int = 0                    # 0: any free port


# Sarvam's sign-in server refuses loopback return addresses. This page of theirs is allowed, and
# forwards the browser to port 51234 on this computer, whatever the system is.
PRODUCTION = Endpoints(google_return_to="https://kivi.sarvam.ai/auth/done/windows", google_port=51234)


@dataclass(frozen=True)
class Usage:
    words: int
    limit: int | None
    plan: str
    period: str = "month"   # or "week"; what words and limit are for
    week_words: int | None = None


@dataclass(frozen=True)
class Privacy:
    zdr: bool | None        # None: the server didn't say
    enforced_by_org: bool
    retention_off: bool | None = None


@dataclass(frozen=True)
class Result:
    text: str
    raw_text: str
    language: str | None
    zdr_active: bool | None


def _timezone():
    try:
        name = os.readlink("/etc/localtime").partition("zoneinfo/")[2]
    except OSError:
        name = ""
    return name or "UTC"


def _flag(message, key):
    value = message.get(key)
    return value if isinstance(value, bool) else None


def _privacy(answer):
    retention = _flag(answer, "data_retention_enabled")
    return Privacy(zdr=_flag(answer, "zdr_active"), enforced_by_org=_flag(answer, "enforced_by_org") is True,
                   retention_off=None if retention is None else not retention)


def _dictation_error(code, heard_words):
    if code == "USAGE_LIMIT_EXCEEDED":
        return ServiceError("quota", "You have used all the words in your Kivi plan for now.")
    if code == "UNAUTHORIZED":
        return ServiceError("signed_out", SIGNED_OUT)
    if code in ("EMPTY_TRANSCRIPT", "STT_NO_RESULT", "IDLE_TIMEOUT") and not heard_words:
        return ServiceError("no_speech", "Kivi didn't hear any words.")
    if code == "IDLE_TIMEOUT":
        return ServiceError("timeout", "Kivi stopped listening after a long silence.")
    if code == "SERVICE_BUSY":
        return ServiceError("server", "Kivi is busy right now. Try again in a moment.")
    return ServiceError("server", TROUBLE)


class _LinkLost(Exception):
    pass


class Service:
    def __init__(self, secrets, *, endpoints=PRODUCTION):
        for url in (endpoints.kivi, endpoints.login, endpoints.org):
            if not is_safe_url(url):
                raise ValueError(f"not a secure address: {url}")
        self._endpoints = endpoints
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="kivi-service", daemon=True)
        self._thread.start()
        self._submit(self._start(secrets)).result()

    async def _start(self, secrets):
        self._http = aiohttp.ClientSession(
            headers={"User-Agent": USER_AGENT}, cookie_jar=aiohttp.DummyCookieJar())
        self._auth = Auth(self._http, secrets, self._endpoints)

    def _submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    @property
    def account(self):
        return self._auth.account

    def restore(self):
        return self._submit(self._auth.restore())

    def sign_in_google(self, open_url):
        """`open_url` is called on the service's thread."""
        return self._submit(self._auth.sign_in_google(open_url))

    def sign_in_password(self, email, password):
        return self._submit(self._auth.sign_in_password(email, password))

    def request_code(self, email):
        return self._submit(self._auth.request_code(email))

    def submit_code(self, code):
        return self._submit(self._auth.submit_code(code))

    def sign_out(self):
        return self._submit(self._auth.sign_out())

    def usage(self):
        return self._submit(self._usage())

    def privacy(self):
        return self._submit(self._get_privacy())

    def set_zdr(self, on):
        return self._submit(self._set_zdr(on))

    def start_take(self, *, zdr, on_interim):
        """`on_interim` gets the whole text so far, on the service's thread."""
        return Take(self, zdr, on_interim)

    def close(self):
        self._submit(self._stop()).result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()

    async def _stop(self):
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._http.close()

    async def _usage(self):
        usage = await self._api("GET", "v1/usage")
        plan = usage.get("plan") or (await self._api("GET", "v1/billing/entitlement")).get("plan")
        week = usage.get("weekly_billable_word_count")
        if usage.get("weekly_word_limit") is not None:
            return Usage(words=week or 0, limit=usage["weekly_word_limit"], plan=plan or "", period="week",
                         week_words=week or 0)
        return Usage(words=usage.get("billable_word_count") or 0, limit=usage.get("monthly_word_limit"),
                     plan=plan or "", week_words=week)

    async def _get_privacy(self):
        return _privacy(await self._api("GET", "v1/privacy-settings"))

    async def _set_zdr(self, on):
        return _privacy(await self._api("PUT", "v1/privacy-settings", {"data_retention_enabled": not on}))

    def _headers(self, token):
        return {"Authorization": f"Bearer {token}", "X-Client-Platform": "linux",
                "X-Client-Version": __version__, "X-Client-Timezone": _timezone()}

    async def _api(self, method, path, body=None):
        status, answer = await self._api_answer(method, path, body)
        if status == 200:
            return answer
        if status >= 500:
            raise ServiceError("server", TROUBLE)
        raise ServiceError("rejected", "Kivi refused this request.")

    async def _api_answer(self, method, path, body=None):
        token = None
        for _ in range(2):
            token = await self._auth.token(rejected=token)
            status, answer = await request(
                self._http, method, self._endpoints.kivi + path, headers=self._headers(token), body=body)
            if status != 401:
                return status, answer
        raise ServiceError("signed_out", SIGNED_OUT)


class Take:
    """One dictation. The socket opens at once; audio waits here until the server is ready."""

    def __init__(self, service, zdr, on_interim):
        self._service = service
        self._loop = service._loop
        self._zdr = zdr
        self._on_interim = on_interim
        self._future = concurrent.futures.Future()
        self._audio = bytearray()
        self._more = asyncio.Event()
        self._ready = asyncio.Event()
        self._pong = asyncio.Event()
        self._finished = False
        self._end_sent = None       # loop time
        self._segments = {}
        self._task = service._submit(self._run())

    def push(self, pcm):
        self._loop.call_soon_threadsafe(self._push, bytes(pcm))

    def finish(self):
        self._loop.call_soon_threadsafe(self._finish)
        return self._future

    def cancel(self):
        self._future.cancel()
        self._task.cancel()

    def _push(self, pcm):
        self._audio += pcm
        self._more.set()

    def _finish(self):
        self._finished = True
        self._more.set()

    def _settle(self, result=None, error=None):
        if not self._future.set_running_or_notify_cancel():
            return
        if error:
            self._future.set_exception(error)
        else:
            self._future.set_result(result)

    async def _run(self):
        try:
            socket, ack = await self._open()
            try:
                self._settle(await self._converse(socket, ack))
            except asyncio.CancelledError:
                await self._send_cancel(socket)
                raise
            finally:
                await socket.close()
        except ServiceError as error:
            self._settle(error=error)
        except asyncio.CancelledError:
            self._future.cancel()
            raise
        except Exception as error:
            # Only the type: the message could hold what was said.
            log.error("dictation failed: %s", type(error).__name__)
            self._settle(error=ServiceError("server", TROUBLE))

    # Opening

    async def _open(self):
        """Connect and wait for `ack`. Retry a failed connection, and a refused token once."""
        give_up = self._loop.time() + OPEN_BUDGET
        rejected = None
        while True:
            token = await self._service._auth.token(rejected=rejected)
            try:
                return await self._connect(token, give_up)
            except ServiceError as error:
                if error.code == "signed_out" and rejected is None:
                    rejected = token
                    continue
                if error.code not in ("offline", "timeout") or self._loop.time() + OPEN_RETRY_DELAY > give_up:
                    raise
            await asyncio.sleep(OPEN_RETRY_DELAY)

    async def _connect(self, token, give_up):
        # As in auth.request, aiohttp's exceptions hold the token and must not get out.
        socket = None
        try:
            async with asyncio.timeout_at(give_up):
                socket = await self._service._http.ws_connect(
                    "ws" + self._service._endpoints.kivi.removeprefix("http") + "v1/dictate/stream",
                    headers=self._service._headers(token), timeout=2)
                async with asyncio.timeout(ACK_TIMEOUT):
                    while (message := await self._receive(socket)).get("type") != "ack":
                        if message.get("type") == "error":
                            raise _dictation_error(message.get("code"), False)
                return socket, message
        except aiohttp.WSServerHandshakeError as error:
            if error.status in (401, 403):
                failure = ServiceError("signed_out", SIGNED_OUT)
            else:
                failure = ServiceError("server", TROUBLE)
        except TimeoutError:
            failure = ServiceError("timeout", TIMEOUT)
        except aiohttp.ClientSSLError:
            failure = ServiceError("offline", "Couldn't make a secure connection to Kivi.")
        except (aiohttp.ClientError, _LinkLost):
            failure = ServiceError("offline", OFFLINE)
        except (ServiceError, asyncio.CancelledError) as error:
            failure = error
        if socket:
            await socket.close()
        raise failure

    @staticmethod
    async def _receive(socket):
        while True:
            message = await socket.receive()
            if message.type == aiohttp.WSMsgType.TEXT:
                return json.loads(message.data)
            if message.type != aiohttp.WSMsgType.BINARY:
                raise _LinkLost

    # Talking

    async def _converse(self, socket, ack):
        session_id = str(uuid.uuid4())
        helpers = []
        try:
            async with asyncio.timeout(None) as self._deadline:
                await socket.send_json({
                    "type": "context", "session_id": session_id, "incognito": self._zdr,
                    "transcription_mode": "codemix", "formatting_enabled": True,
                    "auto_persona_resolution": True, "supports_formatting_progress": True})
                helpers = [asyncio.create_task(helper(socket)) for helper in
                           (self._send_audio, self._keep_alive, self._refresh_token)]
                while (message := await self._receive(socket)).get("type") != "final":
                    self._on_message(message)
                return self._result(message, ack)
        except (_LinkLost, ConnectionError, TimeoutError) as error:
            timed_out = isinstance(error, TimeoutError)
        finally:
            for helper in helpers:
                helper.cancel()
        if self._end_sent is None:
            raise ServiceError("offline", "The connection to Kivi was lost while you were speaking.")
        answer = await self._recover(ack.get("session_id") or session_id)
        if answer:
            return self._result(answer, ack)
        if timed_out:
            raise ServiceError("timeout", TIMEOUT)
        raise ServiceError("offline", "The connection to Kivi was lost before the text arrived.")

    def _on_message(self, message):
        kind = message.get("type")
        if kind == "pong":
            self._pong.set()
            return
        if kind == "error":
            raise _dictation_error(message.get("code"), bool(self._segments))
        if kind == "ready":
            self._ready.set()
        elif kind == "interim" and message.get("is_final") is not False and message.get("text"):
            self._segments[message.get("segment_idx") or 0] = message["text"]
            self._on_interim(" ".join(self._segments[index] for index in sorted(self._segments)))
        if self._end_sent is not None:
            expected = (message.get("expected_format_ms") or 0) - (message.get("elapsed_ms") or 0)
            self._extend_deadline(FINAL_SILENCE + max(0, expected / 1000))

    def _extend_deadline(self, seconds):
        self._deadline.reschedule(min(self._loop.time() + seconds, self._end_sent + FINAL_CAP))

    def _result(self, message, ack):
        raw = message.get("raw_transcript") or ""
        text = message.get("formatted_text") or raw
        if not text.strip():
            raise ServiceError("no_speech", "Kivi didn't hear any words.")
        return Result(text=text, raw_text=raw, language=message.get("detected_language"),
                      zdr_active=_flag(ack, "zdr_active"))

    async def _send_audio(self, socket):
        try:
            async with asyncio.timeout(READY_TIMEOUT):
                await self._ready.wait()
        except TimeoutError:
            pass
        try:
            while True:
                finished = self._finished
                self._more.clear()
                while len(self._audio) >= FRAME_BYTES or (finished and self._audio):
                    frame = bytes(self._audio[:FRAME_BYTES])
                    del self._audio[:FRAME_BYTES]
                    await socket.send_bytes(frame)
                if finished:
                    break
                await self._more.wait()
            end = {"type": "end_of_speech"}
            if self._zdr:
                end["evidence_capture_enabled"] = False
            await socket.send_json(end)
        except ConnectionError:
            return      # the receiving side reports the lost connection
        self._end_sent = self._loop.time()
        self._extend_deadline(FINAL_SILENCE)

    async def _keep_alive(self, socket):
        try:
            while True:
                await asyncio.sleep(PING_INTERVAL)
                self._pong.clear()
                await socket.send_json({"type": "ping"})
                try:
                    async with asyncio.timeout(PONG_TIMEOUT):
                        await self._pong.wait()
                except TimeoutError:
                    if self._end_sent is None:
                        self._deadline.reschedule(self._loop.time())
                        return
        except ConnectionError:
            pass

    async def _refresh_token(self, socket):
        while True:
            await asyncio.sleep(TOKEN_REFRESH_INTERVAL)
            try:
                token = await self._service._auth.token()
                await socket.send_json({"type": "auth_refresh", "token": token})
            except (ServiceError, ConnectionError):
                pass    # the server decides when the old token no longer does

    async def _send_cancel(self, socket):
        try:
            async with asyncio.timeout(0.8):
                await socket.send_json({"type": "cancel", "reason": "user_discard"})
        except (ConnectionError, TimeoutError):
            pass

    async def _recover(self, session_id):
        """Ask for a text the server finished after the socket was gone."""
        give_up = self._loop.time() + RECOVERY_BUDGET
        while self._loop.time() < give_up:
            wait = 1
            try:
                async with asyncio.timeout_at(give_up):
                    _, answer = await self._service._api_answer("GET", f"v1/sessions/{quote(session_id)}/final")
            except TimeoutError:
                return None
            except ServiceError as error:
                if error.code not in ("offline", "timeout"):
                    return None
            else:
                state = answer.get("state")
                if state == "completed":
                    return answer
                if state not in ("in_progress", "not_ready"):
                    return None
                wait = min(max((answer.get("retry_after_ms") or 1000) / 1000, 0.25), 3)
            await asyncio.sleep(wait)
        return None
