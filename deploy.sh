#!/usr/bin/env bash
# ============================================================================
# Bedrock Ops Lens — one-command deploy.
#
# Pure CloudFormation. Two-pass:
#   Pass 1: ECR repo only (so we can push the backend image first)
#   Pass 2: Everything else (VPC, Aurora, Redis, Fargate, ALB, S3,
#           Cognito, CloudFront)
#
# Usage:
#     ./deploy.sh              # dry-run (validate templates + show plan)
#     ./deploy.sh --yes        # actually deploy
#     ./deploy.sh destroy      # tear down
#
# Existing network / IAM roles: on the first deployment of a stack the script
# asks whether to create the network and roles or use existing ones, validates
# anything you supply, shows the plan, and saves the answers to config.yaml
# under `existing_resources:`. See scripts/existing-resources.sh and
# docs/existing-resources.md.
# ============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

ACTION="${1:-dry-run}"

# -----------------------------------------------------------------------------
# Pre-flight
# -----------------------------------------------------------------------------
echo "[1/8] pre-flight checks..."
command -v aws >/dev/null    || { echo "ERROR: aws CLI not found";    exit 1; }
command -v docker >/dev/null || { echo "ERROR: docker not found";     exit 1; }

if ! docker info >/dev/null 2>&1; then
    echo "ERROR: Docker daemon is not running."
    if [[ "$OSTYPE" == "darwin"* ]] && [[ -d "/Applications/Docker.app" ]]; then
        echo "       Start it with:  open -a Docker"
    elif command -v colima >/dev/null 2>&1; then
        echo "       Start it with:  colima start"
    else
        echo "       Start your Docker daemon and re-run."
    fi
    exit 1
fi

# config.yaml is consumed by the Lambda image build (Dockerfile.lambda) and
# by ingestion/config.py at runtime. It is gitignored on purpose — each
# customer edits their own. Fail fast with a clear message instead of dying
# inside the Docker build with a confusing "/config.yaml not found".
if [[ ! -r config.yaml ]]; then
    echo "ERROR: config.yaml is missing. Copy the template and edit it:"
    echo "       cp config.example.yaml config.yaml"
    echo "       Then set your monitored_accounts / regions / Bedrock model id."
    exit 1
fi

# Check config.yaml BEFORE the first AWS call. It is baked into the Lambda image,
# so a value that cannot work (a Region written as text, a Region name used as a
# preset) used to surface only after a full deployment, as a dashboard showing
# billed spend with no usage. Teardown is exempt: a broken file must not stop it.
CONFIG_PY="$ROOT/.venv/bin/python"
[[ -x "$CONFIG_PY" ]] || CONFIG_PY="python3"
if [[ "$ACTION" != "destroy" ]]; then
    "$CONFIG_PY" "$ROOT/scripts/check-config.py" "$ROOT/config.yaml" || exit 2
fi

# Region resolution. Priority:
#   1. DEPLOY_REGION env var
#   2. config.yaml `deploy_region`
#   3. fallback us-east-1
# Deliberately ignore AWS_REGION / AWS_DEFAULT_REGION from the user's shell —
# leftover values there are exactly the kind of footgun a deploy script
# must not silently honour.
# The config value is read by ONE parser (scripts/deploy-region.py), the same
# value the validator and the Lambda image see. A grep/awk line here read only a
# value on the same line as the key, so a valid multi-line `deploy_region`
# validated as one Region and deployed to the us-east-1 fallback.
if [[ -n "${DEPLOY_REGION:-}" ]]; then
    REGION="$DEPLOY_REGION"
else
    REGION="$("$CONFIG_PY" "$ROOT/scripts/deploy-region.py" "$ROOT/config.yaml")" || exit 2
fi
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
export AWS_REGION="$REGION"
export AWS_DEFAULT_REGION="$REGION"

echo "    account: $ACCOUNT_ID"
echo "    region:  $REGION  (pinned for this deploy)"

# Organizations discovery policy. Preserve an existing deployment's choice
# unless explicitly overridden; a redeploy must not re-enable Organizations.
if [[ -z "${ENABLE_ORGANIZATIONS_DISCOVERY:-}" ]]; then
    DISCOVERY_STACK_NAME="${STACK_NAME_SUFFIX:+BedrockOpsLens-${STACK_NAME_SUFFIX}}"
    if [[ -z "$DISCOVERY_STACK_NAME" && -r "$ROOT/.deploy-stack-name" ]]; then
        DISCOVERY_STACK_NAME="BedrockOpsLens-$(cat "$ROOT/.deploy-stack-name")"
    fi
    if [[ -n "$DISCOVERY_STACK_NAME" ]]; then
        if DISCOVERY_SETTING="$(aws cloudformation describe-stacks \
            --stack-name "$DISCOVERY_STACK_NAME" --region "$REGION" \
            --query 'Stacks[0].Parameters[?ParameterKey==`EnableOrganizationsDiscovery`].ParameterValue' \
            --output text 2>&1)"; then
            [[ "$DISCOVERY_SETTING" == "None" ]] && DISCOVERY_SETTING=""
            ENABLE_ORGANIZATIONS_DISCOVERY="$DISCOVERY_SETTING"
        elif [[ "$DISCOVERY_SETTING" != *"does not exist"* ]]; then
            echo "ERROR: could not read the existing Organizations discovery setting." >&2
            echo "       Resolve CloudFormation access or set ENABLE_ORGANIZATIONS_DISCOVERY=true or false explicitly." >&2
            exit 1
        fi
    fi
fi
ENABLE_ORGANIZATIONS_DISCOVERY="${ENABLE_ORGANIZATIONS_DISCOVERY:-true}"
case "$ENABLE_ORGANIZATIONS_DISCOVERY" in
    true|false) ;;
    *) echo "ERROR: ENABLE_ORGANIZATIONS_DISCOVERY must be true or false" >&2; exit 2 ;;
esac
export ENABLE_ORGANIZATIONS_DISCOVERY
echo "    Organizations discovery: $ENABLE_ORGANIZATIONS_DISCOVERY"

# Reader role name controls both the central IAM permission and Lambda setting.
# Preserve the deployed value unless the operator explicitly selects a new name.
if [[ -z "${BEDROCK_OPS_LENS_ROLE_NAME:-}" ]]; then
    READER_STACK_NAME="${STACK_NAME_SUFFIX:+BedrockOpsLens-${STACK_NAME_SUFFIX}}"
    if [[ -z "$READER_STACK_NAME" && -r "$ROOT/.deploy-stack-name" ]]; then
        READER_STACK_NAME="BedrockOpsLens-$(cat "$ROOT/.deploy-stack-name")"
    fi
    if [[ -n "$READER_STACK_NAME" ]]; then
        if READER_ROLE_SETTING="$(aws cloudformation describe-stacks \
            --stack-name "$READER_STACK_NAME" --region "$REGION" \
            --query 'Stacks[0].Parameters[?ParameterKey==`ReaderRoleName`].ParameterValue | [0]' \
            --output json 2>&1)"; then
            BEDROCK_OPS_LENS_ROLE_NAME="$(python3 -c \
                'import json,sys; value=json.loads(sys.argv[1]); print("BedrockOpsLensReader" if value is None else value)' \
                "$READER_ROLE_SETTING")"
        elif [[ "$READER_ROLE_SETTING" != *"does not exist"* ]]; then
            echo "ERROR: could not read the existing ReaderRoleName setting." >&2
            echo "       Resolve CloudFormation access or explicitly set BEDROCK_OPS_LENS_ROLE_NAME." >&2
            exit 1
        fi
    fi
fi
BEDROCK_OPS_LENS_ROLE_NAME="${BEDROCK_OPS_LENS_ROLE_NAME:-BedrockOpsLensReader}"
if [[ ! "$BEDROCK_OPS_LENS_ROLE_NAME" =~ ^[A-Za-z0-9+=,.@_-]{1,64}$ ]]; then
    echo "ERROR: BEDROCK_OPS_LENS_ROLE_NAME must be a valid IAM role name (1-64 characters, no path or wildcards)." >&2
    exit 2
