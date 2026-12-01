import importlib
from unittest.mock import patch

from celery.signals import worker_shutting_down
from django.conf import settings
from django.test import SimpleTestCase, override_settings

from bots.tasks import run_bot_task


def _handler_is_connected():
    return any(receiver() is run_bot_task.shutting_down_handler for _, receiver in worker_shutting_down.receivers if callable(receiver))


class WorkerShuttingDownHandlerConnectionTest(SimpleTestCase):
    """The handler is connected at import time, so reload the module under each setting combination."""

    def _reload_with_settings(self, bots_run_in_celery_worker, enable_warm_shutdown):
        worker_shutting_down.disconnect(run_bot_task.shutting_down_handler)
        with override_settings(BOTS_RUN_IN_CELERY_WORKER=bots_run_in_celery_worker, ENABLE_CELERY_WORKER_WARM_SHUTDOWN=enable_warm_shutdown):
            importlib.reload(run_bot_task)

    def tearDown(self):
        # Restore the module to the state matching the real settings so other tests are unaffected.
        self._reload_with_settings(settings.BOTS_RUN_IN_CELERY_WORKER, settings.ENABLE_CELERY_WORKER_WARM_SHUTDOWN)

    def test_handler_connected_by_default_when_bots_run_outside_worker(self):
        self._reload_with_settings(bots_run_in_celery_worker=False, enable_warm_shutdown=False)
        self.assertTrue(_handler_is_connected())

    def test_handler_not_connected_when_warm_shutdown_enabled_and_bots_run_outside_worker(self):
        self._reload_with_settings(bots_run_in_celery_worker=False, enable_warm_shutdown=True)
        self.assertFalse(_handler_is_connected())

    def test_handler_connected_when_bots_run_in_worker(self):
        self._reload_with_settings(bots_run_in_celery_worker=True, enable_warm_shutdown=False)
        self.assertTrue(_handler_is_connected())

    def test_handler_connected_when_bots_run_in_worker_even_with_warm_shutdown_enabled(self):
        self._reload_with_settings(bots_run_in_celery_worker=True, enable_warm_shutdown=True)
        self.assertTrue(_handler_is_connected())

    def test_handler_calls_kill_child_processes(self):
        with patch.object(run_bot_task, "kill_child_processes") as mock_kill:
            run_bot_task.shutting_down_handler(sig="SIGTERM", how="Warm", exitcode=0)
        mock_kill.assert_called_once_with()
