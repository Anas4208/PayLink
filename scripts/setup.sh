#!/usr/bin/env bash
#
# The first of the two commands a fresh clone needs:
#
#   ./scripts/setup.sh
#   ./scripts/deploy.sh
#
# It changes nothing in the repository and it is safe to run again: it checks
# that the tools a deploy uses are here, and it creates the local, git-ignored
# .env that Compose reads, with a TopUpNet callback secret filled in. Without
# that secret src/api/callbacks.py refuses every callback with a 401, which
# looks like a broken endpoint rather than an unset variable.

set -euo pipefail

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

say() { printf '%s\n' "$*"; }
ok() { printf '  ok    %s\n' "$*"; }
bad() { printf '  miss  %s\n' "$*" >&2; }
die() { printf '\nerror: %s\n' "$*" >&2; exit 1; }

MIN_COMPOSE_MINOR=17 # `docker compose up --wait` arrived in 2.17

say "checking the tools a deploy uses"

command -v git >/dev/null 2>&1 || die "git is not installed."
ok "git $(git --version | awk '{print $3}')"

command -v docker >/dev/null 2>&1 || die "docker is not installed. Install Docker Desktop (macOS/Windows) or Docker Engine, then run this again."
ok "docker $(docker --version | awk '{print $3}' | tr -d ,)"

docker info >/dev/null 2>&1 || die "the Docker daemon is not answering. Start Docker Desktop (or dockerd), then run this again."
ok "the Docker daemon answers"

docker compose version >/dev/null 2>&1 || die "docker compose v2 is not available. It ships with Docker Desktop; on Linux install the docker-compose-plugin package."
# `--short` on newer Compose; older ones only print the full line. Either way
# the version is the last word, without a leading v.
compose_version=$(docker compose version --short 2>/dev/null || docker compose version 2>/dev/null)
compose_version=${compose_version##* }
compose_version=${compose_version#v}
compose_major=${compose_version%%.*}
compose_rest=${compose_version#*.}
compose_minor=${compose_rest%%.*}
if [ "${compose_major:-0}" -lt 2 ] || { [ "${compose_major:-0}" -eq 2 ] && [ "${compose_minor:-0}" -lt "$MIN_COMPOSE_MINOR" ]; }; then
	die "docker compose $compose_version is too old: the deploy waits on the database with 'docker compose up --wait', which needs 2.$MIN_COMPOSE_MINOR or newer."
fi
ok "docker compose $compose_version"

command -v curl >/dev/null 2>&1 || die "curl is not installed; the deploy health check is a curl call."
ok "curl"

say ""
say "preparing .env"

if [ -f .env ]; then
	ok ".env is already here, left as it is"
else
	cp .env.example .env
	ok ".env created from .env.example (git-ignored, never committed)"
fi

# The callback secret is the one variable that has to hold a value for the
# callback route to work, and it is the one nobody remembers to fill in.
if grep -q '^PAYLINK_TOPUPNET_CALLBACK_SECRET=$' .env; then
	secret=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null ||
		openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | cut -c1-43 ||
		true)
	if [ -n "${secret:-}" ]; then
		tmp=$(mktemp)
		awk -v s="$secret" '
			/^PAYLINK_TOPUPNET_CALLBACK_SECRET=$/ { print "PAYLINK_TOPUPNET_CALLBACK_SECRET=" s; next }
			{ print }
		' .env >"$tmp" && mv "$tmp" .env
		ok "PAYLINK_TOPUPNET_CALLBACK_SECRET generated in .env"
	else
		printf '  warn  no python3 or openssl here, so .env still has an empty PAYLINK_TOPUPNET_CALLBACK_SECRET: the callback route will refuse every callback with a 401 until you set one.\n'
	fi
else
	ok "PAYLINK_TOPUPNET_CALLBACK_SECRET is already set in .env"
fi

say ""
say "setup done. Next: ./scripts/deploy.sh"
