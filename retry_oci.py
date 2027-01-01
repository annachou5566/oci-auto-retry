"""OCI Hunter: conservative ARM-only provisioning. No deletion or resizing."""
import base64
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
from hunter_cooldown import rate_limit_deadline, gh, STATE_BRANCH

SHAPE = "VM.Standard.A1.Flex"
HUNT_SIZES = ((4, 24), (2, 24), (2, 12))
BOOT_GB = 106
TARGET_COMPARTMENT = "free-vps"
TARGET_REGION = "ap-singapore-1"
APPROVED_SSH_FINGERPRINT = "SHA256:xqREus1VQqzMFntKj+2qKQgmyEmTI12CM6GOqulKZKU"
TAG = "oci-hunter"
VERSION = "arm-payg-v3"
NOTIFIED = "oci-hunter-notified"
REQUEST_NOTICE_MARKER = "capacity-request-notice-v1.txt"
MAX_WINDOW = timedelta(days=7)


def publish_outcome(value):
    """Write only a non-sensitive, fixed outcome to GitHub Actions."""
    print("HUNTER_OUTCOME:", value, flush=True)
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"outcome={value}\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### OCI Hunter result: `{value}`\n")
    return value


def launch_token(tenancy, ad, run_id):
    # Stable on reruns of the same logical attempt, fresh on a new run.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "oci-hunter:" + tenancy + ":" + run_id + ":" + ad))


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
    # The SDK pagination helper can retry internally. Propagate the first 429.
    kwargs = dict(kwargs, retry_strategy=oci.retry.NoneRetryStrategy())
    rows, seen = [], set()
    while True:
        response = method(*args, **kwargs)
        rows.extend(response.data)
        token = response.next_page
        if not token:
            return rows
        if token in seen:
            raise ValueError('Unexpected repeated OCI pagination token.')
        seen.add(token)
        kwargs['page'] = token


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


def target_compartment(identity, tenancy):
    rows = all_rows(identity.list_compartments, tenancy, compartment_id_in_subtree=False, access_level="ANY", lifecycle_state="ACTIVE")
    matches = [c.id for c in rows if c.name == TARGET_COMPARTMENT and c.compartment_id == tenancy and c.lifecycle_state == "ACTIVE"]
    if len(matches) != 1:
        raise ValueError("Exactly one active free-vps compartment directly under root is required.")
    return matches[0]


def chosen_ad(ads, preferred, run_number):
    if not ads:
        raise ValueError("No compatible availability domain for the configured subnet.")
    ordered = sorted(ads, key=lambda a: (a != preferred, a))
    return ordered[(max(1, int(run_number)) - 1) % len(ordered)]


def chosen_launch_target(run_number):
    # One launch per permitted dispatch; rotate descending sizes across all three FDs.
    slot = (max(1, int(run_number)) - 1) % (3 * len(HUNT_SIZES))
    ocpus, ram_gb = HUNT_SIZES[slot % len(HUNT_SIZES)]
    fault_domain = f"FAULT-DOMAIN-{slot // len(HUNT_SIZES) + 1}"
    return ocpus, ram_gb, fault_domain


def launch_error(error):
    if error.status == 429:
        return "RATE_LIMIT"
    if error.status in (400, 409, 500, 503) and "out of" in (error.message or "").lower() and "capacity" in (error.message or "").lower():
        return "NO_CAPACITY"
    return "UNKNOWN_OR_CONFIG"


def launch_request_id(error):
    """Return only a printable OCI correlation ID, never raw headers or secrets."""
    value = getattr(error, "request_id", None)
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._:/"
    if isinstance(value, str) and 0 < len(value) <= 512 and all(c in allowed for c in value):
        return value
    return None


