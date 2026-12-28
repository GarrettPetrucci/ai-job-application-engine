"""Regenerate docs/screenshots from the synthetic demo (needs installed Google Chrome).

    python capture_screenshots.py
"""
from pathlib import Path
import tempfile
from threading import Thread

from playwright.sync_api import sync_playwright

import demo  # also puts src on the path
from ai_job_engine.dashboard_server import DashboardServer
from ai_job_engine.dashboard_workflow import DashboardWorkflow

OUT = Path(__file__).resolve().parent / 'docs' / 'screenshots'


def walkthrough(browser, server, errors):
    """One open-ended question from unapproved draft to approved answer, on the made-up job."""
    page = browser.new_page(viewport={'width': 1600, 'height': 1000})
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(server.origin + '/#session=' + server.token)
    page.wait_for_timeout(1500)
    page.goto(server.origin + '/#home')
    card = page.locator('.ib-card')
    card.wait_for()
    filed = page.locator('#submitted-count').inner_text()
    if filed != '17':
        raise SystemExit(f'Applied shows 17 but the confirmed receipts panel shows {filed}')
    card.screenshot(path=str(OUT / 'approval-1-draft.png'))
    page.locator('[data-ib="edit"]').click()
    page.locator('.ib-card textarea').fill('I built file validation checks at Northwind Freight. This role needs the '
                                           'same care on a larger platform, and I want to learn that scale.')
    page.wait_for_timeout(800)
    card.screenshot(path=str(OUT / 'approval-2-edit.png'))
    page.locator('.ib-go').click()
    page.get_by_text('Preferred work arrangement?').first.wait_for()
    page.wait_for_timeout(1500)
    card.screenshot(path=str(OUT / 'approval-3-saved.png'))
    print('walkthrough saved; confirmed receipts panel:', filed)
    page.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='job-engine-shots-', ignore_cleanup_errors=True) as home:
        data = demo.Demo(home)
        data.seed()
        workflow = DashboardWorkflow(data.engine, data.owner)
        try:
            with DashboardServer(workflow, 0) as server:
                Thread(target=server.serve_forever, daemon=True).start()
                try:
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(channel='chrome', headless=True)
                        errors = []
                        for name, fragment, width, height, full in (
                                ('home', 'home', 1600, 1000, True),
                                ('home-mobile', 'home', 390, 844, False)):
                            page = browser.new_page(viewport={'width': width, 'height': height})
                            page.on('pageerror', lambda error: errors.append(str(error)))
                            page.goto(server.origin + '/#session=' + server.token)
                            page.wait_for_timeout(1500)
                            page.goto(server.origin + '/#' + fragment)
                            page.wait_for_timeout(4000)
                            page.screenshot(path=str(OUT / f'{name}.png'), full_page=full)
                            print(name, 'saved')
                            page.close()
                        walkthrough(browser, server, errors)
                        browser.close()
                        print('page errors:', errors)
                finally:
                    server.shutdown()
        finally:
            workflow.shutdown()


if __name__ == '__main__':
    main()
