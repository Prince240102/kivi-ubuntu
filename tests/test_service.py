import dataclasses
import logging
import re
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from kivi import auth, service
from kivi.service import PRODUCTION, Account, Privacy, Service, ServiceError, Usage
from tests.fake_server import EMAIL, FakeServer

FRAME = b"\1\2" * 1600


class DictSecrets(dict):
    def set(self, key, value):
        self[key] = value

    def delete(self, key):
        self.pop(key, None)


def until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.01)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Case(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.secrets = DictSecrets()
        self.service = self.make_service()

    def make_service(self, **changes):
        made = Service(self.secrets, endpoints=dataclasses.replace(self.server.endpoints(), **changes))
        self.addCleanup(made.close)
        return made

    def sign_in(self):
        return self.service.sign_in_password(EMAIL, "demo").result(5)

    def fails(self, future, code):
        with self.assertRaises(ServiceError) as caught:
            future.result(10)
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        self.assertTrue(caught.exception.message)
        return caught.exception

    def patch(self, module, **values):
        for name, value in values.items():
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class SignInTest(Case):
    def test_password(self):
        self.assertIsNone(self.service.account)
        account = self.sign_in()
        self.assertEqual(account, Account(email=EMAIL, name="Demo", user_id="user-1"))
        self.assertEqual(self.service.account, account)
        self.assertEqual(self.secrets["session"], "session-1")
        self.assertEqual(self.secrets["token"], self.server.tokens[-1])

    def test_wrong_password(self):
        error = self.fails(self.service.sign_in_password(EMAIL, "wrong"), "rejected")
        self.assertEqual(error.message, "The provided credentials are invalid.")
        self.assertEqual(self.secrets, {})

    def test_password_is_not_sent_to_another_host(self):
        self.server._flow_json = lambda **_: {"ui": {"action": "https://elsewhere.invalid/login"}}
        self.fails(self.service.sign_in_password(EMAIL, "demo"), "server")

    def test_email_code(self):
        self.fails(self.service.submit_code("123456"), "rejected")
        for status in (200, 400):
            with self.subTest(status=status):
                self.server.code_status = status
                self.service.request_code(EMAIL).result(5)
                self.fails(self.service.submit_code("000000"), "rejected")
                self.assertEqual(self.service.submit_code(" 123456 ").result(5).email, EMAIL)

    def browser(self, url):
        def visit():
            with urllib.request.urlopen(url, timeout=5) as page:
                self.pages.append((page.url, page.read()))
        self.pages = []
        self.visit = threading.Thread(target=visit)
        self.visit.start()

    def assert_closed(self, url):
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(url, timeout=1)

    def test_google(self):
        self.assertEqual(self.service.sign_in_google(self.browser).result(5).email, EMAIL)
        self.visit.join(5)
        self.assertRegex(self.pages[0][0], r"^http://127\.0\.0\.1:\d+/callback\?state=")
        self.assertIn(b"close this tab", self.pages[0][1])
        self.assert_closed(self.pages[0][0])

    def test_google_through_a_landing_page_on_a_fixed_port(self):
        port = free_port()
        landing = f"http://127.0.0.1:{port}/callback"   # stands for the page that forwards here
        google = self.make_service(google_port=port, google_return_to=landing)
        self.assertEqual(google.sign_in_google(self.browser).result(5).email, EMAIL)
        self.visit.join(5)
        self.assert_closed(landing)

    def test_google_port_in_use(self):
        with socket.create_server(("127.0.0.1", 0)) as busy:
            port = busy.getsockname()[1]
            error = self.fails(self.make_service(google_port=port).sign_in_google(self.fail), "rejected")
        self.assertIn(str(port), error.message)
        self.assertIn("email code", error.message)

    def test_google_ignores_other_callbacks(self):
        def browser(url):
            def visit():
                callback = re.sub(r"\?.*", "", self.server._return_to)
                for bad in ("?code=planted", "?state=wrong&code=planted"):
                    try:
                        urllib.request.urlopen(callback + bad, timeout=5)
                    except urllib.error.HTTPError as error:
                        refused.append(error.code)
                urllib.request.urlopen(url, timeout=5).close()
            threading.Thread(target=visit).start()
        refused = []
        self.service.sign_in_google(browser).result(5)
        self.assertEqual(refused, [404, 404])

    def test_google_failures(self):
        for result, words in (("error", "cancelled"), ("flow", "already has")):
            with self.subTest(result):
                self.server.google_result = result
                self.assertIn(words, self.fails(self.service.sign_in_google(self.browser), "rejected").message)

    def test_google_times_out_or_is_replaced(self):
        first = self.service.sign_in_google(lambda url: None)
        until(lambda: self.server.requests and self.server.requests[-1][3])
        self.service.sign_in_google(self.browser).result(5)
        self.fails(first, "rejected")
        self.patch(auth, GOOGLE_TIMEOUT=0.1)
        self.fails(self.service.sign_in_google(lambda url: None), "timeout")

    def test_sign_out(self):
        self.sign_in()
        self.service.sign_out().result(5)
        self.assertEqual(self.secrets, {})
        self.assertIsNone(self.service.account)
        self.assertEqual(self.server.revoked, {"session-1"})
        self.fails(self.service.usage(), "signed_out")

    def test_sign_out_offline(self):
        self.sign_in()
        offline = self.make_service(login=f"http://127.0.0.1:{free_port()}/")
        offline.sign_out().result(5)
        self.assertEqual(self.secrets, {})

    def test_restore(self):
        self.assertIsNone(self.service.restore().result(5))
        self.sign_in()
        minted = len(self.server.tokens)
        again = self.make_service()
        self.assertEqual(again.restore().result(5).email, EMAIL)
        self.assertEqual(again.usage().result(5).words, 1200)
        self.assertEqual(len(self.server.tokens), minted)

    def test_restore_offline_keeps_the_account(self):
        self.sign_in()
        nowhere = f"http://127.0.0.1:{free_port()}/"
        offline = self.make_service(login=nowhere, kivi=nowhere, org=nowhere)
        self.assertEqual(offline.restore().result(5).email, EMAIL)
        self.assertIn("session", self.secrets)

    def test_restore_of_an_ended_session(self):
        self.sign_in()
        self.server.session_valid = False
        self.assertIsNone(self.make_service().restore().result(5))
        self.assertEqual(self.secrets, {})

    def test_locked_keyring(self):
        self.secrets.set = mock.Mock(side_effect=OSError("locked"))
        self.assertIn("keyring", self.fails(self.service.sign_in_password(EMAIL, "demo"), "rejected").message)
        self.assertIsNone(self.service.account)


class AccountTest(Case):
    def setUp(self):
        super().setUp()
        self.sign_in()

    def test_usage(self):
        self.assertEqual(self.service.usage().result(5), Usage(words=1200, limit=5000, plan="free"))
        self.server.usage = {"billable_word_count": 7, "monthly_word_limit": None}
        self.assertEqual(self.service.usage().result(5), Usage(words=7, limit=None, plan="pro"))

    def test_weekly_usage(self):
        self.server.usage |= {"weekly_word_limit": 2000, "weekly_billable_word_count": 300}
        self.assertEqual(self.service.usage().result(5), Usage(words=300, limit=2000, plan="free", period="week", week_words=300))
        self.server.usage["weekly_word_limit"] = None
        self.assertEqual(self.service.usage().result(5), Usage(words=1200, limit=5000, plan="free", period="month", week_words=300))

    def test_privacy(self):
        self.assertEqual(self.service.privacy().result(5), Privacy(zdr=False, enforced_by_org=False, retention_off=False))
        self.assertEqual(self.service.set_zdr(True).result(5),
                         Privacy(zdr=True, enforced_by_org=False, retention_off=True))
        self.assertEqual(self.server.requests[-1][3], {"data_retention_enabled": False})
        self.assertEqual(self.service.set_zdr(False).result(5).zdr, False)
        self.assertEqual(self.server.requests[-1][3], {"data_retention_enabled": True})

    def test_privacy_is_unknown_when_the_server_does_not_say(self):
        self.server._privacy_json = lambda: {"data_retention_enabled": False}
        self.assertEqual(self.service.set_zdr(True).result(5), Privacy(None, False, retention_off=True))
        self.server._privacy_json = lambda: {"zdr_active": False}
        self.assertEqual(self.service.privacy().result(5), Privacy(False, False, retention_off=None))

    def test_expiring_token_is_replaced_before_use(self):
        self.server.token_lifetime = 100
        self.sign_in()
        self.server.token_lifetime = 900
        minted = len(self.server.tokens)
        for _ in range(2):
            self.service.usage().result(5)
        self.assertEqual(len(self.server.tokens), minted + 1)
        self.assertEqual(self.secrets["token"], self.server.tokens[-1])

    def test_refused_token_is_replaced_once(self):
        self.server.tokens.append("newer")      # makes the server refuse ours
        self.assertEqual(self.service.usage().result(5).words, 1200)
        self.server.accept_tokens = False
        self.fails(self.service.usage(), "signed_out")

    def test_ended_session(self):
        self.server.tokens.append("newer")
        self.server.session_valid = False
        self.fails(self.service.usage(), "signed_out")
        self.assertIsNone(self.service.account)
        self.assertEqual(self.secrets, {})

    def test_requests_name_this_client(self):
        self.service.usage().result(5)
        for _, path, headers, _ in self.server.requests:
            self.assertTrue(headers["User-Agent"].startswith("kivi-linux/"), path)
        self.assertEqual(self.server.requests[-1][2]["X-Client-Platform"], "linux")


class TakeTest(Case):
    def setUp(self):
        super().setUp()
        self.sign_in()
        self.interims = []

    def take(self, zdr=True, audio=FRAME * 3):
        take = self.service.start_take(zdr=zdr, on_interim=self.interims.append)
        if audio:
            take.push(audio)
        return take

    def sent(self, kind):
        return [m for take in self.server.takes for m in take["messages"] if m["type"] == kind]

    def test_full_take(self):
        self.server.retention = False
        self.server.open_delay = 0.3            # the audio is pushed before the socket is open
        audio = bytes(range(250)) * 40 + b"xy"
        take = self.take(audio=None)
        for start in range(0, len(audio), 333):
            take.push(audio[start:start + 333])
        self.assertEqual(self.server.takes, [])
        result = take.finish().result(5)
        self.assertEqual((result.text, result.raw_text), ("Hello from kivi.", "hello from kivi"))
        self.assertEqual((result.language, result.zdr_active), ("en-IN", True))
        self.assertEqual(self.interims, ["hello", "hello from", "hello from kivi"])
        record = self.server.takes[0]
        self.assertEqual(record["audio"], audio)
        self.assertEqual(record["frames"], [3200, 3200, 3200, 402])
        self.assertEqual([m["type"] for m in record["messages"]], ["context", "end_of_speech"])
        self.assertEqual(record["headers"]["X-Client-Platform"], "linux")
        self.assertIn("X-Client-Timezone", record["headers"])

    def test_zdr_on_the_wire(self):
        self.take(zdr=True).finish().result(5)
        self.take(zdr=False).finish().result(5)
        self.assertEqual([m["incognito"] for m in self.sent("context")], [True, False])
        self.assertEqual(self.sent("end_of_speech"),
                         [{"type": "end_of_speech", "evidence_capture_enabled": False}, {"type": "end_of_speech"}])
        self.assertEqual(set(self.sent("context")[0]), {
            "type", "session_id", "incognito", "transcription_mode", "formatting_enabled",
            "auto_persona_resolution", "supports_formatting_progress"})

    def test_result_reports_only_what_the_server_says(self):
        self.assertIs(self.take(zdr=True).finish().result(5).zdr_active, False)
        self.server.ack_privacy = False
        self.assertIsNone(self.take(zdr=True).finish().result(5).zdr_active)

    def test_server_without_ready(self):
        self.patch(service, READY_TIMEOUT=0.1)
        self.server.send_ready = False
        self.take().finish().result(5)

    def test_cancel(self):
        take = self.take()
        until(lambda: self.server.takes and self.server.takes[0]["audio"])
        take.cancel()
        until(lambda: self.server.takes[0]["closed"])
        self.assertEqual(self.sent("cancel"), [{"type": "cancel", "reason": "user_discard"}])
        self.assertEqual(self.sent("end_of_speech"), [])
        self.assertTrue(take.finish().cancelled())

    def test_cancel_before_the_socket_is_open(self):
        self.server.open_delay = 0.2
        self.take().cancel()
        self.take().finish().result(5)

    def test_refused_token_is_replaced(self):
        self.server.tokens.append("newer")
        self.take().finish().result(5)
        self.server.accept_tokens = False
        self.fails(self.take().finish(), "signed_out")

    def test_server_errors(self):
        for code, expected in {"USAGE_LIMIT_EXCEEDED": "quota", "EMPTY_TRANSCRIPT": "no_speech",
                               "SERVICE_BUSY": "server", "SOMETHING_NEW": "server"}.items():
            with self.subTest(code):
                self.server.error = code
                self.server.transcript = "" if expected == "no_speech" else "hello"
                self.fails(self.take().finish(), expected)

    def test_quota_error_instead_of_ack(self):
        self.server.error_at_open = "USAGE_LIMIT_EXCEEDED"
        take = self.take()
        time.sleep(0.2)     # the failure waits for finish()
        self.fails(take.finish(), "quota")

    def test_empty_final(self):
        self.server.transcript = ""
        self.fails(self.take().finish(), "no_speech")

    def test_offline(self):
        self.patch(service, OPEN_BUDGET=0.3, OPEN_RETRY_DELAY=0.1)
        offline = self.make_service(kivi=f"http://127.0.0.1:{free_port()}/")
        offline.restore().result(5)
        self.fails(offline.start_take(zdr=True, on_interim=print).finish(), "offline")
        self.fails(offline.usage(), "offline")

    def test_connection_lost_while_speaking(self):
        self.server.drop_while_speaking = True
        take = self.take()
        until(lambda: self.server.takes and self.server.takes[0]["closed"])
        self.fails(take.finish(), "offline")

    def test_recovery_after_the_socket_closed(self):
        self.server.drop_after_end = True
        self.server.recovery = [
            (409, {"state": "not_ready", "retry_after_ms": 10}),
            (200, {"state": "completed", "formatted_text": "Late text.", "raw_transcript": "late text"})]
        self.assertEqual(self.take().finish().result(5).text, "Late text.")
        self.assertIn("GET /v1/sessions/server-session/final", self.server.paths())
        self.fails(self.take().finish(), "offline")

    def test_no_final(self):
        self.patch(service, FINAL_SILENCE=0.2)
        self.server.silent_after_end = True
        self.fails(self.take().finish(), "timeout")

    def test_keepalive_and_token_refresh(self):
        self.patch(service, PING_INTERVAL=0.05, TOKEN_REFRESH_INTERVAL=0.1)
        take = self.take()
        until(lambda: len(self.sent("ping")) > 2 and self.sent("auth_refresh"))
        self.assertEqual(self.sent("auth_refresh")[0]["token"], self.server.tokens[-1])
        take.finish().result(5)

    def test_dead_connection(self):
        self.patch(service, PING_INTERVAL=0.05, PONG_TIMEOUT=0)
        take = self.take()
        until(take._future.done)
        self.fails(take.finish(), "offline")



class SafetyTest(Case):
    def test_only_secure_addresses(self):
        for change in ({"kivi": "http://kivi.sarvam.ai/"}, {"login": "http://localhost.example/"}):
            with self.assertRaises(ValueError):
                Service({}, endpoints=dataclasses.replace(PRODUCTION, **change))

    def test_tokens_stay_out_of_errors_and_logs(self):
        self.sign_in()
        self.server.accept_tokens = False
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger().debug("start")
            take = self.service.start_take(zdr=True, on_interim=print)
            errors = [self.fails(take.finish(), "signed_out"), self.fails(self.service.usage(), "signed_out"),
                      self.fails(self.service.sign_in_password(EMAIL, "hunter2"), "rejected")]
        seen = "\n".join(logs.output) + repr(self.service) + repr(take) + repr(vars(self.service))
        for error in errors:
            while error:
                seen += repr(error) + repr(vars(error))
                error = error.__cause__ or error.__context__
        for secret in (*self.server.tokens, "session-1", "hunter2"):
            self.assertNotIn(secret, seen)


if __name__ == "__main__":
    unittest.main()
