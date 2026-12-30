import base64
import json
import logging
import os
import uuid

import stripe
from allauth.account.utils import send_email_confirmation
from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import ListView

from accounts.models import User, UserRole

from .bot_resource_usage_utils import DEFAULT_WINDOW as BOT_RESOURCE_USAGE_DEFAULT_WINDOW
from .bot_resource_usage_utils import get_bot_resource_usage_data, user_can_view_bot_resource_usage
from .bots_api_utils import BotCreationSource, build_site_url, create_bot, create_webhook_subscription
from .instance_health_alert_manager import get_alert_configs, update_alert_settings
from .instance_health_utils import DEFAULT_WINDOW, get_instance_health_data, user_can_view_instance_health
from .launch_bot_utils import launch_adhoc_bot_from_view
from .models import (
    ApiKey,
    Bot,
    BotEvent,
    BotEventSubTypes,
    BotEventTypes,
    BotLogin,
    BotLoginGroup,
    BotLoginPlatform,
    BotStates,
    Calendar,
    CalendarEvent,
    CalendarPlatform,
    CalendarStates,
    ChatMessage,
    Credentials,
    CreditTransaction,
    InstanceHealthAlertsState,
    Participant,
    ParticipantEvent,
    ParticipantEventTypes,
    Project,
    ProjectAccess,
    Recording,
    RecordingStates,
    RecordingTranscriptionStates,
    RecordingTypes,
    SessionTypes,
    Utterance,
    WebexServiceApp,
    WebhookDeliveryAttempt,
    WebhookDeliveryAttemptStatus,
    WebhookSecret,
    WebhookSubscription,
    WebhookTriggerTypes,
    ZoomOAuthApp,
)
from .stripe_utils import credit_amount_for_purchase_amount_dollars, process_checkout_session_completed
from .tasks.deliver_webhook_task import deliver_webhook
from .usage_utils import get_usage_data
from .utils import (
    generate_recordings_json_for_bot_detail_view,
    obfuscate_chat_messages_for_bot_detail_view,
    obfuscate_recordings_json_for_bot_detail_view,
    obfuscate_webhook_delivery_attempts_for_bot_detail_view,
)
from .webex_bot_adapter.webex_guest_token import WebexAuthError, exchange_integration_authorization_code, integration_authorize_url, issue_service_app_tokens
from .zoom_oauth_apps_api_utils import create_or_update_zoom_oauth_app

logger = logging.getLogger(__name__)


def get_project_for_user(user, project_object_id):
    project = get_object_or_404(Project, object_id=project_object_id, organization=user.organization)
    # If you're an admin you can access any project in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=project, user=user).exists():
        raise PermissionDenied
    return project


def get_webhook_subscription_for_user(user, webhook_subscription_object_id):
    webhook_subscription = get_object_or_404(WebhookSubscription, object_id=webhook_subscription_object_id, project__organization=user.organization)
    # If you're an admin you can access any webhook subscription in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=webhook_subscription.project, user=user).exists():
        raise PermissionDenied
    return webhook_subscription


def user_can_manage_api_keys(user, project):
    # If you're an admin you can manage api keys for any project in the organization
    if user.role == UserRole.ADMIN:
        return True
    return ProjectAccess.objects.filter(project=project, user=user, can_manage_api_keys=True).exists()


def user_can_view_recording_content(user, project):
    # If viewing recording content is disabled globally, nobody can view recording content
    if not settings.ENABLE_VIEWING_RECORDING_CONTENT:
        return False
    # If you're an admin you can view recording content for any project in the organization
    if user.role == UserRole.ADMIN:
        return True
    return ProjectAccess.objects.filter(project=project, user=user, can_view_recording_content=True).exists()


def get_api_key_for_user(user, api_key_object_id):
    api_key = get_object_or_404(ApiKey, object_id=api_key_object_id, project__organization=user.organization)
    if not user_can_manage_api_keys(user, api_key.project):
        raise PermissionDenied
    return api_key


def get_calendar_for_user(user, calendar_object_id):
    calendar = get_object_or_404(Calendar, object_id=calendar_object_id, project__organization=user.organization)
    # If you're an admin you can access any calendar in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=calendar.project, user=user).exists():
        raise PermissionDenied
    return calendar


def get_calendar_event_for_user(user, calendar_event_object_id):
    calendar_event = get_object_or_404(CalendarEvent, object_id=calendar_event_object_id, calendar__project__organization=user.organization)
    # If you're an admin you can access any calendar event in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=calendar_event.calendar.project, user=user).exists():
        raise PermissionDenied
    return calendar_event


def get_bot_login_group_for_user(project, user, bot_login_group_object_id):
    bot_login_group = get_object_or_404(BotLoginGroup, object_id=bot_login_group_object_id, project__organization=project.organization)
    # If you're an admin you can access any bot login group in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=bot_login_group.project, user=user).exists():
        raise PermissionDenied
    return bot_login_group


def get_bot_login_for_user(project, user, bot_login_object_id):
    bot_login = get_object_or_404(BotLogin, object_id=bot_login_object_id, group__project__organization=project.organization)
    # If you're an admin you can access any bot login in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=bot_login.group.project, user=user).exists():
        raise PermissionDenied
    return bot_login


def get_webhook_delivery_attempt_for_user(user, idempotency_key):
    webhook_delivery_attempt = get_object_or_404(WebhookDeliveryAttempt, idempotency_key=idempotency_key, webhook_subscription__project__organization=user.organization)
    # If you're an admin you can access any webhook delivery attempt in the organization
    if user.role != UserRole.ADMIN and not ProjectAccess.objects.filter(project=webhook_delivery_attempt.webhook_subscription.project, user=user).exists():
        raise PermissionDenied
    return webhook_delivery_attempt


def get_webhook_options_for_project(project):
    trigger_types = [trigger_type for trigger_type in WebhookTriggerTypes]
    if not project.organization.is_managed_zoom_oauth_enabled:
        trigger_types.remove(WebhookTriggerTypes.ZOOM_OAUTH_CONNECTION_STATE_CHANGE)
    if not project.organization.is_async_transcription_enabled:
        trigger_types.remove(WebhookTriggerTypes.ASYNC_TRANSCRIPTION_STATE_CHANGE)
    return trigger_types


def get_bot_login_group_context(project):
    ordered_logins = BotLogin.objects.order_by("id")
    return {
        "google_meet_bot_login_groups": BotLoginGroup.objects.filter(
            project=project,
            platform=BotLoginPlatform.GOOGLE_MEET,
        )
        .annotate(login_count=models.Count("bot_logins"), latest_last_used_at=models.Max("bot_logins__last_used_at"))
        .prefetch_related(models.Prefetch("bot_logins", queryset=ordered_logins))
        .order_by("created_at", "id"),
        "teams_bot_login_groups": BotLoginGroup.objects.filter(
            project=project,
            platform=BotLoginPlatform.TEAMS,
        )
        .annotate(login_count=models.Count("bot_logins"), latest_last_used_at=models.Max("bot_logins__last_used_at"))
        .prefetch_related(models.Prefetch("bot_logins", queryset=ordered_logins))
        .order_by("created_at", "id"),
    }


def render_bot_login_groups_partial(request, platform, context):
    if platform == BotLoginPlatform.GOOGLE_MEET:
        return render(request, "projects/partials/google_meet_bot_logins.html", context)
    if platform == BotLoginPlatform.TEAMS:
        return render(request, "projects/partials/teams_bot_logins.html", context)
    return HttpResponse("Invalid bot login platform", status=400)


