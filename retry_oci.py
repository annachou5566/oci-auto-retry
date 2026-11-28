"""OCI Hunter: conservative ARM-only provisioning. No deletion or resizing."""
import os
import sys
import tempfile
import subprocess
import uuid
import time
import traceback
from datetime import datetime, timezone, timedelta
import urllib.request
import urllib.parse
import oci

SHAPE = "VM.Standard.A1.Flex"
BOOT_GB = 50
TAG = "oci-hunter"
VERSION = "arm-v2"
NOTIFIED = "oci-hunter-notified"
MAX_WINDOW = timedelta(days=7)
ATTEMPT_SECONDS = 7200


def hunt_deadline(value, now=None):
    now = now or datetime.now(timezone.utc)
    if not value or not value.endswith("Z"):
        raise ValueError("Hunt requires an explicit UTC deadline ending in Z.")
    end = datetime.fromisoformat(value[:-1] + "+00:00")
    if end > now + MAX_WINDOW:
        raise ValueError("Deployment window must be at most seven days.")
    return end



def all_rows(method, *args, **kwargs):
    print('OCI_READ:', method.__name__, flush=True)
    return oci.pagination.list_call_get_all_results(method, *args, **kwargs).data


def public_key(value):
    parts = value.strip().split()
    if len(value.strip().splitlines()) != 1 or len(parts) < 2 or parts[0] not in ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256"):
        raise ValueError("Supply one OpenSSH PUBLIC key, never a private key.")
    key = " ".join(parts[:2])
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "key.pub")
        with open(path, "w") as f:
            f.write(key + "\n")
        result = subprocess.run(["ssh-keygen", "-lf", path, "-E", "sha256"], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ValueError("Invalid SSH public key.")
    return key, result.stdout.split()[1]


def config(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.environ["OCI_PRIVATE_KEY"])
    return dict(user=os.environ["OCI_USER_OCID"], fingerprint=os.environ["OCI_FINGERPRINT"],
                tenancy=os.environ["OCI_TENANCY_OCID"], region=os.environ["OCI_REGION"], key_file=path)


def telegram(message):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram not configured.")
        return False
    try:
        req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage",
            data=urllib.parse.urlencode({"chat_id": chat, "text": message}).encode())
        with urllib.request.urlopen(req, timeout=10) as response:
            import json
            return bool(json.load(response).get("ok"))
    except Exception:
        print("Telegram delivery failed; will retry on a later run.")
        return False


def active(resource):
    return resource.lifecycle_state not in ("TERMINATED", "DELETED")


def inventory(identity, compute, storage, tenancy, ads):
    compartments = [tenancy] + [c.id for c in all_rows(identity.list_compartments,
        tenancy, compartment_id_in_subtree=True, access_level="ANY")
        if c.lifecycle_state != "DELETED"]
    instances, volumes = {}, {}
    for compartment in set(compartments):
        for inst in all_rows(compute.list_instances, compartment):
            if active(inst):
                instances[inst.id] = inst
        for vol in all_rows(storage.list_volumes, compartment_id=compartment):
            if active(vol):
                volumes[vol.id] = vol
        for ad in ads:
            for vol in all_rows(storage.list_boot_volumes, availability_domain=ad, compartment_id=compartment):
                if active(vol):
                    volumes[vol.id] = vol
    size = sum(int(v.size_in_gbs) for v in volumes.values())
    return list(instances.values()), size


def chosen_ad(ads, preferred, run_number):
    if not ads:
        raise ValueError("No compatible availability domain for the configured subnet.")
    ordered = sorted(ads, key=lambda a: (a != preferred, a))
    return ordered[(max(1, int(run_number)) - 1) % len(ordered)]


def launch_error(error):
    if error.status == 429:
        return "RATE_LIMIT"
    if error.status in (400, 409, 500, 503) and "out of" in (error.message or "").lower() and "capacity" in (error.message or "").lower():
        return "NO_CAPACITY"
    return "UNKNOWN_OR_CONFIG"


