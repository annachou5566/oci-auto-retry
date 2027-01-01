import os
import io
import unittest
from contextlib import redirect_stdout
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

    def test_oci_request_id_from_real_sdk_error(self):
        e=h.oci.exceptions.ServiceError(500, "InternalError", {"opc-request-id":"abc123/def456/GHI789"}, "Out of host capacity")
        self.assertEqual(h.launch_request_id(e), "abc123/def456/GHI789")
        self.assertEqual(h.launch_error(e), "NO_CAPACITY")

    def test_request_id_missing_or_unsafe(self):
        for value in (None, "", "bad\n::warning::fake", "a"*513, 123):
            self.assertIsNone(h.launch_request_id(NS(request_id=value)))
        self.assertIsNone(h.launch_request_id(NS()))

    def test_target_rotation_covers_all_nine_pairs(self):
        expected = [(cpu, ram, f"FAULT-DOMAIN-{fd}")
                    for fd in (1,2,3) for cpu,ram in ((4,24),(2,24),(2,12))]
        self.assertEqual([h.chosen_launch_target(str(i)) for i in range(1,10)], expected)
        self.assertEqual(h.chosen_launch_target("10"), expected[0])

    def test_private_request_id_once(self):
        e=h.oci.exceptions.ServiceError(500, "InternalError", {"opc-request-id":"test-abc/def"}, "Out of host capacity")
        env={"GITHUB_REPOSITORY":"owner/repo","GH_TOKEN":"test","TELEGRAM_BOT_TOKEN":"test","TELEGRAM_CHAT_ID":"test"}
        output=io.StringIO()
        with patch.dict(os.environ,env), patch.object(h,"gh",side_effect=[[],{},[{"name":h.REQUEST_NOTICE_MARKER}]]) as gh, patch.object(h,"telegram",return_value=True) as tg, redirect_stdout(output):
            h.notify_capacity_request_once(e,"FAULT-DOMAIN-2",4,24)
            h.notify_capacity_request_once(e,"FAULT-DOMAIN-3",2,12)
        self.assertEqual(gh.call_count,3)
        self.assertEqual(gh.call_args_list[1].args[0],"PUT")
        self.assertNotIn("test-abc/def",str(gh.call_args_list))
        self.assertNotIn("test-abc/def",output.getvalue())
        tg.assert_called_once()
        self.assertIn("test-abc/def",tg.call_args.args[0])
        self.assertIn("FAULT-DOMAIN-2",tg.call_args.args[0])
        self.assertIn("4 OCPU / 24 GB",tg.call_args.args[0])

    def test_private_notice_missing_id_or_claim_failure(self):
        env={"GITHUB_REPOSITORY":"owner/repo","GH_TOKEN":"test","TELEGRAM_BOT_TOKEN":"test","TELEGRAM_CHAT_ID":"test"}
        with patch.dict(os.environ,env), patch.object(h,"gh",side_effect=ValueError("private failure")) as gh, patch.object(h,"telegram") as tg:
            h.notify_capacity_request_once(NS(request_id=None),"FAULT-DOMAIN-2",4,24)
            gh.assert_not_called()
            h.notify_capacity_request_once(NS(request_id="test-id",status=500,code="InternalError"),"FAULT-DOMAIN-2",4,24)
            tg.assert_not_called()

    def test_private_notice_delivery_failure_still_at_most_once(self):
        env={"GITHUB_REPOSITORY":"owner/repo","GH_TOKEN":"test","TELEGRAM_BOT_TOKEN":"test","TELEGRAM_CHAT_ID":"test"}
        e=NS(request_id="private-id",status=500,code="InternalError")
        with patch.dict(os.environ,env), patch.object(h,"gh",side_effect=[[],{},[{"name":h.REQUEST_NOTICE_MARKER}]]),patch.object(h,"telegram",return_value=False) as tg,redirect_stdout(io.StringIO()) as out:
            h.notify_capacity_request_once(e,"FAULT-DOMAIN-2",4,24)
            h.notify_capacity_request_once(e,"FAULT-DOMAIN-3",2,12)
        tg.assert_called_once()
        self.assertNotIn("private-id",out.getvalue())

    def exercise(self, mode, arms=(), storage=94, run_number="1", launch_failure=None):
        identity, compute, network, block = (MagicMock() for _ in range(4))
        identity.list_region_subscriptions.return_value.data = [NS(region_name=h.TARGET_REGION,is_home_region=True)]
        identity.list_compartments.return_value.data = [NS(id="free-vps-id",name=h.TARGET_COMPARTMENT,compartment_id="tenancy",lifecycle_state="ACTIVE")]
        identity.list_availability_domains.return_value.data = [NS(name="AD")]
        network.get_subnet.return_value.data = NS(lifecycle_state="AVAILABLE",prohibit_public_ip_on_vnic=False,availability_domain=None)
        compute.list_images.return_value.data = [NS(compartment_id=None,display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-test",id="image")]
        compute.list_shapes.return_value.data = [NS(shape=h.SHAPE)]
        compute.launch_instance.return_value.data = NS(id="instance")
        compute.launch_instance.side_effect = launch_failure
        compute.get_instance.return_value.data = NS(id="instance",lifecycle_state="RUNNING",freeform_tags={})
        cfg = {"tenancy":"tenancy","region":h.TARGET_REGION}
        end=(datetime.now(timezone.utc)+timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with patch.object(h.oci.identity,"IdentityClient",return_value=identity), patch.object(h.oci.core,"ComputeClient",return_value=compute), patch.object(h.oci.core,"VirtualNetworkClient",return_value=network), patch.object(h.oci.core,"BlockstorageClient",return_value=block), patch.object(h,"inventory",return_value=(list(arms),storage)), patch.object(h,"all_rows",side_effect=lambda f,*a,**kw:f(*a,**kw).data), patch.dict(os.environ,{"OCI_SUBNET_ID":"subnet","OCI_HUNTER_DEADLINE":end,"GITHUB_RUN_NUMBER":run_number}):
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

    def test_notify_ready_reports_actual_instance_configuration(self):
        inst = NS(id="i", compartment_id="c", lifecycle_state="RUNNING",
                  display_name="arm-server-max", shape_config=NS(ocpus=4.0,memory_in_gbs=24.0),
                  freeform_tags={h.TAG:h.VERSION})
        compute, network = MagicMock(), MagicMock()
        attach = NS(lifecycle_state="ATTACHED",vnic_id="v")
        network.get_vnic.return_value.data = NS(is_primary=True,public_ip="192.0.2.1")
        with patch.object(h,"all_rows",return_value=[attach]), patch.dict(os.environ,{"TELEGRAM_BOT_TOKEN":"test","TELEGRAM_CHAT_ID":"test"}), patch.object(h,"telegram",return_value=True) as tg:
            self.assertEqual(h.notify_ready(compute,network,inst),"READY")
        self.assertIn("4 OCPU / 24 GB",tg.call_args.args[0])

    def test_owned_pending_does_not_report_ready(self):
        inst = NS(lifecycle_state="PROVISIONING",freeform_tags={h.TAG:h.VERSION})
        self.assertEqual(h.notify_ready(MagicMock(),MagicMock(),inst),"PENDING")

    def test_one_launch_and_exact_shape(self):
        expected = [(cpu, ram, f"FAULT-DOMAIN-{fd}")
                    for fd in (1,2,3) for cpu,ram in ((4,24),(2,24),(2,12))]
        for number,(cpu,ram,fd) in enumerate(expected,1):
            with self.subTest(number=number):
                c=self.exercise("hunt",run_number=str(number))
                c.launch_instance.assert_called_once()
                d=c.launch_instance.call_args.args[0]
                self.assertEqual(d.shape,h.SHAPE)
                self.assertEqual(d.shape_config.ocpus,cpu)
                self.assertEqual(d.shape_config.memory_in_gbs,ram)
                self.assertEqual(d.source_details.boot_volume_size_in_gbs,106)
                self.assertEqual(d.compartment_id,"free-vps-id")
                self.assertEqual(d.source_details.boot_volume_vpus_per_gb,10)
                self.assertTrue(d.create_vnic_details.assign_public_ip)
                self.assertEqual(d.fault_domain,fd)

    def test_no_capacity_emits_private_notice_and_no_retry(self):
        e=h.oci.exceptions.ServiceError(500, "InternalError", {"opc-request-id":"never-public"}, "Out of host capacity")
        with patch.object(h,"notify_capacity_request_once") as n,redirect_stdout(io.StringIO()) as out:
            c=self.exercise("hunt",run_number="2",launch_failure=e)
        c.launch_instance.assert_called_once()
        n.assert_called_once_with(e,"FAULT-DOMAIN-1",2,24)
        self.assertNotIn("never-public",out.getvalue())


if __name__=="__main__":
    unittest.main()
