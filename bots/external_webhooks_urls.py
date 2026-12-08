from django.urls import path

from . import external_webhooks_views

app_name = "external_webhooks"

urlpatterns = [
    path(
        "stripe",
        external_webhooks_views.ExternalWebhookStripeView.as_view(),
        name="external-webhook-stripe",
    ),
    path(
        "google_calendar",
        external_webhooks_views.ExternalWebhookGoogleCalendarView.as_view(),
        name="external-webhook-google-calendar",
    ),
    path(
        "microsoft_calendar",
        external_webhooks_views.ExternalWebhookMicrosoftCalendarView.as_view(),
        name="external-webhook-microsoft-calendar",
    ),
    path(
        "elevenlabs",
        external_webhooks_views.ExternalWebhookElevenLabsView.as_view(),
        name="external-webhook-elevenlabs",
    ),
    path(
        "elevenlabs/projects/<str:object_id>",
        external_webhooks_views.ExternalWebhookElevenLabsProjectView.as_view(),
        name="external-webhook-elevenlabs-project",
    ),
    path(
        "zoom/oauth_apps/<str:object_id>",
        external_webhooks_views.ExternalWebhookZoomOAuthAppView.as_view(),
        name="external-webhook-zoom-oauth-app",
    ),
]
