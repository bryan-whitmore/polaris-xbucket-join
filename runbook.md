# Cross-bucket Polaris join demo — Runbook

**Validated end to end on 2026-12-03** against `selab-var-203` (VAST 5.4.6.0,
`main` VIPs `172.200.203.1`-`.6`): both buckets, the two-location catalog, the
namespace-to-bucket mapping, the loader's writes into both buckets, the
three-table join across the bucket boundary, and both read-only gates.

A lab cluster rebuild invalidates the VAST side wholesale. Users, access keys,
AIM roles, identity policies, bucket contents and the STS TLS certificate all
go at once, and which one you notice first depends only on which layer you hit.
**Re-probe before debugging**: compare the cluster's `main` VIP range against
`polaris/.env`, then re-run `vms/provision.py` and `vms/fetch_sts_cert.sh`
rather than chasing the 403.

Tags: `[VMS]` against the VMS API, `[HOST]` shell or docker on this host,
`[JOB]` inside the Jupyter container.

## 0. Prerequisites

Every cluster-specific value lives in a gitignored file with a tracked
`*.example` template. Fill these in first.

| What | Value (this lab) | Lives in |
|---|---|---|
| Buckets | `polaris-sales`, `polaris-ops` | `polaris/.env` → `VAST_BUCKET_A`/`_B` |
| Table prefix | `tables` | `polaris/.env` → `VAST_BUCKET_PREFIX` |
| S3 endpoint | `http://172.200.203.1` | `polaris/.env` → `VAST_S3_ENDPOINT` |
| STS endpoint and VIP | `https://sts.vastdata.com:443` → `172.200.203.1` | `polaris/.env` → `VAST_STS_ENDPOINT` / `VAST_STS_IP` |
| View policy id, bucket owner | `3` (`s3_default_policy`), `whitmore` | `polaris/.env` → `VAST_VIEW_POLICY_ID` / `VAST_BUCKET_OWNER` |
| AIM Role ARN | `arn:vast:iam::default:role/polaris-demo` | `polaris/.env` → `VAST_ROLE_ARN` |
| Polaris root credential | generated | `polaris/.env` → `ROOT_CLIENT_ID`/`ROOT_CLIENT_SECRET` |
| Postgres password | generated | `postgres/.env.secrets` + `polaris/.env.secrets`, must match |
| VMS admin token | — | `vms/.vms.env` (read only by `provision.py`) |
| STS signer key | — | `polaris/.env.secrets` (written by step 1) |
| Principal credentials | — | `jupyter/creds/loader.env`, `analyst.env` (written by step 4) |
| STS leaf cert | — | `polaris/docker/vast-sts.pem` (fetched in step 2) |

```bash
cd ~/bw/polaris-xbucket
cp polaris/.env.example polaris/.env
cp polaris/.env.secrets.example polaris/.env.secrets
cp postgres/.env.secrets.example postgres/.env.secrets
cp vms/.vms.env.example vms/.vms.env
chmod 600 polaris/.env polaris/.env.secrets postgres/.env.secrets vms/.vms.env
openssl rand -hex 24   # ROOT_CLIENT_SECRET, into polaris/.env
openssl rand -hex 16   # POSTGRES_PASSWORD, into both .env.secrets files
```

The root credential belongs in `polaris/.env`, not `.env.secrets`. Compose
interpolates `${...}` only from the project's own `.env`, so a root secret
kept anywhere else leaves the bootstrap `command:` holding its literal
fallback. The realm is then created with a different secret than the setup
sidecar authenticates with, and the only symptom is a `401` with no further
detail.

## 1. `[VMS]` Provision the VAST side

```bash
./vms/provision.py --dry-run     # report what would change
./vms/provision.py
```

Creates, idempotently: both buckets as Views on the S3 Native view policy, one
identity policy whose `Resource` list spans both buckets, the signer user, and
the AIM Role carrying that policy with a Trust Policy naming the signer. It
checks the view policy's flavor first and refuses anything but `S3_NATIVE`,
because AIM Roles and `AssumeRole` require it.

Five things about the VMS API this script exists to encode:

1. **The role's identity-policy attachment writes as `s3_policies` and reads
   back as `s3_policies_ids`.** Sending `s3_policies_ids` on `POST` or `PATCH
   iamroles/` returns 200 and is silently ignored, leaving a role with no
   identity policy. That fails later as an `AccessDenied` on every vended
   credential, nowhere near the cause. Check `s3_policies_ids` on a `GET`.
