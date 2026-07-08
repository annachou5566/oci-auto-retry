"""
retry_oci.py
────────────────────────────────────────────────────────────────
Thử tạo Oracle Ampere A1.Flex instance (2 OCPU / 12GB).
Thiết kế để chạy qua GitHub Actions theo lịch (mỗi 15 phút).

- Nếu instance A1.Flex đã tồn tại (RUNNING/PROVISIONING) → không làm gì, thoát.
- Nếu chưa có, thử launch 1 lần:
    - Thành công → in thông tin, thoát.
    - Lỗi "Out of capacity" → đây là điều BÌNH THƯỜNG, thoát với mã 0
      (để không làm workflow báo đỏ liên tục, tránh gây nhiễu).
    - Lỗi khác (auth sai, config sai...) → thoát với mã 1 để bạn để ý.
"""

import os
import sys
import oci

SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12
DISPLAY_NAME = "main-server-auto"


def build_config():
    key_path = "/tmp/oci_api_key.pem"
    with open(key_path, "w") as f:
        f.write(os.environ["OCI_PRIVATE_KEY"])
    os.chmod(key_path, 0o600)

    return {
        "user": os.environ["OCI_USER_OCID"],
        "fingerprint": os.environ["OCI_FINGERPRINT"],
        "tenancy": os.environ["OCI_TENANCY_OCID"],
        "region": os.environ["OCI_REGION"],
        "key_file": key_path,
    }


def already_has_instance(compute_client, compartment_id):
    instances = compute_client.list_instances(compartment_id=compartment_id).data
    for inst in instances:
        if inst.shape == SHAPE and inst.lifecycle_state in (
            "RUNNING", "PROVISIONING", "STARTING"
        ):
            print(f"✅ Đã có instance rồi: {inst.display_name} ({inst.lifecycle_state}) — không cần tạo thêm.")
            return True
    return False


def find_image_id(compute_client, compartment_id):
    images = compute_client.list_images(
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        shape=SHAPE,
    ).data
    # Ưu tiên bản 24.04 Minimal aarch64, nếu không có thì lấy bản đầu tiên khớp shape
    for img in images:
        if "24.04 Minimal aarch64" in img.operating_system_version:
            return img.id
    if images:
        print(f"⚠️  Không thấy đúng bản 24.04 Minimal aarch64, dùng tạm: {images[0].display_name}")
        return images[0].id
    raise RuntimeError("Không tìm thấy Image nào tương thích với shape A1.Flex")


def main():
    config = build_config()
    compute_client = oci.core.ComputeClient(config)
    compartment_id = config["tenancy"]

    if already_has_instance(compute_client, compartment_id):
        sys.exit(0)

    image_id = find_image_id(compute_client, compartment_id)

    launch_details = oci.core.models.LaunchInstanceDetails(
        availability_domain=os.environ["OCI_AVAILABILITY_DOMAIN"],
        compartment_id=compartment_id,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS,
            memory_in_gbs=MEMORY_GB,
        ),
        display_name=DISPLAY_NAME,
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image_id),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=os.environ["OCI_SUBNET_ID"],
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": os.environ["OCI_SSH_PUBLIC_KEY"]},
    )

    try:
        result = compute_client.launch_instance(launch_details)
        print("🎉 THÀNH CÔNG! Instance đã được tạo:")
        print(f"   Name: {result.data.display_name}")
        print(f"   State: {result.data.lifecycle_state}")
        print(f"   OCID: {result.data.id}")
        print("👉 Vào Oracle Console → Compute → Instances để xem, đợi 1-2 phút để chuyển sang Running.")
    except oci.exceptions.ServiceError as e:
        msg = str(e.message or "")
        if "Out of host capacity" in msg or "Out of capacity" in msg:
            print(f"⏳ Vẫn chưa có chỗ trống (bình thường, sẽ tự thử lại theo lịch): {msg}")
            sys.exit(0)
        else:
            print(f"❌ Lỗi không mong đợi — cần bạn kiểm tra lại config/secrets: {msg}")
            sys.exit(1)


if __name__ == "__main__":
    main()
