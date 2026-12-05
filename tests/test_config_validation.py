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

import os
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


def test_an_unquoted_id_with_leading_zeros_is_read_as_written(tmp_path):
    """YAML would read 001234567012 as octal. The ID is taken from the text."""
    cfg = _load(tmp_path, "monitored_accounts:\n  mode: explicit\n  ids: [001234567012]\n")
    assert cfg.monitored_accounts.ids == ("001234567012",)


@pytest.mark.parametrize("written", [
    "02222222222222",        # 14 characters; YAML reads it as octal -> a 12-digit number
    "1_234_567_890_12",      # YAML integer with separators -> 123456789012
    "0x1CBE991A14",          # YAML hex -> 123456789012
    "12345678901",           # 11 digits
    "1234567890123",         # 13 digits
    "12345678901a",
])
def test_a_malformed_account_id_cannot_pass_as_a_different_account(tmp_path, written):
    """Each of these used to reach the 12-digit check as a DIFFERENT account ID
    (or as a number of the right length) and pass it."""
    body = f"monitored_accounts:\n  mode: explicit\n  ids: [{written}]\n"
    errors, _ = _check(tmp_path, body)
    assert errors and f"'{written}' is not a 12-digit AWS account ID" in errors[0]
    with pytest.raises(ValueError):
        _load(tmp_path, body)


def test_the_same_file_gives_the_same_scope_to_validation_runtime_and_deployment(tmp_path):
    """One file, three consumers: the validator, the ingester and the deployment
    parameter generator must all see the IDs that were written."""
    import importlib.util
    body = 'monitored_accounts:\n  mode: explicit\n  ids: [001234567012, "123456789012"]\n'
    path = tmp_path / "config.yaml"
    path.write_text(body)
    assert config.check_file(path) == ([], [])
    cfg = config.load_config(path, env={})
    assert cfg.monitored_accounts.ids == ("001234567012", "123456789012")
    spec = importlib.util.spec_from_file_location("deployment_scope", ROOT / "scripts/deployment-scope.py")
    scope = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scope)
    params = {p["ParameterKey"]: p["ParameterValue"]
              for p in scope.scope_parameters(cfg, None, {}, organizations_enabled=False)}
    assert params["MonitoredAccountIds"] == "001234567012,123456789012"


def test_an_explicit_scope_with_no_ids_is_rejected_not_replaced_by_the_caller(tmp_path, monkeypatch):
    """A blank `ids:` fell through to "the account running the ingester", which
    silently changed what was collected."""
    from ingestion import accounts
    body = "monitored_accounts:\n  mode: explicit\n  ids:\n"
    path = tmp_path / "config.yaml"
    path.write_text(body)
    errors, warnings = config.check_file(path)
    assert errors == [] and any("has no account IDs" in w for w in warnings)
    cfg = config.load_config(path, env={})
    monkeypatch.setattr("ingestion.config.load_config", lambda *a, **k: cfg)

    class Args:
        accounts = None; accounts_config = None; discover_org = False; discover_ou = None
    with pytest.raises(ValueError, match="no account IDs"):
        accounts.discover_accounts(Args())


def test_a_valid_scope_override_is_not_rejected_for_a_placeholder_in_the_file(tmp_path, monkeypatch):
    """deploy.sh resolves the account scope from MONITORED_ACCOUNTS_IDS when it is
    set. The check must use the same precedence, or it blocks a deployment the
    scope resolver would have accepted."""
    body = "monitored_accounts:\n  mode: explicit\n  ids: [REPLACE_ME]\n"
    path = tmp_path / "config.yaml"
    path.write_text(body)
    monkeypatch.delenv("MONITORED_ACCOUNTS_IDS", raising=False)
    assert "is not a 12-digit AWS account ID" in config.check_file(path)[0][0]
    monkeypatch.setenv("MONITORED_ACCOUNTS_IDS", "123456789012")
    assert config.check_file(path) == ([], [])
    done = subprocess.run([sys.executable, str(ROOT / "scripts/check-config.py"), str(path)],
                          capture_output=True, text=True, timeout=30,
                          env={**__import__("os").environ, "MONITORED_ACCOUNTS_IDS": "123456789012"})
    assert done.returncode == 0, done.stderr


def test_region_overrides_in_the_shell_do_not_hide_a_bad_file(tmp_path, monkeypatch):
    """Regions are baked into the image from the file; nothing in the deployment
    overrides them, so the check reads the file whatever this shell exports."""
    monkeypatch.setenv("MONITORED_REGIONS_PRESET", "us-major")
    errors, _ = _check(tmp_path, "monitored_regions:\n  preset: us-east-1\n")
    assert errors and "is a Region, not a preset" in errors[0]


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


