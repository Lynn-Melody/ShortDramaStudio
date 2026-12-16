#!/usr/bin/env bash
# Prepare official images for Compose and the Docker driver's local image store.
set -euo pipefail

pull_image() {
  local image=$1 registry source delay
  if docker image inspect "$image" >/dev/null 2>&1; then
    echo "Using local $image"
    return
  fi

  for delay in 0 5 15; do
    if (( delay )); then sleep "$delay"; fi
    for registry in public.ecr.aws/docker/library docker.io/library; do
      source="$registry/$image"
      if timeout 90s docker pull "$source"; then
        if [[ $registry != docker.io/library ]]; then
          docker tag "$source" "$image"
        fi
        return 0
      fi
      echo "Pull failed for $source" >&2
    done
  done
  echo "All sources failed for $image" >&2
  return 1
}

for image in "${@:?expected at least one official image tag}"; do
  pull_image "$image"
done
