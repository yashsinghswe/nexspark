#!/bin/zsh
# Push code changes to the nexSpark server.
#   ./deploy.sh          copy changes; restart the app only if Python files changed (about 3 s)
#   ./deploy.sh --build  rebuild the image too (only needed when requirements.txt changes)
set -e
HOST=${NEXSPARK_HOST:-ubuntu@92.4.89.77}
KEY=~/.ssh/nexspark_oracle
cd "$(dirname "$0")"
changed=$(rsync -az --delete --itemize-changes -e "ssh -i $KEY" \
  --exclude '/data' --exclude '.venv' --exclude '__pycache__' --exclude '*.pre-*' --exclude '*.bak*' \
  --exclude '/.env' --exclude '/.env.*' --exclude '/output' --exclude '/state.db' --exclude '.git' \
  ./ "$HOST":~/nexspark/ | awk '/^[<>c]f/{print $2}')
[ -z "$changed" ] && [ "$1" != "--build" ] && { echo "Nothing changed."; exit 0; }
echo "$changed" | sed 's/^/  updated: /'
if [ "$1" = "--build" ] || echo "$changed" | grep -qE '^(requirements\.txt|Dockerfile|docker-compose\.yml)$'; then
  ssh -i $KEY "$HOST" 'cd ~/nexspark && sg docker -c "docker compose up -d --build" 2>&1 | tail -1'
elif echo "$changed" | grep -qE '^Caddyfile$'; then
  # the Caddyfile is mounted as a single file: a reload keeps reading the old copy, so restart (about 2 s)
  ssh -i $KEY "$HOST" 'cd ~/nexspark && sg docker -c "docker compose restart -t 3 caddy" >/dev/null 2>&1'
  echo "Restarted the web server."
  if echo "$changed" | grep -qE '\.py$'; then
    ssh -i $KEY "$HOST" 'cd ~/nexspark && sg docker -c "docker compose restart -t 2 app" >/dev/null 2>&1'
    echo "Restarted the app."
  fi
elif echo "$changed" | grep -qE '\.py$'; then
  ssh -i $KEY "$HOST" 'cd ~/nexspark && sg docker -c "docker compose restart -t 2 app" >/dev/null 2>&1'
  echo "Restarted the app."
else
  echo "Page-only change: live now, no restart needed."
fi
