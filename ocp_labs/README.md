# OCP Lab

[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](../LICENSE)
[![OpenShift](https://img.shields.io/badge/OpenShift-4.x-ee0000?logo=redhatopenshift&logoColor=white)](https://docs.openshift.com)
[![Platform](https://img.shields.io/badge/platform-KVM%2Flibvirt-blue)](.)
[![Python](https://img.shields.io/badge/python-3.x-3776AB?logo=python&logoColor=white)](.)
[![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask)](.)
[![PatternFly](https://img.shields.io/badge/PatternFly-5-004080)](https://www.patternfly.org)

A self-service web portal and automation toolkit for deploying and managing OpenShift 4.x clusters on a shared KVM/libvirt host. Supports multiple installation methods (UPI and IPI baremetal) with resource-aware fixed-slot management and automatic cluster lifecycle enforcement. Users deploy clusters from the browser with a mandatory lifetime — DNS, HAProxy/keepalived, DHCP, VMs, and ignition are all handled automatically.

## Architecture

```
                         ┌──────────────────────────────────┐
                         │         Web Browser              │
                         │   (PatternFly 5 Dark Theme)      │
                         └──────────────┬───────────────────┘
                                        │ HTTPS + WebSocket
                         ┌──────────────▼───────────────────┐
                         │     Apache httpd (reverse proxy) │
                         │   /labs → :5000  (HTTP + WS)     │
                         └──────────────┬───────────────────┘
                                        │
                         ┌──────────────▼───────────────────┐
                         │   Lab Portal (Flask + SocketIO)  │
                         │  ┌─────────┐  ┌───────────────┐  │
                         │  │ SQLite  │  │ Lifecycle Mgr │  │
                         │  └─────────┘  └───────────────┘  │
                         │  ┌────────────────────────────┐  │
                         │  │Web Terminal (xterm.js/PTY) │  │
                         │  └────────────────────────────┘  │
                         └──────────────┬───────────────────┘
                                        │ subprocess
                    ┌───────────────────▼────────────────────┐
                    │   ocp-upi-deploy.sh / ocp-ipi-deploy.sh│
                    │  (detached, survives portal restart)   │
                    └───────────────────┬────────────────────┘
                                        │
          ┌─────────────┬───────────────┼───────────────┬─────────────┐
          ▼             ▼               ▼               ▼             ▼
   ┌────────────┐ ┌──────────┐  ┌────────────┐  ┌──────────┐  ┌──────────┐
   │  BIND DNS  │ │ HAProxy  │  │  libvirt   │  │  DHCP    │  │  VBMC    │
   │ (named)    │ │(UPI only)│  │ (KVM VMs)  │  │ (virsh)  │  │(IPI only)│
   └────────────┘ └──────────┘  └────────────┘  └──────────┘  └──────────┘
```

## Deployment Sequence

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Portal as Lab Portal
    participant Script as ocp-upi-deploy.sh
    participant Libvirt as KVM / libvirt
    participant OCP as OpenShift

    rect rgb(40, 40, 45)
    Note over User,Portal: Access & Deploy
    User->>Portal: Select cluster slot (upi1/upi2/upi3)
    User->>Portal: Choose OCP version, set lifetime, click Deploy
    Portal->>Script: Launch deploy (detached process)
    Portal-->>User: "Deployment started" toast notification
    end

    rect rgb(45, 35, 35)
    Note over Script,Libvirt: VM Provisioning
    Script->>Script: Download/cache openshift-install, oc, RHCOS ISO
    Script->>Script: Generate ignition configs
    loop For each node (bootstrap, 3 masters, 2 workers)
        Script->>Libvirt: Add DHCP reservation (virsh net-update)
        Script->>Libvirt: Create customized ISO (coreos-installer)
        Script->>Libvirt: Provision VM (virt-install)
        Libvirt-->>Script: VM boots, installs CoreOS, restarts from HDD
    end
    end

    rect rgb(35, 45, 35)
    Note over Script,OCP: Cluster Bootstrap
    Script->>OCP: wait-for bootstrap-complete (~30 min)
    Script->>Libvirt: Destroy bootstrap VM (reclaim RAM)
    Script->>OCP: Start csr-approver@<slot> systemd service
    Script->>OCP: wait-for install-complete
    OCP-->>Script: Cluster ready — MOTD updated with credentials
    end

    rect rgb(35, 35, 45)
    Note over Portal: Lifecycle Management
    Portal->>Portal: Background reaper checks every 5 min
    Portal->>Libvirt: Auto-delete expired clusters (VMs + storage)
    end
```

## Components

```
labs/
├── ocp_labs/
│   ├── ocp-upi-deploy.sh        # Automated OCP UPI deployment script
│   ├── ocp-ipi-deploy.sh        # Automated OCP IPI baremetal deployment script
│   ├── ocp-sno-deploy.sh        # Automated SNO deployment on remote peer systems
│   ├── cluster-infra-setup.sh   # One-time DNS + HAProxy infrastructure setup
│   ├── peer.sh                  # One-time setup for SNO infrastructure on a peer system
│   ├── sno-infra-update.sh      # Add/remove SNO DNS + HAProxy records (runs on peer)
│   ├── csr-approver.sh          # Auto-approve CSRs until cluster ready (systemd template)
│   ├── update-motd.sh           # Dynamic SSH MOTD — shows active clusters + credentials
│   ├── sync-portal.sh           # Nightly repo sync + conditional portal restart
│   ├── labportal-sync.service   # systemd unit for the nightly sync
│   ├── labportal-sync.timer     # systemd timer for the nightly sync
│   └── labportal/
│       ├── app.py               # Flask + SocketIO app (routes, auth, terminal, lifecycle)
│       ├── config.py            # Configuration (install types, cluster slots, env vars)
│       ├── db.py                # SQLite schema (users, deployments, reservations, extensions)
│       ├── add-user.py          # CLI script to create/update portal users and Linux accounts
│       ├── requirements.txt     # Python dependencies (flask, flask-socketio)
│       ├── labportal.service    # systemd unit file for production deployment
│       ├── static/
│       │   └── style.css        # PatternFly 5 dark theme overrides
│       └── templates/           # Jinja2 templates for the OCP portal
├── kind_lab/                    # Self-service kind cluster portal
│   ├── agent/agent.py           # Root-owned localhost provisioner (127.0.0.1:19090)
│   ├── portal/app.py            # Flask dashboard (:8080, token login)
│   ├── common.py                # Shared validation / kubeconfig helpers
│   ├── scripts/setup.sh         # Host setup (storage, services, firewall)
│   └── systemd/                 # Agent unit + portal Quadlet
└── README.md
```

## Cluster Lifecycle

Every cluster has a mandatory **lifetime** set at deploy time. When the lifetime expires, the cluster is **automatically deleted** — all VMs, storage, and records are destroyed.

| Lifetime Option | Duration |
|-----------------|----------|
| 3 hours | Short tests |
| 4 hours | Quick validations |
| 8 hours (default) | Day work |
| 1 day | Overnight tests |
| 2 days | Multi-day work |
| 3 days | Extended testing |
| 1 week | Max self-service |
| More than a week | Requires admin approval |

**Extension requests:** Selecting "More than a week" sets a 1-week initial lifetime and sends an extension request to the admin panel. Admins can approve (1-30 day extension) or deny. Denied requests expire at the original 1-week mark.

**Background reaper:** A daemon thread checks every 5 minutes for expired clusters and auto-deletes them, logging the event as `cluster_auto_delete`.

## Installation Methods

All clusters use **OVNKubernetes** as the network plugin. Resource availability
(CPU and RAM) is checked before each deployment. Requests that fit the host's
resource budget are retained in the durable deployment queue when capacity is
temporarily unavailable.

### Deployment admission and queue

UPI installations may run concurrently when their peak reservations fit the
host resource budget. The scheduler claims queued work transactionally, and
the resource check is repeated inside the SQLite claim, so a portal restart or
a second portal worker cannot over-admit CPU/RAM. A request waiting for
capacity does not block an independent request that fits.

IPI slots use isolated provisioning networks (described below), so IPI
installations can also run concurrently after the isolation change is active.
For a short migration window, set `LABPORTAL_IPI_SERIALIZED=true`; that switch
only waits while another IPI bootstrap VM is actually running. A completed
cluster reservation never blocks a new IPI install. Resource limits still
apply in every mode.

The queue is visible only while a request is queued or an installer is running.
Each queued request shows its position and the reason it is waiting. During
the migration-only serialized mode, the portal can show a conservative IPI
estimate based on the active bootstrap's reservation; this is not used by the
normal isolated/parallel mode.

New SNO deployments are temporarily paused by default. Set `LABPORTAL_ALLOW_SNO=true` to allow new SNO deployments on peer or boss machines. This setting does not affect existing SNO clusters, their access, or their cleanup.

### UPI (User Provisioned Infrastructure)

Pre-configured slots with fixed DNS and HAProxy — no service restarts needed when deploying or deleting clusters.

| Slot | Allocated Range | Node IPs | Bootstrap | Masters | Workers | Resources |
|------|----------------|----------|-----------|---------|---------|-----------|
| `upi1` | `.110 – .130` | `.110 – .115` | `.110` | `.111 – .113` | `.114 – .115` | 20 vCPUs, 80G RAM peak |
| `upi2` | `.131 – .150` | `.131 – .137` | `.131` | `.132 – .134` | `.135 – .137` | 20 vCPUs, 80G RAM peak |
| `upi3` | `.151 – .170` | `.151 – .156` | `.151` | `.152 – .154` | `.155 – .156` | 20 vCPUs, 80G RAM peak |

All IPs on `192.168.122.0/24` (libvirt default network). API/apps traffic routes through HAProxy on `192.168.122.1`.

### IPI (Installer Provisioned Infrastructure — Baremetal)

3 fixed DNS-backed slots, each with a 15-IP block. The user selects the slot
from the portal; the request is queued if the slot is occupied or the host's
resource budget is full.

| Slot | Range | API VIP | Ingress VIP | Masters | Workers | Spare |
|------|-------|---------|-------------|---------|---------|-------|
| `ipi1` | `.200–.214` | `.200` | `.201` | `.202–.204` | `.205–.209` | `.210–.214` |
| `ipi2` | `.215–.229` | `.215` | `.216` | `.217–.219` | `.220–.224` | `.225–.229` |
| `ipi3` | `.230–.244` | `.230` | `.231` | `.232–.234` | `.235–.239` | `.240–.244` |

The spare addresses inside each block remain intentionally unallocated for
future egress or other cluster services; for example, `ipi1` keeps `.210–.214`
free. Do not allocate those addresses to provisioning bridges or nodes.

`.245–.254` reserved as buffer. Cluster service and node IPs are on
`192.168.122.0/24`. Each slot has its own provisioning network for PXE,
bootstrap Ironic services, and VBMC reachability:

| Slot | Libvirt network | Bridge | Provisioning CIDR | Host/VBMC address |
|------|-----------------|--------|--------------------|-------------------|
| `ipi1` | `provisioning-ipi1` | `prov-ipi1` | `192.168.10.0/24` | `192.168.10.1` |
| `ipi2` | `provisioning-ipi2` | `prov-ipi2` | `192.168.11.0/24` | `192.168.11.1` |
| `ipi3` | `provisioning-ipi3` | `prov-ipi3` | `192.168.12.0/24` | `192.168.12.1` |

| Component | Details |
|-----------|---------|
| Masters | 3 VMs, 4 vCPUs, 16G RAM each |
| Workers | 2 VMs, 2 vCPUs, 8G RAM each |
| VIPs | API VIP = `.offset`, Ingress VIP = `.offset+1` (managed by keepalived on nodes) |
| Master IPs | `.offset+2` through `.offset+4` |
| Worker IPs | `.offset+5` through `.offset+9` |
| Spare | `.offset+10` through `.offset+14` |
| Provisioning | PXE boot via the slot-scoped provisioning bridge; the installer owns the bootstrap Ironic/PXE context |
| BMC | VirtualBMC (VBMC) exposes VMs as IPMI endpoints for the installer |
| DNS | API, wildcard apps, and node records for each fixed slot in the managed forward/reverse zones |
| HAProxy | Not needed — IPI uses keepalived VIPs on the nodes |
| Bootstrap | Created and destroyed automatically by `openshift-install` |

## Prerequisites

| Component | Purpose | Install |
|-----------|---------|---------|
| KVM / libvirt | VM hypervisor | `dnf install -y libvirt qemu-kvm virt-install` |
| BIND (named) | DNS for cluster domains | `dnf install -y bind bind-utils` |
| HAProxy | Load balancer (UPI API/ingress) | `dnf install -y haproxy` |
| coreos-installer | RHCOS ISO customization (UPI) | `dnf install -y coreos-installer` |
| VirtualBMC | IPMI simulation for IPI | `pip install virtualbmc` |
| ipmitool | VBMC verification | `dnf install -y ipmitool` |
| Python 3 + Flask + SocketIO | Web portal + terminal | `pip install -r ocp_labs/labportal/requirements.txt` |
| Apache httpd + mod_proxy_wstunnel | Reverse proxy (HTTP + WebSocket) | `dnf install -y httpd mod_proxy_html` |

**Additionally required:**
- OpenShift pull secret ([Get one here](https://console.redhat.com/openshift/install/pull-secret)) — default location: `/root/pull-secret.txt`, override with `PULL_SECRET_FILE` env var
- SSH public key — default: `~/.ssh/id_ed25519.pub`, override with `SSH_KEY_FILE` env var
- For IPI: `vbmcd` service; the selected slot's provisioning network is created and validated automatically by `ocp-ipi-deploy.sh`

**IPI provisioning network behavior:**

The deployment script creates the slot network if it does not exist, verifies
its bridge and gateway if it does, and enables autostart. It deliberately does
not add a libvirt DHCP range: the per-install bootstrap Ironic/PXE services
own provisioning DHCP/TFTP state. The old shared `provisioning` network is
left untouched so an already-installed legacy cluster is not disrupted.

```bash
# Start VirtualBMC daemon
pip install virtualbmc
systemctl enable --now vbmcd
```

## Setup

### 1. Infrastructure (one-time)

```bash
# Set up DNS zones and HAProxy config for all cluster slots
chmod +x ocp_labs/cluster-infra-setup.sh
sudo ./ocp_labs/cluster-infra-setup.sh
```

The script will:
- Check that `named`, `haproxy`, and `libvirtd` are installed
- Warn before overwriting existing configs not created by this script
- Back up any existing configs before replacing them
- Generate forward/reverse DNS records for configured UPI and fixed IPI slots
- Generate HAProxy config with SNI-based routing
- Validate and reload both services
- Verify DNS resolution

### 2. Portal

```bash
cd ocp_labs/labportal
pip install -r requirements.txt

# Run directly (development)
python3 app.py
# First run: visit http://localhost:5000/labs/setup to create admin account

# Or via systemd (production)
sudo cp labportal.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now labportal
```

### 3. BigB Web Console Forwarding

`ocp_labs/cluster-infra-setup.sh` creates one HTTPS listener and reverse proxy for each
configured UPI slot and each fixed IPI slot. With the default three UPI slots,
the mapping is:

| Cluster | BigB port |
|---------|-----------|
| `upi1` | `6100` |
| `upi2` | `6101` |
| `upi3` | `6102` |
| `ipi1` | `6103` |
| `ipi2` | `6104` |
| `ipi3` | `6105` |

IPI ports follow the configured UPI slots, so their numbers move if the UPI
slot count changes. IPI console requests use the cluster's `*.apps` DNS record
and Ingress VIP.

After updating the portal files, rerun `ocp_labs/cluster-infra-setup.sh` on the lab
host to generate and reload the IPI listeners and Apache proxy entries.

The portal shows a grey **Enable Console** button for each active cluster. The
first click enables forwarding for the remainder of that cluster's lifetime;
subsequent clicks use **Open Console**. The browser stays on BigB, for example:

```text
https://lab.example.com:6100
```

HAProxy terminates TLS on BigB and forwards to an Apache proxy bound locally.
Apache sends console and OAuth requests to the private cluster routes, so the
browser needs no SOCKS proxy, local tunnel, or access to the internal cluster
DNS names. The existing portal certificate and key are reused for these
listeners.

Override the defaults with `LABPORTAL_CONSOLE_PORT_BASE` and
`LABPORTAL_CONSOLE_BIND_IP`. `LABPORTAL_CONSOLE_PROXY_BASE_PORT` controls the
local Apache listener range, and `LABPORTAL_CONSOLE_ACTIVATION_DIR` controls
the marker directory shared by the portal and Apache.

### 4. Apache Reverse Proxy

Generate a self-signed certificate (or use your own):

```bash
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout /etc/pki/tls/private/labportal.key \
    -out /etc/pki/tls/certs/labportal.crt \
    -subj "/CN=$(hostname)"
```

```apache
# /etc/httpd/conf.d/labportal.conf
<VirtualHost *:443>
    SSLEngine on
    SSLCertificateFile    /etc/pki/tls/certs/labportal.crt
    SSLCertificateKeyFile /etc/pki/tls/private/labportal.key

    ProxyPreserveHost On
    ProxyTimeout 3600

    # WebSocket proxy for terminal (must come before regular ProxyPass)
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/labs/socket.io/(.*) ws://127.0.0.1:5000/socket.io/$1 [P,L]

    ProxyPass        /labs/socket.io ws://127.0.0.1:5000/socket.io
    ProxyPassReverse /labs/socket.io ws://127.0.0.1:5000/socket.io
    ProxyPass        /labs/ http://127.0.0.1:5000/
    ProxyPassReverse /labs/ http://127.0.0.1:5000/
</VirtualHost>
```

## Configuration

All settings via environment variables (or defaults in `config.py`):

| Variable | Default | Description |
|----------|---------|-------------|
| `LABPORTAL_SECRET_KEY` | *(required in prod)* | Flask session secret — app refuses to start without it unless `FLASK_ENV=development` |
| `LABPORTAL_CORS_ORIGINS` | `https://lab.example.com` | Allowed CORS origins for SocketIO (comma-separated for multiple) |
| `LABPORTAL_ADMIN_USER` | `admin` | Admin login username |
| `LABPORTAL_DB` | `ocp_labs/labportal/labportal.db` | SQLite database path |
| `LABPORTAL_HOSTNAME` | `lab.example.com` | Hostname shown in UI |
| `LABPORTAL_UPI_SCRIPT` | `/root/labs/ocp_labs/ocp-upi-deploy.sh` | Path to UPI deploy script |
| `LABPORTAL_IPI_SCRIPT` | `/root/labs/ocp_labs/ocp-ipi-deploy.sh` | Path to IPI deploy script |
| `LABPORTAL_ALLOW_SNO` | `false` | Allow new SNO deployments on peer and boss machines (`true`, `yes`, `on`, or `1`) |
| `LABPORTAL_QUEUE_INTERVAL` | `10` seconds | Scheduler poll interval |
| `LABPORTAL_IPI_SERIALIZED` | `false` | Temporary migration switch; when true, wait only for a live IPI bootstrap VM |
| `LABPORTAL_IPI_CLEANUP_BUFFER_SECS` | `900` seconds | Buffer used only for the migration-mode IPI estimate |
| `LABPORTAL_CONSOLE_PORT_BASE` | `6100` | First direct BigB console port; UPI slots come first, followed by IPI slots |
| `LABPORTAL_CONSOLE_BIND_IP` | `0.0.0.0` | Host address on which direct console listeners bind |
| `CLUSTERS_DIR` | `/kvm/clusters` | Directory where cluster artifacts are stored |
| `PULL_SECRET_FILE` | `/root/pull-secret.txt` | Path to OpenShift pull secret |
| `SSH_KEY_FILE` | `~/.ssh/id_ed25519.pub` | Path to SSH public key |

## Security

The host runs with SELinux **enforcing** at all times. Firewall ports are opened only as needed.

| Aspect | Policy |
|--------|--------|
| SELinux | Always enforcing; never set to permissive |
| Firewall | Default-deny; only required ports are opened per zone |
| VBMC ports | Per-slot UDP ranges opened in the `libvirt` zone only; each IPI node has a unique VBMC port |
| VNC | Bound to `127.0.0.1` only — not exposed to the network |
| Direct console ports | TCP `6100` onward, one port per configured UPI and fixed IPI slot; restrict these ports to the lab-user network when a host firewall is enabled |
| DNS zone files | UPI and IPI records are generated in managed forward/reverse zones owned by `named:named` with `named_zone_t` SELinux context |
| Portal | Runs as root via systemd; proxied through Apache with HTTPS/TLS |
| SSH accounts | Password expiry (180 days), account lockout after 30 days inactivity, forced password change on first login |

IPI no longer depends on one shared provisioning plane. Every slot has a
separate libvirt bridge/CIDR, unique VM/MAC/VBMC identities, and its own
installer directory. `openshift-install` creates the bootstrap Ironic/PXE
services inside that install's context, so DHCP/PXE state is not shared across
slots. `vbmcd` remains one daemon, but each node uses a unique port range.

During rollout, operators may set `LABPORTAL_IPI_SERIALIZED=true` and remove
it after the slot networks have been checked. The queue then permits parallel
IPI bootstrap contexts subject to the same CPU/RAM reservations as UPI.

## Usage

### Deploy a Cluster

1. Log in to the portal
2. Select an install type (UPI or IPI)
3. For UPI: select an available cluster slot; for IPI: select one of the predefined `ipi1`, `ipi2`, or `ipi3` slots
4. Enter the OCP version (e.g., `4.20.5`) — version is validated against the OCP mirror
5. Set the **cluster lifetime** (3 hours to 1 week) — the cluster will be auto-deleted when this expires
6. Optionally enter a purpose description
7. Click **Deploy Cluster** — the request is admitted immediately when safe, otherwise retained in the deployment queue
8. Monitor progress via **View Logs**

Queued requests show their position and whether they are waiting for CPU/RAM
capacity. In the temporary serialized IPI mode, a request whose peer has a
live bootstrap may also show a conservative estimate. Use **Request admin
review** only for that migration case; it never bypasses admission controls.

### Extend a Cluster Beyond 1 Week

1. Select "More than a week (needs approval)" as the lifetime
2. The cluster deploys with a 1-week initial lifetime
3. An extension request is sent to the admin panel
4. Admin reviews and approves (1-30 day extension) or denies

### CLI Deploy (without portal)

```bash
# UPI: Deploy OCP 4.20.5 in slot upi1 (IP offset 110)
sudo ./ocp_labs/ocp-upi-deploy.sh 4.20.5 upi1 110

# IPI: Deploy cluster with 3 masters + 2 workers (IP offset 200, slot ipi1)
sudo ./ocp_labs/ocp-ipi-deploy.sh 4.20.5 ipi1 200
```

### Delete a Cluster

Click **Delete Cluster** in the portal dashboard (or wait for the lifetime to expire). This will:
- Destroy and undefine all VMs (`virsh destroy` + `virsh undefine --remove-all-storage`)
- For IPI: additionally clean up VBMC entries, DHCP reservations, and DNS include records
- Remove deployment logs
- Clean up database records
- Free the slot/offset for reuse

## Portal Features

| Feature | Description |
|---------|-------------|
| **Live Dashboard** | Real-time RAM, storage, CPU utilization, VM count with SVG ring charts (5s polling); VM tiles show System / Role / Status / IP; cluster IP range banner per slot |
| **Cluster Lifecycle** | Mandatory lifetime at deploy time; background reaper auto-deletes expired clusters |
| **Extension Requests** | "More than a week" triggers admin approval flow; admin can extend 1-30 days |
| **Web Terminal** | Browser-based shell via xterm.js + SocketIO; per-cluster Terminal buttons auto-set KUBECONFIG; 1-hour inactivity timeout |
| **Activity Log** | Tracks login, logout, deploy, delete, auto-delete, terminal events with user/IP; admin-visible with filtering and pagination |
| **User Management** | Admin creates accounts with auto-generated passwords; Linux user creation with group-based access; enable/disable toggle; `add-user.py` CLI for reliable user + Linux account creation in one command |
| **Unified Login** | Single login page for users and admins; admin privileges granted via `is_admin` flag |
| **Password Reset** | Self-service forgot password flow; admin-approved reset with forced password change |
| **Install Types** | UPI (fixed slots, HAProxy) and IPI baremetal (fixed DNS-backed slots, VBMC/Ironic, keepalived) |
| **Resource Check** | Validates whether a request can fit on the host; busy capacity is handled by the durable queue |
| **Deployment Queue** | Concurrent resource-limited UPI/IPI installers; queued requests show position and migration-mode IPI status |
| **Version Validation** | Checks OCP version exists on the mirror before starting deployment |
| **Cluster Deploy** | One-click deploy with install type picker, detached process |
| **Cluster Delete** | Admin: any cluster. Users: only their own. Cleans up VMs, storage, VBMC, DNS, DB records |
| **View Logs** | Live log tail (last 200 lines) with auto-refresh during deploy |
| **CSR Auto-Approver** | Systemd template service (`csr-approver@<cluster>`) auto-approves CSRs until all ClusterOperators are Available or 2-hour timeout |
| **Dynamic MOTD** | SSH login banner shows active clusters, versions (from live API), credentials, and KUBECONFIG paths |
| **Maintenance Banner** | Admin-configurable maintenance message displayed site-wide |
| **Toast Notifications** | Centered drop-in popups, auto-dismiss after 6s |
| **Dark Theme** | PatternFly 5 dark UI with Red Hat Display typography |

## VM Specifications

### UPI Clusters

| Role | Count | RAM | vCPUs | Disk | VM Name |
|------|-------|-----|-------|------|---------|
| Bootstrap | 1 | 16 GB | 4 | 120 GB | `vm-<slot>-bootstrap` |
| Master | 3 | 16 GB | 4 | 120 GB | `vm-<slot>-master-{0,1,2}` |
| Worker | 2 | 8 GB | 2 | 120 GB | `vm-<slot>-worker-{0,1}` |

Bootstrap VM is automatically destroyed after bootstrap-complete to reclaim resources.

### IPI Clusters

| Role | Count | RAM | vCPUs | Disk | VM Name |
|------|-------|-----|-------|------|---------|
| Master | 3 | 16 GB | 4 | 120 GB | `vm-<slot>-master-{0,1,2}` |
| Worker | 2 | 8 GB | 2 | 120 GB | `vm-<slot>-worker-{0,1}` |

Bootstrap VM is created and destroyed automatically by `openshift-install`.

## HAProxy Routing

Traffic routing uses SNI inspection (TLS) and Host headers (HTTP) — no VIPs required:

| Port | Protocol | Routing Method | Backends |
|------|----------|---------------|----------|
| 6443 | TCP/TLS | SNI: `api.<slot>.example.com` | Masters (bootstrap as backup) |
| 22623 | TCP/TLS | SNI: `api-int.<slot>.example.com` | Masters (bootstrap as backup) |
| 443 | TCP/TLS | SNI: `*.apps.<slot>.example.com` | Workers |
| 80 | HTTP | Host header: `*.apps.<slot>.example.com` | Workers |

## License

Apache License 2.0 — see [LICENSE](../LICENSE) for details.
