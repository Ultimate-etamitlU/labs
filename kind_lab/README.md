# kind-lab-portal

A small, containerized self-service portal for short-lived Kubernetes clusters on a Fedora host. It replaces VM-based OpenShift lab slots with [kind](https://kind.sigs.k8s.io/) clusters and keeps all cluster storage on a dedicated volume.

## Architecture

```text
Browser
  |
  | HTTP :8080
  v
kind-lab-portal (Flask container, host network)
  |
  | HTTP 127.0.0.1:19090 + bearer token
  v
kind-lab-agent (small root-owned systemd service)
  |
  | kind create/delete with Podman provider
  v
kind clusters (nodes are Podman containers)
```

The web container never receives the Podman socket. Only the localhost agent runs `kind`, so the root-equivalent container runtime access stays on the host.

## Host layout

```text
/kvm/kind-lab/
├── src/          # this project
├── storage/      # isolated Podman graphroot for kind node images
├── data/         # portal SQLite DB, kubeconfig staging, tokens
├── config/       # storage.conf, portal.env, agent.token
└── clusters/     # per-cluster kind config, metadata, and logs
```

Podman storage is isolated with `CONTAINERS_STORAGE_CONF=/kvm/kind-lab/config/storage.conf`. The system-wide `/etc/containers/storage.conf` and existing containers are not changed.

## Install

On the Fedora host, as root:

```bash
mkdir -p /kvm/kind-lab/src
# copy this directory to /kvm/kind-lab/src, then:
/kvm/kind-lab/src/scripts/setup.sh
```

The setup script:

- creates `/kvm/kind-lab` and SELinux labels for the storage and data subtrees,
- generates the agent and portal tokens (idempotently),
- installs the agent systemd unit and the portal Quadlet,
- builds `localhost/kind-lab-portal:latest`,
- opens TCP 8080 and 31000-31099 in firewalld,
- starts both services.

Portal URL: `http://<host>:8080`

The portal token is in `/kvm/kind-lab/config/portal.env`.

## Usage

1. Open the portal URL to view the public cluster dashboard.
2. To create or delete clusters, sign in with the portal token.
3. Open a cluster’s terminal to run `kubectl` or `oc` commands against that cluster.
4. Download the kubeconfig when the status becomes `running`.
5. Delete the cluster when done, or let the lifetime reaper remove it.

The kubeconfig is rewritten to use the host's public address and `tls-server-name: localhost`, because kind's API server certificate is issued for localhost/127.0.0.1. Set `PUBLIC_HOST` in `/kvm/kind-lab/config/portal.env` if the detected address is wrong, then restart the portal.

### Deploying OVN-Kubernetes from an image

The create form has an optional **OVN-Kubernetes image** field. When set, the
agent creates the kind cluster, then runs the upstream `contrib/kind.sh
--deploy` from a cached public checkout to install OVN-Kubernetes with that
image. The image must be publicly pullable — the host stores no registry
credentials.

- First deploy clones `https://github.com/ovn-kubernetes/ovn-kubernetes` into
  `/kvm/kind-lab/cache/ovn-kubernetes` and records the commit in the cluster's
  `meta.json`.
- Deploy output goes to `/kvm/kind-lab/clusters/<name>/deploy.log`; the Logs
  view shows create, deploy, and delete logs together.
- The dashboard follows the cluster through `creating` → `deploying` →
  `running`, and shows the deployed OVN revision (short SHA) plus any deploy
  warning from `meta.json`.
- Allowed registries default to `quay.io`, `ghcr.io`, `docker.io`,
  `registry.k8s.io`, `gcr.io`, and `public.ecr.aws`. Override with the
  `OVN_IMAGE_REGISTRIES` environment variable (comma-separated, agent service).
- Build requires `git`, `helm`, `skopeo`, and `kubectl` on the host. Missing
  tools only block the deploy step; clusters without an image field still work.
- Deploy timeout: `OVN_DEPLOY_TIMEOUT` (seconds, default 1800).

## Limits and defaults

| Setting | Default | Where |
|---|---|---|
| Max clusters | 3 | agent and portal |
| Max workers per cluster | 5 | agent |
| Max total workers | 8 | portal |
| Max lifetime | 168 hours | portal |
| Node image | `kindest/node:v1.34.0` | agent / form |
| API ports | 31000-31099 | agent / firewalld |

## Operations

```bash
systemctl status kind-lab-agent.service
systemctl status kind-lab-portal.service
journalctl -u kind-lab-agent -f
journalctl -u kind-lab-portal -f
```

The agent API is bound to `127.0.0.1:19090` and requires the bearer token from `/kvm/kind-lab/config/agent.token`.

To change the portal token:

```bash
vi /kvm/kind-lab/config/portal.env
systemctl restart kind-lab-portal.service
```

## Security notes

- The portal is HTTP-only for lab use. Put it behind an authenticated reverse proxy if exposed beyond the lab network.
- The dashboard is intentionally public and read-only. Cluster management, logs, kubeconfig downloads, and the API still require the portal token.
- The terminal runs only `kubectl` and `oc` commands, with the selected cluster’s kubeconfig already exported.
- The portal token is a shared secret; there is no per-user account system in this MVP. Do not hand it out broadly.
- The agent is deliberately localhost-only. Do not bind it to `0.0.0.0`.
- kind clusters are development/test clusters. They share the host kernel and are not a substitute for a real OpenShift cluster.
