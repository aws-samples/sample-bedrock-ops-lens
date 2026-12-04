#!/usr/bin/env python3
"""Check config.yaml before anything is deployed.

deploy.sh runs this first, before its first AWS call. config.yaml is baked into
the Lambda image, so a value that cannot work used to surface only after a full
deployment, as a dashboard with billed spend and no usage. This reads the file
exactly as written (environment overrides are ignored) and stops the deployment
with the line to change.

Exit status: 0 = usable (warnings may be printed), 2 = must be corrected.

    scripts/check-config.py config.yaml
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: check-config.py <config.yaml>", file=sys.stderr)
        return 2
    path = Path(argv[1])
    try:
        from ingestion.config import check_file, load_config
    except ImportError:
        print("ERROR: reading config.yaml needs PyYAML in this Python "
              "(pip install pyyaml). Nothing was created.", file=sys.stderr)
        return 2

    errors, warnings = check_file(path)
    for warning in warnings:
        print(f"    WARNING: {warning}")
    if errors:
        print(f"ERROR: {path.name} has settings that cannot work. Nothing was created.",
              file=sys.stderr)
        for error in errors:
            first, *rest = error.splitlines()
            print(f"       - {first}", file=sys.stderr)
            for line in rest:
                print(f"         {line}", file=sys.stderr)
        return 2

    cfg = load_config(path, env={})
    regions = cfg.monitored_regions
    if regions.preset == "all":
        shown = "every enabled Region (discovered at run time)"
    else:
        shown = ", ".join(cfg.resolved_regions())
    print(f"    config.yaml: ok. Collecting from: {shown} (preset: {regions.preset})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