fi
export BEDROCK_OPS_LENS_ROLE_NAME
echo "    reader role: $BEDROCK_OPS_LENS_ROLE_NAME"

# -----------------------------------------------------------------------------
# Sign-up email-domain allowlist
#
# On re-deploy, the existing CFN stack is the source of truth — auto-discover
# the parameter so the operator doesn't have to remember it. Only prompt when
# this is a first-time deploy and the env var wasn't passed in.
# -----------------------------------------------------------------------------
if [[ -z "${ALLOWED_EMAIL_DOMAINS:-}" ]]; then
    EXISTING_STACK_NAME="${STACK_NAME_SUFFIX:+BedrockOpsLens-${STACK_NAME_SUFFIX}}"
    if [[ -z "$EXISTING_STACK_NAME" && -r "$ROOT/.deploy-stack-name" ]]; then
        EXISTING_STACK_NAME="BedrockOpsLens-$(cat "$ROOT/.deploy-stack-name")"
    fi
    if [[ -n "$EXISTING_STACK_NAME" ]]; then
        ALLOWED_EMAIL_DOMAINS="$(aws cloudformation describe-stacks \
            --stack-name "$EXISTING_STACK_NAME" --region "$REGION" \
            --query 'Stacks[0].Parameters[?ParameterKey==`AllowedEmailDomains`].ParameterValue' \
            --output text 2>/dev/null || true)"
        [[ "$ALLOWED_EMAIL_DOMAINS" == "None" ]] && ALLOWED_EMAIL_DOMAINS=""
    fi
fi
if [[ -z "${ALLOWED_EMAIL_DOMAINS:-}" ]]; then
    echo
    echo "Sign-up policy"
    echo "  Cognito will only accept sign-ups whose email domain is on the allowlist."
    echo "  Examples:  amazon.com           amazon.com,subsidiary.com           *  (any)"
    while [[ -z "${ALLOWED_EMAIL_DOMAINS:-}" ]]; do
        read -r -p "  Email domain(s) to allow: " ALLOWED_EMAIL_DOMAINS
        if [[ -z "$ALLOWED_EMAIL_DOMAINS" ]]; then
            echo "    (cannot be empty — type a domain or '*' for any)"
        fi
    done
fi
export ALLOWED_EMAIL_DOMAINS

# Self-service sign-up is OFF unless explicitly requested. The template's secure
# default is admin-create-only, and deploy.sh used not to pass this parameter at
# all while still printing "sign-up gated to <domain>" - so a first-time operator
# followed the README, opened the dashboard, and had no way to create an account.
# Whichever mode applies, say which, and print how to get in.
COGNITO_SELF_SIGNUP="${COGNITO_SELF_SIGNUP:-disabled}"
case "$COGNITO_SELF_SIGNUP" in
    enabled|disabled) ;;
    *) echo "    ERROR: COGNITO_SELF_SIGNUP must be 'enabled' or 'disabled'" >&2; exit 1 ;;
esac
export COGNITO_SELF_SIGNUP
if [[ "$COGNITO_SELF_SIGNUP" == "enabled" ]]; then
    echo "    sign-up: SELF-SERVICE, gated to ALLOWED_EMAIL_DOMAINS=$ALLOWED_EMAIL_DOMAINS"
else
    echo "    sign-up: admin-create-only (secure default)."
    echo "             ALLOWED_EMAIL_DOMAINS=$ALLOWED_EMAIL_DOMAINS still gates who"
    echo "             may be created. Set COGNITO_SELF_SIGNUP=enabled for a public"
    echo "             sign-up form. The command to create the first user is printed"
    echo "             at the end of this deploy."
fi

# -----------------------------------------------------------------------------
# Bedrock model-invocation logs — discover or (with consent) enable.
#
# Bedrock invocation logging is a PER-REGION setting. The per-status-code
# "Status Codes" chart and per-tag cost attribution are driven by these logs.
# This dashboard only needs token counts + metadata + error codes from the
# logs — never prompt or response text — so when we enable logging ourselves
# we do it with ALL data modalities OFF (textDataDeliveryEnabled=false, etc.):
# privacy/compliance-safe, no prompt/response content ever written to S3.
#
# Discovery order:
#   1. Honor an explicit BEDROCK_LOGS_BUCKET env var (set to "-" to opt out).
#   2. Otherwise probe get-model-invocation-logging-configuration across the
#      deploy region + the common Bedrock regions (us-east-1/2, us-west-2),
#      because logging is frequently enabled in us-east-1 even when the
#      dashboard deploys elsewhere. First region with a bucket wins.
#   3. If still nothing found, OFFER to enable it (interactive prompt; or
#      ENABLE_INVOCATION_LOGGING=yes/no to decide non-interactively). Default
#      when no answer is available: DO NOT enable (safest — most customers
#      have nothing enabled and the deploy must still fully succeed).
#
# BEDROCK_LOGS_REGION records WHICH region the bucket lives in, so the
# ingester reads logs from the right region (passed through to the stack).
# -----------------------------------------------------------------------------
BEDROCK_LOGS_REGION=""
BEDROCK_LOGS_BUCKET="${BEDROCK_LOGS_BUCKET:-}"   # init under set -u (bugfix)
_probe_logging() {  # $1 = region; echoes bucket name (or empty)
    local b
    b="$(aws bedrock get-model-invocation-logging-configuration \
        --region "$1" --query 'loggingConfig.s3Config.bucketName' --output text 2>/dev/null || true)"
    [[ "$b" == "None" || "$b" == "null" ]] && b=""
    echo "$b"
}

if [[ "${BEDROCK_LOGS_BUCKET:-}" == "-" ]]; then
    BEDROCK_LOGS_BUCKET=""                       # explicit opt-out
    echo "    bedrock invocation logs: opted out (BEDROCK_LOGS_BUCKET=-)"
elif [[ -n "${BEDROCK_LOGS_BUCKET:-}" ]]; then
    BEDROCK_LOGS_REGION="${BEDROCK_LOGS_REGION:-$REGION}"
    echo "    bedrock invocation logs: $BEDROCK_LOGS_BUCKET (region $BEDROCK_LOGS_REGION, provided)"
else
    # Probe deploy region first, then the common Bedrock regions (dedup).
    _seen=" "
    for _r in "$REGION" us-east-1 us-east-2 us-west-2; do
        [[ "$_seen" == *" $_r "* ]] && continue
        _seen="$_seen$_r "
        _b="$(_probe_logging "$_r")"
        if [[ -n "$_b" ]]; then
            BEDROCK_LOGS_BUCKET="$_b"; BEDROCK_LOGS_REGION="$_r"
            echo "    bedrock invocation logs: found existing bucket '$_b' in $_r — reusing it"
            break
        fi
    done

        # Enable metadata-only invocation logging in $REGION (creates bucket,
        # bucket policy, and turns logging on with ALL data modalities off).
        _enable_metadata_only_logging() {
            BEDROCK_LOGS_BUCKET="bedrock-ops-lens-invocation-logs-${ACCOUNT_ID}-${REGION}"
            BEDROCK_LOGS_REGION="$REGION"
            echo "    enabling metadata-only invocation logging → s3://$BEDROCK_LOGS_BUCKET"
            if ! aws s3api head-bucket --bucket "$BEDROCK_LOGS_BUCKET" --region "$REGION" 2>/dev/null; then
                if [[ "$REGION" == "us-east-1" ]]; then
                    aws s3api create-bucket --bucket "$BEDROCK_LOGS_BUCKET" --region "$REGION" >/dev/null
                else
                    aws s3api create-bucket --bucket "$BEDROCK_LOGS_BUCKET" --region "$REGION" \
                        --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
                fi
                aws s3api put-public-access-block --bucket "$BEDROCK_LOGS_BUCKET" \
                    --public-access-block-configuration \
                    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true >/dev/null 2>&1 || true
            fi
            aws s3api put-bucket-policy --bucket "$BEDROCK_LOGS_BUCKET" --region "$REGION" --policy "$(cat <<JSON
{ "Version":"2012-10-17","Statement":[{"Sid":"AmazonBedrockLogsWrite","Effect":"Allow",
  "Principal":{"Service":"bedrock.amazonaws.com"},"Action":"s3:PutObject",
  "Resource":"arn:${PARTITION:-aws}:s3:::${BEDROCK_LOGS_BUCKET}/AWSLogs/${ACCOUNT_ID}/BedrockModelInvocationLogs/*",
  "Condition":{"StringEquals":{"aws:SourceAccount":"${ACCOUNT_ID}"},
    "ArnLike":{"aws:SourceArn":"arn:${PARTITION:-aws}:bedrock:${REGION}:${ACCOUNT_ID}:*"}}}]}
JSON
)" >/dev/null
            aws bedrock put-model-invocation-logging-configuration --region "$REGION" --logging-config "$(cat <<JSON
{ "s3Config":{"bucketName":"${BEDROCK_LOGS_BUCKET}","keyPrefix":""},
  "textDataDeliveryEnabled":false,"imageDataDeliveryEnabled":false,
  "embeddingDataDeliveryEnabled":false,"videoDataDeliveryEnabled":false }