def notify_capacity_request_once(error, fault_domain, ocpus, ram_gb):
    """Send one private support receipt; claim before delivery to avoid duplicate sends."""
    request_id = launch_request_id(error)
    if not request_id:
        print("PRIVATE_REQUEST_ID_UNAVAILABLE")
        return
    repo = os.getenv("GITHUB_REPOSITORY")
    if not (repo and os.getenv("GH_TOKEN") and os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")):
        print("PRIVATE_REQUEST_NOTICE_NOT_CONFIGURED")
        return
    contents = f"repos/{repo}/contents"
    try:
        entries = gh("GET", f"{contents}?ref={STATE_BRANCH}")
        if not isinstance(entries, list):
            raise ValueError("Invalid state branch listing.")
        if any(entry.get("name") == REQUEST_NOTICE_MARKER for entry in entries):
            return
        # Public marker contains only a fixed non-sensitive claim, never the actual ID.
        # New-file PUT (no blob SHA) is atomic; an existing marker cannot be overwritten.
        gh("PUT", f"{contents}/{REQUEST_NOTICE_MARKER}", {
            "branch": STATE_BRANCH,
            "message": "Claim one-time private capacity notice",
            "content": base64.b64encode(b"claimed\n").decode("ascii"),
        })
    except Exception:
        print("PRIVATE_REQUEST_NOTICE_CLAIM_UNAVAILABLE")
        return
    stamp = datetime.now(timezone.utc).isoformat()
    message = (
        f"OCI A1: request ID for Oracle Support\n"
        f"LaunchInstance | {TARGET_REGION} | {fault_domain}\n"
        f"{ocpus} OCPU / {ram_gb} GB | HTTP {error.status} {error.code} | NO_CAPACITY\n"
        f"UTC: {stamp}\n"
        f"opc-request-id: {request_id}"
    )
    try:
        delivered = telegram(message)
    except Exception:
        delivered = False
    # In an ambiguous delivery failure retain the claim instead of risking spam.
    print("PRIVATE_REQUEST_NOTICE_SENT" if delivered else "PRIVATE_REQUEST_NOTICE_FAILED")


def notify_ready(compute, network, inst):
    tags = dict(inst.freeform_tags or {})
    if tags.get(TAG) != VERSION:
        return "EXISTING_ARM"
    if inst.lifecycle_state != "RUNNING":
        print("Hunter instance is not RUNNING yet.")
        return "PENDING"
    if tags.get(NOTIFIED) == "yes":
        return "READY"
    attachments = all_rows(compute.list_vnic_attachments, inst.compartment_id, instance_id=inst.id)
    for attachment in attachments:
        if attachment.lifecycle_state != "ATTACHED" or not attachment.vnic_id:
            continue
        vnic = network.get_vnic(attachment.vnic_id).data
        if not vnic.is_primary or not vnic.public_ip:
            continue
        fp = tags.get("oci-hunter-ssh-fingerprint", "unknown")
        if not os.getenv("TELEGRAM_BOT_TOKEN") or not os.getenv("TELEGRAM_CHAT_ID"):
            print("RUNNING with public IP; Telegram not configured. See OCI Console.")
            return "READY"
        # Report the actual instance shape, not the current launch target.
        # A dispatch started before a configuration change may have acquired a different size.
        actual = getattr(inst, "shape_config", None)
        cpu = getattr(actual, "ocpus", None)
        ram = getattr(actual, "memory_in_gbs", None)
        specs = (f"{cpu:g} OCPU / {ram:g} GB" if cpu is not None and ram is not None
                 else "Check actual OCPU/RAM in OCI Console")
        if telegram(f"Oracle OCI Hunter: RUNNING\n{inst.display_name}\n{SHAPE} {specs}\nPublic IP: {vnic.public_ip}\nSSH: ssh -i ~/.ssh/ssh-key-2026-12-14.key ubuntu@{vnic.public_ip}\nKey fingerprint: {fp}\nVerify the SSH host key in OCI before connecting."):
            tags[NOTIFIED] = "yes"
            compute.update_instance(inst.id, oci.core.models.UpdateInstanceDetails(freeform_tags=tags))
            print("RUNNING notification sent.")
            return "READY"
        return "PENDING_NOTIFICATION"
    print("Public IP not ready; will check next run.")
    return "PENDING"


def run(cfg, mode, key, fingerprint):
    tenancy = cfg["tenancy"]
    options = dict(retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 30))
    identity = oci.identity.IdentityClient(cfg, **options)
    compute = oci.core.ComputeClient(cfg, **options)
    network = oci.core.VirtualNetworkClient(cfg, **options)
    storage = oci.core.BlockstorageClient(cfg, **options)
    print('OCI_READ: list_region_subscriptions', flush=True)
    homes = [r.region_name for r in identity.list_region_subscriptions(tenancy_id=tenancy).data if r.is_home_region]
    if cfg["region"] != TARGET_REGION or homes != [cfg["region"]]:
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
            owned = [inst for inst in arms if (inst.freeform_tags or {}).get(TAG) == VERSION]
            if not owned:
                return "EXISTING_ARM"
            results = [notify_ready(compute, network, inst) for inst in owned]
            return "READY" if "READY" in results else results[0]
        print("AUDIT_ONLY: no OCI mutation.")
        return "AUDIT_ONLY"
    if micros > 2 or any(i.shape != "VM.Standard.E2.1.Micro" for i in instances):
        raise ValueError("Inventory guard: unexpected compute instance; review billing before any launch.")
    if volume_gb + BOOT_GB > 200:
        raise ValueError(f"Storage guard: a {BOOT_GB} GB boot volume would exceed the 200 GB allowance.")
    compartment = target_compartment(identity, tenancy)
    subnet_id = os.environ["OCI_SUBNET_ID"]
    print("OCI_READ: get_subnet", flush=True)
    subnet = network.get_subnet(subnet_id).data
    if subnet.lifecycle_state != "AVAILABLE" or subnet.prohibit_public_ip_on_vnic:
        raise ValueError("Configured subnet does not permit a public IP.")
    compatible = [a for a in ads if not subnet.availability_domain or a == subnet.availability_domain]
    run_id = os.getenv("GITHUB_RUN_ID") or str(uuid.uuid4())
    run_number = os.getenv("GITHUB_RUN_NUMBER", "1")
    ad = chosen_ad(compatible, os.getenv("OCI_AVAILABILITY_DOMAIN", ""), run_number)
    ocpus, ram_gb, fault_domain = chosen_launch_target(run_number)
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
    if not key or fingerprint != APPROVED_SSH_FINGERPRINT:
        raise ValueError("Approved SSH public key required for launch preflight.")
    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad, fault_domain=fault_domain, compartment_id=compartment, shape=SHAPE,
        display_name="arm-server-max",
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=ram_gb),
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=candidates[0].id,
            boot_volume_size_in_gbs=BOOT_GB, boot_volume_vpus_per_gb=10),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": key},
        freeform_tags={TAG: VERSION, "oci-hunter-ssh-fingerprint": fingerprint})
    print("PREFLIGHT_OK: public subnet, platform Ubuntu ARM image, A1 shape, SSH and launch model; projected storage:", volume_gb + BOOT_GB, "GB.")
    if mode == "audit":
        print("AUDIT_ONLY: no OCI mutation.")
        return "AUDIT_ONLY"
    deadline = os.getenv("OCI_HUNTER_DEADLINE", "")
    if deadline and datetime.now(timezone.utc) >= hunt_deadline(deadline):
        print("DEPLOYMENT_WINDOW_CLOSED: no launch.")
        return "WINDOW_CLOSED"
    token = launch_token(tenancy, ad, run_id)
    print(f"Attempt: one A1 launch, {ocpus} OCPU / {ram_gb} GB, boot {BOOT_GB} GB, {fault_domain}.")
    try:
        inst = compute.launch_instance(details, opc_retry_token=token,
            retry_strategy=oci.retry.NoneRetryStrategy()).data
    except oci.exceptions.ServiceError as error:
        status = launch_error(error)
        print(f"{status}: HTTP {error.status}, OCI code {error.code}.")
        if status == "NO_CAPACITY":
            notify_capacity_request_once(error, fault_domain, ocpus, ram_gb)
            print("NO_IMMEDIATE_RETRY: wait for the next scheduled attempt.")
            return status
        if status == "RATE_LIMIT":
            # The common handler records cooldown for all OCI calls, not just launch.
            raise
        publish_outcome("REVIEW_REQUIRED")
        raise
    except Exception:
        # A timeout/transport failure can mean OCI accepted the request.
        # Stop unattended launches until the owner verifies inventory.
        publish_outcome("REVIEW_REQUIRED")
        raise
    print("LAUNCH_ACCEPTED: not yet proof of RUNNING.")
    # Short bounded wait; next scheduled run can recover a pending notification.
    for _ in range(6):
        inst = compute.get_instance(inst.id).data
        if inst.lifecycle_state == "RUNNING":
            return notify_ready(compute, network, inst)
        if inst.lifecycle_state in ("TERMINATING", "TERMINATED"):
            print("Instance did not become RUNNING; inspect OCI before another launch.")
            return "REVIEW_REQUIRED"
        time.sleep(10)
    print("Provisioning still pending; later run will recheck without launching a duplicate.")
    return "PENDING"


