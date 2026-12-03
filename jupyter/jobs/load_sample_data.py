#!/usr/bin/env python3
"""Load the sample rows, as the write-privileged loader principal.

Run from /home/jovyan/jobs so the driver picks up xbucket_session:

    /usr/local/spark/bin/spark-submit load_sample_data.py

The loader holds TABLE_WRITE_DATA on all three tables and nothing else. It
is a separate principal from the analyst that runs the join, so the join
demonstrably needs no write privilege on either bucket.
"""

from xbucket_session import build_session

ORDERS = [
    (100, 1, 42.50, '2026-11-02'),
    (101, 2, 17.00, '2026-11-03'),
    (102, 1, 320.75, '2026-11-04'),
    (103, 3, 88.20, '2026-11-05'),
    (104, 2, 12.99, '2026-11-06'),
]

CUSTOMERS = [
    (1, 'Northwind Trading', 'emea'),
    (2, 'Contoso Logistics', 'amer'),
    (3, 'Fabrikam Retail', 'apac'),
]

SHIPMENTS = [
    (9001, 100, 'UPS', 'delivered'),
    (9002, 101, 'FedEx', 'in_transit'),
    (9003, 102, 'DHL', 'delivered'),
    (9004, 102, 'DHL', 'returned'),
    (9005, 104, 'UPS', 'in_transit'),
]


def main():
    spark = build_session('loader', app_name='xbucket-load')
    try:
        # Each INSERT writes into whichever bucket its namespace resolves to.
        # The SQL says nothing about buckets; the catalog decides.
        spark.sql('DELETE FROM sales.orders')
        spark.sql('DELETE FROM sales.customers')
        spark.sql('DELETE FROM ops.shipments')

        spark.createDataFrame(ORDERS, 'order_id int, customer_id int, total double, placed_on string') \
            .selectExpr('order_id', 'customer_id', 'total', 'cast(placed_on as date) as placed_on') \
            .writeTo('sales.orders').append()
        spark.createDataFrame(CUSTOMERS, 'customer_id int, name string, region string') \
            .writeTo('sales.customers').append()
        spark.createDataFrame(SHIPMENTS, 'shipment_id int, order_id int, carrier string, status string') \
            .writeTo('ops.shipments').append()

        for table in ('sales.orders', 'sales.customers', 'ops.shipments'):
            count = spark.table(table).count()
            location = spark.sql(f'DESCRIBE TABLE EXTENDED {table}') \
                .filter("col_name = 'Location'").collect()[0]['data_type']
            print(f'{table:18} {count:3d} rows  {location}')
    finally:
        spark.stop()


if __name__ == '__main__':
    main()
