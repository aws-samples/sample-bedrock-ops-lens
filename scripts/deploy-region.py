#!/usr/bin/env python3
"""Print the deployment Region from config.yaml, or stop.

deploy.sh and setup-pipeline.sh used `grep '^deploy_region:' | awk '{print $2}'`.
That reads only a value on the same line, so a valid file such as

    deploy_region:
      eu-west-1

validated as eu-west-1 and then deployed to the us-east-1 fallback. Both
scripts now take the Region from this one parser, the same YAML parser the
validator and the Lambda image use. It never guesses: a value it cannot read is
an error that names the DEPLOY_REGION override.

    scripts/deploy-region.py config.yaml      -> eu-west-1

PyYAML is required to read the file. There is no second reader. Earlier
versions had a line-by-line fallback for a Python without PyYAML; four of them
in a row returned a Region for a file YAML reads differently or rejects (the
last one returned us-east-1 for a malformed file). A line reader cannot agree
with a YAML parser without being one, so without PyYAML this script stops and
asks for PyYAML or DEPLOY_REGION. The callers skip it entirely when
DEPLOY_REGION is set.

Exit status: 0 = Region printed (us-east-1 when the key or the file is absent),
2 = the value could not be determined.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

DEFAULT_REGION = "us-east-1"
REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]{1,2}")


class Undetermined(ValueError):
    pass


def region_from_yaml(text: str) -> str:
    """The value YAML itself reads."""
    try:
        import yaml
    except ImportError:
        raise Undetermined(
            "this Python has no PyYAML, which is needed to read config.yaml "
            "(install it with `python3 -m pip install pyyaml`)")
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Undetermined(f"config.yaml is not valid YAML: {getattr(e, 'problem', None) or e}")
    except ValueError as e:
        # PyYAML builds dates and numbers as it loads; an impossible one
        # ("2026-01-00") is a plain ValueError, which used to end in a traceback.
        raise Undetermined(f"config.yaml has a value YAML cannot read: {e}")
    if raw is None:
        return DEFAULT_REGION
    if not isinstance(raw, dict):
        raise Undetermined("config.yaml must be a mapping of settings")
    value = raw.get("deploy_region")
    if value is None:
        return DEFAULT_REGION
    if not isinstance(value, str) or not REGION_RE.fullmatch(value.strip()):
        raise Undetermined(f"deploy_region {value!r} is not an AWS Region name")
    return value.strip()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: deploy-region.py <config.yaml>", file=sys.stderr)
        return 2
    path = Path(argv[1])
    if not path.exists():
        print(DEFAULT_REGION)
        return 0
    try:
        region = region_from_yaml(path.read_text())
    except Undetermined as e:
        print(f"ERROR: cannot determine the deployment Region: {e}.\n"
              "       Correct deploy_region in config.yaml, or set DEPLOY_REGION=<region>.",
              file=sys.stderr)
        return 2
    print(region)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