def main():
    mode = os.getenv("OCI_HUNTER_MODE", "audit")
    if mode not in ("audit", "hunt"):
        raise ValueError("Invalid mode.")
    if mode == "hunt":
        event = os.getenv("GITHUB_EVENT_NAME")
        if os.getenv("GITHUB_REF") != "refs/heads/main" or event not in ("schedule", "workflow_dispatch"):
            raise ValueError("Live deployment requires schedule or explicit dispatch on main.")
        deadline = os.getenv("OCI_HUNTER_DEADLINE", "")
        # Native schedule has no expiry. Preserve the legacy dispatch deadline
        # so stale external cron requests cannot silently start new launches.
        if deadline and datetime.now(timezone.utc) >= hunt_deadline(deadline):
            print("DEPLOYMENT_WINDOW_CLOSED: no API request.")
            return "WINDOW_CLOSED"
    value = os.getenv("OCI_HUNTER_SSH_PUBLIC_KEY", "")
    if mode == "hunt" and not value.strip():
        print("NOT_ARMED: add OCI_HUNTER_SSH_PUBLIC_KEY only after keeping its matching private key.")
        return "NOT_ARMED"
    key, fingerprint = public_key(value) if value.strip() else (None, None)
    if fingerprint:
        print("SSH public-key fingerprint:", fingerprint)
    try:
        with tempfile.TemporaryDirectory() as directory:
            return run(config(os.path.join(directory, "oci-api.pem")), mode, key, fingerprint)
    except oci.exceptions.ServiceError as error:
        if error.status != 429:
            raise
        strikes = int(os.getenv("OCI_COOLDOWN_STRIKES", "0"))
        until, count, source = rate_limit_deadline(getattr(error, "headers", None), strikes, time.time())
        print("RATE_LIMIT: HTTP 429. No immediate retry.")
        print("RETRY_NOT_BEFORE:", datetime.fromtimestamp(until, timezone.utc).isoformat(), "source:", source)
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"retry_not_before={until}\nnext_strikes={count}\n")
        return "RATE_LIMIT"


if __name__ == "__main__":
    try:
        publish_outcome(main())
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
