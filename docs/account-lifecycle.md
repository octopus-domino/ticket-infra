# Offline account lifecycle

The operator commands in `scripts/account_lifecycle.py` target disposable H2 files or an isolated PostgreSQL/PostGIS fixture. The command validates the scope recorded in both service databases. PostgreSQL also requires a private Docker network, a pre-provisioned disposable volume labelled for the exact target and stopped application writers. The configured volume must be the one mounted at the database data directory. Credentials are read from the operator environment.

Use the common arguments `--target`, `--scope` and `--driver`. Snapshot and deletion commands also require `--snapshot-root`, `--ledger` and the independently maintained `--current-checkpoint`.

| Command | Operation |
|---|---|
| `request-section` | Read one section of an operator-verified case into a private review directory. Review any third-party content before handing over data and remove temporary working copies after the case. |
| `dry-run`, `execute`, `resume` | Review a plan by immutable account ID, confirm it and persist intent before making changes. Unknown relationships keep the result `PARTIAL`. |
| `backup` | Seal the database and application file artifacts captured with writers stopped. Include both services in the verification. |
| `restore`, `replay` | Restore into a fresh disposable target and apply the current journal. Each restoration writes a new generation in both databases. Old proofs and partial replay are incompatible with admission. |
| `check-admission` | Diagnose the manifest, storage identity and actual database generation and checkpoint together. |
| `admit-and-start` | Start the two explicitly prepared PostgreSQL fixture writers while admission and target locks remain held. Verify mounts, JARs, DB connection configuration and network before starting. |

Library memberships use internal user IDs. The operator removes the confirmed account key from another owner's membership map and keeps its material and other permissions. Replay inventories the restored database. A reference to a shared or historical BLOB requires individual review before removal.

PostgreSQL proofs also bind to the live database OID, postmaster start and recovery relation files in both schemas. Replacing the database with a logical dump that includes a previously accepted marker still invalidates admission. If the disposable PostgreSQL instance restarts before admission, prepare a fresh isolated restore target and replay again.

The daily timer and service examples are for an already offline disposable target. The workflow retains its previous snapshot guards and permits retirement of a closed ledger scope only after the independently reviewed inventory is empty. Deployment, real-data processing and operation of production backups require a separate release decision.