def get_partial_for_credential_type(credential_type, request, context):
    if credential_type == Credentials.CredentialTypes.ZOOM_OAUTH:
        return render(request, "projects/partials/zoom_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.DEEPGRAM:
        return render(request, "projects/partials/deepgram_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.GLADIA:
        return render(request, "projects/partials/gladia_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.OPENAI:
        return render(request, "projects/partials/openai_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.GOOGLE_TTS:
        return render(request, "projects/partials/google_tts_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.ASSEMBLY_AI:
        return render(request, "projects/partials/assembly_ai_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.SARVAM:
        return render(request, "projects/partials/sarvam_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.ELEVENLABS:
        return render(request, "projects/partials/elevenlabs_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.KYUTAI:
        return render(request, "projects/partials/kyutai_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.EXTERNAL_MEDIA_STORAGE:
        return render(request, "projects/partials/external_media_storage_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS:
        return render(request, "projects/partials/teams_bot_identification_credentials.html", context)
    elif credential_type == Credentials.CredentialTypes.LIVEKIT:
        return render(request, "projects/partials/livekit_credentials.html", context)
    else:
        return HttpResponse("Cannot render the partial for this credential type", status=400)


class AdminRequiredMixin(LoginRequiredMixin):
    """
    Mixin for class-based views that can only be accessed by admin users.
    Inherits from LoginRequiredMixin to ensure user is authenticated first.
    """

    def dispatch(self, request, *args, **kwargs):
        # First check if user is authenticated (handled by LoginRequiredMixin)
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        # Then check if user is admin
        if request.user.role != UserRole.ADMIN:
            raise PermissionDenied("Only administrators can access this resource.")

        return super().dispatch(request, *args, **kwargs)


class ProjectUrlContextMixin:
    def get_project_context(self, object_id, project):
        return {
            "project": project,
            "charge_credits_for_bots_setting": settings.CHARGE_CREDITS_FOR_BOTS,
            "can_view_instance_health": user_can_view_instance_health(self.request.user),
            "can_view_bot_resource_usage": user_can_view_bot_resource_usage(self.request.user),
            "can_manage_api_keys": user_can_manage_api_keys(self.request.user, project),
            "can_view_recording_content": user_can_view_recording_content(self.request.user, project),
            "user_projects": Project.accessible_to(self.request.user),
            "UserRole": UserRole,
            "debug_mode": True if settings.DEBUG else False,
        }


class ProjectDashboardView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        try:
            project = get_project_for_user(user=request.user, project_object_id=object_id)
        except:
            return redirect("/")

        # Quick start guide status checks
        zoom_credentials = project.zoom_oauth_apps.exists() or Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.ZOOM_OAUTH).exists()

        deepgram_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.DEEPGRAM).exists()

        has_api_keys = ApiKey.objects.filter(project=project).exists()

        has_ended_bots = Bot.objects.filter(project=project, state=BotStates.ENDED).exists()

        has_created_bots_via_api = BotEvent.objects.filter(bot__project=project, event_type=BotEventTypes.JOIN_REQUESTED, metadata__source=BotCreationSource.API).exists()

        context = self.get_project_context(object_id, project)
        context.update(
            {
                "quick_start": {
                    "has_credentials": zoom_credentials and deepgram_credentials,
                    "has_api_keys": has_api_keys,
                    "has_ended_bots": has_ended_bots,
                    "has_created_bots_via_api": has_created_bots_via_api,
                },
            }
        )

        return render(request, "projects/project_dashboard.html", context)


class ProjectApiKeysView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        if not user_can_manage_api_keys(request.user, project):
            raise PermissionDenied
        context = self.get_project_context(object_id, project)
        context["api_keys"] = ApiKey.objects.filter(project=project).select_related("created_by").order_by("-created_at")
        return render(request, "projects/project_api_keys.html", context)


class CreateApiKeyView(LoginRequiredMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        if not user_can_manage_api_keys(request.user, project):
            raise PermissionDenied
        name = request.POST.get("name")

        if not name:
            return HttpResponse("Name is required", status=400)

        api_key_instance, api_key = ApiKey.create(project=project, name=name, created_by=request.user)

        # Render the success modal content
        return render(
            request,
            "projects/partials/api_key_created_modal.html",
            {"api_key": api_key, "name": name},
        )


class DeleteApiKeyView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def delete(self, request, object_id, key_object_id):
        api_key = get_api_key_for_user(user=request.user, api_key_object_id=key_object_id)
        api_key.delete()
        context = self.get_project_context(object_id, api_key.project)
        context["api_keys"] = ApiKey.objects.filter(project=api_key.project).select_related("created_by").order_by("-created_at")
        return render(request, "projects/project_api_keys.html", context)


class RedirectToDashboardView(LoginRequiredMixin, View):
    def get(self, request, object_id, extra=None):
        return redirect("bots:project-dashboard", object_id=object_id)


class DeleteZoomOAuthAppView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        zoom_oauth_app = ZoomOAuthApp.objects.filter(project=project).first()
        if not zoom_oauth_app:
            return HttpResponse("Zoom OAuth app not found", status=404)
        zoom_oauth_app.delete()
        context = self.get_project_context(object_id, project)
        return render(request, "projects/partials/zoom_oauth_app.html", context)


class CreateZoomOAuthAppView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        zoom_oauth_app, error = create_or_update_zoom_oauth_app(
            project=project,
            client_id=request.POST.get("client_id"),
            client_secret=request.POST.get("client_secret"),
            webhook_secret=request.POST.get("webhook_secret"),
        )

        if error:
            return HttpResponse(error, status=400)

        context = self.get_project_context(object_id, project)
        context["zoom_oauth_app"] = zoom_oauth_app
        return render(request, "projects/partials/zoom_oauth_app.html", context)


WEBEX_OAUTH_STATE_SALT = "webex-service-app-oauth"
WEBEX_OAUTH_STATE_MAX_AGE_SECONDS = 600


def webex_integration_configured():
    return bool(settings.WEBEX_INTEGRATION_CLIENT_ID and settings.WEBEX_INTEGRATION_CLIENT_SECRET)


def webex_oauth_redirect_uri():
    return build_site_url(reverse("projects:webex-service-app-oauth-callback"))


def render_webex_service_app_partial(request, context, webex_service_app):
    context["webex_service_app"] = webex_service_app
    context["webex_integration_configured"] = webex_integration_configured()
    return render(request, "projects/partials/webex_service_app.html", context)


class CreateWebexServiceAppView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        fields = {name: (request.POST.get(name) or "").strip() for name in ("client_id", "client_secret", "service_app_id", "org_id")}
        if not all(fields.values()):
            return HttpResponse("Client ID, Client Secret, Service App ID and Organization ID are required", status=400)

        # Saving replaces the Service App, so it has to be authorized again
        WebexServiceApp.objects.filter(project=project).delete()
        webex_service_app = WebexServiceApp(project=project, client_id=fields["client_id"], service_app_id=fields["service_app_id"], org_id=fields["org_id"])
        webex_service_app.set_credentials({"client_secret": fields["client_secret"]})

        context = self.get_project_context(object_id, project)
        return render_webex_service_app_partial(request, context, webex_service_app)


class DeleteWebexServiceAppView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        WebexServiceApp.objects.filter(project=project).delete()
        context = self.get_project_context(object_id, project)
        return render_webex_service_app_partial(request, context, None)


class AuthorizeWebexServiceAppView(LoginRequiredMixin, View):
    """Send the user to the Webex sign-in page, so the Integration can issue the Service App's tokens."""

    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        if not WebexServiceApp.objects.filter(project=project).exists():
            return HttpResponse("Webex Service App not found", status=404)
        if not webex_integration_configured():
            return HttpResponse("WEBEX_INTEGRATION_CLIENT_ID and WEBEX_INTEGRATION_CLIENT_SECRET are not set", status=400)

        state = signing.dumps({"project_object_id": project.object_id, "user_id": request.user.id}, salt=WEBEX_OAUTH_STATE_SALT)
        return redirect(integration_authorize_url(settings.WEBEX_INTEGRATION_CLIENT_ID, webex_oauth_redirect_uri(), state))


class WebexServiceAppOAuthCallbackView(LoginRequiredMixin, View):
    """Webex redirects here after the sign-in. Issue the Service App's tokens and save its refresh token."""

    def get(self, request):
        try:
            state = signing.loads(request.GET.get("state", ""), salt=WEBEX_OAUTH_STATE_SALT, max_age=WEBEX_OAUTH_STATE_MAX_AGE_SECONDS)
        except signing.BadSignature:
            return HttpResponse("The Webex authorization link is invalid or expired. Please try again.", status=400)
        if state["user_id"] != request.user.id:
            return HttpResponse("The Webex authorization was started by another user", status=403)

        project = get_project_for_user(user=request.user, project_object_id=state["project_object_id"])
        webex_service_app = WebexServiceApp.objects.filter(project=project).first()
        if not webex_service_app:
            return HttpResponse("Webex Service App not found", status=404)

        try:
            if "code" not in request.GET:
                raise WebexAuthError(f"Webex sign-in failed: {request.GET.get('error')} {request.GET.get('error_description')}")
            integration_tokens = exchange_integration_authorization_code(settings.WEBEX_INTEGRATION_CLIENT_ID, settings.WEBEX_INTEGRATION_CLIENT_SECRET, request.GET["code"], webex_oauth_redirect_uri())
            tokens = issue_service_app_tokens(webex_service_app.service_app_id, webex_service_app.client_id, webex_service_app.client_secret, webex_service_app.org_id, integration_tokens["access_token"])
        except WebexAuthError as e:
            logger.warning(f"Webex Service App {webex_service_app.object_id} could not be authorized: {e}")
            return redirect(reverse("bots:project-credentials", kwargs={"object_id": project.object_id}) + "?webex_service_app_authorization_failed")

        webex_service_app.tokens_refreshed_at = timezone.now()
        webex_service_app.set_credentials({**webex_service_app.get_credentials(), "refresh_token": tokens["refresh_token"]})
        return redirect("bots:project-credentials", object_id=project.object_id)


class CreateCredentialsView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        try:
            credential_type = int(request.POST.get("credential_type"))
            if credential_type not in [choice[0] for choice in Credentials.CredentialTypes.choices]:
                return HttpResponse("Invalid credential type", status=400)

            # Get or create the credential instance
            credential, created = Credentials.objects.get_or_create(project=project, credential_type=credential_type)

            # Parse the credentials data based on type
            if credential_type == Credentials.CredentialTypes.ZOOM_OAUTH:
                credentials_data = {
                    "client_id": request.POST.get("client_id"),
                    "client_secret": request.POST.get("client_secret"),
                }

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)

            elif credential_type == Credentials.CredentialTypes.DEEPGRAM:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.GLADIA:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.OPENAI:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.ASSEMBLY_AI:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.SARVAM:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.ELEVENLABS:
                credentials_data = {"api_key": request.POST.get("api_key")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.KYUTAI:
                credentials_data = {
                    "server_url": request.POST.get("server_url"),
                }
                # Only include api_key if it's provided
                api_key = request.POST.get("api_key")
                if api_key:
                    credentials_data["api_key"] = api_key

                if not credentials_data.get("server_url"):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.GOOGLE_TTS:
                credentials_data = {"service_account_json": request.POST.get("service_account_json")}

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.EXTERNAL_MEDIA_STORAGE:
                credentials_data = {"access_key_id": request.POST.get("access_key_id"), "access_key_secret": request.POST.get("access_key_secret"), "endpoint_url": request.POST.get("endpoint_url"), "region_name": request.POST.get("region_name")}

                if not credentials_data.get("access_key_id") or not credentials_data.get("access_key_secret") or (not credentials_data.get("endpoint_url") and not credentials_data.get("region_name")):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS:
                credentials_data = {
                    "tenant_id": request.POST.get("tenant_id"),
                    "client_id": request.POST.get("client_id"),
                    "client_secret": request.POST.get("client_secret"),
                }

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            elif credential_type == Credentials.CredentialTypes.LIVEKIT:
                credentials_data = {
                    "url": request.POST.get("url"),
                    "api_key": request.POST.get("api_key"),
                    "api_secret": request.POST.get("api_secret"),
                }

                if not all(credentials_data.values()):
                    return HttpResponse("Missing required credentials data", status=400)
            else:
                return HttpResponse("Unsupported credential type", status=400)

            # Store the encrypted credentials
            credential.set_credentials(credentials_data)

            # Return the entire settings page with updated context
            context = self.get_project_context(object_id, project)
            context["credentials"] = credential.get_credentials()
            context["credential_type"] = credential.credential_type

            # Render the appropriate partial based on credential type
            return get_partial_for_credential_type(credential.credential_type, request, context)

        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error updating credentials (error_id={error_id}): {e}")
            return HttpResponse(f"Error updating credentials. Error ID: {error_id}", status=400)


class DeleteCredentialsView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        try:
            credential_type = int(request.POST.get("credential_type"))
            if credential_type not in [choice[0] for choice in Credentials.CredentialTypes.choices]:
                return HttpResponse("Invalid credential type", status=400)

            # Find and delete the credential
            credential = Credentials.objects.filter(project=project, credential_type=credential_type).first()

            if credential:
                credential.delete()

            # Return the updated partial for the specific credential type
            context = self.get_project_context(object_id, project)
            context["credentials"] = None
            context["credential_type"] = credential_type

            # Render the appropriate partial based on credential type
            return get_partial_for_credential_type(credential_type, request, context)

        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error deleting credentials (error_id={error_id}): {e}")
            return HttpResponse(f"Error deleting credentials. Error ID: {error_id}", status=400)


class ProjectCredentialsView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        # Try to get existing zoom oauth app
        zoom_oauth_app = ZoomOAuthApp.objects.filter(project=project).first()

        # Try to get existing credentials
        zoom_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.ZOOM_OAUTH).first()

        deepgram_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.DEEPGRAM).first()

        gladia_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.GLADIA).first()

        openai_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.OPENAI).first()

        google_tts_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.GOOGLE_TTS).first()

        assembly_ai_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.ASSEMBLY_AI).first()

        sarvam_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.SARVAM).first()

        elevenlabs_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.ELEVENLABS).first()

        kyutai_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.KYUTAI).first()

        external_media_storage_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.EXTERNAL_MEDIA_STORAGE).first()

        teams_bot_identification_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS).first()

        livekit_credentials = Credentials.objects.filter(project=project, credential_type=Credentials.CredentialTypes.LIVEKIT).first()

        webex_service_app = WebexServiceApp.objects.filter(project=project).first()

        context = self.get_project_context(object_id, project)
        context.update(
            {
                "zoom_oauth_app": zoom_oauth_app,
                "zoom_credentials": zoom_credentials.get_credentials() if zoom_credentials else None,
                "zoom_credential_type": Credentials.CredentialTypes.ZOOM_OAUTH,
                "deepgram_credentials": deepgram_credentials.get_credentials() if deepgram_credentials else None,
                "deepgram_credential_type": Credentials.CredentialTypes.DEEPGRAM,
                "google_tts_credentials": google_tts_credentials.get_credentials() if google_tts_credentials else None,
                "google_tts_credential_type": Credentials.CredentialTypes.GOOGLE_TTS,
                "gladia_credentials": gladia_credentials.get_credentials() if gladia_credentials else None,
                "gladia_credential_type": Credentials.CredentialTypes.GLADIA,
                "openai_credentials": openai_credentials.get_credentials() if openai_credentials else None,
                "openai_credential_type": Credentials.CredentialTypes.OPENAI,
                "assembly_ai_credentials": assembly_ai_credentials.get_credentials() if assembly_ai_credentials else None,
                "assembly_ai_credential_type": Credentials.CredentialTypes.ASSEMBLY_AI,
                "sarvam_credentials": sarvam_credentials.get_credentials() if sarvam_credentials else None,
                "sarvam_credential_type": Credentials.CredentialTypes.SARVAM,
                "elevenlabs_credentials": elevenlabs_credentials.get_credentials() if elevenlabs_credentials else None,
                "elevenlabs_credential_type": Credentials.CredentialTypes.ELEVENLABS,
                "kyutai_credentials": kyutai_credentials.get_credentials() if kyutai_credentials else None,
                "kyutai_credential_type": Credentials.CredentialTypes.KYUTAI,
                "external_media_storage_credentials": external_media_storage_credentials.get_credentials() if external_media_storage_credentials else None,
                "external_media_storage_credential_type": Credentials.CredentialTypes.EXTERNAL_MEDIA_STORAGE,
                "teams_bot_identification_credentials": teams_bot_identification_credentials.get_credentials() if teams_bot_identification_credentials else None,
                "teams_bot_identification_credential_type": Credentials.CredentialTypes.TEAMS_BOT_IDENTIFICATION_CREDENTIALS,
                "show_teams_bot_identification_credentials": settings.SHOW_TEAMS_BOT_IDENTIFICATION_CREDENTIALS,
                "livekit_credentials": livekit_credentials.get_credentials() if livekit_credentials else None,
                "livekit_credential_type": Credentials.CredentialTypes.LIVEKIT,
                "webex_service_app": webex_service_app,
                "webex_service_app_authorization_failed": "webex_service_app_authorization_failed" in request.GET,
                "webex_integration_configured": webex_integration_configured(),
            }
        )

        return render(request, "projects/project_credentials.html", context)


