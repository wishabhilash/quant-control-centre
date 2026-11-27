# Terraform — EC2 provisioning for quant-control-centre

Codifies the host-level setup that was previously done by hand. One `apply`
produces a complete replacement instance; the **first CI deploy** then installs
the platform itself (AGENTS.md §12 — `deploy-ec2.sh` is self-bootstrapping).

## What this stack provisions

| Piece | Detail |
|---|---|
| **IAM role + instance profile** | Exactly the §11 prod matrix: the strategy-document S3 bucket + SSM Parameter Store under `SECRETS_PREFIX`. No static AWS keys on the box (golden rule 7). |
| **Security group** | 80 (ACME), 443 (dashboard), 22 (SSH, restricted by `allowed_ssh_cidrs`). |
| **EC2 (t4g.small)** | Ubuntu 24.04 **ARM (Graviton)** — broker SDKs + the scientific stack all publish aarch64 wheels (verified 2026-11), and Graviton runs ~12–15% cheaper per hour. IMDSv2 required, root volume + dedicated encrypted data volume mounted at `/var/lib/quant-control-centre/strategies` (`STRATEGIES_DIR`). SSH user is `ubuntu`. |
| **Elastic IP** | Reuses an existing one via `var.existing_eip_ip` (default example: the running instance's `3.111.97.21`) or allocates a new one. Reusing keeps the nip.io hostname and the GitHub `EC2_HOST` secret stable across rebuilds. |
| **Podman** (userdata) | From the Ubuntu repos. Quadlet manages both infra containers as systemd units; the deploy's strategy-isolation step detects it and wires the rootless mappings (§6). |
| **Redis** (userdata) | Rootful podman container (`quant-tick-bus.service`, Quadlet unit) on **host networking** with `--bind 127.0.0.1`, `--save ""`, `--appendonly no` — the transient tick bus of §11, reachable only from the box itself. |
| **Caddy** (userdata) | Rootful podman container (`quant-caddy.service`, Quadlet unit) on **host networking**: binds 80/443 directly, proxies to `127.0.0.1:8000`, auto-provisions the Let's Encrypt cert. Cert state persists in `/var/lib/quant-caddy` — restarts never re-issue. |

The **Caddyfile hostname is templated from the Elastic IP**
(`<eip>.nip.io`), so a rebuilt instance always advertises its own address —
no stale hostname in the config. The userdata lives in
`templates/userdata.sh.tftpl`.

## One-time prerequisites

```bash
# 1. State bucket (once, per account). Locking is S3-native — Terraform writes
#    a .tflock object with a conditional PUT; no DynamoDB table involved.
aws s3api create-bucket --bucket quant-control-centre-tfstate \
  --region ap-south-1 --create-bucket-configuration LocationConstraint=ap-south-1
aws s3api put-bucket-versioning --bucket quant-control-centre-tfstate \
  --versioning-configuration Status=Enabled

# 2. An EC2 key pair for SSH + CI (skip if you already have one)
aws ec2 create-key-pair --key-name quant-deploy-key --region ap-south-1 \
  --query 'KeyMaterial' --output text > ~/.ssh/quant-deploy-key.pem
chmod 600 ~/.ssh/quant-deploy-key.pem
```

## Provision

```bash
cd deploy/infra
cp backend.hcl.example backend.hcl          # state bucket/table names
cp terraform.tfvars.example terraform.tfvars  # key pair, bucket, SSH CIDRs
terraform init -backend-config=backend.hcl
terraform plan
terraform apply
```

Outputs: the Elastic IP, the nip.io dashboard domain, and the SSH command.

## After apply — wire up CI

1. Update the GitHub secrets (repo → Settings → Secrets → Actions):
   - `EC2_HOST` ← the `elastic_ip` output
   - `EC2_KNOWN_HOSTS` ← `ssh-keyscan <elastic_ip>` output (host key pinning, §12)
   - `EC2_USER` stays `ec2-user`; `EC2_SSH_KEY` stays the deploy key material
2. Run the **ci-deploy** workflow (`workflow_dispatch`) — it installs the
   platform, writes the systemd unit and health-checks `/health`.
3. Broker credentials flow to SSM as before; the dashboard is served at
   `https://<elastic_ip>.nip.io`.

## Disaster recovery (§18)

S3 is the source of truth. Loss of the box:

```bash
terraform apply    # same EIP, same hostname, fresh instance + volume
# → run ci-deploy (workflow_dispatch)
# → broker-state reconciliation + explicit authorisation in the dashboard
```

## Notes

- `terraform.tfvars` / `backend.hcl` / state files are git-ignored (`.gitignore` here).
- The stack **does not touch** the currently-running instance — it stands up a
  parallel one. Migrate by updating the CI secrets to the new IP, verifying,
  then decommissioning the old box.
- Caddy/Redis images are pinned via `var.caddy_image` / `var.redis_image`; bump the tags deliberately and re-apply (the instance is replaced).
