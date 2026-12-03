"""Shared Spark session builder for the cross-bucket join demo.

One Iceberg REST catalog, two buckets. Nothing here names a bucket: the
catalog resolves each namespace to its own location, and Polaris vends a
separate set of temporary credentials per table load.
"""

import os

from dotenv import dotenv_values
from pyspark.sql import SparkSession

CREDS_DIR = os.environ.get('XBUCKET_CREDS', '/home/jovyan/creds')


def load_principal(name):
    """Read one principal's Polaris client credentials.

    Args:
        name: Principal name, matching a <name>.env written by the
            polaris-setup sidecar.

    Returns:
        A dict with POLARIS_CLIENT_ID, POLARIS_CLIENT_SECRET,
        POLARIS_CATALOG_NAME, POLARIS_REALM and POLARIS_URI.

    Raises:
        SystemExit: If the file is missing or still holds a placeholder.
    """
    path = os.path.join(CREDS_DIR, f'{name}.env')
    if not os.path.exists(path):
        raise SystemExit(f'{path} missing — the polaris-setup sidecar has not run')
    creds = dotenv_values(path)
    if not creds.get('POLARIS_CLIENT_ID'):
        raise SystemExit(f'{path} has no POLARIS_CLIENT_ID')
    return creds


def build_session(principal, app_name=None):
    """Build a Spark session authenticated to Polaris as one principal.

    Args:
        principal: Principal name to authenticate as.
        app_name: Spark application name. Defaults to xbucket-<principal>.

    Returns:
        A SparkSession whose default catalog is the cross-bucket catalog.
    """
    creds = load_principal(principal)
    catalog = creds['POLARIS_CATALOG_NAME']
    return (
        SparkSession.builder.appName(app_name or f'xbucket-{principal}')
        .config('spark.sql.extensions',
                'org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions')
        .config(f'spark.sql.catalog.{catalog}', 'org.apache.iceberg.spark.SparkCatalog')
        .config(f'spark.sql.catalog.{catalog}.type', 'rest')
        .config(f'spark.sql.catalog.{catalog}.uri', creds['POLARIS_URI'])
        .config(f'spark.sql.catalog.{catalog}.warehouse', catalog)
        .config(f'spark.sql.catalog.{catalog}.credential',
                f'{creds["POLARIS_CLIENT_ID"]}:{creds["POLARIS_CLIENT_SECRET"]}')
        .config(f'spark.sql.catalog.{catalog}.scope', 'PRINCIPAL_ROLE:ALL')
        # Without this header Polaris returns metadata only and Spark falls
        # back to whatever ambient AWS credentials it can find, which on this
        # cluster is nothing. The vended credentials arrive per table load,
        # inside each table's own FileIO properties.
        .config(f'spark.sql.catalog.{catalog}.header.X-Iceberg-Access-Delegation',
                'vended-credentials')
        .config('spark.sql.defaultCatalog', catalog)
        .getOrCreate()
    )
