from unittest.mock import MagicMock

from django.test import SimpleTestCase

from bots.serializers import BotChatMessageRequestSerializer
from bots.teams_bot_adapter.teams_bot_adapter import TeamsBotAdapter


class ChatMessageEmojiTest(SimpleTestCase):
    def test_serializer_accepts_emoji(self):
        serializer = BotChatMessageRequestSerializer(data={"message": "Did someone call an inspector? 🕵️🚀"})

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def _teams_adapter(self):
        # Skip __init__, which sets up the browser; send_chat_message only needs the driver
        adapter = TeamsBotAdapter.__new__(TeamsBotAdapter)
        adapter.driver = MagicMock()
        adapter.deliver_chat_message_via_keys = MagicMock()
        adapter.deliver_chat_message_via_xclip = MagicMock()
        return adapter

    def test_teams_pastes_text_with_emoji(self):
        adapter = self._teams_adapter()

        adapter.send_chat_message(text="Ship it 🚀 <now> & then", to_user_uuid=None)

        adapter.deliver_chat_message_via_keys.assert_not_called()
        adapter.deliver_chat_message_via_xclip.assert_called_once()
        self.assertEqual(adapter.deliver_chat_message_via_xclip.call_args.args[1], "Ship it 🚀 &lt;now&gt; &amp; then")

    def test_teams_types_text_without_emoji(self):
        adapter = self._teams_adapter()

        adapter.send_chat_message(text="Plain text ✓", to_user_uuid=None)

        adapter.deliver_chat_message_via_xclip.assert_not_called()
        adapter.deliver_chat_message_via_keys.assert_called_once()
