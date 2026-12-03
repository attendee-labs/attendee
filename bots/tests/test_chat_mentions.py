from unittest.mock import MagicMock

from django.test import SimpleTestCase, TestCase

from accounts.models import Organization
from bots.bot_controller.bot_controller import BotController
from bots.chat_mention_utils import replace_chat_mentions_with_names
from bots.models import Bot, BotChatMessageRequest, BotChatMessageToOptions, BotStates, Participant, Project


class ReplaceChatMentionsWithNamesTest(SimpleTestCase):
    def test_replaces_known_participants_and_leaves_unknown_ones(self):
        names = {"100": "Alice", "200": "Bob Smith"}
        text = replace_chat_mentions_with_names("Hi @{100} and @{200}, not @{300} or @{} or @100", names.get)
        self.assertEqual(text, "Hi @Alice and @Bob Smith, not @{300} or @{} or @100")

    def test_text_without_mentions_is_unchanged(self):
        for text in ['{"a": 1} @{', '{"a": "@{"} and @{a b}']:
            with self.subTest(text=text):
                self.assertEqual(replace_chat_mentions_with_names(text, lambda uuid: "Nobody"), text)


class BotControllerChatMentionsTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org", centicredits=10000)
        project = Project.objects.create(name="Test Project", organization=organization)
        self.bot = Bot.objects.create(project=project, name="Test Bot", meeting_url="https://meet.google.com/abc-defg-hij", state=BotStates.JOINED_RECORDING)
        BotChatMessageRequest.objects.create(bot=self.bot, message="Hi @{100}, @{200} and @{300}", to=BotChatMessageToOptions.EVERYONE)
        # A participant who has left: no longer known to the adapter, but saved
        Participant.objects.create(bot=self.bot, uuid="200", full_name="Left Person")

    def _send_with_adapter(self, supports_native_chat_mentions):
        controller = BotController(self.bot.id)
        controller.adapter = MagicMock()
        controller.adapter.SUPPORTS_NATIVE_CHAT_MENTIONS = supports_native_chat_mentions
        controller.adapter.is_ready_to_send_chat_messages.return_value = True
        controller.adapter.get_participant.side_effect = lambda uuid: {"participant_full_name": "Alice"} if uuid == "100" else None

        controller.take_action_based_on_chat_message_requests_in_db()

        return controller.adapter.send_chat_message.call_args.kwargs["text"]

    def test_mentions_are_sent_as_names_on_platforms_without_native_mentions(self):
        self.assertEqual(self._send_with_adapter(False), "Hi @Alice, @Left Person and @{300}")

    def test_mentions_are_passed_through_to_adapters_with_native_mentions(self):
        self.assertEqual(self._send_with_adapter(True), "Hi @{100}, @{200} and @{300}")
