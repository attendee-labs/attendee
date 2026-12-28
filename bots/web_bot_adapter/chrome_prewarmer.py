"""
Prewarms Chrome in a bot runner while it waits to be assigned a bot.

A bot runner that knows which platform its next bot will be on can start the virtual display and Chrome ahead of
time, and load the platform's web client a few times, so that its HTTP cache and V8 code cache are warm. When the
bot starts, the adapter takes over the prewarmed Chrome instead of launching a new one, but only if it would have
launched Chrome with exactly the same options and Chrome policies. Otherwise the prewarmed Chrome is thrown away and
the adapter launches Chrome as usual.

Before the bot gets the prewarmed Chrome, the tabs used for prewarming are closed and cookies and site storage are
cleared, so the bot starts from a blank tab as a new visitor; only the caches carry over.
"""

import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass

from django.conf import settings
from pyvirtualdisplay import Display
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By

logger = logging.getLogger(__name__)

WEB_BOT_DISPLAY_SIZE = (1930, 1090)
CHROME_POLICIES_SYMLINK_PATH = "/etc/opt/chrome/policies/managed/attendee-chrome-policies.json"
CHROME_POLICIES_FILE_PATH = "/tmp/attendee-chrome-policies.json"

# Site storage cleared before a bot takes over a prewarmed Chrome. The HTTP cache, the V8 code cache,
# service workers and CacheStorage are kept, since they hold the platform's web client.
STORAGE_TYPES_TO_CLEAR = "cookies,local_storage,indexeddb,websql,file_systems,shared_storage,storage_buckets"


def build_web_bot_chrome_options(*, video_frame_size: tuple[int, int], disable_gpu: bool, websocket_host: str | None) -> webdriver.ChromeOptions:
    options = webdriver.ChromeOptions()

    options.add_argument("--autoplay-policy=no-user-gesture-required")
    options.add_argument("--use-fake-device-for-media-stream")
    options.add_argument("--use-fake-ui-for-media-stream")
    options.add_argument(f"--window-size={video_frame_size[0]},{video_frame_size[1]}")
    options.add_argument("--start-fullscreen")
    # options.add_argument('--headless=new')
    if disable_gpu:
        options.add_argument("--disable-gpu")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-application-cache")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-features=LocalNetworkAccessChecks")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])

    if os.getenv("ENABLE_CHROME_SANDBOX", "false").lower() != "true":
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-setuid-sandbox")
        logger.info("Chrome sandboxing is disabled")
    else:
        logger.info("Chrome sandboxing is enabled")

    prefs = {
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
    }
    options.add_experimental_option("prefs", prefs)

    if settings.MONITOR_DOMAIN_ALLOWLIST_IN_CHROME:
        options.set_capability("webSocketUrl", True)

    if websocket_host:
        options.add_argument(f"--host-resolver-rules=MAP localhost {websocket_host}")

    return options


def write_chrome_policies_file(policy: dict):
    # If the symlink doesn't exist, we are not running in the docker container
    if not os.path.islink(CHROME_POLICIES_SYMLINK_PATH):
        logger.warning("Attendee chrome policy file symlink does not exist, skipping writing chrome policies.")
        return
    with open(CHROME_POLICIES_FILE_PATH, "w") as f:
        json.dump(policy, f, indent=2)
    logger.info("Chrome policy file written to %s: %s", CHROME_POLICIES_FILE_PATH, policy)


def launch_chrome(options: webdriver.ChromeOptions) -> webdriver.Chrome:
    chrome_timezone = os.getenv("CHROME_TIMEZONE")
    if chrome_timezone:
        logger.info(f"Setting Chrome timezone to {chrome_timezone}")
    service = Service(
        executable_path="/usr/local/bin/chromedriver",
        env={**os.environ, "TZ": chrome_timezone} if chrome_timezone else None,
    )
    return webdriver.Chrome(options=options, service=service)


def chrome_launch_signature(options: webdriver.ChromeOptions, policies: dict) -> str:
    """Everything that a launched Chrome can't change later. A prewarmed Chrome is only used if this matches."""
    return json.dumps({"capabilities": options.to_capabilities(), "policies": policies}, sort_keys=True, default=str)


@dataclass(frozen=True)
class ChromePrewarmConfig:
    platform: str
    options: webdriver.ChromeOptions
    policies: dict
    # A page of the platform's web client that loads what joining a real meeting loads
    warm_url: str
    # Present once warm_url has loaded far enough
    warm_ready_css_selector: str
    num_initial_warm_loads: int = 2
    # Reload warm_url this often while idle, so the caches follow new releases of the web client
    refresh_interval_seconds: float = 30 * 60
    warm_load_timeout_seconds: float = 45


