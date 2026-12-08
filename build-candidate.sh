#!/usr/bin/env bash
set -euo pipefail

core="$PWD/core"
source_ref="$CORE_REF"
shared="$core"
artifact="$PWD/evidence"
controller="agentteams/agentteams-controller:$TAG"
image="agentteams-1814/$HARNESS:$TAG"
common=(--build-arg "HIGRESS_REGISTRY=$CI_REGISTRY" --build-arg "AGENTTEAMS_CONTROLLER_IMAGE=$controller")

case "$HARNESS" in
    qwenpaw)
        (
            cd "$core"
            OUT_DIR=dist/adapters/qwenpaw ruby "$OLDPWD/harness/adapters/teamharness/scripts/build-qwenpaw-plugin.rb" plugins/teamharness/plugin.yaml
            OUT_DIR=dist/adapters/qwenpaw ruby plugins/workerflow/adapters/qwenpaw/scripts/build-qwenpaw-plugin.rb plugins/workerflow/plugin.yaml
        )
        context=(--build-context "agentteams=$core" --build-context "shared=$core/shared/lib")
        ;;
    hermes)
        context=(--build-context "agentteams=$shared" --build-context "shared=$shared/shared/lib"
                 --build-context "teamharness=$shared/plugins/teamharness"
                 --build-context "teamharness_trace=$shared/qwenpaw/adapters/teamharness")
        ;;
    deepseek)
        context=(--build-context "agentteams=$core" --build-context "shared=$core/shared/lib"
                 --build-context "teamharness=$core/plugins/teamharness")
        ;;
    codex)
        context=(--build-context "at=$core")
        ;;
    claudecode|openhuman)
        context=(--build-context "agentteams=$core")
        ;;
esac

build_image="$image"
if [[ "$HARNESS" == codex && "${ASSEMBLY_RELEASE:-0}" == 1 ]]; then
    build_image="${image}-source"
fi
docker buildx build --load --progress=plain --metadata-file "$artifact/buildkit.json" \
    --label "org.opencontainers.image.revision=$HARNESS_REF" \
    --label "io.agentteams.core-shared.revision=$source_ref" \
    "${common[@]}" "${context[@]}" -t "$build_image" harness
if [[ "$build_image" != "$image" ]]; then
    docker build --build-arg "CODEX_IMAGE=$build_image" --build-arg "CONTROLLER_IMAGE=$controller" \
        -f "$core/scripts/release/Dockerfile.codex" -t "$image" "$core"
fi
manifest=
if docker image save "$image" | tar -xOf - index.json > "$artifact/image-index.json"; then
    manifest="$(jq -r '.manifests[0].digest // empty' "$artifact/image-index.json")"
fi
jq -n --arg harness "$HARNESS_REF" --arg core "$CORE_REF" --arg shared "$source_ref" \
    --arg image "$image" --arg id "$(docker inspect "$image" --format '{{.Id}}')" \
    --arg manifest "$manifest" \
    --arg infra "$(docker image inspect "agentteams/agentteams-embedded:$TAG" --format '{{.Id}}')" \
    '{harness:$harness,core:$core,shared_core:$shared,image:$image,image_id:$id,manifest_digest:$manifest,infra_image_id:$infra}' \
    | tee "$artifact/provenance.json"
