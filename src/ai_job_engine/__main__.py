"""Run the fixture report or serve its loopback-only review pages."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .demo import run_demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="Replay fixtures and print the run summary.")
    server = commands.add_parser("serve", help="Open the synthetic report at 127.0.0.1.")
    server.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="aje-fixture-") as folder:
        result = run_demo(Path(folder) / "runtime")
        if args.command == "demo":
            summary = {**result["intake"], "validation": result["package"]["outcome"],
                       "unsupported_claim": result["package"]["rejected_outcome"],
                       "document_count": len(result["package"]["documents"]), "network_requests": result["network_requests"]}
            print(json.dumps(summary, indent=2))
        else:
            from .review import serve
            serve(result, args.port)


if __name__ == "__main__":
    main()
