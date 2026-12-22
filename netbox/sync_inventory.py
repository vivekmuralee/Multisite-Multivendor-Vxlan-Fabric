#!/usr/bin/env python3
"""Populate NetBox from this repo's inventories (idempotent, additive).

Sources (plain YAML only - the vault files are never read):
  arista/   inventory, group_vars/all/vars.yml, group_vars/*.yml, host_vars/*.yml
  cumulus/  same layout
  mpls/     same layout (core_links, ce_handoffs, pe_vrfs)
  kubernetes/ inventory, group_vars/all.yml (DNS records, MetalLB service IPs), libvirt/*.xml

Every object is looked up by its natural key, created when missing, and patched only in the
fields this script owns. Nothing is deleted. Everything it touches gets the tag "repo-sync".

  ../.venv/bin/python netbox/sync_inventory.py            # from the repo root
  NETBOX_URL=... NETBOX_TOKEN_KEY=... NETBOX_TOKEN=... netbox/sync_inventory.py

Defaults: https://netbox.apps.lab.internal, token from kubernetes/artifacts/netbox-admin-api-{key,token},
CA kubernetes/artifacts/lab-root-ca.crt.
"""
import collections
import ipaddress
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ART = REPO / "kubernetes" / "artifacts"
TAG = "repo-sync"
MGMT_NET = ipaddress.ip_network("192.168.122.0/24")


# ----------------------------------------------------------------------------- NetBox client
class NetBox:
    def __init__(self, url, key, token, cafile):
        self.url = url.rstrip("/")
        self.hdr = {"Authorization": f"Bearer nbt_{key}.{token}",
                    "Accept": "application/json", "Content-Type": "application/json"}
        self.ctx = ssl.create_default_context(cafile=cafile)
        self.stats = collections.Counter()

    def req(self, method, path, body=None, params=None):
        u = f"{self.url}/api/{path.strip('/')}/"
        if params:
            u += "?" + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(u, data=data, method=method, headers=self.hdr)
        try:
            with urllib.request.urlopen(r, context=self.ctx, timeout=60) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {u}\n  HTTP {e.code}: {e.read()[:800].decode(errors='replace')}\n  body: {body}")

    def find(self, ep, params):
        r = self.req("GET", ep, params={**params, "limit": 3})
        if r["count"] > 1:
            sys.exit(f"ambiguous lookup {ep} {params}: {r['count']} matches")
        return r["results"][0] if r["count"] else None

    def get(self, ep, oid):
        return self.req("GET", f"{ep}/{oid}")

    def upsert(self, ep, lookup, data, tag=True):
        """lookup: API filter params; data: fields to create/own."""
        data = dict(data)
        obj = self.find(ep, lookup)
        kind = ep.split("/")[-1]
        if obj is None:
            if tag:
                data["tags"] = [{"slug": TAG}]
            obj = self.req("POST", ep, data)
            self.stats[f"{kind} created"] += 1
            return obj
        patch = {}
        for k, v in data.items():
            if k == "custom_fields":
                cur = obj.get("custom_fields") or {}
                diff = {ck: cv for ck, cv in v.items() if norm(cur.get(ck)) != norm(cv)}
                if diff:
                    patch["custom_fields"] = diff
            elif norm(obj.get(k)) != norm(v):
                patch[k] = v
        if tag and "tags" in obj and TAG not in {t["slug"] for t in obj["tags"]}:
            patch["tags"] = [{"slug": t["slug"]} for t in obj["tags"]] + [{"slug": TAG}]
        if patch:
            obj = self.req("PATCH", f"{ep}/{obj['id']}", patch)
            self.stats[f"{kind} updated"] += 1
        else:
            self.stats[f"{kind} unchanged"] += 1
        return obj


