# `vms/` — the VAST side of the demo

Two buckets, one identity policy spanning both, one AIM Role, one signer
user, one access key, and the STS certificate the Polaris image has to trust.
All of it is scripted, because a lab cluster rebuild invalidates all of it at
once.

| Script | Does |
|---|---|
| `provision.py` | Creates or updates every VAST-side object, idempotently, and writes the key it mints into `polaris/.env.secrets`. `--dry-run` reports without changing; `--rotate-keys` replaces the existing key. |
| `fetch_sts_cert.sh` | Re-fetches `polaris/docker/vast-sts.pem` from the live STS endpoint. Rebuild the Polaris image afterwards. |
| `verify_sts.sh` | Pass/fail for the STS path: AssumeRole, then list/put/get/delete inside `tables/` on each bucket and a refusal outside it on each. |

Run them in that order. `runbook.md` steps 1 and 2 are the narrative version,
with the reasoning behind each policy.

## Additive by design

Both the role's policy attachment and its Trust Policy are merged, never
replaced. The role may be shared with another stack, and writing only this
demo's values would revoke that stack's access silently: the failure surfaces
as an unrelated `AccessDenied` somewhere else entirely. `merge_trust` also
refuses to narrow a role whose Trust Policy names `Principal: "*"`, since
that is someone else's decision to unmake.

A tenant with replication streams configured refuses new AIM Roles outright
(`400 Cannot create an IAM Role for this tenant as it has replications
configured`). `provision.py` reports that case with the reason rather than
the raw REST failure. Point `VAST_ROLE_ARN` at an existing role on that
tenant, or run on a tenant without replication.

## Credentials

`provision.py` reads `vms/.vms.env` (gitignored, mode 600) for the VMS address
and an admin API token. It imports `vastpy` from the `vast-admin-mcp` venv;
the `vast-admin` MCP server itself cannot do this work, having no user,
access-key, identity-policy or role creation tool.

Access-key secrets are returned by VMS exactly once, at creation. The secret
is written straight into its destination file in the same step that mints it,
and only field names are printed.