class ProjectBotsView(LoginRequiredMixin, ProjectUrlContextMixin, ListView):
    template_name = "projects/project_bots.html"
    context_object_name = "bots"
    paginate_by = 20
    session_type = None

    def get_session_type(self):
        """Get session type from class attribute"""
        return self.session_type

    def get_metadata_pairs(self):
        """Build metadata key/value pairs from parallel GET lists, keeping only
        pairs with a non-empty key."""
        metadata_keys = self.request.GET.getlist("metadata_key")
        metadata_values = self.request.GET.getlist("metadata_value")
        return [{"key": key.strip(), "value": value} for key, value in zip(metadata_keys, metadata_values) if key.strip()]

    def get_queryset(self):
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])

        # Filter based on session type
        queryset = Bot.objects.filter(project=project, session_type=self.get_session_type())

        # Apply date filters if provided
        start_date = self.request.GET.get("start_date")
        end_date = self.request.GET.get("end_date")

        if start_date:
            queryset = queryset.filter(created_at__gte=start_date)
        if end_date:
            # Add 1 day to include the end date fully
            from datetime import datetime, timedelta

            try:
                end_date_obj = datetime.strptime(end_date, "%Y-%m-%d")
                end_date_obj = end_date_obj + timedelta(days=1)
                queryset = queryset.filter(created_at__lt=end_date_obj)
            except (ValueError, TypeError):
                # Handle invalid date format
                pass

        # Apply join_at date filters if provided
        join_at_start = self.request.GET.get("join_at_start")
        join_at_end = self.request.GET.get("join_at_end")

        if join_at_start:
            queryset = queryset.filter(join_at__gte=join_at_start)
        if join_at_end:
            from datetime import datetime, timedelta

            try:
                join_at_end_obj = datetime.strptime(join_at_end, "%Y-%m-%d")
                join_at_end_obj = join_at_end_obj + timedelta(days=1)
                queryset = queryset.filter(join_at__lt=join_at_end_obj)
            except (ValueError, TypeError):
                # Handle invalid date format
                pass

        # Apply state filters if provided
        states = self.request.GET.getlist("states")
        if states:
            # Convert string values to integers
            try:
                state_values = [int(state) for state in states if state.isdigit()]
                if state_values:
                    queryset = queryset.filter(state__in=state_values)
            except (ValueError, TypeError):
                # Handle invalid state values
                pass

        # Apply search filter if provided
        search_query = self.request.GET.get("search", "").strip()
        if search_query:
            queryset = queryset.filter(models.Q(object_id__icontains=search_query) | models.Q(meeting_url__icontains=search_query) | models.Q(name__icontains=search_query))

        # Apply metadata key/value filters if provided. Each non-empty key/value
        # pair must match exactly in the bot's metadata JSON.
        for pair in self.get_metadata_pairs():
            queryset = queryset.filter(metadata__contains={pair["key"]: pair["value"]})

        # Apply ended_at date filters if provided
        ended_at_start = self.request.GET.get("ended_at_start")
        ended_at_end = self.request.GET.get("ended_at_end")

        if ended_at_start or ended_at_end:
            ended_at_filters = {"bot_events__new_state__in": [BotStates.ENDED, BotStates.FATAL_ERROR]}
            if ended_at_start:
                ended_at_filters["bot_events__created_at__gte"] = ended_at_start
            if ended_at_end:
                from datetime import datetime, timedelta

                try:
                    ended_at_end_obj = datetime.strptime(ended_at_end, "%Y-%m-%d")
                    ended_at_end_obj = ended_at_end_obj + timedelta(days=1)
                    ended_at_filters["bot_events__created_at__lt"] = ended_at_end_obj
                except (ValueError, TypeError):
                    pass
            queryset = queryset.filter(**ended_at_filters).distinct()

        # Apply joined meeting filter if provided
        joined_meeting = self.request.GET.get("joined_meeting", "").strip()
        if joined_meeting == "yes":
            queryset = queryset.filter(bot_events__event_type=BotEventTypes.BOT_JOINED_MEETING).distinct()
        elif joined_meeting == "no":
            queryset = queryset.exclude(bot_events__event_type=BotEventTypes.BOT_JOINED_MEETING)

        # Apply unexpected error filter if provided
        unexpected_error = self.request.GET.get("unexpected_error", "").strip()
        if unexpected_error == "yes":
            queryset = queryset.filter(bot_events__event_type=BotEventTypes.FATAL_ERROR).distinct()
        elif unexpected_error == "no":
            queryset = queryset.exclude(bot_events__event_type=BotEventTypes.FATAL_ERROR)

        # Apply transcript filter if provided. A bot has "generated a transcript"
        # when it has at least one non-errored utterance (failure_data is null).
        transcript = self.request.GET.get("transcript", "").strip()
        if transcript in ("yes", "no"):
            has_transcript = models.Exists(Utterance.objects.filter(recording__bot=models.OuterRef("pk"), failure_data__isnull=True))
            if transcript == "yes":
                queryset = queryset.filter(has_transcript)
            else:
                queryset = queryset.filter(~has_transcript)

        # Apply "minimum participants" filter if provided. This counts only
        # non-bot participants, so a value of 2 means the meeting had at least
        # two participants other than the bot itself.
        min_participants = self.request.GET.get("min_participants", "").strip()
        if min_participants.isdigit() and int(min_participants) >= 1:
            other_participant_count = Participant.objects.filter(bot=models.OuterRef("pk"), is_the_bot=False).order_by().values("bot").annotate(count=models.Count("id")).values("count")
            queryset = queryset.annotate(other_participant_count=models.Subquery(other_participant_count, output_field=models.IntegerField())).filter(other_participant_count__gte=int(min_participants))

        # Apply "minimum duration" filter (in minutes) if provided. Duration is
        # pulled from the metadata of the terminal BotEvent (the one that
        # transitioned the bot to ENDED or FATAL_ERROR), matching how usage
        # stats compute per-bot duration.
        min_duration = self.request.GET.get("min_duration", "").strip()
        if min_duration.isdigit() and int(min_duration) >= 1:
            bot_duration_seconds = BotEvent.objects.filter(bot=models.OuterRef("pk"), new_state__in=[BotStates.ENDED, BotStates.FATAL_ERROR]).annotate(_dur=Cast(KeyTextTransform("bot_duration_seconds", "metadata"), output_field=models.IntegerField())).order_by("created_at").values("_dur")[:1]
            queryset = queryset.annotate(bot_duration_seconds=models.Subquery(bot_duration_seconds, output_field=models.IntegerField())).filter(bot_duration_seconds__gte=int(min_duration) * 60)

        # Get the latest bot event type and subtype for each bot using subquery annotations
        latest_event_subquery_base = BotEvent.objects.filter(bot=models.OuterRef("pk")).order_by("-created_at")
        latest_event_type = latest_event_subquery_base.values("event_type")[:1]
        latest_event_sub_type = latest_event_subquery_base.values("event_sub_type")[:1]

        # Apply annotations and ordering
        queryset = queryset.annotate(last_event_type=models.Subquery(latest_event_type), last_event_sub_type=models.Subquery(latest_event_sub_type)).order_by("-created_at")

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])
        context.update(self.get_project_context(self.kwargs["object_id"], project))

        # Add BotStates and SessionTypes for the template
        context["BotStates"] = BotStates
        context["SessionTypes"] = SessionTypes

        # Add session type to context
        context["session_type"] = self.get_session_type()

        # Add filter parameters to context for maintaining state
        context["filter_params"] = {"start_date": self.request.GET.get("start_date", ""), "end_date": self.request.GET.get("end_date", ""), "join_at_start": self.request.GET.get("join_at_start", ""), "join_at_end": self.request.GET.get("join_at_end", ""), "ended_at_start": self.request.GET.get("ended_at_start", ""), "ended_at_end": self.request.GET.get("ended_at_end", ""), "states": self.request.GET.getlist("states"), "search": self.request.GET.get("search", ""), "joined_meeting": self.request.GET.get("joined_meeting", ""), "unexpected_error": self.request.GET.get("unexpected_error", ""), "transcript": self.request.GET.get("transcript", ""), "min_participants": self.request.GET.get("min_participants", ""), "min_duration": self.request.GET.get("min_duration", ""), "metadata_pairs": self.get_metadata_pairs()}

        # Add flag to detect if create modal should be automatically opened
        context["open_create_modal"] = self.request.GET.get("open_create_modal") == "true"

        # Check if any bots in the current page have a join_at value
        context["has_scheduled_bots"] = any(bot.join_at is not None for bot in context["bots"])

        # Only iterates over the paginated page (<= 20)
        for bot in context["bots"]:
            if bot.last_event_type:
                bot.last_event_type_display = dict(BotEventTypes.choices).get(bot.last_event_type, str(bot.last_event_type))
            if bot.last_event_sub_type:
                bot.last_event_sub_type_display = dict(BotEventSubTypes.choices).get(bot.last_event_sub_type, str(bot.last_event_sub_type))

        return context


