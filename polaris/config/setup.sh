#!/bin/sh
# One-shot: build the catalog that spans two buckets, its namespaces and
# tables, and the two principals (loader, analyst) with their grants.
# Writes each principal's client credentials into /creds.
set -eu

fail() { echo "SETUP FAILED: $*" >&2; exit 1; }

API=http://polaris:8181
REALM="${POLARIS_REALM:-polaris_xbucket}"
CATALOG_NAME="${CATALOG_NAME:-xbucket}"
BASE_A="s3://${VAST_BUCKET_A}/${VAST_BUCKET_PREFIX}"
BASE_B="s3://${VAST_BUCKET_B}/${VAST_BUCKET_PREFIX}"

apk add --no-cache jq >/dev/null 2>&1 || fail "could not install jq"

TOKEN_RESPONSE=$(curl --fail-with-body -s -S -X POST "${API}/api/catalog/v1/oauth/tokens" \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  -d "grant_type=client_credentials&client_id=${ROOT_CLIENT_ID}&client_secret=${ROOT_CLIENT_SECRET}&scope=PRINCIPAL_ROLE:ALL") \
  || fail "Could not get root token"
TOKEN=$(echo "$TOKEN_RESPONSE" | jq -r '.access_token')
[ -n "$TOKEN" ] && [ "$TOKEN" != "null" ] || fail "Could not parse root access token: $TOKEN_RESPONSE"
echo "Obtained root access token"

AUTH="Authorization: Bearer ${TOKEN}"
RLM="Polaris-Realm: ${REALM}"
JSON="Content-Type: application/json"

# One catalog, one storage config, two allowedLocations. Polaris holds
# exactly one storageConfigInfo per catalog, so both buckets are vended by
# the same AIM Role; default-base-location must itself be inside
# allowedLocations, hence bucket A appearing in both fields.
echo "Creating catalog '${CATALOG_NAME}' spanning ${BASE_A} and ${BASE_B}..."
PAYLOAD=$(cat <<EOF
{
  "catalog": {
    "name": "${CATALOG_NAME}",
    "type": "INTERNAL",
    "readOnly": false,
    "properties": {
      "default-base-location": "${BASE_A}"
    },
    "storageConfigInfo": {
      "storageType": "S3",
      "roleArn": "${VAST_ROLE_ARN}",
      "region": "${VAST_S3_REGION}",
      "endpoint": "${VAST_S3_ENDPOINT}",
      "endpointInternal": "${VAST_S3_ENDPOINT}",
      "stsEndpoint": "${VAST_STS_ENDPOINT}",
      "pathStyleAccess": true,
      "allowedLocations": ["${BASE_A}", "${BASE_B}"]
    }
  }
}
EOF
)
curl --fail-with-body -s -S -X POST "${API}/api/management/v1/catalogs" \
  -H "$AUTH" -H "$JSON" -H "$RLM" -d "${PAYLOAD}" \
  || fail "Failed to create catalog"
echo "Catalog created"

# create_namespace <name> <location>
#
# The namespace carries the bucket. A namespace with no location property
# inherits default-base-location, which is bucket A; `ops` names bucket B
# explicitly, and Polaris validates that location against allowedLocations.
# This is the whole mechanism by which one catalog spans two buckets: there
# is no per-table storage config.
create_namespace() {
  nsname="$1"; loc="$2"
  curl --fail-with-body -s -S -X POST "${API}/api/catalog/v1/${CATALOG_NAME}/namespaces" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"namespace\": [\"${nsname}\"], \"properties\": {\"location\": \"${loc}\"}}" \
    || fail "Failed to create namespace ${nsname} at ${loc}"
  echo "  namespace ${nsname} -> ${loc}"
}

echo "Creating namespaces..."
create_namespace sales "${BASE_A}/sales"
create_namespace ops "${BASE_B}/ops"

