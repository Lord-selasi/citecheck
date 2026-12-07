# AWS setup runbook (prototype)

For the owner to run, step by step. Region **eu-west-2 (London)** throughout. Nothing here
is run by Claude Code. Spec references: SPEC §2, §9.5, §16.

**Rules while doing this**

- Never paste access keys, passwords or secret values into chat, tickets or Git.
- Generate secrets with the commands shown. They go straight into Secrets Manager.
- Each step says what it costs, roughly. Prices change; check the AWS pricing pages.
- Tick each box as you go. Note anything that fails and tell Claude Code.

Placeholders used below: `ACCOUNT_ID` (12 digits), `APP_BUCKET` (e.g. `citecheck-prod-app-<random>`),
`AUDIT_BUCKET` (e.g. `citecheck-prod-audit-<random>`). Bucket names are global, so add a random suffix.

---

## 0. Account basics (once)

- [ ] Root user has MFA. Root is then put away and not used again.
- [ ] An admin identity for you: IAM Identity Center user (preferred) or an IAM user with
      MFA. Use it for everything below.
- [ ] AWS CLI v2 installed on your computer; `aws configure sso` (or a profile) for that admin.
- [ ] Console region selector set to **Europe (London) eu-west-2**.

## 1. Budget with a spend-cap action (do this first)

Cost: free (the first two action-enabled budgets are free).

1. IAM → Policies → Create policy → JSON → paste `infra/aws/budget-deny-policy.json`.
   Name it `citecheck-spend-cap-deny`. It denies Bedrock, Textract and Transcribe.
2. Billing → Budgets → Create budget → Cost budget, monthly, amount = **your cap** (USD).
3. Alerts: email at 50%, 80% and 100% of actual cost, and at 100% of forecast.
4. Add an action at 100% of actual: "Apply IAM policy" → `citecheck-spend-cap-deny` → target
   the role `citecheck-ec2` (created in step 7; come back and add the action then).
   Choose "Automatically run".
5. CLAUDE.md asks Claude Code to stop and ask before anything expected to cost more than
   USD 20 in a day. A **daily** budget at USD 20 with an email alert backs that up.

## 2. KMS key

Cost: about USD 1 per month per key.

- [ ] KMS → Create key → Symmetric, encrypt/decrypt. Alias `alias/citecheck-prod`.
- [ ] Key administrators: your admin identity. Key users: added in step 7 (the instance role).

## 3. Network

Cost: VPC and subnets are free. **Do not create a NAT gateway** (about USD 35/month); it is
not needed. The EC2 host sits in a public subnet behind a strict security group, and RDS
sits in private subnets.

- [ ] VPC → "Create VPC" → "VPC and more": name `citecheck`, 2 AZs, **2 public + 2 private
      subnets**, NAT gateways **None**, VPC endpoints: **S3 gateway** (free).
- [ ] Security group `citecheck-ec2`: inbound 443 and 80 from `0.0.0.0/0`. **No port 22**
      (we use Session Manager, below). Outbound all.
- [ ] Security group `citecheck-rds`: inbound 5432 **from security group `citecheck-ec2` only**.
- [ ] RDS → Subnet groups → create `citecheck-private` with the two private subnets.

## 4. S3 buckets

Cost: pennies at prototype volume (a few GB).

Two buckets, because S3 Object Lock applies to a whole bucket, not a prefix:

| Bucket | Holds | Settings |
| --- | --- | --- |
| `APP_BUCKET` | `originals/`, `pages/`, `offline/`, `quarantine/` | Block all public access, versioning on, default encryption SSE-KMS with `alias/citecheck-prod`, bucket key on |
| `AUDIT_BUCKET` | `audit-checkpoints/`, `backups/` | As above **plus Object Lock enabled at creation** (it cannot be added later) |

