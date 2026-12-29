#!/usr/bin/env python3
"""Sandbox entrypoint for the make.fun predicted-perps-week-01 entry.

Copies PREDICTED.json (the bind-by-receipt file produced by bind.py) to
/output/PREDICTED.json, byte for byte. The grader sandbox runs this with
no network and no secrets; nothing else written here is scored. The copy
is deterministic: the output bytes are exactly the source bytes, so the
grader's two runs produce byte-identical output.

The source is looked up at /bot/PREDICTED.json first (where the sandbox
mounts the repository), then next to this file (local runs).

OUTPUT_DIR may override the output directory for local testing only; the
default is /output as the bounty requires.
"""

import os
import sys


def find_source() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in ("/bot/PREDICTED.json", os.path.join(here, "PREDICTED.json")):
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(
        "PREDICTED.json not found at /bot/PREDICTED.json or next to main.py"
    )


def main() -> int:
    source = find_source()
    output_dir = os.environ.get("OUTPUT_DIR", "/output")
    os.makedirs(output_dir, exist_ok=True)
    destination = os.path.join(output_dir, "PREDICTED.json")
    with open(source, "rb") as src:
        data = src.read()
    with open(destination, "wb") as dst:
        dst.write(data)
    # Only the output file gets an explicit mode; never chmod the directory.
    os.chmod(destination, 0o644)
    print(f"copied {source} -> {destination} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