JSON
)" >/dev/null
            echo "    ✓ logging enabled (metadata only — no prompt/response text captured)"
        }

    # Invocation logging is configured PER REGION. Discovering a bucket in some
    # OTHER region does not mean the deploy region is logging - and it used to be
    # treated as "handled", so every invocation-log-derived view (per-operation
    # split, tag attribution, By User) stayed permanently empty for traffic in the
    # deploy region while the deploy reported success.
    if [[ -n "$BEDROCK_LOGS_BUCKET" && "$BEDROCK_LOGS_REGION" != "$REGION" ]]; then
        echo "    NOTE: invocation logging was found in $BEDROCK_LOGS_REGION, not the"
        echo "          deploy region $REGION. Bedrock logs per region, so traffic in"
        echo "          $REGION is NOT being logged yet."
        if [[ "${ENABLE_INVOCATION_LOGGING:-}" == "yes" ]]; then
            echo "          ENABLE_INVOCATION_LOGGING=yes -> enabling it in $REGION too."
            _cross_region_bucket="$BEDROCK_LOGS_BUCKET"
            _cross_region_region="$BEDROCK_LOGS_REGION"
            _enable_metadata_only_logging
            echo "          (the ingester reads both: $_cross_region_bucket in"
            echo "           $_cross_region_region and $BEDROCK_LOGS_BUCKET in $REGION)"
        else
            echo "          Set ENABLE_INVOCATION_LOGGING=yes to enable it in $REGION."
        fi
    fi

    if [[ -z "$BEDROCK_LOGS_BUCKET" ]]; then
        echo "    bedrock invocation logs: could not auto-discover a logging bucket"
        echo "      (checked $REGION, us-east-1, us-east-2, us-west-2 in account $ACCOUNT_ID)"
        echo "      This is normal if logging is off, enabled only in another region we"
        echo "      didn't check, in a different account, or this principal lacks"
        echo "      bedrock:GetModelInvocationLoggingConfiguration."


        # Accept a bucket the operator already has (possibly in another
        # account/region) and print the exact bucket policy they must add so
        # the ingester role can READ it. The ingester-side IAM grant is in the
        # CloudFormation template; the bucket-side grant can only be set by the
        # bucket's owner, hence we print it for them.
        _use_existing_bucket() {
            local b="$1" r="$2"
            BEDROCK_LOGS_BUCKET="$b"
            BEDROCK_LOGS_REGION="${r:-$REGION}"
            echo ""
            echo "    Using existing bucket: s3://$BEDROCK_LOGS_BUCKET (region ${BEDROCK_LOGS_REGION})"
            echo "    ┌── ACTION REQUIRED ─────────────────────────────────────────────┐"
            echo "    │ If this bucket is in a DIFFERENT account from the dashboard,    │"
            echo "    │ add a bucket policy statement granting THIS account's ingester  │"
            echo "    │ role read access. Paste into the bucket's policy (bucket owner  │"
            echo "    │ must do this — we can't set another account's bucket policy):   │"
            echo "    └────────────────────────────────────────────────────────────────┘"
            cat <<JSON
    {
      "Sid": "BedrockOpsLensIngesterRead",
      "Effect": "Allow",
      "Principal": { "AWS": "arn:${PARTITION:-aws}:iam::${ACCOUNT_ID}:root" },
      "Action": [ "s3:GetObject", "s3:ListBucket" ],
      "Resource": [
        "arn:${PARTITION:-aws}:s3:::${BEDROCK_LOGS_BUCKET}",
        "arn:${PARTITION:-aws}:s3:::${BEDROCK_LOGS_BUCKET}/*"
      ]
    }
JSON
            echo "    (Scopes to this account; the ingester role's matching IAM grant is created by the stack.)"
        }

        # Choose the path. ENABLE_INVOCATION_LOGGING / BEDROCK_LOGS_BUCKET env
        # vars decide non-interactively; otherwise prompt with a 3-way menu.
        if [[ "${ENABLE_INVOCATION_LOGGING:-}" == "yes" ]]; then
            _enable_metadata_only_logging
        elif [[ "${ENABLE_INVOCATION_LOGGING:-}" == "no" ]]; then
            echo "    bedrock invocation logs: (skipped via ENABLE_INVOCATION_LOGGING=no)"
        elif [[ -t 0 ]]; then
            echo ""
            echo "    The 'Status Codes' (per-HTTP-code) chart and per-tag cost attribution"
            echo "    need Bedrock model-invocation logging. Options:"
            echo "      [1] Enable metadata-only logging in $REGION now"
            echo "          (captures token counts / model / latency / error codes — NOT"
            echo "           prompt or response text; per-region, all Bedrock usage in $REGION)"
            echo "      [2] I already have an invocation-logs S3 bucket — enter it"
            echo "          (works cross-account; we'll print the bucket policy to add)"
            echo "      [3] Skip — dashboard runs on CloudWatch data; chart notes logging is off"
            read -r -p "    Choose [1/2/3] (default 3): " _choice
            case "$_choice" in
                1) _enable_metadata_only_logging ;;
                2) read -r -p "    Existing logs bucket name: " _eb
                   read -r -p "    Bucket's region [$REGION]: " _er
                   if [[ -n "$_eb" ]]; then _use_existing_bucket "$_eb" "${_er:-$REGION}"
                   else echo "    (no bucket entered — skipping)"; fi ;;
                *) echo "    bedrock invocation logs: (skipped — dashboard works on CloudWatch data)" ;;
            esac
        else
            echo "    (non-interactive: skipping — set ENABLE_INVOCATION_LOGGING=yes, or"
            echo "     BEDROCK_LOGS_BUCKET=<name> to use an existing bucket)"
        fi
    fi
fi

# -----------------------------------------------------------------------------
# Stack name resolution. Pin the suffix on first deploy so re-runs UPDATE
# the same stack rather than forking dozens of orphan stacks.
# -----------------------------------------------------------------------------
PIN_FILE="$ROOT/.deploy-stack-name"
SUFFIX="${STACK_NAME_SUFFIX:-}"
if [[ -z "$SUFFIX" && -r "$PIN_FILE" ]]; then
    SUFFIX="$(cat "$PIN_FILE")"
fi
if [[ -z "$SUFFIX" ]]; then
    SUFFIX="$(date +%Y%m%d-%H%M)"
    echo "$SUFFIX" > "$PIN_FILE"
    echo "    stack:   pinned new suffix $SUFFIX in .deploy-stack-name"
