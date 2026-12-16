#!/usr/bin/env bash
#
# Deploy PayLink on this machine, and put the previous version back if the new
# one does not come up healthy.
#
#   ./scripts/setup.sh     once, after cloning
#   ./scripts/deploy.sh    every deploy
#
# A deploy is six steps, and the last one is the reason this script exists:
#
#   1. Build every runnable component's image for the commit being deployed and
#      tag each with that commit: paylink:<sha>, paylink-notifications:<sha>,
#      paylink-reconciliation:<sha>, never `latest`. A tag that names the commit
#      is what makes a rollback possible: the previous images are still on the
#      machine, so going back is a swap, not a rebuild from source that has
#      moved on since.
#   2. Start the database and wait until it reports healthy.
#   3. Apply db/migrations and db/seeds with the new image, so a migration that
#      fails stops the deploy before the app container is replaced.
#   4. Start the stack on the new image.
#   5. Poll GET /health until it answers {"status":"UP"} or the timeout expires.
#   6. If it is UP, write the commit into .deploy/live_sha. That file is how the
#      next deploy knows which image to put back. If it is not UP, or any step
#      above failed, put back the image named in .deploy/live_sha, wait for that
#      one to report healthy, and exit non-zero.
#
# Exit codes: 0 deployed and healthy; 1 deploy failed and the previous version
# is healthy again (or there was no previous version to go back to); 2 the
# rollback itself did not come up healthy and the stack needs a person.

set -euo pipefail

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

COMPOSE_FILES=(-f docker-compose.yml -f docker-compose.deploy.yml)
# The overlay takes the image tag from PAYLINK_SHA and refuses to run without
# it, and Compose resolves that for every command, not only `up`: `ps` and
# `logs` fail too. So every call goes through this function, which passes the
# commit the deploy is currently working with.
COMPOSE_SHA=""
compose() { PAYLINK_SHA=$COMPOSE_SHA docker compose "${COMPOSE_FILES[@]}" "$@"; }

# Every runnable component has its own Dockerfile and its own image (the brief
# asks for one Dockerfile per component), so a deploy builds and tags all of
# them, and a rollback has to put all of them back. The list is what preflight
# checks and what build_image builds: add a component here and the rest follows.
# The four mock billers are components like any other: a deploy that left them on
# an old image would be a stack paying through code that was replaced.
IMAGES=(paylink paylink-notifications paylink-reconciliation paylink-electroco paylink-aquaco paylink-topupnet paylink-netco)

# A function, not an associative array: macOS still ships bash 3.2, where
# `declare -A` does not exist, and a teammate deploying from a Mac has to get the
# same behaviour as CI.
dockerfile_for() {
	case "$1" in
	paylink) printf 'Dockerfile' ;;
	paylink-notifications) printf 'Dockerfile.notifications' ;;
	paylink-reconciliation) printf 'Dockerfile.reconciliation' ;;
	paylink-electroco) printf 'Dockerfile.electroco' ;;
	paylink-aquaco) printf 'Dockerfile.aquaco' ;;
	paylink-topupnet) printf 'Dockerfile.topupnet' ;;
	paylink-netco) printf 'Dockerfile.netco' ;;
	*) die "no Dockerfile is registered for image $1" ;;
	esac
}
# The services those images run as, for the check that the stack is really on the
# image this deploy built.
SERVICES=(app notifications reconciliation electroco aquaco topupnet netco)

STATE_DIR=$ROOT/.deploy
LIVE_FILE=$STATE_DIR/live_sha
HISTORY_FILE=$STATE_DIR/history.log

# Matches the published port in docker-compose.yml. Changing it there means
# changing it here: the health check has to call the port the app answers on.
HEALTH_URL="http://localhost:8000/health"
HEALTH_TIMEOUT=${PAYLINK_HEALTH_TIMEOUT:-90}
HEALTH_INTERVAL=${PAYLINK_HEALTH_INTERVAL:-2}

ROLLING_BACK=0

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit "${2:-1}"; }
short() { printf '%s' "${1:0:12}"; }

