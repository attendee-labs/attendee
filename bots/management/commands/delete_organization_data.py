import logging
import uuid

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Organization
from bots.models import AsyncTranscription, Bot, BotChatMessageReactionRequest, BotChatMessageRequest, BotEvent, BotEventManager, BotEventTypes, BotMediaRequest, BotStates, Project, ThirdPartyTranscriptionJob

logger = logging.getLogger(__name__)

# Project relations this command doesn't know how to clean up. If any of them have rows, we bail out.
UNSUPPORTED_PROJECT_RELATIONS = [
    "google_meet_bot_login_groups",
    "bot_login_groups",
    "zoom_oauth_apps",
    "webex_service_apps",
    "calendars",
    "media_blobs",
]


class Command(BaseCommand):
    help = "Deletes all data for an organization (bot data, credentials, API keys, webhook subscriptions), strips identifying fields, chat and media requests, async transcriptions, third party transcription jobs and event metadata from its bots, anonymizes and deactivates its users, and renames the organization and its projects. Only supports organizations whose projects contain nothing but bots, credentials, API keys and webhook subscriptions."

    def add_arguments(self, parser):
        parser.add_argument("organization_id", type=int, help="Primary key of the organization to delete data for.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be deleted without making any changes.",
        )

    def handle(self, *args, **options):
        try:
            organization = Organization.objects.get(id=options["organization_id"])
        except Organization.DoesNotExist:
            raise CommandError(f"Organization {options['organization_id']} does not exist")

        projects = list(organization.projects.all())

        for project in projects:
            for relation in UNSUPPORTED_PROJECT_RELATIONS:
                if getattr(project, relation).exists():
                    raise CommandError(f"Project {project.object_id} has {relation}, which this command does not support deleting")

            for bot in project.bots.exclude(state=BotStates.DATA_DELETED):
                if not BotEventManager.event_can_be_created_for_state(BotEventTypes.DATA_DELETED, bot.state):
                    raise CommandError(f"Bot {bot.object_id} is in state {BotStates.state_to_api_code(bot.state)} and its data can't be deleted yet")

        if options["dry_run"]:
            for project in projects:
                logger.info(f"[DRY RUN] Project {project.object_id}: would delete data for {project.bots.exclude(state=BotStates.DATA_DELETED).count()} bots, strip identifying fields and event metadata from {project.bots.count()} bots, delete {BotMediaRequest.objects.filter(bot__project=project).count()} media requests, {BotChatMessageRequest.objects.filter(bot__project=project).count()} chat message requests, {BotChatMessageReactionRequest.objects.filter(bot__project=project).count()} chat message reaction requests, {AsyncTranscription.objects.filter(recording__bot__project=project).count()} async transcriptions and {ThirdPartyTranscriptionJob.objects.filter(recording__bot__project=project).count()} third party transcription jobs, and delete {project.credentials.count()} credentials, {project.api_keys.count()} API keys, {project.webhook_subscriptions.count()} webhook subscriptions and {project.webhook_secrets.count()} webhook secrets")
            logger.info(f"[DRY RUN] Would anonymize and deactivate {organization.users.count()} users in organization {organization.id}, delete their {EmailAddress.objects.filter(user__in=organization.users.all()).count()} email addresses and {SocialAccount.objects.filter(user__in=organization.users.all()).count()} social accounts, and rename the organization and its {len(projects)} projects")
            return

        with transaction.atomic():
            for project in projects:
                # Deleted before the bot data so no data_deleted webhooks get queued for subscriptions that won't exist after commit
                project.webhook_subscriptions.all().delete()

                for bot in project.bots.exclude(state=BotStates.DATA_DELETED):
                    bot.delete_data()
                    logger.info(f"Deleted data for bot {bot.object_id}")

                # Goes beyond delete_data, and covers bots whose data was deleted before this command ran
                BotMediaRequest.objects.filter(bot__project=project).delete()
                BotChatMessageReactionRequest.objects.filter(bot__project=project).delete()
                BotChatMessageRequest.objects.filter(bot__project=project).delete()
                AsyncTranscription.objects.filter(recording__bot__project=project).delete()
                ThirdPartyTranscriptionJob.objects.filter(recording__bot__project=project).delete()
                BotEvent.objects.filter(bot__project=project).update(metadata={})

                Bot.objects.filter(project=project).update(
                    name="",
                    meeting_url="",
                    meeting_uuid=None,
                    metadata=None,
                    settings={},
                    deduplication_key=None,
                    zoom_rtms_stream_id=None,
                )

                project.credentials.all().delete()
                project.api_keys.all().delete()
                project.webhook_secrets.all().delete()

            users = organization.users.all()
            EmailAddress.objects.filter(user__in=users).delete()
            SocialAccount.objects.filter(user__in=users).delete()
            for user in users:
                user.email = f"deleted-{uuid.uuid4()}@example.invalid"
                user.first_name = ""
                user.last_name = ""
                user.is_active = False
                user.set_unusable_password()
                user.save(update_fields=["email", "first_name", "last_name", "is_active", "password"])

            for project in projects:
                Project.objects.filter(id=project.id).update(name=f"Deleted project {project.id}")
            Organization.objects.filter(id=organization.id).update(name=f"Deleted organization {organization.id}")

        logger.info(f"Deleted data for organization {organization.id} ({len(projects)} projects)")
