"""Retry creating the Always Free Ampere A1 VM in ap-mumbai-1 until capacity frees up.

Only Always Free resources: A1.Flex 2 OCPU/12 GB (fallback 1/6), 100 GB boot at 10 VPU,
free VCN + internet gateway + public subnet. Stops as soon as one A1 instance exists.
Run: uv run --with oci python oracle/grab_a1.py [--once]
"""
import json, os, pathlib, random, re, sys, time
import oci

HERE = pathlib.Path(__file__).parent
CI = "OCI_KEY" in os.environ  # GitHub Actions: config from secrets, public logs
LOG = HERE / "retry.log"
SSH_PUB = os.environ.get("SSH_PUB") or (pathlib.Path.home() / ".ssh" / "oracle.pub").read_text()
SHAPES = [(2, 12), (1, 6)]  # never above the Always Free 2 OCPU / 12 GB
SLEEP = (300, 600)          # polite: 5-10 min between rounds

if CI:
    cfg = {"user": os.environ["OCI_USER"], "tenancy": os.environ["OCI_TENANCY"],
           "fingerprint": os.environ["OCI_FINGERPRINT"], "key_content": os.environ["OCI_KEY"],
           "region": "ap-mumbai-1"}
else:
    cfg = oci.config.from_file()
T = cfg["tenancy"]
idn, comp, net = oci.identity.IdentityClient(cfg), oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg)


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    if CI:  # public logs: hide OCIDs and IPs
        print(re.sub(r"ocid1\.[\w.-]+|\d+\.\d+\.\d+\.\d+", "<hidden>", line), flush=True)
        return
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def ensure_network():
    vcns = [v for v in net.list_vcns(T).data if v.display_name == "free-vcn" and v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=T, display_name="free-vcn", cidr_blocks=["10.0.0.0/16"], dns_label="freevcn")).data
        oci.wait_until(net, net.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
        igw = net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=T, vcn_id=vcn.id, is_enabled=True, display_name="free-igw")).data
        oci.wait_until(net, net.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")
        net.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(
            route_rules=[oci.core.models.RouteRule(destination="0.0.0.0/0", network_entity_id=igw.id)]))
        log(f"created VCN {vcn.id}")
    subs = [s for s in net.list_subnets(T, vcn_id=vcn.id).data if s.display_name == "free-public"]
    if subs:
        return subs[0].id
    sub = net.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=T, vcn_id=vcn.id, cidr_block="10.0.0.0/24", display_name="free-public",
        dns_label="pub", prohibit_public_ip_on_vnic=False)).data  # default security list allows SSH 22
    oci.wait_until(net, net.get_subnet(sub.id), "lifecycle_state", "AVAILABLE")
    log(f"created subnet {sub.id}")
    return sub.id


def notify(msg):
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        import urllib.request
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://ntfy.sh/{topic}", data=msg.encode(), headers={"Title": "Oracle server", "Priority": "high"}),
                timeout=15)
        except Exception as e:  # a failed ping must not stop the run
            log(f"ntfy failed: {e}")


def existing_a1():
    return [i for i in comp.list_instances(T).data
            if i.shape == "VM.Standard.A1.Flex" and i.lifecycle_state not in ("TERMINATED", "TERMINATING")]


def try_launch(ad, fd, subnet, image, ocpus, mem):
    d = oci.core.models.LaunchInstanceDetails(
        compartment_id=T, availability_domain=ad, fault_domain=fd, display_name="free-arm",
        shape="VM.Standard.A1.Flex",
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image, boot_volume_size_in_gbs=100, boot_volume_vpus_per_gb=10),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
        metadata={"ssh_authorized_keys": SSH_PUB.strip()})
    return comp.launch_instance(d).data


def main(once=False):
    if sys.platform == "win32":  # keep the laptop awake while this runs
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    ad = idn.list_availability_domains(T).data[0].name
    fds = [f.name for f in idn.list_fault_domains(T, ad).data]
    image = comp.list_images(T, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                             shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data[0].id
    subnet = ensure_network()
    n = 0
    while True:
        n += 1
        a1 = existing_a1()
        if a1:
            inst = a1[0]
            if inst.shape_config.ocpus >= 2:
                log(f"A1 at {inst.shape_config.ocpus} OCPU/{inst.shape_config.memory_in_gbs} GB; done."); return
            try:  # grow the 1/6 server to the full free 2/12 (instance reboots)
                comp.update_instance(inst.id, oci.core.models.UpdateInstanceDetails(
                    shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12)))
                log(f"round {n}: resize to 2/12 accepted for {inst.id}")
                oci.wait_until(comp, comp.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=900)
                notify("Server resized to full 2 OCPU / 12 GB. Tell Claude to finish setup.")
            except oci.exceptions.ServiceError as e:
                log(f"round {n} resize 2/12: {e.status} {e.code} {e.message[:80]}")
            if once:
                return
            time.sleep(random.uniform(*SLEEP))
            continue
        got = False
        # CI: one random (shape, FD) per run; Oracle 429s on a 2nd launch within ~1 min
        for ocpus, mem in ([random.choice(SHAPES)] if once else SHAPES):
            if got:
                break
            for fd in ([random.choice(fds)] if once else fds):
                try:
                    inst = try_launch(ad, fd, subnet, image, ocpus, mem)
                    log(f"SUCCESS round {n}: {ocpus} OCPU/{mem} GB in {fd} -> {inst.id}")
                    inst = oci.wait_until(comp, comp.get_instance(inst.id), "lifecycle_state", "RUNNING",
                                          max_wait_seconds=900).data
                    vnic_id = comp.list_vnic_attachments(T, instance_id=inst.id).data[0].vnic_id
                    ip = net.get_vnic(vnic_id).data.public_ip
                    if not CI:
                        (HERE / "server.json").write_text(json.dumps(
                            {"id": inst.id, "ip": ip, "ocpus": ocpus, "mem_gb": mem, "fd": fd}, indent=2))
                    log(f"RUNNING, public IP {ip}. ssh -i ~/.ssh/oracle ubuntu@{ip}")
                    notify(f"Free Arm server created: {ocpus} OCPU / {mem} GB. Tell Claude to set it up.")
                    if ocpus >= 2:
                        return
                    got = True  # got 1/6: keep looping to resize it to 2/12
                    break
                except oci.exceptions.ServiceError as e:
                    if e.status == 429:
                        if once:
                            log("rate limited (429); ending this run"); return
                        log("rate limited (429); waiting 10 min"); time.sleep(600); continue
                    log(f"round {n} {ocpus}/{mem} {fd}: {e.status} {e.code} {e.message[:80]}")
                    time.sleep(random.uniform(30, 60))  # 5-15 s triggered 429s
        if once:
            return
        time.sleep(random.uniform(*SLEEP))


if __name__ == "__main__":
    try:
        main(once="--once" in sys.argv)
    except Exception as e:  # masked by log() in CI
        log(f"ERROR {type(e).__name__}: {str(e)[:200]}")
        sys.exit(1)
