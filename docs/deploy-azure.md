# Deploying IssueForge on Azure (student tier)

This puts IssueForge on one small Linux VM behind HTTPS, so GitHub webhooks
can reach it and the dashboard works from anywhere. Everything is ready in the
repository: a server compose override, a Caddy config and a setup script.
`docs/deployment.md` is the upstream project's own deployment record, kept for
its lessons; this page is the IssueForge procedure.

## What you get

```
internet ──443──▶ caddy (HTTPS, Let's Encrypt) ──▶ api:8000 ──▶ redis ──▶ worker
                                                     │                      │
                                                     └──── postgres ◀───────┘
```

| Piece | Setting on the VM | Why |
|---|---|---|
| Caddy | ports 80/443, certificate renewed on its own | the only way in from outside |
| API | 1 process, trusts Caddy's `X-Forwarded-For` | half the memory; login lockout and rate limit count each visitor, not the proxy |
| Worker | one issue at a time | fits in 1 GB |
| Postgres, Redis | small memory settings | fits in 1 GB |
| Swap | 2 GB file | a safety net; a normal run does not need it |

Files: `deploy/azure/docker-compose.azure.yml`, `deploy/azure/Caddyfile`,
`deploy/azure/setup.sh`.

## Memory: what to expect on 1 GB

Measured on real runs (issue in, pull request out, December 2026), with the
embedding model on ONNX Runtime:

| Container | Peak |
|---|---|
| worker (one run, indexing the repository) | ~340 MB (it was ~740 MB with PyTorch) |
| api | ~90 MB with one process |
| postgres | ~95 MB |
| redis, caddy | under 30 MB together |

About 550 MB at the peak of a run, so it fits in a 1 GB VM's ~850 MB of free
memory without touching swap. The 2 GB swap file is a safety net (a large
repository, or a bigger EMBED_MODEL), not something a normal run needs.
The worker image is a ~440 MB download and 1.7 GB on disk (3.4 GB with
PyTorch), so the first build on the VM takes a few minutes.

## 1. Pick the VM

Azure for Students includes free hours on a few small VM sizes for 12 months.
Check **Free services** in the portal for what your account has; at the time
of writing it lists 750 hours a month of each of:

| Size | vCPU | Memory | CPU type | Use it? |
|---|---|---|---|---|
| **B2ats v2** | 2 | 1 GB | x64 (AMD) | **yes, first choice** |
| B2pts v2 | 2 | 1 GB | arm64 | works (the images build for arm64) |
| B1s | 1 | 1 GB | x64 | works, slower builds and runs |

750 hours covers one VM running all month. A second VM would use up the hours
of the first. The OS disk should be a **64 GB Standard SSD (P6/E6)** or smaller
to stay in the free disk allowance. Check **Cost Management** after the first
day: the public IP and bandwidth may not be free on every subscription.

## 2. Create it

In the portal: **Virtual machines → Create**.

- Image: **Ubuntu Server 24.04 LTS** (x64 or Arm64 to match the size)
- Size: one from the table above
- Authentication: **SSH public key** (keep the downloaded key)
- Inbound ports: **SSH (22)**, **HTTP (80)**, **HTTPS (443)**
- Disk: Standard SSD, 64 GB

After it is created: open the VM's **Public IP address → Configuration**, set
a **DNS name label** (e.g. `issueforge-yourname`) and save. Your domain is now
`issueforge-yourname.<region>.cloudapp.azure.com`; Caddy gets a certificate
for it on its own.

Optional, to save hours: **Auto-shutdown** on the VM (e.g. every night).
Start it again from the portal when you need it.

## 3. Install

```bash
ssh -i <your-key>.pem azureuser@<your-domain>
git clone https://github.com/Deepak-Dhinwa/issueforge.git
cd issueforge
bash deploy/azure/setup.sh
```

The script asks for the domain, your Anthropic key and your GitHub token
(input is hidden), generates the other secrets, and starts everything. The
first build takes a few minutes on a small VM. When it prints
`Done: https://<domain>/dashboard`, open that and sign in with
`DASHBOARD_PASSWORD` (`grep DASHBOARD_PASSWORD .env` on the VM).

## 4. Connect your repositories

In the dashboard, **Repositories → Add repository**, then on the
repository's page press **Connect webhook**. From then on a new issue, a
reopened one, or a label added to one starts a run by itself. (The button
appears because the server override sets `PUBLIC_URL` from `DOMAIN`.)

Models, effort and the per-run budget are on **Settings**; no SSH needed.

## Updating

```bash
cd issueforge && bash deploy/azure/setup.sh
```

It pulls the code, rebuilds, and restarts. Runs, repositories and settings
live in the Postgres volume and are kept.

## Everyday commands on the VM

```bash
C="docker compose -f docker-compose.yml -f deploy/azure/docker-compose.azure.yml"
$C ps                      # what is running
$C logs -f worker          # watch a run
$C logs caddy              # certificate problems
$C restart api worker      # after editing .env
$C down                    # stop (data is kept)
free -h                    # memory and swap
```

## If something goes wrong

- **The page does not load, `logs caddy` mentions the ACME challenge**: port 80
  or 443 is not open in the VM's network security group, or the DNS label is
  not set. Both must be right before Caddy can get a certificate.
- **A run ends with the worker restarting**: it ran out of memory. Check
  `free -h` that the swap is on and keep the worker at one issue at a time. A
  larger EMBED_MODEL needs more memory than the default.
- **Webhook deliveries fail**: on GitHub, the repository's **Settings →
  Webhooks → Recent deliveries** shows the reason. 401 means the secret in
  `.env` changed after the hook was made: press **Reconnect webhook**.
- **Sandbox**: the server override leaves `USE_SANDBOX=false`, so test code
  runs inside the worker container. Add only repositories you trust. To turn
  the sandbox on, see `docs/sandbox.md`; it needs more memory.
