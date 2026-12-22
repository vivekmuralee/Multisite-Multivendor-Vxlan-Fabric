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

### Logging in

Until TACACS+ is on, every router has one local account: **`admin`**, privilege 15,
with the Ansible password (`vault_ansible_password`). Show it from `mpls/` with
`ansible-vault view group_vars/all/vault.yml`. Management IPs (Gi1, vrf MGMT): P1 .20,
P2 .21, P3 .16, PE1 .18, PE2 .19, PE3 .22, PE4 .23 (192.168.122.x); names
`p1.lab.internal` … `pe4.lab.internal` resolve on the lab DNS. From OpenSSH:

```
ssh -o KexAlgorithms=+diffie-hellman-group14-sha1 -o HostKeyAlgorithms=+ssh-rsa admin@192.168.122.20
```

There is no enable secret: a session that lands on privilege 1 cannot `enable`.

## Management services (NTP, DNS, SNMP, TACACS+)

Same servers as the Arista and Cumulus fabrics (Kubernetes cluster, `kubernetes/`),
all reached through vrf MGMT. Hand-apply guide: `samples/mpls_mgmt_sample_config.txt`.

Per-router hand-apply guides with everything above (core, PE services, NTP/DNS, TACACS+):
`samples/<router>_sample_config.txt` (P1-P3, PE1-PE4), built from `render.yml`'s output in
`build/<router>/` (`10-core.cfg`, `20-pe.cfg`, `30-mgmt.cfg`), so they match what Ansible pushes.

| Service | Server | How | State |
|---|---|---|---|
| NTP | 192.168.122.65 (chrony) | `site.yml --tags mgmt` (role `mpls_mgmt`) | on all 7, synced |
| DNS | 192.168.122.64 (CoreDNS, `lab.internal`) | `site.yml --tags mgmt` | on all 7 |
| SNMP (telemetry) | Prometheus SNMP exporter -> Grafana "Cisco MPLS Backbone" | `site.yml --tags mgmt` (community `snmp_community`, ACL `SNMP_RO`) | P2, P3, PE1-PE4 (P1 pending) |
| TACACS+ | 192.168.122.63 (tac_plus-ng) | `tacacs.yml`, one router at a time | **not on any router yet** |

`mpls_mgmt` also removes the factory NTP/DNS leftovers (`pool.ntp.org`,
`time-pnp.cisco.com`, `8.8.8.8`, `attlocal.net`) and adds the config `archive` that
`configure terminal revert timer` needs.

`tacacs.yml` stages the change in one SSH session under a 10-minute revert timer, then
logs in fresh as `admin` (must land on 15), `netadmin` (15) and `netops` (1) before
`configure confirm`. It checks first that the server's `admin` entry has the routers'
admin password: IOS falls back to `local` only when the server is unreachable, not
when it rejects. Its first run (P1) stopped right after `aaa new-model` and left P1
at privilege 1: with AAA on and no `aaa authorization exec`, IOS ignores the local
`privilege 15`. The line order is now safe after every line (see the sample); do P1 by
hand from the sample before running the playbook again.

## Verify

```
show ip ospf neighbor                 # P1/P2: 4, P3: 6, each PE: 2 - FULL
show mpls ldp neighbor                # same counts
show bgp vpnv4 unicast all summary    # 3 iBGP PEs + 2 TENANT + 2 DCI border-leaf sessions
show bgp vpnv4 unicast vrf TENANT     # 10.10.0.0/16 and 10.20.0.0/16
show bgp vpnv4 unicast vrf DCI        # 10.0.0.x/32 and 10.255.x.x/32
ping vrf DCI 10.0.0.11 source <DCI subinterface>
```

## Telemetry (Grafana)

IOS-XE 16.3 has no gNMI or model-driven telemetry (`gnmi-yang` is rejected; both arrived in
16.6-16.8), so the routers are polled over SNMPv2c by the Prometheus SNMP exporter on the
Kubernetes cluster (`kubernetes/`, `--tags snmp`, targets `snmp_mpls_targets`). Modules: `if_mib`,
`system`, `cisco_device` (CPU, memory pools) and the hand-written `mpls_routing` (BGP4-MIB peers
incl. the VRF sessions, CISCO-BGP4-MIB accepted prefixes, OSPF-MIB neighbors, MPLS-LDP-STD-MIB
sessions). Series carry `vendor="cisco"` and `role="p"|"pe"`.

Dashboard **Cisco MPLS Backbone**: http://192.168.122.60/d/cisco-mpls (`kubernetes/dashboards/cisco-mpls.json`).
Healthy backbone: 7 routers reporting, OSPF full 22, LDP operational 22, BGP established 28,
nothing "not full / not established", links down 0.
