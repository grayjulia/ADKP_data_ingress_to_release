"""
PROTOTYPE: an alternative transfer backend for copy_data.py.

copy_data.py moves files one at a time: download, upload, delete, next. That is
easy to reason about and bounds local disk at one file, but it leaves the network
idle most of the time, so a large study can take days of EC2 uptime.

This module does the same work with the Synapse client's own bulk sync methods,
which transfer many files concurrently:

    Folder.sync_from_synapse()   download the origin tree, in parallel
    Folder.sync_to_synapse()     upload from a manifest, in parallel

The audit, the access-requirement and storage-location checks, and the before/
after manifests are unchanged - those live in copy_data.py and are the point of
the tool. Only the transfer loop is swapped.

WHY THIS IS A WRAPPER AND NOT TWO LINES IN THE SOP
--------------------------------------------------
sync_from_synapse writes a manifest.csv describing what it downloaded, and
sync_to_synapse reads a manifest.csv describing what to upload. They look like
a matched pair. They are not safe to chain directly:

  * The download manifest has an `ID` column holding the SOURCE file's synID, and
    sync_to_synapse passes it straight through as `File(id=row.get("ID"))`
    (synapseclient/models/services/manifest.py). Handing the download manifest
    back unedited therefore does not create copies - it stores a NEW VERSION of
    the contributor's own files, pointing them at our re-uploaded bytes. The
    `ID` column must be dropped. This is the main reason this wrapper exists.
  * `parentId` in the download manifest is the SOURCE folder. It has to be
    rewritten to the matching folder under the destination.
  * sync_to_synapse does not create folders, so the destination tree must exist
    before it runs.
  * sync_to_synapse has no equivalent of create_or_update=False: a file whose
    name is already taken in the destination gets a new version instead of an
    error. We check for that up front and refuse.
  * Nothing in either call compares checksums or storage locations afterwards.

TRADE-OFF TO WEIGH BEFORE USING THIS
------------------------------------
Peak local disk becomes the WHOLE origin tree, not one file, because every
download finishes before any upload starts. Size the EC2 volume for the full
study, or run the plan one top-level folder per row to bound it.

STATUS: not yet run against real Synapse. Offline tests only.
"""

import csv
import os
import shutil

from synapseclient.models import Folder

from copy_data import _issue, _log_action, ensure_folders, file_info

# Columns sync_to_synapse understands. Everything else in the manifest is read
# as an annotation, so unknown columns must not be left lying around.
_UPLOAD_COLUMNS = ["path", "parentId", "name", "contentType", "synapseStore"]

# Dropped from the download manifest before it is handed back to Synapse.
#   ID             - the SOURCE entity; see the module docstring.
#   used, executed - provenance pointing at source entities we are not copying.
_DROP_COLUMNS = {"ID", "used", "executed", "activityName", "activityDescription"}


def _read_download_manifest(manifest_path):
    """{absolute local path: row} from the manifest sync_from_synapse wrote."""
    with open(manifest_path, newline="", encoding="utf-8") as f:
        return {os.path.realpath(row["path"]): row for row in csv.DictReader(f)
                if row.get("path")}


def _upload_rows(to_copy, local_root, folder_ids, downloaded):
    """
    One upload-manifest row per file still to copy, carrying its annotations and
    pointing at the destination folder. Returns (rows, annotation_keys, problems).
    """
    rows, annotation_keys, problems = [], set(), []
    for m in to_copy:
        local_path = os.path.realpath(os.path.join(local_root, m["relative_path"]))
        if not os.path.isfile(local_path):
            problems.append(_issue("ERROR", "relative_path",
                                   "sync_from_synapse did not produce this file locally",
                                   m["relative_path"]))
            continue
        if os.path.getsize(local_path) == 0:
            problems.append(_issue("ERROR", "relative_path",
                                   "file is zero bytes; Synapse rejects empty files",
                                   m["relative_path"]))
            continue
        source_row = downloaded.get(local_path, {})
        row = {"path": local_path,
               "parentId": ensure_folders(os.path.dirname(m["relative_path"]), folder_ids),
               "name": m["file_name"],
               "contentType": source_row.get("contentType", ""),
               "synapseStore": source_row.get("synapseStore", "True")}
        for key, value in source_row.items():
            if key in _DROP_COLUMNS or key in _UPLOAD_COLUMNS or value in (None, ""):
                continue
            annotation_keys.add(key)
            row[key] = value
        rows.append(row)
    return rows, sorted(annotation_keys), problems


def write_upload_manifest(path, rows, annotation_keys):
    """The manifest sync_to_synapse reads. No ID column, by construction."""
    columns = _UPLOAD_COLUMNS + annotation_keys
    assert "ID" not in columns, "the source ID must never reach sync_to_synapse"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def names_already_taken(syn, rows):
    """
    sync_to_synapse would add a version to a same-named file rather than fail, so
    find those before uploading anything. Returns [(name, parent_id, existing_id)].
    """
    taken = []
    for row in rows:
        existing = syn.findEntityId(row["name"], row["parentId"])
        if existing:
            taken.append((row["name"], row["parentId"], existing))
    return taken