# --------------------------------------------------------------------------- #
# One parser for the deployment Region
# --------------------------------------------------------------------------- #
import importlib.util as _ilu

_spec = _ilu.spec_from_file_location("deploy_region", ROOT / "scripts/deploy-region.py")
deploy_region = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(deploy_region)

MULTILINE = "deploy_region:\n  eu-west-1\n"


def _region_cli(tmp_path, body):
    path = tmp_path / "config.yaml"
    if body is not None:
        path.write_text(body)
    return subprocess.run([sys.executable, str(ROOT / "scripts/deploy-region.py"), str(path)],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("body,expected", [
    ("deploy_region: us-east-2\n", "us-east-2"),
    ('deploy_region: "eu-central-1"   # where the dashboard runs\n', "eu-central-1"),
    (MULTILINE, "eu-west-1"),
    ("monitored_regions:\n  preset: us-major\n", "us-east-1"),    # key omitted
    ("", "us-east-1"),
    (None, "us-east-1"),                                           # no file
])
def test_the_deployment_region_is_the_one_yaml_reads(tmp_path, body, expected):
    done = _region_cli(tmp_path, body)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == expected


@pytest.mark.parametrize("body", ["deploy_region: [us-east-1]\n", "deploy_region: not a region\n",
                                  "deploy_region: [unclosed\n"])
def test_an_unreadable_region_stops_instead_of_falling_back(tmp_path, body):
    done = _region_cli(tmp_path, body)
    assert done.returncode == 2 and done.stdout == ""
    assert "DEPLOY_REGION" in done.stderr


def test_the_validator_and_the_region_parser_agree_and_reject_a_malformed_value(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(MULTILINE)
    assert config.load_config(path, env={}).deploy_region == "eu-west-1"
    assert config.check_file(path) == ([], [])
    errors, _ = _check(tmp_path, "deploy_region: us east 1\n")
    assert errors and "deploy_region" in errors[0]


@pytest.mark.parametrize("script,marker,variable", [
    ("deploy.sh", "# Region resolution. Priority:", "REGION"),
    ("setup-pipeline.sh", "# Region resolution mirrors deploy.sh", "PIPELINE_REGION"),
])
def test_both_scripts_use_the_parsed_region_for_their_aws_calls(tmp_path, script, marker, variable):
    """The shell used `grep | awk` and read only a same-line value, so the file
    above validated as eu-west-1 and both scripts called AWS in us-east-1."""
    src = (ROOT / script).read_text()
    assert "grep -E '^deploy_region:'" not in src
    block = marker + src.split(marker, 1)[1].split("\nexport AWS_REGION=", 1)[0]
    block = block.split("\nACCOUNT_ID=", 1)[0]
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/deploy-region.py").write_text((ROOT / "scripts/deploy-region.py").read_text())
    (tmp_path / "config.yaml").write_text(MULTILINE)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text("#!/bin/bash\necho \"$@\" > \"$CALLS\"\n")
    aws.chmod(0o755)
    harness = tmp_path / "region.sh"
    harness.write_text(
        "set -euo pipefail\nROOT=\"$1\"\nCONFIG_PY=\"$2\"\n" + block
        + f"\naws cloudformation describe-stacks --region \"${variable}\"\n")
    calls = tmp_path / "calls.txt"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "CALLS": str(calls)}
    done = subprocess.run(["/bin/bash", str(harness), str(tmp_path), sys.executable],
                          env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert calls.read_text().split()[-1] == "eu-west-1"
    done = subprocess.run(["/bin/bash", str(harness), str(tmp_path), sys.executable],
                          env={**env, "DEPLOY_REGION": "ap-south-1"}, capture_output=True, text=True, timeout=30)
    assert calls.read_text().split()[-1] == "ap-south-1", "DEPLOY_REGION still wins"


# --------------------------------------------------------------------------- #
# Without PyYAML the Region is not read from the file at all
# --------------------------------------------------------------------------- #
# Reproduced in review, four times in different forms: a line reader standing in
# for PyYAML returned a Region for a file YAML reads differently or rejects. The
# last case was this malformed file, for which PyYAML reports a parse error and
# the fallback printed us-east-1; setup-pipeline.sh then updated a stack there.
# There is no fallback reader any more. The rule that is tested is the one the
# review asked for: whenever the script prints a Region without PyYAML, PyYAML
# accepts the same file and prints the same Region.
MALFORMED = "monitored_accounts:\n  mode: single\n  - oops\n"
DOCUMENTS = [
    MALFORMED,
    "deploy_region: eu-west-1\n",
    "deploy_region : eu-west-1\n",
    MULTILINE,
    '{"owner": "team #1", "deploy_region": "eu-west-1"}\n',
    "monitored_regions:\n  preset: us-major\n",                 # key absent
    "a:\n  b: x\n    'y\n  c: \"z'\ndeploy_region: eu-west-1\nd: \" # \"\n",
    "a: 2026-01-00\ndeploy_region: eu-west-1\n",
    "",
    "- a\n- b\n",
    "deploy_region: [eu-west-1]\n",
]


def _region_cli_without_pyyaml(tmp_path, body):
    """Run the script the way a python3 without PyYAML would."""
    shadow = tmp_path / "no_yaml"
    shadow.mkdir(exist_ok=True)
    (shadow / "yaml.py").write_text("raise ImportError('No module named yaml')\n")
    path = tmp_path / "config.yaml"
    if body is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(body)
    return subprocess.run([sys.executable, str(ROOT / "scripts/deploy-region.py"), str(path)],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "PYTHONPATH": str(shadow)})


@pytest.mark.parametrize("body", DOCUMENTS)
def test_a_region_printed_without_pyyaml_is_the_region_pyyaml_reads(tmp_path, body):
    without = _region_cli_without_pyyaml(tmp_path, body)
    if without.returncode == 0:
        with_yaml = _region_cli(tmp_path, body)
        assert with_yaml.returncode == 0, "PyYAML rejects a file the script accepted without it"
        assert without.stdout == with_yaml.stdout
    else:
        assert without.returncode == 2 and without.stdout == ""


@pytest.mark.parametrize("body", DOCUMENTS)
def test_without_pyyaml_an_existing_file_stops_the_script(tmp_path, body):
    done = _region_cli_without_pyyaml(tmp_path, body)
    assert done.returncode == 2 and done.stdout == "", "no Region is named from a file that was not parsed"
    assert "PyYAML" in done.stderr and "DEPLOY_REGION" in done.stderr
    assert "Traceback" not in done.stderr


def test_without_pyyaml_a_missing_file_is_still_the_default(tmp_path):
    done = _region_cli_without_pyyaml(tmp_path, None)
    assert (done.returncode, done.stdout.strip()) == (0, "us-east-1")
    assert _region_cli(tmp_path, None).stdout == done.stdout


def test_the_malformed_file_from_review_stops_with_and_without_pyyaml(tmp_path):
    with_yaml = _region_cli(tmp_path, MALFORMED)
    without = _region_cli_without_pyyaml(tmp_path, MALFORMED)
    assert with_yaml.returncode == 2 and "not valid YAML" in with_yaml.stderr
    assert without.returncode == 2 and without.stdout == ""


def test_there_is_one_reader_of_the_region():
    src = (ROOT / "scripts/deploy-region.py").read_text()
    assert "region_from_text" not in src and "def region_from_yaml" in src
    assert not hasattr(deploy_region, "region_from_text")


@pytest.mark.parametrize("script", ["deploy.sh", "setup-pipeline.sh"])
def test_both_scripts_stop_when_the_region_cannot_be_determined(script):
    src = (ROOT / script).read_text()
    call = next(line for line in src.splitlines() if "scripts/deploy-region.py" in line and "$(" in line)
    assert call.rstrip().endswith("|| exit 2"), call
    assert "grep '^deploy_region:'" not in src and "awk '{print $2}'" not in src.split("deploy-region.py")[0][-400:]


def test_the_pipeline_help_text_is_text_not_commands():
    """`./setup-pipeline.sh --help` ran the word `discover-ou` as a command: the
    usage text is an unquoted here-document, where backticks and $( ) execute."""
    src = (ROOT / "setup-pipeline.sh").read_text()
    usage = src.split("usage() {", 1)[1].split("\nEOF\n", 1)[0]
    assert "cat <<EOF" in usage
    assert "`" not in usage and "$(" not in usage


def test_a_value_yaml_cannot_build_is_an_error_not_a_traceback(tmp_path):
    """`a: 2026-01-00` makes PyYAML raise a plain ValueError while loading."""
    done = _region_cli(tmp_path, "a: 2026-01-00\ndeploy_region: eu-west-1\n")
    assert done.returncode == 2 and done.stdout == ""
    assert "Traceback" not in done.stderr and "DEPLOY_REGION" in done.stderr