fi
if [[ "$SUFFIX" == "none" ]]; then
    ECR_STACK="BedrockOpsLensEcr"
    MAIN_STACK="BedrockOpsLens"
    EDGE_STACK="BedrockOpsLensEdge"
else
    ECR_STACK="BedrockOpsLensEcr-$SUFFIX"
    MAIN_STACK="BedrockOpsLens-$SUFFIX"
    EDGE_STACK="BedrockOpsLensEdge-$SUFFIX"
fi
# Edge stack is ALWAYS in us-east-1 (CloudFront / Lambda@Edge / WAFv2-CLOUDFRONT
# constraint). Main + ECR live in $REGION.
EDGE_REGION="us-east-1"
echo "    stacks:  $ECR_STACK ($REGION) + $MAIN_STACK ($REGION) + $EDGE_STACK ($EDGE_REGION)"

# Cognito Hosted-UI domain prefix — must be unique per region. Including the
# stack suffix prevents the "Domain already exists" collision when more than
# one stack (e.g. prod + staging) is deployed in the same account+region.
# Sanitize to Cognito's rules: lowercase, [a-z0-9-] only, <=63 chars, and no
# 'aws'/'cognito'/'amazon' substring (our 'lens-' prefix avoids those).
if [[ -n "$SUFFIX" ]]; then
    _sfx="$(echo "$SUFFIX" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9-' '-' | sed 's/-\{1,\}/-/g; s/^-//; s/-$//')"
    COGNITO_DOMAIN_PREFIX="lens-${ACCOUNT_ID}-${_sfx}"
else
    COGNITO_DOMAIN_PREFIX="lens-${ACCOUNT_ID}"
fi
COGNITO_DOMAIN_PREFIX="${COGNITO_DOMAIN_PREFIX:0:63}"
echo "    cognito domain prefix: $COGNITO_DOMAIN_PREFIX"

# -----------------------------------------------------------------------------
# Destroy
# -----------------------------------------------------------------------------
if [[ "$ACTION" == "destroy" ]]; then
    echo "[!] DESTROY requested for:"
    echo "      $MAIN_STACK ($REGION)"
    echo "      $ECR_STACK ($REGION)"
    echo "      $EDGE_STACK ($EDGE_REGION)"
    read -p "    Type 'destroy' to confirm: " confirm
    [[ "$confirm" == "destroy" ]] || { echo "    aborted."; exit 0; }
    # Order matters: main depends on edge (WebACLId / Lambda@Edge ARN), so
    # delete main first. Lambda@Edge replicas keep the edge stack stuck for
    # 30-90 minutes after CloudFront detaches, so destroy here only initiates
    # the delete and doesn't wait on edge.
    aws cloudformation delete-stack --stack-name "$MAIN_STACK" --region "$REGION" || true
    echo "    waiting for $MAIN_STACK delete..."
    aws cloudformation wait stack-delete-complete --stack-name "$MAIN_STACK" --region "$REGION" || true

    # Report what actually happened. The waiter above is allowed to fail (it caps
    # out at 30 minutes), and this used to print "deleted." regardless — so a
    # stack sitting in DELETE_FAILED was reported as a success and the leftover
    # VPC/Aurora/NAT kept costing money silently.
    MAIN_STATUS="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" \
        --region "$REGION" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo GONE)"

    # A custom resource that never answered leaves the stack DELETE_FAILED. Retry
    # once, retaining only that logical resource. SchemaInit creates no AWS
    # resource of its own (the schema lives in Aurora, which is already being
    # deleted), so retaining it leaks nothing. The template now orders SchemaInit
    # ahead of its egress path, which should prevent this — this is the belt to
    # that braces, and it keeps an OLD stack from needing manual CLI surgery.
    if [[ "$MAIN_STATUS" == "DELETE_FAILED" ]]; then
        RETAIN="$(aws cloudformation describe-stack-resources --stack-name "$MAIN_STACK" \
            --region "$REGION" \
            --query "StackResources[?ResourceStatus=='DELETE_FAILED'].LogicalResourceId" \
            --output text 2>/dev/null || true)"
        if [[ -n "$RETAIN" ]]; then
            echo "    $MAIN_STACK is DELETE_FAILED on: $RETAIN"
            echo "    retrying, retaining those logical resources..."
            # shellcheck disable=SC2086
            aws cloudformation delete-stack --stack-name "$MAIN_STACK" --region "$REGION" \
                --retain-resources $RETAIN || true
            aws cloudformation wait stack-delete-complete --stack-name "$MAIN_STACK" \
                --region "$REGION" || true
            MAIN_STATUS="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" \
                --region "$REGION" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo GONE)"
        fi
    fi

    aws cloudformation delete-stack --stack-name "$ECR_STACK" --region "$REGION" || true
    aws cloudformation wait stack-delete-complete --stack-name "$ECR_STACK" --region "$REGION" || true
    aws cloudformation delete-stack --stack-name "$EDGE_STACK" --region "$EDGE_REGION" || true
    echo "    edge stack delete initiated; Lambda@Edge replicas may keep it"
    echo "    in DELETE_IN_PROGRESS for 30-90 min after CloudFront detaches."

    if [[ "$MAIN_STATUS" == "GONE" ]]; then
        echo "    $MAIN_STACK deleted."
    else
        echo ""
        echo "    WARNING: $MAIN_STACK is still $MAIN_STATUS — NOT fully deleted."
        echo "             Billable resources may remain (Aurora, NAT gateway, VPC)."
        echo "             Check:  aws cloudformation describe-stack-events \\"
        echo "                       --stack-name $MAIN_STACK --region $REGION"
        exit 1
    fi
    exit 0
fi

# -----------------------------------------------------------------------------
# Resource choices: create the network and IAM roles, or use existing ones.
# First deployment: config.yaml `existing_resources:` block, or prompts at a
# terminal. Later deployments: read back from the stack. Supplied resources
# are validated against the account before anything is created.
# -----------------------------------------------------------------------------
# shellcheck disable=SC1091
source "$ROOT/scripts/existing-resources.sh"
existing_resources_plan
SCOPE_PARAMS_JSON="$(mktemp -t bol-scope.XXXXXX)"
trap 'rm -f "${PARAMS_JSON:-}" "$SCOPE_PARAMS_JSON" "$ER_STACK_FILE" "${ER_FACTS_FILE:-}"' EXIT
"$ER_PY" "$ROOT/scripts/deployment-scope.py" --config "$ROOT/config.yaml" \
    --stack-file "$ER_STACK_FILE" --region "$REGION" \
    --organizations-enabled "$ENABLE_ORGANIZATIONS_DISCOVERY" --output "$SCOPE_PARAMS_JSON"

# -----------------------------------------------------------------------------
# Validate templates
# `validate-template --template-body` rejects bodies >51200 bytes. Once the
# security-hardening pass added KMS keys / WAF rules / scoped IAM, the main
# template grew past that ceiling. For any template over the limit, upload
# to a per-region staging bucket and validate via --template-url. Same
# staging bucket is reused below for create-stack / update-stack.
# -----------------------------------------------------------------------------
echo "[2/8] validating templates..."

CFN_STAGING_BUCKET="bedrock-ops-lens-cfn-staging-${ACCOUNT_ID}-${REGION}"
if ! aws s3api head-bucket --bucket "$CFN_STAGING_BUCKET" --region "$REGION" >/dev/null 2>&1; then
    if [[ "$REGION" == "us-east-1" ]]; then
        aws s3api create-bucket --bucket "$CFN_STAGING_BUCKET" --region "$REGION" >/dev/null
    else
        aws s3api create-bucket --bucket "$CFN_STAGING_BUCKET" --region "$REGION" \
            --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
    fi
    aws s3api put-public-access-block --bucket "$CFN_STAGING_BUCKET" \
        --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true >/dev/null
    aws s3api put-bucket-encryption --bucket "$CFN_STAGING_BUCKET" \
        --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}' >/dev/null
    aws s3api put-bucket-versioning --bucket "$CFN_STAGING_BUCKET" \
        --versioning-configuration Status=Enabled >/dev/null
    echo "    created CFN staging bucket: s3://$CFN_STAGING_BUCKET/"
