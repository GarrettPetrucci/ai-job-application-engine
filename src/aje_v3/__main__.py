"""Launch the V3 dashboard with a synthetic, disposable workspace."""
from argparse import ArgumentParser
import webbrowser

from .offline import OfflineNetwork
from .runtime import Demo


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--no-open", action="store_true", help="Print the loopback dashboard URL without opening it.")
    parser.add_argument("--headless-forms", action="store_true", help="Use headless Chrome for integration checks.")
    options = parser.parse_args()
    with Demo(headless=options.headless_forms, network=OfflineNetwork()) as demo:
        url = demo.dashboard.launch_url
        print(f"V3 synthetic dashboard: {url}", flush=True)
        print("Use Start Search. Review prepared forms in Chrome. Ctrl+C closes the disposable demo.", flush=True)
        if not options.no_open:
            webbrowser.open(url)
        try:
            while not demo.dashboard.closing.wait(.25) and not demo.workflow.stopping:
                pass
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
