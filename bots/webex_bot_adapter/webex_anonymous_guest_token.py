"""Anonymous (non-signed-in) Webex guest join.

Replicates the Webex web client's anonymous meeting-join flow so the bot can join as an unverified guest
without a Webex Service App or any org configuration:

  1. preJoin           - an unauthenticated POST to the meeting's own site. The site applies the meeting's
                         policy here (password, captcha, whether sign-in is forced) and, if the meeting
                         allows guests, returns a short-lived guestJWT plus the meeting's org id.
  2. guest-token grant - exchanges the guestJWT at the org's idbroker-guest service for an access token
                         whose user_type is "guest". The Webex Browser SDK accepts this token directly as
                         its credentials, exactly as it accepts a Service App guest token.

The grant is only issued to the Webex web client's own confidential OAuth client, so the bot presents the
same client_id/client_secret the web client does. Those values are shipped to every browser that loads the
Webex web client and are extracted from its JS bundle; they are not a Webex integrator secret. This flow is
a web-client feature rather than a documented SDK/integration one.
"""

import uuid
from urllib.parse import urlparse

import requests
from django.conf import settings

from bots.webex_bot_adapter.webex_guest_token import WebexAuthError

REQUEST_TIMEOUT_SECONDS = 30

GUEST_JOIN_SCOPE = "webex-guest:meet_join"

# Placeholder guest email the web client uses when the joiner gives none. The grant needs an email but the
# meeting never sees it, so a throwaway address keeps the join anonymous.
PLACEHOLDER_GUEST_EMAIL_DOMAIN = "guest.webex.localhost"

# u2c service catalog, used to find the meeting org's guest identity broker. Only used if the meeting info
# does not already name a u2c url of its own.
DEFAULT_U2C_URL = "https://u2c.wbx2.com/u2c/api/v1"


def _site_from_meeting_url(meeting_url: str) -> str:
    host = urlparse(meeting_url).hostname
    if not host:
        raise WebexAuthError(f"Could not read the Webex site from meeting url {meeting_url}")
    return host


def _pre_join(meeting_url: str, display_name: str, meeting_password: str | None, guest_email: str | None) -> tuple[dict, str]:
    """Call the meeting site's unauthenticated preJoin and return (meeting_info, guest_jwt)."""
    site = _site_from_meeting_url(meeting_url)
    body = {
        "supportHostKey": True,
        "supportCountryList": True,
        "meetingUrl": meeting_url,
        "guestName": display_name,
        "supportCheckRequireLogin": True,
        "supportGuestCheckCaptcha": True,
        "containCCPSetting": False,
        "locale": "en_US",
    }
    # Only a real email is sent to preJoin; the throwaway placeholder is for the grant, where the meeting
    # never sees it. Sending a placeholder here can trip a meeting that validates attendee emails.
    if guest_email:
        body["guestEmail"] = guest_email
    if meeting_password:
        body["password"] = meeting_password

    response = requests.post(
        f"https://{site}/wbxappapi/v1/preJoin",
        json=body,
        headers={"correlationId": str(uuid.uuid4())},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise WebexAuthError(f"Webex preJoin failed with {response.status_code}: {response.text}")

    data = response.json()
    meeting_info = data.get("meetingInfo") or {}
    guest_jwt = data.get("guestJWT")
    if not guest_jwt:
        # No guestJWT means the meeting refuses anonymous guests, e.g. it forces sign-in.
        raise WebexAuthError("Webex did not issue a guest token for this meeting; it may require sign-in")
    return meeting_info, guest_jwt


def _discover_idbroker_guest_host(u2c_url: str, org_id: str) -> str:
    """Look up the org's guest identity broker host from the u2c service catalog."""
    response = requests.get(
        f"{u2c_url.rstrip('/')}/limited/catalog",
        params={"format": "hostmap", "orgId": org_id},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise WebexAuthError(f"Webex u2c catalog lookup failed with {response.status_code}: {response.text}")

    host = (response.json().get("serviceLinks") or {}).get("idbroker-guest")
    if not host:
        raise WebexAuthError("Webex u2c catalog did not list an idbroker-guest service")
    return host.rstrip("/")


def _web_client_credentials() -> tuple[str, str]:
    client_id = settings.WEBEX_WEB_CLIENT_GUEST_CLIENT_ID
    client_secret = settings.WEBEX_WEB_CLIENT_GUEST_CLIENT_SECRET
    if not client_id or not client_secret:
        raise WebexAuthError("Anonymous Webex guest join is not configured (WEBEX_WEB_CLIENT_GUEST_CLIENT_ID/SECRET are unset)")
    return client_id, client_secret


def _exchange_guest_jwt(idbroker_guest_host: str, org_id: str, guest_jwt: str, guest_email: str) -> str:
    client_id, client_secret = _web_client_credentials()
    response = requests.post(
        f"{idbroker_guest_host}/idb/oauth2/v1/access_token",
        data={
            "grant_type": "urn:cisco:oauth:grant-type:guest-token",
            "webexapp_jwt": guest_jwt,
            "email": guest_email,
            "orgid": org_id,
            "scope": GUEST_JOIN_SCOPE,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        auth=(client_id, client_secret),
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise WebexAuthError(f"Webex guest-token grant failed with {response.status_code}: {response.text}")

    access_token = response.json().get("access_token")
    if not access_token:
        raise WebexAuthError("Webex guest-token grant returned no access token")
    return access_token


def create_anonymous_guest_token(meeting_url: str, display_name: str, meeting_password: str | None = None, guest_email: str | None = None) -> str:
    """Mint a guest access token for a meeting with no Webex account or Service App.

    When guest_email is None a throwaway placeholder is used for the grant, the same way the web client does
    for an unnamed guest. The returned token is valid for roughly 24 hours.
    """
    meeting_info, guest_jwt = _pre_join(meeting_url, display_name, meeting_password, guest_email)

    org_id = meeting_info.get("orgId")
    if not org_id:
        raise WebexAuthError("Webex preJoin did not return the meeting's org id")

    u2c_url = meeting_info.get("u2cUrl") or DEFAULT_U2C_URL
    idbroker_guest_host = _discover_idbroker_guest_host(u2c_url, org_id)

    grant_email = guest_email or f"{uuid.uuid4()}@{PLACEHOLDER_GUEST_EMAIL_DOMAIN}"
    return _exchange_guest_jwt(idbroker_guest_host, org_id, guest_jwt, grant_email)
