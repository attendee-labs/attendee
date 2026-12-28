from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from accounts.models import Organization, User
from bots.models import ApiKey, Bot, BotStates, Calendar, Credentials, Project, WebhookSubscription


class DeleteOrganizationDataCommandTestCase(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Org")
        self.project = Project.objects.create(organization=self.organization, name="Test Project")
        self.bot = Bot.objects.create(project=self.project, name="Test Bot", meeting_url="https://test.com/meeting", state=BotStates.ENDED)
        ApiKey.create(project=self.project, name="Test Key")
        Credentials.objects.create(project=self.project, credential_type=Credentials.CredentialTypes.DEEPGRAM)
        WebhookSubscription.objects.create(project=self.project, url="https://example.com/webhook")
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password", first_name="Test", last_name="User", organization=self.organization)
        EmailAddress.objects.create(user=self.user, email="test@example.com", verified=True, primary=True)
        SocialAccount.objects.create(user=self.user, provider="google", uid="google-uid")

    def test_deletes_organization_data(self):
        call_command("delete_organization_data", self.organization.id)

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.DATA_DELETED)
        self.assertFalse(ApiKey.objects.filter(project=self.project).exists())
        self.assertFalse(Credentials.objects.filter(project=self.project).exists())
        self.assertFalse(WebhookSubscription.objects.filter(project=self.project).exists())

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "")
        self.assertEqual(self.user.last_name, "")
        self.assertRegex(self.user.email, r"^deleted-[0-9a-f-]{36}@example\.invalid$")
        self.assertFalse(self.user.is_active)
        self.assertFalse(self.user.has_usable_password())
        self.assertFalse(EmailAddress.objects.filter(user=self.user).exists())
        self.assertFalse(SocialAccount.objects.filter(user=self.user).exists())

        self.organization.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.organization.name, f"Deleted organization {self.organization.id}")
        self.assertEqual(self.project.name, f"Deleted project {self.project.id}")

    def test_dry_run_makes_no_changes(self):
        call_command("delete_organization_data", self.organization.id, "--dry-run")

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.ENDED)
        self.assertTrue(ApiKey.objects.filter(project=self.project).exists())
        self.assertTrue(Credentials.objects.filter(project=self.project).exists())
        self.assertTrue(WebhookSubscription.objects.filter(project=self.project).exists())

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Test")
        self.assertEqual(self.user.last_name, "User")
        self.assertEqual(self.user.email, "test@example.com")
        self.assertTrue(self.user.is_active)
        self.assertTrue(self.user.check_password("password"))
        self.assertTrue(EmailAddress.objects.filter(user=self.user).exists())
        self.assertTrue(SocialAccount.objects.filter(user=self.user).exists())

        self.organization.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.organization.name, "Test Org")
        self.assertEqual(self.project.name, "Test Project")

    def test_raises_if_bot_is_still_running(self):
        self.bot.state = BotStates.JOINED_RECORDING
        self.bot.save()

        with self.assertRaises(CommandError):
            call_command("delete_organization_data", self.organization.id)

        self.assertTrue(ApiKey.objects.filter(project=self.project).exists())

    def test_raises_if_project_has_unsupported_data(self):
        Calendar.objects.create(project=self.project, platform="google", client_id="client_id")

        with self.assertRaises(CommandError):
            call_command("delete_organization_data", self.organization.id)

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.state, BotStates.ENDED)