# create_table <namespace> <name> <iceberg-schema-json>
# Polaris requires a table to exist before it can be the target of a
# table-scoped grant, so the root principal pre-creates them empty here. The
# loader principal only INSERTs; the analyst only SELECTs.
create_table() {
  nsname="$1"; tname="$2"; schema="$3"
  curl --fail-with-body -s -S -X POST "${API}/api/catalog/v1/${CATALOG_NAME}/namespaces/${nsname}/tables" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"name\": \"${tname}\", \"schema\": ${schema}}" \
    || fail "Failed to create table ${nsname}.${tname}"
  echo "  table ${nsname}.${tname}"
}

echo "Pre-creating tables..."
create_table sales orders '{"type":"struct","fields":[{"id":1,"name":"order_id","required":false,"type":"int"},{"id":2,"name":"customer_id","required":false,"type":"int"},{"id":3,"name":"total","required":false,"type":"double"},{"id":4,"name":"placed_on","required":false,"type":"date"}]}'
create_table sales customers '{"type":"struct","fields":[{"id":1,"name":"customer_id","required":false,"type":"int"},{"id":2,"name":"name","required":false,"type":"string"},{"id":3,"name":"region","required":false,"type":"string"}]}'
create_table ops shipments '{"type":"struct","fields":[{"id":1,"name":"shipment_id","required":false,"type":"int"},{"id":2,"name":"order_id","required":false,"type":"int"},{"id":3,"name":"carrier","required":false,"type":"string"},{"id":4,"name":"status","required":false,"type":"string"}]}'

create_principal() {
  name="$1"
  resp=$(curl --fail-with-body -s -S -X POST "${API}/api/management/v1/principals" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"principal\": {\"name\": \"${name}\", \"properties\": {}}}") \
    || fail "Failed to create principal ${name}"
  cid=$(echo "$resp" | jq -r '.credentials.clientId')
  csec=$(echo "$resp" | jq -r '.credentials.clientSecret')
  [ -n "$cid" ] && [ "$cid" != "null" ] || fail "Failed to parse credentials for ${name}: $resp"
  echo "${cid} ${csec}"
}

create_role() {
  curl --fail-with-body -s -S -X POST "${API}/api/management/v1/principal-roles" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"principalRole\": {\"name\": \"$1\", \"properties\": {}}}" \
    || fail "Failed to create principal role $1"
}

create_catalog_role() {
  curl --fail-with-body -s -S -X POST "${API}/api/management/v1/catalogs/${CATALOG_NAME}/catalog-roles" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"catalogRole\": {\"name\": \"$1\", \"properties\": {}}}" \
    || fail "Failed to create catalog role $1"
}

assign_principal_role() {
  curl --fail-with-body -s -S -X PUT "${API}/api/management/v1/principals/$1/principal-roles" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"principalRole\": {\"name\": \"$2\"}}" \
    || fail "Failed to assign $2 to $1"
}

assign_catalog_role() {
  curl --fail-with-body -s -S -X PUT "${API}/api/management/v1/principal-roles/$1/catalog-roles/${CATALOG_NAME}" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"catalogRole\": {\"name\": \"$2\"}}" \
    || fail "Failed to assign $2 to $1"
}

# grant_table <catalog_role> <namespace> <table> <privilege>...
#
# TABLE_FULL_METADATA alone covers a plain metadata load but not the
# vended-credentials load Spark actually performs: that 403s until
# TABLE_READ_DATA (read) or TABLE_WRITE_DATA (write) is also granted. The
# analyst therefore gets METADATA+READ and no WRITE, which is what makes the
# expected-fail cell a real gate.
grant_table() {
  crole="$1"; nsname="$2"; table="$3"; shift 3
  for privilege in "$@"; do
    curl --fail-with-body -s -S -X PUT \
      "${API}/api/management/v1/catalogs/${CATALOG_NAME}/catalog-roles/${crole}/grants" \
      -H "$AUTH" -H "$JSON" -H "$RLM" \
      -d "{\"type\": \"table\", \"privilege\": \"${privilege}\", \"namespace\": [\"${nsname}\"], \"tableName\": \"${table}\"}" \
      || fail "Failed to grant ${crole} ${privilege} on ${nsname}.${table}"
  done
}

