#!/usr/bin/env bash
# HeadInspect backend deploy - run by the owner ON the server.
# Full procedure, first-time transition and rollback: docs/deploy.md.
#
#   backend/deploy.sh --check        preflight checks + list of incoming commits, changes nothing
#   backend/deploy.sh                deploy origin/main (tag current image, pull, build, up, verify)
#   backend/deploy.sh rebuild        build + start the current checkout without pulling (first deploy)
#   backend/deploy.sh rollback TAG   put backend-api:TAG back as :latest and restart (e.g. prev-c8ba6ce)
#   backend/deploy.sh images         list backend-api image tags available for rollback
#
# No secrets and no host-specific values live here: everything is derived from
# the repository location. Never sends the daily report email.
set -euo pipefail

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$BACKEND_DIR")"
IMAGE="backend-api"                       # compose default: <project>-<service>
VOLUME="backend_headinspect-stats"        # compose default: <project>_headinspect-stats
HEALTH_URL="http://127.0.0.1:8000/health"
DEPLOY_LOG="${HEADINSPECT_DEPLOY_LOG:-$HOME/headinspect-deploy.log}"
REQUIRED_ENV=(HEADINSPECT_REPORT_TO HEADINSPECT_SMTP_HOST HEADINSPECT_SMTP_PORT
              HEADINSPECT_SMTP_USER HEADINSPECT_SMTP_PASSWORD HEADINSPECT_SMTP_FROM
              HEADINSPECT_SMTP_TLS)
MIN_FREE_DISK_MB=1500
WARN_AVAILABLE_MEM_MB=250

say()  { printf '\n==> %s\n' "$*"; }
ok()   { printf '    OK   %s\n' "$*"; }
warn() { printf '    WARN %s\n' "$*"; }
die()  { printf '\nSTOP: %s\n' "$*" >&2; exit 1; }
log()  { printf '%s %s\n' "$(date '+%F %T %Z')" "$*" >> "$DEPLOY_LOG"; }

cd "$BACKEND_DIR"