class ProjectCalendarsView(LoginRequiredMixin, ProjectUrlContextMixin, ListView):
    template_name = "projects/project_calendars.html"
    context_object_name = "calendars"
    paginate_by = 20

    def get_queryset(self):
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])

        # Start with the base queryset
        queryset = Calendar.objects.filter(project=project)

        # Apply date filters if provided
        start_date = self.request.GET.get("start_date")
        end_date = self.request.GET.get("end_date")

        if start_date:
            queryset = queryset.filter(created_at__gte=start_date)
        if end_date:
            # Add 1 day to include the end date fully
            from datetime import datetime, timedelta

            try:
                end_date_obj = datetime.strptime(end_date, "%Y-%m-%d")
                end_date_obj = end_date_obj + timedelta(days=1)
                queryset = queryset.filter(created_at__lt=end_date_obj)
            except (ValueError, TypeError):
                # Handle invalid date format
                pass

        # Apply state filters if provided
        states = self.request.GET.getlist("states")
        if states:
            # Convert string values to integers
            try:
                state_values = [int(state) for state in states if state.isdigit()]
                if state_values:
                    queryset = queryset.filter(state__in=state_values)
            except (ValueError, TypeError):
                # Handle invalid state values
                pass

        # Apply deduplication key filter if provided
        deduplication_key = self.request.GET.get("deduplication_key")
        if deduplication_key:
            # Filter for calendars with specific deduplication key
            queryset = queryset.filter(deduplication_key__icontains=deduplication_key)

        # Order by most recently created
        queryset = queryset.order_by("-created_at")

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])
        context.update(self.get_project_context(self.kwargs["object_id"], project))

        # Add CalendarStates and CalendarPlatform for the template
        context["CalendarStates"] = CalendarStates
        context["CalendarPlatform"] = CalendarPlatform

        # Add filter parameters to context for maintaining state
        context["filter_params"] = {
            "start_date": self.request.GET.get("start_date", ""),
            "end_date": self.request.GET.get("end_date", ""),
            "states": self.request.GET.getlist("states"),
            "deduplication_key": self.request.GET.get("deduplication_key", ""),
        }

        return context


