# NetBox inventory sync

`sync_inventory.py` fills the lab NetBox (https://netbox.apps.lab.internal, deployed by
`kubernetes/` `--tags netbox`) from this repo. Run it again whenever an inventory or vars file changes:

```
.venv/bin/python netbox/sync_inventory.py        # from the repo root
```

It authenticates with the admin v2 token in `kubernetes/artifacts/netbox-admin-api-{key,token}` and
verifies TLS against `kubernetes/artifacts/lab-root-ca.crt` (override with `NETBOX_URL`,
`NETBOX_TOKEN_KEY`, `NETBOX_TOKEN`, `NETBOX_CA`). Only the plain vars files are read, never the vaults.

**Idempotent and additive:** each object is looked up by its natural key (name, slug, prefix + VRF,
address + VRF + interface, ...), created when missing and patched only in the fields the script owns.
Nothing is deleted, and objects you add by hand are left alone. Everything it touches is tagged
`repo-sync`. A cable is created only if both interfaces are free; an interface already cabled
somewhere else is reported and not touched.

| NetBox | From |
|---|---|
| Sites DC-ARISTA, DC-CUMULUS, MPLS-BACKBONE, LAB-MGMT (region GNS3 Lab) | one per inventory |
| 21 devices, role/platform/type, primary IP = management IP, `bgp_asn` custom field | `*/inventory/hosts.yml`, `group_vars`, `host_vars` |
| Interfaces with MTU, VRF, description; subinterfaces `.200`; SVIs; loopbacks | uplinks, downlinks, `wan_uplinks`, `ce_handoffs`, `core_links`, `vni_mappings` |
| 45 cables: fabric 20, MPLS core 11, WAN handoffs 8, test hosts 6 | the same link lists, both ends |
| 6 endpoints (PC1-PC4, PC9, PC10) | `host_ports` (no IPs - the repo has none) |
| VRFs PROD, TENANT_A (custom field `l3vni`), TENANT, DCI with route targets | `l3vni`, `pe_vrfs` |
| VLAN groups per fabric; VLANs; L2VPNs (VXLAN-EVPN, identifier = VNI), VNI 10050 terminated at both sites | `vni_mappings`, `l2_stretched_vnis`, `dci_vlan` |
| Prefixes: management, tenant (anycast gateway), loopback pools, every /31 and /30 link, handoffs in both VRFs | computed from the link IPs |
| 14 private ASNs (RFC 6996) | `router_asn`, `spine_asn`, `backbone_asn` |
| Cluster kube-lab: 8 VMs (vCPU/memory from `kubernetes/libvirt/*.xml`), node IPs, API VIP, MetalLB service IPs and IP ranges | `kubernetes/inventory`, `group_vars/all.yml` |

Notes
- Management IPs are in the global table (prefix 192.168.122.0/24); the devices put them in their
  own mgmt VRF (`mgmt` on Arista/Cumulus, `MGMT` on IOS-XE), which the interface description says.
- The same anycast gateway IP is on every leaf's SVI (role anycast), so it appears once per leaf.
- Handoff /30s exist twice: in the PE's VRF (TENANT, DCI) and on the border leaf side (PROD or
  TENANT_A, and the global table for the DCI subinterfaces).
- Not in the repo, so not in NetBox: endpoint IPs, the GNS3 management switches/NAT cloud, the
  ubuntu-server (Rancher) VM.
