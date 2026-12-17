from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from accounts.models import Organization, User, UserRole
from bots.models import ApiKey, Project, ProjectAccess


class TransferUserToOrganizationCommandTest(TestCase):
    def setUp(self):
        self.old_organization = Organization.objects.create(name="Old Organization")
        self.new_organization = Organization.objects.create(name="New Organization")
        self.old_project = Project.objects.create(name="Old Project", organization=self.old_organization)
        self.new_project = Project.objects.create(name="New Project", organization=self.new_organization)

        self.user = User.objects.create_user(username="mover", email="mover@example.com", password="testpassword123", role=UserRole.REGULAR_USER, organization=self.old_organization)
        self.other_user = User.objects.create_user(username="stayer", email="stayer@example.com", password="testpassword123", role=UserRole.REGULAR_USER, organization=self.old_organization)
        ProjectAccess.objects.create(project=self.old_project, user=self.user)

        self.user_key, _ = ApiKey.create(project=self.old_project, name="Mover key", created_by=self.user)
        self.other_user_key, _ = ApiKey.create(project=self.old_project, name="Stayer key", created_by=self.other_user)
        self.unowned_key, _ = ApiKey.create(project=self.old_project, name="Legacy key", created_by=None)

    def run_command(self, *args):
        out = StringIO()
        call_command("transfer_user_to_organization", *args, stdout=out)
        return out.getvalue()

    def test_moves_user_and_deletes_their_api_keys_and_project_access(self):
        output = self.run_command("--user", "mover@example.com", "--organization-id", str(self.new_organization.id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)
        self.assertFalse(ApiKey.objects.filter(id=self.user_key.id).exists())
        self.assertTrue(ApiKey.objects.filter(id=self.other_user_key.id).exists())
        self.assertTrue(ApiKey.objects.filter(id=self.unowned_key.id).exists())
        self.assertFalse(ProjectAccess.objects.filter(user=self.user).exists())
        self.assertIn("Mover key", output)
        self.assertIn("no project access in the new organization", output)

    def test_finds_user_by_object_id(self):
        self.run_command("--user", self.user.object_id, "--organization-id", str(self.new_organization.id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)

    def test_dry_run_changes_nothing(self):
        output = self.run_command("--user", "mover@example.com", "--organization-id", str(self.new_organization.id), "--dry-run")

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)
        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())
        self.assertTrue(ProjectAccess.objects.filter(user=self.user).exists())
        self.assertIn("[dry run] Would move", output)
        self.assertIn("Mover key", output)

    def test_admin_gets_no_project_access_warning(self):
        self.user.role = UserRole.ADMIN
        self.user.save()

        output = self.run_command("--user", "mover@example.com", "--organization-id", str(self.new_organization.id))

        self.assertNotIn("no project access", output)

    def test_refuses_to_move_user_to_their_current_organization(self):
        with self.assertRaisesMessage(CommandError, "already in organization"):
            self.run_command("--user", "mover@example.com", "--organization-id", str(self.old_organization.id))

        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())

    def test_unknown_user_or_organization(self):
        with self.assertRaisesMessage(CommandError, "No user matches"):
            self.run_command("--user", "nobody@example.com", "--organization-id", str(self.new_organization.id))
        with self.assertRaisesMessage(CommandError, "No organization with ID"):
            self.run_command("--user", "mover@example.com", "--organization-id", "999999")
