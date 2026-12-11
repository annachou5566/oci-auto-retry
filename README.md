# OCI Hunter — ARM Always Free

Targets one VM.Standard.A1.Flex with 2 OCPU / 12 GB RAM and a 50 GB balanced boot volume in the verified home region. No Micro creation, resizing, deletion, account upgrades, or paid-shape fallback. Existing non-terminated A1 instances block additional launches, and visible home-region boot + block volume usage must remain at or below 200 GB. The inventory guard is not a billing guarantee; verify account type, monthly usage, quotas, networking and Oracle pricing separately.

## Operation
- OCI Hunter V3 — Deployment runs natively at minute 17 and 47 UTC, on the main branch. No deployment deadline for scheduled runs. Stop the old external cron to avoid redundant expired dispatches. Manual mode defaults to audit; choose hunt for one guarded attempt. Optional legacy deadline still applies to dispatches that supply it (max seven days ahead); stale dispatches are skipped.
- Pushes run unit tests and read-only audit, never a launch.
- Every hunt checks inventory, public subnet, platform Ubuntu 24.04 ARM image, A1 shape, and the approved SSH public-key fingerprint; one launch request maximum. An idempotency token is stable per run and AD, fresh for the next run. Compatible ADs rotate; fault domain remains automatic.
- Expected NO_CAPACITY or RATE_LIMIT waits for a later schedule (no immediate retry). Long/unclear Retry-After or ambiguous launch errors require review and stop the workflow if permissions allow. Do not blindly rerun an uncertain launch: inspect OCI first. No destructive recovery.
- The Actions step summary records an explicit outcome. A green check does not mean a VM exists. READY means an owned VM is RUNNING with a public IP and Telegram notification was sent (or Telegram is not configured); an existing untagged A1 blocks additional launches and stops the hunter. Pending provisioning or notification is checked later. A separate, narrowly scoped Actions-write job disables this workflow when READY, EXISTING_ARM, or REVIEW_REQUIRED is reported; if auto-disable fails, disable it manually and review OCI. This workflow cannot stop external cron requests.
- GitHub's public repository inactivity rule can disable schedules after 60 days; scheduled runs may also be delayed/dropped. Check Actions periodically. This is not a capacity or uptime guarantee.

## SSH and credentials
Use the existing OCI API credentials and the owner-approved OCI_HUNTER_SSH_PUBLIC_KEY secret, containing only the OpenSSH public key. Keep the matching private SSH key locally and backed up. Do not replace the OCI API key with an SSH key. Telegram secrets are optional. Verify the SSH host key in OCI before connecting. Never put private credentials, IPs or resource IDs in public logs. Use OCI Console to see the VM if Telegram is unavailable.
