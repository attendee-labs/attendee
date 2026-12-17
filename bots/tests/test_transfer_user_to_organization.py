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

    def move_args(self, *extra):
        return ["--user", "mover@example.com", "--organization-id", str(self.new_organization.id), *extra]

    def test_moves_regular_user_with_new_project_access_and_deletes_their_api_keys(self):
        output = self.run_command(*self.move_args("--role", "regular_user", "--project", self.new_project.object_id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)
        self.assertEqual(self.user.role, UserRole.REGULAR_USER)
        self.assertEqual(list(ProjectAccess.objects.filter(user=self.user).values_list("project_id", flat=True)), [self.new_project.id])
        self.assertTrue(Project.accessible_to(self.user).filter(id=self.new_project.id).exists())
        self.assertFalse(ApiKey.objects.filter(id=self.user_key.id).exists())
        self.assertTrue(ApiKey.objects.filter(id=self.other_user_key.id).exists())
        self.assertTrue(ApiKey.objects.filter(id=self.unowned_key.id).exists())
        self.assertIn("Mover key", output)

    def test_moves_user_as_admin(self):
        self.run_command(*self.move_args("--role", "admin"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)
        self.assertEqual(self.user.role, UserRole.ADMIN)
        self.assertFalse(ProjectAccess.objects.filter(user=self.user).exists())
        self.assertFalse(ApiKey.objects.filter(id=self.user_key.id).exists())

    def make_mover_admin(self):
        self.user.role = UserRole.ADMIN
        self.user.save()

    def test_admin_in_old_organization_can_become_regular_user(self):
        self.make_mover_admin()
        self.other_user.role = UserRole.ADMIN
        self.other_user.save()

        self.run_command(*self.move_args("--role", "regular_user", "--project", self.new_project.object_id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.role, UserRole.REGULAR_USER)

    def test_refuses_to_move_last_admin_when_other_users_remain(self):
        self.make_mover_admin()

        with self.assertRaisesMessage(CommandError, "Make one of them an admin first"):
            self.run_command(*self.move_args("--role", "admin"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)
        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())

    def test_inactive_admins_do_not_count_as_remaining_admins(self):
        self.make_mover_admin()
        self.other_user.role = UserRole.ADMIN
        self.other_user.is_active = False
        self.other_user.save()
        self.old_organization.autopay_enabled = True
        self.old_organization.save()

        with self.assertRaisesMessage(CommandError, "Turn off autopay"):
            self.run_command(*self.move_args("--role", "admin"))

    def test_refuses_to_move_last_admin_when_autopay_is_enabled(self):
        self.make_mover_admin()
        self.other_user.is_active = False
        self.other_user.save()
        self.old_organization.autopay_enabled = True
        self.old_organization.save()

        with self.assertRaisesMessage(CommandError, "Turn off autopay"):
            self.run_command(*self.move_args("--role", "admin"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)

    def test_moves_last_admin_out_of_otherwise_empty_organization_without_autopay(self):
        self.make_mover_admin()
        self.other_user.is_active = False
        self.other_user.save()

        self.run_command(*self.move_args("--role", "admin"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)

    def test_moves_admin_when_another_active_admin_remains(self):
        self.make_mover_admin()
        self.other_user.role = UserRole.ADMIN
        self.other_user.save()
        self.old_organization.autopay_enabled = True
        self.old_organization.save()

        self.run_command(*self.move_args("--role", "admin"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)

    def test_regular_user_needs_a_project(self):
        with self.assertRaisesMessage(CommandError, "needs access to at least one project"):
            self.run_command(*self.move_args("--role", "regular_user"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)

    def test_admin_cannot_be_given_projects(self):
        with self.assertRaisesMessage(CommandError, "can't be used with --role admin"):
            self.run_command(*self.move_args("--role", "admin", "--project", self.new_project.object_id))

    def test_projects_must_be_in_new_organization(self):
        with self.assertRaisesMessage(CommandError, self.old_project.object_id):
            self.run_command(*self.move_args("--role", "regular_user", "--project", self.old_project.object_id))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)
        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())

    def test_role_is_required(self):
        with self.assertRaises(CommandError):
            self.run_command("--user", "mover@example.com", "--organization-id", str(self.new_organization.id))

    def test_finds_user_by_object_id(self):
        self.run_command("--user", self.user.object_id, "--organization-id", str(self.new_organization.id), "--role", "admin")

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.new_organization)

    def test_dry_run_changes_nothing(self):
        output = self.run_command(*self.move_args("--role", "regular_user", "--project", self.new_project.object_id, "--dry-run"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.organization, self.old_organization)
        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())
        self.assertEqual(list(ProjectAccess.objects.filter(user=self.user).values_list("project_id", flat=True)), [self.old_project.id])
        self.assertIn("[dry run] Would move", output)
        self.assertIn("Mover key", output)
        self.assertIn("New Project", output)

    def test_refuses_to_move_user_to_their_current_organization(self):
        with self.assertRaisesMessage(CommandError, "already in organization"):
            self.run_command("--user", "mover@example.com", "--organization-id", str(self.old_organization.id), "--role", "admin")

        self.assertTrue(ApiKey.objects.filter(id=self.user_key.id).exists())

    def test_unknown_user_or_organization(self):
        with self.assertRaisesMessage(CommandError, "No user matches"):
            self.run_command("--user", "nobody@example.com", "--organization-id", str(self.new_organization.id), "--role", "admin")
        with self.assertRaisesMessage(CommandError, "No organization with ID"):
            self.run_command("--user", "mover@example.com", "--organization-id", "999999", "--role", "admin")
