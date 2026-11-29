"""Create a small customers table in the quickstart Iceberg catalog named by the argument:
`polaris` (the REST catalog) or `jdbc` (metadata in PostgreSQL)."""

import contextlib
import sys
import time

import pyarrow as pa
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NamespaceAlreadyExistsError
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, NestedField, StringType

CUSTOMERS = [
    {"customer_id": 1, "name": "Ada Lovelace", "region": "EMEA"},
    {"customer_id": 2, "name": "Grace Hopper", "region": "AMER"},
    {"customer_id": 3, "name": "Edsger Dijkstra", "region": "EMEA"},
]

ICEBERG_SCHEMA = Schema(
    NestedField(field_id=1, name="customer_id", field_type=IntegerType(), required=True),
    NestedField(field_id=2, name="name", field_type=StringType(), required=True),
    NestedField(field_id=3, name="region", field_type=StringType(), required=True),
)
# Not nullable, as the table's columns are required: pyiceberg refuses to append nullable
# columns to a table whose columns are required.
ARROW_SCHEMA = pa.schema(
    [
        pa.field("customer_id", pa.int32(), nullable=False),
        pa.field("name", pa.string(), nullable=False),
        pa.field("region", pa.string(), nullable=False),
    ]
)
ROWS = pa.Table.from_pylist(CUSTOMERS, schema=ARROW_SCHEMA)


def seed_table(catalog, name: str) -> None:
    namespace = "demo"
    identifier = (namespace, "customers")
    # Tried rather than asked: the SQL catalog has no namespace_exists in pyiceberg 0.9.
    with contextlib.suppress(NamespaceAlreadyExistsError):
        catalog.create_namespace(namespace)
    if catalog.table_exists(identifier):
        table = catalog.load_table(identifier)
        existing_rows = table.scan().to_arrow().num_rows
        if existing_rows:
            print(
                f"{name}: demo.customers already has {existing_rows} rows; leaving it unchanged",
                flush=True,
            )
            return
    else:
        table = catalog.create_table(identifier=identifier, schema=ICEBERG_SCHEMA)

    table.append(ROWS)
    print(f"{name}: demo.customers has {len(CUSTOMERS)} sample rows", flush=True)


common_storage = {
    "s3.endpoint": "http://quickstart-rustfs:9000",
    "s3.access-key-id": "rustfsadmin",
    "s3.secret-access-key": "rustfsadmin",
    "s3.region": "us-west-2",
    "s3.force-virtual-addressing": "false",
}

catalogs = [
    (
        "polaris",
        "quickstart_iceberg_polaris",
        {
            "type": "rest",
            "uri": "http://quickstart-polaris:8181/api/catalog",
            "warehouse": "quickstart_catalog",
            "credential": "root:s3cr3t",
            "scope": "PRINCIPAL_ROLE:ALL",
            "header.Polaris-Realm": "POLARIS",
            "header.X-Iceberg-Access-Delegation": "vended-credentials",
            "py-io-impl": "pyiceberg.io.fsspec.FsspecFileIO",
            **common_storage,
        },
    ),
    (
        "jdbc",
        "quickstart_jdbc",
        {
            "type": "sql",
            "uri": (
                "postgresql+psycopg2://apchi@quickstart-postgres:5432/apchi"
                "?sslmode=verify-full"
                "&sslrootcert=/postgres-tls/ca.crt"
                "&sslcert=/postgres-tls/client.crt"
                "&sslkey=/postgres-tls/client.key"
            ),
            "warehouse": "s3://warehouse/jdbc",
            **common_storage,
        },
    ),
]

wanted = sys.argv[1:] or ["polaris", "jdbc"]
for name, catalog_name, properties in catalogs:
    if name not in wanted:
        continue
    for attempt in range(60):
        try:
            catalog = load_catalog(catalog_name, **properties)
            seed_table(catalog, name)
            break
        except Exception as exc:
            if attempt == 59:
                raise
            print(f"{name}: not yet ({type(exc).__name__}: {str(exc)[:200]}); retrying", flush=True)
            time.sleep(2)
