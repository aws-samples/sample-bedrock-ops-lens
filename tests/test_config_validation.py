"""config.yaml values that looked fine and collected nothing.

A customer wrote `regions: us-east-1`. In YAML that is a string, and iterating a
string yields characters, so every module called `monitoring.u.amazonaws.com`,
`monitoring.s.amazonaws.com`, ... The deployment reported success, Cost Explorer
(which has no Region) ingested normally, and the dashboard showed billed spend
with no usage to attribute it to.

Three related spellings failed in the same quiet way and are pinned here:
`regions: us-east-1, us-west-2`, `preset: us-east-1` (silently collected from
eight default Regions), and an unquoted account ID (a crash, or lost zeros).

Run: .venv/bin/python -m pytest tests/test_config_validation.py -q
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from ingestion import config

ROOT = Path(__file__).resolve().parents[1]


def _load(tmp_path, body: str, env=None):
    path = tmp_path / "config.yaml"
    path.write_text(body)
    return config.load_config(path, env={} if env is None else env)


def _check(tmp_path, body: str):
    path = tmp_path / "config.yaml"
    path.write_text(body)
    return config.check_file(path)


# ---------------------------------------------------------------- the report
def test_a_region_written_as_text_is_one_region_not_nine_letters(tmp_path):
    cfg = _load(tmp_path, "monitored_regions:\n  preset: explicit\n  regions: us-east-1\n")
    assert cfg.resolved_regions() == ["us-east-1"]
    assert config.config_problems(cfg) == ([], [])


@pytest.mark.parametrize("spelling,expected", [
    ("us-east-1, us-west-2", ["us-east-1", "us-west-2"]),
    ("[us-east-1, us-west-2]", ["us-east-1", "us-west-2"]),
    ('["us-east-1,us-west-2"]', ["us-east-1", "us-west-2"]),
    ("\n    - us-east-1\n    - eu-west-1", ["us-east-1", "eu-west-1"]),
])
def test_every_list_spelling_resolves_to_whole_region_names(tmp_path, spelling, expected):
    cfg = _load(tmp_path, f"monitored_regions:\n  preset: explicit\n  regions: {spelling}\n")
    assert cfg.resolved_regions() == expected
    assert all(len(r) > 1 for r in cfg.resolved_regions())


def test_environment_override_still_wins_and_file_check_ignores_it(tmp_path):
    body = "monitored_regions:\n  preset: explicit\n  regions: us-east-1\n"
    env = {"MONITORED_REGIONS_PRESET": "explicit", "MONITORED_REGIONS_LIST": "eu-west-1,eu-west-2"}
    assert _load(tmp_path, body, env=env).resolved_regions() == ["eu-west-1", "eu-west-2"]
    # The deployment check is about what is baked into the image.
    assert _load(tmp_path, body).resolved_regions() == ["us-east-1"]


# ------------------------------------------------------- problems, with a fix
def test_a_region_used_as_the_preset_gets_the_exact_correction(tmp_path):
    errors, warnings = _check(tmp_path, "monitored_regions:\n  preset: us-east-1\n")
    assert warnings == []
    assert len(errors) == 1
    assert "is a Region, not a preset" in errors[0]
    assert "preset: explicit" in errors[0] and "regions: [us-east-1]" in errors[0]


def test_an_unknown_preset_lists_the_valid_ones(tmp_path):
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: everything\n")
    assert "unknown preset 'everything'" in errors[0]
    for preset in ("us-major", "us-eu-apac", "all", "explicit"):
        assert preset in errors[0]


def test_explicit_without_regions_and_malformed_names_are_errors(tmp_path):
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: explicit\n  regions: []\n")
    assert "needs at least one Region" in errors[0]
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: explicit\n  regions: [us east 1, u]\n")
    assert len(errors) == 2 and all("is not an AWS Region name" in e for e in errors)


def test_a_region_list_ignored_by_a_preset_is_a_warning_not_an_error(tmp_path):
    errors, warnings = _check(
        tmp_path, "monitored_regions:\n  preset: us-major\n  regions: [eu-west-1]\n")
    assert errors == []
    assert "ignored because preset is 'us-major'" in warnings[0]


@pytest.mark.parametrize("region", [
    "us-east-1", "us-gov-west-1", "ap-southeast-2", "eu-central-1", "me-central-1",
    "ap-northeast-3", "us-iso-east-1",
])
def test_real_region_shapes_are_accepted(tmp_path, region):
    assert _check(tmp_path, f"monitored_regions:\n  preset: explicit\n  regions: [{region}]\n") == ([], [])


def test_defaults_and_the_shipped_example_are_valid(tmp_path):
    assert _check(tmp_path, "deploy_region: us-east-1\n") == ([], [])
    assert config.check_file(ROOT / "config.example.yaml") == ([], [])


def test_broken_yaml_and_wrong_shapes_are_reported_not_raised(tmp_path):
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: [explicit\n")
    assert "not valid YAML" in errors[0]
    errors, _ = _check(tmp_path, "monitored_regions: us-east-1\n")
    assert "monitored_regions must be a mapping" in errors[0]
    errors, _ = _check(tmp_path, "- just\n- a list\n")
    assert "must be a mapping" in errors[0]
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: explicit\n  regions: {a: b}\n")
    assert "must be a list" in errors[0]


# ------------------------------------------------------------- account IDs
def test_account_ids_stay_text_so_leading_zeros_survive(tmp_path):
    cfg = _load(tmp_path, 'monitored_accounts:\n  mode: explicit\n  ids: ["001234567012", 012345678901]\n')
    assert cfg.monitored_accounts.ids == ("001234567012", "012345678901")


def test_one_account_id_as_text_or_number_is_one_account(tmp_path):
    for spelling in ('"123456789012"', "123456789012", "[123456789012]"):
        cfg = _load(tmp_path, f"monitored_accounts:\n  mode: explicit\n  ids: {spelling}\n")
        assert cfg.monitored_accounts.ids == ("123456789012",), spelling


def test_an_unquoted_id_that_lost_its_zeros_says_to_quote_it(tmp_path):
    """YAML reads 001234567012 as octal. The value that arrives is not the ID."""
    errors, _ = _check(tmp_path, "monitored_accounts:\n  mode: explicit\n  ids: [001234567012]\n")
    assert "quote account IDs" in errors[0]


def test_a_running_stack_keeps_the_fallback_for_an_unknown_preset(tmp_path, capsys):
    """deploy.sh blocks it; an already-deployed image must not start failing."""
    cfg = _load(tmp_path, "monitored_regions:\n  preset: us-east-1\n")
    assert cfg.resolved_regions() == config.REGION_PRESETS["us-eu-apac"]
    assert "regions: [us-east-1]" in capsys.readouterr().err


# ---------------------------------------------- the deploy-time gate itself
def _run_check(tmp_path, body: str):
    path = tmp_path / "config.yaml"
    path.write_text(body)
    return subprocess.run([sys.executable, str(ROOT / "scripts/check-config.py"), str(path)],
                          capture_output=True, text=True, timeout=30)


def test_check_config_passes_the_customer_file_once_it_is_understood(tmp_path):
    done = _run_check(tmp_path, "monitored_regions:\n  preset: explicit\n  regions: us-east-1\n")
    assert done.returncode == 0, done.stderr
    assert "Collecting from: us-east-1" in done.stdout


def test_check_config_stops_with_the_correction_and_creates_nothing(tmp_path):
    done = _run_check(tmp_path, "monitored_regions:\n  preset: us-east-1\n")
    assert done.returncode == 2
    assert "Nothing was created" in done.stderr
    assert "regions: [us-east-1]" in done.stderr


def test_deploy_sh_checks_config_before_its_first_aws_call_but_not_on_destroy():
    src = (ROOT / "deploy.sh").read_text()
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    check = code.index('scripts/check-config.py')
    first_call = re.search(r"\baws (sts|s3|s3api|cloudformation|lambda|bedrock|ecr|ec2|iam|logs)\b", code)
    assert first_call and check < first_call.start(), "config must be checked before any AWS call"
    gate = code[:check].rsplit("if [[", 1)[1]
    assert '"$ACTION" != "destroy"' in gate, "a broken config must not block teardown"
