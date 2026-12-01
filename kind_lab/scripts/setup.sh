#!/usr/bin/env bash
set -euo pipefail

ROOT=/kvm/kind-lab
SRC=${SRC_DIR:-/kvm/kind-lab/src}

if [[ $(id -u) -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
if [[ ! -f "$SRC/Containerfile" ]]; then
  echo "source tree not found at $SRC" >&2
  exit 1
fi

mkdir -p "$ROOT"/{storage,data,config,clusters,cache,tmp,run}

missing=()
for bin in git helm skopeo kind podman kubectl; do
  command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
done
if [[ ${#missing[@]} -gt 0 ]]; then
  echo "WARN: missing tools for ovn-kubernetes deploys: ${missing[*]}" >&2
  echo "      vanilla clusters still work; install these before using the ovn image field." >&2
fi

cat > "$ROOT/config/storage.conf" <<EOF
[storage]
driver = "overlay"
graphroot = "$ROOT/storage"
runroot = "$ROOT/run"
EOF

if command -v semanage >/dev/null 2>&1; then
  semanage fcontext -a -t container_var_lib_t "$ROOT/storage(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t container_var_lib_t "$ROOT/storage(/.*)?"
  semanage fcontext -a -t container_file_t "$ROOT/data(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t container_file_t "$ROOT/data(/.*)?"
  semanage fcontext -a -t container_var_lib_t "$ROOT/run(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t container_var_lib_t "$ROOT/run(/.*)?"
  restorecon -Rv "$ROOT/storage" "$ROOT/run" "$ROOT/data" >/dev/null
fi

if [[ ! -s "$ROOT/config/agent.token" ]]; then
  openssl rand -hex 32 > "$ROOT/config/agent.token"
fi
chmod 600 "$ROOT/config/agent.token"
install -m 0400 "$ROOT/config/agent.token" "$ROOT/data/agent.token"
chown 1001:1001 "$ROOT/data/agent.token"

if [[ ! -s "$ROOT/config/portal.env" ]]; then
  PUBLIC_HOST=$(hostname -I | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)
  if [[ -z "${PUBLIC_HOST:-}" ]]; then
    PUBLIC_HOST=$(hostname -f)
  fi
  cat > "$ROOT/config/portal.env" <<EOF
SECRET_KEY=$(openssl rand -hex 32)
PUBLIC_HOST=$PUBLIC_HOST
EOF
  chmod 600 "$ROOT/config/portal.env"
fi

chown -R 1001:1001 "$ROOT/data"
chmod 400 "$ROOT/data/agent.token"

# Local registry consumed by kind nodes for patch/git builds. The agent
# attaches it to the kind network and configures containerd on each node.
if ! CONTAINERS_STORAGE_CONF="$ROOT/config/storage.conf" \
  podman container exists kind-lab-registry 2>/dev/null; then
  mkdir -p "$ROOT/registry"
  CONTAINERS_STORAGE_CONF="$ROOT/config/storage.conf" podman run -d \
    --restart=always -p 127.0.0.1:5000:5000 \
    -v "$ROOT/registry:/var/lib/registry:Z" \
    --name kind-lab-registry docker.io/library/registry:2 >/dev/null
fi

install -m 0644 "$SRC/systemd/kind-lab-agent.service" /etc/systemd/system/kind-lab-agent.service
install -m 0644 "$SRC/systemd/kind-lab-portal.container" /etc/containers/systemd/kind-lab-portal.container
systemctl daemon-reload
systemctl enable --now kind-lab-agent.service
sleep 1
if ! systemctl is-active --quiet kind-lab-agent.service; then
  journalctl -u kind-lab-agent.service -n 40 --no-pager >&2 || true
  exit 1
fi

if command -v curl >/dev/null 2>&1; then
  healthy=0
  for _ in $(seq 1 10); do
    if curl -fsS -H "Authorization: Bearer $(cat "$ROOT/config/agent.token")" \
      http://127.0.0.1:19090/healthz >/dev/null; then
      healthy=1
      break
    fi
    sleep 1
  done
  if [[ $healthy -ne 1 ]]; then
    journalctl -u kind-lab-agent.service -n 40 --no-pager >&2 || true
    exit 1
  fi
fi

podman build -t localhost/kind-lab-portal:latest "$SRC"

for port in 8080/tcp 31000-31099/tcp; do
  firewall-cmd --permanent --query-port="$port" >/dev/null 2>&1 \
    || firewall-cmd --permanent --add-port="$port" >/dev/null
done
firewall-cmd --reload >/dev/null

systemctl start kind-lab-portal.service

echo
echo "Portal: http://${PUBLIC_HOST:-$(hostname -f)}:8080"
echo "Agent token:  $ROOT/config/agent.token"
echo "Storage:      $ROOT/storage"
