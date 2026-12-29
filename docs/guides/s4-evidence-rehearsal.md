# Move auditctl shards into the evidence schema, and back

Three scripts, run from a checkout.

- `scripts/s4_shard_material.py` turns shard files at pinned Git commits into
  reviewed material and an import manifest.
- `scripts/s4_shard_compare.py` reads an import back from PostgreSQL and compares
  whole rows with what Git, the review and the target say they should be. It
  shares no code with the first script.
- `scripts/s4_shard_import.py` approves, imports and undoes one prepared manifest.
  It writes to the database that libpq's environment names. Use it on a live one
  only as part of an agreed cutover.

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

   If the shards are kept in an archive, see [below](#shards-from-an-archive).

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

   With `SPRINTCTL_S4_REHEARSAL_INPUT` set, this also undoes every import again and
   checks that each earlier state comes back.

## Shards from an archive

An archive collects the shards of many checkouts in one Git repository, as
`sources/<installation>/<store>/<path in the store>`. The directory that holds
`audit` is the owning name: `sources/HOST/STORE/copy/_artifacts/example/audit/1.ndjson`
belongs to `example`, whichever checkout it came from.

```sh
python scripts/s4_shard_material.py names GIT_DIR COMMIT
python scripts/s4_shard_material.py freeze --archive --source NAME GIT_DIR COMMIT WORK_DIR
```

`names` lists every owning name with its number of files. Make one manifest for each
name, because one manifest holds at most 100,000 lines; `freeze` refuses more. Then go
on with step 2. Give `s4_shard_compare.py` the same `--archive --source NAME GIT_DIR COMMIT`.

- An archive usually has several copies of a shard, some of them shorter. `freeze` takes
  whole files, longest first, and leaves out those that add no line. The comparison
  makes the same choice with its own code.
- It refuses files that share only some of their lines, because no choice of whole files
  then holds each line once.
- It refuses the whole archive if any `.ndjson` file, wherever it lies, has no owning name, so that nothing
  is left out unseen.
- `target_repo_id` need not be the owning name. The name stays in every record as
  `source_repo_id`.
- Step 5 does not read archives. Use the commands below on a disposable database.
- If the archive is private, so is everything these commands write, and the output of
  `names`.

## Import one prepared manifest

This uses the files of step 4. Every command takes `--dry-run`: it does the same
work, reports, and rolls back. Each is one transaction, so an interruption leaves
nothing.

```sh
# As the owner of the storage. Keep the output: undo needs state_before.
PGSERVICE=... python scripts/s4_shard_import.py approve WORK_DIR \
  --import-manifest-sha256 IMPORT_MANIFEST_SHA256
# As the importer.
PGSERVICE=... python scripts/s4_shard_import.py import WORK_DIR \
  --import-manifest-sha256 IMPORT_MANIFEST_SHA256
```

Then run the comparison below. A repeated `approve` or `import` changes nothing.
A dry run of `import` needs the approval first, because only the owner may
approve and only the importer may import.

`approve` refuses a manifest with an event that another manifest already holds,
imported or not. So nothing is stored twice. When lines arrive late, undo the
import and import a newer freeze, which holds the old and the new lines.

## Undo an import

```sh
# As the owner of the storage.
PGSERVICE=... python scripts/s4_shard_import.py undo \
  --import-manifest-sha256 IMPORT_MANIFEST_SHA256 --expect-state STATE_BEFORE
```

This removes the approval, a closure, and every record, receipt and evidence item
of that one import. Other imports and ordinary work stay. The storage refuses all
deletions, so the script suspends those guards inside its own transaction, where
no other session sees it, and checks the whole definition of the storage before it
commits.

- `state_before` is a digest over every imported row in every table. With
  `--expect-state`, any other result is rolled back. To undo several imports, start
  with the last. Without the option, an earlier import can be removed on its own.
- It refuses while a row in Work names the import: an item id, a content or entry
  digest, or the manifest digest. The message gives the tables and counts.
- It also refuses while a row names an event id in the import. Rows may have named
  those events before. `approve` prints them as `event_ids_elsewhere`; pass that with
  `--allow-event-ids` to accept exactly these counts. A count cannot tell one row from
  another, so read the rows if work went on in between.
  Keep the output of the first `approve`, from before the import: running it again
  later prints the counts of that moment, with rows added since then included.
- It searches the `work` schema only. References in other schemas, in files, in
  tickets or in abbreviated form are not found.
- It searches twice. The first search reads every row of Work and locks nothing. Then
  it locks every table of Work, all at once and without waiting, and reads only the
  rows written since. If the database stays busy for 5 seconds it refuses and nothing
  is changed; run it again. A row changed or removed between the searches counts
  there too, so that can only cause a refusal.
- While it holds the locks, reads of Work go on and every write to Work waits, so use a
  quiet moment. A service write with a shorter lock timeout fails in that time and can
  be repeated. The locked part grows with the import storage. The search grows with
  Work: with a million small rows it took about half a minute on a disposable
  database. `approve` makes the same search and holds up no write to Work.
- No single statement under the locks may take longer than 10 seconds; then it refuses
  and nothing is changed. `--statement-seconds` raises that. Try it with `--dry-run` on a
  disposable database of the same size first.
- For the time of the undo it adds two indexes to the import storage. They are gone
  before it commits. While it drops them, for a moment at the end, reads of the import
  storage wait too.
- The registered import run stays, as an empty run. It is an ordinary Work row from
  before the approval.
- The database keeps no trace of the undone import. Keep the printed result with the
  private import receipts.
- The records are then only in Git, and index rows only in the private index files.
  Do not undo an import whose source is gone.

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

It fails if another import holds one of the same events.

It does not look at the run's own row in `work.run`, which exists before the
import, or at a later closure of the manifest.