class ProjectCalendarDetailView(LoginRequiredMixin, ProjectUrlContextMixin, ListView):
    template_name = "projects/project_calendar_detail.html"
    context_object_name = "calendar_events"
    paginate_by = 20

    def get_calendar(self):
        """Get the calendar object, cached for multiple calls"""
        if not hasattr(self, "_calendar"):
            try:
                self._calendar = get_calendar_for_user(user=self.request.user, calendar_object_id=self.kwargs["calendar_object_id"])
            except PermissionDenied:
                self._calendar = None
        return self._calendar

    def get_queryset(self):
        calendar = self.get_calendar()
        if not calendar:
            return []

        # Get calendar events for this calendar, ordered by start time (most recent first)
        return calendar.events.all().order_by("-start_time")

    def get(self, request, object_id, calendar_object_id):
        # Check if calendar exists, if not redirect
        calendar = self.get_calendar()
        if not calendar:
            return redirect("bots:project-calendars", object_id=object_id)

        # Check if project from url is the same as the calendar's project
        if calendar.project.object_id != object_id:
            return redirect("bots:project-calendars", object_id=object_id)

        # Continue with normal ListView processing
        return super().get(request, object_id, calendar_object_id)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        calendar = self.get_calendar()
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])

        # Get webhook delivery attempts for this calendar (from calendar-related webhook subscriptions)
        webhook_delivery_attempts = WebhookDeliveryAttempt.objects.filter(calendar=calendar).select_related("webhook_subscription").order_by("-created_at")

        context.update(self.get_project_context(self.kwargs["object_id"], project))
        context.update(
            {
                "calendar": calendar,
                "CalendarStates": CalendarStates,
                "CalendarPlatform": CalendarPlatform,
                "webhook_delivery_attempts": webhook_delivery_attempts,
                "WebhookDeliveryAttemptStatus": WebhookDeliveryAttemptStatus,
            }
        )

        return context


class ProjectCalendarEventDetailView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id, calendar_object_id, event_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        calendar_event = get_calendar_event_for_user(user=request.user, calendar_event_object_id=event_object_id)

        # Verify the calendar event belongs to the specified calendar
        if calendar_event.calendar.object_id != calendar_object_id:
            return redirect("bots:project-calendar-detail", object_id=object_id, calendar_object_id=calendar_object_id)

        # Check if project from url is the same as the calendar's project
        if calendar_event.calendar.project.object_id != object_id:
            return redirect("bots:project-calendar-detail", object_id=object_id, calendar_object_id=calendar_object_id)

        # Get any bots that were created for this calendar event
        bots_for_event = Bot.objects.filter(calendar_event=calendar_event).order_by("-created_at")

        context = self.get_project_context(object_id, project)
        context.update(
            {
                "calendar": calendar_event.calendar,
                "calendar_event": calendar_event,
                "bots_for_event": bots_for_event,
                "CalendarStates": CalendarStates,
                "CalendarPlatform": CalendarPlatform,
                "BotStates": BotStates,
            }
        )

        return render(request, "projects/project_calendar_event_detail.html", context)


class ProjectBotDetailView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id, bot_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        try:
            bot = (
                Bot.objects.select_related()
                .prefetch_related(
                    "bot_events__debug_screenshots",
                )
                .get(object_id=bot_object_id, project=project)
            )
        except Bot.DoesNotExist:
            # Redirect to bots list if bot not found
            return redirect("bots:project-bots", object_id=object_id)

        can_view_recording_content = user_can_view_recording_content(request.user, project)

        # Get webhook delivery attempts for this bot (from both project-level and bot-specific webhook subscriptions)
        webhook_delivery_attempts = WebhookDeliveryAttempt.objects.filter(bot=bot).select_related("webhook_subscription").order_by("-created_at")
        if not can_view_recording_content:
            webhook_delivery_attempts = obfuscate_webhook_delivery_attempts_for_bot_detail_view(webhook_delivery_attempts)

        # Get chat messages for this bot
        chat_messages = ChatMessage.objects.filter(bot=bot).select_related("participant").order_by("created_at")
        if not can_view_recording_content:
            chat_messages = obfuscate_chat_messages_for_bot_detail_view(chat_messages)

        # Get participants and participant events for this bot
        participants = Participant.objects.filter(bot=bot, is_the_bot=False).prefetch_related(models.Prefetch("events", queryset=ParticipantEvent.objects.order_by("timestamp_ms", "id"))).order_by("created_at")

        # Get resource snapshots for this bot
        resource_snapshots = bot.resource_snapshots.all().order_by("created_at")

        # Calculate maximum values from resource snapshots
        max_ram_usage = 0
        max_cpu_usage = 0
        max_db_connection_count = 0
        max_redis_connection_count = 0
        network_stats = None
        public_ip = None
        if resource_snapshots.exists():
            for snapshot in resource_snapshots:
                data = snapshot.data
                if public_ip is None:
                    public_ip = data.get("public_ip")
                ram_usage = data.get("ram_usage_megabytes") or 0
                cpu_usage = data.get("cpu_usage_millicores") or 0
                db_connection_count = data.get("db_connection_count") or 0
                redis_connection_count = data.get("redis_connection_count") or 0

                if ram_usage > max_ram_usage:
                    max_ram_usage = ram_usage
                if cpu_usage > max_cpu_usage:
                    max_cpu_usage = cpu_usage
                if db_connection_count > max_db_connection_count:
                    max_db_connection_count = db_connection_count
                if redis_connection_count > max_redis_connection_count:
                    max_redis_connection_count = redis_connection_count

                network = data.get("network")
                if network:
                    if network_stats is None:
                        network_stats = {
                            "max_rx_bytes_per_sec": 0,
                            "max_tx_bytes_per_sec": 0,
                            "max_rx_packets_per_sec": 0,
                            "max_tx_packets_per_sec": 0,
                            "total_rx_dropped": 0,
                            "total_tx_dropped": 0,
                            "total_rx_errors": 0,
                            "total_tx_errors": 0,
                        }
                    network_stats["max_rx_bytes_per_sec"] = max(network_stats["max_rx_bytes_per_sec"], network.get("rx_bytes_per_sec") or 0)
                    network_stats["max_tx_bytes_per_sec"] = max(network_stats["max_tx_bytes_per_sec"], network.get("tx_bytes_per_sec") or 0)
                    network_stats["max_rx_packets_per_sec"] = max(network_stats["max_rx_packets_per_sec"], network.get("rx_packets_per_sec") or 0)
                    network_stats["max_tx_packets_per_sec"] = max(network_stats["max_tx_packets_per_sec"], network.get("tx_packets_per_sec") or 0)
                    network_stats["total_rx_dropped"] += network.get("rx_dropped_delta") or 0
                    network_stats["total_tx_dropped"] += network.get("tx_dropped_delta") or 0
                    network_stats["total_rx_errors"] += network.get("rx_errors_delta") or 0
                    network_stats["total_tx_errors"] += network.get("tx_errors_delta") or 0

        context = self.get_project_context(object_id, project)
        context.update(
            {
                "bot": bot,
                "BotStates": BotStates,
                "SessionTypes": SessionTypes,
                "webhook_delivery_attempts": webhook_delivery_attempts,
                "chat_messages": chat_messages,
                "participants": participants,
                "ParticipantEventTypes": ParticipantEventTypes,
                "WebhookDeliveryAttemptStatus": WebhookDeliveryAttemptStatus,
                "credits_consumed": -sum([t.credits_delta() for t in bot.credit_transactions.all()]) if bot.credit_transactions.exists() else None,
                "resource_snapshots": resource_snapshots,
                "max_ram_usage": max_ram_usage,
                "max_cpu_usage": max_cpu_usage,
                "max_db_connection_count": max_db_connection_count,
                "max_redis_connection_count": max_redis_connection_count,
                "network_stats": network_stats,
                "public_ip": public_ip,
            }
        )

        return render(request, "projects/project_bot_detail.html", context)


class ProjectBotRecordingsView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id, bot_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        try:
            bot = (
                Bot.objects.select_related()
                .prefetch_related(
                    models.Prefetch(
                        "recordings",
                        queryset=Recording.objects.prefetch_related(
                            models.Prefetch(
                                "utterances",
                                queryset=Utterance.objects.select_related("participant"),
                            ),
                        ),
                    ),
                )
                .get(object_id=bot_object_id, project=project)
            )
        except Bot.DoesNotExist:
            # Redirect to bots list if bot not found
            return redirect("bots:project-bots", object_id=object_id)

        can_view_recording_content = user_can_view_recording_content(request.user, project)
        recordings = generate_recordings_json_for_bot_detail_view(bot)
        if not can_view_recording_content:
            recordings = obfuscate_recordings_json_for_bot_detail_view(recordings)

        context = {
            "RecordingStates": RecordingStates,
            "RecordingTypes": RecordingTypes,
            "RecordingTranscriptionStates": RecordingTranscriptionStates,
            "recordings": recordings,
            "can_view_recording_content": can_view_recording_content,
        }

        return render(request, "projects/partials/project_bot_recordings.html", context)


class ProjectWebhooksView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        # Get or create webhook secret for the project
        webhook_secret, created = WebhookSecret.objects.get_or_create(project=project)

        context = self.get_project_context(object_id, project)
        # Only show project-level webhooks, not bot-level ones
        context["webhooks"] = project.webhook_subscriptions.filter(bot__isnull=True).order_by("-created_at")
        context["webhook_options"] = get_webhook_options_for_project(project)
        context["webhook_secret"] = base64.b64encode(webhook_secret.get_secret()).decode("utf-8")
        context["REQUIRE_HTTPS_WEBHOOKS"] = settings.REQUIRE_HTTPS_WEBHOOKS
        return render(request, "projects/project_webhooks.html", context)


class ProjectProjectView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        context = self.get_project_context(object_id, project)
        # Attach each user's ProjectAccess for this specific project so the template can
        # render the granular permission indicators without extra queries.
        context["users_with_access"] = project.users_with_access().prefetch_related(
            models.Prefetch(
                "project_accesses",
                queryset=ProjectAccess.objects.filter(project=project),
                to_attr="access_for_project",
            )
        )
        context["enable_granular_permissions"] = settings.ENABLE_GRANULAR_PERMISSIONS
        return render(request, "projects/project_project.html", context)


