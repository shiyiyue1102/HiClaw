#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")" && pwd)"
tag="${1:?image tag}"
lab="at1814-${tag#local-}"
controller="$lab-controller"
volume="$lab-data"
network="$lab-net"

umask 077
if [[ ! -f "$root/lab.env" ]]; then
    password="$(openssl rand -hex 16)"
    cat >"$root/lab.env" <<EOF
AGENTTEAMS_RESOURCE_PREFIX=$lab-
AGENTTEAMS_DOCKER_NETWORK=$network
AGENTTEAMS_ADMIN_USER=labadmin
AGENTTEAMS_ADMIN_PASSWORD=$password
AGENTTEAMS_MANAGER_ENABLED=0
AGENTTEAMS_REGISTRATION_TOKEN=$(openssl rand -hex 16)
AGENTTEAMS_MATRIX_E2EE=0
AGENTTEAMS_MATRIX_APPSERVICE_ENABLED=0
AGENTTEAMS_MATRIX_DOMAIN=$lab.local
AGENTTEAMS_MATRIX_URL=http://127.0.0.1:6168
AGENTTEAMS_FS_ENDPOINT=http://127.0.0.1:9000
AGENTTEAMS_MINIO_ENDPOINT=http://127.0.0.1:9000
AGENTTEAMS_MINIO_USER=labadmin
AGENTTEAMS_MINIO_PASSWORD=$password
AGENTTEAMS_MINIO_BUCKET=agentteams
AGENTTEAMS_STORAGE_PREFIX=agentteams/agentteams-storage
AGENTTEAMS_CONTROLLER_URL=http://$controller:8090
AGENTTEAMS_AI_GATEWAY_URL=http://$controller:8080
AGENTTEAMS_HIGRESS_ADAPTER_MODE=local
AGENTTEAMS_AUTH_TOKEN_FILE=/var/run/secrets/agentteams/token
AGENTTEAMS_BWRAP_APPARMOR_READY=1
AGENTTEAMS_LLM_PROVIDER=openai
AGENTTEAMS_LLM_API_KEY=isolated-fixture-key
AGENTTEAMS_DEFAULT_MODEL=claude-sonnet-4-6
AGENTTEAMS_OPENAI_BASE_URL=http://$lab-model:8080/v1
EOF
fi

docker network create --label "io.agentteams.test=$lab" "$network"
docker volume create --label "io.agentteams.test=$lab" "$volume"
docker run -d --name "$lab-model" --network "$network" \
    --label "io.agentteams.test=$lab" \
    -v "$root/model.py:/lab/model.py:ro" python:3.12-slim-bookworm python -u /lab/model.py
docker run -d --name "$controller" --network "$network" \
    --label "io.agentteams.test=$lab" --env-file "$root/lab.env" \
    -p 127.0.0.1::6167 -p 127.0.0.1::8080 -p 127.0.0.1::8090 -p 127.0.0.1::9000 \
    -v "$volume:/data" -v /var/run/docker.sock:/var/run/docker.sock \
    "${AT1814_EMBEDDED_IMAGE:-agentteams/agentteams-embedded:$tag}"
mkdir -p "$root/faults"
docker run -d --name "$lab-matrix-proxy" --network "container:$controller" \
    --label "io.agentteams.test=$lab" \
    -v "$root/matrix-proxy.py:/lab/proxy.py:ro" -v "$root/faults:/lab/faults:ro" \
    python:3.12-slim-bookworm python -u /lab/proxy.py
