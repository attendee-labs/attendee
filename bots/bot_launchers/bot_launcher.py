from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LaunchResult:
    """What happened when a launcher tried to start a bot.

    ``details`` holds backend-specific information about the attempt. Its values must be
    JSON-serializable, because they may be attached to a bot event's metadata.
    """

    LAUNCHED = "launched"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"

    outcome: str
    details: dict = field(default_factory=dict)

    @classmethod
    def launched(cls, **details):
        return cls(cls.LAUNCHED, details)

    @classmethod
    def failed(cls, **details):
        return cls(cls.FAILED, details)

    @classmethod
    def outcome_unknown(cls, **details):
        return cls(cls.OUTCOME_UNKNOWN, details)

    @property
    def is_failed(self) -> bool:
        return self.outcome == self.FAILED


class BotTerminationError(Exception):
    """Something found for the bot couldn't be stopped, so it may still be running."""


class BotLauncher(ABC):
    """Starts, inspects and stops the infrastructure that runs a bot.

    The backend is the only source of truth for what is running: launchers find a bot's
    infrastructure from the bot's ID, never from anything stored in the database.
    """

    # The value of LAUNCH_BOT_METHOD that selects this launcher.
    method: str

    # Whether bots launched this way can reserve additional storage.
    supports_additional_storage = False

    # Whether a bot launched this way can be launched again: is_running tells whether it is
    # still running and terminate reliably stops it, so a second copy will not run alongside the first.
    supports_relaunch = False

    supports_relaunch_after_bot_stops_itself = False

    # Whether bots launched this way can save their logs to the dashboard (see SAVE_BOT_LOGS_TO_DASHBOARD).
    # Read when settings load, to set up the log file.
    supports_saving_bot_logs_to_dashboard = False

    # Whether bots launched this way can conserve Redis connections (see CONSERVE_BOT_POD_REDIS_CONNECTIONS).
    # Read when settings load, to configure the Celery broker pool.
    supports_conserving_redis_connections = False

    # Whether the bot shuts down its static file servers after an hour, because its process may outlive it.
    shuts_down_static_file_servers_after_an_hour = True

    def validate_configuration(self) -> None:
        """Raise ImproperlyConfigured if the configuration this launcher needs to launch bots is invalid. Called while
        settings load in processes that launch bots, so that a bad configuration stops them there, rather than failing
        every launch. So it can only use what can be imported then, and read environment variables, not settings."""

    @abstractmethod
    def launch(self, bot, *, allow_bot_runner_pool: bool = True) -> LaunchResult:
        """Start the bot. allow_bot_runner_pool=False forces dedicated infrastructure on backends that have a runner pool."""

    @abstractmethod
    def is_running(self, bot) -> bool:
        """Whether any infrastructure for this bot is still running or shutting down. Has no side effects."""

    @abstractmethod
    def terminate(self, bot, *, graceful: bool = False) -> None:
        """Stop everything found for this bot. Finding nothing is fine.

        Tries to stop everything before raising BotTerminationError if any of it failed, or if the lookup failed.
        graceful=True gives the bot's process time to shut down; otherwise it is stopped immediately.
        """

    def clean_up_finished(self, bot) -> None:
        """Remove what is left of the bot's infrastructure that has finished, so that the bot can be launched again.
        Never stops anything that is still running. Raises BotTerminationError if something couldn't be removed.

        By default there is nothing to remove: only backends where finished infrastructure gets in the way of a new
        launch need to override this.
        """

    def diagnostics(self, bot) -> dict | None:
        """Best-effort, JSON-serializable snapshot of the bot's infrastructure. Never raises."""
        return None

    def webpage_streamer_hostname(self, bot) -> str:
        """Hostname at which the bot reaches its webpage streamer."""
        # By default the streamer runs as a separate docker compose service, addressed by its service name
        return "attendee-webpage-streamer-local"
