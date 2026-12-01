# Lab Automation

Self-service tooling for shared lab systems: two independent projects that let
engineers provision short-lived clusters from a browser and clean them up
automatically.

## Projects

### [`ocp_labs/`](ocp_labs/README.md) — OpenShift lab

Automates OpenShift 4.x clusters on a shared KVM/libvirt host:

- UPI, IPI baremetal, and SNO install methods with fixed-slot allocation
- DNS (BIND), HAProxy/keepalived, DHCP, VMs, ignition, and (IPI) VBMC/ironic
- Flask + SocketIO portal with queueing, lifecycle limits, live logs, and a
  web terminal
- Console forwarding and per-cluster CSR approval

Use it when the task needs a real OpenShift cluster: operator behavior, CNI
integration, upgrade paths, or anything that depends on OpenShift APIs.

### [`kind_lab/`](kind_lab/README.md) — kind cluster lab

Self-service [kind](https://kind.sigs.k8s.io/) clusters using the Podman
provider, with storage isolated on a dedicated volume:

- Open dashboard: create and delete clusters, view logs, open a terminal, download kubeconfigs
- Web terminal (`kubectl`/`oc`) and kubeconfig download
- Lifetime reaper and per-cluster logs
- Optional OVN-Kubernetes deployment from a prebuilt image, an uploaded patch, or a public fork branch/PR

Use it when the task only needs plain Kubernetes — manifest and API testing,
quick `kubectl` sandboxes, or CNI development runs — and a full OpenShift
cluster would be wasteful.

## Repository layout

```
labs/
├── ocp_labs/     # OpenShift deployment scripts, labportal, sync units
├── kind_lab/     # kind cluster portal (agent + web portal)
├── CONTRIBUTING.md
├── LICENSE
└── README.md
```

Each project's README covers architecture, host layout, setup, limits, and
operations.

## Lab rules

These apply to both projects:

- The lab host is shared: never destroy work you did not create without
  confirmation
- Keep SELinux enforcing and open only the firewall ports you actually need
- Never commit real IP addresses, hostnames, credentials, or customer data —
  use `example.com` / `lab.example.com` in code and docs

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Workflow: open an issue, branch from
`main`, commit with sign-off, push, and open a PR linked to the issue. Never
push directly to `main`.

## License

Apache License 2.0 — see [LICENSE](LICENSE) for details.
