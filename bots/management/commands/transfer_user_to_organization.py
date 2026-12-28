from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Organization, User, UserRole
from bots.models import ApiKey, Project, ProjectAccess


class Command(BaseCommand):
    help = "Move a user to a different organization with a new role and project access. Deletes the API keys they created outside the new organization."

    def add_arguments(self, parser):
        parser.add_argument("--user", required=True, help="The user's email address or object ID (usr_...).")
        parser.add_argument("--organization-id", required=True, type=int, help="ID of the organization to move the user to.")
        parser.add_argument("--role", required=True, choices=[UserRole.ADMIN, UserRole.REGULAR_USER], help="The user's role in the new organization.")
        parser.add_argument(
            "--project",
            action="append",
            default=[],
            dest="project_object_ids",
            help="Object ID of a project in the new organization to give the user access to. Repeat for several projects. Required for regular users.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Show what would change without changing anything.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        role = options["role"]
        project_object_ids = list(dict.fromkeys(options["project_object_ids"]))

        if role == UserRole.REGULAR_USER and not project_object_ids:
            raise CommandError("A regular user needs access to at least one project in the new organization. Pass --project.")
        if role == UserRole.ADMIN and project_object_ids:
            raise CommandError("Admins can access every project in their organization, so --project can't be used with --role admin.")

        with transaction.atomic():
            user = self.get_user(options["user"])
            try:
                new_organization = Organization.objects.get(id=options["organization_id"])
            except Organization.DoesNotExist:
                raise CommandError(f"No organization with ID {options['organization_id']}.")

            old_organization = user.organization
            if old_organization.id == new_organization.id:
                raise CommandError(f"{user.email} is already in organization {new_organization.id} ({new_organization.name}).")
            self.check_old_organization_keeps_an_admin(user, old_organization)

            new_projects = list(Project.objects.filter(organization=new_organization, object_id__in=project_object_ids).order_by("name"))
            missing_project_object_ids = set(project_object_ids) - {project.object_id for project in new_projects}
            if missing_project_object_ids:
                raise CommandError(f"These projects aren't in organization {new_organization.id}: {', '.join(sorted(missing_project_object_ids))}")

            # API keys only make sense inside the user's own organization
            api_keys = ApiKey.objects.filter(created_by=user).exclude(project__organization=new_organization).select_related("project").order_by("project__name", "name")
            old_project_accesses = ProjectAccess.objects.filter(user=user).select_related("project").order_by("project__name")

            prefix = "[dry run] Would move" if dry_run else "Moving"
            self.stdout.write(f"{prefix} {user.email} from organization {old_organization.id} ({old_organization.name}) to organization {new_organization.id} ({new_organization.name}) as {UserRole(role).label}.")
            self.stdout.write(f"API keys to delete: {len(api_keys)}")
            for api_key in api_keys:
                self.stdout.write(f"  {api_key.object_id}  {api_key.name}  (project: {api_key.project.name})")
            self.stdout.write(f"Project access to remove: {len(old_project_accesses)}")
            for project_access in old_project_accesses:
                self.stdout.write(f"  {project_access.project.name}")
            if new_projects:
                self.stdout.write(f"Project access to grant: {len(new_projects)}")
                for project in new_projects:
                    self.stdout.write(f"  {project.name}")

            if dry_run:
                return

            api_keys.delete()
            # Same rules as editing a user on the team page: admins have no project access rows
            old_project_accesses.delete()
            for project in new_projects:
                ProjectAccess.objects.create(project=project, user=user)
            user.organization = new_organization
            user.role = role
            user.save(update_fields=["organization", "role"])

        self.stdout.write(self.style.SUCCESS(f"Moved {user.email} to organization {new_organization.id} ({new_organization.name})."))

    def check_old_organization_keeps_an_admin(self, user, old_organization):
        if not user.is_active or user.role != UserRole.ADMIN:
            return
        other_active_users = old_organization.users.filter(is_active=True).exclude(id=user.id)
        if other_active_users.filter(role=UserRole.ADMIN).exists():
            return
        # Leaving the organization without an admin only matters if someone is left behind or autopay can still charge
        if other_active_users.exists():
            raise CommandError(f"{user.email} is the last active admin of organization {old_organization.id} ({old_organization.name}), which still has other active users. Make one of them an admin first.")
        if old_organization.autopay_enabled:
            raise CommandError(f"{user.email} is the last active admin of organization {old_organization.id} ({old_organization.name}), which has autopay enabled. Turn off autopay for that organization first.")

    def get_user(self, identifier):
        if identifier.startswith(User.OBJECT_ID_PREFIX):
            users = User.objects.filter(object_id=identifier)
        else:
            users = User.objects.filter(email__iexact=identifier)
        users = list(users.select_for_update().select_related("organization"))
        if not users:
            raise CommandError(f"No user matches {identifier}.")
        if len(users) > 1:
            raise CommandError(f"{len(users)} users match {identifier}. Use the user's object ID instead.")
        return users[0]
