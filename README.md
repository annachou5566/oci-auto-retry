# OCI Hunter — ARM Free Tier

This workflow targets one A1 2 OCPU / 12 GB instance, 50 GB balanced boot volume, in the verified home region. It does not create Micro instances, resize, or delete existing resources. It checks visible tenancy inventory, including boot and block volumes, and refuses to launch if adding 50 GB exceeds 200 GB. This is not a billing guarantee; check Oracle account status, usage and pricing separately.

## Setup
1. On your own computer run `ssh-keygen -t ed25519 -f ~/.ssh/oci_hunter_ed25519 -C oci-hunter` (create ~/.ssh first if needed). Keep the private file securely backed up; never upload or send it to GitHub or Telegram.
2. Add ONLY the contents of `~/.ssh/oci_hunter_ed25519.pub` to repository Actions secret `OCI_HUNTER_SSH_PUBLIC_KEY`. This is deliberately a new secret. The current audit gate requires it and verifies the owner-approved fingerprint.
3. Existing OCI API credentials, region, subnet, optional preferred AD and Telegram secrets remain as before. Do not replace OCI_PRIVATE_KEY with an SSH key.
4. Actions > OCI Hunter > Run workflow (main) to verify the key and perform a read-only inventory audit. Cron and live provisioning are temporarily disabled until the audit passes and the owner verifies billing eligibility.
5. Verify the SSH host key using OCI and then connect with `ssh -i ~/.ssh/oci_hunter_ed25519 ubuntu@PUBLIC_IP`. Telegram reports RUNNING and public IP for newly tagged instances; it never sends private keys. A failed notification may be retried on the next run. Disable the workflow when finished.

Planned hunt mode (not currently enabled): twice an hour, one launch maximum per run, rotates compatible ADs, automatic fault domain. 429 and capacity are distinct outcomes. An existing non-terminated A1 blocks another launch, including stopped instances. GitHub concurrency prevents overlapping jobs in this workflow; external provisioning can still race and OCI listing is eventually consistent. All OCI errors are handled conservatively; no automated cleanup. Audit is read-only and does not independently verify billing, all usage over the month, or all networking charges. This repository is public: avoid posting credentials or private machine details in logs.
