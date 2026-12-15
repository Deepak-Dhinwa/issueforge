#!/usr/bin/env bash
# deploy/azure/setup.sh: install or update IssueForge on a fresh Ubuntu VM.
#
# On the VM (Ubuntu 22.04 or 24.04), as your normal user:
#
#   git clone https://github.com/Deepak-Dhinwa/issueforge.git
#   cd issueforge
#   bash deploy/azure/setup.sh
#
# Run it again at any time to update: it pulls the code, rebuilds and restarts.
# What it does, once each:
#   1. installs Docker (from Docker's own apt repository) and adds you to the
#      docker group
#   2. adds a 2 GB swap file, so a 1 GB VM survives loading the embedding model
#   3. makes /var/agent/workspaces for the worker's clones
#   4. creates .env with fresh secrets and asks you for the keys and DOMAIN
# then builds the images and starts everything behind HTTPS.
set -euo pipefail
cd "$(dirname "$0")/../.."
COMPOSE=(docker compose -f docker-compose.yml -f deploy/azure/docker-compose.azure.yml)
say() { printf '\n\033[1m>> %s\033[0m\n' "$*"; }

# 1. Docker
if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker"
  sudo apt-get update -y
  sudo apt-get install -y ca-certificates curl git
  sudo install -m 0755 -d /etc/apt/keyrings
  sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  sudo chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo usermod -aG docker "$USER"
fi
if ! docker info >/dev/null 2>&1; then
  # The docker group applies to new logins; use sudo until then.
  COMPOSE=(sudo "${COMPOSE[@]}")
fi

# 2. Swap
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ]; then
  say "Adding a 2 GB swap file"
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-issueforge.conf >/dev/null
  sudo sysctl -q -p /etc/sysctl.d/99-issueforge.conf
fi

# 3. Workspaces (uid 1001 is the worker's appuser)
sudo mkdir -p /var/agent/workspaces
sudo chown 1001:1001 /var/agent/workspaces

# 4. .env
secret() { python3 -c "import secrets; print(secrets.token_urlsafe(32))"; }
setenv() {  # setenv KEY VALUE: replace or append KEY=VALUE in .env
  if grep -q "^#\?\s*$1=" .env; then sed -i "s|^#\?\s*$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
}
if [ ! -f .env ]; then
  say "Creating .env"
  cp .env.example .env
  chmod 600 .env
  setenv GITHUB_WEBHOOK_SECRET "$(secret)"
  setenv AGENT_API_TOKEN "$(secret)"
  setenv DASHBOARD_PASSWORD "$(secret | cut -c1-20)"
  read -rp "Domain for HTTPS (the VM's DNS name, e.g. issueforge.centralindia.cloudapp.azure.com): " domain
  setenv DOMAIN "$domain"
  read -rsp "ANTHROPIC_API_KEY (input hidden, Enter to skip): " key; echo
  [ -n "$key" ] && setenv ANTHROPIC_API_KEY "$key"
  read -rsp "GITHUB_TOKEN (input hidden): " key; echo
  [ -n "$key" ] && setenv GITHUB_TOKEN "$key"
  unset key
  echo "Models and limits can be changed later on the dashboard's Settings page."
  echo "Your dashboard password is DASHBOARD_PASSWORD in $(pwd)/.env (read it with: grep DASHBOARD_PASSWORD .env)."
fi
grep -q '^DOMAIN=.\+' .env || { echo "Set DOMAIN=... in .env, then run this again."; exit 1; }

# Update and start
if [ -d .git ]; then say "Pulling the latest code"; git pull --ff-only || true; fi
say "Building images (the first time takes 10-20 minutes on a small VM)"
"${COMPOSE[@]}" build
say "Starting IssueForge"
"${COMPOSE[@]}" up -d --remove-orphans
for _ in $(seq 1 90); do
  if curl -fsS http://127.0.0.1:8000/readyz >/dev/null 2>&1; then break; fi
  sleep 2
done
"${COMPOSE[@]}" ps --format 'table {{.Service}}\t{{.Status}}'
domain=$(grep '^DOMAIN=' .env | cut -d= -f2-)
say "Done: https://${domain}/dashboard"
echo "If the page does not load yet, the certificate may still be coming: check with"
echo "  ${COMPOSE[*]} logs caddy"