def norm(v):
    """Make an API value comparable with what we send."""
    if isinstance(v, dict):
        if "id" in v:
            return v["id"]
        if "value" in v and "label" in v:
            return v["value"]
        if "slug" in v and len(v) == 1:
            return v["slug"]
        return {k: norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return sorted((norm(x) for x in v), key=str)
    if v == "":
        return None
    return v


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


# ----------------------------------------------------------------------------- repo readers
def y(path):
    with open(path) as f:
        return yaml.safe_load(f) or {}


def walk_groups(node, group, out):
    """Flatten an Ansible YAML inventory: host -> {"groups": all groups incl. parents, "vars": ...}.
    A group may be listed as a child before its hosts are defined (border_leaf under leaf), so
    collect the whole group graph first, then resolve membership transitively."""
    hosts_of, children_of, hvars = collections.defaultdict(set), collections.defaultdict(set), {}

    def collect(n, g):
        for h, hv in (n.get("hosts") or {}).items():
            hosts_of[g].add(h)
            hvars.setdefault(h, {}).update(hv or {})
        for c, cn in (n.get("children") or {}).items():
            children_of[g].add(c)
            collect(cn or {}, c)
    collect(node, group)

    def members(g, seen=()):
        m = set(hosts_of[g])
        for c in children_of[g] - set(seen):
            m |= members(c, seen + (g,))
        return m
    for g in set(hosts_of) | set(children_of):
        for h in members(g):
            out.setdefault(h, {"groups": set(), "vars": hvars.get(h, {})})["groups"].add(g)
    return out


def load_vendor(name):
    """Merged (unrendered) vars per host, in Ansible precedence order all < group < host."""
    base = REPO / name
    inv = walk_groups(y(base / "inventory" / "hosts.yml")["all"], "all", {})
    gv = {}
    for p in sorted((base / "group_vars").glob("*.yml")):
        gv[p.stem] = y(p)
    allv = {}
    for p in sorted((base / "group_vars" / "all").glob("*.yml")):
        if "vault" not in p.name:
            allv.update(y(p))
    hosts = {}
    for h, info in inv.items():
        v = dict(allv)
        # parents before children: border_leaf (child of leaf) wins over leaf
        for g in ("fabric", "spine", "leaf", "border_leaf", "p", "pe", "backbone"):
            if g in info["groups"] and g in gv:
                v.update(gv[g])
        hv = base / "host_vars" / f"{h}.yml"
        if hv.exists():
            v.update(y(hv))
        v.update(info["vars"])
        v["_groups"] = info["groups"]
        hosts[h] = render(v)
    return hosts, allv


def render(v):
    """Resolve the simple '{{ var }}' references used in these vars files."""
    def r(x):
        if isinstance(x, str):
            m = re.fullmatch(r"\{\{\s*(\w+)\s*\}\}", x.strip())
            if m and m.group(1) in v and not isinstance(v[m.group(1)], str):
                return v[m.group(1)]
            if m and m.group(1) in v:
                return r(v[m.group(1)])
            return x
        if isinstance(x, list):
            return [r(i) for i in x]
        if isinstance(x, dict):
            return {k: r(i) for k, i in x.items()}
        return x
    return {k: r(x) for k, x in v.items()}


# ----------------------------------------------------------------------------- sync
def main():
    url = os.environ.get("NETBOX_URL", "https://netbox.apps.lab.internal")
    key = os.environ.get("NETBOX_TOKEN_KEY") or (ART / "netbox-admin-api-key").read_text().strip()
    tok = os.environ.get("NETBOX_TOKEN") or (ART / "netbox-admin-api-token").read_text().strip()
    ca = os.environ.get("NETBOX_CA", str(ART / "lab-root-ca.crt"))
    nb = NetBox(url, key, tok, ca)
    print("NetBox", nb.req("GET", "status")["netbox-version"], "at", url)

    arista, arista_all = load_vendor("arista")
    cumulus, cumulus_all = load_vendor("cumulus")
    mpls, mpls_all = load_vendor("mpls")
    k8s_vars = y(REPO / "kubernetes" / "group_vars" / "all.yml")
    k8s_inv = walk_groups(y(REPO / "kubernetes" / "inventory" / "hosts.yml")["all"], "all", {})
    dns = {r["ip"]: f"{r['name']}.{k8s_vars['dns_domain']}" for r in k8s_vars["dns_records"]
           if r.get("ptr", True)}
    domain = k8s_vars["dns_domain"]

    # -- tag, custom fields, roles ----------------------------------------------------
    nb.upsert("extras/tags", {"slug": TAG}, {"name": TAG, "slug": TAG, "color": "607d8b",
              "description": "Managed by netbox/sync_inventory.py from the fabric repo"}, tag=False)
    nb.upsert("extras/custom-fields", {"name": "bgp_asn"}, {
        "name": "bgp_asn", "label": "BGP ASN", "type": "object", "related_object_type": "ipam.asn",
        "object_types": ["dcim.device"], "group_name": "Routing",
        "description": "Local BGP AS number (router_asn in the repo)"}, tag=False)
    nb.upsert("extras/custom-fields", {"name": "l3vni"}, {
        "name": "l3vni", "label": "L3 VNI", "type": "integer", "object_types": ["ipam.vrf"],
        "group_name": "EVPN", "description": "Symmetric IRB L3 VNI of this tenant VRF"}, tag=False)

    ipam_role = {}
    for n, d in [("Management", "Out-of-band management"), ("Loopback", "Router IDs / VTEPs"),
                 ("Point-to-point", "Fabric and core links"), ("Tenant", "Tenant subnets (anycast gateway)"),
                 ("WAN handoff", "Border leaf <-> PE VRF-lite"), ("DCI", "Border leaf <-> PE DCI underlay (VLAN 200)")]:
        ipam_role[n] = nb.upsert("ipam/roles", {"slug": slug(n)}, {"name": n, "slug": slug(n), "description": d})["id"]

    # -- region, sites ------------------------------------------------------------------
    region = nb.upsert("dcim/regions", {"slug": "gns3-lab"}, {"name": "GNS3 Lab", "slug": "gns3-lab"})["id"]
    site = {}
    for n, d in [("DC-ARISTA", "Site A: Arista EOS BGP EVPN VXLAN fabric (2 spine, 2 leaf, 2 border leaf)"),
                 ("DC-CUMULUS", "Site B: Cumulus Linux BGP EVPN VXLAN fabric (2 spine, 4 leaf, 2 border leaf)"),
                 ("MPLS-BACKBONE", "Cisco CSR1000v MPLS L3VPN backbone (P1-P3, PE1-PE4) between the sites"),
                 ("LAB-MGMT", "Lab host: libvirt management network 192.168.122.0/24 and the kube-lab cluster")]:
        site[n] = nb.upsert("dcim/sites", {"slug": slug(n)}, {
            "name": n, "slug": slug(n), "status": "active", "region": region, "description": d})["id"]

    # -- ASNs -------------------------------------------------------------------------------
    rir = nb.upsert("ipam/rirs", {"slug": "rfc6996"}, {"name": "RFC 6996 (private)", "slug": "rfc6996",
                    "is_private": True})["id"]
    asn_sites = collections.defaultdict(set)
    asn_desc = {}
    for hosts, s in ((arista, "DC-ARISTA"), (cumulus, "DC-CUMULUS")):
        for h, v in hosts.items():
            if "router_asn" in v:
                a = int(v["router_asn"])
                asn_sites[a].add(site[s])
                asn_desc.setdefault(a, [])
                asn_desc[a].append(h)
    asn_sites[int(mpls_all["backbone_asn"])].add(site["MPLS-BACKBONE"])
    asn_desc[int(mpls_all["backbone_asn"])] = ["MPLS backbone (PE1-PE4)"]
    asn_id = {}
    for a in sorted(asn_sites):
        asn_id[a] = nb.upsert("ipam/asns", {"asn": a}, {
            "asn": a, "rir": rir, "sites": sorted(asn_sites[a]),
            "description": ", ".join(sorted(asn_desc[a]))[:200]})["id"]

    # -- vendors, types, platforms, roles ---------------------------------------------------
    mfr = {n: nb.upsert("dcim/manufacturers", {"slug": slug(n)}, {"name": n, "slug": slug(n)})["id"]
           for n in ("Arista", "NVIDIA", "Cisco", "Generic", "Canonical")}
    dtype = {}
    for model, m, desc in [("vEOS-lab", "Arista", "Arista vEOS-lab (QEMU, GNS3)"),
                           ("Cumulus VX", "NVIDIA", "NVIDIA Cumulus Linux VX (QEMU, GNS3)"),
                           ("CSR1000v", "Cisco", "Cisco CSR1000v IOS-XE 16.3.2 (QEMU, GNS3)"),
                           ("Virtual PC", "Generic", "GNS3 end host (VPCS / MicroCore Linux)")]:
        dtype[model] = nb.upsert("dcim/device-types", {"slug": slug(model)}, {
            "manufacturer": mfr[m], "model": model, "slug": slug(model), "u_height": 0,
            "description": desc})["id"]
    platform = {}
    for n, m, drv, desc in [("Arista EOS", "Arista", "eos", "arista.eos.eos"),
                            ("Cumulus Linux", "NVIDIA", "", "NVUE (nv set); 5.4 and 5.16 in the lab"),
                            ("Cisco IOS-XE", "Cisco", "ios", "cisco.ios.ios, IOS-XE 16.3.2"),
                            ("Ubuntu 24.04", "Canonical", "", "Kubernetes nodes")]:
        platform[n] = nb.upsert("dcim/platforms", {"slug": slug(n)}, {
            "name": n, "slug": slug(n), "manufacturer": mfr[m], "description": desc})["id"]
    role = {}
    for n, color, vm in [("Spine", "2196f3", False), ("Leaf", "4caf50", False), ("Border leaf", "ff9800", False),
                         ("P router", "9c27b0", False), ("PE router", "e91e63", False),
                         ("Endpoint", "9e9e9e", False), ("K8s control plane", "3f51b5", True),
                         ("K8s worker", "009688", True)]:
        role[n] = nb.upsert("dcim/device-roles", {"slug": slug(n)}, {
            "name": n, "slug": slug(n), "color": color, "vm_role": vm})["id"]

    # -- route targets, VRFs ---------------------------------------------------------------
    def rt(name, desc=""):
        return nb.upsert("ipam/route-targets", {"name": name}, {"name": name, "description": desc})["id"]

    vrf = {}
    l3 = arista_all["l3vni"]
    t = rt(l3["route_target"], "Arista PROD L3VNI")
    vrf["PROD"] = nb.upsert("ipam/vrfs", {"name": "PROD"}, {
        "name": "PROD", "enforce_unique": False, "import_targets": [t], "export_targets": [t],
        "description": f"Arista site tenant VRF (L3VNI {l3['vni']}); VRF-lite to PE3/PE4 vrf TENANT",
        "custom_fields": {"l3vni": int(l3["vni"])}})["id"]
    l3c = cumulus_all["l3vni"]
    vrf[l3c["vrf"]] = nb.upsert("ipam/vrfs", {"name": l3c["vrf"]}, {
        "name": l3c["vrf"], "enforce_unique": False,
        "description": f"Cumulus site tenant VRF (L3VNI {l3c['vni']}, VLAN {l3c['vlan']}); VRF-lite to PE1/PE2 vrf TENANT",
        "custom_fields": {"l3vni": int(l3c["vni"])}})["id"]
    for pv in mpls_all["pe_vrfs"]:
        t = rt(pv["rt"], f"MPLS L3VPN {pv['name']}")
        vrf[pv["name"]] = nb.upsert("ipam/vrfs", {"name": pv["name"]}, {
            "name": pv["name"], "enforce_unique": False, "import_targets": [t], "export_targets": [t],
            "description": f"MPLS L3VPN on PE1-PE4 (vrf id {pv['id']}, RD <loopback>:{pv['id']})"})["id"]

    # -- VLAN groups, VLANs, L2VPNs (VNIs) --------------------------------------------------
    vlan = {}   # (site, vid) -> id
    fabrics = [("DC-ARISTA", arista_all, "arista"), ("DC-CUMULUS", cumulus_all, "cumulus")]
    for s, allv, _ in fabrics:
        g = nb.upsert("ipam/vlan-groups", {"slug": slug(s)}, {
            "name": s, "slug": slug(s), "scope_type": "dcim.site", "scope_id": site[s]})["id"]
        rows = [(m["vlan"], m["name"], f"VNI {m['vni']}") for m in allv["vni_mappings"]]
        rows += [(m["vlan"], m["name"], f"VNI {m['vni']}, stretched to the other site over the MPLS DCI")
                 for m in allv.get("l2_stretched_vnis", [])]
        if "vlan" in allv["l3vni"]:
            rows.append((allv["l3vni"]["vlan"], f"L3VNI_{allv['l3vni']['vrf']}", f"L3VNI {allv['l3vni']['vni']}"))
        bl_dci = (y(REPO / ("arista" if s == "DC-ARISTA" else "cumulus") / "group_vars" / "border_leaf.yml")
                  .get("dci_vlan"))
        if bl_dci:
            rows.append((bl_dci, "DCI", "dot1q tag of the border leaf <-> PE DCI subinterfaces"))
        for vid, name, d in rows:
            vlan[(s, vid)] = nb.upsert("ipam/vlans", {"group_id": g, "vid": vid}, {
                "vid": vid, "name": name, "group": g, "status": "active", "description": d})["id"]

    def l2vpn(name, vni, desc, vlan_ids):
        lid = nb.upsert("vpn/l2vpns", {"slug": slug(name)}, {
            "name": name, "slug": slug(name), "type": "vxlan-evpn", "identifier": vni,
            "description": desc})["id"]
        for vid in vlan_ids:
            nb.upsert("vpn/l2vpn-terminations", {"vlan_id": vid}, {
                "l2vpn": lid, "assigned_object_type": "ipam.vlan", "assigned_object_id": vid})

    for s, allv, short in fabrics:
        for m in allv["vni_mappings"]:
            l2vpn(f"{short.upper()}-VNI{m['vni']}-{m['name']}", m["vni"], f"{s} VLAN {m['vlan']} {m['name']}",
                  [vlan[(s, m["vlan"])]])
    for m in arista_all.get("l2_stretched_vnis", []):
        l2vpn(f"VNI{m['vni']}-{m['name']}", m["vni"], "L2 stretch between both sites over the MPLS DCI",
              [vlan[(s, m["vlan"])] for s, _, _ in fabrics if (s, m["vlan"]) in vlan])

    # -- prefixes & IP ranges -------------------------------------------------------------------
    def prefix(p, desc, s=None, v=None, r=None, vl=None, status="active", pool=False):
        data = {"prefix": str(p), "status": status, "description": desc, "vrf": v, "is_pool": pool,
                "role": ipam_role.get(r) if r else None, "vlan": vl}
        if s:
            data.update({"scope_type": "dcim.site", "scope_id": site[s]})
        look = {"prefix": str(p), "vrf_id": v if v else "null"}
        return nb.upsert("ipam/prefixes", look, data)

    prefix(MGMT_NET, "Lab management (libvirt network virbr0). Devices use it in vrf mgmt / MGMT.",
           "LAB-MGMT", r="Management")
    for start, end, d in [(k8s_vars.get("metallb_pool_start", "192.168.122.50"),
                           k8s_vars.get("metallb_pool_end", "192.168.122.79"), "MetalLB L2 pool (kube-lab LoadBalancer IPs)"),
                          ("192.168.122.128", "192.168.122.240", "libvirt DHCP range")]:
        nb.upsert("ipam/ip-ranges", {"start_address": f"{start}/24", "end_address": f"{end}/24"}, {
            "start_address": f"{start}/24", "end_address": f"{end}/24", "status": "active", "description": d})

    prefix(arista_all.get("tenant_summary") or y(REPO / "arista/group_vars/border_leaf.yml")["tenant_summary"],
           "Arista site tenant summary", "DC-ARISTA", vrf["PROD"], "Tenant", status="container")
    prefix(cumulus_all["tenant_summary"], "Cumulus site tenant summary", "DC-CUMULUS", vrf[l3c["vrf"]],
           "Tenant", status="container")
    for s, allv, _ in fabrics:
        v = vrf["PROD"] if s == "DC-ARISTA" else vrf[l3c["vrf"]]
        for m in allv["vni_mappings"]:
            net = ipaddress.ip_interface(m["anycast_gw_ip"]).network
            prefix(net, f"VLAN {m['vlan']} {m['name']} (VNI {m['vni']}), anycast gateway "
                   f"{ipaddress.ip_interface(m['anycast_gw_ip']).ip}", s, v, "Tenant", vlan[(s, m["vlan"])])
    for p, s, d in [("10.255.0.0/24", "DC-ARISTA", "Arista Loopback0 (router IDs)"),
                    ("10.255.1.0/24", "DC-ARISTA", "Arista Loopback1 (VTEPs)"),
                    ("10.0.0.0/24", "DC-CUMULUS", "Cumulus loopbacks (router ID = VTEP)"),
                    ("172.16.255.0/24", "MPLS-BACKBONE", "MPLS Loopback0 (router IDs, LDP, BGP)")]:
        prefix(p, d, s, r="Loopback", pool=True)
    for p, s, d in [("10.0.1.0/24", "DC-ARISTA", "Arista links to arista-sp-1 (/31)"),
                    ("10.0.2.0/24", "DC-ARISTA", "Arista links to arista-sp-2 (/31)"),
                    ("172.16.0.0/24", "MPLS-BACKBONE", "MPLS core links (/30)")]:
        prefix(p, d, s, r="Point-to-point", status="container")

    # -- devices ---------------------------------------------------------------------------------
    dev = {}
    iface = {}   # (device, name) -> id

    def device(name, r, dt, pl, s, asn=None, comments=""):
        data = {"name": name, "role": role[r], "device_type": dtype[dt], "site": site[s], "status": "active",
                "comments": comments}
        if pl:
            data["platform"] = platform[pl]
        if asn:
            data["custom_fields"] = {"bgp_asn": asn_id[int(asn)]}
        dev[name] = nb.upsert("dcim/devices", {"name": name, "site_id": site[s]}, data)["id"]

    def intf(d, name, typ="1000base-t", desc="", mtu=None, v=None, parent=None, mgmt=False,
             mode=None, untagged=None):
        data = {"device": dev[d], "name": name, "type": typ, "description": desc, "mtu": mtu, "vrf": v,
                "mgmt_only": mgmt, "enabled": True}
        if parent:
            data["parent"] = iface[(d, parent)]
        if mode:
            data["mode"] = mode
            data["untagged_vlan"] = untagged
        iface[(d, name)] = nb.upsert("dcim/interfaces", {"device_id": dev[d], "name": name}, data)["id"]
        return iface[(d, name)]

    def ip(d, ifname, addr, v=None, r=None, desc="", dns_name="", ip_role=None):
        iid = iface[(d, ifname)]
        data = {"address": str(addr), "vrf": v, "status": "active", "assigned_object_type": "dcim.interface",
                "assigned_object_id": iid, "description": desc, "dns_name": dns_name, "role": ip_role}
        return nb.upsert("ipam/ip-addresses", {"address": str(addr), "vrf_id": v if v else "null",
                                               "interface_id": iid}, data)["id"]

    def primary(d, ipid):
        nb.upsert("dcim/devices", {"name": d, "id": dev[d]}, {"primary_ip4": ipid}, tag=False)

    links = []   # (devA, ifA, devB, ifB, label)

    # Arista
    amtu = arista_all["fabric_mtu"]
    for h, v in sorted(arista.items()):
        g = v["_groups"]
        r = "Border leaf" if "border_leaf" in g else ("Spine" if "spine" in g else "Leaf")
        device(h, r, "vEOS-lab", "Arista EOS", "DC-ARISTA", v.get("router_asn") or arista_all["spine_asn"],
               "From arista/inventory/hosts.yml and arista/host_vars/" + h + ".yml")
        intf(h, "Management1", desc=f"vrf {arista_all['mgmt_vrf']}", mgmt=True)
        mid = ip(h, "Management1", f"{v['ansible_host']}/{arista_all['mgmt_prefixlen']}",
                 desc=f"{h} management (vrf {arista_all['mgmt_vrf']})", dns_name=dns.get(v["ansible_host"], ""))
        primary(h, mid)
        intf(h, "Loopback0", "virtual", "Router ID")
        ip(h, "Loopback0", f"{v['router_id']}/32", desc=f"{h} router ID", ip_role="loopback")
        if v.get("vtep_ip"):
            intf(h, "Loopback1", "virtual", "VTEP")
            ip(h, "Loopback1", f"{v['vtep_ip']}/32", desc=f"{h} VTEP", ip_role="loopback")
            for m in arista_all["vni_mappings"]:
                intf(h, f"Vlan{m['vlan']}", "virtual", f"{m['name']} anycast gateway", v=vrf["PROD"])
                ip(h, f"Vlan{m['vlan']}", m["anycast_gw_ip"], vrf["PROD"], desc=f"{m['name']} anycast gateway",
                   ip_role="anycast")
    for h, v in sorted(arista.items()):
        for u in v.get("uplinks", []):
            intf(h, u["interface"], desc=u.get("description", ""), mtu=amtu)
            ip(h, u["interface"], f"{u['ip']}/{arista_all['p2p_prefixlen']}", desc=f"{h} -> {u['peer']}")
            intf(u["peer"], u["peer_interface"], desc=f"LEAF: {h}", mtu=amtu)
            ip(u["peer"], u["peer_interface"], f"{u['peer_ip']}/{arista_all['p2p_prefixlen']}",
               desc=f"{u['peer']} -> {h}")
            net = ipaddress.ip_interface(f"{u['ip']}/{arista_all['p2p_prefixlen']}").network
            prefix(net, f"{h} {u['interface']} <-> {u['peer']} {u['peer_interface']}", "DC-ARISTA",
                   r="Point-to-point")
            links.append((h, u["interface"], u["peer"], u["peer_interface"], "fabric"))
        for hp in v.get("host_ports", []):
            intf(h, hp["interface"], desc=hp["description"], mode="access",
                 untagged=vlan[("DC-ARISTA", hp["vlan"])])
            links.append((h, hp["interface"], hp["description"].split("-")[0], "eth0", "host"))

    # Cumulus
    cmtu = cumulus_all["fabric_mtu"]
    for h, v in sorted(cumulus.items()):
        g = v["_groups"]
        r = "Border leaf" if "border_leaf" in g else ("Spine" if "spine" in g else "Leaf")
        device(h, r, "Cumulus VX", "Cumulus Linux", "DC-CUMULUS", v.get("router_asn"),
               f"From cumulus/inventory/hosts.yml and cumulus/host_vars/{h}.yml. Cumulus Linux "
               f"{v.get('cumulus_os_version', '5.4')}.")
        intf(h, "eth0", desc="vrf mgmt", mgmt=True)
        mid = ip(h, "eth0", f"{v['ansible_host']}/24", desc=f"{h} management (vrf mgmt)",
                 dns_name=dns.get(v["ansible_host"], ""))
        primary(h, mid)
        intf(h, "lo", "virtual", "Router ID" + (" / VTEP" if v.get("vtep_ip") else ""))
        ip(h, "lo", v["loopback_ip"], desc=f"{h} loopback" + (" (VTEP)" if v.get("vtep_ip") else ""),
           ip_role="loopback")
        if "spine" not in g:
            for m in cumulus_all["vni_mappings"]:
                intf(h, f"vlan{m['vlan']}", "virtual", f"{m['name']} anycast gateway", v=vrf[l3c["vrf"]])
                ip(h, f"vlan{m['vlan']}", m["anycast_gw_ip"], vrf[l3c["vrf"]],
                   desc=f"{m['name']} anycast gateway", ip_role="anycast")
    for h, v in sorted(cumulus.items()):
        if "spine" in v["_groups"]:
            for dl in v.get("downlinks", []):
                intf(h, dl["interface"], desc=f"LEAF: {dl['peer']} (BGP unnumbered)", mtu=cmtu)
        else:
            for u in v.get("uplinks", []):
                intf(h, u["interface"], desc=f"SPINE: {u['peer']} (BGP unnumbered)", mtu=cmtu)
        for hp in v.get("host_ports", []):
            intf(h, hp["interface"], desc=hp["description"], mode="access",
                 untagged=vlan[("DC-CUMULUS", hp["vlan"])])
            links.append((h, hp["interface"], hp["description"].split("-")[0], "eth0", "host"))
    spines = [h for h, v in cumulus.items() if "spine" in v["_groups"]]
    for sp in spines:
        for dl in cumulus[sp].get("downlinks", []):
            leaf_if = next(u["interface"] for u in cumulus[dl["peer"]]["uplinks"] if u["peer"] == sp)
            links.append((sp, dl["interface"], dl["peer"], leaf_if, "fabric"))

    # MPLS
    for h, v in sorted(mpls.items()):
        pe = "pe" in v["_groups"]
        device(h, "PE router" if pe else "P router", "CSR1000v", "Cisco IOS-XE", "MPLS-BACKBONE",
               mpls_all["backbone_asn"] if pe else None,
               f"From mpls/inventory/hosts.yml and mpls/host_vars/{h}.yml. OSPF {mpls_all['ospf_process']} "
               f"area {mpls_all['ospf_area']} + LDP" + ("; MP-BGP vpnv4" if pe else " (BGP-free core)"))
        intf(h, mpls_all["mgmt_intf"], desc=f"vrf {mpls_all['mgmt_vrf']}", mgmt=True)
        mid = ip(h, mpls_all["mgmt_intf"], f"{v['ansible_host']}/24", desc=f"{h} management (vrf MGMT)",
                 dns_name=dns.get(v["ansible_host"], ""))
        primary(h, mid)
        intf(h, "Loopback0", "virtual", "ROUTER_ID")
        ip(h, "Loopback0", f"{v['loopback_ip']}/32", desc=f"{h} router ID / LDP / BGP", ip_role="loopback")
    plen = mpls_all["core_prefixlen"]
    for cl in mpls_all["core_links"]:
        a, b = cl["a"], cl["b"]
        intf(a["node"], a["intf"], desc=f"CORE: {b['node']} {b['intf']}", mtu=mpls_all["core_mtu"])
        intf(b["node"], b["intf"], desc=f"CORE: {a['node']} {a['intf']}", mtu=mpls_all["core_mtu"])
        ip(a["node"], a["intf"], f"{a['ip']}/{plen}", desc=f"{a['node']} -> {b['node']}")
        ip(b["node"], b["intf"], f"{b['ip']}/{plen}", desc=f"{b['node']} -> {a['node']}")
        prefix(ipaddress.ip_interface(f"{a['ip']}/{plen}").network,
               f"{a['node']} {a['intf']} <-> {b['node']} {b['intf']}", "MPLS-BACKBONE", r="Point-to-point")
        links.append((a["node"], a["intf"], b["node"], b["intf"], "core"))

    # WAN / DCI handoffs: PE side from mpls ce_handoffs, border leaf side from wan_uplinks
    bl_site = {h: "DC-ARISTA" for h in arista} | {h: "DC-CUMULUS" for h in cumulus}
    bl_vrf = {h: vrf["PROD"] for h in arista} | {h: vrf[l3c["vrf"]] for h in cumulus}
    dci_vlan = mpls_all["dci_vlan"]
    for h, v in sorted(mpls.items()):
        for c in v.get("ce_handoffs", []):
            intf(h, c["intf"], desc=f"CE: {c['peer']} {c['peer_port']} (vrf TENANT)", mtu=mpls_all["edge_mtu"],
                 v=vrf["TENANT"])
            intf(h, f"{c['intf']}.{dci_vlan}", "virtual", f"DCI: {c['peer']} (vrf DCI, dot1q {dci_vlan})",
                 v=vrf["DCI"], parent=c["intf"])
            ip(h, c["intf"], f"{c['tenant']['ip']}/30", vrf["TENANT"], desc=f"{h} -> {c['peer']} tenant")
            ip(h, f"{c['intf']}.{dci_vlan}", f"{c['dci']['ip']}/30", vrf["DCI"], desc=f"{h} -> {c['peer']} DCI")
            tn = ipaddress.ip_interface(f"{c['tenant']['ip']}/30").network
            dn = ipaddress.ip_interface(f"{c['dci']['ip']}/30").network
            label = f"{h} {c['intf']} <-> {c['peer']} {c['peer_port']}"
            prefix(tn, label + " (tenant)", "MPLS-BACKBONE", vrf["TENANT"], "WAN handoff")
            prefix(tn, label + " (tenant)", bl_site[c["peer"]], bl_vrf[c["peer"]], "WAN handoff")
            prefix(dn, label + " (DCI)", "MPLS-BACKBONE", vrf["DCI"], "DCI")
            prefix(dn, label + " (DCI)", bl_site[c["peer"]], None, "DCI")
            links.append((h, c["intf"], c["peer"], c["peer_port"], "wan"))
    for hosts, allv in ((arista, arista_all), (cumulus, cumulus_all)):
        for h, v in sorted(hosts.items()):
            wan_mtu = v.get("wan_mtu")
            for w in v.get("wan_uplinks", []):
                intf(h, w["interface"], desc=w["description"], mtu=wan_mtu, v=bl_vrf[h])
                intf(h, f"{w['interface']}.{v['dci_vlan']}", "virtual",
                     f"DCI underlay to {w['pe']} (dot1q {v['dci_vlan']})", parent=w["interface"])
                ip(h, w["interface"], w["local_ip"], bl_vrf[h], desc=f"{h} -> {w['pe']} tenant")
                ip(h, f"{w['interface']}.{v['dci_vlan']}", w["dci_local_ip"], desc=f"{h} -> {w['pe']} DCI")

    # Endpoints (host_ports)
    for a, aif, b, bif, kind in links:
        if kind == "host" and b not in dev:
            s = bl_site.get(a)
            device(b, "Endpoint", "Virtual PC", None, s, comments=f"Test host on {a} {aif} (from host_ports)")
            intf(b, "eth0")

    # Cables
    for a, aif, b, bif, kind in links:
        ia, ib = iface[(a, aif)], iface[(b, bif)]
        obj = nb.get("dcim/interfaces", ia)
        if obj.get("cable"):
            peers = {p["id"] for p in obj.get("link_peers") or []}
            if ib in peers:
                nb.stats["cables unchanged"] += 1
            else:
                print(f"  ! {a} {aif} already cabled elsewhere - not touching it ({b} {bif} expected)")
                nb.stats["cables conflict"] += 1
            continue
        nb.req("POST", "dcim/cables", {
            "a_terminations": [{"object_type": "dcim.interface", "object_id": ia}],
            "b_terminations": [{"object_type": "dcim.interface", "object_id": ib}],
            "status": "connected", "description": kind, "tags": [{"slug": TAG}]})
        nb.stats["cables created"] += 1

    # -- Kubernetes (virtualization) --------------------------------------------------------------
    ctype = nb.upsert("virtualization/cluster-types", {"slug": "kubernetes-kubeadm"}, {
        "name": "Kubernetes (kubeadm)", "slug": "kubernetes-kubeadm"})["id"]
    cluster = nb.upsert("virtualization/clusters", {"name": k8s_vars["k8s_cluster_name"]}, {
        "name": k8s_vars["k8s_cluster_name"], "type": ctype, "status": "active",
        "scope_type": "dcim.site", "scope_id": site["LAB-MGMT"],
        "description": f"kubeadm {k8s_vars['k8s_version']}, libvirt VMs on the lab host; API VIP {k8s_vars['k8s_api_vip']}",
    })["id"]
    disk_gb = {"k8s_masters": 50, "k8s_workers": 200}   # kubernetes/README.md "Building the VMs"
    for h, info in sorted(k8s_inv.items()):
        g = "k8s_masters" if "k8s_masters" in info["groups"] else "k8s_workers"
        xmlp = REPO / "kubernetes" / "libvirt" / f"{h}.xml"
        vcpus = mem_mb = None
        nic = "enp1s0"
        if xmlp.exists():
            x = ET.parse(xmlp).getroot()
            vcpus = int(x.findtext("vcpu"))
            mem_mb = int(x.findtext("memory")) // 1024
            if x.find("./devices/interface/model[@type='e1000e']") is not None:
                nic = "enp8s0"
        vm = nb.upsert("virtualization/virtual-machines", {"name": h, "cluster_id": cluster}, {
            "name": h, "cluster": cluster, "status": "active", "platform": platform["Ubuntu 24.04"],
            "role": role["K8s control plane" if g == "k8s_masters" else "K8s worker"],
            "vcpus": vcpus, "memory": mem_mb, "disk": disk_gb[g] * 1000,
            "comments": f"libvirt domain {h} (kubernetes/libvirt/{h}.xml)"})["id"]
        vif = nb.upsert("virtualization/interfaces", {"virtual_machine_id": vm, "name": nic}, {
            "virtual_machine": vm, "name": nic, "enabled": True})["id"]
        addr = f"{info['vars']['ansible_host']}/24"
        ipid = nb.upsert("ipam/ip-addresses", {"address": addr, "vrf_id": "null", "vminterface_id": vif}, {
            "address": addr, "status": "active", "assigned_object_type": "virtualization.vminterface",
            "assigned_object_id": vif, "dns_name": f"{h}.{domain}", "description": f"{h} node IP"})["id"]
        nb.upsert("virtualization/virtual-machines", {"name": h, "cluster_id": cluster}, {"primary_ip4": ipid},
                  tag=False)

    # Service VIPs (unassigned): API VIP + every *_lb_ip
    vips = {k8s_vars["k8s_api_vip"]: ("kube-api", "Kubernetes API VIP (kube-vip)")}
    for k, val in k8s_vars.items():
        if k.endswith("_lb_ip"):
            svc = k[:-len("_lb_ip")]
            vips[val] = (svc, f"{svc} LoadBalancer IP (MetalLB, kube-lab)")
    for addr, (svc, d) in sorted(vips.items(), key=lambda i: ipaddress.ip_address(i[0])):
        a = f"{addr}/24"
        nb.upsert("ipam/ip-addresses", {"address": a, "vrf_id": "null", "assigned_to_interface": "false"}, {
            "address": a, "status": "active", "role": "vip", "dns_name": f"{svc}.{domain}", "description": d})
    gw = k8s_vars.get("mgmt_gateway", "192.168.122.1")
    nb.upsert("ipam/ip-addresses", {"address": f"{gw}/24", "vrf_id": "null", "assigned_to_interface": "false"}, {
        "address": f"{gw}/24", "status": "active", "dns_name": dns.get(gw, ""),
        "description": "libvirt host (virbr0) - management gateway, NAT to the internet"})

    print("\nSummary")
    for k in sorted(nb.stats):
        print(f"  {k:36} {nb.stats[k]}")


if __name__ == "__main__":
    main()