# NAMESPACE_LIST and TABLE_LIST have no per-namespace or per-table grant
# target in Polaris 1.7.0 and are only grantable catalog-wide, but Spark's
# SHOW NAMESPACES / SHOW TABLES need them. Names leak; every load and write
# is still gated per table.
grant_catalog_wide() {
  curl --fail-with-body -s -S -X PUT \
    "${API}/api/management/v1/catalogs/${CATALOG_NAME}/catalog-roles/$1/grants" \
    -H "$AUTH" -H "$JSON" -H "$RLM" \
    -d "{\"type\": \"catalog\", \"privilege\": \"$2\"}" \
    || fail "Failed to grant $1 catalog-wide $2"
}

echo "Creating principals, roles and grants..."
create_role loader_role
create_role analyst_role
create_catalog_role loader_catalog_role
create_catalog_role analyst_catalog_role

LOADER_CREDS=$(create_principal loader)
LOADER_ID=$(echo "$LOADER_CREDS" | cut -d' ' -f1)
LOADER_SECRET=$(echo "$LOADER_CREDS" | cut -d' ' -f2)
ANALYST_CREDS=$(create_principal analyst)
ANALYST_ID=$(echo "$ANALYST_CREDS" | cut -d' ' -f1)
ANALYST_SECRET=$(echo "$ANALYST_CREDS" | cut -d' ' -f2)

assign_principal_role loader loader_role
assign_principal_role analyst analyst_role
assign_catalog_role loader_role loader_catalog_role
assign_catalog_role analyst_role analyst_catalog_role

# The loader writes the sample data into both buckets and reads nothing back
# that it did not write. The analyst runs the join and may only read.
grant_table loader_catalog_role sales orders TABLE_FULL_METADATA TABLE_READ_DATA TABLE_WRITE_DATA
grant_table loader_catalog_role sales customers TABLE_FULL_METADATA TABLE_READ_DATA TABLE_WRITE_DATA
grant_table loader_catalog_role ops shipments TABLE_FULL_METADATA TABLE_READ_DATA TABLE_WRITE_DATA

grant_table analyst_catalog_role sales orders TABLE_FULL_METADATA TABLE_READ_DATA
grant_table analyst_catalog_role sales customers TABLE_FULL_METADATA TABLE_READ_DATA
grant_table analyst_catalog_role ops shipments TABLE_FULL_METADATA TABLE_READ_DATA

for crole in loader_catalog_role analyst_catalog_role; do
  grant_catalog_wide "$crole" NAMESPACE_LIST
  grant_catalog_wide "$crole" TABLE_LIST
done

mkdir -p /creds
for principal in loader analyst; do
  if [ "$principal" = loader ]; then cid=$LOADER_ID; csec=$LOADER_SECRET
  else cid=$ANALYST_ID; csec=$ANALYST_SECRET; fi
  cat > "/creds/${principal}.env" <<EOF
POLARIS_CLIENT_ID=${cid}
POLARIS_CLIENT_SECRET=${csec}
POLARIS_CATALOG_NAME=${CATALOG_NAME}
POLARIS_REALM=${REALM}
POLARIS_URI=${API}/api/catalog
EOF
done

echo ""
echo "=========================================="
echo "Cross-bucket join demo setup complete"
echo "=========================================="
echo "Catalog ${CATALOG_NAME}, roleArn ${VAST_ROLE_ARN}"
echo "  sales.* -> ${BASE_A}/sales"
echo "  ops.*   -> ${BASE_B}/ops"
echo "Wrote /creds/loader.env and /creds/analyst.env"
echo "=========================================="

touch /tmp/polaris-setup-done
tail -f /dev/null
