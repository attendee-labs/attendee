from unittest.mock import MagicMock

from django.test import TestCase

from bots.web_bot_adapter.web_bot_adapter import WebBotAdapter


def make_adapter():
    adapter = WebBotAdapter.__new__(WebBotAdapter)
    adapter.participants_info = {}
    adapter.participant_uuids_that_were_ever_in_meeting = set()
    adapter.meeting_uuid = None
    adapter.add_participant_event_callback = MagicMock()
    return adapter


def make_user(**extra):
    return {"deviceId": "16778240", "fullName": "Alice", "isCurrentUser": False, "isHost": False, "active": True, **extra}


class WebBotAdapterDeviceUserIdTest(TestCase):
    def test_get_participant_returns_device_user_id_as_user_uuid(self):
        adapter = make_adapter()
        adapter.handle_participant_update(make_user(deviceUserId="conf-user-id"))

        self.assertEqual(adapter.get_participant("16778240")["participant_user_uuid"], "conf-user-id")

    def test_get_participant_without_device_user_id(self):
        adapter = make_adapter()
        adapter.handle_participant_update(make_user())

        self.assertIsNone(adapter.get_participant("16778240")["participant_user_uuid"])
