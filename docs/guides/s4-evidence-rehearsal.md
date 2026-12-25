# Rehearse the move of auditctl shards into the evidence schema

Two scripts, run from a checkout. Neither changes a live database.

- `scripts/s4_shard_material.py` turns shard files at pinned Git commits into
  reviewed material and an import manifest.
- `scripts/s4_shard_compare.py` reads an import back from PostgreSQL and compares
  whole rows with what Git, the review and the target say they should be. It
  shares no code with the first script.

The working directory holds full record text. Keep it private and delete it
afterwards. What the scripts print is counts and digests only.

## Steps

1. Freeze the shards of one source repository. Give the full commit id. Only `.ndjson` files directly in an
   `audit` directory under `_artifacts/` are taken; the output counts the other
   `.ndjson` files there.

   ```sh
   export PYTHONPATH=$PWD
   python scripts/s4_shard_material.py freeze --source REPO_ID GIT_DIR COMMIT WORK_DIR
   ```

2. Let auditctl 0.4.0 judge the lines. The scripts do not do this themselves.

   ```sh
   auditctl source-diagnostics --manifest WORK_DIR/source-manifest.json \
     --manifest-sha256 SOURCE_MANIFEST_SHA256 > WORK_DIR/source-report.json
   ```

3. Write the review, then read `WORK_DIR/review.json`. It lists the class counts,
   the conflicts and every stream gap, with stream ids. Commit it only if the
   shards are public; otherwise keep it with the private import receipts.

   If rows for missing positions survive in an old auditctl index, first run
   `auditctl index-source-preflight` and `auditctl index-source-material`. Pass
   both files with `--index REPO_ID REPORT MATERIAL`. Every typed value of the row
   is then imported. A row whose values are not available is not accepted.

   ```sh
   python scripts/s4_shard_material.py review \
     --source-manifest-sha256 SOURCE_MANIFEST_SHA256 WORK_DIR
   ```

4. Accept the review by giving its digest. `TARGET.json` holds `target_repo_id`,
   `target_workspace_id`, `import_run_id`, `import_run_principal_id`,
   `importer_role` and `expires_at` (at most 24 hours ahead).

   ```sh
   python scripts/s4_shard_material.py prepare \
     --source-manifest-sha256 SOURCE_MANIFEST_SHA256 \
     --review-sha256 REVIEW_SHA256 --target TARGET.json WORK_DIR
   ```

   An unsupported line, a conflict or a changed file stops this step.

5. Import into the disposable cluster and compare. Put the source in
   `WORK_DIR/sources.json` as `[[repo_id, git_dir, commit]]`, then:

   ```sh
   PG_BIN=/path/to/postgresql-16/bin PYTHON=$PWD/.venv/bin/python \
     SPRINTCTL_S4_REHEARSAL_INPUT=WORK_DIR scripts/s4-disposable-pg.sh
   ```

   Separate several directories with colons. This runs the made-up cases too. The result is in `WORK_DIR/comparison.json`.
   This step prepares again for its own import run; it does not use the files of step 4.

There is no command for a live import. `import_all` runs one approved manifest in
one transaction, so an interrupted import leaves nothing.

## Classes and digests

| Class | Meaning |
| --- | --- |
| `current-valid` | auditctl accepts the line, and it has a stream position |
| `historical-incompatible` | the session is an empty string, which auditctl now refuses |
| `legacy-no-position` | from before the envelope: no stream, sequence or digest |
| `unsupported` | anything else; stops the import |

The raw line, payload and record digests each have a status. `absent` is a status,
not a mismatch. A stored record digest is checked only if its domain was given at
`freeze` with `--record-digest-domain`; give the comparison the same value.

## The comparison

After an import, run it as a role that may read `work_evidence`:

```sh
PGSERVICE=... python scripts/s4_shard_compare.py --source REPO_ID GIT_DIR COMMIT \
  --review WORK_DIR/review.json --target TARGET.json --approved-by OWNER_ROLE \
  --import-manifest-sha256 IMPORT_MANIFEST_SHA256
```

Repeat the `--index` arguments if there were any. It works out every row of every
table an import writes, and the whole material, and compares all columns. It also
works out the review again. It prints the target it checked. `problems` counts
the differences by table and field, and any problem makes the exit status 1.

It cannot work out these values:

- When the owner approved, when each record was written, and when the import
  transaction began. These come from the database clock. It checks their order and
  that the import ended before the manifest expired.
- The importer build. It is read from the stored manifest, which must have the
  digest you give.
- The digest of auditctl's report. It is taken from the review.

It does not look at the run's own row in `work.run`, which exists before the
import, or at a later closure of the manifest.