fi

# Object key includes a content hash so concurrent deploys don't race.
MAIN_HASH="$(shasum -a 256 infra/cloudformation.yaml | awk '{print substr($1,1,12)}')"
MAIN_KEY="cloudformation-${MAIN_HASH}.yaml"
aws s3 cp infra/cloudformation.yaml "s3://$CFN_STAGING_BUCKET/$MAIN_KEY" --region "$REGION" --quiet
MAIN_TEMPLATE_URL="https://s3.${REGION}.amazonaws.com/${CFN_STAGING_BUCKET}/${MAIN_KEY}"

aws cloudformation validate-template --template-body file://infra/ecr-bootstrap.yaml --region "$REGION" >/dev/null
aws cloudformation validate-template --template-body file://infra/edge-bootstrap.yaml --region "$EDGE_REGION" >/dev/null
aws cloudformation validate-template --template-url "$MAIN_TEMPLATE_URL" --region "$REGION" >/dev/null
echo "    all three templates valid"

# Pre-deploy security gate. cfn-guard catches the patterns that have
# previously tripped Palisade: Lambda Function URL with AuthType=NONE,
# Lambda::Permission with Principal=*, S3 buckets without
# BlockPublicAccess, default-encryption, IAM policies with
# Action+Resource both "*". If any rule fails, deploy aborts.
echo "[2b/6] cfn-guard security policy..."
if [[ ! -r infra/policy-guard.rules ]]; then
    echo "    infra/policy-guard.rules not present; skipping cfn-guard pre-deploy gate."
elif command -v cfn-guard >/dev/null 2>&1; then
    if ! cfn-guard validate -d infra/cloudformation.yaml -r infra/policy-guard.rules >/dev/null 2>&1; then
        echo "    cfn-guard: FAIL"
        echo
        cfn-guard validate -d infra/cloudformation.yaml -r infra/policy-guard.rules || true
        echo
        echo "ERROR: deploy blocked. Fix the rule violations above before re-running."
        exit 1
    fi
    echo "    cfn-guard: pass"
else
    echo "    cfn-guard not installed; skipping."
    echo "    Recommended: brew install cloudformation-guard (macOS) or"
    echo "    https://docs.aws.amazon.com/cfn-guard/ for other platforms."
fi

# Dry-run stops here. (The WAF line is precomputed: bash 3.2 cannot parse a
# `case` statement inside $(...) within a heredoc.)
case "${ER_WAF:-new}" in
    none)  WAF_SUMMARY_LINE="- CloudFront: only public surface; NO web ACL (existing_resources.waf: none)" ;;
    arn:*) WAF_SUMMARY_LINE="✓ CloudFront: only public surface, fronted by your web ACL $ER_WAF" ;;
    *)     WAF_SUMMARY_LINE="✓ CloudFront: only public surface, fronted by AWS WAF" ;;
esac
if [[ "$ACTION" != "--yes" ]]; then
    cat <<EOF

============================================================================
DRY RUN COMPLETE.

Estimated monthly cost (idle, Aurora paused):
    Aurora Serverless v2 (paused)        ~ \$0–\$45
    NAT Gateway (single AZ)              $([[ "$ER_NETWORK_MODE" == "existing" ]] && echo "   n/a (existing network)" || echo "~ \$32")
    ElastiCache Memcached (t4g.micro)    ~ \$13
    Lambda (backend + ingester)          ~ \$0–\$2
    CloudFront / S3 / Cognito / WAF      ~ \$5
    Total idle                           ~ \$50–\$97 / month
    Network: $([[ "$ER_NETWORK_MODE" == "existing" ]] && echo "existing VPC $ER_VPC_ID" || echo "created by Lens")

Security defaults:
    ✓ All S3 buckets: block-public-access = ALL
    ✓ Aurora + Memcached + Lambda: PRIVATE subnets only
    ✓ Lambda Function URL: AuthType=AWS_IAM (CloudFront-OAC-only)
    $WAF_SUMMARY_LINE
    ✓ Cognito User Pool: MFA optional, allowed email domains: $ALLOWED_EMAIL_DOMAINS (sign-up: $COGNITO_SELF_SIGNUP)
    ✓ IAM: least-privilege per Lambda role

To actually deploy, run:
    ./deploy.sh --yes

============================================================================
EOF
    exit 0
fi

# -----------------------------------------------------------------------------
# Pass 1a: Edge bootstrap (always us-east-1)
# Lambda@Edge + WAFv2-CLOUDFRONT must live in us-east-1 regardless of where
# the rest of the stack runs. Capture both ARN outputs to feed the main
# stack as input parameters.
# -----------------------------------------------------------------------------
echo "[3/8] deploying edge bootstrap stack ($EDGE_STACK in $EDGE_REGION)..."
"$ER_PY" "$ROOT/scripts/prepare-edge-upgrade.py" --stack-name "$EDGE_STACK" \
    --region "$EDGE_REGION" ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"}
# ER_EDGE_PARAMS carries EdgeRoleArn=... when an existing Lambda@Edge role was
# chosen; ER_CFN_ROLE_ARGS carries --role-arn when a CloudFormation service role
# was chosen. Both are empty arrays otherwise (bash 3.2-safe expansion).
aws cloudformation deploy \
    --stack-name "$EDGE_STACK" \
    --template-file infra/edge-bootstrap.yaml \
    --capabilities CAPABILITY_IAM \
    --parameter-overrides "StackNamePrefix=$EDGE_STACK" ${ER_EDGE_PARAMS[@]+"${ER_EDGE_PARAMS[@]}"} \
    --tags "app=bedrock-ops-lens" "stack=$EDGE_STACK" \
    --region "$EDGE_REGION" \
    ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"} \
    --no-fail-on-empty-changeset

EDGE_SHA_VERSION_ARN="$(aws cloudformation describe-stacks --stack-name "$EDGE_STACK" --region "$EDGE_REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`EdgeShaVersionArn`].OutputValue' --output text)"
WEB_ACL_ARN="$(aws cloudformation describe-stacks --stack-name "$EDGE_STACK" --region "$EDGE_REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`WebAclArn`].OutputValue' --output text)"
[[ "$WEB_ACL_ARN" == "None" ]] && WEB_ACL_ARN=""
# existing_resources.waf: 'none' -> no web ACL; an ARN -> attach the operator's
# CLOUDFRONT-scope web ACL; 'new'/'previous' -> whatever the edge stack reports.
case "${ER_WAF:-new}" in
    none)  WEB_ACL_ARN="" ;;
    arn:*) WEB_ACL_ARN="$ER_WAF" ;;
esac
echo "    edge sha-256 fn: $EDGE_SHA_VERSION_ARN"
echo "    web acl:        ${WEB_ACL_ARN:-(none — CloudFront deploys without a web ACL)}"

# -----------------------------------------------------------------------------
# Pass 1b: ECR bootstrap (in $REGION)
# -----------------------------------------------------------------------------
echo "[4/8] deploying ECR bootstrap stack ($ECR_STACK in $REGION)..."
aws cloudformation deploy \
    --stack-name "$ECR_STACK" \
    --template-file infra/ecr-bootstrap.yaml \
    --capabilities CAPABILITY_IAM \
    --parameter-overrides "StackNamePrefix=$ECR_STACK" \
    --tags "app=bedrock-ops-lens" "stack=$ECR_STACK" \
    --region "$REGION" \
    ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"} \
    --no-fail-on-empty-changeset

ECR_URI="$(aws cloudformation describe-stacks --stack-name "$ECR_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`EcrRepoUri`].OutputValue' --output text)"
echo "    ECR repo: $ECR_URI"

