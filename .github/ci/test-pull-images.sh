#!/usr/bin/env bash
set -euo pipefail

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export calls="$scratch/calls" cache="$scratch/cache"
export PATH="$scratch:$PATH"

cat > "$scratch/docker" <<'DOCKER'
#!/usr/bin/env bash
set -euo pipefail

case "$1" in
  image)
    [[ "$2" == inspect ]]
    grep -Fxq -- "$3" "$cache"
    ;;
  pull)
    printf 'pull %s\n' "$2" >> "$calls"
    case "$MOCK_REGISTRY:$2" in
      ecr:public.ecr.aws/docker/library/*) ;;
      hub:docker.io/library/*) printf '%s\n' "${2#docker.io/library/}" >> "$cache" ;;
      *) exit 1 ;;
    esac
    ;;
  tag)
    printf 'tag %s %s\n' "$2" "$3" >> "$calls"
    printf '%s\n' "$3" >> "$cache"
    ;;
  *) exit 2 ;;
esac
DOCKER

cat > "$scratch/sleep" <<'SLEEP'
#!/usr/bin/env bash
printf 'sleep %s\n' "$*" >> "$calls"
SLEEP
chmod +x "$scratch/docker" "$scratch/sleep"

postgres=postgres:18
python=python:3.14-slim-trixie
ecr=public.ecr.aws/docker/library
hub=docker.io/library

reset_fixture() {
  export MOCK_REGISTRY="$1"
  : > "$calls"
  : > "$cache"
}

assert_calls() {
  local expected=$1 actual
  actual=$(<"$calls")
  if [[ "$actual" != "$expected" ]]; then
    printf 'Expected calls:\n%s\nActual calls:\n%s\n' "$expected" "$actual" >&2
    exit 1
  fi
}

reset_fixture unavailable
printf '%s\n' "$postgres" > "$cache"
bash .github/ci/pull-images.sh "$postgres"
assert_calls ''

reset_fixture ecr
bash .github/ci/pull-images.sh "$postgres"
assert_calls "pull $ecr/$postgres
tag $ecr/$postgres $postgres"
: > "$calls"
bash .github/ci/pull-images.sh "$postgres"
assert_calls ''

reset_fixture hub
bash .github/ci/pull-images.sh "$postgres"
assert_calls "pull $ecr/$postgres
pull $hub/$postgres"

reset_fixture ecr
bash .github/ci/pull-images.sh "$postgres" "$python"
for image in "$postgres" "$python"; do
  grep -Fx -- "pull $ecr/$image" "$calls" >/dev/null
  grep -Fx -- "$image" "$cache" >/dev/null
done

reset_fixture unavailable
if bash .github/ci/pull-images.sh "$postgres"; then
  printf 'Expected failure after both registries stayed unavailable\n' >&2
  exit 1
fi
assert_calls "pull $ecr/$postgres
pull $hub/$postgres
sleep 5
pull $ecr/$postgres
pull $hub/$postgres
sleep 15
pull $ecr/$postgres
pull $hub/$postgres"

printf 'Image pull tests passed\n'
