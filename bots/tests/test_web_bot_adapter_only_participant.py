from types import SimpleNamespace

from django.test import SimpleTestCase

from bots.web_bot_adapter.web_bot_adapter import WebBotAdapter


def participant(full_name, is_current_user, active):
    return {"fullName": full_name, "isCurrentUser": is_current_user, "active": active}


class OnlyParticipantInMeetingTest(SimpleTestCase):
    def run_update(self, participants_info):
        adapter = SimpleNamespace(
            joined_at=1,
            only_one_participant_in_meeting_at=None,
            automatic_leave_configuration=SimpleNamespace(bot_keywords=None),
            participants_info=participants_info,
            participant_uuids_that_were_ever_in_meeting=set(participants_info),
        )
        adapter.number_of_participants_ever_in_meeting_excluding_other_bots = lambda: WebBotAdapter.number_of_participants_ever_in_meeting_excluding_other_bots(adapter)
        WebBotAdapter.update_only_one_participant_in_meeting_at(adapter)
        return adapter.only_one_participant_in_meeting_at

    def test_starts_timer_when_everyone_else_left(self):
        started_at = self.run_update({"human": participant("Alice", False, False), "bot": participant("Bot", True, True)})
        self.assertIsNotNone(started_at)

    def test_does_not_start_timer_while_others_are_present(self):
        started_at = self.run_update({"human": participant("Alice", False, True), "bot": participant("Bot", True, True)})
        self.assertIsNone(started_at)

    def test_starts_timer_when_bot_has_a_stale_second_device(self):
        # A signed-in Google Meet bot loads the meeting once before signing in. The device from that
        # first load stays in participants_info as active with isCurrentUser=True, so the bot used to
        # count as two participants and never left after everyone else did.
        started_at = self.run_update(
            {
                "human": participant("Alice", False, False),
                "bot-before-sign-in": participant("Bot", True, True),
                "bot": participant("Bot", True, True),
            }
        )
        self.assertIsNotNone(started_at)

    def test_stale_bot_device_does_not_start_timer_while_others_are_present(self):
        started_at = self.run_update(
            {
                "human": participant("Alice", False, True),
                "bot-before-sign-in": participant("Bot", True, True),
                "bot": participant("Bot", True, True),
            }
        )
        self.assertIsNone(started_at)
