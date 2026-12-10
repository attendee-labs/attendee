import json
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from bots.webex_bot_adapter.webex_static_server import PROXY_PATH, PROXY_TARGET_HEADER, is_allowed_proxy_target, start_webex_static_server

CONTAINER_URL = "https://meeting-container-r.wbx2.com/meeting-container/api/v1/containers/abc"


class ProxyTargetTest(SimpleTestCase):
    def test_https_webex_hosts_are_allowed(self):
        for url in (CONTAINER_URL, "https://conv-a.wbx2.com/conversation/api/v1/conversations/x/activities", "https://acme.webex.com/x", "https://webex.com/x", "https://a.ciscospark.com/x"):
            with self.subTest(url=url):
                self.assertTrue(is_allowed_proxy_target(url))

    def test_other_targets_are_refused(self):
        for url in (None, "", "http://meeting-container-r.wbx2.com/x", "https://example.com/x", "https://evilwebex.com/x", "https://webex.com.evil.com/x", "https://169.254.169.254/latest/meta-data", "file:///etc/passwd"):
            with self.subTest(url=url):
                self.assertFalse(is_allowed_proxy_target(url))


@override_settings(LAUNCH_BOT_METHOD="kubernetes")
class ProxyServerTest(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base_url = f"http://127.0.0.1:{start_webex_static_server()}"

    def request(self, path, method="GET", headers=None, body=None):
        request = urllib.request.Request(f"{self.base_url}{path}", method=method, headers=headers or {}, data=body)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def webex_response(self, status_code=200, body=b'{"id": "abc"}', headers=None):
        response = MagicMock(status_code=status_code, content=body)
        response.headers = headers or {"Content-Type": "application/json", "Content-Encoding": "gzip", "TrackingID": "t-1"}
        return response

    def test_a_request_is_forwarded_to_webex_with_its_headers_and_body(self):
        with patch("bots.webex_bot_adapter.webex_static_server.requests.request", return_value=self.webex_response(201)) as forward:
            status, headers, body = self.request(PROXY_PATH, method="POST", headers={PROXY_TARGET_HEADER: f"{CONTAINER_URL}/activities", "Authorization": "Bearer guest-token", "Content-Type": "application/json", "Origin": "http://127.0.0.1"}, body=b'{"verb": "update"}')

        method, url = forward.call_args.args
        self.assertEqual((method, url), ("POST", f"{CONTAINER_URL}/activities"))
        sent_headers = {name.lower(): value for name, value in forward.call_args.kwargs["headers"].items()}
        self.assertEqual(sent_headers["authorization"], "Bearer guest-token")
        self.assertNotIn(PROXY_TARGET_HEADER.lower(), sent_headers)
        self.assertNotIn("origin", sent_headers)
        self.assertEqual(forward.call_args.kwargs["data"], b'{"verb": "update"}')
        self.assertFalse(forward.call_args.kwargs["allow_redirects"])

        # Webex's status and body come back; the body is already decoded, so its encoding header is dropped
        self.assertEqual((status, body), (201, b'{"id": "abc"}'))
        self.assertEqual(headers["TrackingID"], "t-1")
        self.assertNotIn("Content-Encoding", headers)

    def test_a_get_is_forwarded_without_a_body(self):
        with patch("bots.webex_bot_adapter.webex_static_server.requests.request", return_value=self.webex_response()) as forward:
            status, _, body = self.request(PROXY_PATH, headers={PROXY_TARGET_HEADER: CONTAINER_URL})

        self.assertEqual(forward.call_args.args, ("GET", CONTAINER_URL))
        self.assertIsNone(forward.call_args.kwargs["data"])
        self.assertEqual((status, json.loads(body)), (200, {"id": "abc"}))

    def test_a_target_outside_webex_is_refused_without_being_requested(self):
        for target in (None, "https://example.com/x", "http://meeting-container-r.wbx2.com/x"):
            with self.subTest(target=target), patch("bots.webex_bot_adapter.webex_static_server.requests.request") as forward:
                status, _, _ = self.request(PROXY_PATH, headers={PROXY_TARGET_HEADER: target} if target else {})

                self.assertEqual(status, 403)
                forward.assert_not_called()

    def test_the_page_is_still_served_and_other_paths_are_not(self):
        self.assertEqual(self.request("/webex_chromedriver_page.html")[0], 200)
        self.assertEqual(self.request("/webex_static_server.py")[0], 404)
        self.assertEqual(self.request("/webex_chromedriver_page.html", method="POST")[0], 404)
