#!/bin/bash
set -e

PROJECT_ID="testgke-412710"
SERVICE_NAME="ohlcv-ws-worker"
IMAGE="gcr.io/$PROJECT_ID/$SERVICE_NAME"
REGION="europe-west2"
ZONE="europe-west2-a"
VM_NAME="ingestor-vm"
CONTAINER_NAME="ohlcv-ws-worker"
ENV_FILE="/etc/ohlcv-worker.env"

echo "Building and pushing worker image..."
gcloud builds submit --tag "$IMAGE" --project="$PROJECT_ID"

echo "Rendering worker env file from Secret Manager..."
TMP_ENV="$(mktemp)"
trap 'rm -f "$TMP_ENV"' EXIT
chmod 600 "$TMP_ENV"
EODHD_TOKEN_VALUE="$(gcloud secrets versions access latest --secret=eodhd-api-token --project="$PROJECT_ID")"
EODHD_WS_TOKEN_VALUE="$(gcloud secrets versions access latest --secret=eodhd-ws-token --project="$PROJECT_ID" 2>/dev/null || true)"
REDIS_PASSWORD_VALUE="$(gcloud secrets versions access latest --secret=redis-password --project="$PROJECT_ID")"
if [ -z "$EODHD_TOKEN_VALUE" ]; then
  echo "ERROR: eodhd-api-token secret returned empty; aborting." >&2
  exit 1
fi
if [ -z "$EODHD_WS_TOKEN_VALUE" ]; then
  EODHD_WS_TOKEN_VALUE="$EODHD_TOKEN_VALUE"
fi
if [ -z "$REDIS_PASSWORD_VALUE" ]; then
  echo "ERROR: redis-password secret returned empty; aborting." >&2
  exit 1
fi
{
  printf 'EODHD_API_TOKEN=%s\n' "$EODHD_TOKEN_VALUE"
  printf 'EODHD_WS_TOKEN=%s\n' "$EODHD_WS_TOKEN_VALUE"
  printf 'REDIS_PASSWORD=%s\n' "$REDIS_PASSWORD_VALUE"
  printf 'REDIS_HOST=127.0.0.1\n'
  printf 'REDIS_PORT=6379\n'
  printf 'REDIS_DB=0\n'
  printf 'REDIS_TLS=false\n'
  printf 'EODHD_WS_MARKETS=us,eu,crypto,forex\n'
  printf 'MAX_UPSTREAM_SUBSCRIPTIONS=550\n'
  printf 'WS_RECONNECT_MAX_ATTEMPTS=5\n'
  printf 'WS_HEARTBEAT_SECONDS=10\n'
  printf 'WS_CACHE_MAX_SYMBOLS=2000\n'
  printf 'WORKER_HEALTH_HOST=127.0.0.1\n'
  printf 'WORKER_HEALTH_PORT=8081\n'
} > "$TMP_ENV"

echo "Copying env file to $VM_NAME..."
gcloud compute scp "$TMP_ENV" "$VM_NAME:/tmp/ohlcv-worker.env" \
  --zone="$ZONE" --project="$PROJECT_ID" --quiet

echo "Authenticating docker on $VM_NAME..."
gcloud auth print-access-token \
  | gcloud compute ssh "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" --quiet \
      --command "docker login -u oauth2accesstoken --password-stdin https://gcr.io" >/dev/null

echo "Starting worker container on $VM_NAME..."
gcloud compute ssh "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" --quiet \
  --command "bash -s" <<REMOTE
set -euo pipefail
sudo install -m 600 -o root -g root /tmp/ohlcv-worker.env "$ENV_FILE"
rm -f /tmp/ohlcv-worker.env
docker pull "$IMAGE"
sudo docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
sudo docker run -d --name "$CONTAINER_NAME" \\
  --restart unless-stopped \\
  --network host \\
  --env-file "$ENV_FILE" \\
  --memory 512m --memory-reservation 256m --cpus 1 \\
  --log-opt max-size=50m --log-opt max-file=3 \\
  "$IMAGE" python -m realtime.worker
sleep 5
sudo docker inspect --format 'status={{.State.Status}} restarting={{.State.Restarting}}' "$CONTAINER_NAME"
sudo docker logs --tail 20 "$CONTAINER_NAME" 2>&1 | tail -20
curl -s --max-time 5 http://127.0.0.1:8081 || echo "health probe failed"
REMOTE

echo "Worker deployment complete!"