class ProjectTeamView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        # Get all users in the organization with invited_by data and their project access
        users = list(request.user.organization.users.select_related("invited_by").prefetch_related("project_accesses__project").order_by("-is_active", "id"))

        # The API keys each user created, so the edit modal can list the keys a change would delete
        api_keys_by_user = {}
        for row in ApiKey.objects.filter(project__organization=request.user.organization, created_by__isnull=False).order_by("project__name", "name").values("created_by__object_id", "name", "project__object_id", "project__name"):
            api_keys_by_user.setdefault(row["created_by__object_id"], []).append(
                {
                    "name": row["name"],
                    "project_object_id": row["project__object_id"],
                    "project_name": row["project__name"],
                }
            )

        context = self.get_project_context(object_id, project)
        context["users"] = users
        context["api_keys_by_user"] = api_keys_by_user
        # Needed for the checkbox list for choosing which products a user can access
        context["projects"] = request.user.organization.projects.all()
        context["enable_granular_permissions"] = settings.ENABLE_GRANULAR_PERMISSIONS
        return render(request, "projects/project_team.html", context)


class EditUserView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        user_object_id = request.POST.get("user_object_id")
        is_admin = request.POST.get("is_admin") == "true"
        is_active = request.POST.get("is_active") == "true"
        selected_project_ids = request.POST.getlist("project_access")
        can_access_recording_content_project_ids = set(request.POST.getlist("recording_content_access"))
        can_manage_api_key_project_ids = set(request.POST.getlist("api_key_access"))

        if not user_object_id:
            return HttpResponse("User ID is required", status=400)

        # Get the user to be edited
        user_to_edit = get_object_or_404(User, object_id=user_object_id, organization=request.user.organization)

        # Prevent editing yourself
        if user_to_edit.id == request.user.id:
            return HttpResponse("You cannot edit your own account", status=400)

        # Validate project selection for regular users
        if not is_admin and not selected_project_ids:
            return HttpResponse("Please select at least one project for regular users", status=400)

        # Validate that selected projects exist and belong to the organization
        if not is_admin and selected_project_ids:
            valid_projects = Project.objects.filter(object_id__in=selected_project_ids, organization=request.user.organization)
            if len(valid_projects) != len(selected_project_ids):
                return HttpResponse("Invalid project selection", status=400)

        try:
            with transaction.atomic():
                # Update user role
                user_role = UserRole.ADMIN if is_admin else UserRole.REGULAR_USER
                user_to_edit.role = user_role

                # Update user active status
                user_to_edit.is_active = is_active

                user_to_edit.save()

                # Update project access for regular users
                if not is_admin:
                    # Remove all existing project access
                    ProjectAccess.objects.filter(user=user_to_edit).delete()

                    # Add new project access entries
                    for project_id in selected_project_ids:
                        project_obj = Project.objects.get(object_id=project_id, organization=request.user.organization)
                        # When granular permissions are hidden, grant them for every accessible project.
                        can_view_recording_content = project_id in can_access_recording_content_project_ids if settings.ENABLE_GRANULAR_PERMISSIONS else True
                        can_manage_api_keys = project_id in can_manage_api_key_project_ids if settings.ENABLE_GRANULAR_PERMISSIONS else True
                        ProjectAccess.objects.create(
                            project=project_obj,
                            user=user_to_edit,
                            can_view_recording_content=can_view_recording_content,
                            can_manage_api_keys=can_manage_api_keys,
                        )
                else:
                    # If user is now admin, remove all project access entries
                    # since admins have access to all projects
                    ProjectAccess.objects.filter(user=user_to_edit).delete()

                # A user's API keys only survive where the user could still create them: delete them all
                # when the user is disabled, and those in projects where the user can no longer manage API keys
                api_keys_to_delete = ApiKey.objects.filter(created_by=user_to_edit)
                if is_active and is_admin:
                    api_keys_to_delete = api_keys_to_delete.none()
                elif is_active:
                    # The project accesses were rewritten above, so this reflects the new permissions
                    api_key_project_ids = ProjectAccess.objects.filter(user=user_to_edit, can_manage_api_keys=True).values("project_id")
                    api_keys_to_delete = api_keys_to_delete.exclude(project_id__in=api_key_project_ids)
                api_keys_to_delete.delete()

                # Return success response
                return HttpResponse("User updated successfully", status=200)

        except Exception as e:
            logger.error(f"Error updating user: {str(e)}")
            return HttpResponse("An error occurred while updating the user", status=500)


class InviteUserView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        context = self.get_project_context(object_id, project)
        context["enable_granular_permissions"] = settings.ENABLE_GRANULAR_PERMISSIONS
        return render(request, "projects/project_team.html", context)

    def post(self, request, object_id):
        get_project_for_user(user=request.user, project_object_id=object_id)
        email = request.POST.get("email")
        is_admin = request.POST.get("is_admin") == "true"
        selected_project_ids = request.POST.getlist("project_access")
        can_access_recording_content_project_ids = set(request.POST.getlist("recording_content_access"))
        can_manage_api_key_project_ids = set(request.POST.getlist("api_key_access"))

        if not email:
            return HttpResponse("Email is required", status=400)

        # Check if user already exists
        if User.objects.filter(email=email).exists():
            return HttpResponse("A user with this email already exists", status=400)

        # Validate project selection for regular users
        if not is_admin and not selected_project_ids:
            return HttpResponse("Please select at least one project for regular users", status=400)

        # Validate that selected projects exist and belong to the organization
        if not is_admin and selected_project_ids:
            valid_projects = Project.objects.filter(object_id__in=selected_project_ids, organization=request.user.organization)
            if len(valid_projects) != len(selected_project_ids):
                return HttpResponse("Invalid project selection", status=400)

        try:
            with transaction.atomic():
                # Create the user with appropriate role
                user_role = UserRole.ADMIN if is_admin else UserRole.REGULAR_USER
                user = User.objects.create_user(
                    email=email,
                    username=str(uuid.uuid4()),
                    organization=request.user.organization,
                    invited_by=request.user,
                    is_active=True,
                    role=user_role,
                )

                # Create project access entries for regular users
                if not is_admin and selected_project_ids:
                    for project_id in selected_project_ids:
                        project = Project.objects.get(object_id=project_id, organization=request.user.organization)
                        # When granular permissions are hidden, grant them for every accessible project.
                        can_view_recording_content = project_id in can_access_recording_content_project_ids if settings.ENABLE_GRANULAR_PERMISSIONS else True
                        can_manage_api_keys = project_id in can_manage_api_key_project_ids if settings.ENABLE_GRANULAR_PERMISSIONS else True
                        ProjectAccess.objects.create(
                            project=project,
                            user=user,
                            can_view_recording_content=can_view_recording_content,
                            can_manage_api_keys=can_manage_api_keys,
                        )

                # Send verification email
                send_email_confirmation(request, user, email=email)

                # Return success response
                return HttpResponse("Invitation sent successfully", status=200)

        except Exception as e:
            logger.error(f"Error creating invited user: {str(e)}")
            return HttpResponse("An error occurred while sending the invitation", status=500)


class CreateWebhookView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        url = request.POST.get("url")
        triggers = request.POST.getlist("triggers[]")

        # Create webhook subscription using shared function
        try:
            create_webhook_subscription(url, triggers, project, bot=None)
        except ValidationError as e:
            return HttpResponse(e.messages[0], status=400)

        # Get the project's webhook secret for response
        webhook_secret = WebhookSecret.objects.get(project=project)

        return render(
            request,
            "projects/partials/webhook_subscription_created_modal.html",
            {
                "secret": base64.b64encode(webhook_secret.get_secret()).decode("utf-8"),
                "url": url,
                "triggers": triggers,
            },
        )


class DeleteWebhookView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def delete(self, request, object_id, webhook_object_id):
        webhook = get_webhook_subscription_for_user(user=request.user, webhook_subscription_object_id=webhook_object_id)
        webhook.delete()
        context = self.get_project_context(object_id, webhook.project)
        context["webhooks"] = WebhookSubscription.objects.filter(project=webhook.project, bot__isnull=True).order_by("-created_at")
        context["webhook_options"] = get_webhook_options_for_project(webhook.project)
        context["REQUIRE_HTTPS_WEBHOOKS"] = settings.REQUIRE_HTTPS_WEBHOOKS
        return render(request, "projects/project_webhooks.html", context)


class ResendWebhookDeliveryAttemptView(LoginRequiredMixin, View):
    def post(self, request, object_id, idempotency_key):
        # Verify user has access to this project
        get_project_for_user(user=request.user, project_object_id=object_id)

        # Get and verify access to the webhook delivery attempt
        webhook_delivery_attempt = get_webhook_delivery_attempt_for_user(
            user=request.user,
            idempotency_key=idempotency_key,
        )

        # Don't resend if the attempt count is greater than 49
        if webhook_delivery_attempt.attempt_count > 49:
            return HttpResponse(
                '<span class="badge bg-secondary">Attempts exhausted</span>',
                content_type="text/html",
            )

        # Only resend if the attempt is not pending
        if webhook_delivery_attempt.status != WebhookDeliveryAttemptStatus.PENDING:
            # Reset status to pending and queue for redelivery
            webhook_delivery_attempt.status = WebhookDeliveryAttemptStatus.PENDING
            webhook_delivery_attempt.save()

            # Queue the webhook for delivery
            deliver_webhook.delay(webhook_delivery_attempt.id)

        # Return a simple confirmation badge - user can refresh page to see final status
        return HttpResponse(
            '<span class="badge bg-warning">Pending</span>',
            content_type="text/html",
        )


