#!/usr/bin/env python3
"""Generate Join.ipynb.

The notebook is the interactive view of jobs/xbucket_join.py: same catalog,
same join, plus the credential inspection that only makes sense cell by cell.
Generated rather than hand-edited so the prose and the code stay reviewable
in a diff.

Usage:
    python3 gen_join_notebook.py            # write Join.ipynb
    python3 gen_join_notebook.py --check    # exit 1 if Join.ipynb is stale
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'Join.ipynb')

CELLS = [
    ('md', """# Joining two Iceberg tables in different VAST buckets

One Polaris catalog spans both buckets. `sales.*` resolves to one bucket and
`ops.*` to the other, and Polaris vends a separate set of temporary S3
credentials for each table it hands out.

Run as `analyst`, a principal with `TABLE_READ_DATA` and no write grant
anywhere. Every cell below runs with that one identity.
"""),
    ('md', """## 1. What the catalog says about each table

Ask Polaris directly, before Spark is involved. The `X-Iceberg-Access-Delegation`
header is what turns a metadata load into a credential vend.
"""),
    ('code', """import json
import time

import requests
from dotenv import dotenv_values

creds = dotenv_values('/home/jovyan/creds/analyst.env')
CATALOG = creds['POLARIS_CATALOG_NAME']
POLARIS = 'http://polaris:8181'

TOKEN = requests.post(f'{POLARIS}/api/catalog/v1/oauth/tokens', data={
    'grant_type': 'client_credentials',
    'client_id': creds['POLARIS_CLIENT_ID'],
    'client_secret': creds['POLARIS_CLIENT_SECRET'],
    'scope': 'PRINCIPAL_ROLE:ALL',
}, timeout=30).json()['access_token']

HEADERS = {
    'Authorization': f'Bearer {TOKEN}',
    'X-Iceberg-Access-Delegation': 'vended-credentials',
}


def load_table(namespace, table):
    r = requests.get(
        f'{POLARIS}/api/catalog/v1/{CATALOG}/namespaces/{namespace}/tables/{table}',
        headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


for namespace, table in (('sales', 'orders'), ('ops', 'shipments')):
    d = load_table(namespace, table)
    cfg = d['config']
    ttl = int(int(cfg['s3.session-token-expires-at-ms']) / 1000 - time.time())
    print(f'{namespace}.{table}')
    print(f"  table location   {d['metadata']['location']}")
    print(f"  credential scope {d['storage-credentials'][0]['prefix']}")
    print(f"  access key       {cfg['s3.access-key-id']}")
    print(f"  expires in       {ttl}s")
    print(f"  refresh endpoint {cfg['client.refresh-credentials-endpoint']}")
"""),
    ('md', """Two different access keys, each scoped to one table's prefix in its own
bucket. Neither credential can reach the other table, and neither is the
permanent key Polaris signed `AssumeRole` with. Spark never sees that key.
"""),
    ('md', """## 2. One session, one catalog, two buckets

Nothing in the Spark configuration names a bucket.
"""),
    ('code', """import sys

sys.path.insert(0, '/home/jovyan/jobs')
from xbucket_session import build_session

spark = build_session('analyst', app_name='xbucket-join-notebook')
spark.sql('SHOW NAMESPACES').show()
"""),
    ('code', """rows = []
for table in ('sales.orders', 'sales.customers', 'ops.shipments'):
    location = spark.sql(f'DESCRIBE TABLE EXTENDED {table}') \\
        .filter("col_name = 'Location'").collect()[0]['data_type']
    rows.append((table, location))
spark.createDataFrame(rows, ['table', 'location']).show(truncate=False)
"""),
    ('md', """## 3. The join

Ordinary SQL. The catalog resolves each namespace to its bucket, and each
scan authenticates with its own vended credential.
"""),
    ('code', """joined = spark.sql('''
  SELECT c.region, o.order_id, o.total, s.carrier, s.status
  FROM   sales.orders o
  JOIN   sales.customers c ON c.customer_id = o.customer_id
  JOIN   ops.shipments s   ON s.order_id = o.order_id
  ORDER  BY o.order_id, s.shipment_id
''')
joined.show(truncate=False)
"""),
    ('md', """## 4. Both buckets in one physical plan

Three `BatchScan` nodes, two buckets, one plan. Spark treats the bucket
boundary as nothing at all: it is a property of each table's FileIO, not of
the query.
"""),
    ('code', """print(joined._jdf.queryExecution().executedPlan().toString())
"""),
    ('md', """## 5. The gate: a read-only principal must stay read-only

This is the cell that proves the grants bite. The analyst holds no
`TABLE_WRITE_DATA` on either bucket.

Measured behaviour, which is not what the grant model suggests: Polaris does
**not** refuse this at `loadTable`. It vends a credential whose session policy
is read-only, and the refusal arrives from VAST as a 403 on `PutObject`,
inside the Spark write task, after the Parquet file has been encoded. The
storage layer is doing the enforcing here, not the catalog.
"""),
    ('code', """from py4j.protocol import Py4JJavaError
from pyspark.errors import AnalysisException

DENIAL = ('Access Denied', 'ForbiddenException')

before = spark.table('ops.shipments').count()
try:
    spark.sql("INSERT INTO ops.shipments VALUES (9999, 100, 'nope', 'nope')")
    print('FAIL: the read-only analyst was able to write to ops.shipments')
except (Py4JJavaError, AnalysisException) as e:
    if not any(marker in str(e) for marker in DENIAL):
        raise  # a real breakage, not the authorization refusal we expect
    layer = 'Polaris' if 'ForbiddenException' in str(e) else 'VAST S3 (403 on PutObject)'
    print(f'PASS: write refused by {layer}')

after = spark.table('ops.shipments').count()
print(f'PASS: ops.shipments still holds {after} rows' if after == before
      else f'FAIL: ops.shipments went from {before} to {after} rows')
"""),
    ('md', """## 6. The same thing as a submitted job

The notebook is for reading the credentials. The job is the deliverable:

```
docker compose exec -w /home/jovyan/jobs jupyter \\
  /usr/local/spark/bin/spark-submit --master 'local[*]' xbucket_join.py
```

It prints the same locations, join, plan and gates, and exits non-zero if
either gate fails.
"""),
]


def build():
    cells = []
    for kind, source in CELLS:
        lines = source.splitlines(keepends=True)
        if kind == 'md':
            cells.append({'cell_type': 'markdown', 'metadata': {}, 'source': lines})
        else:
            cells.append({'cell_type': 'code', 'execution_count': None,
                          'metadata': {}, 'outputs': [], 'source': lines})
    return {
        'cells': cells,
        'metadata': {
            'kernelspec': {'display_name': 'Python 3 (ipykernel)',
                           'language': 'python', 'name': 'python3'},
            'language_info': {'name': 'python'},
        },
        'nbformat': 4,
        'nbformat_minor': 5,
    }


def main():
    wanted = json.dumps(build(), indent=1) + '\n'
    if '--check' in sys.argv:
        current = open(OUT).read() if os.path.exists(OUT) else ''
        if current != wanted:
            sys.exit(f'{OUT} is stale; re-run {os.path.basename(__file__)}')
        print(f'{OUT} agrees with its generator')
        return
    with open(OUT, 'w') as f:
        f.write(wanted)
    print(f'wrote {OUT}')


if __name__ == '__main__':
    main()
