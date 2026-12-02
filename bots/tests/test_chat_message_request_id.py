import json
from unittest.mock import patch

from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import Organization
from bots.models import ApiKey, Bot, BotChatMessageRequest, BotChatMessageRequestManager, BotChatMessageRequestStates, BotChatMessageToOptions, BotStates, ChatMessage, ChatMessageToOptions, Participant, Project


class ChatMessageRequestIdTest(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Org", centicredits=10000)
        self.project = Project.objects.create(name="Test Project", organization=self.organization)
        self.api_key, self.api_key_plain = ApiKey.create(project=self.project, name="Test API Key")
        self.bot = Bot.objects.create(project=self.project, name="Test Bot", meeting_url="https://zoom.us/j/123456789", state=BotStates.JOINED_RECORDING)
        self.bot_participant = Participant.objects.create(bot=self.bot, uuid="bot-uuid", full_name="Test Bot", is_the_bot=True)
        self.client = Client()

    def _sent_request(self, message, sent_ms_ago=1000):
        return BotChatMessageRequest.objects.create(
            bot=self.bot,
            message=message,
            to=BotChatMessageToOptions.EVERYONE,
            state=BotChatMessageRequestStates.SENT,
            sent_at_timestamp_ms=int(timezone.now().timestamp() * 1000) - sent_ms_ago,
            additional_data={"request_id": BotChatMessageRequest.new_request_id()},
        )

    def _bot_chat_message(self, text):
        return ChatMessage.objects.create(bot=self.bot, participant=self.bot_participant, to=ChatMessageToOptions.EVERYONE, text=text, timestamp=1000)

    def test_send_chat_message_returns_request_id(self):
        with patch("bots.bots_api_views.send_sync_command"):
            response = self.client.post(
                f"/api/v1/bots/{self.bot.object_id}/send_chat_message",
                data=json.dumps({"message": "Hello"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Token {self.api_key_plain}",
            )

        self.assertEqual(response.status_code, 200, response.content)
        request_id = response.json()["request_id"]
        self.assertTrue(request_id.startswith(BotChatMessageRequest.REQUEST_ID_PREFIX))
        self.assertEqual(BotChatMessageRequest.objects.get(bot=self.bot).request_id, request_id)

    def test_bot_message_is_linked_to_its_request(self):
        older = self._sent_request("Same text", sent_ms_ago=5000)
        newer = self._sent_request("Same text", sent_ms_ago=1000)
        self._sent_request("Other text")

        first = self._bot_chat_message("Same  text")
        BotChatMessageRequestManager.link_sent_chat_message(self.bot, first)
        second = self._bot_chat_message("Same text")
        BotChatMessageRequestManager.link_sent_chat_message(self.bot, second)

        for chat_message, chat_message_request in [(first, older), (second, newer)]:
            chat_message.refresh_from_db()
            chat_message_request.refresh_from_db()
            self.assertEqual(chat_message.additional_data["chat_message_request_id"], chat_message_request.request_id)
            self.assertEqual(chat_message_request.additional_data["chat_message_id"], chat_message.object_id)

    def test_bot_message_without_a_matching_recent_request_is_left_alone(self):
        self._sent_request("Old text", sent_ms_ago=BotChatMessageRequestManager.SENT_CHAT_MESSAGE_MATCH_WINDOW_MS + 1000)

        chat_message = self._bot_chat_message("Old text")
        BotChatMessageRequestManager.link_sent_chat_message(self.bot, chat_message)

        chat_message.refresh_from_db()
        self.assertNotIn("chat_message_request_id", chat_message.additional_data)
