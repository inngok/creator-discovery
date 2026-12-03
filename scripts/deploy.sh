#!/usr/bin/env bash
set -euo pipefail

deploy_path="${1:?Missing deployment directory}"
commit="${2:?Missing deployment commit SHA}"
branch="${3:?Missing deployment branch}"
api_service="${4:?Missing API systemd service name}"
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo 'Invalid commit SHA' >&2; exit 1; }
[[ "$api_service" =~ ^[a-zA-Z0-9_.@-]+\.service$ ]] || { echo 'Invalid API service name' >&2; exit 1; }
cd "$deploy_path"
exec 9>.git/deploy.lock
flock -n 9 || { echo 'Another deployment is running' >&2; exit 1; }
test -f .env
test -x venv/bin/python
services=("$api_service" crawler-worker.service crawler-beat.service)
for service in "${services[@]}"; do
  [[ "$(systemctl show --property=LoadState --value "$service")" == loaded ]] || {
    echo "Missing systemd service: $service" >&2; exit 1;
  }
done
git diff --quiet
git diff --cached --quiet
git fetch origin "$branch"
if [[ "$(git rev-parse FETCH_HEAD)" != "$commit" ]]; then
  echo 'Branch has moved; run the workflow for its latest commit.' >&2
  exit 1
fi
previous_commit="$(git rev-parse HEAD)"
if git merge-base --is-ancestor HEAD "$commit" 2>/dev/null; then
  git merge --ff-only "$commit"
else
  echo "Non-fast-forward update (history was rebased/force-pushed). Resetting HEAD to $commit (previous: $previous_commit)"
  git reset --hard "$commit"
fi
echo "Deploying $commit (previous commit: $previous_commit)"
venv/bin/python -m pip install -r requirements.txt
venv/bin/python -m pip check
venv/bin/python -m compileall -q app main.py
# Use the same thread worker entrypoint as Docker. The app reads the bounded
# CELERY_WORKER_CONCURRENCY setting from .env (default 3, maximum 4); an old
# hard-coded --concurrency=1 in the host unit must not silently override it.
worker_dropin=/etc/systemd/system/crawler-worker.service.d
install -m 755 -d "$worker_dropin"
worker_slots=$(venv/bin/python -c 'from dotenv import load_dotenv; load_dotenv(); from app.core.crawl_concurrency import worker_concurrency; print(worker_concurrency())')
worker_node="crawler@$(hostname)"
# Repair the legacy drop-in created by the first parallelism deployment.
if [ -f "$worker_dropin/20-bounded-concurrency.conf" ]; then
  printf '[Service]\nWorkingDirectory=%s\n' "$deploy_path" > "$worker_dropin/20-bounded-concurrency.conf"
fi
cat > "$worker_dropin/zz-bounded-concurrency.conf" <<EOF
[Service]
WorkingDirectory=$deploy_path
ExecStart=
ExecStart="$deploy_path/venv/bin/python" -m celery -A app.workers.celery_app worker --hostname=$worker_node --loglevel=info --pool=threads --concurrency=$worker_slots -Q preflight_queue,deep_crawl_queue,default,celery
EOF
systemd-analyze verify /etc/systemd/system/crawler-worker.service
systemctl daemon-reload
echo 'Crawler resources and effective concurrency settings:'
free -m
nproc
venv/bin/python -c 'from app.core.crawl_concurrency import profile_concurrency,worker_concurrency; from dotenv import load_dotenv; load_dotenv(); print("Worker slots:",worker_concurrency(),"Profile checks per batch:",profile_concurrency())'
systemctl restart "${services[@]}"
systemctl show crawler-worker.service -p MainPID -p DropInPaths

all_services_active() {
  local service
  for service in "${services[@]}"; do
    systemctl is-active --quiet "$service" || return 1
  done
}

for attempt in $(seq 1 30); do
  if all_services_active && \
    venv/bin/python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/openapi.json", timeout=5)' \
    >/dev/null 2>&1; then
    venv/bin/python -m scripts.check_worker_concurrency
    echo "Deployment successful: $commit"
    exit 0
  fi
  sleep 5
done
systemctl --no-pager --full status "${services[@]}" || true
echo "Deployment check failed. Previous commit: $previous_commit; inspect services before manual rollback." >&2
exit 1
