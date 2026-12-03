# Getting started

This brings up a Trino cluster and an Apchi on your own machine and takes one catalog
through the whole configuration loop. Every command and every response below was run
against kind with Trino 484; nothing here is illustrative.

Expect about ten minutes, most of it waiting for Trino to start.

## What you need

- `kubectl` and `helm`, and a cluster to point them at. minikube or kind is fine; this
  walkthrough was run on kind.
- Memory. Every JVM gets `-Xmx2G`, and during a validation there are
  three of them — coordinator, worker, and the throwaway coordinator the validation starts —
  so leave 6 GB free rather than 4. Short of that the probe pod takes longer than the 300s
  validation timeout to start, and the failure reads as "the validation coordinator was not
  serving" rather than as a memory problem. Each sample data source the quickstart offers adds
  its own; two or three of them fit beside Trino in about 8 GB.
- `curl` and `python3`, to read the JSON, and `openssl` for the sample PostgreSQL's
  certificates.

Everything lands in a namespace called `apchi`. That one namespace holds Trino and Apchi
both, because Apchi reads and writes exactly one namespace — the cluster's own — and nothing
outside it.

## The short version

If you just want it running:

```sh
./scripts/quickstart.sh
```

That builds the image into a local cluster, installs the Helm chart — Apchi, its Trino and a
MongoDB — and then asks which sample data sources to add, each seeded with a little demo data:

| Source | What it holds | Needs |
|---|---|---|
| PostgreSQL | `demo.customers` and `demo.orders`, 3 rows each | a client certificate: no password |
| MongoDB | `demo.customers`, 3 documents | |
| Polaris | an Iceberg REST catalog with `demo.customers` | the S3 storage |
| Iceberg JDBC | an Iceberg catalog kept in PostgreSQL, with `demo.customers` | PostgreSQL and the S3 storage |
| Hive | a metastore with `demo.customers` | the S3 storage |
| Kafka | the `events` topic, 2 messages | |
| Redis | `quickstart:events:*` keys | |

PostgreSQL, MongoDB and Polaris are ticked to start with. Two or three are plenty for a laptop.
What a source needs comes with it: Iceberg JDBC adds PostgreSQL, and the S3 storage (RustFS)
comes with any of Polaris, Iceberg JDBC or Hive. The question is a checklist (`whiptail` or
`dialog` when installed, a numbered list otherwise). `SOURCES=postgres,mongo` answers it
without asking, and `SOURCES=none` adds none; without a terminal to ask on, the script adds
none.