usage() {
	cat <<'EOF'
Deploy PayLink on this machine, health check and rollback included.

  ./scripts/deploy.sh            build the commit at HEAD, deploy it, verify it
  ./scripts/deploy.sh --help     this text

The image is tagged with the commit: paylink:<git sha>, never latest.
.deploy/live_sha records the commit that is live, so the next deploy knows
which image to put back if its own health check fails.

Environment:
  PAYLINK_HEALTH_TIMEOUT=90      seconds to wait for /health before rolling back
  PAYLINK_HEALTH_INTERVAL=2      seconds between health attempts
EOF
}

preflight() {
	command -v docker >/dev/null 2>&1 || die "docker is not installed. ./scripts/setup.sh lists what a deploy needs."
	docker info >/dev/null 2>&1 || die "the Docker daemon is not answering. Start Docker Desktop (or dockerd), then run this again."
	docker compose version >/dev/null 2>&1 || die "docker compose v2 is not available. ./scripts/setup.sh lists what a deploy needs."
	command -v curl >/dev/null 2>&1 || die "curl is not installed; the health check is a curl call."
	command -v git >/dev/null 2>&1 || die "git is not installed; the image tag comes from the commit."
	git rev-parse --git-dir >/dev/null 2>&1 || die "$ROOT is not a git checkout, so there is no commit to tag the image with."

	SHA=$(git rev-parse HEAD)
	BRANCH=$(git rev-parse --abbrev-ref HEAD)

	# The image is tagged with the commit, so the tree has to be that commit:
	# an image built from a dirty tree would claim to be code it does not
	# contain, and a rollback to it later would restore the wrong thing.
	local dirty
	dirty=$(git status --porcelain --untracked-files=normal)
	if [ -n "$dirty" ]; then
		printf '%s\n' "$dirty" >&2
		die "the working tree has uncommitted changes. Commit or stash them, then deploy: the image is tagged with the commit, so it has to match it."
	fi

	PREVIOUS_SHA=""
	if [ -f "$LIVE_FILE" ]; then
		PREVIOUS_SHA=$(tr -d '[:space:]' <"$LIVE_FILE")
	fi
	if [ -n "$PREVIOUS_SHA" ]; then
		local name
		for name in "${IMAGES[@]}"; do
			docker image inspect "$name:$PREVIOUS_SHA" >/dev/null 2>&1 ||
				die "the live commit $(short "$PREVIOUS_SHA") has no $name image here ($name:$PREVIOUS_SHA is missing), so a failed deploy could not be rolled back. Rebuild it (git checkout $PREVIOUS_SHA && ./scripts/deploy.sh), or remove .deploy/live_sha if this machine is starting over."
		done
	fi
}

build_image() {
	step "build every image from commit $(short "$SHA") on $BRANCH"
	local name
	for name in "${IMAGES[@]}"; do
		docker build \
			--label "org.opencontainers.image.revision=$SHA" \
			--label "org.opencontainers.image.title=$name" \
			-f "$(dockerfile_for "$name")" \
			-t "$name:$SHA" .
	done
}

start_db() {
	step "start the database and wait for it to report healthy"
	compose up -d --wait db
}

apply_migrations() {
	step "apply db/migrations and db/seeds with paylink:$(short "$SHA")"
	compose run --rm --no-deps migrate
}

start_app() {
	step "start the stack on paylink:$(short "$SHA")"
	compose up -d --no-build
}

# The health endpoint is the same in every version, so a healthy answer alone
# does not say which image answered it. This does: every container this deploy
# started has to be running the image it built. The two workers are checked as
# well as the app, because a worker left on an old image is a notification that
# goes out from the code that was replaced.
assert_running_image() {
	local sha=$1 service name cid image
	for service in "${SERVICES[@]}"; do
		case "$service" in
		app) name=paylink ;;
		notifications) name=paylink-notifications ;;
		reconciliation) name=paylink-reconciliation ;;
		electroco) name=paylink-electroco ;;
		aquaco) name=paylink-aquaco ;;
		topupnet) name=paylink-topupnet ;;
		netco) name=paylink-netco ;;
		esac
		cid=$(compose ps -q "$service")
		if [ -z "$cid" ]; then
			warn "no $service container is running"
			return 1
		fi
		image=$(docker inspect --format '{{.Config.Image}}' "$cid")
		if [ "$image" != "$name:$sha" ]; then
			warn "the $service container is running $image, not $name:$sha"
			return 1
		fi
		say "running image: $image ($service)"
	done
}