# -----------------------------------------------------------------------------
# Frontend build
# -----------------------------------------------------------------------------
echo "[5/8] building frontend..."
( cd "$ROOT/frontend" && npm install --silent --no-audit --no-fund && npm run build )
echo "    dist/ size: $(du -sh "$ROOT/frontend/dist" | cut -f1)"

# -----------------------------------------------------------------------------
# Backend image build (Lambda container image, linux/amd64).
# Uses Dockerfile.lambda — based on AWS's public.ecr.aws/lambda/python:3.12
# image so the Lambda runtime client is built in. Same backend code as the
# Fargate Dockerfile; Mangum adapter wraps the FastAPI app for Lambda
# invocations.
# -----------------------------------------------------------------------------
echo "[6/8] building + pushing backend Lambda image..."
docker buildx build --platform linux/amd64 \
    -t bedrock-ops-lens-backend:lambda \
    -f "$ROOT/backend/Dockerfile.lambda" \
    --provenance=false \
    --load "$ROOT"
aws ecr get-login-password --region "$REGION" \
    | docker login --username AWS --password-stdin "${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com" >/dev/null
docker tag bedrock-ops-lens-backend:lambda "$ECR_URI:latest"
docker push "$ECR_URI:latest"
# Deploy by digest. With the unchanging ":latest" string, CloudFormation saw no
# change on an upgrade: it left every function on its old image and never
# re-ran SchemaInit (its SchemaVersion is this URI), so new migrations did not
# apply, and a SchemaInit that did run used the previous release's SQL.
IMAGE_DIGEST="$(aws ecr describe-images --repository-name "${ECR_URI#*/}" --region "$REGION" \
    --image-ids imageTag=latest --query 'imageDetails[0].imageDigest' --output text)"
if [[ "$IMAGE_DIGEST" != sha256:* ]]; then
    echo "ERROR: could not read the pushed image digest from ECR (got '$IMAGE_DIGEST')." >&2
    exit 1
fi
BACKEND_IMAGE_URI="$ECR_URI@$IMAGE_DIGEST"
echo "    pushed: $BACKEND_IMAGE_URI"

# -----------------------------------------------------------------------------
# Pass 2: Main stack
#
# Parameters travel via a JSON file rather than --parameter-overrides KEY=VAL
# because zsh and bash alike eat colons inside unquoted Key=Value pairs (a
# previous deploy turned `...repo:latest` into `...repolatest`). JSON file
# format is colon-safe.
# -----------------------------------------------------------------------------
echo "[7/8] deploying main stack ($MAIN_STACK)..."

PARAMS_JSON="$(mktemp -t bol-params.XXXXXX.json)"
trap 'rm -f "$PARAMS_JSON" "$SCOPE_PARAMS_JSON" "$ER_STACK_FILE" "${ER_FACTS_FILE:-}"' EXIT
# Re-read scope immediately before the stack update; building the image may
# have taken minutes while setup-pipeline changed the account selection.
"$ER_PY" "$ROOT/scripts/deployment-scope.py" --config "$ROOT/config.yaml" \
    --stack-file "$ER_STACK_FILE" --region "$REGION" \
    --organizations-enabled "$ENABLE_ORGANIZATIONS_DISCOVERY" --output "$SCOPE_PARAMS_JSON"
# Existing-resource parameters: values from the resource plan on a first
# deployment; UsePreviousValue on later runs (only for keys the stack already
# has, so upgrading a stack created by an older template still works).
STACK_PARAM_KEYS=""
if [[ "${ER_USE_PREVIOUS:-0}" == "1" ]]; then
    STACK_PARAM_KEYS="$("$ER_PY" - "$ER_STACK_FILE" <<'PYKEYS'
import json, sys
stack = json.load(open(sys.argv[1]))["Stacks"][0]
print(",".join(p["ParameterKey"] for p in stack.get("Parameters", [])))
PYKEYS
)"
fi
STACK_PARAM_KEYS="$STACK_PARAM_KEYS" python3 - "$PARAMS_JSON" "$SCOPE_PARAMS_JSON" \
    "AllowedEmailDomains=$ALLOWED_EMAIL_DOMAINS" \
    "BackendImageUri=$BACKEND_IMAGE_URI" \
    "BedrockLogsBucket=$BEDROCK_LOGS_BUCKET" \
    "BedrockLogsRegion=$BEDROCK_LOGS_REGION" \
    "ProxyEventsBucket=${PROXY_EVENTS_BUCKET:-}" \
    "ProxyEventsRegions=${PROXY_EVENTS_REGIONS:-}" \
    "CognitoDomainPrefix=$COGNITO_DOMAIN_PREFIX" \
    "CognitoSelfSignUp=$COGNITO_SELF_SIGNUP" \
    "EnableOrganizationsDiscovery=$ENABLE_ORGANIZATIONS_DISCOVERY" \
    "ReaderRoleName=$BEDROCK_OPS_LENS_ROLE_NAME" \
    "StableResourceNames=$ER_STABLE_NAMES" \
    "StackNamePrefix=$MAIN_STACK" \
    "EdgeShaVersionArn=$EDGE_SHA_VERSION_ARN" \
    "WebAclArn=$WEB_ACL_ARN" <<'PYPARAMS'
import json, os, sys
out_path, scope_path, *pairs = sys.argv[1:]
params = [{"ParameterKey": k, "ParameterValue": v} for k, v in (p.split("=", 1) for p in pairs)]
params.extend(json.load(open(scope_path)))
existing = {
    "ExistingVpcId": "ER_VPC_ID", "ExistingVpcCidr": "ER_VPC_CIDR",
    "ExistingPrivateSubnetIds": "ER_SUBNET_IDS",
    "ExistingLambdaSecurityGroupId": "ER_LAMBDA_SG", "ExistingDbSecurityGroupId": "ER_DB_SG",
    "ExistingCacheSecurityGroupId": "ER_CACHE_SG",
    "BackendRoleArn": "ER_ROLE_BACKEND", "IngesterRoleArn": "ER_ROLE_INGESTER",
    "SchemaInitRoleArn": "ER_ROLE_SCHEMA_INIT", "PrewarmRoleArn": "ER_ROLE_PREWARM",
    "PreSignUpRoleArn": "ER_ROLE_PRE_SIGNUP", "PostConfirmRoleArn": "ER_ROLE_POST_CONFIRM",
}
stack_keys = set(k for k in os.environ.get("STACK_PARAM_KEYS", "").split(",") if k)
use_previous = os.environ.get("ER_USE_PREVIOUS", "0") == "1"
for key, env in existing.items():
    if use_previous and key in stack_keys:
        params.append({"ParameterKey": key, "UsePreviousValue": True})
    else:
        params.append({"ParameterKey": key, "ParameterValue": os.environ.get(env, "")})
# A re-run without resource choices keeps the stack's web ACL (possibly an
# operator-supplied one) rather than re-deriving it from the edge stack.
if use_previous and "WebAclArn" in stack_keys:
    params[:] = [p for p in params if p["ParameterKey"] != "WebAclArn"]
    params.append({"ParameterKey": "WebAclArn", "UsePreviousValue": True})
with open(out_path, "w") as fh:
    json.dump(params, fh)
PYPARAMS

# Published Lambda versions can still use a generated role while the main
# update switches $LATEST to a supplied role. Install retention before the
# update removes that role from the stack.
RETAIN_MAIN_ROLES="$("$ER_PY" - "$ER_STACK_FILE" "$PARAMS_JSON" <<'PYRETENTION'
import json, sys
stacks = json.load(open(sys.argv[1])).get("Stacks", [])
previous = {p["ParameterKey"]: p.get("ParameterValue", "")
            for p in stacks[0].get("Parameters", [])} if stacks else {}
planned = {p["ParameterKey"]: p.get("ParameterValue", "")
           for p in json.load(open(sys.argv[2]))}
