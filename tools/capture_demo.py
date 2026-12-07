"""Verify the local review in Chromium and regenerate its synthetic screenshots."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from ai_job_engine.demo import run_demo
from ai_job_engine.review import make_server


def capture(destination, channel):
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="aje-browser-") as folder:
        report = run_demo(Path(folder) / "runtime")
        with make_server(report) as http, sync_playwright() as playwright:
            base = f"http://127.0.0.1:{http.server_port}"
            worker = Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                browser = playwright.chromium.launch(channel=channel)
                context = browser.new_context(viewport={"width": 1300, "height": 820}, device_scale_factor=1)
                external_requests = []
                def local_only(route):
                    if route.request.url.startswith(base + "/"):
                        route.continue_()
                    else:
                        external_requests.append(route.request.url)
                        route.abort()
                context.route("**/*", local_only)
                page = context.new_page()
                page.goto(base + "/", wait_until="networkidle")
                expect(page.get_by_role("heading", name="Pipeline run")).to_be_visible()
                expect(page.get_by_role("row")).to_have_count(4)
                expect(page.get_by_text("Synthetic data · Offline")).to_be_visible()
                page.screenshot(path=destination / "pipeline.png", full_page=True)
                page.get_by_role("link", name="Grounding review", exact=True).click()
                expect(page.get_by_role("heading", name="Grounding review")).to_be_visible()
                expect(page.get_by_text("HARD FAIL")).to_be_visible()
                expect(page.get_by_text("PASS", exact=True)).to_be_visible()
                expect(page.get_by_role("heading", name="Artifact receipt")).to_be_visible()
                page.screenshot(path=destination / "grounding.png", full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("navigation").get_by_role("link", name="Pipeline run").click()
                expect(page.get_by_role("heading", name="Pipeline run")).to_be_visible()
                if page.locator("body").evaluate("(body) => body.scrollWidth > innerWidth"):
                    raise AssertionError("Report overflowed at mobile width.")
                if external_requests:
                    raise AssertionError("The report attempted an external request.")
                context.close()
                browser.close()
            finally:
                http.shutdown()
                worker.join(timeout=5)
    print("Chromium checks passed for pipeline, grounding, and mobile navigation. External requests: 0.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("docs/screenshots"))
    parser.add_argument("--channel", choices=["chrome", "msedge"], default=None,
                        help="Use an installed browser instead of Playwright Chromium.")
    args = parser.parse_args()
    capture(args.out, args.channel)