def notify_ready(compute, network, inst):
    tags = dict(inst.freeform_tags or {})
    if tags.get(TAG) != VERSION or tags.get(NOTIFIED) == "yes":
        return
    if inst.lifecycle_state != "RUNNING":
        print("Hunter instance is not RUNNING yet.")
        return
    attachments = all_rows(compute.list_vnic_attachments, inst.compartment_id, instance_id=inst.id)
    for attachment in attachments:
        if attachment.lifecycle_state != "ATTACHED" or not attachment.vnic_id:
            continue
        vnic = network.get_vnic(attachment.vnic_id).data
        if not vnic.is_primary or not vnic.public_ip:
            continue
        fp = tags.get("oci-hunter-ssh-fingerprint", "unknown")
        if telegram(f"Oracle OCI Hunter: RUNNING\n{inst.display_name}\n{SHAPE} 2 OCPU / 12 GB\nPublic IP: {vnic.public_ip}\nSSH: ssh -i ~/.ssh/oci_hunter_ed25519 ubuntu@{vnic.public_ip}\nKey fingerprint: {fp}\nVerify the SSH host key in OCI before connecting."):
            tags[NOTIFIED] = "yes"
            compute.update_instance(inst.id, oci.core.models.UpdateInstanceDetails(freeform_tags=tags))
            print("RUNNING notification sent.")
        return
    print("Public IP not ready; will check next run.")


def run(cfg, mode, key, fingerprint):
    tenancy = cfg["tenancy"]
    options = dict(retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 30))
    identity = oci.identity.IdentityClient(cfg, **options)
    compute = oci.core.ComputeClient(cfg, **options)
    network = oci.core.VirtualNetworkClient(cfg, **options)
    storage = oci.core.BlockstorageClient(cfg, **options)
    print('OCI_READ: list_region_subscriptions', flush=True)
    homes = [r.region_name for r in identity.list_region_subscriptions(tenancy_id=tenancy).data if r.is_home_region]
    if homes != [cfg["region"]]:
        raise ValueError("Configured region is not the verified home region.")
    print('OCI_READ: list_availability_domains', flush=True)
    ads = [a.name for a in identity.list_availability_domains(compartment_id=tenancy).data]
    instances, volume_gb = inventory(identity, compute, storage, tenancy, ads)
    arms = [i for i in instances if i.shape == SHAPE]
    micros = sum(i.shape == "VM.Standard.E2.1.Micro" for i in instances)
    print(f"Inventory: A1={len(arms)}, Micro={micros}, home-region boot+block={volume_gb} GB; AD count={len(ads)}.")
    if arms:
        print("TARGET_EXISTS: no additional ARM launch. Existing machines untouched.")
        if mode == "hunt":
            for inst in arms:
                notify_ready(compute, network, inst)
        else:
            print("AUDIT_ONLY: no OCI mutation.")
        return
    if volume_gb + BOOT_GB > 200:
        raise ValueError("Storage guard: a 50 GB boot volume would exceed the 200 GB allowance.")
    subnet_id = os.environ["OCI_SUBNET_ID"]
    print("OCI_READ: get_subnet", flush=True)
    subnet = network.get_subnet(subnet_id).data
    if subnet.lifecycle_state != "AVAILABLE" or subnet.prohibit_public_ip_on_vnic:
        raise ValueError("Configured subnet does not permit a public IP.")
    compatible = [a for a in ads if not subnet.availability_domain or a == subnet.availability_domain]
    slot = int(time.time()) // ATTEMPT_SECONDS
    ad = chosen_ad(compatible, os.getenv("OCI_AVAILABILITY_DOMAIN", ""), slot + 1)
    images = all_rows(compute.list_images, tenancy, operating_system="Canonical Ubuntu", shape=SHAPE,
                      sort_by="TIMECREATED", sort_order="DESC", lifecycle_state="AVAILABLE")
    images = [i for i in images if i.compartment_id is None]
    candidates = [i for i in images if (i.display_name or "").startswith("Canonical-Ubuntu-24.04")
                  and "Minimal" in (i.display_name or "") and "aarch64" in (i.display_name or "").lower()]
    if not candidates:
        candidates = [i for i in images if (i.display_name or "").startswith("Canonical-Ubuntu-24.04")
                      and "aarch64" in (i.display_name or "").lower()]
    if not candidates:
        raise ValueError("No compatible official Ubuntu 24.04 ARM image found; no fallback to an unverified image.")
    shapes = all_rows(compute.list_shapes, tenancy, availability_domain=ad, image_id=candidates[0].id)
    if not any(x.shape == SHAPE for x in shapes):
        raise ValueError("A1 shape not compatible with the selected image and availability domain.")
    if not key or not fingerprint:
        raise ValueError("SSH public key required for launch preflight.")
    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad, compartment_id=tenancy, shape=SHAPE,
        display_name="main-server-auto",
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=candidates[0].id,
            boot_volume_size_in_gbs=BOOT_GB, boot_volume_vpus_per_gb=10),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": key},
        freeform_tags={TAG: VERSION, "oci-hunter-ssh-fingerprint": fingerprint})
    print("PREFLIGHT_OK: public subnet, platform Ubuntu ARM image, A1 shape, SSH and launch model; projected storage:", volume_gb + BOOT_GB, "GB.")
    if mode == "audit":
        print("AUDIT_ONLY: no OCI mutation.")
        return
    if datetime.now(timezone.utc) >= hunt_deadline(os.getenv("OCI_HUNTER_DEADLINE", "")):
        print("DEPLOYMENT_WINDOW_CLOSED: no launch.")
        return
    # The same two-hour window uses the same idempotency token. No hidden launch retries.
    token = str(uuid.uuid5(uuid.NAMESPACE_URL, "oci-hunter:" + tenancy + ":" + str(slot) + ":" + ad))
    print("Attempt: one A1 launch, 2 OCPU / 12 GB, boot 50 GB, automatic fault domain.")
    try:
        inst = compute.launch_instance(details, opc_retry_token=token,
            retry_strategy=oci.retry.NoneRetryStrategy()).data
    except oci.exceptions.ServiceError as error:
        status = launch_error(error)
        print(f"{status}: HTTP {error.status}, OCI code {error.code}.")
        if status in ("RATE_LIMIT", "NO_CAPACITY"):
            print("NO_IMMEDIATE_RETRY: next scheduled attempt at least two hours apart.")
            return
        raise
    print("LAUNCH_ACCEPTED: not yet proof of RUNNING.")
    # Short bounded wait; next scheduled run can recover a pending notification.
    for _ in range(6):
        inst = compute.get_instance(inst.id).data
        if inst.lifecycle_state == "RUNNING":
            notify_ready(compute, network, inst)
            return
        if inst.lifecycle_state in ("TERMINATING", "TERMINATED"):
            print("Instance did not become RUNNING.")
            return
        time.sleep(10)
    print("Provisioning still pending; later run will recheck without launching a duplicate.")


