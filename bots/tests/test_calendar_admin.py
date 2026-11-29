from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin
from django.test import TestCase
from django.utils import timezone

from accounts.models import Organization
from bots.admin import CalendarAdmin, CalendarSyncStatusFilter
from bots.models import Calendar, CalendarPlatform, CalendarStates, Project


class CalendarSyncStatusFilterTest(TestCase):
    def setUp(self):
        self.now = timezone.now()
        organization = Organization.objects.create(name="Test Org")
        project = Project.objects.create(name="Test Project", organization=organization)

        def create_calendar(client_id, last_successful_sync_at=None, state=CalendarStates.CONNECTED):
            return Calendar.objects.create(project=project, platform=CalendarPlatform.GOOGLE, client_id=client_id, state=state, last_successful_sync_at=last_successful_sync_at)

        self.recent = create_calendar("recent", self.now - timedelta(minutes=5))
        self.today = create_calendar("today", self.now - timedelta(hours=1))
        self.outdated = create_calendar("outdated", self.now - timedelta(days=1))
        self.never = create_calendar("never")
        self.disconnected = create_calendar("disconnected", self.now - timedelta(minutes=5), state=CalendarStates.DISCONNECTED)
        self.model_admin = CalendarAdmin(Calendar, admin.site)

    def _filter(self, value):
        params = {} if value is None else {"sync_status": [value]}
        calendar_filter = CalendarSyncStatusFilter(None, params, Calendar, self.model_admin)
        with patch("django.utils.timezone.now", return_value=self.now):
            return set(calendar_filter.queryset(None, Calendar.objects.all()))

    def test_each_status_matches_the_sync_status_column(self):
        for calendar in (self.recent, self.today, self.outdated, self.never, self.disconnected):
            with self.subTest(calendar=calendar.client_id), patch("django.utils.timezone.now", return_value=self.now):
                status = self.model_admin.sync_status(calendar)
                (value,) = [value for value, label in CalendarSyncStatusFilter.lookups(None, None, None) if label in status]
                self.assertEqual(self._filter(value), {calendar})

    def test_no_value_returns_all_calendars(self):
        self.assertEqual(self._filter(None), {self.recent, self.today, self.outdated, self.never, self.disconnected})
