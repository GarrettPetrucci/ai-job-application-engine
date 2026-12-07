"""Dedicated Chrome contexts that can load only the demonstration's fixture origin."""
from collections import Counter
from time import monotonic
from urllib.parse import urlsplit


def permitted_request(url, method, origin, paths):
    target = urlsplit(url)
    expected = urlsplit(origin)
    return (
        method == "GET" and (target.scheme, target.netloc) == (expected.scheme, expected.netloc)
        and target.path in paths and not target.query and not target.fragment
    )


class PlaywrightEmployerBrowser:
    local = True
    browser_channel = "chrome"
    _preparation_controls = "() => null"

    def __init__(self, origin, paths, acknowledge, *, headless=False):
        self.origin = origin
        self.paths = frozenset(paths)
        self.acknowledge = acknowledge
        self.headless = headless
        self.page = self.context = self.chrome = self.runtime = None
        self.runtime_factory = None
        self.manual_control = self.preparation_release_verified = False
        self.prepared_page_changed = False
        self.pending_submission = None
        self._guarded_frames = {}
        self.blocking_requests = 0
        self.blocked_draft_paths = set()
        self.blocked_request_details = []
        self.adaptive = True

    @property
    def url(self):
        return self.page.url if self.page else ""

    @property
    def live_session_available(self):
        return bool(self.page and not self.page.is_closed() and self.chrome and self.chrome.is_connected())

    def open(self, destination):
        if not permitted_request(destination, "GET", self.origin, self.paths):
            raise ValueError("Expected an allowlisted local fixture form.")
        from playwright.sync_api import sync_playwright
        if self.runtime_factory:
            runtime = self.runtime_factory()
        else:
            from .offline import playwright_startup
            with playwright_startup():
                self.runtime = sync_playwright().start()
            runtime = self.runtime
        self.chrome = runtime.chromium.launch(
            channel=self.browser_channel, headless=self.headless,
            args=["--disable-background-networking", "--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )
        self.context = self.chrome.new_context(service_workers="block", accept_downloads=False)
        self.context.route("**/*", self._route)
        self.context.route_web_socket("**/*", lambda socket: socket.close())
        self.paths = frozenset({urlsplit(destination).path})
        self.page = self.context.new_page()
        self.navigate(destination)

    def _route(self, route):
        request = route.request
        if permitted_request(request.url, request.method, self.origin, self.paths):
            route.continue_()
        else:
            self.blocking_requests += 1
            if len(self.blocked_request_details) < 20:
                self.blocked_request_details.append({"method": request.method, "reason": "Outside fixture allowlist"})
            route.abort("blockedbyclient")

    def navigate(self, url, *, timeout=8000):
        if not permitted_request(url, "GET", self.origin, self.paths):
            raise ValueError("Navigation outside the local fixture is blocked.")
        self.page.goto(url, wait_until="domcontentloaded", timeout=timeout)

    def _require_preparation_control(self):
        if not self.live_session_available or self.manual_control or not permitted_request(
            self.url, "GET", self.origin, self.paths
        ):
            raise ValueError("The engine has no preparation control over this page.")

    def verify_attachment(self, field, path):
        from .adaptive_form import attachment
        return attachment(self, field, path, verify=True)

    def foreground(self):
        if not self.live_session_available:
            raise ValueError("The fixture browser is closed.")
        self.page.bring_to_front()
        return {"focused": not self.headless, "guidance": "Review the same synthetic form in Chrome."}

    def arm_manual_handoff(self, contract, body, claim, *, continuation, attempt_id):
        self._require_preparation_control()
        if continuation or attempt_id or contract["provider"] != "fixture" or contract["post_url"] != self.url:
            raise ValueError("Only the pinned synthetic form can enter manual handoff.")
        self.page.locator("#complete-fixture").evaluate("(button) => button.disabled = false")
        self.pending_submission = {
            "passive": True, "expires": monotonic() + 600, "contract": contract,
            "handoff_page_url": self.url, "stages": [], "traffic_counts": Counter(),
            "phase": "fixture", "claim": claim,
        }
        self.manual_control = self.preparation_release_verified = True

    def human_challenge(self):
        pending = self.pending_submission
        if (pending and not pending.get("consumed") and monotonic() < pending["expires"]
                and self.live_session_available and self.url == pending["handoff_page_url"]
                and self.page.locator("html").get_attribute("data-fixture-completed") == "yes"):
            pending["claim"](pending)
            pending["consumed"] = True
            pending["request_started"] = monotonic()
            pending["stages"].append("Fixture completion observed")
            pending["traffic_counts"]["synthetic_events"] += 1
            self.acknowledge(pending["contract"]["requisition"])
        return {"kind": "NONE"}

    def submission_confirmation(self, attempt_id):
        # The original receipt reconciler supplies authoritative confirmation.
        return False

    def stop_manual_observation(self):
        if not self.live_session_available:
            return
        self.page.locator("#complete-fixture").evaluate("(button) => button.disabled = true")

    def close(self):
        if self.chrome and self.chrome.is_connected():
            self.chrome.close()
        if self.runtime:
            self.runtime.stop()
        self.page = self.context = self.chrome = self.runtime = None