roles = {
    "BackendLambdaRole": "BackendRoleArn", "IngesterLambdaRole": "IngesterRoleArn",
    "SchemaInitLambdaRole": "SchemaInitRoleArn", "PrewarmLambdaRole": "PrewarmRoleArn",
    "PreSignUpFnRole": "PreSignUpRoleArn", "PostConfirmFnRole": "PostConfirmRoleArn",
}
if stacks:
    for role, parameter in roles.items():
        if planned.get(parameter) and not previous.get(parameter):
            print(role)
PYRETENTION
)"
if [[ -n "$RETAIN_MAIN_ROLES" ]]; then
    RETAIN_MAIN_ARGS=()
    while IFS= read -r role; do
        RETAIN_MAIN_ARGS+=(--retain-role "$role")
    done <<< "$RETAIN_MAIN_ROLES"
    "$ER_PY" "$ROOT/scripts/prepare-edge-upgrade.py" --kind main \
        --stack-name "$MAIN_STACK" --region "$REGION" \
        --template-bucket "$CFN_STAGING_BUCKET" "${RETAIN_MAIN_ARGS[@]}" \
        ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"}
fi

# `aws cloudformation deploy` accepts file:// only for tags and template-body —
# not parameters. Use create-change-set + execute-change-set, which do.
# Simpler: detect create vs update and call the matching API directly.
EXISTING_STATUS="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NONE)"

# DELETE_FAILED almost always means Lambda@Edge replicas haven't drained yet
# (CloudFront keeps Lambda@Edge functions warm for ~30-90 min after the
# Distribution is gone). Re-issue delete with --retain-resources for the
# stuck function so the rest of the stack clears, then proceed as fresh.
if [[ "$EXISTING_STATUS" == "DELETE_FAILED" ]]; then
    echo "    previous stack is DELETE_FAILED — likely Lambda@Edge replica drain."
    STUCK="$(aws cloudformation describe-stack-resources --stack-name "$MAIN_STACK" --region "$REGION" \
      --query 'StackResources[?ResourceStatus!=`DELETE_COMPLETE`].LogicalResourceId' --output text)"
    echo "    retaining stuck resources: $STUCK"
    aws cloudformation delete-stack --stack-name "$MAIN_STACK" --region "$REGION" \
      --retain-resources $STUCK
    aws cloudformation wait stack-delete-complete --stack-name "$MAIN_STACK" --region "$REGION" || true
    EXISTING_STATUS=NONE
fi

if [[ "$EXISTING_STATUS" == "NONE" || "$EXISTING_STATUS" == "ROLLBACK_COMPLETE" || "$EXISTING_STATUS" == "DELETE_COMPLETE" ]]; then
    if [[ "$EXISTING_STATUS" == "ROLLBACK_COMPLETE" ]]; then
        echo "    previous stack is ROLLBACK_COMPLETE — deleting before re-create"
        aws cloudformation delete-stack --stack-name "$MAIN_STACK" --region "$REGION"
        aws cloudformation wait stack-delete-complete --stack-name "$MAIN_STACK" --region "$REGION"
    fi
    echo "    creating fresh stack"
    aws cloudformation create-stack \
        --stack-name "$MAIN_STACK" \
        --template-url "$MAIN_TEMPLATE_URL" \
        --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
        --parameters "file://$PARAMS_JSON" \
        --tags "Key=app,Value=bedrock-ops-lens" \
               "Key=stack,Value=$MAIN_STACK" \
        --region "$REGION" \
        ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"} \
        --query 'StackId' --output text
    echo "    waiting for create-complete (this is the long pole — Aurora ~5 min, CloudFront ~5 min)"
    aws cloudformation wait stack-create-complete --stack-name "$MAIN_STACK" --region "$REGION"
else
    echo "    updating existing stack (status was $EXISTING_STATUS)"
    if UPDATE_OUT="$(aws cloudformation update-stack \
        --stack-name "$MAIN_STACK" \
        --template-url "$MAIN_TEMPLATE_URL" \
        --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
        --parameters "file://$PARAMS_JSON" \
        --tags "Key=app,Value=bedrock-ops-lens" \
               "Key=stack,Value=$MAIN_STACK" \
        --region "$REGION" \
        ${ER_CFN_ROLE_ARGS[@]+"${ER_CFN_ROLE_ARGS[@]}"} 2>&1)"; then
        echo "    waiting for update-complete"
        aws cloudformation wait stack-update-complete --stack-name "$MAIN_STACK" --region "$REGION"
    elif [[ "$UPDATE_OUT" == *"No updates are to be performed"* ]]; then
        echo "    (no template diff — skipping wait)"
    else
        echo "ERROR: main stack update was rejected: $UPDATE_OUT" >&2
        exit 1
    fi
fi

# Sync SPA to bucket created by the stack.
SPA_BUCKET="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`SpaBucketName`].OutputValue' --output text)"
echo "    syncing frontend to s3://$SPA_BUCKET/"
aws s3 sync "$ROOT/frontend/dist/" "s3://$SPA_BUCKET/" --delete --quiet

# Invalidate CloudFront so the new SPA (hashed asset names + index.html)
# is served immediately. Without this, users keep getting the cached
# index.html pointing at the OLD bundle until the TTL expires.
DASH_DOMAIN="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`DashboardUrl`].OutputValue' --output text | sed 's|https://||')"
DIST_ID="$(aws cloudfront list-distributions \
    --query "DistributionList.Items[?DomainName=='$DASH_DOMAIN'].Id" --output text 2>/dev/null || true)"
