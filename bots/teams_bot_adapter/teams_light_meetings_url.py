"""
Builds the Teams "light meetings" join URL for a meeting link.

Opening a Teams meeting link loads the full Teams web app (/v2/), which spends a few seconds starting up only to
redirect anonymous visitors to the much smaller light meetings app (/light-meetings/launch). Navigating to the
light meetings URL directly skips that. This builds the same URL that /v2/ redirects to.
"""

import base64
import json
import re
import uuid
from urllib.parse import quote, unquote, urlencode

# The only host whose redirect has been checked. teams.live.com adds parameters of its own, and the government
# clouds haven't been looked at, so those keep going through /v2/.
LIGHT_MEETINGS_HOST = "teams.microsoft.com"

# The two shapes of Teams meeting URL that bots get, after normalize_meeting_url
MEET_URL_RE = re.compile(rf"^https://{re.escape(LIGHT_MEETINGS_HOST)}/meet/([^/?#]+)\?p=([^&#]+)$")
MEETUP_JOIN_URL_RE = re.compile(rf"^https://{re.escape(LIGHT_MEETINGS_HOST)}/l/meetup-join/([^/?#]+)/([^/?#]+)\?context=([^#]+)$")


def _encode_coords(coords: dict) -> str:
    return base64.b64encode(json.dumps(coords, separators=(",", ":")).encode()).decode()


def _launch_url(query: dict) -> str:
    return f"https://{LIGHT_MEETINGS_HOST}/light-meetings/launch?{urlencode(query, quote_via=quote)}"


def teams_light_meetings_launch_url(meeting_url: str) -> str | None:
    """Returns the light meetings URL for a normalized Teams meeting URL, or None if it can't be built."""
    correlation_id = str(uuid.uuid4())
    launch_params = {
        "anon": "true",
        "launchAgent": "join_launcher_web",
        "lightExperience": "true",
        "correlationId": correlation_id,
        "agent": "web",
    }

    meet_match = MEET_URL_RE.match(meeting_url)
    if meet_match:
        meeting_code, passcode = unquote(meet_match.group(1)), unquote(meet_match.group(2))
        coords = {
            "meetingUrl": f"https://{LIGHT_MEETINGS_HOST}/meet/{meeting_code}?p={passcode}&anon=true&launchAgent=join_launcher_web&lightExperience=true&correlationId={correlation_id}&anon=true",
            "meetingCode": meeting_code,
            "passcode": passcode,
        }
        return _launch_url({"p": passcode, **launch_params, "coords": _encode_coords(coords), "deeplinkId": str(uuid.uuid4())})

    meetup_join_match = MEETUP_JOIN_URL_RE.match(meeting_url)
    if meetup_join_match:
        try:
            context = json.loads(unquote(meetup_join_match.group(3)))
        except ValueError:
            return None
        if not isinstance(context, dict) or not context.get("Tid") or not context.get("Oid"):
            return None
        coords = {
            "conversationId": unquote(meetup_join_match.group(1)),
            "tenantId": context["Tid"],
            "organizerId": context["Oid"],
            "messageId": unquote(meetup_join_match.group(2)),
        }
        context_param = json.dumps({"Tid": context["Tid"], "Oid": context["Oid"]}, separators=(",", ":"))
        return _launch_url({"context": context_param, **launch_params, "coords": _encode_coords(coords), "deeplinkId": str(uuid.uuid4())})

    return None