class ProjectUsageView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        interval = request.GET.get("interval", "months")
        measure = request.GET.get("measure", "count")
        platform = request.GET.get("platform", "")
        category_set = request.GET.get("category_set", "default")

        context = self.get_project_context(object_id, project)
        context.update(get_usage_data(project, interval, measure, platform, category_set))
        context["show_category_selector"] = settings.SHOW_CATEGORY_SELECTOR_IN_USAGE_DASHBOARD
        return render(request, "projects/project_usage.html", context)


class ProjectInstanceHealthView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        if not user_can_view_instance_health(request.user):
            raise Http404("Instance health is not available.")

        project = get_project_for_user(user=request.user, project_object_id=object_id)
        context = self.get_project_context(object_id, project)
        context.update(get_instance_health_data(request.GET.get("window", DEFAULT_WINDOW)))
        context["alert_configs"] = get_alert_configs(InstanceHealthAlertsState.load())
        return render(request, "projects/project_instance_health.html", context)

    def post(self, request, object_id):
        if not user_can_view_instance_health(request.user):
            raise Http404("Instance health is not available.")

        project = get_project_for_user(user=request.user, project_object_id=object_id)
        update_alert_settings(InstanceHealthAlertsState.load(), request.POST)

        context = self.get_project_context(object_id, project)
        context["alert_configs"] = get_alert_configs(InstanceHealthAlertsState.load())
        context["alerts_saved"] = True
        return render(request, "projects/partials/instance_health_alerts_form.html", context)


class ProjectBotResourceUsageView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        if not user_can_view_bot_resource_usage(request.user):
            raise Http404("Bot resource usage is not available.")

        project = get_project_for_user(user=request.user, project_object_id=object_id)
        context = self.get_project_context(object_id, project)
        context.update(
            get_bot_resource_usage_data(
                project,
                window=request.GET.get("window", BOT_RESOURCE_USAGE_DEFAULT_WINDOW),
                platform=request.GET.get("platform", ""),
                recording=request.GET.get("recording", ""),
            )
        )
        return render(request, "projects/project_bot_resource_usage.html", context)


class ProjectBillingView(AdminRequiredMixin, ProjectUrlContextMixin, ListView):
    template_name = "projects/project_billing.html"
    context_object_name = "transactions"
    paginate_by = 20

    def get_queryset(self):
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])
        queryset = CreditTransaction.objects.filter(organization=project.organization)

        # Apply transaction type filter if provided. "added" shows only
        # transactions where credits were added (positive delta), "deducted"
        # shows only transactions where credits were deducted (negative delta).
        transaction_type = self.request.GET.get("transaction_type", "").strip()
        if transaction_type == "added":
            queryset = queryset.filter(centicredits_delta__gt=0)
        elif transaction_type == "deducted":
            queryset = queryset.filter(centicredits_delta__lt=0)

        return queryset.order_by("-created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project = get_project_for_user(user=self.request.user, project_object_id=self.kwargs["object_id"])
        context.update(self.get_project_context(self.kwargs["object_id"], project))

        # Add filter parameters to context for maintaining state
        context["filter_params"] = {"transaction_type": self.request.GET.get("transaction_type", "")}

        # Check if organization has a valid payment method
        has_payment_method = False
        if project.organization.autopay_stripe_customer_id:
            try:
                # Retrieve the customer to check for default payment method
                customer = stripe.Customer.retrieve(
                    project.organization.autopay_stripe_customer_id,
                    api_key=os.getenv("STRIPE_SECRET_KEY"),
                )
                # Check if customer has a default payment method
                has_payment_method = customer.invoice_settings.default_payment_method is not None
            except stripe.error.StripeError:
                # If there's an error querying Stripe, assume no payment method
                has_payment_method = False

        context["has_payment_method"] = has_payment_method
        return context


class CheckoutSuccessView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        session_id = request.GET.get("session_id")
        if not session_id:
            return HttpResponse("No session ID provided", status=400)

        # Retrieve the session details
        try:
            checkout_session = stripe.checkout.Session.retrieve(session_id, api_key=os.getenv("STRIPE_SECRET_KEY"))
        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error retrieving checkout session {session_id} (error_id={error_id}): {e}")
            return HttpResponse(f"Error retrieving session details. Error ID: {error_id}", status=400)

        # Only credit after Stripe confirms payment. "paid" covers successful card
        # payments; "no_payment_required" covers zero-amount / already-settled sessions.
        if checkout_session.payment_status not in ("paid", "no_payment_required"):
            return HttpResponse(
                f"Checkout session is not paid (payment_status={checkout_session.payment_status}). Credits will not be added.",
                status=400,
            )

        process_checkout_session_completed(checkout_session)

        return redirect(reverse("bots:project-billing", kwargs={"object_id": project.object_id}))


class CreateCheckoutSessionView(AdminRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        # Get the purchase amount from the form submission
        try:
            purchase_amount = float(request.POST.get("purchase_amount", 50.0))
            if purchase_amount < 1:
                purchase_amount = 1.0
        except (ValueError, TypeError):
            purchase_amount = 50.0  # Default fallback

        credit_amount = credit_amount_for_purchase_amount_dollars(purchase_amount)

        # Convert purchase amount to cents for Stripe
        unit_amount = int(purchase_amount * 100)  # in cents

        if unit_amount > 1000000:  # $10000 limit
            return HttpResponse("The maximum purchase amount is $10000.", status=400)

        # Create checkout session
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "product_data": {
                            "name": f"{credit_amount} Attendee Credits",
                            "description": f"Purchase {credit_amount} Attendee credits for your account",
                        },
                        "unit_amount": unit_amount,
                    },
                    "quantity": 1,
                }
            ],
            mode="payment",
            success_url=request.build_absolute_uri(reverse("bots:checkout-success", kwargs={"object_id": object_id})) + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=request.build_absolute_uri(reverse("bots:project-billing", kwargs={"object_id": object_id})),
            metadata={
                "organization_id": str(project.organization.id),
                "user_id": str(request.user.id),
                "credit_amount": str(credit_amount),
            },
            api_key=os.getenv("STRIPE_SECRET_KEY"),
        )

        # Redirect directly to the Stripe checkout page
        return redirect(checkout_session.url)


class CreateBotView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        try:
            project = get_project_for_user(user=request.user, project_object_id=object_id)

            data = {
                "meeting_url": request.POST.get("meeting_url"),
                "bot_name": request.POST.get("bot_name") or "Meeting Bot",
            }

            bot, error = create_bot(data=data, source=BotCreationSource.DASHBOARD, project=project)
            if error:
                return HttpResponse(json.dumps(error), status=400)

            # If this is a scheduled bot, we don't want to launch it yet.
            if bot.state == BotStates.JOINING:
                launch_adhoc_bot_from_view(bot)

            return HttpResponse("ok", status=200)
        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error creating bot (error_id={error_id}): {e}")
            return HttpResponse(f"Error creating bot. Error ID: {error_id}", status=400)


class CreateProjectView(AdminRequiredMixin, View):
    def post(self, request):
        name = request.POST.get("name")

        if not name:
            return HttpResponse("Project name is required", status=400)

        if len(name) > 100:
            return HttpResponse("Project name must be less than 100 characters", status=400)

        # Create a new project for the user's organization
        project = Project.objects.create(name=name, organization=request.user.organization)

        # Redirect to the new project's dashboard
        return redirect("bots:project-dashboard", object_id=project.object_id)


class EditProjectView(AdminRequiredMixin, View):
    def put(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)

        # Parse the request body properly for PUT requests
        put_data = QueryDict(request.body)
        name = put_data.get("name")

        if not name:
            return HttpResponse("Project name is required", status=400)

        if len(name) > 100:
            return HttpResponse("Project name must be less than 100 characters", status=400)

        # Update the project name
        project.name = name
        project.save()

        return HttpResponse("ok", status=200)


