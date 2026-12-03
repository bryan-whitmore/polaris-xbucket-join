# Pinned, not :latest. Re-resolving the tag invalidates every layer below
# and can move the Python and Scala environment underneath a working demo.
#
# This demo reads Iceberg only, so the prebuilt Scala 2.12 image is the right
# base and the Iceberg artifacts below are the _2.12 builds to match. A
# session that also loaded VAST's Spark DB connector could not use this
# image: those releases are Scala 2.13 only, which is why the sister sts
# demo installs Spark by hand instead.
FROM quay.io/jupyter/pyspark-notebook:spark-3.5.3

USER root

# iceberg-spark-runtime carries the catalog and SQL extensions;
# iceberg-aws-bundle carries S3FileIO and the AWS SDK, which is what
# actually consumes the credentials Polaris vends.
ARG ICEBERG_VERSION=1.10.1
RUN cd /usr/local/spark/jars && \
    curl -fLO "https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-spark-runtime-3.5_2.12/${ICEBERG_VERSION}/iceberg-spark-runtime-3.5_2.12-${ICEBERG_VERSION}.jar" && \
    curl -fLO "https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-aws-bundle/${ICEBERG_VERSION}/iceberg-aws-bundle-${ICEBERG_VERSION}.jar"

# Spark's own log4j2 template defaults rootLogger to info, which buries the
# three lines this demo is about in pages of Spark and Hadoop chatter.
COPY log4j2.properties /usr/local/spark/conf/log4j2.properties

USER ${NB_UID}

RUN pip install --no-cache-dir python-dotenv
