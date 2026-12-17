from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Organization, User, UserRole
from bots.models import ApiKey, ProjectAccess


class Command(BaseCommand):
    help = "Move a user to a different organization. Deletes the API keys they created and their project access outside the new organization."

    def add_arguments(self, parser):
        parser.add_argument("--user", required=True, help="The user's email address or object ID (usr_...).")
        parser.add_argument("--organization-id", required=True, type=int, help="ID of the organization to move the user to.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would change without changing anything.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        with transaction.atomic():
            user = self.get_user(options["user"])
            try:
                new_organization = Organization.objects.get(id=options["organization_id"])
            except Organization.DoesNotExist:
                raise CommandError(f"No organization with ID {options['organization_id']}.")

            old_organization = user.organization
            if old_organization.id == new_organization.id:
                raise CommandError(f"{user.email} is already in organization {new_organization.id} ({new_organization.name}).")

            # API keys and project access only make sense inside the user's own organization
            api_keys = ApiKey.objects.filter(created_by=user).exclude(project__organization=new_organization).select_related("project").order_by("project__name", "name")
            project_accesses = ProjectAccess.objects.filter(user=user).exclude(project__organization=new_organization).select_related("project").order_by("project__name")

            prefix = "[dry run] Would move" if dry_run else "Moving"
            self.stdout.write(f"{prefix} {user.email} from organization {old_organization.id} ({old_organization.name}) to organization {new_organization.id} ({new_organization.name}).")
            self.stdout.write(f"API keys to delete: {len(api_keys)}")
            for api_key in api_keys:
                self.stdout.write(f"  {api_key.object_id}  {api_key.name}  (project: {api_key.project.name})")
            self.stdout.write(f"Project access to remove: {len(project_accesses)}")
            for project_access in project_accesses:
                self.stdout.write(f"  {project_access.project.name}")

            if dry_run:
                return

            api_keys.delete()
            project_accesses.delete()
            user.organization = new_organization
            user.save(update_fields=["organization"])

        self.stdout.write(self.style.SUCCESS(f"Moved {user.email} to organization {new_organization.id} ({new_organization.name})."))
        if user.role == UserRole.REGULAR_USER and not ProjectAccess.objects.filter(user=user).exists():
            self.stdout.write(self.style.WARNING(f"{user.email} is a regular user with no project access in the new organization. An admin there needs to give them access to a project."))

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
