import os
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch, MagicMock
import retry_oci as h


class Guards(unittest.TestCase):
    def test_window(self):
        now = datetime(2026, 11, 28, tzinfo=timezone.utc)
        self.assertEqual(h.hunt_deadline("2026-12-05T00:00:00Z", now), now + timedelta(days=7))
        for bad in ("", "2026-12-06T00:00:00Z", "2026-12-05"):
            with self.assertRaises(ValueError):
                h.hunt_deadline(bad, now)

    def test_expired_window_no_api(self):
        with patch.dict(os.environ, {"OCI_HUNTER_MODE":"hunt","GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch","OCI_HUNTER_DEADLINE":"2000-01-01T00:00:00Z"}), patch.object(h, "run") as run:
            h.main()
            run.assert_not_called()

    def test_no_live_on_push(self):
        with patch.dict(os.environ, {"OCI_HUNTER_MODE":"hunt","GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"push"}), patch.object(h, "run") as run:
            with self.assertRaises(ValueError):
                h.main()
            run.assert_not_called()

    def test_schedule_without_deadline_is_armed(self):
        env = {"OCI_HUNTER_MODE":"hunt","GITHUB_REF":"refs/heads/main",
               "GITHUB_EVENT_NAME":"schedule","OCI_HUNTER_DEADLINE":"",
               "OCI_HUNTER_SSH_PUBLIC_KEY":"ssh-ed25519 test"}
        with patch.dict(os.environ, env), patch.object(h,"public_key",return_value=("key","fp")), patch.object(h,"config",return_value={}), patch.object(h,"run",return_value="NO_CAPACITY") as run:
            self.assertEqual(h.main(),"NO_CAPACITY")
            run.assert_called_once_with({}, "hunt", "key", "fp")

    def test_explicit_one_shot_without_deadline(self):
        env = {"OCI_HUNTER_MODE":"hunt","GITHUB_REF":"refs/heads/main",
               "GITHUB_EVENT_NAME":"workflow_dispatch","OCI_HUNTER_DEADLINE":"",
               "OCI_HUNTER_SSH_PUBLIC_KEY":"ssh-ed25519 test"}
        with patch.dict(os.environ, env), patch.object(h,"public_key",return_value=("key","fp")), patch.object(h,"config",return_value={}), patch.object(h,"run",return_value="NO_CAPACITY") as run:
            self.assertEqual(h.main(),"NO_CAPACITY")
            run.assert_called_once()

    def test_tokens_are_fresh_per_run_stable_on_rerun(self):
        self.assertEqual(h.launch_token("t","AD","1"), h.launch_token("t","AD","1"))
        self.assertNotEqual(h.launch_token("t","AD","1"), h.launch_token("t","AD","2"))

    def test_capacity_and_rate_limit(self):
        self.assertEqual(h.launch_error(NS(status=429, message="Too many requests")), "RATE_LIMIT")
        self.assertEqual(h.launch_error(NS(status=500, message="Out of host capacity")), "NO_CAPACITY")
        self.assertEqual(h.launch_error(NS(status=401, message="Invalid key")), "UNKNOWN_OR_CONFIG")

    def exercise(self, mode, arms=(), storage=94):
        identity, compute, network, block = (MagicMock() for _ in range(4))
        identity.list_region_subscriptions.return_value.data = [NS(region_name=h.TARGET_REGION,is_home_region=True)]
        identity.list_compartments.return_value.data = [NS(id="free-vps-id",name=h.TARGET_COMPARTMENT,compartment_id="tenancy",lifecycle_state="ACTIVE")]
        identity.list_availability_domains.return_value.data = [NS(name="AD")]
        network.get_subnet.return_value.data = NS(lifecycle_state="AVAILABLE",prohibit_public_ip_on_vnic=False,availability_domain=None)
        compute.list_images.return_value.data = [NS(compartment_id=None,display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-test",id="image")]
        compute.list_shapes.return_value.data = [NS(shape=h.SHAPE)]
        compute.launch_instance.return_value.data = NS(id="instance")
        compute.get_instance.return_value.data = NS(id="instance",lifecycle_state="RUNNING",freeform_tags={})
        cfg = {"tenancy":"tenancy","region":h.TARGET_REGION}
        end=(datetime.now(timezone.utc)+timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with patch.object(h.oci.identity,"IdentityClient",return_value=identity), patch.object(h.oci.core,"ComputeClient",return_value=compute), patch.object(h.oci.core,"VirtualNetworkClient",return_value=network), patch.object(h.oci.core,"BlockstorageClient",return_value=block), patch.object(h,"inventory",return_value=(list(arms),storage)), patch.object(h,"all_rows",side_effect=lambda f,*a,**kw:f(*a,**kw).data), patch.dict(os.environ,{"OCI_SUBNET_ID":"subnet","OCI_HUNTER_DEADLINE":end}):
            if storage+h.BOOT_GB>200 and not arms:
                with self.assertRaises(ValueError):
                    h.run(cfg,mode,"ssh-rsa test",h.APPROVED_SSH_FINGERPRINT)
            else:
                h.run(cfg,mode,"ssh-rsa test",h.APPROVED_SSH_FINGERPRINT)
        return compute

    def test_target_compartment_requires_exact_active_direct_child(self):
        identity = MagicMock()
        for rows in ([], [NS(id="bad",name=h.TARGET_COMPARTMENT,compartment_id="other",lifecycle_state="ACTIVE")], [NS(id="bad",name=h.TARGET_COMPARTMENT,compartment_id="tenancy",lifecycle_state="DELETED")]):
            with patch.object(h,"all_rows",return_value=rows):
                with self.assertRaises(ValueError):
                    h.target_compartment(identity,"tenancy")

    def test_audit_no_mutation(self):
        c=self.exercise("audit")
        c.launch_instance.assert_not_called()
        c.update_instance.assert_not_called()

    def test_existing_arm_no_duplicate(self):
        c=self.exercise("hunt",[NS(shape=h.SHAPE,freeform_tags={},lifecycle_state="RUNNING")])
        c.launch_instance.assert_not_called()
        c.update_instance.assert_not_called()

    def test_storage_guard(self):
        self.exercise("hunt",storage=95).launch_instance.assert_not_called()

    def test_owned_ready_without_telegram(self):
        inst = NS(id="i", compartment_id="c", lifecycle_state="RUNNING",
                  freeform_tags={h.TAG:h.VERSION})
        compute, network = MagicMock(), MagicMock()
        attach = NS(lifecycle_state="ATTACHED",vnic_id="v")
        network.get_vnic.return_value.data = NS(is_primary=True,public_ip="192.0.2.1")
        with patch.object(h,"all_rows",return_value=[attach]), patch.dict(os.environ,{"TELEGRAM_BOT_TOKEN":"","TELEGRAM_CHAT_ID":""}):
            self.assertEqual(h.notify_ready(compute,network,inst),"READY")
        compute.update_instance.assert_not_called()

    def test_owned_pending_does_not_report_ready(self):
        inst = NS(lifecycle_state="PROVISIONING",freeform_tags={h.TAG:h.VERSION})
        self.assertEqual(h.notify_ready(MagicMock(),MagicMock(),inst),"PENDING")

    def test_one_launch_and_exact_shape(self):
        c=self.exercise("hunt")
        c.launch_instance.assert_called_once()
        d=c.launch_instance.call_args.args[0]
        self.assertEqual(d.shape,h.SHAPE)
        self.assertEqual(d.shape_config.ocpus,4)
        self.assertEqual(d.shape_config.memory_in_gbs,24)
        self.assertEqual(d.source_details.boot_volume_size_in_gbs,106)
        self.assertEqual(d.compartment_id,"free-vps-id")
        self.assertEqual(d.source_details.boot_volume_vpus_per_gb,10)
        self.assertTrue(d.create_vnic_details.assign_public_ip)


if __name__=="__main__":
    unittest.main()
