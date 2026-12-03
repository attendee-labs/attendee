from unittest.mock import MagicMock

from django.test import TestCase

from accounts.models import Organization
from bots.bot_controller.bot_controller import BotController
from bots.models import Bot, BotStates, Participant, ParticipantEventTypes, Project
from bots.web_bot_adapter.web_bot_adapter import WebBotAdapter


def make_adapter():
    adapter = WebBotAdapter.__new__(WebBotAdapter)
    adapter.participants_info = {}
    adapter.participant_uuids_that_were_ever_in_meeting = set()
    adapter.meeting_uuid = None
    adapter.add_participant_event_callback = MagicMock()
    return adapter


def make_user(device_user_id=None, active=True):
    return {"deviceId": "16778240", "fullName": "Alice", "isCurrentUser": False, "isHost": False, "active": active, "deviceUserId": device_user_id}


class WebBotAdapterDeviceUserIdTest(TestCase):
    def test_get_participant_returns_device_user_id_as_user_uuid(self):
        adapter = make_adapter()
        adapter.handle_participant_update(make_user("conf-user-id"))

        self.assertEqual(adapter.get_participant("16778240")["participant_user_uuid"], "conf-user-id")

    def test_get_participant_without_device_user_id(self):
        adapter = make_adapter()
        user = make_user()
        del user["deviceUserId"]
        adapter.handle_participant_update(user)

        self.assertIsNone(adapter.get_participant("16778240")["participant_user_uuid"])

    def test_device_user_id_arriving_after_join_sends_update_event(self):
        adapter = make_adapter()
        adapter.handle_participant_update(make_user())
        adapter.handle_participant_update(make_user("conf-user-id"))

        events = [call.args[0] for call in adapter.add_participant_event_callback.call_args_list]
        self.assertEqual([event["event_type"] for event in events], [ParticipantEventTypes.JOIN, ParticipantEventTypes.UPDATE])
        self.assertEqual(events[1]["event_data"], {"deviceUserId": {"before": None, "after": "conf-user-id"}})

    def test_device_user_id_known_at_join_sends_only_join_event(self):
        adapter = make_adapter()
        adapter.handle_participant_update(make_user("conf-user-id"))
        adapter.handle_participant_update(make_user("conf-user-id"))

        events = [call.args[0] for call in adapter.add_participant_event_callback.call_args_list]
        self.assertEqual([event["event_type"] for event in events], [ParticipantEventTypes.JOIN])


class BotControllerParticipantUserUuidTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org", centicredits=10000)
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(project=project, name="Test Bot", meeting_url="https://zoom.us/j/123456789", state=BotStates.JOINED_RECORDING)

        self.controller = BotController.__new__(BotController)
        self.controller.bot_in_db = self.bot
        self.controller.room_sync_client = None
        self.controller.adapter = MagicMock()

    def _participant_info(self, user_uuid):
        return {
            "participant_uuid": "16778240",
            "participant_full_name": "Alice",
            "participant_user_uuid": user_uuid,
            "participant_is_the_bot": False,
            "participant_is_host": False,
        }

    def test_update_event_fills_in_missing_user_uuid(self):
        Participant.objects.create(bot=self.bot, uuid="16778240", full_name="Alice", user_uuid=None)
        self.controller.adapter.get_participant.return_value = self._participant_info("conf-user-id")

        self.controller.add_participant_event({"participant_uuid": "16778240", "event_type": ParticipantEventTypes.UPDATE, "event_data": {"deviceUserId": {"before": None, "after": "conf-user-id"}}, "timestamp_ms": 0})

        self.assertEqual(Participant.objects.get(bot=self.bot, uuid="16778240").user_uuid, "conf-user-id")

    def test_existing_user_uuid_is_not_overwritten(self):
        Participant.objects.create(bot=self.bot, uuid="16778240", full_name="Alice", user_uuid="original")
        self.controller.adapter.get_participant.return_value = self._participant_info("conf-user-id")

        self.controller.add_participant_event({"participant_uuid": "16778240", "event_type": ParticipantEventTypes.UPDATE, "event_data": {}, "timestamp_ms": 0})

        self.assertEqual(Participant.objects.get(bot=self.bot, uuid="16778240").user_uuid, "original")