def main():
    mode = os.getenv("OCI_HUNTER_MODE", "audit")
    if mode not in ("audit", "hunt"):
        raise ValueError("Invalid mode.")
    if mode == "hunt":
        if os.getenv("GITHUB_REF") != "refs/heads/main" or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch":
            raise ValueError("Live deployment requires explicit dispatch on main.")
        if datetime.now(timezone.utc) >= hunt_deadline(os.getenv("OCI_HUNTER_DEADLINE", "")):
            print("DEPLOYMENT_WINDOW_CLOSED: no API request.")
            return
    value = os.getenv("OCI_HUNTER_SSH_PUBLIC_KEY", "")
    if mode == "hunt" and not value.strip():
        print("NOT_ARMED: add OCI_HUNTER_SSH_PUBLIC_KEY only after keeping its matching private key.")
        return
    key, fingerprint = public_key(value) if value.strip() else (None, None)
    if fingerprint:
        print("SSH public-key fingerprint:", fingerprint)
    with tempfile.TemporaryDirectory() as directory:
        run(config(os.path.join(directory, "oci-api.pem")), mode, key, fingerprint)


if __name__ == "__main__":
    try:
        main()
    except oci.exceptions.ServiceError as e:
        print(f"OCI_ERROR: HTTP {e.status}, OCI code {e.code}. No automatic destructive recovery.")
        sys.exit(1)
    except (ValueError, KeyError) as e:
        print("CONFIG_GUARD:", str(e))
        sys.exit(1)
    except Exception as e:
        print("UNEXPECTED_ERROR:", type(e).__name__)
        for frame in traceback.extract_tb(e.__traceback__):
            print(f"ERROR_FRAME: {os.path.basename(frame.filename)}:{frame.lineno} {frame.name}")
        sys.exit(1)
