# Cross-bucket Iceberg join on VAST, through Apache Polaris and STS

A `docker compose` demo in which **one** Apache Polaris catalog spans **two**
VAST S3 buckets, vends temporary scoped credentials for each table through
VAST's native **STS `AssumeRole`**, and a Spark job joins across the bucket
boundary. A write-privileged `loader` principal fills the tables; a read-only
`analyst` principal runs the join and is refused when it tries to write.

The Spark SQL names no bucket:

```sql
SELECT c.region, o.order_id, o.total, s.carrier, s.status
FROM   sales.orders o
JOIN   sales.customers c ON c.customer_id = o.customer_id
JOIN   ops.shipments s   ON s.order_id = o.order_id
```

`sales.*` resolves to one bucket and `ops.*` to the other. Spark holds a
different temporary credential for each of the three tables and treats the
bucket boundary as nothing at all.

**Start here: [runbook.md](runbook.md)** for the ordered procedure, and the
[measured results](#what-the-testing-showed) below for what it proved.

## Architecture

| Stack | Runs | Compose file |
|---|---|---|
| `postgres/` | Polaris's metadata store (`postgres:17-bookworm`) | [postgres/docker-compose.yml](postgres/docker-compose.yml) |
| `polaris/` | Polaris 1.7.0, plus two one-shot sidecars: schema bootstrap, then catalog/namespace/table/principal/grant setup | [polaris/docker-compose.yml](polaris/docker-compose.yml) |
| `jupyter/` | Jupyter with Spark 3.5.3 and the Iceberg runtime, for both the notebook and `spark-submit` | [jupyter/docker-compose.yml](jupyter/docker-compose.yml) |

`vms/` is not a stack. It provisions and verifies the VAST side: two buckets,
one identity policy spanning both, the AIM Role, the signer user and the STS
certificate.

All three stacks attach to one external network, `xbucket_net`. Ports are
offset from the sister [sts](https://github.com/bryan-whitmore/sts-pyspark-polaris)
demo so both run on one host: `5434` (Postgres), `8281`/`8282`/`5006`
(Polaris REST+management / health / debug), `8890` (Jupyter, token
`xbucket`), `4044`-`4045` (Spark UIs).

## Identities

| Principal | Layer | May do |
|---|---|---|
| `polaris-xbucket-sts` | VAST User | Nothing but `sts:AssumeRole`. It holds no identity policy. Its permanent key is what Polaris signs `AssumeRole` with, and Spark never sees it. |
| `polaris-demo` | VAST AIM Role | Object read/write under `<bucket>/tables/*` on **both** buckets, plus `ListBucket`/`GetBucketLocation`. This is what Polaris vends. |
| `loader` | Polaris principal | `TABLE_FULL_METADATA`, `TABLE_READ_DATA`, `TABLE_WRITE_DATA` on all three tables. Loads the sample rows, then is never used again. |
| `analyst` | Polaris principal | `TABLE_FULL_METADATA` and `TABLE_READ_DATA` only. Runs the join. |

## Running it

```bash
cd ~/bw/polaris-xbucket
./vms/provision.py && ./vms/fetch_sts_cert.sh && ./vms/verify_sts.sh
docker network create xbucket_net
(cd postgres && docker compose up -d)
(cd polaris  && docker compose up -d --build)
(cd jupyter  && docker compose up -d --build)

# Load, as the write-privileged principal
docker compose -f jupyter/docker-compose.yml exec -w /home/jovyan/jobs jupyter \
  /usr/local/spark/bin/spark-submit --master 'local[*]' load_sample_data.py

# Join, as the read-only principal
docker compose -f jupyter/docker-compose.yml exec -w /home/jovyan/jobs jupyter \
  /usr/local/spark/bin/spark-submit --master 'local[*]' xbucket_join.py
```

The notebook at http://localhost:8890/lab (token `xbucket`) runs the same
join, and adds the per-table credential inspection that only reads well cell
by cell. `jobs/xbucket_join.py` exits non-zero if either gate fails.

## What the testing showed

Validated end to end on 2026-12-03 against `selab-var-203` (VAST 5.4.6.0,
`main` VIPs `172.200.203.1`-`.6`).

**A single catalog spans two buckets through namespace locations.** Polaris
1.7.0 holds exactly one `storageConfigInfo` per catalog, so there is no
per-table storage configuration to set. `allowedLocations` accepts a list, and
a namespace created with an explicit `location` property inside that list
puts its tables there:

```
catalog xbucket  allowedLocations [s3://polaris-sales/tables, s3://polaris-ops/tables]
  namespace sales -> s3://polaris-sales/tables/sales
  namespace ops   -> s3://polaris-ops/tables/ops
```

`default-base-location` must itself be inside `allowedLocations`, so bucket A
appears in both fields. A namespace with no `location` lands in bucket A.

**Each vended credential is scoped to one table, not to the bucket or the
catalog.** Two `loadTable` calls in one session return two different temporary
access keys:

| Table | Credential prefix | Key |
|---|---|---|
| `sales.orders` | `s3://polaris-sales/tables/sales/orders` | `TEMPRMTXV8XR7OVT26UZ` |
| `ops.shipments` | `s3://polaris-ops/tables/ops/shipments` | `TEMPOBPYUXGGTAYQH725` |

Probed directly with the AWS CLI, the `loader`'s credential for
`ops.shipments` writes inside that table's prefix, is refused one level up at
`ops/`, and is refused in the other bucket. That is why two buckets need no
special handling in Spark: the credential lives in each table's own
`S3FileIO`, so there is nothing for a second bucket to collide with. The same
would **not** hold under Hadoop `S3A`, which keys credentials per bucket
through `fs.s3a.bucket.<name>.*`.

**A read-only grant is enforced by VAST, not by Polaris.** This is the result
that contradicts the grant model's shape. Polaris does not refuse a write at
`loadTable`: it vends the `analyst` a credential, with read-only encoded in
the session policy it sends to `AssumeRole`, and VAST honours that. So the
refusal arrives late, as `S3Exception: Access Denied (Status Code: 403)` on
`PutObject`, from inside the Spark write task, after the Parquet file has been
encoded. Confirmed by probing the vended credential directly: the `analyst`'s
key cannot `PutObject` even inside its own table prefix, while the `loader`'s
can.

Two consequences. A gate that expects Polaris's `ForbiddenException` passes
for the wrong reason or not at all, so both jobs accept either layer's
refusal and then re-count the table. And the storage layer really does carry
the read-only guarantee, which matters here because both principals share one
AIM Role.

**`ListBucket` is not in the vended session policy at all.** Even the
`loader`'s credential gets `AccessDenied` on `ListObjectsV2` inside its own
table prefix, while Iceberg reads and writes through it happily. Iceberg
addresses every object by exact key from the manifest and never lists, so
this is invisible to Spark. It also means an `aws s3 ls` spot check with a
vended credential reports a failure that does not exist.

**Vended credentials last an hour and refresh per table.** Each `loadTable`
response carries `s3.session-token-expires-at-ms` about 3460s out, matching
the role's `max_session_duration` of 3600, plus a
`client.refresh-credentials-endpoint` naming that one table. Iceberg 1.10.1
refreshes through it, so a query outliving the token is handled by the client
rather than by luck. A job long enough to exercise that refresh under load
has not been run here.

**Three `BatchScan` nodes, two buckets, one plan.** The physical plan shows
the join as an ordinary broadcast hash join. Nothing in it marks the bucket
boundary.

### Not covered

- **Executors.** Everything ran in `local[*]`. On a real cluster the vended
  credentials ride serialized to the executors; two sets have not made that
  trip here.
- **Two clusters.** Both buckets sit behind one S3 endpoint. `endpoint` and
  `stsEndpoint` are per storage config, so two clusters would need two
  catalogs and a cross-catalog join.
- **Credential refresh under a long shuffle.** See above.

## Design notes

### Why the role may already exist

`vms/provision.py` creates the buckets, the identity policy and the signer
user, and it will create the AIM Role too where the tenant allows it. On a
tenant with replication streams configured, VMS refuses:

```
400 Cannot create an IAM Role for this tenant as it has replications configured.
```

That is the state of `selab-var-203`'s `default` tenant, so this demo points
`VAST_ROLE_ARN` at the existing `polaris-demo` role and **adds** its policy
alongside whatever that role already carries. Both the policy attachment and
the Trust Policy merge are additive, because replacing either would silently
revoke another stack's access and surface as an unrelated `AccessDenied`
somewhere else. Two consequences worth stating plainly: the vended credential
also reaches the other demo's prefix, and re-running the other demo's
`provision.py` detaches this one's policy, since that script still writes the
list rather than merging it.

A role of this demo's own is the better arrangement wherever the tenant
permits it. Point `VAST_ROLE_ARN` at a name that does not exist yet and
`provision.py` creates it.

### Why the root credential lives in `polaris/.env`

`docker compose` interpolates `${...}` only from the project's own `.env`
file. A service-level `env_file` is handed to the container and is invisible
to interpolation, so a root secret kept only in `.env.secrets` leaves
`command:` holding the literal fallback. The bootstrap step then creates the
realm with one secret while the setup sidecar authenticates with another, and
the only symptom is a `401`.

### Why both compose project names are explicit

Compose derives the project name from the directory. `postgres/`, `polaris/`
and `jupyter/` are also the sister demo's directory names, so `docker compose
up` in this repo adopted and recreated **that** stack's containers. Every
compose file here sets `name: xbucket`.

### Why Scala 2.12 here and 2.13 in the sister demo

This demo reads Iceberg only, so the prebuilt `pyspark-notebook:spark-3.5.3`
image is the right base and the Iceberg artifacts are its `_2.12` builds. The
sister demo installs Spark by hand at Scala 2.13 because VAST's Spark DB
connector releases are 2.13 only. Nothing here loads that connector.

### Why a separate loader principal

Load privilege and query privilege are different jobs. Keeping them on
different principals makes the join demonstrate that it needs no write
privilege on either bucket, and turns the `analyst`'s write attempt into a
real gate rather than a comment.

### Why STS goes through a hostname

VAST's cert on the STS port has no SAN covering the CNode VIP. Trusting the
leaf cert fixes chain validation, but the AWS SDK separately checks hostname
against SAN and Polaris exposes no flag to disable it. `polaris/docker-compose.yml`
maps `sts.vastdata.com` to the real VIP with a container-local `extra_hosts`
entry, matching the cert's `*.vastdata.com` wildcard. It is not real DNS and
nothing on the cluster is modified. The cert is imported into the JVM
truststore with `keytool`, because `update-ca-trust` discards non-CA leaf
certs.

### Why the 6-field role ARN

Polaris 1.7.0 hardcodes a six-field ARN regex and rejects VAST's five-field
form (`arn:vast::<tenant>:role/<name>`) with "Invalid role ARN format"
(apache/polaris#5099, open upstream). Use `arn:vast:iam::<tenant>:role/<name>`
everywhere, even though a raw CLI `AssumeRole` accepts either. STS also
requires HTTPS on 443 on this cluster: plain HTTP:80 returns `AccessDenied` on
`AssumeRole` regardless of policy, while the S3 data path is happy on HTTP:80.

### Why Postgres rather than Polaris's default store

Polaris's in-memory persistence loses the catalog on restart, which would
hide misconfiguration behind a fresh bootstrap. The `relational-jdbc` backend
makes persistence verifiable: restart the `polaris` container alone and the
catalog survives.

## Tests

```bash
pytest tests/
```

Eleven unit tests over the pure logic: the identity policy builder, the Trust
Policy merge (including that it never narrows a `Principal: "*"` role), and
that `Join.ipynb` still agrees with its generator. Cluster behaviour is
probed interactively instead, per the reasoning in `runbook.md`.

## License

MIT. See [LICENSE](LICENSE).
