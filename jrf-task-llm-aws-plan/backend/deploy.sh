#!/usr/bin/env bash
# Deploy the three Research Assistant Lambdas (code + the settings the multi-document
# chat needs). Run from any folder on a machine with the AWS CLI signed in:
#
#   bash jrf-task-llm-aws-plan/backend/deploy.sh            # deploy
#   DRY_RUN=1 bash jrf-task-llm-aws-plan/backend/deploy.sh  # only build the zips
#
# Before changing anything it saves each function's current configuration and code
# location to ~/jrf-task-aws-deploy/llm-<time>/ so a rollback is possible.
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
API_BASE="${API_BASE:-https://o0dqnexpsg.execute-api.ap-southeast-2.amazonaws.com/prod}"
INDEXER="${INDEXER_FUNCTION:-jrf-task-llm-indexer}"
CHAT="${CHAT_FUNCTION:-jrf-task-llm-chat}"
RETRIEVAL="${RETRIEVAL_FUNCTION:-jrf-task-llm-retrieval}"

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$(mktemp -d)"
BACKUP="$HOME/jrf-task-aws-deploy/llm-$(date +%Y%m%d-%H%M%S)"

zip_fn() { # name files...
  local name="$1"; shift
  (cd "$HERE" && zip -q -j "$OUT/$name.zip" "$@")
  echo "built $OUT/$name.zip ($(du -h "$OUT/$name.zip" | cut -f1))"
}
# The indexer imports corpus (and so bedrock_model) for the extraction lookup.
zip_fn indexer lambda_indexer.py chunker.py corpus.py bedrock_model.py
zip_fn chat lambda_chat.py corpus.py bedrock_model.py
zip_fn retrieval lambda_retrieval_llm.py bedrock_model.py

if [ -n "${DRY_RUN:-}" ]; then echo "DRY_RUN set: nothing deployed"; exit 0; fi

mkdir -p "$BACKUP"
for fn in "$INDEXER" "$CHAT" "$RETRIEVAL"; do
  aws lambda get-function --region "$REGION" --function-name "$fn" > "$BACKUP/$fn.json"
  curl -s -o "$BACKUP/$fn.zip" "$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['Code']['Location'])" "$BACKUP/$fn.json")"
done
echo "saved current settings to $BACKUP"

# Add/override environment variables without dropping the existing ones.
set_env() { # function timeout memory KEY=VALUE...
  local fn="$1" timeout="$2" memory="$3"; shift 3
  local vars
  vars="$(python3 - "$BACKUP/$fn.json" "$@" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))["Configuration"]
env = (cfg.get("Environment") or {}).get("Variables") or {}
for pair in sys.argv[2:]:
    k, v = pair.split("=", 1)
    env[k] = v
print(json.dumps({"Variables": env}))
PY
)"
  aws lambda update-function-configuration --region "$REGION" --function-name "$fn" \
    --timeout "$timeout" --memory-size "$memory" --environment "$vars" > /dev/null
  aws lambda wait function-updated --region "$REGION" --function-name "$fn"
}

deploy_code() { # function zip
  aws lambda update-function-code --region "$REGION" --function-name "$1" --zip-file "fileb://$OUT/$2.zip" > /dev/null
  aws lambda wait function-updated --region "$REGION" --function-name "$1"
  echo "deployed $1"
}

# Indexer: batches of 8 documents per invocation, up to 200 per job.
set_env "$INDEXER" 300 1024 "EXTRACTION_API_BASE_URL=$API_BASE" "MAX_INDEX_DOCUMENTS=200" "INDEX_BATCH_SIZE=8"
deploy_code "$INDEXER" indexer
# Chat: a thorough answer over 100+ documents reads them in batches, so it needs minutes.
set_env "$CHAT" 600 1536 "EXTRACTION_API_BASE_URL=$API_BASE" "MAX_CORPUS_DOCUMENTS=200"
deploy_code "$CHAT" chat
deploy_code "$RETRIEVAL" retrieval

echo
echo "Checking the API:"
curl -s "$API_BASE/api/llm/health"; echo
curl -s "$API_BASE/api/llm/models" | python3 -c "import json,sys; print([m['display_name'] for m in json.load(sys.stdin)['models']])"
echo "Done. To roll back: aws lambda update-function-code --function-name <name> --zip-file fileb://$BACKUP/<name>.zip"
