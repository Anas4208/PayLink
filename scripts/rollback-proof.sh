#!/usr/bin/env bash
#
# Prove that a deploy which does not come up healthy puts the previous image
# back on its own. Run it on a machine where Docker is running:
#
#   ./scripts/rollback-proof.sh
#
# What it does, stopping at the first step that does not behave:
#
#   1. Deploys the commit you are on, so there is a known-good version live and
#      recorded in .deploy/live_sha.
#   2. Creates a throwaway branch whose only change is the command the
#      container starts: uvicorn is pointed at a module that does not exist. The
#      image still builds, so nothing catches it until the container runs, which
#      is exactly the case a health check exists for. No file under src/ is
#      touched and nothing is committed on your branch.
#   3. Deploys that commit. The container exits immediately, /health never
#      answers UP, and deploy.sh rolls back by itself.
#   4. Checks the outcome: the deploy exited 1, it said it rolled back, the
#      commit from step 1 is live again, its image is the one running, and
#      /health answers UP.
#   5. Deletes the throwaway branch and the image built for it, and leaves the
#      stack on the commit from step 1.
#
# The whole run is also written to .deploy/rollback-proof.log.

set -euo pipefail

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

HEALTH_URL="http://localhost:8000/health"
# Short on purpose: the point is that the timeout expires and the rollback
# starts, not how long a real deploy waits.
PROOF_TIMEOUT=${PAYLINK_PROOF_TIMEOUT:-30}
LIVE_FILE=$ROOT/.deploy/live_sha
LOG=$ROOT/.deploy/rollback-proof.log

COMPOSE_FILES=(-f docker-compose.yml -f docker-compose.deploy.yml)

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nFAIL: %s\n' "$*" >&2; exit 1; }
short() { printf '%s' "${1:0:12}"; }

health_up() {
	curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"UP"'
}

live_sha() {
	if [ -f "$LIVE_FILE" ]; then tr -d '[:space:]' <"$LIVE_FILE"; fi
}

running_image() {
	local cid sha
	# docker-compose.deploy.yml refuses to resolve without PAYLINK_SHA, and it
	# resolves every command, not only `up`: `ps` needs it too, and a Compose
	# call without it fails before it can print a container id. deploy.sh wraps
	# its calls in a function that sets it; this asks for the image of the commit
	# that is live, which is the one the check below expects to see.
	sha=$(live_sha)
	[ -n "$sha" ] || return 1
	cid=$(PAYLINK_SHA=$sha docker compose "${COMPOSE_FILES[@]}" ps -q app)
	[ -n "$cid" ] || return 1
	docker inspect --format '{{.Config.Image}}' "$cid"
}

cleanup() {
	local code=$?
	set +e
	cd "$ROOT"
	if [ "$(git rev-parse --abbrev-ref HEAD)" = "${BROKEN_BRANCH:-none}" ]; then
		git checkout -q "$BASE_REF" || warn_stuck
	fi
	if [ -n "${BROKEN_BRANCH:-}" ]; then
		git branch -D "$BROKEN_BRANCH" >/dev/null 2>&1
	fi
	if [ -n "${BROKEN_SHA:-}" ]; then
		# Every runnable component has its own image now, so the broken commit
		# left three behind, not one.
		local name
		for name in paylink paylink-notifications paylink-reconciliation; do
			docker image rm -f "$name:$BROKEN_SHA" >/dev/null 2>&1
		done
	fi
	exit "$code"
}

warn_stuck() {
	printf 'warning: could not leave the throwaway branch %s. Your work is untouched; run: git checkout %s\n' "$BROKEN_BRANCH" "$BASE_REF" >&2
}

# --- preconditions ---------------------------------------------------------

command -v docker >/dev/null 2>&1 || fail "docker is not installed. Run ./scripts/setup.sh first."
docker info >/dev/null 2>&1 || fail "the Docker daemon is not answering. Start Docker Desktop (or dockerd), then run this again."
command -v curl >/dev/null 2>&1 || fail "curl is not installed; the health check is a curl call."
[ -f .env ] || fail ".env is missing. Run ./scripts/setup.sh first."
if [ -n "$(git status --porcelain --untracked-files=normal)" ]; then
	git status --short >&2
	fail "the working tree has uncommitted changes. The proof commits a throwaway branch, so it starts from a clean tree."
fi