class ProjectAutopayStripePortalView(AdminRequiredMixin, View):
    def post(self, request, object_id):
        """Create or update Stripe customer and redirect to billing portal for payment method setup."""
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        organization = project.organization

        try:
            # Check if organization already has a Stripe customer
            if not organization.autopay_stripe_customer_id:
                # Create a new Stripe customer
                customer = stripe.Customer.create(
                    email=request.user.email,
                    name=organization.name,
                    metadata={
                        "organization_id": str(organization.id),
                        "user_id": str(request.user.id),
                    },
                    api_key=os.getenv("STRIPE_SECRET_KEY"),
                )

                # Save the customer ID to the organization
                organization.autopay_stripe_customer_id = customer.id
                organization.save()

            # Check if customer already has a default payment method
            customer = stripe.Customer.retrieve(
                organization.autopay_stripe_customer_id,
                api_key=os.getenv("STRIPE_SECRET_KEY"),
            )
            has_default_payment_method = customer.invoice_settings.default_payment_method is not None

            # Create billing portal session with conditional flow_data
            session_params = {
                "customer": organization.autopay_stripe_customer_id,
                "return_url": request.build_absolute_uri(reverse("projects:project-billing", args=[project.object_id])),
                "api_key": os.getenv("STRIPE_SECRET_KEY"),
            }

            # Only add flow_data if customer doesn't have a default payment method
            if not has_default_payment_method:
                session_params["flow_data"] = {"type": "payment_method_update"}

            session = stripe.billing_portal.Session.create(**session_params)

            # Redirect to the billing portal
            return redirect(session.url)

        except stripe.error.StripeError as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error setting up payment method (error_id={error_id}): {e}")
            return HttpResponse(f"Error setting up payment method. Error ID: {error_id}", status=400)
        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"An error occurred setting up payment method (error_id={error_id}): {e}")
            return HttpResponse(f"An error occurred. Error ID: {error_id}", status=500)


class ProjectAutopayView(AdminRequiredMixin, View):
    def patch(self, request, object_id):
        """Update autopay settings for the organization."""
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        organization = project.organization

        try:
            # Parse JSON body
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponse("Invalid JSON", status=400)

        # Validate and update autopay_enabled
        if "autopay_enabled" in data:
            autopay_enabled = data["autopay_enabled"]
            if not isinstance(autopay_enabled, bool):
                return HttpResponse("autopay_enabled must be a boolean", status=400)
            organization.autopay_enabled = autopay_enabled

        # Validate and update autopay_threshold_centricredits
        if "autopay_threshold_credits" in data:
            threshold_credits = data["autopay_threshold_credits"]
            if not isinstance(threshold_credits, (int, float)) or threshold_credits <= 0:
                return HttpResponse("Credit threshold must be a positive number", status=400)
            if threshold_credits > 10000:
                return HttpResponse("Credit threshold cannot exceed 10,000 credits", status=400)
            # Convert credits to centicredits
            organization.autopay_threshold_centricredits = int(threshold_credits * 100)

        # Validate and update autopay_amount_to_purchase_cents
        if "autopay_amount_dollars" in data:
            amount_dollars = data["autopay_amount_dollars"]
            if not isinstance(amount_dollars, (int, float)) or amount_dollars <= 0:
                return HttpResponse("Purchase amount must be a positive number", status=400)
            if amount_dollars < 10:
                return HttpResponse("Purchase amount must be at least $10", status=400)
            if amount_dollars > 10000:
                return HttpResponse("Purchase amount cannot exceed $10,000", status=400)
            # Convert dollars to cents
            organization.autopay_amount_to_purchase_cents = int(amount_dollars * 100)

        try:
            organization.save()
            return HttpResponse("Autopay settings updated successfully", status=200)
        except Exception as e:
            logger.error(f"Error saving autopay settings: {e}")
            return HttpResponse("Error saving autopay settings", status=500)


class ProjectBotLoginGroupsView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def get(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        context = self.get_project_context(object_id, project)
        context.update(get_bot_login_group_context(project))
        return render(request, "projects/project_bot_logins.html", context)


class CreateBotLoginGroupView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        try:
            platform = request.POST.get("platform")
            name = request.POST.get("name")
            if not platform or not name:
                return HttpResponse("Missing required fields: platform and name are required", status=400)
            if platform not in BotLoginPlatform.values:
                return HttpResponse("Invalid platform", status=400)
            if not BotLoginGroup.is_valid_name(name):
                return HttpResponse("Name can only contain alphanumeric characters, spaces, or underscores", status=400)
            if BotLoginGroup.objects.filter(project=project, platform=platform, name=name).exists():
                return HttpResponse("A login group for this platform with this name already exists", status=400)

            BotLoginGroup.objects.create(project=project, platform=platform, name=name)

            context = self.get_project_context(object_id, project)
            context.update(get_bot_login_group_context(project))
            return render_bot_login_groups_partial(request, platform, context)

        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error creating bot login group (error_id={error_id}): {e}")
            return HttpResponse(f"Error creating bot login group. Error ID: {error_id}", status=400)


class EditBotLoginGroupView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id, bot_login_group_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        bot_login_group = get_bot_login_group_for_user(project=project, user=request.user, bot_login_group_object_id=bot_login_group_object_id)

        try:
            name = request.POST.get("name")
            if not name:
                return HttpResponse("Missing required field: name is required", status=400)
            if not BotLoginGroup.is_valid_name(name):
                return HttpResponse("Name can only contain alphanumeric characters, spaces, or underscores", status=400)

            if (
                BotLoginGroup.objects.filter(
                    project=project,
                    platform=bot_login_group.platform,
                    name=name,
                )
                .exclude(id=bot_login_group.id)
                .exists()
            ):
                return HttpResponse("A login group with this name already exists", status=400)

            bot_login_group.name = name
            bot_login_group.save(update_fields=["name"])

            context = self.get_project_context(object_id, project)
            context.update(get_bot_login_group_context(project))
            return render_bot_login_groups_partial(request, bot_login_group.platform, context)
        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error editing bot login group (error_id={error_id}): {e}")
            return HttpResponse(f"Error editing bot login group. Error ID: {error_id}", status=400)


class DeleteBotLoginGroupView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id, bot_login_group_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        bot_login_group = get_bot_login_group_for_user(project=project, user=request.user, bot_login_group_object_id=bot_login_group_object_id)
        platform = bot_login_group.platform
        bot_login_group.delete()
        context = self.get_project_context(object_id, project)
        context.update(get_bot_login_group_context(project))
        return render_bot_login_groups_partial(request, platform, context)


class CreateGoogleMeetBotLoginView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        bot_login_group_object_id = request.POST.get("bot_login_group_object_id")
        google_meet_bot_login_group = get_bot_login_group_for_user(project=project, user=request.user, bot_login_group_object_id=bot_login_group_object_id)

        try:
            if google_meet_bot_login_group.platform != BotLoginPlatform.GOOGLE_MEET:
                return HttpResponse("Invalid Google Meet bot login group", status=400)

            # Extract fields from request
            workspace_domain = request.POST.get("workspace_domain", "").strip()
            email = request.POST.get("email", "").strip()
            private_key = request.POST.get("private_key", "").strip()
            cert = request.POST.get("cert", "").strip()

            # Validate required fields
            if not all([workspace_domain, email, private_key, cert]):
                return HttpResponse("Missing required fields: workspace_domain, email, private_key, and cert are all required", status=400)

            # Create the GoogleMeet BotLogin
            google_meet_bot_login = BotLogin.objects.create(
                group=google_meet_bot_login_group,
                workspace_domain=workspace_domain,
                email=email,
            )

            # Set the encrypted credentials
            credentials_data = {
                "private_key": private_key,
                "cert": cert,
            }
            google_meet_bot_login.set_credentials(credentials_data)

            context = self.get_project_context(object_id, project)
            context.update(get_bot_login_group_context(project))
            return render_bot_login_groups_partial(request, BotLoginPlatform.GOOGLE_MEET, context)

        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error creating Google Meet bot login (error_id={error_id}): {e}")
            return HttpResponse(f"Error creating Google Meet bot login. Error ID: {error_id}", status=400)


class CreateTeamsBotLoginView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        bot_login_group_object_id = request.POST.get("bot_login_group_object_id")
        teams_bot_login_group = get_bot_login_group_for_user(project=project, user=request.user, bot_login_group_object_id=bot_login_group_object_id)
        try:
            if teams_bot_login_group.platform != BotLoginPlatform.TEAMS:
                return HttpResponse("Invalid Teams bot login group", status=400)

            # Extract fields from request
            email = request.POST.get("email", "").strip()
            password = request.POST.get("password", "").strip()

            if not email or not password:
                return HttpResponse("Missing required fields: email and password are required", status=400)

            # Create the Teams BotLogin
            teams_bot_login = BotLogin.objects.create(
                group=teams_bot_login_group,
                email=email,
            )

            # Set the encrypted credentials
            credentials_data = {
                "password": password,
            }
            teams_bot_login.set_credentials(credentials_data)

            context = self.get_project_context(object_id, project)
            context.update(get_bot_login_group_context(project))
            return render_bot_login_groups_partial(request, BotLoginPlatform.TEAMS, context)

        except Exception as e:
            error_id = str(uuid.uuid4())
            logger.error(f"Error creating Teams bot login (error_id={error_id}): {e}")
            return HttpResponse(f"Error creating Teams bot login. Error ID: {error_id}", status=400)


class DeleteBotLoginView(LoginRequiredMixin, ProjectUrlContextMixin, View):
    def post(self, request, object_id, bot_login_object_id):
        project = get_project_for_user(user=request.user, project_object_id=object_id)
        bot_login = get_bot_login_for_user(project=project, user=request.user, bot_login_object_id=bot_login_object_id)
        if bot_login.group.project_id != project.id:
            return HttpResponse("Bot login does not belong to this project", status=404)
        platform = bot_login.group.platform
        bot_login.delete()
        context = self.get_project_context(object_id, project)
        context.update(get_bot_login_group_context(project))
        return render_bot_login_groups_partial(request, platform, context)