2. **Identity-policy `Resource` entries are bare bucket and prefix strings**
   (`polaris-ops/tables/*`), not ARNs.
3. **The Trust Policy can name its principal.** `{"Principal": {"User":
   ["polaris-xbucket-sts"]}}` is enough, and the assuming user needs no
   identity policy of its own. VAST's documented example uses `Principal: "*"`,
   far broader than this needs.
4. **A tenant with replication streams refuses new AIM Roles**: `400 Cannot
   create an IAM Role for this tenant as it has replications configured.`
   That is `selab-var-203`'s `default` tenant today, so `VAST_ROLE_ARN` points
   at the existing `polaris-demo` role. Both the policy attachment and the
   Trust Policy merge are additive for exactly this reason, and `provision.py`
   prints the resulting policy-id list.
5. **The bucket owner stays a user.** Vended credentials work against a bucket
   the role does not own, and leaving ownership alone avoids disturbing other
   work.

Then refresh the certificate, which a cluster rebuild replaces:

```bash
./vms/fetch_sts_cert.sh
```

## 2. `[HOST]` Pass/fail: AssumeRole against both buckets

```bash
./vms/verify_sts.sh
```

Assumes the role with the signer key, then with the returned temporary
credentials lists, puts, gets and deletes under `tables/` in **each** bucket
and checks that the same credentials are refused outside that prefix in each.
All eleven lines must read `PASS`.

Run this before configuring Polaris. A role that reaches one bucket and not
the other otherwise surfaces as a mid-query S3 error much later, and there is
no value in debugging catalog configuration against a broken role.

If `AssumeRole` itself fails, check that the signer named in
`polaris/.env.secrets` is the one in the role's Trust Policy. If `AssumeRole`
passes but the S3 calls do not, the role almost certainly has no identity
policy attached: see point 1 above.

## 3. `[HOST]` Start Postgres

```bash
docker network create xbucket_net
(cd postgres && docker compose up -d)
```

Every compose file in this repo sets `name: xbucket`. Without it Compose
derives the project from the directory, and `postgres/`, `polaris/` and
`jupyter/` are also the sister sts demo's directory names: `docker compose up`
then adopts and recreates that stack's containers. That happened here and
removed the running `sts-postgres`. Its volume survived, so
`(cd ~/bw/sts/postgres && docker compose up -d)` restored it, but do not
repeat the lesson.

## 4. `[HOST]` Start Polaris and build the catalog

```bash
(cd polaris && docker compose up -d --build)
docker logs xb-polaris-setup
```

Three services run in order: `polaris-bootstrap` creates the realm and its
root principal, `polaris` serves, and `polaris-setup` builds everything else.
The last lines of the setup log must read `Cross-bucket join demo setup
complete`, and `jupyter/creds/` must then hold `loader.env` and
`analyst.env`.

`polaris-setup` creates the catalog with both locations:

```json
"allowedLocations": ["s3://polaris-sales/tables", "s3://polaris-ops/tables"],
"roleArn": "arn:vast:iam::default:role/polaris-demo"
```

then one namespace per bucket, each with an explicit `location` property
inside that list. The namespace is what carries the bucket. There is no
per-table storage configuration in Polaris 1.7.0, so this mapping is the whole
mechanism, and a namespace created without a `location` silently lands in
`default-base-location`, which is bucket A.

Tables are pre-created empty by the root principal, because Polaris requires a
table to exist before it can be the target of a table-scoped grant.

Each granted table needs more than one privilege. `TABLE_FULL_METADATA` alone
permits a plain metadata load, but a load carrying `X-Iceberg-Access-Delegation:
vended-credentials` 403s until `TABLE_READ_DATA` is granted too. The loader
also gets `TABLE_WRITE_DATA`; the analyst never does. `NAMESPACE_LIST` and
`TABLE_LIST` have no per-namespace grant target and are only grantable
catalog-wide, which Spark's `SHOW NAMESPACES` needs. Names leak; every load is
still gated per table.

## 5. `[HOST]` Start Jupyter

```bash
(cd jupyter && docker compose up -d --build)
```

The image is `pyspark-notebook:spark-3.5.3` plus the Iceberg `_2.12` runtime
and AWS bundle. `iceberg-aws-bundle` is the jar that actually consumes the
vended credentials; without it the catalog loads and every read fails.