BASE_BRANCH=$(git rev-parse --abbrev-ref HEAD)
BASE_SHA=$(git rev-parse HEAD)
if [ "$BASE_BRANCH" = "HEAD" ]; then BASE_REF=$BASE_SHA; else BASE_REF=$BASE_BRANCH; fi
BROKEN_BRANCH="rollback-proof/broken-$$"
BROKEN_SHA=""

mkdir -p "$ROOT/.deploy"
: >"$LOG"
trap cleanup EXIT

say "rollback proof: known-good commit $(short "$BASE_SHA") on $BASE_BRANCH"
say "full output: $LOG"

# --- 1. a known-good deploy ------------------------------------------------

step "1/5 deploy $(short "$BASE_SHA") so there is a version worth going back to"
if ! ./scripts/deploy.sh 2>&1 | tee -a "$LOG"; then
	fail "the first deploy did not succeed, so there is nothing to roll back to. Fix it and run this again."
fi
[ "$(live_sha)" = "$BASE_SHA" ] || fail ".deploy/live_sha says '$(live_sha)', expected $BASE_SHA"
health_up || fail "$HEALTH_URL is not UP after a good deploy"
say "known good: $(short "$BASE_SHA") is live and healthy"

# --- 2. a build that only fails when it runs -------------------------------

step "2/5 create a throwaway commit that builds but cannot serve /health"
git checkout -q -b "$BROKEN_BRANCH"
# The one change: the container starts uvicorn on a module that does not exist.
# `sed -i.bak` is the spelling that works on both GNU sed and the BSD sed that
# ships with macOS.
sed -i.bak 's|src\.app:app|src.missing_module:app|' Dockerfile
rm -f Dockerfile.bak
grep -q 'src\.missing_module:app' Dockerfile || fail "could not write the broken Dockerfile"
git add Dockerfile
git -c user.name="${GIT_AUTHOR_NAME:-Rollback Proof}" \
	-c user.email="${GIT_AUTHOR_EMAIL:-rollback-proof@localhost}" \
	commit -qm "rollback proof: start uvicorn on a module that does not exist"
BROKEN_SHA=$(git rev-parse HEAD)
say "broken commit: $(short "$BROKEN_SHA") on $BROKEN_BRANCH (Dockerfile only, nothing under src/)"

# --- 3. deploy the broken commit and let it fail ---------------------------

step "3/5 deploy $(short "$BROKEN_SHA") and wait for the health check to give up"
set +e
PAYLINK_HEALTH_TIMEOUT=$PROOF_TIMEOUT ./scripts/deploy.sh 2>&1 | tee -a "$LOG"
broken_exit=${PIPESTATUS[0]}
set -e

# The build has to have succeeded, or the rollback would have been triggered by
# a build failure instead of by the health check, which proves nothing.
docker image inspect "paylink:$BROKEN_SHA" >/dev/null 2>&1 ||
	fail "the broken commit did not build, so this proved nothing about the health check. See $LOG"
grep -q 'did not report UP within' "$LOG" ||
	fail "the health check never timed out, so the rollback was not caused by an unhealthy deploy. See $LOG"
[ "$broken_exit" -eq 1 ] ||
	fail "the broken deploy exited $broken_exit, expected 1 (deploy failed, previous version restored). See $LOG"
grep -q 'Rolled back:' "$LOG" ||
	fail "the broken deploy did not report a rollback. See $LOG"
say "the broken deploy exited 1 and reported the rollback"

# --- 4. the outcome --------------------------------------------------------

step "4/5 check that the previous image is the one live again"
[ "$(live_sha)" = "$BASE_SHA" ] ||
	fail ".deploy/live_sha says '$(live_sha)', expected the known-good $BASE_SHA"
image=$(running_image) || fail "no app container is running"
[ "$image" = "paylink:$BASE_SHA" ] ||
	fail "the app container is running $image, expected paylink:$BASE_SHA"
health_up || fail "$HEALTH_URL is not UP after the rollback"
say "live commit: $(live_sha)"
say "running image: $image"
say "health: $HEALTH_URL -> {\"status\":\"UP\"}"

# --- 5. leave the machine as it was ---------------------------------------

step "5/5 remove the throwaway branch and its image"
git checkout -q "$BASE_REF"
git branch -D "$BROKEN_BRANCH" >/dev/null
docker image rm -f "paylink:$BROKEN_SHA" >/dev/null 2>&1 || true
BROKEN_BRANCH=""
BROKEN_SHA=""
say "back on $BASE_REF, throwaway branch and image removed"

say ""
say "PASS: a deploy that never became healthy was rolled back to paylink:$(short "$BASE_SHA") by itself, and that image answers $HEALTH_URL."
