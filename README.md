# Multisite-Multivendor-Vxlan-Fabric

Ansible and Python files for deploying a multisite, multivendor VXLAN BGP-EVPN fabric and its telemetry, built on a GNS3 platform.

Each site runs its own VXLAN fabric on a different vendor platform:

1. Cisco NX-OS 9K
2. Arista EOS
3. Cumulus Linux

The fabrics are interconnected over an MPLS routing backbone running on Cisco IOS.

## Phases

**Phase 1:** Build a VXLAN fabric on each platform and advertise the overlay networks to the routing backbone.

**Phase 2:** Deploy an MPLS backbone on Cisco IOS with an OSPF underlay and a BGP vpnv4 overlay. Exchange the routes learned from each VXLAN fabric using BGP vpnv4 and route targets.

**Phase 3:** Define a multisite network between two VXLAN fabrics using a BGP underlay, and test failover.


## Repository layout

| Directory | What it contains |
|---|---|
| [arista/](arista/) | Arista EOS BGP-EVPN VXLAN fabric (Ansible, vault for secrets) |
| [cumulus/](cumulus/) | Cumulus Linux BGP-EVPN VXLAN fabric (Ansible roles, NVUE samples, runbook) |
| [mpls/](mpls/) | Cisco IOS-XE MPLS backbone (P/PE): OSPF + LDP core, MP-BGP vpnv4, TENANT (Phase 2) and DCI (Phase 3) VRFs to the border leafs |
| [kubernetes/](kubernetes/) | HA kubeadm Kubernetes lab cluster with MetalLB, Prometheus and Grafana |
| [netbox/](netbox/) | Sync of the repo inventories into the lab NetBox (devices, interfaces, cables, IPAM, VLANs/VNIs, VRFs) |
| [inventory/](inventory/) | Shared inventory |

## Getting started

```
make venv                                        # create .venv with the pinned Ansible
make run VENDOR=cumulus PLAYBOOK=site.yml        # run a vendor playbook
make run VENDOR=kubernetes                       # build the Kubernetes lab cluster
make check VENDOR=arista                         # dry-run with --check --diff
make help                                        # all targets
```

## Telemetry: Kubernetes monitoring cluster

A 6-VM Kubernetes cluster (3 control-plane, 3 workers) on libvirt hosts the monitoring stack
for the fabric. It is built by [kubernetes/site.yml](kubernetes/site.yml):

| Component | Detail |
|---|---|
| Kubernetes | kubeadm, containerd, HA API behind a kube-vip VIP (192.168.122.90) |
| CNI | Calico via tigera-operator |
| LoadBalancer | MetalLB L2, pool 192.168.122.50-79 |
| Ingress | Traefik, default IngressClass, 192.168.122.66; `*.apps.lab.internal` resolves to it (`--tags ingress`) |
| TLS | cert-manager with a private lab CA (ClusterIssuer `lab-ca`); wildcard `*.apps.lab.internal` as Traefik's default certificate (`--tags certs`) |
| Git | GitLab CE (Omnibus) on https://gitlab.apps.lab.internal, Git over SSH on 192.168.122.66:22 (`--tags gitlab`) |
| Storage | local-path-provisioner (default StorageClass) |
| Metrics | metrics-server, kube-prometheus-stack (Prometheus .61, Grafana .60, Alertmanager .62) |
| Fabric telemetry | SNMPv2c exporter (interfaces, CPU, memory; `--tags snmp`) and NVUE REST API exporter (BGP sessions; `--tags bgp`) polling all 8 Cumulus switches, with NTP/DNS client state over the same REST API; gNMI streaming (gnmic, `--tags gnmi`) from all 6 Arista switches, plus eAPI polling for NTP/DNS client state (all 6) and VNI/VTEP state (VTEPs); cluster-side lookups against the fabric DNS (`--tags internet`) |

The VM definitions (libvirt XML, netplan example) are in [kubernetes/libvirt/](kubernetes/libvirt/).
See [kubernetes/README.md](kubernetes/README.md) for prerequisites, run steps and rebuild instructions.

The cluster is also managed from Rancher (`kube-lab` at https://rancher.lab.internal), which runs on
its own single-node Kubespray cluster on the `ubuntu-server` VM. See the Rancher section of
[kubernetes/README.md](kubernetes/README.md).
