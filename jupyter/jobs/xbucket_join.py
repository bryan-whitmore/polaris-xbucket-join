#!/usr/bin/env python3
"""Join two Iceberg tables that live in different VAST buckets.

Run from /home/jovyan/jobs so the driver picks up xbucket_session:

    /usr/local/spark/bin/spark-submit xbucket_join.py

Runs as the read-only analyst principal. Prints, in order:

  1. where each side of the join actually lives, from the catalog;
  2. the join result;
  3. the physical plan, to show both scans in one plan;
  4. the expected-fail write, which must be refused by Polaris.

Exit status is 0 only if the join returned rows and the write was refused.
"""

import sys

from py4j.protocol import Py4JJavaError
from pyspark.errors import AnalysisException

from xbucket_session import build_session

JOIN_SQL = """
SELECT c.region,
       o.order_id,
       o.total,
       s.carrier,
       s.status
FROM   sales.orders o
JOIN   sales.customers c ON c.customer_id = o.customer_id
JOIN   ops.shipments s   ON s.order_id = o.order_id
ORDER  BY o.order_id, s.shipment_id
"""

# A PASS requires a refusal that names its layer, not any exception. An
# expired token presents as a generic failure, and a gate that passes while
# the demo is broken is worse than no gate.
#
# Measured: a write without TABLE_WRITE_DATA is NOT refused by Polaris at
# loadTable. Polaris hands out a credential either way and encodes read-only
# in the session policy it sends to AssumeRole, which VAST honours. So the
# refusal arrives late, as a 403 on PutObject from inside the Spark write
# task, after the Parquet file has already been encoded. Either layer
# refusing is a pass; nothing else is.
DENIAL = ('Access Denied', 'ForbiddenException')


def table_locations(spark, tables):
    for table in tables:
        location = spark.sql(f'DESCRIBE TABLE EXTENDED {table}') \
            .filter("col_name = 'Location'").collect()[0]['data_type']
        print(f'  {table:18} {location}')


def main():
    spark = build_session('analyst', app_name='xbucket-join')
    rc = 0
    try:
        print('Table locations, as the catalog reports them:')
        table_locations(spark, ('sales.orders', 'sales.customers', 'ops.shipments'))

        rows = spark.sql(JOIN_SQL)
        rows.show(truncate=False)
        count = rows.count()
        print(f'join returned {count} rows')
        if count == 0:
            print('FAIL: the join returned nothing — run load_sample_data.py first')
            rc = 1

        # Both buckets appear as separate BatchScans in one plan. Neither
        # scan knows about the other's credentials.
        print(rows._jdf.queryExecution().executedPlan().toString())

        # The analyst holds TABLE_FULL_METADATA and TABLE_READ_DATA, never
        # TABLE_WRITE_DATA. The join above needed no write privilege on
        # either bucket, and this proves the grant actually bites.
        before = spark.table('ops.shipments').count()
        try:
            spark.sql("INSERT INTO ops.shipments VALUES (9999, 100, 'nope', 'nope')")
            print('FAIL: the read-only analyst was able to write to ops.shipments')
            rc = 1
        except (Py4JJavaError, AnalysisException) as e:
            if not any(marker in str(e) for marker in DENIAL):
                raise
            layer = 'Polaris' if 'ForbiddenException' in str(e) else 'VAST S3 (403 on PutObject)'
            print(f'PASS: analyst write to ops.shipments refused by {layer}')

        # The refusal has to have left the table alone, not half-written.
        after = spark.table('ops.shipments').count()
        if after != before:
            print(f'FAIL: ops.shipments went from {before} to {after} rows')
            rc = 1
        else:
            print(f'PASS: ops.shipments still holds {after} rows')
    finally:
        spark.stop()
    return rc


if __name__ == '__main__':
    sys.exit(main())
