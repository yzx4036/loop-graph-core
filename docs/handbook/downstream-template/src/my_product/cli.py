from __future__ import annotations

import argparse
import json

from .graph import build_graph


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="my-product")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="运行一次")
    run_p.add_argument("--topic", required=True)
    args = parser.parse_args(argv)

    if args.command == "run":
        result = build_graph().invoke({"topic": args.topic})
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