- [ ] Create both buckets with the settings above.
- [ ] On `AUDIT_BUCKET`: Properties → Object Lock → default retention **Compliance**, period
      per SPEC §10 (7 years = 2557 days). **Warning:** compliance mode cannot be shortened
      or removed by anyone, including root, and the objects cannot be deleted until it
      expires. If you want to try it first, use **Governance** mode for a week, then switch.
- [ ] Bucket policy on both (replace the name), refusing non-TLS access:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "DenyInsecureTransport",
    "Effect": "Deny",
    "Principal": "*",
    "Action": "s3:*",
    "Resource": ["arn:aws:s3:::BUCKET", "arn:aws:s3:::BUCKET/*"],
    "Condition": { "Bool": { "aws:SecureTransport": "false" } }
  }]
}
```

## 5. RDS PostgreSQL 16

Cost: `db.t4g.small` single-AZ with 20 GB gp3 is roughly USD 30–35/month. Multi-AZ doubles it;
not needed for the prototype.

- [ ] Parameter group `citecheck-pg16` (family postgres16): set `rds.force_ssl = 1`.
- [ ] Create database: Standard create → PostgreSQL **16.x** (latest 16 minor) →
      `db.t4g.small` → storage 20 GB gp3, autoscaling max 100 GB → **Encryption on**
      (KMS key `alias/citecheck-prod` or the AWS default) → subnet group `citecheck-private`
      → **Public access: No** → security group `citecheck-rds` → parameter group
      `citecheck-pg16` → backups **7 days** → **deletion protection on** → master username
      `citecheck_admin`, password "Manage in AWS Secrets Manager".
- [ ] Note the endpoint hostname (`RDS_HOST`).
- [ ] Download the RDS CA bundle on the EC2 host later (step 8) for `verify-full` TLS.

Roles and databases (run in step 8 from the EC2 host, as `citecheck_admin`, via `psql`).
Generate the three passwords first (step 6) and paste them from the secret into the session:

```sql
CREATE ROLE app_owner LOGIN PASSWORD '...' NOBYPASSRLS;
CREATE ROLE app_rw    LOGIN PASSWORD '...' NOBYPASSRLS;
CREATE ROLE keycloak  LOGIN PASSWORD '...' NOBYPASSRLS;
-- PostgreSQL 16 on RDS: the admin must be a member to create a database owned by a role.
GRANT app_owner TO citecheck_admin;
GRANT keycloak  TO citecheck_admin;
CREATE DATABASE citecheck OWNER app_owner;
CREATE DATABASE keycloak  OWNER keycloak;
REVOKE ALL ON DATABASE citecheck FROM PUBLIC;
REVOKE ALL ON DATABASE keycloak  FROM PUBLIC;
GRANT CONNECT ON DATABASE citecheck TO app_rw;
\c citecheck
CREATE EXTENSION IF NOT EXISTS vector;   -- check: SELECT extversion FROM pg_extension WHERE extname='vector';
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
```

Then `make migrate` (step 8) creates the schemas, grants and RLS as `app_owner`.

## 6. Secrets Manager

Cost: about USD 0.40 per secret per month.

Create these secrets (names exactly as shown; the instance role can read only `citecheck/prod/*`).
Generate values on your computer and pipe them in, so they are never displayed or saved:

```bash
R=eu-west-2
gen() { openssl rand -hex 24; }
aws secretsmanager create-secret --region $R --name citecheck/prod/app \
  --kms-key-id alias/citecheck-prod \
  --secret-string "$(jq -n \
     --arg a "$(gen)" --arg b "$(gen)" --arg c "$(gen)" --arg d "$(gen)" --arg e "$(gen)" \
     '{APP_OWNER_PASSWORD:$a, APP_RW_PASSWORD:$b, KEYCLOAK_DB_PASSWORD:$c,
       REDIS_PASSWORD:$d, KC_BOOTSTRAP_ADMIN_PASSWORD:$e, KC_BOOTSTRAP_ADMIN_USERNAME:"admin"}')"

# Field-encryption data key for question_original_enc (SPEC §5.4): 32 random bytes.
aws secretsmanager create-secret --region $R --name citecheck/prod/field-key \
  --kms-key-id alias/citecheck-prod --secret-string "$(openssl rand -base64 32)"

# Audit checkpoint signing key (Ed25519, SPEC §5.5). Generated in memory, never on disk.
aws secretsmanager create-secret --region $R --name citecheck/prod/audit-signing-key \
  --kms-key-id alias/citecheck-prod \
  --secret-string "$(openssl genpkey -algorithm ed25519 2>/dev/null)"
```

- [ ] `citecheck/prod/app`, `citecheck/prod/field-key`, `citecheck/prod/audit-signing-key` exist.
- [ ] To read a password for the `psql` session in step 5, use
      `aws secretsmanager get-secret-value ... | jq -r .SecretString | jq -r .APP_RW_PASSWORD`
      on the EC2 host only, and clear your terminal afterwards.

## 7. EC2 host and instance role

Cost: `m7i.xlarge` (4 vCPU, 16 GB RAM) is roughly USD 150–170/month on demand in London;
`t3.xlarge` is roughly USD 130/month. The models service runs BGE-M3 and the reranker on
CPU and needs the RAM. M2 measures rerank latency and reports if the size is wrong
(SPEC §7.4). 100 GB gp3 EBS is about USD 10/month. Elastic IP is free while attached.

Instance role `citecheck-ec2`:
- [ ] IAM → Roles → Create role → EC2. Attach AWS managed `AmazonSSMManagedInstanceCore`
      (Session Manager, no SSH) and `CloudWatchAgentServerPolicy`.
- [ ] Add an inline policy from `infra/aws/iam-instance-policy.json`, after replacing
      `REPLACE_*` (account id, bucket names, KMS key id, Bedrock model ARN from the M0 check).
- [ ] KMS key (step 2): add `citecheck-ec2` as a key user.
- [ ] Return to step 1 and attach the budget action to this role.

Instance:
- [ ] Launch: **Ubuntu Server 24.04 LTS** (x86_64) → `m7i.xlarge` → **no key pair** →
      VPC `citecheck`, a **public** subnet, auto-assign public IP, security group
      `citecheck-ec2` → storage 100 GB gp3 **Encrypted** (KMS `alias/citecheck-prod`) →
      Advanced: IAM instance profile `citecheck-ec2`, **Metadata version: V2 only**,
      metadata hop limit **2** (containers need it for the role).
- [ ] Allocate an Elastic IP and associate it.
- [ ] Connect: EC2 → Instance → Connect → **Session Manager**.

## 8. Host software and first deploy

On the instance (Session Manager shell):

```bash
sudo apt-get update && sudo apt-get -y upgrade
sudo apt-get -y install ca-certificates curl git jq postgresql-client unzip make
# Docker Engine + Compose plugin: follow docs.docker.com/engine/install/ubuntu/ (apt repo).
# AWS CLI v2: follow docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
sudo mkdir -p /opt/citecheck /etc/citecheck
# Read-only deploy key for the private GitHub repo, then:
sudo git clone git@github.com:<you>/citecheck.git /opt/citecheck
# RDS CA bundle for verify-full TLS
sudo curl -fsSo /etc/citecheck/rds-ca.pem https://truststore.pki.rds.amazonaws.com/eu-west-2/eu-west-2-bundle.pem
```

Non-secret settings, root-only (`/etc/citecheck/settings.env`, mode 600):

```
APP_ENV=prod
AWS_REGION=eu-west-2
RDS_HOST=<endpoint from step 5>
S3_BUCKET=<APP_BUCKET>
SITE_ADDRESS=<domain, once bought: see step 11>
ADMIN_ALLOWED_CIDRS=<your office/home IP>/32
LLM_MODEL_ID=<from the M0 Bedrock check>
LLM_REGION=eu-west-2
FIELD_KEY_SECRET_ID=citecheck/prod/field-key
AUDIT_SIGNING_SECRET_ID=citecheck/prod/audit-signing-key
```

Secrets into memory, then the database roles (step 5), then migrations and start:

```bash
sudo install -m 755 /opt/citecheck/infra/aws/fetch-secrets.sh /usr/local/bin/citecheck-fetch-secrets
sudo citecheck-fetch-secrets            # writes /run/citecheck/secrets.env (tmpfs)
# step 5 SQL here, with psql "host=$RDS_HOST dbname=postgres user=citecheck_admin sslmode=verify-full sslrootcert=/etc/citecheck/rds-ca.pem"
cd /opt/citecheck
sudo docker compose --env-file /run/citecheck/secrets.env -f infra/docker-compose.prod.yml run --rm api alembic upgrade head
sudo docker compose --env-file /run/citecheck/secrets.env -f infra/docker-compose.prod.yml up -d --build
```

- [ ] A systemd unit runs `citecheck-fetch-secrets` then `docker compose ... up -d` at boot
      (Claude Code will add it with `make deploy`, SPEC §16).

## 9. CloudWatch

- [ ] Log group `/citecheck/app`, retention **12 months** (SPEC §10, app logs).
- [ ] Install the CloudWatch agent on the host for memory and disk metrics.
- [ ] Alarms (SPEC §16): disk > 80%, RDS CPU > 80%. The 5xx-rate and latency alarms come with
      the metric filters in M5.

## 10. Feasibility checks for M0 (BUILD_PLAN M0 task 10)

These are recorded in `docs/DECISIONS.md`. The scripts are in `backend/scripts/`.

**a. Bedrock model.** Bedrock → Model access → request the model you choose, in **eu-west-2**.
Do not use a cross-region inference profile that can route outside Europe without written
approval in DECISIONS.md (SPEC §7.1). Then tell Claude Code the model ID; it runs
a one-call check through `app/llm/gateway.py` (one small test call, streaming structured output, no
police content).

**b. SMS to Ghana.** New accounts are in the **SMS sandbox**: you can only text numbers you
verify first, and the default monthly SMS spend limit is very low (USD 1).
- [ ] AWS End User Messaging SMS (Pinpoint SMS) console → Sandbox → add the three test
      numbers (MTN, Telecel, AT) and verify each with the code it receives.
- [ ] Check country rules for Ghana (+233): whether a registered sender ID is needed.
- [ ] Then run `backend/scripts/sns_check.py` (via `docker compose run --rm api python -m scripts.sns_check ...`) with the three numbers (passed on the command
      line, never saved). Record delivered / not delivered per network.
- [ ] Before real invitations: request production access (leave the sandbox) and raise the
      monthly spend limit via a support case.

**c. Domain.** Not bought yet (owner decision L). Until then: `localhost` locally, no passkeys
in production. **Stop before anything fixes the WebAuthn RP ID** (SPEC §9.1.6).

## 11. Domain (later, before M3)

- [ ] Buy the domain you will keep. Passkeys are bound to it; changing it later forces every
      officer to re-enrol.
- [ ] DNS A record → the Elastic IP. Set `SITE_ADDRESS` and `WEBAUTHN_RP_ID`, restart Caddy;
      it obtains a Let's Encrypt certificate automatically.

## Rough monthly cost (prototype, on demand, before Bedrock/Textract/Transcribe usage)

| Item | USD/month |
| --- | --- |
| EC2 m7i.xlarge + 100 GB gp3 | ~170 |
| RDS db.t4g.small + 20 GB | ~35 |
| S3, KMS, Secrets Manager, CloudWatch | ~10 |
| **Total fixed** | **~215** |

Usage-based on top: Bedrock tokens, Textract pages (ingestion only), Transcribe minutes, SMS.
The budget action in step 1 caps those.