**It creates no catalogs** — adding them is the point. It ends with each source's
connection details, the address Trino reaches it at and the credentials, and a summary of the
sample data; the exact properties for each Catalog are in
[Catalogs for the sample sources](#catalogs-for-the-sample-sources) below. PostgreSQL takes only a
client certificate. The script makes one and prints the path of a ZIP to upload as Client
Certificate `quickstart-postgres-client`, which the PostgreSQL and Iceberg JDBC Catalogs then
name. It also forwards Apchi to `localhost:8000`, Trino to `localhost:8080` and PostgreSQL to
`localhost:55432` (`APCHI_LOCAL_PORT`, `TRINO_LOCAL_PORT`, `POSTGRES_LOCAL_PORT` to change
them). The forwards keep running after the script exits. The certificates and the forwards'
process ids are kept in `~/.local/state/apchi-quickstart/`, so a re-run finds them.

It never uses the cluster `kubectl` currently points at, which may be a real one. It runs on a
local cluster of its own, named `apchi`: kind if you have it, minikube otherwise
(`CLUSTER=minikube` to choose). It creates that cluster the first time and reuses it after.
Its kubeconfig is a file of its own, `~/.kube/apchi-quickstart`, so your current context and
`~/.kube/config` don't change. Point `kubectl` at it with
`export KUBECONFIG=~/.kube/apchi-quickstart`.

Run it again after changing Apchi and it rebuilds the image and restarts Apchi on it; Trino,
your Snapshots and the sources stay as they are. The sources already deployed are ticked, and
ticking more adds them. `--delete` stops the forwards and removes all of it, and `kind delete cluster --name
apchi` (or `minikube delete -p apchi`) removes the cluster too. Podman works too, installed as
`docker` or not: the image is built as `localhost/apchi:dev`, the name Podman gives it anyway.

### Catalogs for the sample sources

Each of these was created through Apchi's API exactly as written, applied, and queried through
Trino 484 for its sample rows. The Iceberg and Hive Catalogs also take the S3 properties below.

| Source | Connector | Properties |
|---|---|---|
| PostgreSQL | `postgresql`, Client Certificate `quickstart-postgres-client` | `connection-url=jdbc:postgresql://quickstart-postgres:5432/apchi?sslmode=require`, `connection-user=apchi` |
| MongoDB | `mongodb` | `mongodb.connection-url=mongodb://apchi:quickstart@quickstart-mongo:27017/?authSource=admin` |
| Iceberg with Polaris | `iceberg` | `iceberg.catalog.type=rest`, `iceberg.rest-catalog.uri=http://quickstart-polaris:8181/api/catalog`, `iceberg.rest-catalog.warehouse=quickstart_catalog`, `iceberg.rest-catalog.security=OAUTH2`, `iceberg.rest-catalog.oauth2.credential=root:s3cr3t`, `iceberg.rest-catalog.oauth2.scope=PRINCIPAL_ROLE:ALL` |
| Iceberg with JDBC | `iceberg` | `iceberg.catalog.type=jdbc`, `iceberg.jdbc-catalog.driver-class=org.postgresql.Driver`, `iceberg.jdbc-catalog.connection-url=jdbc:postgresql://quickstart-postgres:5432/apchi?sslmode=require&sslcert=${cert:quickstart-postgres-client}&sslkey=${key:quickstart-postgres-client}`, `iceberg.jdbc-catalog.connection-user=apchi`, `iceberg.jdbc-catalog.catalog-name=quickstart_jdbc`, `iceberg.jdbc-catalog.default-warehouse-dir=s3://warehouse/jdbc` |
| Hive | `hive` | `hive.metastore.uri=thrift://quickstart-hive:9083` |
| Kafka | `kafka` | `kafka.nodes=quickstart-kafka:9092`, `kafka.table-names=events` (the table `default.events`) |
| Redis | `redis` | `redis.nodes=quickstart-redis:6379`, `redis.password=quickstart`, `redis.table-names=quickstart.events`, `redis.key-prefix-schema-table=true` (the table `quickstart.events`) |

The S3 storage, for both Iceberg Catalogs and Hive: `fs.s3.enabled=true`,
`s3.endpoint=http://quickstart-rustfs:9000`, `s3.region=us-west-2`, `s3.path-style-access=true`,
`s3.aws-access-key=rustfsadmin`, `s3.aws-secret-key=rustfsadmin`.

A certificate takes up to a minute to reach the Trino pods after the Apply that uploads it
(#331). So apply the PostgreSQL client certificate before adding the Iceberg with JDBC Catalog:
Trino connects to that Catalog's database as soon as the Catalog is created, so in the same
Apply as the upload the connection fails, and so does the Apply. A PostgreSQL Catalog connects
only when queried, so its queries fail for that minute but the Apply succeeds.

The rest of this page is the same thing done a step at a time, which is worth reading once
because each step explains what Apchi is doing.

## 1. Apchi

Apchi has to run **inside** the cluster, in the same namespace as Trino. A validation starts
a throwaway Trino coordinator and talks to it by pod IP, so an Apchi on your laptop reaches
Kubernetes fine and then times out every validation.

Apchi writes the Secrets Trino mounts its configuration from, when it starts, because those
Secrets are Apchi's data — it rewrites them on every apply. Trino reads some of them while
loading, so its pods wait in `ContainerCreating` until Apchi has written them. Apchi has no
such problem: its readiness depends on MongoDB and nothing else, so it starts perfectly well
against a Trino that is not up yet.

Build the image into your cluster's daemon:

```sh
kubectl create namespace apchi
minikube image build -t apchi:dev .
```

On kind, build with Docker and load the result instead:

```sh
docker build -t apchi:dev . && kind load docker-image apchi:dev
```

Then install the chart. `mongodb.deploy=true` runs a MongoDB alongside Apchi, which is fine
for trying it and loses every Snapshot when its pod restarts; point `mongodb.uri` at a real
one for anything else.

```sh
helm install apchi charts/apchi -n apchi \
  --set image.repository=apchi --set image.tag=dev \
  --set mongodb.deploy=true --set trino.worker.replicas=1 \
  --set trino.https.enabled=false \
  --set trino.worker.gracefulShutdown.gracePeriodSeconds=5 \
  --set trino.worker.terminationGracePeriodSeconds=30 --wait
```

That one release is Apchi, its MongoDB and the Trino cluster it configures. The two `image`
settings are because you built the image locally; the chart otherwise defaults to the
published one, which your cluster cannot pull a locally built tag from. One worker instead of
two is for a laptop, and so is the short drain: a worker that stops waits its grace period
twice, two minutes each by default, which is what keeps queries alive through a production
rollout and is only a wait here.

`trino.https.enabled=false` is plain HTTP, and Trino takes the user name a client sends as
who it is. That is what lets this walkthrough start with no certificates. The chart's default
is HTTPS, and without its server certificate it refuses to render; see *HTTPS and sign-in*
below before installing anything other people can reach.

Nothing here sets `auth.mode`, so this walkthrough runs with authentication **off** — every
caller is treated as an Admin, which is what makes the `curl` commands below work with no
credentials. That is the default and it is fine on a laptop; it is not fine on a cluster other
people can reach. `concepts.md` covers `password` and `sso`.

`charts/apchi/README.md` documents every value and when you would change it.

## 2. The Trino it configures

The release installed a Trino beside Apchi, and the chart arranges it the way Apchi needs: a
catalog store it can write, and the Secrets Apchi writes mounted where Trino reads each file. CI proves it by rendering the chart and
running Apchi's own precondition checker against the result, and `charts/apchi/README.md`
lists each guarantee. Apchi is configured with the same names the chart gives Trino, so
there is nothing to line up.

Reach the API through a port-forward:

```sh
kubectl -n apchi port-forward svc/apchi 8000:8000 &
curl -s localhost:8000/api/v1/health
```

```json
{"status":"ok","mongo":"up"}
```

This is Apchi's own liveness, not the cluster's — `mongo: "down"` comes with a 503, which is
the readiness signal Kubernetes acts on. Whether *Trino* is healthy is verification's job,
and you see that per apply.

`localhost:8000/docs` is the interactive API reference, generated from the same contract as
the committed `openapi.json`.

For the rest of this page:

```sh
A=http://localhost:8000/api/v1
```

## 3. Stage a catalog

Nothing you do now reaches Trino. Every edit lands in the **Configuration Candidate**, the
one mutable configuration Apchi holds, and stays there until you apply.

```sh
curl -s -X POST $A/catalogs -H 'content-type: application/json' \
  -d '{"name":"sales","connector":"tpch","properties":{"tpch.splits-per-node":"4"}}'
```

```json
{"name":"sales","connector":"tpch","properties":{"tpch.splits-per-node":"4"},
 "certificate":null,"supported":false}
```

`supported: false` is not a problem — it says Apchi has no curated schema for the `tpch`
connector, so its properties went through unchecked and only Trino will judge them.
For the connectors Apchi does curate — `postgresql`, `hive`, `iceberg`, `mongodb`, `kafka`,
`elasticsearch`, `redis` — a typo is refused at the request:

```sh
curl -s -X POST $A/catalogs -H 'content-type: application/json' \
  -d '{"name":"finance","connector":"postgresql","properties":{"connection-uri":"jdbc:postgresql://db:5432/f","connection-user":"t"}}'
```

```json
{"code":"unprocessable_payload",
 "message":"The properties are not valid for the 'postgresql' connector.",
 "details":[
   {"property":"connection-uri","problem":"'connection-uri' is not a property of the 'postgresql' connector; did you mean 'connection-url'?"},
   {"property":"connection-url","problem":"'connection-url' is required by the 'postgresql' connector"}],
 "request_id":"3456810a19264a48b09ba5a3a743f94d"}
```

## 4. Review what an apply would do

```sh
curl -s $A/review | python3 -m json.tool
```

```json
{
  "base_snapshot": null,
  "has_changes": true,
  "sections": [
    {"section": "catalogs",
     "changes": [{"resource": "sales", "change": "added", "before": null,
                  "after": {"connector": "tpch", "properties": {"tpch.splits-per-node": "4"}}}]},
    {"section": "client_certificates", "changes": []},
    {"section": "certificate_mapping", "changes": []},
    {"section": "permissions", "changes": []},
    {"section": "resource_groups", "changes": []}
  ],
  "cost": {"restarts_coordinator": false, "rollout_sections": [], "restarts_workers": false,
           "queries_at_risk": null, "warning": null, "rewired": false}
}
```

Three things worth reading there.

`base_snapshot` is `null` because nothing has been applied yet. Review is a diff against the
Snapshot the Candidate came from, not a dump of what is staged.

Every section is listed, not only the one you touched. The Candidate is shared, and an apply
promotes all of it — so review is where you find out somebody else staged something.

`cost` is what this apply does to the running cluster. A catalog costs nothing. Later in this
walkthrough you will see the other answer.

## 5. Validate

Validation decides whether the Candidate *should* be applied, before the cluster is touched
at all. Where a section's configuration is something a coordinator could refuse, Apchi starts
a throwaway coordinator, feeds it the generated files, and asks it.

```sh
curl -s -X POST $A/validations
```

```json
{"id":"val_51feb6583e064d6f","outcome":"running","failures":[],"warnings":[],
 "base_snapshot":null,"started_at":"2026-10-04T07:42:16.672797Z","finished_at":null}
```

It runs in the background; poll it:

```sh
curl -s $A/validations/val_51feb6583e064d6f
```

```json
{"id":"val_51feb6583e064d6f","outcome":"passed","failures":[],"warnings":[],"base_snapshot":null,
 "started_at":"2026-10-04T07:42:16.672797Z","finished_at":"2026-10-04T07:42:24.632677Z"}
```

Eight seconds, including starting a Trino, issuing the `CREATE CATALOG` against it and
deleting the pod. A validation that fails names the resource responsible rather than handing
you a coordinator log.

Validating separately is optional — an apply validates first and refuses to go further if it
fails. It is there so you can check a Candidate without committing to applying it.

## 6. Apply

```sh
curl -s -X POST $A/applies
```

```json
{"id":"apl_7526623bbb2f4f96","stage":"validating","history":[...],"snapshot":null, ...}
```

Follow it as it happens:

```sh
curl -sN $A/applies/apl_7526623bbb2f4f96/events
```

```
event: stage
data: {"stage": "validating", "at": "2026-10-04T07:42:40.449625+00:00", "detail": null, "failure_reason": null}
id: 0

event: stage
data: {"stage": "applying", "at": "2026-10-04T07:42:47.558723+00:00", "detail": null, "failure_reason": null}
id: 1

event: stage
data: {"stage": "verifying", "at": "2026-10-04T07:42:47.828414+00:00", "detail": null, "failure_reason": null}
id: 2

event: stage
data: {"stage": "committing", "at": "2026-10-04T07:42:48.493855+00:00", "detail": null, "failure_reason": null}
id: 3

event: stage
data: {"stage": "succeeded", "at": "2026-10-04T07:42:48.502616+00:00", "detail": null, "failure_reason": null}
```

Eight seconds, and `GET $A/applies/apl_7526623bbb2f4f96` now reports `"snapshot": 1`. The
stream ends when the apply does. There are three ways it can end: `succeeded`, `failed` —
the apply did not go through and Apchi put the cluster back — and `incident`, which means the
auto rollback failed too, Apchi has stopped touching the cluster, and maintenance mode is
engaged until an admin clears it.

**Verifying** is not a formality. Trino exposes no endpoint saying which configuration is
live, so verification asks functionally: is the coordinator answering, have the workers
registered, does a real query run, and does each section agree the cluster adopted it. If any
of that fails, Apchi puts the cluster back to the last Snapshot by itself and the apply fails.

The catalog is live in Trino:

```sh
kubectl exec -n apchi deploy/trino-coordinator -c trino -- trino --execute "SHOW CATALOGS"
```

```
"sales"
"system"
```

The chart seeds no catalogs, so `sales` and `system` is the whole list. If you are pointing
Apchi at a cluster that already has catalogs, there is a consequence worth understanding first: the durable copy of
every catalog is a Secret Apchi owns and rewrites, and the coordinator reseeds its catalog
store from that Secret at every start. So a catalog Apchi does not hold survives the apply,
survives the day, and **disappears at the next coordinator restart**.

If that cluster's configuration is one you want to keep, **import it before you apply**:
write it as a configuration document, `PUT` it to `/api/v1/admin/configuration`, and the
first apply turns it into Snapshot 1. [Moving a configuration](concepts.md#moving-a-configuration)
has the document's shape.

## 7. The Snapshot

```sh
curl -s $A/snapshots | python3 -m json.tool
```

```json
{
  "items": [
    {
      "number": 1,
      "sections": {
        "catalogs": {"sales": {"connector": "tpch", "properties": {"tpch.splits-per-node": "4"}}},
        "client_certificates": {}, "certificate_mapping": {}, "permissions": {},
        "resource_groups": {}
      },
      "created_at": "2026-10-04T07:42:48.495229Z",
      "apply_id": "apl_7526623bbb2f4f96"
    }
  ],
  "next": null
}
```

Newest first, a page at a time: `next` is the cursor for the page after this one.

A Snapshot is the whole configuration, not a diff, and it is immutable. It is what rollback
rolls back to and what an auto rollback restores.

## 8. A change that costs something

Half the sections reach Trino without a restart. The other half Trino adopts only by
restarting, and Apchi says so before you commit. Add a resource group and a selector that
sends every query to it:

```sh
curl -s -X POST $A/resource-groups -H 'content-type: application/json' \
  -d '{"path":"adhoc","hard_concurrency_limit":10,"max_queued":100,"soft_memory_limit":"40%"}'
curl -s -X PUT $A/resource-groups/selectors -H 'content-type: application/json' \
  -d '{"selectors":[{"group":"adhoc"}]}'
curl -s $A/review | python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin)["cost"], indent=2))'
```

```json
{
  "restarts_coordinator": true,
  "rollout_sections": ["resource_groups"],
  "restarts_workers": false,
  "queries_at_risk": 0,
  "warning": "Applying this restarts the Trino coordinator, which terminates every running and queued query. Trino cannot drain a coordinator, so there is no way to avoid it.",
  "rewired": false
}
```

`rollout_sections` names what the restart is for, which is the answer you want when a
candidate holds changes to several sections and only some of them cost anything. A section
named there with nothing in the diff is also possible, and means what Apchi would write is
not what the cluster has mounted.

`queries_at_risk` is counted from the cluster at the moment you asked, so on a busy cluster
it is a real number and the decision is yours. Apply it the same way; the stage list now has
`rolling_out` in it, and the whole thing takes about 40 seconds:

```
validating → applying → rolling_out → verifying → committing → succeeded
```

## 9. Roll back

Snapshot 2 has the resource group. To go back to Snapshot 1, stage it in its entirety and
apply:

```sh
curl -s -X POST $A/candidate/rollback -H 'content-type: application/json' -d '{"snapshot":1}'
curl -s $A/review | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps({"base_snapshot": d["base_snapshot"], "cost": d["cost"]}, indent=2))'
```

```json
{
  "base_snapshot": 2,
  "cost": {
    "restarts_coordinator": true,
    "rollout_sections": ["resource_groups"],
    "restarts_workers": false,
    "queries_at_risk": 0,
    "warning": "Applying this restarts the Trino coordinator, which terminates every running and queued query. Trino cannot drain a coordinator, so there is no way to avoid it.",
    "rewired": false
  }
}
```

Rollback is an ordinary apply: it validates, it verifies, and it costs whatever undoing the
change costs. Once it succeeds the snapshot numbers read `[3, 2, 1]` — rolling back to
Snapshot 1 produced Snapshot **3**. History is never rewritten, so a rollback is itself
something you can roll back.

To undo one section rather than everything, every section has a revert — and it takes the
same body, so the two recovery actions cannot drift apart:

```sh
curl -s -X POST $A/catalogs/revert -H 'content-type: application/json' -d '{"snapshot":1}'
```

That stages the catalogs from Snapshot 1 and leaves the other four sections exactly as they
are. It is the routine recovery: one catalog broke, the rest is nobody's business. To throw
away what you staged without applying anything at all, `POST $A/candidate/reset`.

## 10. Permissions, and why your grant changes nothing yet

```sh
curl -s -X POST $A/permissions -H 'content-type: application/json' \
  -d '{"identity":"analyst","catalog":"sales","privileges":["SELECT"]}'
```

```json
{"identity":"analyst","catalog":"sales","schema":null,"table":null,
 "privileges":["SELECT"],"key":"analyst:sales:*:*"}
```

That applies with no restart — Apchi renders Trino's access control with a refresh period, and
Trino re-reads the rules on that timer. But it does not yet restrict anybody. Apchi ships a catch-all
rule allowing everything no grant mentions, because writing grants on a cluster already
serving users must not cut off everyone you have not got to yet. Enforcement is a separate,
deliberate switch, and it is an Admin's:

```sh
curl -s $A/admin/permissions/enforcement
```

```json
{"enforced": false}
```

Turning it on removes the catch-all: from then on, an identity with no grant has no access.
`GET $A/permissions/system` lists the rules Apchi owns, nobody may edit, and the reason each
one exists — worth reading before you turn enforcement on.

## Clean up

```sh
./scripts/quickstart.sh --delete
```

or, if you installed it a step at a time:

```sh
helm uninstall apchi -n apchi
kubectl delete namespace apchi
```

Deleting the namespace is what removes the Secrets Apchi writes into. `helm uninstall`
deliberately leaves them: they hold the cluster's configuration and, for the catalog seed,
its only durable copy.

The MongoDB `mongodb.deploy` gives you is an `emptyDir`, so this discards every Snapshot
with it.

## Trusting a private CA

Apchi can make TLS connections to MongoDB, to an OIDC provider and to the alert webhook, and
to a coordinator whose URL in `APCHI_CLUSTERS` is `https://` (the chart's are not). One bundle covers
every one of them:

```sh
kubectl create secret generic apchi-ca -n apchi --from-file=ca.crt=internal-ca.pem

helm upgrade apchi charts/apchi -n apchi --reuse-values \
  --set caBundle.existingSecret=apchi-ca --set caBundle.key=ca.crt
```

**It is added to the public trust store, not substituted for it.** That matters more than it
sounds. A CA path handed to PyMongo, or to the Trino client's `requests` session, makes those
libraries trust that CA *alone* — so naming your internal CA would stop a public Slack webhook
verifying, and would leave Trino's liveness check and its queries disagreeing about what they
trust. Apchi concatenates the public store with your CA itself so that cannot happen, and your
file does not need to be a complete bundle.

**One bundle and not one per destination**, because an organisation with an internal PKI has
one root for all four. If you need several — an internal CA and a partner's — concatenate them
into the one file.

This is separate from `mongodb.tls` below, which is the certificate Apchi *presents* rather
than the ones it trusts.

## Reaching a MongoDB that requires TLS

Apchi's own storage. Give it the CA, and a certificate if MongoDB authenticates by one:

```sh
kubectl create secret generic apchi-mongo-tls -n apchi \
  --from-file=client.pem=apchi-client.pem

helm upgrade apchi charts/apchi -n apchi --reuse-values \
  --set mongodb.uri='mongodb://mongo-0.mongo:27017/?authMechanism=MONGODB-X509&replicaSet=rs0' \
  --set mongodb.tls.existingSecret=apchi-mongo-tls \
  --set mongodb.tls.certificateKeyKey=client.pem
```

**`client.pem` holds the certificate and its key in one file.** That is PyMongo's
`tlsCertificateKeyFile` shape, and `cat cert.pem key.pem > client.pem` is the whole of it. An
issuer that writes them apart, as cert-manager does, can use `mongodb.tls.certificateKey` and
`mongodb.tls.keyKey` instead, and Apchi joins them.

**Either file turns TLS on.** There is no `tls=true` to remember — PyMongo builds its SSL
context from these.

**x509 is worth preferring where MongoDB offers it.** `mongodb.uri` is a plain value, so a
SCRAM password in it is visible in `helm get values` and in the pod spec. An x509 URI carries
no secret: MongoDB derives the username from the certificate's subject. Create the user in the
`$external` database named by that subject, in RFC2253 form — `CN=apchi` for a certificate
issued to that common name — and grant it `readWrite` and `dbAdmin` on the Apchi database.

## HTTPS and sign-in

The chart's default, `trino.https.enabled`. The coordinator listens twice:

- **HTTPS, for everyone outside the namespace.** Trino authenticates every client there --
  by client certificate unless an Admin chooses other methods -- and a client that sends
  only a user name is refused. A Route or Ingress for Trino has to
  reach this port, so `expose.trino.termination` is `passthrough`, which carries the client's
  certificate to Trino, or `reencrypt`, which ends it at the router and so suits password
  sign-in only. `edge` is refused: it would reach the HTTP port.
- **HTTP, inside the namespace only.** It takes the user name a client sends. Apchi and the
  workers use it, so Apchi needs no certificate. The chart's NetworkPolicy, on by default,
  keeps every pod outside the namespace off it. Your network plugin has to enforce
  NetworkPolicy for that to hold; kind's default plugin does not.

The server certificate is yours to provide, because Apchi issues none. Put it in
`trino.https.existingSecret` as `tls.crt`, `tls.key` and `ca.crt`, the CA client
certificates have to be issued by. That is the shape cert-manager writes. The server
certificate's names have to include the Service, `trino`, for clients inside the cluster to
verify it.

```sh
kubectl create secret generic trino-server-tls -n apchi \
  --from-file=tls.crt --from-file=tls.key --from-file=ca.crt

helm upgrade apchi charts/apchi -n apchi --reuse-values \
  --set trino.https.enabled=true --set trino.https.existingSecret=trino-server-tls --wait
```

On a new install that is all. On one already running, as here, the coordinator restarts with
the HTTPS port and its certificate mounted but its old `config.properties`: Apchi writes a
Secret only when it is missing, and never at startup over one that exists. Review shows the
difference as a pending coordinator restart with `"rewired": true` -- Trino's files moved
without any Admin value moving -- and an Admin Apply delivers it:

```sh
curl -s -X POST $A/admin/applies
```

A client certificate's subject is the identity Trino sees, `CN=analyst` for example. Map it to
a user name with the Certificate Mapping (`CN=(.*)` to `$1`). From inside the cluster, or
through `kubectl -n apchi port-forward deploy/trino-coordinator 8443:8443`:

```sh
curl -s -o /dev/null -w '%{http_code}\n' --cacert ca.crt --cert analyst.crt --key analyst.key \
  -X POST https://localhost:8443/v1/statement -d 'SELECT 1'      # 200
curl -s -o /dev/null -w '%{http_code}\n' --cacert ca.crt -H 'X-Trino-User: analyst' \
  -X POST https://localhost:8443/v1/statement -d 'SELECT 1'      # 401: a name is not enough
```

The workers' requests to the coordinator are authenticated with a shared secret. Apchi creates
it, `trino-internal-shared-secret`, the first time it starts without one, and never touches it
after.

**The sign-in method is the Admin's.** CERTIFICATE is the default because it needs nothing
beyond the server certificate's Secret. The coordinator's Server Configuration can replace it
with any of Trino's methods, or a list of them: `PASSWORD`, `OAUTH2`, `PASSWORD,CERTIFICATE`.
An empty list is refused, because HTTPS would then take any name it is sent. What a method
needs beyond that is the Admin's too. For `PASSWORD`, the two files Trino's file authenticator
reads, as Raw Files, then the method, then an Admin Apply:

```sh
J='content-type: application/json'
curl -s -X PUT $A/admin/files/etc/trino/password-authenticator.properties -H "$J" \
  -d '{"content": "password-authenticator.name=file\nfile.password-file=/etc/trino/password.db\n"}'
curl -s -X PUT $A/admin/files/etc/trino/password.db -H "$J" \
  -d "{\"content\": \"$(htpasswd -nbBC 10 analyst secret)\\n\"}"
curl -s -X PUT $A/admin/server-configuration -H "$J" \
  -d '{"coordinator": {"config.properties": {"http-server.authentication.type": "PASSWORD"}}}'
curl -s -X POST $A/admin/applies
```

The Server Configuration is replaced whole, so send every property you have set, not only this
one; `GET $A/admin/server-configuration` is the current document. Then:

```sh
curl -s -o /dev/null -w '%{http_code}\n' --cacert ca.crt -u analyst:secret \
  -X POST https://localhost:8443/v1/statement -d 'SELECT 1'      # 200
```

The Certificate Mapping applies only while CERTIFICATE is among the methods: Trino refuses to
start on a mapping no authenticator reads, so Apchi wires it only then. Validation does not try
these methods, because the probe serves plain HTTP; the Cluster does, and Auto Rollback
restores the previous properties if the coordinator does not come up.

## Rotating any of it

Apchi reads every certificate and CA above **once, when it starts**, so replacing the
contents of a Secret changes nothing by itself:

```sh
kubectl create secret generic apchi-mongo-tls -n apchi \
  --from-file=client.pem=new-client.pem \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl rollout restart -n apchi deploy/apchi
```

The restart is the part that matters, and Apchi will tell you if you forget: the next Apply
logs a warning naming the file that changed. It is a warning and not a refusal on purpose —
the certificate Apchi is still presenting works until MongoDB stops accepting it, so there is
no reason to block an Apply that would succeed.

**Why it does not just reload.** One of Apchi's destinations cannot. MongoDB's client loads
its certificate into an SSL context when the client is built and keeps it, so picking up a
rotation there means rebuilding the client. If the others reloaded anyway, a rotated CA would
be trusted by your coordinator, your identity provider and your webhook but not by MongoDB —
which is exactly the split `caBundle` exists to prevent. Since rotating an internal root
touches all four, a restart was needed either way.

Each restart logs what it loaded and when it expires, which is worth reading:

```
loaded certificate from /etc/apchi/mongo-tls/client.pem, subject CN=apchi, expires 2027-04-18T09:12:00+00:00
```

**You will also be reminded before it expires.** Every Apply checks the certificates Apchi
loaded and warns about any inside `certificates.expiringWithinDays` (30 by default), at
`ERROR` once one is actually past it:

```
the certificate at /etc/apchi/mongo-tls/client.pem expires on 2026-11-20T09:12:00+00:00, in 18 days
```

The limit is worth knowing: that check runs during an Apply, so a cluster you have not
changed in two months will not have told you anything in two months. There is no background
timer. Until there is, a log alert on `app.trust` is the way to be sure.

## If something goes wrong

**Everything times out, or `apchi` never becomes ready.** Check that it is MongoDB and not
Apchi: `/api/v1/health` reports `503` while MongoDB is unreachable, and Apchi starts anyway
rather than crashlooping, so `kubectl logs -n apchi deploy/apchi` tells you which it is. With nothing
reachable at all, startup takes about a minute before it starts answering — PyMongo spends
its own server-selection timeout first.

**Apchi crashloops instead of reporting `503`.** The TLS settings above are read at startup
and not per request, so a `mongodb.tls` or `caBundle` key naming a file the Secret does not
hold stops the process rather than degrading. `kubectl logs` names the path and which setting
put it there. This is the one startup failure that is not a 503, because there is nothing left
to serve it from — a 503 means MongoDB is unreachable, which is a different thing.

**A rotated certificate seems to have been ignored.** It was. See *Rotating any of it*
above — the Secret's new contents reach the pod within about a minute, and Apchi keeps using
what it read at startup until it restarts. `kubectl logs` shows the warning naming the file.

**A validation fails with "the validation coordinator was not serving within 300s".** Either
Apchi is running outside the cluster, where it cannot reach the probe's pod IP, or the node is
out of memory and the probe never started. `kubectl get pods -n apchi -l apchi/role=trino-validation`
while a validation is running shows whether the pod is there and what state it is in.

**An apply fails on a precondition.** Apchi refuses to touch a deployment it cannot configure
correctly and names what is wrong — a `subPath` mount on a file it has to update, a missing
catalog seed initContainer, a read-only volume over the catalog store, something else mounted
at a path Apchi owns, or a missing `security.refresh-period`. §16 of
`apchi_implementation.md` explains each, and the chart's Trino satisfies all of them.

**Trino refuses to start after a rollout.** It should not get that far — validation starts a
real coordinator with the same files first. If it does, `kubectl logs -n apchi
deploy/trino-coordinator -c trino` has the reason, near the **start** of the log rather than the end: Trino dumps its
whole configuration after the error.

## Where to go next

- [`concepts.md`](concepts.md) — the loop, the vocabulary, and who owns what.
- `localhost:8000/docs` — every endpoint, with the schemas.
- `apchi_implementation.md` — why Apchi is built the way it is. §7.1 is how configuration is
  delivered to a Trino deployment, §16 the preconditions Apchi checks before every apply.