poll_health() {
	local deadline attempts body
	deadline=$(($(date +%s) + HEALTH_TIMEOUT))
	attempts=0
	while :; do
		attempts=$((attempts + 1))
		body=$(curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null || true)
		if printf '%s' "$body" | grep -q '"status"[[:space:]]*:[[:space:]]*"UP"'; then
			say "health: $HEALTH_URL answered {\"status\":\"UP\"} after $attempts attempt(s)"
			return 0
		fi
		if [ "$(date +%s)" -ge "$deadline" ]; then
			warn "health: $HEALTH_URL did not report UP within ${HEALTH_TIMEOUT}s (last answer: ${body:-no answer})"
			return 1
		fi
		sleep "$HEALTH_INTERVAL"
	done
}

record_success() {
	mkdir -p "$STATE_DIR"
	printf '%s\n' "$SHA" >"$LIVE_FILE"
	printf '%s deployed %s image=paylink:%s healthy\n' \
		"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$SHA" "$SHA" >>"$HISTORY_FILE"
}

rollback() {
	ROLLING_BACK=1
	set +e
	warn "deploy of $(short "$SHA") did not come up healthy"

	step "the last 40 log lines from the app container that failed"
	compose logs --no-color --tail=40 app

	if [ -z "$PREVIOUS_SHA" ]; then
		warn "there is no previous version in .deploy/live_sha, so there is nothing to roll back to: this was the first deploy here."
		warn "the stack is left as it is. Fix the problem and run ./scripts/deploy.sh again, or stop it with 'docker compose down'."
		exit 1
	fi

	step "roll back to paylink:$(short "$PREVIOUS_SHA"), the last commit that passed a health check"
	COMPOSE_SHA=$PREVIOUS_SHA
	compose up -d --no-build
	assert_running_image "$PREVIOUS_SHA" || warn "could not confirm the rolled-back container is running paylink:$PREVIOUS_SHA"

	if poll_health; then
		mkdir -p "$STATE_DIR"
		printf '%s rolled back %s -> %s image=paylink:%s healthy\n' \
			"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$SHA" "$PREVIOUS_SHA" "$PREVIOUS_SHA" >>"$HISTORY_FILE"
		say ""
		say "Rolled back: $(short "$SHA") never became healthy. $(short "$PREVIOUS_SHA") is live again and answers $HEALTH_URL."
		exit 1
	fi

	warn "the rollback to $(short "$PREVIOUS_SHA") did not come up healthy either"
	warn "the stack needs a person: docker compose logs app"
	exit 2
}

on_error() {
	local code=$? line=$1
	if [ "$ROLLING_BACK" = 1 ]; then
		exit "$code"
	fi
	warn "a step failed at line $line (exit $code)"
	rollback
}

main() {
	case "${1:-}" in
	-h | --help)
		usage
		exit 0
		;;
	"") ;;
	*)
		usage >&2
		die "unknown argument: $1" 2
		;;
	esac

	preflight
	COMPOSE_SHA=$SHA
	trap 'on_error $LINENO' ERR

	if [ -n "$PREVIOUS_SHA" ]; then
		say "live now: $(short "$PREVIOUS_SHA") (the image to roll back to if this deploy fails)"
	else
		say "live now: nothing recorded in .deploy/live_sha. This is the first deploy here, so there is no image to roll back to."
	fi

	build_image
	start_db
	apply_migrations
	start_app
	assert_running_image "$SHA"

	if poll_health; then
		record_success
		step "deployed"
		say "commit   $SHA ($BRANCH)"
		local name tags=""
		for name in "${IMAGES[@]}"; do tags="$tags $name:$SHA"; done
		say "images  $tags"
		say "health   $HEALTH_URL -> {\"status\":\"UP\"}"
		say "recorded $LIVE_FILE, the image the next deploy rolls back to"
		exit 0
	fi

	rollback
}

main "$@"
