import os
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from bots.bot_launchers.bot_selectors import BOT_TRAITS, DEFAULT_BOT_CLASS, bot_class, bot_selectors
from bots.models import Bot, MeetingTypes, Organization, Project, RecordingFormats, RecordingTypes


class BotSelectorsTest(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Test Org")
        self.project = Project.objects.create(name="Test Project", organization=organization)

    def _bot(self, meeting_url="https://meet.google.com/abc-defg-hij", **settings):
        return Bot.objects.create(project=self.project, meeting_url=meeting_url, settings=settings)

    def _selectors(self, **selectors):
        env = {"BOT_SELECTOR_NAMES": ",".join(selectors)}
        env.update({f"BOT_SELECTOR_{name.upper()}": specification for name, specification in selectors.items()})
        return patch.dict(os.environ, env)

    def test_without_declared_selectors_bots_are_default_or_webpage_streamer(self):
        self.assertEqual([selector.name for selector in bot_selectors()], ["webpage_streamer"])
        self.assertEqual(bot_class(self._bot()), DEFAULT_BOT_CLASS)
        self.assertEqual(bot_class(self._bot(voice_agent_settings={"url": "https://example.com/agent", "reserve_resources": True})), "webpage_streamer")

    def test_first_matching_selector_wins(self):
        with self._selectors(meet_audio='{"meeting_platform": "google_meet", "recording_format": ["mp3", "none"]}', audio_only='{"recording_type": "audio_only"}'):
            self.assertEqual(bot_class(self._bot(recording_settings={"format": "mp3"})), "meet_audio")
            self.assertEqual(bot_class(self._bot("https://zoom.us/j/123456789", recording_settings={"format": "mp3"})), "audio_only")
            self.assertEqual(bot_class(self._bot("https://zoom.us/j/123456789", recording_settings={"format": "none"})), DEFAULT_BOT_CLASS)
            # Without recording settings, a bot records mp4
            self.assertEqual(bot_class(self._bot()), DEFAULT_BOT_CLASS)

    def test_declared_selectors_come_before_the_built_in_one(self):
        with self._selectors(zoom_voice_agent='{"has_webpage_streamer": true, "meeting_platform": "zoom"}'):
            voice_agent_settings = {"url": "https://example.com/agent", "reserve_resources": True}
            self.assertEqual(bot_class(self._bot("https://zoom.us/j/123456789", voice_agent_settings=voice_agent_settings)), "zoom_voice_agent")
            self.assertEqual(bot_class(self._bot(voice_agent_settings=voice_agent_settings)), "webpage_streamer")
            self.assertEqual(bot_class(self._bot(voice_agent_settings={"url": "https://example.com/agent"})), DEFAULT_BOT_CLASS)

    def test_invalid_selectors_are_errors(self):
        cases = {
            "missing": {"BOT_SELECTOR_NAMES": "audio_only"},
            "not json": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": "{recording_type: audio_only}"},
            "not an object": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": '["audio_only"]'},
            "empty": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": "{}"},
            "unknown trait": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": '{"recording_settings.format": "mp3"}'},
            "invalid value": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": '{"recording_format": "wav"}'},
            "wrong type": {"BOT_SELECTOR_NAMES": "voice_agent", "BOT_SELECTOR_VOICE_AGENT": '{"has_webpage_streamer": 1}'},
            "no values": {"BOT_SELECTOR_NAMES": "audio_only", "BOT_SELECTOR_AUDIO_ONLY": '{"recording_format": []}'},
            "invalid name": {"BOT_SELECTOR_NAMES": "Audio-Only", "BOT_SELECTOR_AUDIO-ONLY": '{"recording_format": "mp3"}'},
            "reserved name": {"BOT_SELECTOR_NAMES": "default", "BOT_SELECTOR_DEFAULT": '{"recording_format": "mp3"}'},
            "built-in name": {"BOT_SELECTOR_NAMES": "webpage_streamer", "BOT_SELECTOR_WEBPAGE_STREAMER": '{"recording_format": "mp3"}'},
            "duplicate name": {"BOT_SELECTOR_NAMES": "audio_only,audio_only", "BOT_SELECTOR_AUDIO_ONLY": '{"recording_format": "mp3"}'},
        }
        for case, env in cases.items():
            with self.subTest(case=case), patch.dict(os.environ, env), self.assertRaises(ImproperlyConfigured):
                bot_selectors()

    def test_allowed_trait_values_match_the_enums(self):
        self.assertEqual(set(BOT_TRAITS["meeting_platform"].allowed_values), set(MeetingTypes.values))
        self.assertEqual(set(BOT_TRAITS["recording_format"].allowed_values), set(RecordingFormats.values))
        self.assertEqual(set(BOT_TRAITS["recording_type"].allowed_values), {recording_type.name.lower() for recording_type in RecordingTypes})
