# Kubernetes lab cluster (kubeadm, HA)

3 control-plane + 3 worker VMs on the libvirt `network` (virbr0, 192.168.122.0/24).

| VM | vCPU | RAM (fixed, max = current) |
|---|---|---|
| kubemaster-1..3 | 2 | 8 GiB |
| kubeworker-1, kubeworker-3 | 8 | 12 GiB |
| kubeworker-2 (GitLab) | 8 | 16 GiB |

Keep worker RAM fixed (no balloon headroom): the kubelet reads memory at boot, so a
max > current setting makes Kubernetes schedule against RAM the VM doesn't have.
To resize a worker: `kubectl drain`, `virsh shutdown`, `virsh setmem <vm> <N>G --config` then `virsh setmaxmem <vm> <N>G --config`,
`virsh start`, `kubectl uncordon`.

| Item | Value |
|---|---|
| Kubernetes | v1.37.2 (kubeadm, containerd 2.x from Docker's repo) |
| API VIP | 192.168.122.90:6443 (kube-vip, ARP, leader election) |
| CNI | Calico v3.33.0 via tigera-operator, VXLANCrossSubnet |
| Pod / Service CIDR | 10.244.0.0/16 / 10.96.0.0/12 |
| Metrics | metrics-server v0.9.1 (HA, 2 replicas), `kubectl top nodes/pods` |
| Storage | local-path-provisioner v0.0.37 (default StorageClass, node-local) |
| Monitoring | kube-prometheus-stack 93.2.2 (Prometheus, Alertmanager, Grafana 13) |
| LoadBalancer IPs | MetalLB v0.16.2, L2 mode, pool `lab-pool` 192.168.122.50-79 |
| Ingress | Traefik v3.8.1 (chart 43.2.0), default IngressClass `traefik`, 192.168.122.66 |
| TLS | cert-manager v1.21.3, private root CA, ClusterIssuer `lab-ca`, wildcard `*.apps.lab.internal` |
| Git | GitLab CE 19.6.3 (Omnibus), https://gitlab.apps.lab.internal, SSH on 192.168.122.66:22 |

## Prerequisites
- SSH key login as `vivekmuralee` on every node, with passwordless sudo.
- Ansible from the repo venv (`make venv`). The pinned `ansible==9.2.0` already bundles the
  two collections the playbook uses; with bare ansible-core, install
  [requirements.yml](requirements.yml).

## Building the VMs (manual, before the playbook)
The VMs are not created by Ansible. They are Ubuntu 24.04.5 clones on libvirt, and their
exported definitions are in [libvirt/](libvirt/):

| File | What |
|---|---|
| `libvirt/network.xml` | libvirt network `network` (virbr0, NAT, 192.168.122.0/24, DHCP .128-.240) |
| `libvirt/kubemaster-{1..3}.xml` | 2 vCPU, 8 GiB, 50 GB qcow2 in `/mnt/gns3storage/libvirt-images/` |
| `libvirt/kubeworker-{1..3}.xml` | 8 vCPU, 12 / 16 / 12 GiB, 200 GB qcow2 (grown online from 50 GB: `virsh blockresize`, then `growpart /dev/vda 3`, `pvresize /dev/vda3`, `lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv`) |
| `libvirt/netplan-50-cloud-init.yaml.example` | static IP per node (.91-.96) |
| `libvirt/cloud-init/*.example` | cloud-init seed (user + SSH key, static IP by MAC) for a worker built from the cloud image ([Adding a worker](#adding-a-worker-cloud-image-no-console-needed)) |

All six disks live in the libvirt dir pool `kube-nvme1` (`/mnt/gns3storage/libvirt-images/`,
a dedicated NVMe), not the `default` pool on the root disk. They were moved there one VM at
a time (masters last, one by one to keep etcd quorum): `virsh shutdown`, then
`virsh vol-create-from kube-nvme1 <vol.xml> --inputpool default <vm>.qcow2` (sparse copy),
point the domain's `<source file=...>` at the new path, `virsh define`, `virsh start`.

To rebuild from scratch:
```
virsh net-define libvirt/network.xml && virsh net-start network && virsh net-autostart network
# Create each disk (clone of the Ubuntu base image) at the path in the XML, then:
virsh define libvirt/kubemaster-1.xml && virsh start kubemaster-1     # repeat per node
# On each console: set the static IP from the netplan example, `sudo netplan apply`,
# and add your SSH key for vivekmuralee.
```
The exported XMLs carry each VM's UUID and MAC; drop those lines if you define them next
to the existing VMs. kubemaster-1 uses an e1000e NIC (`enp8s0`); the rest use virtio (`enp1s0`).
The playbook's first play then gives each clone a unique machine-id and SSH host keys.

### Adding a worker (cloud image, no console needed)
This procedure was used for kubeworker-4 and kubeworker-5 (added 2026-12-21, retired 2026-12-22
when the workers were right-sized from measured use: peak 6.5 GiB on kubeworker-2, under 3.5 GiB
on the others; their VMs and disks are then deleted from the host with
`virsh undefine --remove-all-storage`). Unlike .91-.96, a worker built this way has a
plain ext4 root on `/dev/vda1` (no LVM; the `disk` play skips it). Size its RAM from measured use:
every k8s VM plus the GNS3 lab together allocate more RAM than the host has, so memory is the
resource to watch.
```
# 1. image (verify against SHA256SUMS) -> 200G qcow2
curl -LO https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img
qemu-img convert -O qcow2 noble-server-cloudimg-amd64.img kubeworker-N.qcow2 && qemu-img resize kubeworker-N.qcow2 200G
# 2. seed ISO from libvirt/cloud-init/*.example (fill NODE_NAME, NODE_IP, NODE_MAC, your SSH key)
xorriso -as mkisofs -o seed.iso -V cidata -J -r user-data meta-data network-config
# 3. into the kube-nvme1 pool (works without root: libvirt writes the files)
virsh vol-create-as kube-nvme1 kubeworker-N.qcow2 1M --format raw && virsh vol-upload --pool kube-nvme1 kubeworker-N.qcow2 kubeworker-N.qcow2
virsh vol-create-as kube-nvme1 kubeworker-N-seed.iso 1M --format raw && virsh vol-upload --pool kube-nvme1 kubeworker-N-seed.iso seed.iso
# 4. VM (or: virsh dumpxml kubeworker-1 > kubeworker-N.xml, edit name/UUID/MAC/disk paths, virsh define)
virt-install --name kubeworker-N --memory 16384 --vcpus 8 --cpu host-passthrough --machine q35 --osinfo ubuntu24.04 \
  --disk vol=kube-nvme1/kubeworker-N.qcow2,format=qcow2,bus=virtio,cache=none,discard=unmap \
  --disk vol=kube-nvme1/kubeworker-N-seed.iso,device=cdrom,bus=sata,readonly=on \
  --network network=network,model=virtio,mac=NODE_MAC --graphics vnc,listen=127.0.0.1 --import --noautoconsole
virsh autostart --disable kubeworker-N          # scripts/cluster-power.sh starts the VMs in order
# 5. inventory/hosts.yml + WORKERS in scripts/cluster-power.sh, then:
make run VENDOR=kubernetes ARGS="--tags identity"                                   # all nodes (asserts unique IDs)
make run VENDOR=kubernetes ARGS="--tags prep --limit kubeworker-N"
make run VENDOR=kubernetes ARGS="--tags init,join,kubelet,disk --limit kubemaster-1,kubeworker-N"
```
cloud-init disables itself after the first boot (`/etc/cloud/cloud-init.disabled`), so the
netplan file it wrote stays as the node's static config.

## Run
```
make run VENDOR=kubernetes                      # everything
make run VENDOR=kubernetes ARGS="--tags prep"   # identity|prep|kubevip|init|join|cni|metallb|kubelet|metrics|disk|cpmetrics|storage|monitoring|snmp|bgp|gnmi|internet|tacacs|netsvc|ztp|ingress|certs|gitlab|netbox
```
Sub-steps of `monitoring` that can be run alone: `kubedash` (cluster health dashboard only,
no Helm upgrade) and `mimir-cleanup` (remove a leftover Mimir install).
The first play regenerates `/etc/machine-id` and SSH host keys once (the VMs are clones)
and reboots each node; a marker in `/etc/k8s-node-identity-regenerated` prevents repeats.

Kubeconfig is fetched to `kubernetes/artifacts/kubeconfig` (git-ignored):
```
export KUBECONFIG=$PWD/kubernetes/artifacts/kubeconfig
kubectl get nodes -o wide
```
Every step is idempotent: already-initialized/joined nodes are skipped.

## Powering the cluster off and on (host reboots)
The VMs do not autostart, and kubelet graceful node shutdown is off (`shutdownGracePeriod: 0s`).
Before rebooting or patching the workstation, use
[scripts/cluster-power.sh](scripts/cluster-power.sh). You can also ask the Claude Code
subagent `cluster-power` ([.claude/agents/cluster-power.md](../.claude/agents/cluster-power.md)),
which runs the script, checks the result and reports back.
```
kubernetes/scripts/cluster-power.sh shutdown   # stop all apps tier by tier, cordon, stop workers, then masters
kubernetes/scripts/cluster-power.sh startup    # ubuntu-server sub-task, masters, API, workers, uncordon, apps, validate
kubernetes/scripts/cluster-power.sh validate   # PASS/FAIL per service; --wait N retries for N seconds
kubernetes/scripts/cluster-power.sh remediate  # apply safe fixes for what is failing, then validate
kubernetes/scripts/cluster-power.sh status
# startup also brings up ubuntu-server (Rancher) as a sub-task; --without-ubuntu-server skips it
```
- `validate` checks VMs, API, nodes, every Deployment/StatefulSet/DaemonSet, pods, certificates,
  then each service at its LoadBalancer IP: DNS (local and forwarded), NTP, TACACS+, GitLab HTTPS
  and SSH, Grafana, Prometheus, Alertmanager and the cluster's Prometheus scrape targets. It ends
  with `RESULT: READY` (exit 0) or `NOT READY` (exit 1). Start the GNS3 lab only after `READY`:
  the switches depend on the cluster's DNS, NTP and TACACS+.
- If validation fails, `startup` runs up to 3 rounds of `remediate`. The fixes are logged as
  `FIX:`: start kube VMs that are off, restart containerd/kubelet on NotReady nodes, uncordon,
  restore saved app replicas, delete crash-looping or long-unready controller-owned pods,
  rollout-restart the Deployment behind a failing service, and restart the MetalLB speaker once.
  It never deletes PVCs, edits config, runs playbooks or force-stops a VM. The `cluster-power`
  agent goes further within a fixed allowed list (see the agent file) and reports every fix.
- Incident log: every run, failing check and fix (by the script or the agent) is stored in SQLite
  at `~/.local/state/cluster-power/cluster-power.db` (override with `CLUSTER_POWER_DB`) through
  [scripts/cluster_power_db.py](scripts/cluster_power_db.py). The tables are `runs`, `failures`,
  `fixes` (action, reason, exact command, outcome, output) and `findings` (root cause,
  recommendation, open/resolved). The agent reads past fixes before it fixes a recurring failure.
  ```
  kubernetes/scripts/cluster-power.sh history --last 10
  python3 kubernetes/scripts/cluster_power_db.py open
  python3 kubernetes/scripts/cluster_power_db.py query "SELECT check_name, count(*) FROM failures GROUP BY 1"
  ```
- Startup report: every `startup` writes a Markdown summary to
  `~/.local/state/cluster-power/reports/startup-<date>-run<N>.md` (`latest.md` is the newest).
  It covers the timeline (API up, nodes Ready, READY), checks that were slow but recovered,
  failures, fixes, findings, the Kubernetes Warning events of the power-up (kept in the DB
  because Kubernetes drops them after about an hour), and a comparison of the last 10 startups
  with recurring issues. Print one with `kubernetes/scripts/cluster-power.sh report [--run N]`.
- The fabric scrape jobs (switch SNMP, NVUE BGP, gNMI) are shown as INFO, not failures. They stay
  down until the GNS3 lab is running. Run `validate` again afterwards to see them come up.
- Graceful application shutdown: kubelet graceful node shutdown is off (`shutdownGracePeriod: 0s`),
  so a VM power-off would kill pods mid-write. Before power-off, `shutdown` therefore scales every
  application to 0 in dependency order and waits up to `APP_STOP_TIMEOUT` (300 s) per tier for
  the pods to exit on SIGTERM:
  1. apps: GitLab, NetBox and its worker, Grafana, ZTP, exporters, kube-state-metrics, and any new app
  2. Prometheus and Alertmanager, scaled through their operator resources (`spec.replicas`) so
     the operator does not undo it, and so Prometheus flushes its TSDB head
  3. operators (`kps-operator`)
  4. data stores: StatefulSets and `*postgres*` / `*valkey*` / `*redis*` / ... (NetBox PostgreSQL
     checkpoints and stops cleanly once its clients are gone)
  5. fabric services: `netsvc` (DNS, NTP), `aaa` (TACACS+), `traefik`

  Each object's replica count is saved in the annotation `lab.internal/replicas-before-shutdown`.
  `startup` brings the applications back **one at a time**, from tier 5 down to 1. Inside the
  fabric tier the order is DNS, NTP, TACACS+, Traefik (`FABRIC_ORDER`), and databases come before
  caches. Each workload must have all its replicas ready (for Prometheus/Alertmanager, the
  StatefulSet their operator recreates) before the next one is started. After
  `APP_START_TIMEOUT` (600 s) it is logged as a WARNING and the next one starts anyway, so the
  validation reports it. Each one's time to ready is recorded as an `app_restored` milestone in
  the startup report. `remediate` restores anything still saved. The system
  namespaces (`kube-system`, Calico, MetalLB, cert-manager, `local-path-storage`, `cattle-*`)
  are never scaled. Objects already at 0 with no saved count stay at 0. `status` lists what is
  currently stopped. New Deployments/StatefulSets are picked up automatically; tune the tiers
  with `SYSTEM_NS_RE`, `DATA_RE` and `FABRIC_NS_RE` in the script.
- `ubuntu-server` (Kubespray + Rancher + Prometheus :9090) is a **sub-task of every startup**:
  started first, checked in its own section (`SUBTASK ubuntu-server: READY|NOT READY`), and
  reported separately in the startup report and history. It does not decide READY: the GNS3
  fabric does not depend on Rancher. Once the cluster is READY, startup waits up to
  `US_EXTRA_WAIT` (300 s) more for it. Skip it with `--without-ubuntu-server`.
- Shutdown leaves `ubuntu-server` running. On a host reboot, `libvirt-guests` shuts it down
  (`ON_SHUTDOWN=shutdown`) and does not start it again (`ON_BOOT=ignore`); the startup sub-task
  does that. `--with-ubuntu-server` (or `INCLUDE_UBUNTU_SERVER=1`) makes shutdown stop it after
  the kube VMs and makes its checks required for READY.
- Other commands never power it; while it is up its checks show as WARN. The checks: VM, SSH,
  the Kubespray API, node, workloads, pods and certificates (through
  `~/kubespray-lab/inventory/artifacts/admin.conf`), Rancher `/ping` and `/healthz`, the UI, the
  TLS certificate (at least 14 days left), that Rancher sees `kube-lab` Ready and Connected, and
  the standalone Prometheus on :9090. Nothing inside `ubuntu-server` is ever changed.
- Shutdown refuses to run while any `ansible-playbook` is running (this repo or Kubespray).
- If a VM does not stop within 240 s, the script stops and tells you. It never uses `virsh destroy`.

## Exposing an application (MetalLB)
Give the Service `type: LoadBalancer`; MetalLB assigns the next free IP from the pool and
answers ARP for it from one node (fails over to another node if that one goes down).
```
kubectl create deployment myapp --image=nginx:alpine
kubectl expose deployment myapp --port 80 --type LoadBalancer
kubectl get svc myapp            # EXTERNAL-IP 192.168.122.5x
```
To pin a specific address, add the annotation
`metallb.io/loadBalancerIPs: 192.168.122.60` to the Service.

The pool lives on the libvirt NAT network, so these IPs are reachable from this workstation
(and the VMs) only. To reach them from elsewhere on your LAN you need a route to
192.168.122.0/24 via this host, or a port-forward / reverse proxy on the host.

## Ingress (Traefik)
`--tags ingress` installs Traefik (chart 43.2.0, v3.8.1) in namespace `traefik`: 2 replicas
on different workers (topology spread + PodDisruptionBudget), one MetalLB IP
**192.168.122.66** for ports 80 and 443, `externalTrafficPolicy: Local` so apps see the
real client IP. It is the cluster's **default IngressClass**, so an Ingress without
`ingressClassName` is served by it.

- **DNS:** the fabric DNS (`--tags netsvc`) has `traefik.lab.internal` and a wildcard
  `*.apps.lab.internal` (`ingress_wildcard`) pointing at .66. A new app needs no DNS change:
  ```
  kubectl create deployment myapp --image=nginx:alpine
  kubectl expose deployment myapp --port 80
  kubectl create ingress myapp --rule="myapp.apps.lab.internal/*=myapp:80"
  curl http://myapp.apps.lab.internal/      # use 192.168.122.64 as resolver, or --resolve
  ```
- **TLS:** port 443 serves a wildcard certificate from the lab CA (see "TLS" below), so
  every Ingress also works over HTTPS without any TLS settings of its own.
- **TCP:** entry point `ssh` (port 22 on .66, container port 2222) carries GitLab's Git over SSH
  via an `IngressRouteTCP`. Another TCP service needs its own entry point/port in
  `templates/traefik-values.yaml.j2`.
- **Gateway API:** off, because the cluster has no Gateway API CRDs. Install them and set
  `providers.kubernetesGateway.enabled: true` to use `Gateway`/`HTTPRoute` instead.
- **Dashboard:** http(s)://traefik.lab.internal/dashboard/ (read-only, no auth, lab network only).
- **Metrics:** ServiceMonitor `traefik` in namespace `traefik`; Prometheus scrapes both pods.
- **Checks:** the play waits for the LB IP, expects 404 on the bare IP (no route) and 200 on
  the dashboard route.

## TLS (cert-manager + private lab CA)
`--tags certs` installs cert-manager (chart v1.21.3, CRDs kept on uninstall) in namespace
`cert-manager` and a private CA. Let's Encrypt cannot issue for `lab.internal` (a private
name nothing on the internet can reach), so the lab signs its own certificates:

| Object | What |
|---|---|
| ClusterIssuer `selfsigned-bootstrap` | only signs the root CA |
| Certificate `cert-manager/lab-root-ca` | root CA "Lab Internal Root CA", ECDSA P-256, 10 years, key kept on renewal |
| ClusterIssuer **`lab-ca`** | signs app certificates with that root CA |
| Certificate `traefik/ingress-default` | `*.apps.lab.internal` + `traefik.lab.internal`, 90 days, renewed 30 days before expiry |
| TLSStore `traefik/default` | makes that wildcard Traefik's default certificate |

- **Trust the CA once:** the play saves the public root certificate to
  `kubernetes/artifacts/lab-root-ca.crt` (git-ignored). On Ubuntu:
  `sudo cp kubernetes/artifacts/lab-root-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates`.
  Firefox and Chrome keep their own store: import it under Settings > Certificates > Authorities.
  Then `curl https://<app>.apps.lab.internal/` verifies without `-k`.
- **Apps under `*.apps.lab.internal`:** nothing to do; HTTPS uses the wildcard automatically.
- **Own certificate** (another name, or a separate key per app): add the annotation and a TLS secret name,
  ```
  kubectl create ingress myapp --rule="myapp.lab.internal/*=myapp:80,tls=myapp-tls" \
    --annotation cert-manager.io/cluster-issuer=lab-ca
  ```
  and cert-manager issues `myapp-tls` (DNS for names outside `*.apps` goes in `dns_records`).
- **Pods that call these services** need the CA too (e.g. GitLab runners): mount
  `lab-root-ca.crt` or use the `ca.crt` key of any issued secret.
- **Metrics:** ServiceMonitor for controller, webhook and cainjector;
  `certmanager_certificate_expiration_timestamp_seconds` gives each certificate's expiry.
- **Checks:** the play waits for both certificates to be Ready and fetches
  `https://traefik.lab.internal/dashboard/` with curl verifying against the CA.
- The root CA key only exists as Secret `cert-manager/lab-root-ca`. Rebuilding the cluster creates
  a new CA, which has to be trusted again.

## GitLab CE (Omnibus)
`--tags gitlab` runs GitLab CE (`gitlab/gitlab-ce:19.6.3-ce.0`) as one pod in namespace `gitlab`
(needs `ingress` and `certs` first).

- **Web:** **https://gitlab.apps.lab.internal** (covered by the `*.apps` DNS wildcard and certificate);
  http is redirected to https. Traefik terminates TLS and forwards plain HTTP to GitLab's nginx.
- **Login:** user **`root`**, password in `kubernetes/artifacts/gitlab-root-password` (generated on
  the first run, git-ignored). It is only applied when the database is first created; change it in
  the UI afterwards and the file no longer matches.
- **Git over SSH:** port 22 on the Traefik IP, so clone URLs are
  `git@gitlab.apps.lab.internal:group/project.git`. Add your key under Preferences > SSH Keys.
- **Volumes (local-path):** `gitlab-config` 1Gi (`/etc/gitlab`, includes `gitlab-secrets.json`),
  `gitlab-logs` 5Gi, `gitlab-data` 50Gi (repositories, PostgreSQL, Redis, uploads). Local-path pins
  the pod to the worker that holds them. Back up config and data together: the data is unreadable
  without `gitlab-secrets.json`.
  ```
  kubectl -n gitlab exec deploy/gitlab -- gitlab-backup create
  ```
- **Sizing:** requests 1 CPU / 4Gi, limit 8Gi; 2 Puma workers, Sidekiq concurrency 10. The bundled
  Prometheus/exporters are off (the cluster has its own), as is the usage ping. Container registry
  and Pages are not enabled.
- **Upgrades:** change `gitlab_image` and re-run the tag; the Deployment uses `Recreate` so only one
  pod touches the volumes. Follow GitLab's upgrade path (no skipping required stops).
- **Runners** (not deployed): they must trust the lab CA, e.g. register with
  `--tls-ca-file` pointing at `lab-root-ca.crt`.
- **Checks:** the play waits for the rollout (first boot runs migrations, ~5-10 min), fetches the
  sign-in page over HTTPS verifying against the lab CA, and expects an SSH banner on .66:22.

## NetBox (IPAM / DCIM)
`--tags netbox` installs NetBox v4.7.7 from the netbox-community Helm chart (`netbox_chart_version`
8.5.0) in namespace `netbox` (needs `ingress` and `certs` first).

- **Web:** **https://netbox.apps.lab.internal** (covered by the `*.apps` DNS wildcard and
  certificate, no new DNS record or IP); http is redirected to https. Login is required
  (`loginRequired: true` - the chart default allows anonymous read access).
- **Login:** user **`admin`**, password in `kubernetes/artifacts/netbox-admin-password`.
- **API token (v2):** NetBox 4.5+ tokens are a 12-character key plus a 40-character secret, sent as
  `Bearer nbt_<key>.<token>`. Key in `artifacts/netbox-admin-api-key`, token in
  `artifacts/netbox-admin-api-token`; the play creates it (the image's `super_user.py` does not,
  because the chart passes no key):
  `curl --cacert artifacts/lab-root-ca.crt -H "Authorization: Bearer nbt_$(cat artifacts/netbox-admin-api-key).$(cat artifacts/netbox-admin-api-token)" https://netbox.apps.lab.internal/api/status/`.
  Like GitLab, the password is only set when the user is first created; change it in the UI
  afterwards and the file no longer matches.
- **Other generated secrets** (all git-ignored in `artifacts/`, keep them): `netbox-secret-key`
  (Django SECRET_KEY), `netbox-api-token-pepper` (hashes the v2 API tokens - losing it invalidates
  every token), `netbox-db-password`, `netbox-valkey-password`.
- **Backends:** PostgreSQL 17 (`postgres:17-alpine`, StatefulSet `netbox-postgres`) and Valkey 8
  (`valkey/valkey:8-alpine`, task queue + cache, no persistence) run from the official images in
  `templates/netbox-backend.yaml.j2`; the chart's Bitnami subcharts are disabled.
- **Volumes (local-path, all on `netbox_node` = kubeworker-3):** database 10Gi, media 2Gi, dumps
  5Gi. The database, NetBox web and worker pods are pinned there with a nodeSelector.
- **Backup:** CronJob `netbox-pg-dump` writes `pg_dump -Fc` to the `netbox-backup` volume at 02:30
  and keeps 7 days. Run one now / restore:
  ```
  kubectl -n netbox create job --from=cronjob/netbox-pg-dump pg-dump-manual
  kubectl -n netbox exec -i netbox-postgres-0 -- pg_restore -U netbox -d netbox --clean < netbox-YYYYMMDD-HHMM.dump
  ```
- **Checks:** the play waits for PostgreSQL and Valkey, then for the NetBox Deployments to be
  `Available` (up to 25 min; not `helm --wait`: the first start runs every database migration, ~10
  min here, past the Deployment's 600 s progress deadline, which the chart cannot change). It
  restarts the worker if its init container gave up, fetches `/login/` over HTTPS verifying against
  the lab CA, and calls `/api/status/` with the admin token.
- **Data:** `netbox/sync_inventory.py` (repo root) fills it from the inventories - see [netbox/README.md](../netbox/README.md).
- **Power off/on:** `scripts/cluster-power.sh shutdown` stops NetBox and its worker first, then
  Valkey and PostgreSQL, so PostgreSQL shuts down cleanly. Startup brings PostgreSQL back first.
  The nightly dump is still the safety net.

## Kubelet reservations and serving certs
Drop-in `/etc/kubernetes/kubelet.conf.d/50-reservations.conf` (enabled via
`KUBELET_EXTRA_ARGS=--config-dir=...` in `/etc/default/kubelet`), so `kubeadm upgrade` keeps it.

| Group | systemReserved | kubeReserved | evictionHard memory | Allocatable |
|---|---|---|---|---|
| masters | 250m / 512Mi | 250m / 512Mi | 300Mi | 1.5 CPU / ~6.5 GiB |
| workers | 500m / 1Gi | 500m / 1Gi | 500Mi (soft 1000Mi, 90s) | 7 CPU / ~28.9 GiB |

`serverTLSBootstrap: true` makes each kubelet request a CA-signed serving cert; the playbook
approves only `kubelet-serving` CSRs whose requester is `system:node:<inventory host>`.
metrics-server therefore verifies kubelet TLS normally (no `--kubelet-insecure-tls`).
Serving certs renew automatically about yearly; renewal CSRs need approval, so re-run
`make run VENDOR=kubernetes VENV=../../../.venv ARGS="--tags metrics"` (or
`kubectl certificate approve` after checking the requester) if `kubectl logs`/`top` start failing.

## Calico API mode
Calico v3.33 runs with native `projectcalico.org/v3` CRDs (`CALICO_API_GROUP=projectcalico.org/v3`).
Do **not** apply the legacy `crd.projectcalico.org/v1` CRDs (they're bundled in upstream
`operator-crds.yaml`; the playbook filters them out): if both groups exist, the operator
falls back to v1 mode on its next restart, deploys an unused `calico-apiserver`, and reports
`calico` Degraded with "waiting for enabled IP pools to be created". The `cni` stage asserts
they're absent. The `APIServer` CR stays: in v3 mode it only runs `calico-webhooks`
(validation for v3 resources).

## Monitoring (Prometheus + Grafana)
| UI | URL | Auth |
|---|---|---|
| Grafana | http://192.168.122.60 | `admin` / password in `kubernetes/artifacts/grafana-admin-password` (git-ignored; also secret `monitoring/grafana-admin`) |
| Prometheus | http://192.168.122.61:9090 | none |
| Alertmanager | http://192.168.122.62:9093 | none |

Prometheus keeps 30 days / 40 GB (local-path does not enforce the 20 Gi volume request). Grafana ships ~29 dashboards
(Kubernetes / Compute Resources, Node Exporter, etcd, API server, ...).
`make run VENDOR=kubernetes ARGS="--tags monitoring"` applies retention, data source and
dashboard changes (Helm upgrade of `kps`, then the cluster health dashboard ConfigMap).

**Cluster health dashboard:** "Kubernetes Cluster Health" (`dashboards/kube-cluster-health.json`)
shows nodes, workloads, pods, services with their ready endpoints, firing alerts and down
scrape targets on one page. Re-apply it alone with `--tags kubedash`.

**Mimir (removed):** Grafana Mimir is no longer part of the stack; Prometheus is the only
metrics store, with no `remote_write`. It was uninstalled from the lab cluster on 2026-12-11
(release `mimir`, namespace `mimir` and its PVCs, the "Mimir (infra)" data source and the
"Mimir / ..." dashboards). Its 10 PersistentVolumes had reclaim policy `Retain`, so deleting
the PVCs left them `Released` with ~33 GB of data still on the workers; on 2026-12-12 they were
switched to `Delete`, which made local-path-provisioner remove the PVs and their directories.
The monitoring play keeps an idempotent `mimir-cleanup` task (uninstall, delete namespace,
reclaim leftover `mimir` PVs, wait until none remain) so a cluster restored from an older
state is cleaned up too; it does nothing when Mimir is absent.
The old MinIO password file (`artifacts/mimir-minio-password`) was deleted on 2026-12-12.

**Scraping your own apps:** Prometheus watches ServiceMonitors/PodMonitors/PrometheusRules in
*every* namespace (no Helm label needed). Expose `/metrics` and add e.g.:
```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata: { name: myapp, namespace: myapp }
spec:
  selector: { matchLabels: { app: myapp } }
  endpoints: [{ port: http, path: /metrics, interval: 30s }]
```

**Control-plane metrics:** the `cpmetrics` stage binds kube-controller-manager/scheduler
(HTTPS, authn/authz) and etcd's metrics listener (metrics only, port 2381) to 0.0.0.0, and
kube-proxy metrics to 0.0.0.0:10249, both in the static pod manifests and in the
`kubeadm-config` ConfigMap so `kubeadm upgrade` keeps them.

**Storage caveat:** local-path volumes live on one node's disk (`/opt/local-path-provisioner`).
If that node is lost, the volume's data is lost and the pod can't reschedule elsewhere until
the PVC is deleted. Fine for lab metrics; use replicated storage (e.g. Longhorn) for
anything you can't lose.

## SNMP monitoring of the Cumulus fabric
`--tags snmp` installs prometheus-snmp-exporter (chart 9.21.1) in `monitoring`, with one
ServiceMonitor per switch (`snmp_targets`, 192.168.122.32-39, module `if_mib`, SNMPv2c).
Prometheus picks them up automatically.

- The switches must have SNMP enabled first: step "SNMP monitoring" in each
  `cumulus/samples/*_sample_config.txt` (or the `cumulus_underlay` role).
- `snmp_community` here must match `cumulus/group_vars/all/vars.yml`. v2c is clear text, so it
  is read-only and limited to 192.168.122.0/24; use SNMPv3 beyond a lab.
- Check: Prometheus -> Status -> Targets (`snmp-prometheus-snmp-exporter-*`), then query
  `ifHCInOctets{target="cl-lf-1"}`. More modules: add names to `snmp_modules`
  (the bundled `/etc/snmp_exporter/snmp.yml` is loaded alongside the custom auth).
- **Dashboard:** "Cumulus VXLAN Fabric" (uid `cumulus-fabric`) is deployed from
  `dashboards/cumulus-fabric.json` as a labelled ConfigMap that Grafana's sidecar picks up:
  http://192.168.122.60/d/cumulus-fabric. Tiles for reachability, port state, traffic and errors;
  BGP sessions (see below); per-switch traffic, SVI (VLAN 10/20/30) and VXLAN (vxlan48/vxlan99)
  traffic; CPU, memory, load and uptime; and a per-port UP/DOWN table. Edit the JSON and re-run
  `--tags snmp` (the dashboard ships with that tag). Its switch list is limited to `cl-*` targets,
  because the same exporter also polls the Cisco routers.
- **Cisco MPLS backbone** (`snmp_mpls_targets`, auth `mpls_v2` = `snmp_mpls_community`, which
  must match `mpls/group_vars/all/vars.yml`). IOS-XE 16.3 has no gNMI, so SNMP is the telemetry
  path. Modules `if_mib`, `system`, `cisco_device` (CPU, memory) and `mpls_routing`, written by
  hand in `templates/snmp-exporter-values.yaml.j2`: BGP4-MIB peers (the PE-PE vpnv4 sessions *and*
  the VRF sessions to the border leafs), CISCO-BGP4-MIB accepted prefixes, OSPF-MIB neighbors,
  MPLS-LDP-STD-MIB sessions. Series carry `vendor="cisco"` and `role="p"|"pe"`. Target names
  are lowercase (`p1` ... `pe4`): the chart names a ServiceMonitor after each one.
  Dashboard "Cisco MPLS Backbone" (uid `cisco-mpls`, `dashboards/cisco-mpls.json`):
  http://192.168.122.60/d/cisco-mpls - health tiles, a per-router table, BGP / OSPF / LDP
  session tables with peer names, interface traffic, errors and status, CPU and memory.
- The play restarts the exporter after the Helm upgrade: the chart puts no config checksum
  on the pod, so a new module or auth would otherwise sit unused in the ConfigMap.

## BGP session monitoring (NVUE REST API)
SNMP cannot report the fabric's BGP sessions: the underlay is BGP unnumbered, and FRR's BGP4-MIB
peer table only lists peers with an IPv4 address. `--tags bgp` installs prometheus-json-exporter
(chart 0.20.2) in `monitoring`, with one ServiceMonitor per switch (plus one for VRF `TENANT_A` on
the border leafs, where the PE peers will appear), reading
`https://<switch>:8765/nvue_v1/vrf/<vrf>/router/bgp/neighbor`.

- **Metrics:** `bgp_peer_info{target,peer,vrf,remote_as,state}` (constant 1; state is a label),
  `bgp_peer_uptime_msec`, `bgp_peer_connections_dropped`, `bgp_peer_prefixes_ipv4_unicast`,
  `bgp_peer_prefixes_l2vpn_evpn`. Sessions up = `count(bgp_peer_info{state="established"})`
  (24 in this fabric: 6+6 on the spines, 2 on each leaf and border leaf).
- **Switches first:** the REST API is off on Cumulus 5.4. Each sample's "NVUE REST API" step (or the
  `cumulus_underlay` role) creates the read-only `monitor` user (role `nvue-monitor`) and enables
  the API's nginx site on :8765. `nvue_api_password` here must match the hash in
  `cumulus/group_vars/all/vars.yml`. Basic auth over self-signed HTTPS (certificate not verified);
  lab-grade.
- The exporter pod is restarted on every run (the chart does not roll pods on config changes).
- Dashboard row "BGP sessions": established / not established / resets (1h) tiles, EVPN routes
  received per switch, a per-peer table (state, uptime, IPv4 and EVPN prefixes) and an UP/DOWN timeline.

### Cumulus NTP and DNS monitoring

The **NTP and DNS** row at the bottom of "Cumulus VXLAN Fabric" polls all 8 switches (`bgp_targets`)
through the same json-exporter, REST API and `monitor` user as the BGP row; nothing extra is needed on
the switches.

| Module | REST path under `/nvue_v1/service/` | Metrics (label `target`) |
|---|---|---|
| `cumulus_ntp` | `ntp/mgmt/server` | `cumulus_ntp_peer_info{peer_state,refid}`, `cumulus_ntp_peer_{stratum,offset_ms,delay_ms,jitter_ms,reach,last_reply_seconds}` |
| `cumulus_ntp_config` | `ntp/mgmt/server?rev=applied` | `cumulus_ntp_server_info{server}`, present when `ntp_lb_ip` is configured |
| `cumulus_dns_config` | `dns/mgmt/server?rev=applied` | `cumulus_dns_server_info{server}`, present when `dns_lb_ip` is configured |

- **Synchronised** means one peer has `peer_state="*"` (selected by ntpd). Stratum is the peer's; the
  switch is one lower. Reach `377` means the last 8 polls were answered.
- **Last reply** comes from the `when` column of ntpq. Once ntpq prints it in minutes or hours the
  value cannot be parsed, so the series stops.
- **DNS** is checked as for Arista: configuration per switch, lookups from the cluster
  (`fabric_dns_*` probes, `--tags internet`).
- The panel queries expect `192.168.122.65` / `.64`; change them if the services move.
- Deploy: `ansible-playbook site.yml --tags bgp,snmp` (`snmp` ships the dashboard JSON).

## gNMI telemetry of the Arista fabric and the Cumulus border leafs
`--tags gnmi` runs one `gnmic` pod (`ghcr.io/openconfig/gnmic:0.49.1`) in `monitoring`. It holds a
gNMI `Subscribe` stream (sample, 30s) to each of the 6 Arista switches (`gnmi_targets`,
192.168.122.24-29:6030, user `monitor`) and to the two Cumulus 5.16 border leafs
(`gnmi_cumulus_targets`, 192.168.122.38-39:9339, same user), and serves the result as
Prometheus metrics on `:9804` (ServiceMonitor `gnmic`, so Prometheus picks them up). Every
series carries `vendor="arista"` or `vendor="cumulus"`; the Arista dashboards list only
`vendor="arista"` switches.

- **Cumulus border leafs:** gNMI over TLS with the switch's self-signed certificate
  (`skip-verify`), enabled by `cumulus/` role `cumulus_underlay` on 5.10+ only (the 5.4 spines
  and leafs have no gNMI server). Cumulus VX serves interface admin-status / description /
  MTU / carrier transitions, CPU idle, memory and LLDP neighbors - not traffic counters,
  oper-status or BGP, which stay on SNMP and the NVUE REST API (cumulus-fabric dashboard).
  The 5.16 server cancels concurrent requests ("System is busy"), so the Cumulus targets use
  a single subscription (`cumulus`) with all their paths.

- **Subscriptions** (in `templates/gnmic.yaml.j2`): `/interfaces/interface/state/{oper-status,admin-status,description,counters}`,
  BGP `.../neighbors/neighbor/state` and `.../afi-safis/afi-safi/state/prefixes` (all VRFs), and
  `/system/cpus/cpu[index=ALL]/state/idle/instant`, `/system/memory/state`.
- **Metrics:** `gnmi_<path>` with `source` = switch name. Strings become labels
  (`oper_status="UP"`, `session_state="ESTABLISHED"`), so state is a label on a constant 1.
  Examples: `gnmi_interfaces_interface_state_counters_in_octets{source,interface_name}`,
  `gnmi_network_instances_..._neighbor_state_session_state{source,network_instance_name,neighbor_neighbor_address,session_state}`.
  Series expire 150s after a switch stops streaming.
- **Switches first:** `arista/` role `arista_base`, tag `telemetry` (see [arista/README.md](../arista/README.md)).
  The password in `group_vars/all.yml` (`gnmi_password`) must match the hash in
  `arista/group_vars/all/vars.yml`. It sits in Secret `gnmic-config`.
- **Dashboard:** "Arista VXLAN Fabric" (uid `arista-fabric`, from `dashboards/arista-fabric.json`),
  http://192.168.122.60/d/arista-fabric: reachability, cabled-port state, traffic and errors; BGP
  sessions (tiles, per-peer table with state/uptime/prefixes, UP/DOWN timeline, EVPN routes per
  switch); CPU, memory, youngest-session age. Port panels only list ports that have a
  description (spare EOS ports are admin-up and would otherwise read as faults). An **NTP and DNS**
  row sits at the bottom (see below; its data comes from eAPI and the blackbox exporter, not gNMI).
- The pod is restarted on every run (the config is a mounted Secret, read only at start).

### Arista VXLAN Statistics dashboard

"Arista VXLAN Statistics" (uid `arista-vxlan`, `dashboards/arista-vxlan.json`,
http://192.168.122.60/d/arista-vxlan): overview tiles, **L2 VNI** and **L3 VNI** status tables, remote
VTEPs, EVPN prefixes, an **IP table** of every IPv4 address with its interface state, and Vxlan1/SVI traffic.

- **IP table** comes from gNMI (`ipaddr` subscription in `templates/gnmic.yaml.j2`).
- **VNI / VTEP data** comes from the switches' eAPI, polled by json-exporter (module `eos_vxlan`, POST
  `/command-api` with `show vxlan vni` + `show vxlan vtep`), because EOS has no OpenConfig VXLAN model.
  Targets and the expected VNIs are `arista_eapi_targets`, `arista_l2_vnis`, `arista_l3_vnis` in
  `group_vars/all.yml`; keep the VNIs in step with `arista/group_vars/all/vars.yml`.
- **Switch prerequisite:** eAPI in the mgmt VRF, pushed by `arista/` tag `telemetry`. By hand:
  ```
  management api http-commands
     protocol https
     no shutdown
     !
     vrf mgmt
        no shutdown
  ```
- Deploy: `ansible-playbook site.yml --tags gnmi,bgp`. The JSON paths in the `eos_vxlan` module are validated
  against vEOS 4.35.1F. Remote VTEPs are read from `interfaces.Vxlan1.vteps` (the top-level `vteps` object is empty).

### Arista NTP and DNS monitoring

The **NTP and DNS** row of "Arista VXLAN Fabric" has two data sources:

| Source | Tag | Metrics | Panels |
|---|---|---|---|
| json-exporter, module `eos_netsvc`: eAPI `show ntp status`, `show ntp associations`, `show ip name-server` on all 6 switches (`gnmi_targets` addresses, user `monitor`) | `bgp` | `eos_ntp_status_info{source,status,server}`, `eos_ntp_status_stratum`, `eos_ntp_status_max_error_ms`, `eos_ntp_peer_{offset_ms,delay_ms,jitter_ms,stratum,last_received_seconds}{source,peer,condition}`, `eos_dns_server_info{source,server,vrf}` | NTP synchronised and DNS server configured tiles, per-switch table, offset and time-since-last-reply graphs |
| blackbox-exporter, modules `fabric_dns_local` (`gw.lab.internal`) and `fabric_dns_forward` (`kubernetes.io`), both against `dns_lb_ip` | `internet` | `probe_success`, `probe_duration_seconds` with `probe_type="fabric_dns"`, `query` = `local` / `forward` | DNS lookups passing, slowest lookup, lookup time graph |

- **DNS is checked from the cluster, not from the switches:** the read-only `monitor` user cannot run
  `ping` or `bash` over eAPI. Per switch, the dashboard shows only the configured name server.
- **Expected addresses are written into the panel queries:** NTP `192.168.122.65`, DNS
  `192.168.122.64` (vrf `mgmt`), and `fabric_dns_local` expects the gateway to resolve to
  `192.168.122.1` (pattern in `templates/blackbox-exporter-values.yaml.j2`). Change them with the services.
- **Last NTP reply:** switches settle at a 1024 s poll interval, so values around that are normal.
- **Forwarded lookups failing** while local ones pass points to the cluster's internet access.
- The Internet Endpoints queries filter on `region!=""` to keep the DNS probes out of that dashboard.
- No alert rules; these are panels only.
- Deploy (switches first, from `arista/`, then from `kubernetes/`):
  ```
  ansible-playbook site.yml --tags telemetry
  ansible-playbook site.yml --tags bgp,internet,gnmi
  ```
  `gnmi` ships the dashboard JSON. `bgp` and `internet` run `helm repo update`, so they need
  internet access from the first master.

### Internet endpoint monitoring

`--tags internet` installs prometheus-blackbox-exporter (release `internet`) and the dashboard
"Internet Endpoints" (uid `internet-endpoints`, http://192.168.122.60/d/internet-endpoints).
The exporter pings each entry of `internet_targets` in `group_vars/all.yml` (Global 1.1.1.1 and 8.8.8.8, plus EMEA, APAC and Australia resolvers;
each carries a `region` label) every `internet_scrape_interval` through a ServiceMonitor. The dashboard shows
reachability, RTT, 24h availability, jitter and loss per endpoint. Add destinations by extending the list
and re-running the tag. Needs the worker VMs to have internet access (NAT on libvirt `default`).

## Fabric DNS and NTP (CoreDNS + chrony)

`--tags netsvc` gives the switches and routers one central resolver and one central time source,
in namespace `netsvc`. Each is 2 replicas on different nodes behind its own MetalLB IP, with
`externalTrafficPolicy: Local` (the servers see the real device address, for the allow-lists and logs).

| Service | Address | What |
|---|---|---|
| DNS | **192.168.122.64** udp/tcp 53 | CoreDNS (`coredns_image`, the same image kube-dns runs). Authoritative for `lab.internal` and `122.168.192.in-addr.arpa` (A + PTR, real SOA so unknown names get NXDOMAIN); everything else is forwarded to `dns_forwarders` (1.1.1.1, 9.9.9.9) and cached. |
| NTP | **192.168.122.65** udp 123 | chrony 4.8 on `alpine:3.24.4` (package installed at pod start), synced to `ntp_upstream` (time.cloudflare.com, pool.ntp.org). |

- **Records:** `dns_records` in `group_vars/all.yml` (gateway + all 14 switches; add the PE routers'
  management IPs there). Cluster nodes, `kube-api`, `grafana`, `prometheus`, `alertmanager`,
  `tacacs`, `dns` and `ntp` are added automatically. Re-run the tag after editing. Add `ptr: false`
  for an extra name on an IP that already has its PTR (e.g. `rancher` on the `ubuntu-server` VM).
- **Pods:** the play also adds a `lab.internal` forward to .64 in the cluster's own CoreDNS
  (`kube-system/coredns`, between `# BEGIN/END lab.internal (ansible netsvc)` markers), so pods
  resolve lab names too, e.g. the Rancher agent reaching `rancher.lab.internal`.
- **Clients:** only `netsvc_clients` (192.168.122.0/24 and the pod CIDR) get answers from either
  service, so the resolver is not an open recursor.
- **NTP safety:** chronyd runs with `-x`, so it serves time but never adjusts the node clock (the nodes
  keep their own chronyd). It starts as root only to bind :123, then runs as `chrony` with
  `CAP_NET_BIND_SERVICE` alone. A pod is Ready only once it is synced to an upstream source, so
  MetalLB never announces an unsynced server. If the internet drops later, chronyd keeps serving
  its last reference with a growing error estimate. There is no `local stratum` fallback: it could
  win over a real upstream at pod start, and the pod would then serve its own clock at stratum 10.
- **Checks** (run by the playbook): A, PTR, NXDOMAIN and a forwarded name through .64; a lab name
  from a pod through the cluster DNS; both NTP pods
  synced upstream; an NTP query to .65 from the master (`chronyd -Q`, measures only). By hand:
  ```
  dig @192.168.122.64 arista-lf-1.lab.internal +short
  dig @192.168.122.64 -x 192.168.122.38 +short
  kubectl -n netsvc exec deploy/ntp -- chronyc -n tracking
  kubectl -n netsvc logs -l app=dns          # failed / refused queries only
  ```

### Pointing the devices at it (not applied by the playbooks)

- Arista: [arista/samples/arista_dns_ntp_sample_config.txt](../arista/samples/arista_dns_ntp_sample_config.txt)
  (`ntp_servers` in `arista/group_vars/all/vars.yml` already points at .65 for `--tags ntp`).
- Cumulus: [cumulus/samples/cl_dns_ntp_sample_config.txt](../cumulus/samples/cl_dns_ntp_sample_config.txt).
- Cisco IOS PEs (use the `vrf <name>` forms if their management interface is in a VRF):
  ```
  ip domain lookup
  ip domain name lab.internal
  ip name-server 192.168.122.64            ! or: ip name-server vrf Mgmt-intf 192.168.122.64
  ntp server 192.168.122.65 prefer         ! or: ntp server vrf Mgmt-intf 192.168.122.65 prefer
  ! verify: show ntp associations / show ntp status / ping arista-sp-1
  ```

## ZTP server for new Cumulus switches (nginx)

`--tags ztp` runs nginx in namespace `ztp` (2 replicas, MetalLB IP **192.168.122.67**, port 80). It serves one
day-0 script, `http://192.168.122.67/cumulus-ztp.sh`, to the management network only (`ztp_clients`; the
service keeps the switch source IP, so refused clients show in the access log).

The script picks the switch by the **MAC of eth0** (`ztp_switches` in `group_vars/all.yml`: now cl-bl-lf-1 and
cl-bl-lf-2) and sets hostname, static management IP, DNS 192.168.122.64, NTP 192.168.122.65, the SSH key for
`cumulus`, and the banners, then `nv config apply` + `nv config save`. It does **not** configure BGP/EVPN: apply
`cumulus/samples/<switch>_sample_config.txt` by hand afterwards. It carries no secrets, only a public key.

Run on each new switch console (log in as `cumulus`; the first login asks for a new password):

    sudo ztp -r http://192.168.122.67/cumulus-ztp.sh      # runs now, whatever the ZTP state
    sudo ztp -s                                           # status of the last run

- **TACACS+ (`ztp_tacacs`):** the last step of the script adds the TACACS+ client (server 192.168.122.63,
  vrf mgmt, source-ip = the switch mgmt IP, accounting, `cumulus` and `monitor` excluded, order `tacacs local`)
  and applies it with `nv config apply --confirm 15m`. **It rolls back by itself** unless you test a TACACS+
  login (`ssh netadmin@<switch>`) and then run on the switch:
  `nv config apply --confirm-yes ; nv config save`. The day-0 config is saved before this step, so a rollback
  removes only TACACS+. The step is skipped if :49 is unreachable. The shared key is the Secret `ztp/ztp-secrets`
  (from `artifacts/tacacs-key`), served at `/tacacs-key` to the management network only, over plain HTTP:
  set `ztp_tacacs: false` to leave it out and paste the key by hand.
- **Why not automatic?** libvirt's DHCP on `virbr0` answers every request first and cannot send option 239,
  so a second DHCP server in the cluster would lose the race. Automatic ZTP needs `dhcp-option=239,<url>`
  in the libvirt network (restart = outage) or a DHCP server that replaces libvirt's.
- **New or recreated GNS3 node:** read `ip -br link show eth0` on the switch, put the MAC in `ztp_switches`,
  re-run `make run VENDOR=kubernetes ARGS="--tags ztp"`.
- **Check:** `curl http://192.168.122.67/cumulus-ztp.sh`; fetches appear in `kubectl -n ztp logs deploy/ztp`.

## TACACS+ AAA server (tac_plus-ng)

`--tags tacacs` runs [tac_plus-ng](https://github.com/tacplus-ng/event-driven-servers) in namespace
`aaa`, reachable at **192.168.122.63:49** (MetalLB `tacacs_lb_ip`). There is no official image, so the
pod's init container builds it from a pinned upstream commit (`tacacs_source_commit`, tarball checked
against `tacacs_source_sha256`) on the official `debian:trixie-*-slim` image. That takes about a minute
on every pod start. The server then runs from that build as `nobody`, with a read-only root
filesystem and no capabilities.

- **Clients:** any address in `tacacs_clients` (default `192.168.122.0/24`) with the shared key. The
  Service uses `externalTrafficPolicy: Local`, so the server sees and logs the real switch IP.
- **Users** (`tacacs_users`): `netadmin` (priv-lvl 15) and `netops` (priv-lvl 1), plus mirrors of the
  Arista local service accounts `admin` (Ansible, 15) and `monitor` (gNMI/eAPI, 1). The mirrors reuse
  the switches' SHA-512 hashes, so with `group TACACS local` they keep working while the server is up.
  EOS only falls back to local when the server is unreachable, not when it rejects a user. Add users
  by extending the list and re-running the tag. If you change the admin or monitor password on the
  switches, update the `crypt` hash here too.
- **Secrets:** the shared key and each user's password are generated on the first run into
  `kubernetes/artifacts/` (git-ignored): `tacacs-key`, `tacacs-<user>-password`. The cluster only gets
  SHA-512 crypt hashes, in Secret `aaa/tacacs-config`. Delete an artifact file and re-run the tag to
  rotate it.
- **Logs:** every login, authorization and accounting record goes to the pod log:
  `kubectl -n aaa logs deploy/tacacs -c tac-plus-ng`. The build log is in container `build`.
- **Test from the workstation** (`pip install tacacs_plus`):
  ```
  tacacs_client -v -H 192.168.122.63 -k "$(cat kubernetes/artifacts/tacacs-key)" \
    -u netadmin authenticate -p "$(cat kubernetes/artifacts/tacacs-netadmin-password)"
  tacacs_client -v -H 192.168.122.63 -k "$(cat kubernetes/artifacts/tacacs-key)" \
    -u netadmin authorize -c service=shell cmd=        # expect priv-lvl=15
  ```

### Pointing the switches at it (not applied by the playbooks)

Keep `local` as the fallback method, so the switches' local accounts still work if the server is unreachable.
Ready-to-paste Arista samples with a safe apply/rollback procedure: `arista/samples/*_tacacs_sample_config.txt`.
Test from a second session before closing the one you configure from.

Arista EOS (mgmt VRF):
```
tacacs-server host 192.168.122.63 vrf mgmt key 0 <tacacs-key>
ip tacacs vrf mgmt source-interface Management1
aaa group server tacacs+ TACACS
   server 192.168.122.63 vrf mgmt
aaa authentication login default group TACACS local
aaa authorization exec default group TACACS local
aaa accounting commands all default start-stop group TACACS
```
`priv-lvl` 15 gives privilege 15. Check the role EOS assigns to the priv-lvl 1 user with `show aaa`
before you rely on it as read-only.

Cumulus Linux 5.x (NVUE; check the command names against your release):
```
nv set system aaa tacacs server 1 host 192.168.122.63
nv set system aaa tacacs server 1 secret <tacacs-key>
nv set system aaa tacacs vrf mgmt
nv set system aaa tacacs enable on
nv config apply
```
Cumulus maps priv-lvl 15 to the `tacacs15` account (sudo) and lower levels to `tacacs0`/`tacacs1`.


## Rancher (separate VM, manages this cluster)

Rancher runs outside this cluster, on its own single-node Kubernetes on the `ubuntu-server` VM
(192.168.122.100), and this cluster is imported into it as **`kube-lab`**. That build is not part of
this repo: it is driven from `~/kubespray-lab/` on the workstation (see the README there).

| Item | Value |
|---|---|
| Rancher | 2.15.3, https://rancher.lab.internal (self-signed cert), user `admin` |
| Its cluster | Kubespray v2.32.0, Kubernetes v1.36.4, single node, pods 10.42.0.0/16, services 10.43.0.0/16 (no overlap with this cluster) |
| Ingress | Traefik, hostPort 80/443 on the VM; cert-manager issues Rancher's certificate |
| This cluster in Rancher | imported as `kube-lab`; agents in `cattle-system` (cattle-cluster-agent ×2) and `cattle-fleet-system` (fleet-agent) |

**Name resolution.** Rancher routes on its hostname, so it must be opened as `rancher.lab.internal`,
not by IP.
- The fabric DNS serves the name (`rancher` in `dns_records`, `ptr: false`).
- Pods here resolve it through the `lab.internal` forward the netsvc play adds to the cluster's CoreDNS.
  The agents need this to reach Rancher.
- The workstation sends only `*.lab.internal` to the fabric DNS (one-time, needs sudo):
  ```bash
  sudo mkdir -p /etc/systemd/resolved.conf.d
  printf '[Resolve]\nDNS=192.168.122.64\nDomains=~lab.internal\n' | sudo tee /etc/systemd/resolved.conf.d/lab-internal.conf
  sudo systemctl restart systemd-resolved
  resolvectl query rancher.lab.internal      # -> 192.168.122.100
  ```

**Importing (or re-importing) this cluster.** In Rancher: **Cluster Management → Import Existing →
Generic**, name `kube-lab`, **Create**. Copy the `curl --insecure ... | kubectl apply -f -` command
from the **Registration** tab (the plain `kubectl apply` form fails because the certificate is
self-signed). Fetch the manifest on the workstation (the nodes don't resolve `lab.internal`) and
apply it here:
```bash
curl --insecure -sfL https://rancher.lab.internal/v3/import/<token>_<cluster-id>.yaml \
  | ssh vivekmuralee@192.168.122.91 'sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f -'
kubectl -n cattle-system get pods -w      # cattle-cluster-agent Running, then kube-lab turns Active
```
If the command shows a literal `{token}` and the download returns *cluster not found or invalid
token*, read the real token from the secret `crt-token-default-token` in the cluster's `c-m-…`
namespace on the Rancher cluster.

Right after the import, Rancher redeploys `cattle-cluster-agent` with 2 replicas and installs
`fleet-agent`; both settle within a couple of minutes. The agents only connect out to Rancher on
443, and Rancher never logs in to this cluster. To remove it, delete `kube-lab` in Cluster
Management, which also removes the agents (or `kubectl delete ns cattle-system cattle-fleet-system`).