class ChromePrewarmer:
    def __init__(self, config: ChromePrewarmConfig):
        self.config = config
        self.launch_signature = chrome_launch_signature(config.options, config.policies)
        self.display = None
        self.driver = None
        self.origins_seen = set()
        self._stop_event = threading.Event()
        self._thread = None

    def start(self):
        # The display is started synchronously, so that a bot that starts right away finds DISPLAY already set
        # instead of starting a second display.
        if os.environ.get("DISPLAY") is None:
            self.display = Display(visible=0, size=WEB_BOT_DISPLAY_SIZE, use_xauth=True)
            self.display.start()
            logger.info("Chrome prewarmer started display %s", self.display.new_display_var)
        self._thread = threading.Thread(target=self._run, name="chrome-prewarmer", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            started_at = time.monotonic()
            write_chrome_policies_file(self.config.policies)
            driver = launch_chrome(self.config.options)
            self.driver = driver
            logger.info("Chrome prewarmer launched Chrome in %.2fs", time.monotonic() - started_at)

            for _ in range(self.config.num_initial_warm_loads):
                self._warm_load(driver)
            while not self._stop_event.wait(self.config.refresh_interval_seconds):
                self._warm_load(driver)
        except Exception:
            logger.exception("Chrome prewarmer failed")

    def _warm_load(self, driver):
        if self._stop_event.is_set():
            return
        started_at = time.monotonic()
        driver.get(self.config.warm_url)
        while not self._stop_event.is_set():
            if driver.find_elements(By.CSS_SELECTOR, self.config.warm_ready_css_selector):
                break
            if time.monotonic() - started_at > self.config.warm_load_timeout_seconds:
                logger.warning("Chrome prewarmer gave up waiting for %s after %ss", self.config.warm_ready_css_selector, self.config.warm_load_timeout_seconds)
                break
            time.sleep(0.1)
        else:
            logger.info("Chrome prewarmer was stopped during a warm load")
            return

        self.origins_seen.update(driver.execute_script("return [location.origin, ...performance.getEntriesByType('resource').map((e) => new URL(e.name).origin)];"))
        driver.get("about:blank")
        logger.info("Chrome prewarmer loaded %s in %.2fs", self.config.warm_url, time.monotonic() - started_at)

    def _stop_thread(self) -> bool:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                logger.warning("Chrome prewarmer thread did not stop within 15s")
                return False
        return True

    def take_driver(self, *, platform: str | None, options: webdriver.ChromeOptions, policies: dict) -> webdriver.Chrome | None:
        """Stops prewarming and returns the prewarmed Chrome, reset for a bot, or None if it can't be used."""
        if not self._stop_thread():
            self.quit_driver()
            return None
        if self.driver is None:
            logger.info("Chrome prewarmer has no Chrome to hand over")
            return None
        if platform != self.config.platform:
            logger.info("Not using Chrome prewarmed for %s for a %s bot", self.config.platform, platform)
            self.quit_driver()
            return None
        if chrome_launch_signature(options, policies) != self.launch_signature:
            logger.info(
                "Not using prewarmed Chrome because the bot needs different launch options. Prewarmed: %s Bot: %s",
                self.launch_signature,
                chrome_launch_signature(options, policies),
            )
            self.quit_driver()
            return None

        try:
            self._reset_browser_state()
        except Exception:
            logger.exception("Error resetting prewarmed Chrome, not using it")
            self.quit_driver()
            return None

        driver = self.driver
        self.driver = None
        return driver

    def _reset_browser_state(self):
        driver = self.driver
        # A new tab has no navigation history or sessionStorage from prewarming
        prewarm_window_handles = driver.window_handles
        driver.switch_to.new_window("tab")
        bot_window_handle = driver.current_window_handle
        for handle in prewarm_window_handles:
            driver.switch_to.window(handle)
            driver.close()
        driver.switch_to.window(bot_window_handle)

        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        for origin in sorted(self.origins_seen):
            if origin.startswith("http"):
                driver.execute_cdp_cmd("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": STORAGE_TYPES_TO_CLEAR})
        logger.info("Reset prewarmed Chrome: closed %s prewarm tab(s), cleared cookies and site storage for %s origin(s)", len(prewarm_window_handles), len(self.origins_seen))

    def quit_driver(self):
        driver = self.driver
        self.driver = None
        if driver is None:
            return
        user_data_dir = None
        try:
            user_data_dir = driver.capabilities.get("chrome", {}).get("userDataDir")
        except Exception:
            pass
        quit_thread = threading.Thread(target=driver.quit, daemon=True)
        quit_thread.start()
        quit_thread.join(timeout=10)
        if quit_thread.is_alive() and user_data_dir:
            logger.warning("Prewarmed Chrome did not quit within 10s, killing it")
            subprocess.run(["pkill", "-9", "-f", user_data_dir], timeout=5)

    def shutdown(self):
        """Quits the prewarmed Chrome and stops the display, for when no bot is going to use them."""
        self._stop_thread()
        self.quit_driver()
        if self.display:
            self.display.stop()
            self.display = None


# A bot runner runs a single bot, so there is at most one prewarmer per process
_chrome_prewarmer: ChromePrewarmer | None = None


def start_chrome_prewarmer(config: ChromePrewarmConfig) -> ChromePrewarmer:
    global _chrome_prewarmer
    if _chrome_prewarmer is not None:
        raise RuntimeError("A Chrome prewarmer was already started in this process")
    _chrome_prewarmer = ChromePrewarmer(config)
    _chrome_prewarmer.start()
    return _chrome_prewarmer


def take_prewarmed_chrome_driver(*, platform: str | None, options: webdriver.ChromeOptions, policies: dict) -> webdriver.Chrome | None:
    """Returns the prewarmed Chrome if there is one and it matches. Only the first call can get it."""
    global _chrome_prewarmer
    prewarmer = _chrome_prewarmer
    _chrome_prewarmer = None
    if prewarmer is None:
        return None
    return prewarmer.take_driver(platform=platform, options=options, policies=policies)


def shutdown_chrome_prewarmer():
    global _chrome_prewarmer
    prewarmer = _chrome_prewarmer
    _chrome_prewarmer = None
    if prewarmer is not None:
        prewarmer.shutdown()
