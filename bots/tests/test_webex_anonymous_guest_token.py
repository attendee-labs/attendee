import base64
import json
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from bots.webex_bot_adapter.webex_anonymous_guest_token import (
    GUEST_JOIN_SCOPE,
    create_anonymous_guest_token,
)
from bots.webex_bot_adapter.webex_guest_token import WebexAuthError

MEETING_URL = "https://acme.my.webex.com/meet/noah"
WEB_CLIENT_CLIENT_ID = "C-test-web-client-id"
WEB_CLIENT_CLIENT_SECRET = "test-web-client-secret"  # noqa: S105  # dummy value for tests


def _jwt(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def _response(ok=True, status_code=200, json_data=None, text=""):
    response = MagicMock()
    response.ok = ok
    response.status_code = status_code
    response.json.return_value = json_data if json_data is not None else {}
    response.text = text
    return response


@override_settings(WEBEX_WEB_CLIENT_GUEST_CLIENT_ID=WEB_CLIENT_CLIENT_ID, WEBEX_WEB_CLIENT_GUEST_CLIENT_SECRET=WEB_CLIENT_CLIENT_SECRET)
class CreateAnonymousGuestTokenTest(TestCase):
    def setUp(self):
        self.pre_join_response = _response(json_data={"meetingInfo": {"orgId": "org-123", "u2cUrl": "https://u2c.example/u2c/api/v1"}, "guestJWT": _jwt({"org_id": "org-123"})})
        self.catalog_response = _response(json_data={"serviceLinks": {"idbroker-guest": "https://idbroker-guest-r.example/"}})
        self.token_response = _response(json_data={"access_token": _jwt({"user_type": "guest"}), "guest_uuid": "guest-abc"})

    def test_mints_a_guest_token_through_the_full_flow(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", side_effect=[self.pre_join_response, self.token_response]) as mock_post, patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=self.catalog_response) as mock_get:
            token = create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")

        self.assertEqual(token, self.token_response.json()["access_token"])

        # preJoin hits the meeting's own site unauthenticated, with the meeting url and guest name.
        pre_join_url, pre_join_kwargs = mock_post.call_args_list[0]
        self.assertEqual(pre_join_url[0], "https://acme.my.webex.com/wbxappapi/v1/preJoin")
        self.assertEqual(pre_join_kwargs["json"]["meetingUrl"], MEETING_URL)
        self.assertEqual(pre_join_kwargs["json"]["guestName"], "Attendee Guest")
        self.assertNotIn("Authorization", pre_join_kwargs.get("headers", {}))

        # The guest broker host is discovered from the meeting org's u2c catalog.
        catalog_url, catalog_kwargs = mock_get.call_args
        self.assertEqual(catalog_url[0], "https://u2c.example/u2c/api/v1/limited/catalog")
        self.assertEqual(catalog_kwargs["params"], {"format": "hostmap", "orgId": "org-123"})

        # The grant presents the web client's confidential client and the guest jwt.
        grant_url, grant_kwargs = mock_post.call_args_list[1]
        self.assertEqual(grant_url[0], "https://idbroker-guest-r.example/idb/oauth2/v1/access_token")
        self.assertEqual(grant_kwargs["auth"], (WEB_CLIENT_CLIENT_ID, WEB_CLIENT_CLIENT_SECRET))
        self.assertEqual(grant_kwargs["data"]["grant_type"], "urn:cisco:oauth:grant-type:guest-token")
        self.assertEqual(grant_kwargs["data"]["scope"], GUEST_JOIN_SCOPE)
        self.assertEqual(grant_kwargs["data"]["orgid"], "org-123")
        self.assertEqual(grant_kwargs["data"]["webexapp_jwt"], self.pre_join_response.json()["guestJWT"])

    def test_no_email_is_sent_to_pre_join_but_a_placeholder_is_sent_to_the_grant(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", side_effect=[self.pre_join_response, self.token_response]) as mock_post, patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=self.catalog_response):
            create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")

        self.assertNotIn("guestEmail", mock_post.call_args_list[0][1]["json"])
        self.assertTrue(mock_post.call_args_list[1][1]["data"]["email"].endswith("@guest.webex.localhost"))

    def test_a_given_email_is_sent_to_both_pre_join_and_the_grant(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", side_effect=[self.pre_join_response, self.token_response]) as mock_post, patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=self.catalog_response):
            create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest", guest_email="person@example.com")

        self.assertEqual(mock_post.call_args_list[0][1]["json"]["guestEmail"], "person@example.com")
        self.assertEqual(mock_post.call_args_list[1][1]["data"]["email"], "person@example.com")

    def test_a_meeting_password_is_sent_to_pre_join(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", side_effect=[self.pre_join_response, self.token_response]) as mock_post, patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=self.catalog_response):
            create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest", meeting_password="s3cret")

        self.assertEqual(mock_post.call_args_list[0][1]["json"]["password"], "s3cret")

    def test_a_meeting_that_forces_sign_in_returns_no_guest_jwt_and_raises(self):
        pre_join_without_jwt = _response(json_data={"meetingInfo": {"orgId": "org-123"}})
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", return_value=pre_join_without_jwt):
            with self.assertRaises(WebexAuthError):
                create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")

    def test_a_failed_pre_join_raises(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", return_value=_response(ok=False, status_code=423, text="captcha required")):
            with self.assertRaises(WebexAuthError):
                create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")

    def test_a_catalog_without_idbroker_guest_raises(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", return_value=self.pre_join_response), patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=_response(json_data={"serviceLinks": {}})):
            with self.assertRaises(WebexAuthError):
                create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")

    def test_an_unreadable_meeting_url_raises(self):
        with self.assertRaises(WebexAuthError):
            create_anonymous_guest_token(meeting_url="not-a-url", display_name="Attendee Guest")

    @override_settings(WEBEX_WEB_CLIENT_GUEST_CLIENT_ID=None, WEBEX_WEB_CLIENT_GUEST_CLIENT_SECRET=None)
    def test_unconfigured_web_client_credentials_raise(self):
        with patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.post", return_value=self.pre_join_response), patch("bots.webex_bot_adapter.webex_anonymous_guest_token.requests.get", return_value=self.catalog_response):
            with self.assertRaises(WebexAuthError):
                create_anonymous_guest_token(meeting_url=MEETING_URL, display_name="Attendee Guest")
