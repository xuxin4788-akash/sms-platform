#!/usr/bin/env bash
# Only stop the former gateway from this Compose project. Keep the container
# and its named volumes intact so archived recordings remain recoverable.
set -euo pipefail
project_label='{{index .Config.Labels "com.docker.compose.project"}}'
project=$(docker inspect --type container --format "$project_label" sms-platform-app)
if [[ -z "$project" || "$project" == "<no value>" ]]; then
    echo "Cannot verify Compose project" >&2
    exit 1
fi
gateway=$(docker ps -aq --no-trunc \
    --filter 'name=^/sms-platform-asterisk$' \
    --filter "label=com.docker.compose.project=$project" \
    --filter 'label=com.docker.compose.service=asterisk')
if [[ -n "$gateway" ]]; then
    state='{{.State.Running}} {{.HostConfig.RestartPolicy.Name}}'
    if [[ $(docker inspect --format "$state" "$gateway") != "false no" ]]; then
        docker update --restart=no "$gateway"
        docker stop "$gateway"
        [[ $(docker inspect --format "$state" "$gateway") == "false no" ]]
    fi
fi