if [[ -n "$DIST_ID" && "$DIST_ID" != "None" ]]; then
    echo "    invalidating CloudFront cache ($DIST_ID)..."
    aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/*" \
        --query 'Invalidation.Id' --output text >/dev/null || true
fi

# -----------------------------------------------------------------------------
# Roll the Backend Lambda alias to the just-deployed image.
#
# CFN owns the Backend Lambda's $LATEST (the container image). It also owns
# `BackendLambdaInitialVersion` and `BackendLambdaAlias` (named "live"),
# but it doesn't keep them in sync with $LATEST after the first deploy --
# AWS::Lambda::Version is immutable, and CFN won't auto-publish a new one.
#
# After every code update, we publish a new immutable version pointing at
# the new image, then move the "live" alias to that version. Provisioned
# concurrency on the alias automatically warms the new code -- new
# requests skip the cold start.
#
# Skip this when nothing rolled (the first-deploy CFN already created v1).
# -----------------------------------------------------------------------------
BACKEND_FN="${MAIN_STACK}-backend"
echo "    publishing new Backend Lambda version + rolling 'live' alias..."
# The stack update above already set $LATEST to the pushed digest; refreshing
# it again is a no-op then, and still corrects a stack whose template pinned
# ":latest". Either way $LATEST must be current BEFORE publish-version, or the
# published version freezes the OLD image.
aws lambda update-function-code \
    --function-name "$BACKEND_FN" \
    --image-uri "$ECR_URI:latest" \
    --region "$REGION" \
    --query 'CodeSha256' --output text >/dev/null 2>&1 || true
aws lambda wait function-updated --function-name "$BACKEND_FN" --region "$REGION" 2>/dev/null || true
NEW_VERSION="$(aws lambda publish-version \
    --function-name "$BACKEND_FN" \
    --description "Auto-published by deploy.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --region "$REGION" \
    --query Version --output text 2>/dev/null || true)"
if [[ -n "$NEW_VERSION" && "$NEW_VERSION" != "None" ]]; then
    # UpdateAlias fails transiently with "Invalid alias configuration for
    # Provisioned Concurrency" while the PC allocation from a previous flip
    # is still re-warming. Retry with backoff instead of dying.
    for attempt in 1 2 3 4 5; do
        if aws lambda update-alias \
            --function-name "$BACKEND_FN" \
            --name live \
            --function-version "$NEW_VERSION" \
            --routing-config '{}' \
            --region "$REGION" \
            --query 'AliasArn' --output text >/dev/null 2>/tmp/alias-err.txt; then
            echo "      → alias 'live' now points at version $NEW_VERSION"
            break
        fi
        if [[ $attempt -eq 5 ]]; then
            echo "      ! alias update failed after 5 attempts:"; cat /tmp/alias-err.txt
            exit 1
        fi
        echo "      alias busy (PC re-warm?), retry $attempt/5 in 30s..."
        sleep 30
    done
    echo "      (provisioned concurrency takes ~30s to re-warm on the new version)"
else
    echo "    (no version change; alias 'live' unchanged)"
fi

# -----------------------------------------------------------------------------
# Roll the Ingester, Schema-init and Live-pull Lambdas to the just-pushed image.
#
# The stack now deploys them by digest, so this is normally a no-op. It stays as
# a safety net: a stack still pinned to ":latest" never re-pulls on a code-only
# redeploy, and update-function-code with :latest forces Lambda to resolve the
# tag to the new digest. The backend Lambda is handled above via
# publish-version; these have no alias so a direct code update is the right tool.
# -----------------------------------------------------------------------------
for FN in "${MAIN_STACK}-ingester" "${MAIN_STACK}-schema-init" "${MAIN_STACK}-live-pull"; do
    if aws lambda get-function --function-name "$FN" --region "$REGION" >/dev/null 2>&1; then
        echo "    refreshing $FN to latest image digest..."
        aws lambda update-function-code \
            --function-name "$FN" \
            --image-uri "$ECR_URI:latest" \
            --region "$REGION" \
            --query 'LastUpdateStatus' --output text >/dev/null 2>&1 || true
        aws lambda wait function-updated --function-name "$FN" --region "$REGION" 2>/dev/null || true
    fi
done

# -----------------------------------------------------------------------------
# Initial ingester run.
#
# The schedule fires once a day, but on a fresh deploy the dashboard would
# show empty tabs until tomorrow. Invoke the Ingester Lambda once now so the
# user has data from minute zero. Synchronous, so any failure is visible.
#
# Skippable via SKIP_INITIAL_INGEST=1 if the customer wants a dry-run deploy.
#
# The stack and the ingestion are reported SEPARATELY. A stack can deploy
# cleanly while collection fails; printing the raw result and then "DEPLOYED"
# hid exactly that. scripts/ingest-status.py reads Lambda's FunctionError as
# well as each module's return code, and tells a failed module from one that
# stopped at its time budget.
# -----------------------------------------------------------------------------
INGESTER_NAME="${MAIN_STACK}-ingester"
INGEST_STATE="skipped"
INGEST_SUMMARY="not run (SKIP_INITIAL_INGEST is set)"
INGEST_HINT="none"
if [[ -z "${SKIP_INITIAL_INGEST:-}" ]]; then
    echo "[8/8] initial ingest run..."
    INGEST_OUT="$(mktemp -t bol-ingest.XXXXXX)"
    INGEST_META="$(mktemp -t bol-ingest-meta.XXXXXX)"
    INGEST_ERR="$(mktemp -t bol-ingest-err.XXXXXX)"
    INGEST_VERDICT="$(mktemp -t bol-ingest-verdict.XXXXXX)"
    # --output json: the operator's CLI may default to text or table, which made
    # the invocation metadata unreadable and turned a function error into
    # "unknown". stderr is kept apart so a CLI warning cannot corrupt it either.
    set +e
    aws lambda invoke \
        --function-name "$INGESTER_NAME" \
        --invocation-type RequestResponse \
        --cli-read-timeout 900 \
        --region "$REGION" \
        --output json \
        "$INGEST_OUT" >"$INGEST_META" 2>"$INGEST_ERR"
    INGEST_RC=$?
    set -e
    echo "    module results:"
    "$ER_PY" "$ROOT/scripts/ingest-status.py" --invoke-rc "$INGEST_RC" \
        --meta "$INGEST_META" --result "$INGEST_OUT" --invoke-err "$INGEST_ERR" \
        --summary-out "$INGEST_VERDICT" || true
    { IFS= read -r INGEST_STATE; IFS= read -r INGEST_SUMMARY; IFS= read -r INGEST_HINT; } < "$INGEST_VERDICT" || true
    INGEST_STATE="${INGEST_STATE:-unknown}"
    INGEST_SUMMARY="${INGEST_SUMMARY:-returned a result that could not be read}"
    echo "    initial ingestion $INGEST_SUMMARY"
    rm -f "$INGEST_OUT" "$INGEST_META" "$INGEST_ERR" "$INGEST_VERDICT"
else
    echo "[8/8] SKIP_INITIAL_INGEST=1 set — skipping initial ingest"
fi

DASHBOARD_URL="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`DashboardUrl`].OutputValue' --output text)"
COGNITO_DOMAIN="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`CognitoDomain`].OutputValue' --output text)"

POOL_ID="$(aws cloudformation describe-stacks --stack-name "$MAIN_STACK" --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`CognitoUserPoolId`].OutputValue' --output text)"

echo
echo "============================================================================"
echo "✅ STACK DEPLOYED"
echo "   Dashboard:   $DASHBOARD_URL"
echo "   Cognito:     $COGNITO_DOMAIN"
case "$INGEST_STATE" in
    ok|skipped)
        echo "   Ingestion:   initial ingestion $INGEST_SUMMARY" ;;
    incomplete)
        echo "   Ingestion:   ⏳ initial ingestion $INGEST_SUMMARY" ;;
    *)
        echo "   Ingestion:   ⚠️  initial ingestion $INGEST_SUMMARY"
        echo "                The dashboard will be missing data until this is resolved."
        if [[ "${INGEST_HINT:-logs}" == "invoke" ]]; then
            # The function never started, so its log has nothing to show.
            echo "                Fix the invocation, then run a manual ingest:"
            echo "                  aws lambda invoke --function-name $INGESTER_NAME --region $REGION \\"
            echo "                    --cli-read-timeout 900 --output json /tmp/lens-ingest.json"
        else
            echo "                Module output:"
            echo "                  aws logs tail /aws/lambda/$INGESTER_NAME --since 30m --region $REGION"
        fi ;;
esac
echo "============================================================================"
# Tell the operator how to actually GET IN. Without this, a first deploy ends with
# a URL and a sign-in form that nobody can pass: sign-up is admin-create-only by
# default, and the README used to say "open the dashboard URL and sign up".
if [[ "$COGNITO_SELF_SIGNUP" == "enabled" ]]; then
    echo "   Sign-up:     self-service, open to $ALLOWED_EMAIL_DOMAINS"
    echo "                Open the dashboard and create your account. The first"
    echo "                verified user is promoted to admin automatically."
else
    echo "   Sign-up:     admin-create-only. Create the first user with:"
    echo
    echo "     aws cognito-idp admin-create-user \\"
    echo "       --user-pool-id $POOL_ID --region $REGION \\"
    echo "       --username you@${ALLOWED_EMAIL_DOMAINS%%,*} \\"
    echo "       --user-attributes Name=email,Value=you@${ALLOWED_EMAIL_DOMAINS%%,*} Name=email_verified,Value=true \\"
    echo "       --temporary-password 'ChangeMe-123!'"
    echo
    echo "                ...then grant it admin (Settings write access). The"
    echo "                first-admin bootstrap runs in a Cognito PostConfirmation"
    echo "                trigger, and admin-create-user does NOT fire that trigger,"
    echo "                so this step is required for an admin-created user:"
    echo
    echo "     aws cognito-idp admin-add-user-to-group \\"
    echo "       --user-pool-id $POOL_ID --region $REGION \\"
    echo "       --username you@${ALLOWED_EMAIL_DOMAINS%%,*} \\"
    echo "       --group-name bedrock-lens-admins"
    echo
    echo "                Then sign in at the dashboard and set a new password."
    echo "                (Group membership is baked into the JWT at sign-in, so"
    echo "                 sign out and back in if you were already signed in.)"
    echo "                (Re-run with COGNITO_SELF_SIGNUP=enabled for a public"
    echo "                 sign-up form gated to $ALLOWED_EMAIL_DOMAINS.)"
fi