def copy_row_sync(syn, row_plan, manifest, run_dir, ticket_id, download_dir):
    """
    Bulk equivalent of copy_data.copy_row. Same contract: records copy_id on each
    manifest entry it copies, returns True when every file in the row landed and
    verified, False (resumably) at the first problem.
    """
    origin_id = row_plan["origin_id"]
    dest_id = row_plan["destination_id"]
    dest_storage = str(row_plan["destination_storage_location_id"])
    to_copy = [m for m in manifest if m["origin_id"] == origin_id and not m["copy_id"]]
    if not to_copy:
        print(f"Nothing left to copy from {origin_id}.")
        return True

    local_root = os.path.join(download_dir, origin_id)
    needed = sum(m["content_size"] or 0 for m in to_copy)
    free = shutil.disk_usage(download_dir).free
    if free < needed * 1.1:
        print(f"\nStopping: this backend downloads the whole tree before uploading, which needs "
              f"{needed / 1e9:.1f} GB, and only {free / 1e9:.1f} GB is free in {download_dir}.")
        _log_action(run_dir, ticket_id, "disk_too_small", origin_id=origin_id,
                    needed_bytes=needed, free_bytes=free)
        return False

    # The downloaded tree is the whole study, not one file, so it is cleared on
    # every exit - including a failure part way through. Re-running re-downloads
    # (sync_from_synapse overwrites local copies anyway), so keeping it buys
    # nothing and can fill the volume.
    try:
        ok = _download_upload_verify(syn, row_plan, to_copy, local_root, run_dir,
                                     ticket_id, origin_id, dest_id, dest_storage, needed)
    finally:
        shutil.rmtree(local_root, ignore_errors=True)
    if ok:
        print(f"Copied {len(to_copy)} file(s) from {origin_id} to {dest_id}.")
    return ok


def _download_upload_verify(syn, row_plan, to_copy, local_root, run_dir, ticket_id,
                            origin_id, dest_id, dest_storage, needed):
    """The three transfer steps and the check. Its caller clears local_root."""
    # 1. Download the whole tree, in parallel. manifest="root" puts one manifest.csv
    #    at the top rather than one per directory.
    print(f"  downloading {len(to_copy)} file(s) ({needed / 1e9:.2f} GB) from {origin_id} ...")
    try:
        os.makedirs(local_root, exist_ok=True)
        Folder(id=origin_id).sync_from_synapse(
            path=local_root, recursive=True, download_file=True,
            if_collision="overwrite.local", manifest="root", synapse_client=syn)
    except Exception as e:
        _log_action(run_dir, ticket_id, "sync_from_failed", origin_id=origin_id,
                    error=f"{type(e).__name__}: {e}")
        print(f"\nStopping: the download of {origin_id} failed ({type(e).__name__}: {e}).")
        return False

    downloaded = _read_download_manifest(os.path.join(local_root, "manifest.csv"))

    # 2. Rebuild the manifest for upload: destination parents, no source IDs.
    folder_ids = {"": dest_id}
    try:
        rows, annotation_keys, problems = _upload_rows(to_copy, local_root,
                                                  folder_ids, downloaded)
    except Exception as e:
        _log_action(run_dir, ticket_id, "folder_failed", origin_id=origin_id,
                    error=f"{type(e).__name__}: {e}")
        print(f"\nStopping: couldn't create the destination folders ({type(e).__name__}: {e}).")
        return False
    if problems:
        for p in problems:
            print(f"  ERROR {p['value']}: {p['message']}")
        _log_action(run_dir, ticket_id, "manifest_problems", origin_id=origin_id,
                    count=len(problems))
        return False

    taken = names_already_taken(syn, rows)
    if taken:
        for name, parent_id, existing in taken:
            print(f"  ERROR '{name}' already exists in {parent_id} as {existing}")
        print("\nStopping: uploading would add a new version to those files rather than "
              "create copies. Clear them, or re-run the audit so they are recorded as copies.")
        _log_action(run_dir, ticket_id, "destination_names_taken", origin_id=origin_id,
                    count=len(taken))
        return False

    upload_manifest = write_upload_manifest(
        os.path.join(run_dir, f"upload_manifest_{origin_id}.csv"), rows, annotation_keys)

    # 3. Upload, in parallel. dry_run first so a bad manifest fails before bytes move.
    try:
        Folder(id=dest_id).sync_to_synapse(manifest_path=upload_manifest, dry_run=True,
                                           send_messages=False, synapse_client=syn)
        print(f"  uploading {len(rows)} file(s) to {dest_id} ...")
        Folder(id=dest_id).sync_to_synapse(manifest_path=upload_manifest, dry_run=False,
                                           send_messages=False, synapse_client=syn)
    except Exception as e:
        _log_action(run_dir, ticket_id, "sync_to_failed", origin_id=origin_id,
                    error=f"{type(e).__name__}: {e}")
        print(f"\nStopping: the upload to {dest_id} failed ({type(e).__name__}: {e}). "
              "Re-run to pick up what is left.")
        return False

    # 4. Verify every copy the same way copy_row does: MD5 and storage location.
    #    sync_to_synapse checks neither.
    for m, row in zip(to_copy, rows):
        copy_id = syn.findEntityId(row["name"], row["parentId"])
        if not copy_id:
            print(f"\nStopping: '{m['relative_path']}' is not in the destination after upload.")
            return False
        info = file_info(syn, copy_id)
        if info["content_md5"] != m["content_md5"] or str(info["storage_location_id"]) != dest_storage:
            _log_action(run_dir, ticket_id, "copy_mismatch", file_id=m["file_id"], copy_id=copy_id,
                        content_md5=m["content_md5"], copy_content_md5=info["content_md5"],
                        copy_storage_location_id=info["storage_location_id"])
            print(f"Stopping: copy {copy_id} of {m['file_id']} has MD5 {info['content_md5']} "
                  f"(expected {m['content_md5']}) and storage location "
                  f"{info['storage_location_id']} (expected {dest_storage}).")
            return False
        m["copy_id"] = copy_id
        _log_action(run_dir, ticket_id, "copy", file_id=m["file_id"], copy_id=copy_id,
                    relative_path=m["relative_path"], content_md5=m["content_md5"])
    return True
