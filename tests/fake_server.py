"""A stand-in for the sign-in, token and dictation servers, on 127.0.0.1.

    /usr/bin/python3 -m tests.fake_server

Password "demo" and email code "123456" work with any address. Attributes of FakeServer change its behaviour.
"""
import asyncio
import base64
import json
import threading
import time

from aiohttp import WSMsgType, web

from kivi.service import Endpoints

EMAIL = "demo@example.com"
ZDR = {"privacy_mode": True, "data_retention_enabled": False, "zdr_active": True, "enforced_by_org": False}


class FakeServer:
    def __init__(self, port=0):
        self.transcript = "hello from kivi"
        self.usage = {"billable_word_count": 1200, "monthly_word_limit": 5000, "plan": "free"}
        self.retention = True
        self.ack_privacy = True         # include the privacy fields in `ack`
        self.error = None               # code sent instead of `final`
        self.error_at_open = None       # code sent instead of `ack`
        self.open_delay = 0
        self.send_ready = True
        self.drop_after_end = False     # close the socket instead of sending `final`
        self.drop_while_speaking = False
        self.silent_after_end = False
        self.recovery = []              # answers of v1/sessions/<id>/final, as (status, JSON)
        self.token_lifetime = 900
        self.accept_tokens = True       # False: every Kivi token gets 401
        self.session_valid = True
        self.google_result = "code"     # code | flow | error
        self.code_status = 400          # what Kratos answers when it has sent a code

        self.takes = []                 # {"headers", "messages", "audio", "closed"}
        self.requests = []              # (method, path, headers, JSON)
        self.tokens = []
        self.revoked = set()
        self.sessions = 0
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._start(port), self._loop).result()

    async def _start(self, port):
        app = web.Application(middlewares=[self._record])
        app.add_routes([
            web.get("/identity/self-service/login/api", self._flow),
            web.post("/identity/self-service/login", self._login),
            web.delete("/identity/self-service/logout/api", self._logout),
            web.get("/identity/sessions/whoami", self._whoami),
            web.get("/identity/sessions/token-exchange", self._exchange),
            web.get("/google", self._google),
            web.post("/api/v2/auth/jwt", self._mint),
            web.get("/v1/usage", self._usage),
            web.get("/v1/billing/entitlement", self._entitlement),
            web.get("/v1/privacy-settings", self._privacy),
            web.put("/v1/privacy-settings", self._privacy),
            web.get("/v1/sessions/{id}/final", self._session_final),
            web.get("/v1/dictate/stream", self._dictate),
        ])
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", port).start()
        self.url = "http://127.0.0.1:%d/" % self._runner.addresses[0][1]

    def endpoints(self):
        return Endpoints(kivi=self.url, login=self.url + "identity/", org=self.url)

    def close(self):
        asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop).result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()

    def paths(self):
        return [f"{method} {path}" for method, path, _, _ in self.requests]

    @web.middleware
    async def _record(self, request, handler):
        body = await request.json() if request.can_read_body else None
        self.requests.append((request.method, request.path, dict(request.headers), body))
        return await handler(request)

    # Sign-in

    def _flow_json(self, **more):
        return {"id": "flow-1", "ui": {"action": self.url + "identity/self-service/login?flow=flow-1", "nodes": []},
                "state": "choose_method", **more}

    async def _flow(self, request):
        self._return_to = request.query.get("return_to")
        more = {"session_token_exchange_code": "init-1"} if self._return_to else {}
        return web.json_response(self._flow_json(**more))

    def _session(self):
        self.sessions += 1
        return web.json_response({"session_token": f"session-{self.sessions}", "session": self._who()})

    @staticmethod
    def _who():
        return {"identity": {"id": "user-1", "traits": {"email": EMAIL, "name": "Demo"}}}

    def _refuse(self, text):
        flow = self._flow_json()
        flow["ui"]["messages"] = [{"id": 4000006, "type": "error", "text": text}]
        return web.json_response(flow, status=400)

    async def _login(self, request):
        body = await request.json()
        if body["method"] == "oidc":
            return web.json_response({"redirect_browser_to": self.url + "google?flow=flow-1"}, status=422)
        if body["method"] == "password":
            if body["password"] == "demo":
                return self._session()
            return self._refuse("The provided credentials are invalid.")
        if "code" not in body:
            flow = self._flow_json(state="sent_email")
            flow["ui"]["messages"] = [{"id": 1010014, "type": "info", "text": "A code has been sent."}]
            return web.json_response(flow, status=self.code_status)
        if body["code"] == "123456":
            return self._session()
        return self._refuse("The login code is invalid or has already been used.")

    async def _google(self, request):
        query = {"code": "code=return-1", "flow": "flow=flow-2", "error": "error=access_denied"}[self.google_result]
        raise web.HTTPFound(self._return_to + ("&" if "?" in self._return_to else "?") + query)

    async def _exchange(self, request):
        if (request.query["init_code"], request.query["return_to_code"]) != ("init-1", "return-1"):
            return web.json_response({"error": {"reason": "no session"}}, status=404)
        return self._session()

    async def _whoami(self, request):
        if not self.session_valid or request.headers["X-Session-Token"] in self.revoked:
            return web.json_response({"error": {"code": 401}}, status=401)
        return web.json_response(self._who())

    async def _logout(self, request):
        self.revoked.add((await request.json())["session_token"])
        return web.Response(status=204)

    async def _mint(self, request):
        if not self.session_valid:
            return web.json_response({"error": "UNAUTHORIZED"}, status=401)
        claims = json.dumps({"exp": time.time() + self.token_lifetime, "n": len(self.tokens)}).encode()
        self.tokens.append("e30." + base64.urlsafe_b64encode(claims).decode().rstrip("=") + ".sig")
        return web.json_response({"token": self.tokens[-1]})

    # Kivi

    def _authorized(self, request):
        """Only the newest token counts, so tests can expire the others by minting one."""
        return self.accept_tokens and self.tokens and \
            request.headers.get("Authorization") == f"Bearer {self.tokens[-1]}"

    async def _usage(self, request):
        return web.json_response(self.usage, status=200 if self._authorized(request) else 401)

    async def _entitlement(self, request):
        return web.json_response({"plan": "pro"})

    def _privacy_json(self):
        return ZDR | {"data_retention_enabled": self.retention, "zdr_active": not self.retention}

    async def _privacy(self, request):
        if not self._authorized(request):
            return web.json_response({}, status=401)
        if request.method == "PUT":
            self.retention = (await request.json())["data_retention_enabled"]
        return web.json_response(self._privacy_json())

    async def _session_final(self, request):
        status, answer = self.recovery.pop(0) if self.recovery else (404, {"state": "unknown_or_expired"})
        return web.json_response(answer, status=status)

    async def _dictate(self, request):
        if not self._authorized(request):
            raise web.HTTPUnauthorized
        await asyncio.sleep(self.open_delay)
        if request.transport is None:       # the client gave up
            raise web.HTTPGone
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        take = {"headers": dict(request.headers), "messages": [], "audio": b"", "frames": [], "closed": False}
        self.takes.append(take)
        try:
            await self._talk(socket, take)
        except ConnectionError:
            pass
        take["closed"] = True
        return socket

    async def _talk(self, socket, take):
        if self.error_at_open:
            await socket.send_json({"type": "error", "code": self.error_at_open})
            return
        await socket.send_json({"type": "ack", "session_id": "server-session"}
                               | (self._privacy_json() if self.ack_privacy else {}))
        words, shown = self.transcript.split(), 0
        async for message in socket:
            if message.type == WSMsgType.BINARY:
                take["audio"] += message.data
                take["frames"].append(len(message.data))
                if self.drop_while_speaking:
                    return
                if shown < len(words):      # one word per frame
                    await socket.send_json({"type": "interim", "segment_idx": shown, "text": words[shown]})
                    shown += 1
                continue
            message = json.loads(message.data)
            take["messages"].append(message)
            if message["type"] == "context" and self.send_ready:
                await socket.send_json({"type": "ready"})
            elif message["type"] == "ping":
                await socket.send_json({"type": "pong"})
            elif message["type"] == "auth_refresh":
                await socket.send_json({"type": "auth_refresh_ack", "ok": True})
            elif message["type"] == "cancel":
                return
            elif message["type"] == "end_of_speech":
                if self.drop_after_end:
                    return
                if self.silent_after_end:
                    continue
                if self.error:
                    await socket.send_json({"type": "error", "code": self.error})
                    return
                await socket.send_json({"type": "eos_ack", "raw_words": len(words), "expected_format_ms": 300})
                await asyncio.sleep(0.3)
                await socket.send_json({
                    "type": "final", "raw_transcript": self.transcript, "detected_language": "en-IN",
                    "formatted_text": self.transcript and self.transcript.capitalize() + "."})


if __name__ == "__main__":
    server = FakeServer(8788)
    print(server.endpoints(), flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.close()
