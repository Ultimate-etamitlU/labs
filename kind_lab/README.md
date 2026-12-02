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
├── labs/         # git clone of the public labs repo
├── src -> labs/kind_lab  # symlink used by the systemd units
├── cache/        # cached public ovn-kubernetes checkout for deploys
├── builds/       # per-cluster patch worktrees
├── tmp/          # build scratch (kept off the small root filesystem)
├── run/          # Podman runroot (must survive service restarts)
├── registry/     # portal registry data (built patch/branch images)
├── storage/      # isolated Podman graphroot for kind node images
├── data/         # portal SQLite DB, kubeconfig staging
├── config/       # storage.conf, portal.env, agent.token
└── clusters/     # per-cluster kind config, metadata, and logs
```

Podman storage is isolated with `CONTAINERS_STORAGE_CONF=/kvm/kind-lab/config/storage.conf`. The system-wide `/etc/containers/storage.conf` and existing containers are not changed.

## Install

The host runs the portal from a clone of this repo. The repo is public, so
the host needs no git credentials.

On the Fedora host, as root:

```bash
git clone --depth 1 https://github.com/Ultimate-etamitlU/labs.git /kvm/kind-lab/labs
ln -s /kvm/kind-lab/labs/kind_lab /kvm/kind-lab/src
/kvm/kind-lab/src/scripts/setup.sh
```

To update a running deployment:

```bash
git -C /kvm/kind-lab/labs pull --ff-only
podman build -t localhost/kind-lab-portal:latest /kvm/kind-lab/src
systemctl restart kind-lab-agent.service kind-lab-portal.service
```

The setup script:

- creates `/kvm/kind-lab` and SELinux labels for the storage and data subtrees,
- generates the agent token and Flask secret (idempotently),
- installs the agent systemd unit and the portal Quadlet,
- builds `localhost/kind-lab-portal:latest`,
- opens TCP 8080 and 31000-31099 in firewalld,
- starts both services.

Portal URL: `http://<host>:8080`

## Usage

1. Open the portal URL to view the public cluster dashboard.
2. Create, inspect, or delete clusters directly from the dashboard.
3. Open a cluster’s terminal to run `kubectl` or `oc` commands against that cluster.
4. Download the kubeconfig when the status becomes `running`.
5. Delete the cluster when done, or let the lifetime reaper remove it.

The kubeconfig is rewritten to use the host's public address and `tls-server-name: localhost`, because kind's API server certificate is issued for localhost/127.0.0.1. Set `PUBLIC_HOST` in `/kvm/kind-lab/config/portal.env` if the detected address is wrong, then restart the portal.

### Deploying your code

The create form has an optional source with three modes and a repository
selector. The repository list is served by the agent from
`config/repos.json` (host override: `/kvm/kind-lab/config/repos.json`).

**Prebuilt image** — paste an image reference. The agent creates the kind
cluster, then runs the upstream `contrib/kind.sh --deploy` from a cached public
checkout with that image. The image must be publicly pullable — the host stores
no registry credentials. Image mode is only available for repos deployed with
`kind-sh` (the two ovn-kubernetes repos).

**Git branch / PR** — pick a repository, then give a branch name or a full
GitHub/GitLab PR/MR URL. The agent fetches that ref from the public repo (no
credentials), builds an image from the checked-out tree, pushes it to the
internal registry, and deploys it. Fork branches and PRs work the same way;
paste the fork's PR URL.

Built images are pushed to a registry running inside the portal's Podman
storage. Kind nodes pull from that registry, so no image is loaded into the
nodes.

- Built images are tagged `127.0.0.1:5000/<image>:<branch|patch>-<sha12>` and
  reused for identical source revisions.
- `meta.json` records the repository, source URL/ref, commit, patch SHA-256,
  built image, and repo revision.
- Each repository is cloned into `/kvm/kind-lab/cache/<repo-id>` on first use.

### Supported repositories

`config/repos.json` ships entries for:

| id | deploy mode | notes |
|---|---|---|
| `ovn-kubernetes` | `kind-sh` | full CNI deploy via `contrib/kind.sh` |
| `openshift-ovn-kubernetes` | `kind-sh` | downstream fork, same flow |
| `whereabouts` | `manifests` | runs on a vanilla kind cluster |
| `multus-cni` | `manifests` | runs on a vanilla kind cluster |
| `ovs-cni` | `manifests` | custom kind node image with OVS + multus prerequisite |

`kind-sh` repos replace the cluster CNI. `manifests` repos build the plugin
image, render the repo's manifests with that image, `kubectl apply` them, and
wait for the configured pod selectors.

`ovs-cni` needs more than a vanilla node: its entry also sets
`node_image_cmd` (builds a custom kind node image from `cluster/kind-node/`),
`post_create` (starts OVS inside every node with `ovs-ctl`), and
`prerequisites` (applies multus before the plugin manifests).

To add a repository, add an entry with `id`, `label`, `url`, `default_ref`,
`deploy`, `image_name`, `build_cmd`, and — for `manifests` mode — `manifests`,
`image_prefixes`, and `wait_pods`. Optional keys: `node_image_cmd` /
`node_image_name`, `post_create`, and `prerequisites`. Build commands may use
the `{image}` (and, for node images, `{node_image}`) placeholders.

- The cluster **Rebuild** button re-runs the same source against the existing
  cluster: rebuild the image (skipped when the revision is already in the
  registry), then redeploy. The cluster itself is not recreated.
- Build and deploy output go to `/kvm/kind-lab/clusters/<name>/build.log` and
  `deploy.log`; the Logs view shows them together with the create log.
- The dashboard follows the cluster through `creating` → `deploying` →
  `running`, and shows the deployed OVN revision (short SHA) plus any deploy
  warning from `meta.json`.
- Allowed registries default to `quay.io`, `ghcr.io`, `docker.io`,
  `registry.k8s.io`, `gcr.io`, and `public.ecr.aws`. Override with the
  `OVN_IMAGE_REGISTRIES` environment variable (comma-separated, agent service).
- Build requires `git`, `helm`, `skopeo`, and `kubectl` on the host. Missing
  tools only block the deploy step; clusters without an image field still work.
- Deploy timeout: `OVN_DEPLOY_TIMEOUT` (seconds, default 1800).

## Command line

`scripts/klab` is a thin curl wrapper over the same portal API:

```bash
export KLAB_PORTAL=http://lab.example.com:8080
klab list
klab repos
klab create --name demo --repo whereabouts --ref master
klab create --name fix --repo ovn-kubernetes --pr https://github.com/o/r/pull/123
klab kubeconfig demo ./demo-kubeconfig.yaml
klab logs demo 200
klab rebuild demo
klab delete demo
```

It needs `curl` and `python3`, and the portal must be reachable.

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


## Security notes

- The portal is HTTP-only for lab use. Put it behind an authenticated reverse proxy if exposed beyond the lab network.
- The dashboard is intentionally open: anyone who can reach the portal can create/delete clusters, read logs, open a terminal, and download kubeconfigs. Expose it only on a trusted lab network.
- The terminal runs only `kubectl` and `oc` commands, with the selected cluster’s kubeconfig already exported.
- The agent is deliberately localhost-only. Do not bind it to `0.0.0.0`.
- kind clusters are development/test clusters. They share the host kernel and are not a substitute for a real OpenShift cluster.