## 6. `[JOB]` Load the sample data

```bash
docker exec -w /home/jovyan/jobs xb-jupyter \
  /usr/local/spark/bin/spark-submit --master 'local[*]' load_sample_data.py
```

Expect three lines reporting row counts and locations, with `ops.shipments`
in the second bucket:

```
sales.orders         5 rows  s3://polaris-sales/tables/sales/orders
sales.customers      3 rows  s3://polaris-sales/tables/sales/customers
ops.shipments        5 rows  s3://polaris-ops/tables/ops/shipments
```

This runs as `loader`. The INSERTs say nothing about buckets; the catalog
decides where each one lands.

## 7. `[JOB]` Run the join

```bash
docker exec -w /home/jovyan/jobs xb-jupyter \
  /usr/local/spark/bin/spark-submit --master 'local[*]' xbucket_join.py
echo $?    # 0 only if the join returned rows and the write was refused
```

Check the exit status directly, not through a pipe. `spark-submit ... | tail`
reports `tail`'s status and will read as success over a failed job.

Expect the three table locations, five joined rows, a physical plan with three
`BatchScan` nodes across both buckets, and two gates:

```
PASS: analyst write to ops.shipments refused by VAST S3 (403 on PutObject)
PASS: ops.shipments still holds 5 rows
```

The refusal arrives from VAST, not from Polaris. Polaris vends the analyst a
credential whose session policy is read-only and VAST enforces it, so the
error is a 403 on `PutObject` from inside the write task, after the Parquet
file has been encoded. A gate written to expect Polaris's `ForbiddenException`
never fires. Both jobs accept either layer's refusal and then re-count the
table, because a refusal that still wrote rows is not a refusal.

An `S3FileIO: Failed to delete object` warning follows the refused write. The
credential has no delete right either, so Iceberg's cleanup of a file that was
never written also fails. Nothing is left behind: confirmed by listing the
data prefix with the role's own credentials afterwards.

## 8. `[HOST]` Run the notebook

Open http://localhost:8890/lab, token `xbucket`, and run
`notebooks/Join.ipynb` top to bottom. It performs the same join and adds the
per-table credential inspection: two different `TEMP...` access keys, each
scoped to one table's prefix in its own bucket, each with its own refresh
endpoint and roughly 3460 seconds of life.

`Join.ipynb` is generated. Edit `notebooks/gen_join_notebook.py` and re-run
it; `pytest tests/` fails if the two disagree.

To execute it headlessly, source the Spark hook first. `pyspark` is reached
through `PYTHONPATH`, which the image sets from
`before-notebook.d/10spark-config.sh` at server start and which a plain
`docker exec` therefore does not have:

```bash
docker exec xb-jupyter bash -lc \
  'source /usr/local/bin/before-notebook.d/10spark-config.sh && \
   cd /home/jovyan/notebooks && \
   jupyter nbconvert --to notebook --execute --output /tmp/Join.executed.ipynb Join.ipynb'
```

## Teardown

```bash
(cd jupyter  && docker compose down)
(cd polaris  && docker compose down)
(cd postgres && docker compose down)     # add -v to drop the catalog database
docker network rm xbucket_net
```

The VAST side outlives the containers. To remove it, detach policy
`polaris-xbucket-pol` from the role, delete the policy and the signer user,
and delete both Views. Leave the `polaris-demo` role alone: the sister demo
still uses it.

## Known open items

- **The AIM Role is shared with the sister sts demo.** Its vended credentials
  therefore also reach `whitmore/polaris_demo/*`, and re-running that demo's
  `vms/provision.py` detaches this demo's policy, because that script writes
  the policy list rather than merging it. A dedicated role is the right fix
  and needs a tenant without replication streams configured.
- **Everything ran in `local[*]`.** The vended credentials have not been
  serialized out to real executors.
- **Credential refresh under load is untested.** The mechanism is present
  (`client.refresh-credentials-endpoint` per table, roughly one hour of life)
  but no job here runs long enough to exercise it.
- **`endpoint` and `stsEndpoint` are a single VIP.** Spreading across all
  CNode VIPs needs a hostname plus DNS, since Polaris takes one endpoint
  string where the VAST DB connector and Trino take a list.
- **The STS cert is baked into the Polaris image.** Re-fetch it and rebuild
  whenever VAST serves a different one, which a cluster rebuild always does.