preflight() {
    say "Preflight checks"
    [ "$(basename "$BACKEND_DIR")" = "backend" ] \
        || die "compose project name comes from the directory name; it must be 'backend' (volume $VOLUME)"
    ok "directory name: backend"

    local branch
    branch="$(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD)"
    [ "$branch" = "main" ] || die "server checkout is on '$branch', expected main"
    ok "branch: main ($(git -C "$REPO_DIR" rev-parse --short HEAD))"

    if [ -n "$(git -C "$REPO_DIR" status --porcelain --untracked-files=no)" ]; then
        git -C "$REPO_DIR" status --short --untracked-files=no >&2
        die "working tree has local changes - see 'First deploy: transition' in docs/deploy.md"
    fi
    ok "working tree clean"

    [ -f .env ] || die "backend/.env is missing (template: backend/.env.example) - stats/SMTP report would be disabled"
    local mode missing=()
    mode="$(stat -c '%a' .env)"
    [ "$mode" = "600" ] && ok ".env present, mode 600" || warn ".env mode is $mode, expected 600 (chmod 600 backend/.env)"
    for name in "${REQUIRED_ENV[@]}"; do
        grep -qE "^${name}=" .env || missing+=("$name")
    done
    [ ${#missing[@]} -eq 0 ] || die ".env lacks: ${missing[*]}"
    ok ".env has all ${#REQUIRED_ENV[@]} required names (values not printed)"

    docker volume inspect "$VOLUME" >/dev/null 2>&1 \
        || die "volume $VOLUME not found - deploying would start with an EMPTY statistics DB"
    ok "volume $VOLUME exists"

    # Captured, never printed (the rendered config contains .env values).
    # Not piped into "grep -q": with pipefail an early grep exit = SIGPIPE = false failure.
    local cfg
    cfg="$(docker compose config 2>/dev/null)" || die "docker compose config failed"
    grep -q '/data/headinspect-stats.db' <<<"$cfg" \
        || die "compose config has no HEADINSPECT_STATS_DB - statistics would be disabled"
    grep -q "source: headinspect-stats" <<<"$cfg" \
        || die "compose config does not mount the headinspect-stats volume"
    ok "docker compose config valid (stats DB + volume configured)"

    local free_mb avail_mb
    free_mb="$(df -Pm "$BACKEND_DIR" | awk 'NR==2 {print $4}')"
    [ "$free_mb" -ge "$MIN_FREE_DISK_MB" ] || die "only ${free_mb} MB free on disk (need ${MIN_FREE_DISK_MB})"
    ok "disk free: ${free_mb} MB"
    avail_mb="$(free -m | awk '/^Mem:/ {print $7}')"
    if [ "$avail_mb" -lt "$WARN_AVAILABLE_MEM_MB" ]; then
        warn "only ${avail_mb} MB RAM available and no swap: the image build may be OOM-killed"
        warn "consider 'docker builder prune -f' and retrying when no audits are running"
    else
        ok "RAM available: ${avail_mb} MB"
    fi
}

wait_healthy() {
    local i
    for i in $(seq 1 30); do
        if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1; then
            ok "health: $(curl -fsS --max-time 3 "$HEALTH_URL")"
            return 0
        fi
        sleep 2
    done
    return 1
}

postchecks() {
    say "Post-deploy checks"
    local names missing=()
    names="$(docker compose exec -T api env | cut -d= -f1)"
    for name in HEADINSPECT_STATS_DB "${REQUIRED_ENV[@]}"; do
        grep -qx "$name" <<<"$names" || missing+=("$name")
    done
    [ ${#missing[@]} -eq 0 ] && ok "container env has stats + SMTP variables (names only)" \
        || warn "container env lacks: ${missing[*]}"
    local mounts
    mounts="$(docker inspect headinspect-api --format '{{range .Mounts}}{{.Name}} {{end}}')"
    grep -qw "$VOLUME" <<<"$mounts" \
        && ok "volume $VOLUME mounted at /data" || warn "volume $VOLUME is NOT mounted"
    docker compose exec -T api test -f /data/headinspect-stats.db \
        && ok "stats DB file present" || warn "stats DB file not found at /data/headinspect-stats.db"
    docker compose exec -T api python -c "import app.daily_report" \
        && ok "app.daily_report imports (report NOT sent)" || warn "app.daily_report failed to import"
}

restart_with() {   # $1 = image tag to run as :latest
    docker tag "$IMAGE:$1" "$IMAGE:latest"
    docker compose up -d --no-build api
}

cmd_check() {
    preflight
    say "Incoming commits (origin/main)"
    git -C "$REPO_DIR" fetch --quiet origin main
    git -C "$REPO_DIR" log --oneline HEAD..origin/main || true
    git -C "$REPO_DIR" diff --stat HEAD..origin/main -- backend || true
    echo; echo "Check only - nothing was changed."
}

tag_rollback() {   # $1 = rollback tag name
    say "Tagging the running image for rollback: $IMAGE:$1"
    if docker image inspect "$IMAGE:latest" >/dev/null 2>&1; then
        docker tag "$IMAGE:latest" "$IMAGE:$1"
        ok "rollback target: $IMAGE:$1"
    else
        warn "no $IMAGE:latest image yet - nothing to roll back to"
    fi
}

build_and_switch() {   # $1 = rollback tag, $2 = code commit before, $3 = code commit now
    local rb="$1" before="$2" new="$3"
    say "Building image (the running container keeps serving meanwhile)"
    if ! docker compose build api; then
        log "deploy FAILED at build before=$before new=$new (container untouched)"
        die "build failed; the running container was NOT touched. Code is at $new; to return it: git -C $REPO_DIR reset --hard $before"
    fi
    docker tag "$IMAGE:latest" "$IMAGE:$new"

    say "Starting new container"
    docker compose up -d --no-build api
    if ! wait_healthy; then
        warn "health check failed - rolling the container back to $IMAGE:$rb"
        docker compose logs --tail=50 api >&2 || true
        if docker image inspect "$IMAGE:$rb" >/dev/null 2>&1; then
            restart_with "$rb"
            wait_healthy && ok "rolled back, old version serving" || warn "rollback is not healthy either - investigate now"
        fi
        log "deploy FAILED health before=$before new=$new (container rolled back to $rb)"
        die "deploy failed; container rolled back to $IMAGE:$rb. Code stays at $new - see docs/deploy.md, 'Rollback'"
    fi

    postchecks
    log "deploy OK before=$before new=$new rollback=$rb"
    say "Done: $before -> $new. Rollback if needed: backend/deploy.sh rollback $rb"
}

cmd_deploy() {
    preflight
    local prev new
    prev="$(git -C "$REPO_DIR" rev-parse --short HEAD)"

    say "Fetching origin/main"
    git -C "$REPO_DIR" fetch --quiet origin main
    if [ -z "$(git -C "$REPO_DIR" log --oneline HEAD..origin/main)" ]; then
        echo "Already at origin/main ($prev) - nothing to deploy."
        echo "(To rebuild the current checkout anyway: backend/deploy.sh rebuild)"
        exit 0
    fi
    git -C "$REPO_DIR" log --oneline HEAD..origin/main

    tag_rollback "prev-$prev"
    say "Updating code"
    git -C "$REPO_DIR" pull --ff-only origin main
    new="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    log "deploy start prev=$prev new=$new"
    build_and_switch "prev-$prev" "$prev" "$new"
}

# Build and start the CURRENT checkout without pulling - for the very first
# deploy (deploy.sh only exists on the server after a manual pull) or to
# rebuild the same commit. The running image is tagged prev-<timestamp>,
# since its commit is not known from the checkout.
cmd_rebuild() {
    preflight
    local head rb
    head="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    rb="prev-$(date +%Y%m%d-%H%M%S)"
    tag_rollback "$rb"
    log "rebuild start head=$head"
    build_and_switch "$rb" "$head" "$head"
}

cmd_rollback() {
    local tag="${1:-}"
    [ -n "$tag" ] || die "usage: deploy.sh rollback TAG   (see: deploy.sh images)"
    docker image inspect "$IMAGE:$tag" >/dev/null 2>&1 || die "image $IMAGE:$tag not found"
    say "Rolling back container to $IMAGE:$tag"
    restart_with "$tag"
    wait_healthy || die "rolled-back container is not healthy - investigate (docker compose logs api)"
    postchecks
    log "rollback OK to=$tag code=$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    echo
    echo "Container is on $IMAGE:$tag. The code checkout was NOT changed;"
    echo "align it when convenient (docs/deploy.md, 'Rollback')."
}

case "${1:-deploy}" in
    --check|check) cmd_check ;;
    deploy)        cmd_deploy ;;
    rebuild)       cmd_rebuild ;;
    rollback)      shift; cmd_rollback "${1:-}" ;;
    images)        docker images "$IMAGE" --format '{{.Tag}}\t{{.ID}}\t{{.CreatedSince}}' ;;
    -h|--help|help) sed -n '2,13p' "${BASH_SOURCE[0]}" ;;
    *) die "unknown command: $1 (see --help)" ;;
esac
