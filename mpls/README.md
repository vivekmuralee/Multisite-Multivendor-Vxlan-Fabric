# MPLS backbone (Cisco IOS-XE) - DCI between the Cumulus and Arista fabrics

Seven CSR1000v (IOS-XE 16.3) routers in AS 65500: P1-P3 form a BGP-free core
(OSPF area 0 + LDP); PE1-PE4 add MP-BGP vpnv4 (full iBGP mesh) and the
VRF-lite handoffs to the fabrics' border leafs.

```
 Cumulus site                                                Arista site
 cl-bl-lf-1 ─┬─ PE1 ─┐                              ┌─ PE3 ─┬─ arista-bl-lf-1
             └─ PE2 ─┤   P1 ── P2 ── P3 (OSPF+LDP)  ├─ PE4 ─┘
 cl-bl-lf-2 ─┬─ PE1  │   (full mesh, see vars)      │        ┌─ arista-bl-lf-2
             └─ PE2 ─┘                              └────────┘
```

## Services

Every PE carries two L3VPNs. Each border-leaf cable carries both: TENANT
untagged on the port, DCI on dot1q `dci_vlan` (200).

| VRF | RT | Phase | What crosses |
|---|---|---|---|
| `TENANT` | 65500:100 | 2 - inter-site routing | Each fabric's tenant VRF (Cumulus `TENANT_A`, Arista `PROD`) sends its site summary (10.20.0.0/16, 10.10.0.0/16) and receives a default route (`default-originate`). |
| `DCI` | 65500:200 | 3 - multisite VXLAN | Each fabric's default VRF sends its loopbacks/VTEPs (Cumulus 10.0.0.0/24, Arista 10.255.0.0/16) so the leafs reach the remote VTEPs directly. |

On top of DCI, the border leafs run eBGP-multihop EVPN to each other
(loopback to loopback, next hop unchanged). A route-map lets through only the
routes carrying a stretched VNI's route target (`l2_stretched_vnis`, VLAN 50 /
VNI 10050, RT 10050:10050), so leafs tunnel straight to remote leafs and the
site-local VNIs - same numbers, different subnets on each site - stay home.

## Addressing

| What | Where |
|---|---|
| Loopbacks | 172.16.255.1-3 (P), .11-14 (PE) - `host_vars/` |
| Core links | /30s from 172.16.0.0/24 - `core_links` in `group_vars/all/vars.yml` (both ends in one place) |
| PE-border leaf | TENANT 192.168.100-103.x/30, DCI 192.168.110-113.x/30 - `ce_handoffs` in `host_vars/PE*.yml`; the other ends are in `cumulus/` and `arista/` host_vars (`wan_uplinks`) |
| Management | GigabitEthernet1, vrf MGMT, 192.168.122.x - not managed here |

## MTU

Not 9216: the CSR1000v vmxnet3 (DPDK) NICs in GNS3 pass packets up to about
2032 bytes whatever the configured MTU, and drop larger frames silently. So:

* `edge_mtu: 2000` on the CE handoffs, matching the border-leaf WAN ports
  (`wan_mtu: 2000` in both fabrics). This is the largest IP packet the DCI
  carries end to end.
* `core_mtu: 2016` on the P-P and P-PE links: 2000 plus up to 4 MPLS labels.
  A VPN packet carries 2 labels (VPN + LDP, 8 bytes). With the core at 2000,
  the ingress PE refuses a 2000-byte packet with "Frag needed, mtu = 1992".

A 1500-byte host frame is 1550 bytes with VXLAN and about 1558 with the MPLS
labels, so hosts keep MTU 1500 across the DCI. Check end to end from a border
leaf with `ping -M do -s 1972 -I <loopback> <remote loopback>`. Jumbo across
sites would need a NIC type that passes jumbo frames in GNS3 (virtio-net-pci
is the one to try).

## Usage

```
make run VENDOR=mpls PLAYBOOK=render.yml    # render to build/<host>/, no device access
make check VENDOR=mpls                       # dry run
make run VENDOR=mpls                         # push
```

Credentials come from `group_vars/all/vault.yml` (the same lab admin password as
the fabrics), encrypted with `~/.ansible/mpls_vault_pass`; see `vault.yml.example`.

IOS-XE 16.3 only offers SHA-1 key exchange and drops the session after a few
failed auth attempts, so `ansible.cfg` stops paramiko from trying agent keys
first (`look_for_keys = False`).

## Verify

```
show ip ospf neighbor                 # P1/P2: 4, P3: 6, each PE: 2 - FULL
show mpls ldp neighbor                # same counts
show bgp vpnv4 unicast all summary    # 3 iBGP PEs + 2 TENANT + 2 DCI border-leaf sessions
show bgp vpnv4 unicast vrf TENANT     # 10.10.0.0/16 and 10.20.0.0/16
show bgp vpnv4 unicast vrf DCI        # 10.0.0.x/32 and 10.255.x.x/32
ping vrf DCI 10.0.0.11 source <DCI subinterface>
```
