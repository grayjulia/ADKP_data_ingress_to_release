"""
copy_data.py - copy data that already exists somewhere in Synapse (usually a
contributor's own workspace project) into a study's Staging folder in the AD
Knowledge Portal backend.

This is a COPY-ONLY tool. It never changes, moves, re-shares or deletes
anything in the contributor's folder. The only access it needs on the origin
is DOWNLOAD. It needs edit access on the destination, because that is where it
creates files.

Each row of the plan CSV says "copy everything inside ORIGIN into DESTINATION".
For each row this script:

  1. Audits, before touching anything: both IDs exist; you can download from
     the origin; you can add items to the destination; the destination is
     private (not shared with the public or all registered users); the
     destination is not inside the origin; the destination is not STS-backed;
     no unsupported item types; no access requirements on the files; which
     files an earlier run already copied; and whether there is enough free
     disk for the largest file.
  2. Writes a "before" manifest - one CSV row per file with synID, name, MD5,
     size and storage location - so there is a local record of exactly what
     was there.
  3. Copies each file: downloads it, uploads it to the same relative path
     under the destination with the same name, annotations and description,
     then checks the copy's MD5 and storage location and deletes the local
     download before starting the next file. Only one file is on disk at a
     time. It stops at the first copy that does not match.
  4. Verifies every copy and writes an "after" manifest: same MD5, in the
     destination's storage location, and inheriting the destination's sharing
     settings.

What this does NOT do, by design:
  - It does not delete or trash the originals. The contributor keeps their
    copy. If those files should go away, that is the contributor's action.
  - It does not write a redirect link into the contributor's folder.
  - It does not relocate bytes server-side ("migrate") or re-parent the
    originals ("move"). Both of those change the contributor's side and need
    access we no longer ask for.

Known limits of copying:
  - Copies get NEW synIDs.
  - Only the CURRENT version of each file is copied.
  - Provenance is NOT carried over. Name, annotations and description are.
  - Access requirements (conditions for use / controlled access) are NOT
    carried over, so the audit treats them as an ERROR. Work with Governance.

Because every byte passes through the machine running this, run it somewhere
with a fast connection - an EC2 instance, not a laptop - for anything beyond a
handful of small files.

If a run stops partway, run it again. Files already copied (same relative path
and same MD5 under the destination) are skipped, so it picks up where it
stopped.

Setup:
    pip install -r requirements.txt
    Authenticate via the SYNAPSE_AUTH_TOKEN environment variable or
    `synapse config` (~/.synapseConfig). Never hardcode credentials here.

To use: put your plan in a CSV under plans/, point CONFIG["plan_csv"] at it,
then run this file directly (`python copy_data.py`). It always prints the audit
report and writes the "before" manifest; it only creates anything in Synapse if
there are no ERROR-level issues and dry run is off.

Dry run is on by default. Turn it off from the environment rather than by
editing this file, so the file you verified stays the file you ran:

    COPY_DATA_DRY_RUN=0 python copy_data.py

Run outputs (manifests, audit log) go to runs/<ticket>_<timestamp>/, beside
this script.
"""

import csv
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

import synapseclient
import synapseutils
from synapseclient.core.exceptions import SynapseHTTPError
from synapseclient.models import File, Folder

# ==============================================================================
# CONFIG - the only section you should need to edit.
# ==============================================================================

_HERE = os.path.dirname(os.path.abspath(__file__))


def _example_plan():
    """
    The bundled example plan, whether plans/ sits beside this script or one level
    up. Defaults must not point outside the script's own folder: when this file is
    copied somewhere flat (an EC2 ticket folder, say), a "../" default resolves to
    the parent directory, where nobody thinks to look.
    """
    for candidate in (os.path.join(_HERE, "plans", "example_copy_plan.csv"),
                      os.path.join(_HERE, "..", "plans", "example_copy_plan.csv")):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return os.path.join(_HERE, "plans", "example_copy_plan.csv")

CONFIG = {
    # True: audit + write the "before" manifest, create nothing.
    # False: copy and verify - if there are no ERROR-level issues.
    # COPY_DATA_DRY_RUN in the environment wins over this, so a real run never
    # means editing this file:  COPY_DATA_DRY_RUN=0 python copy_data.py
    "dry_run": True,

    "ticket_id": "EXAMPLE-000",  # names the run folder and appears in the audit log

    # CSV with columns origin_id, destination_id, and (optional) destination_path,
    # which is just a human-readable note. Keep real plans in plans/, or give a
    # full path to one anywhere.
    "plan_csv": _example_plan(),

    # Where each file is downloaded to, one at a time, and deleted after its
    # upload. None: a _downloads folder inside the run folder.
    "download_dir": None,
}

# ==============================================================================
# Reference values
# ==============================================================================

# Synapse's reserved principal IDs - used to make sure the destination isn't
# shared with the public or with every registered Synapse user.
PUBLIC_PRINCIPAL_ID = 273949
AUTHENTICATED_USERS_PRINCIPAL_ID = 273948
_BROAD_PRINCIPAL_IDS = {PUBLIC_PRINCIPAL_ID, AUTHENTICATED_USERS_PRINCIPAL_ID}
_EXPOSING_ACCESS_TYPES = {"READ", "DOWNLOAD"}

_FILE_TYPE = "org.sagebionetworks.repo.model.FileEntity"
_FOLDER_TYPE = "org.sagebionetworks.repo.model.Folder"
_PROJECT_TYPE = "org.sagebionetworks.repo.model.Project"
_CONTAINER_TYPES = {_FOLDER_TYPE, _PROJECT_TYPE}

_SYN_ID = re.compile(r"^syn\d+$")

# A multi-hour copy will meet the occasional dropped connection or 5xx. Retrying a
# few times costs minutes; falling over costs the whole overnight run.
_MAX_COPY_ATTEMPTS = 3
_RETRY_WAIT_SECONDS = 30

# Beside the script, so a run record lands where the person running it is working.
RUNS_DIR = os.path.join(_HERE, "runs")


# ==============================================================================
# Setup
# ==============================================================================

def login_once(auth_token=None):
    """
    Log in to Synapse once. Falls back to ~/.synapseConfig or the
    SYNAPSE_AUTH_TOKEN env var if auth_token is None. Asserts the connection is
    HTTPS rather than assuming it.
    """
    syn = synapseclient.Synapse()
    syn.login(authToken=auth_token)
    if not syn.repoEndpoint.startswith("https://"):
        raise RuntimeError(f"Refusing to proceed: Synapse repoEndpoint is not HTTPS ({syn.repoEndpoint!r}).")
    return syn


_FALSEY = {"0", "false", "no", "off"}


def resolve_dry_run(config):
    """
    CONFIG["dry_run"], unless COPY_DATA_DRY_RUN is set in the environment.

    Editing the script to start a real run invalidates any checksum the person was
    given to verify their copy of it, and means opening a 700-line file in a text
    editor to change one word. The environment variable leaves the file untouched.
    """
    raw = os.environ.get("COPY_DATA_DRY_RUN")
    if raw is None:
        return config["dry_run"], "CONFIG"
    return raw.strip().lower() not in _FALSEY, "COPY_DATA_DRY_RUN"


def script_fingerprint():
    """
    (path, md5) of this file. Written into the audit log so a run record says
    exactly which version of the script produced it.
    """
    path = os.path.abspath(__file__)
    try:
        with open(path, "rb") as f:
            return path, hashlib.md5(f.read()).hexdigest()
    except OSError:
        return path, "unknown"


def make_run_dir(ticket_id):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = os.path.join(RUNS_DIR, f"{ticket_id}_{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def _log_action(run_dir, ticket_id, action, **fields):
    """Append one JSON line to this run's audit log. Never pass file contents in here."""
    record = {"timestamp": datetime.now(timezone.utc).isoformat(), "ticket": ticket_id,
              "action": action, **fields}
    with open(os.path.join(run_dir, "audit_log.jsonl"), "a") as f:
        f.write(json.dumps(record) + "\n")


def _issue(level, column, message, value):
    return {"level": level, "column": column, "message": message, "value": value}


# ==============================================================================
# Plan loading
# ==============================================================================

def load_plan(path):
    """Read the plan CSV. Returns (rows, issues)."""
    rows, issues = [], []
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        missing = {"origin_id", "destination_id"} - set(reader.fieldnames or [])
        if missing:
            return [], [_issue("ERROR", "plan_csv", f"missing required column(s) {sorted(missing)}", path)]
        for line_no, raw in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in raw.items()}
            for col in ("origin_id", "destination_id"):
                if not _SYN_ID.match(row[col]):
                    issues.append(_issue("ERROR", col, f"line {line_no}: not a Synapse ID", row[col]))
            if row["origin_id"] == row["destination_id"]:
                issues.append(_issue("ERROR", "origin_id", f"line {line_no}: origin and destination are the same",
                                     row["origin_id"]))
            if any(r["origin_id"] == row["origin_id"] for r in rows):
                issues.append(_issue("ERROR", "origin_id", f"line {line_no}: origin is listed more than once",
                                     row["origin_id"]))
            rows.append(row)
    if not rows:
        issues.append(_issue("ERROR", "plan_csv", "plan has no rows", path))
    return rows, issues


# ==============================================================================
# Synapse lookups (all read-only)
# ==============================================================================

def _why(e):
    """A short reason from a Synapse HTTP error, for a readable report line."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status == 404:
        return "it doesn't exist"
    if status in (401, 403):
        return "you don't have access to it"
    return f"Synapse said: {e}".replace("\n", " ")[:200]


def fetch_entity(syn, entity_id, column, label):
    """
    Look up one entity. Returns (entity, issue); issue is None on success.
    A wrong-but-well-formed synID is the most common plan mistake, so it has to
    produce a readable report line rather than a traceback.
    """
    try:
        return syn.restGET(f"/entity/{entity_id}"), None
    except SynapseHTTPError as e:
        return None, _issue("ERROR", column,
                            f"{label}: can't read {entity_id} - {_why(e)}. Check the synID in your plan CSV, "
                            "and that it has been shared with you.", entity_id)


def get_upload_storage(syn, container_id):
    """Return (storage_location_id, sts_enabled) for uploads into this container."""
    dest = syn.restGET(f"/entity/{container_id}/uploadDestination", endpoint=syn.fileHandleEndpoint)
    return dest.get("storageLocationId"), bool(dest.get("stsEnabled", False))


def get_benefactor(syn, entity_id):
    """The entity whose sharing settings apply here (itself, if it has a local ACL)."""
    return syn.restGET(f"/entity/{entity_id}/benefactor")["id"]


def get_permissions(syn, entity_id):
    return syn.restGET(f"/entity/{entity_id}/permissions")


def check_destination_private(syn, dest_id):
    """ERROR if the destination is visible to the public or to every registered Synapse user."""
    benefactor_id = get_benefactor(syn, dest_id)
    try:
        acl = syn.restGET(f"/entity/{benefactor_id}/acl")
    except SynapseHTTPError as e:
        return [_issue("ERROR", "destination_id",
                       f"can't check whether the destination is private: its sharing settings come from "
                       f"{benefactor_id}, which you can't read ({_why(e)}). Ask for access to {benefactor_id}, "
                       "or ask the data ingress leads to confirm the destination is not public.", dest_id)]
    issues = []
    for entry in acl.get("resourceAccess", []):
        if entry["principalId"] in _BROAD_PRINCIPAL_IDS and _EXPOSING_ACCESS_TYPES & set(entry["accessType"]):
            issues.append(_issue(
                "ERROR", "destination_id",
                f"destination is shared with principal {entry['principalId']} "
                f"({sorted(entry['accessType'])}) via benefactor {benefactor_id} - a Staging destination "
                "must be private. Fix its sharing settings before copying data in.",
                dest_id))
    return issues


def list_top_level_items(syn, origin):
    """
    The top-level things that get copied: the origin's direct children if it's a
    Folder/Project, or the origin itself if it's a single File.
    """
    if origin["concreteType"] == _FILE_TYPE:
        return [{"id": origin["id"], "name": origin["name"], "type": _FILE_TYPE}]
    return [{"id": c["id"], "name": c["name"], "type": c["type"]} for c in syn.getChildren(origin["id"])]


def files_under(syn, item):
    """
    (synID, name, path relative to the origin) for every file at or below one item
    (a file is just itself).
    """
    if item["type"] == _FILE_TYPE:
        return [(item["id"], item["name"], item["name"])]
    found = []
    for dirpath, _dirs, files in synapseutils.walk(syn, item["id"], includeTypes=["folder", "file"]):
        found.extend((file_id, name, f"{dirpath[0]}/{name}") for name, file_id in files)
    return found


def dest_files_by_path(syn, dest_id):
    """file_info() of every file already under the destination, keyed by path relative to it."""
    found = {}
    for dirpath, _dirs, files in synapseutils.walk(syn, dest_id, includeTypes=["folder", "file"]):
        prefix = dirpath[0].split("/")[1:]  # walk paths start with the destination's own name
        for name, file_id in files:
            found["/".join([*prefix, name])] = file_info(syn, file_id)
    return found


def restriction_level(syn, entity_id):
    """OPEN, RESTRICTED_BY_TERMS_OF_USE, or CONTROLLED_BY_ACT - including access requirements inherited from folders above."""
    info = syn.restPOST("/restrictionInformation",
                        json.dumps({"restrictableObjectType": "ENTITY", "objectId": entity_id}))
    return info.get("restrictionLevel", "OPEN")


_FILE_BUNDLE = {"includeEntity": True, "includeFileHandles": True, "includeRestrictionInformation": True}


def file_info(syn, file_id):
    """
    MD5/size/storage location/parent/restriction level of a file's current version,
    without downloading it.

    One /bundle2 call, not one call for the file handle and another for the
    restriction information. At one row per file across a whole study, halving the
    round trips is the difference between an audit that finishes and one nobody
    waits for.
    """
    bundle = syn.restPOST(f"/entity/{file_id}/bundle2", json.dumps(_FILE_BUNDLE))
    entity = bundle.get("entity", {})
    handle_id = entity.get("dataFileHandleId")
    handles = {h.get("id"): h for h in bundle.get("fileHandles", [])}
    fh = handles.get(handle_id) or {}
    return {"file_id": file_id, "file_name": entity.get("name"), "parent_id": entity.get("parentId"),
            "storage_location_id": fh.get("storageLocationId"), "content_md5": fh.get("contentMd5"),
            "content_size": fh.get("contentSize"),
            "restriction_level": (bundle.get("restrictionInformation") or {}).get("restrictionLevel", "OPEN")}


def match_existing_copies(syn, dest_id, manifest, claimed, label):
    """
    Sets each manifest row's copy_id if an earlier run already copied it (same relative
    path and MD5 under the destination), so a re-run picks up where it stopped. ERROR if
    a different file already has that path, or two rows would copy to it.
    """
    existing = dest_files_by_path(syn, dest_id)
    issues = []
    for m in manifest:
        rel = m["relative_path"]
        if rel in claimed:
            issues.append(_issue("ERROR", "destination_id",
                                 f"{label}: '{rel}' is also being copied here from {claimed[rel]}", m["file_id"]))
        claimed[rel] = m["origin_id"]
        copy = existing.get(rel)
        if copy is None:
            m["copy_id"] = ""
        elif copy["content_md5"] == m["content_md5"]:
            m["copy_id"] = copy["file_id"]
        else:
            m["copy_id"] = ""
            issues.append(_issue("ERROR", "destination_id",
                                 f"{label}: '{rel}' already exists in the destination ({copy['file_id']}) with "
                                 "different contents", m["file_id"]))
    return issues


# ==============================================================================
# Audit (read-only)
# ==============================================================================

def audit_row(syn, row, names_claimed):
    """
    Read-only checks for one plan row. Returns (row_plan, issues, manifest_rows).
    names_claimed maps destination_id -> {relative_path: origin_id} across all rows, so
    two rows copying to the same path are caught too.
    """
    origin_id, dest_id = row["origin_id"], row["destination_id"]
    issues, manifest = [], []
    label = f"{origin_id} -> {dest_id}"

    origin, origin_issue = fetch_entity(syn, origin_id, "origin_id", label)
    dest, dest_issue = fetch_entity(syn, dest_id, "destination_id", label)
    if origin_issue or dest_issue:
        return None, issues + [i for i in (origin_issue, dest_issue) if i], manifest
    if dest["concreteType"] not in _CONTAINER_TYPES:
        issues.append(_issue("ERROR", "destination_id", f"{label}: destination is not a Folder/Project", dest_id))
        return None, issues, manifest
    if origin["concreteType"] not in _CONTAINER_TYPES | {_FILE_TYPE}:
        issues.append(_issue("ERROR", "origin_id", f"{label}: origin must be a Folder, Project, or File", origin_id))
        return None, issues, manifest

    try:
        dest_path_ids = [p["id"] for p in syn.restGET(f"/entity/{dest_id}/path")["path"]]
        if origin_id in dest_path_ids:
            issues.append(_issue("ERROR", "destination_id", f"{label}: destination is inside the origin", dest_id))
    except SynapseHTTPError as e:
        issues.append(_issue("WARNING", "destination_id",
                             f"{label}: couldn't check whether the destination sits inside the origin "
                             f"({_why(e)}) - confirm by eye in the Synapse web UI", dest_id))

    # Permissions. Copying only READS the origin, so download access is all we need
    # there - we never ask a contributor for edit or admin access. The destination is
    # where files get created, so that needs canAddChild.
    if not get_permissions(syn, origin_id).get("canDownload"):
        issues.append(_issue(
            "ERROR", "origin_id",
            f"{label}: you can't download from the origin - ask the owner to grant your Sage team "
            "DOWNLOAD access on the origin folder (edit/admin is not needed)", origin_id))
    if not get_permissions(syn, dest_id).get("canAddChild"):
        issues.append(_issue("ERROR", "destination_id", f"{label}: you can't add items to the destination", dest_id))

    issues += check_destination_private(syn, dest_id)

    dest_storage, dest_sts = get_upload_storage(syn, dest_id)
    if dest_storage is None:
        # Without it, the storage-location check below compares "None" to "None" and
        # passes vacuously - verification would report success having checked nothing.
        issues.append(_issue("ERROR", "destination_id",
                             f"{label}: Synapse reported no upload storage location for the destination, so a "
                             "copy could not be verified as landing in the right bucket. Check the destination "
                             "folder's project storage settings with Sage IT/DPE.", dest_id))
    if dest_sts:
        issues.append(_issue("ERROR", "destination_id",
                             f"{label}: destination uses an STS-enabled storage location - copy manually "
                             "after confirming with Sage IT/DPE", dest_id))

    items = list_top_level_items(syn, origin)
    if not items:
        issues.append(_issue("WARNING", "origin_id", f"{label}: origin is empty - nothing to copy", origin_id))

    claimed = names_claimed.setdefault(dest_id, {})
    for item in items:
        if item["type"] not in {_FILE_TYPE, _FOLDER_TYPE}:
            issues.append(_issue("ERROR", "origin_id",
                                 f"{label}: '{item['name']}' is a {item['type'].split('.')[-1]} - this script "
                                 "only copies Files and Folders; handle it separately or remove it from the plan",
                                 item["id"]))

    print(f"  {label}: listing files under {len(items)} item(s)...")
    for item in items:
        for file_id, _name, rel_path in files_under(syn, item):
            info = file_info(syn, file_id)
            info.update({"origin_id": origin_id, "destination_id": dest_id, "top_level_item_id": item["id"],
                         "relative_path": rel_path})
            manifest.append(info)

    # Access requirements (conditions for use, controlled access) attach to entities and
    # are inherited downward. A copy is a NEW entity under a new parent, so it does not
    # carry the origin's requirement - it inherits whatever applies at the destination.
    # So the question is not "is the origin restricted?" but "would the copy end up less
    # protected than the original?". Only Governance (ACT) can create or attach an access
    # requirement; neither this script nor folder admin can, so a gap is always a handoff.
    restricted = [m["file_id"] for m in manifest if m.get("restriction_level", "OPEN") != "OPEN"]
    if restricted:
        try:
            dest_level = restriction_level(syn, dest_id)
        except SynapseHTTPError as e:
            dest_level = None
            issues.append(_issue(
                "ERROR", "destination_id",
                f"{label}: {len(restricted)} origin file(s) have access requirements, and the "
                f"destination's own restriction level could not be read ({_why(e)}), so there is no "
                "way to tell whether the copies would stay protected. Stop and ask Governance.",
                dest_id))
        if dest_level == "OPEN":
            issues.append(_issue(
                "ERROR", "origin_id",
                f"{label}: {len(restricted)} file(s) have access requirements but the destination is "
                "OPEN - the copies would lose the restriction. Ask Governance to apply the access "
                "requirement to the destination folder BEFORE copying, then run the audit again.",
                restricted[:10]))
        elif dest_level is not None:
            issues.append(_issue(
                "WARNING", "origin_id",
                f"{label}: {len(restricted)} file(s) have access requirements and the destination is "
                f"{dest_level}, so the copies will be restricted. This script cannot tell whether it is "
                "the SAME requirement - confirm with Governance before you copy.", restricted[:10]))

    issues += match_existing_copies(syn, dest_id, manifest, claimed, label)

    row_plan = {"origin_id": origin_id, "origin_name": origin["name"],
                "destination_id": dest_id, "destination_name": dest["name"],
                "destination_path": row.get("destination_path", ""),
                "destination_storage_location_id": dest_storage,
                "destination_benefactor_id": get_benefactor(syn, dest_id),
                "items": items, "file_count": len(manifest),
                "total_bytes": sum(m["content_size"] or 0 for m in manifest),
                "already_copied": sum(1 for m in manifest if m.get("copy_id")),
                "bytes_to_copy": sum(m["content_size"] or 0 for m in manifest if not m.get("copy_id"))}
    return row_plan, issues, manifest


_MANIFEST_COLUMNS = ["origin_id", "destination_id", "top_level_item_id", "relative_path", "file_id", "file_name",
                     "parent_id", "storage_location_id", "content_md5", "content_size",
                     # the copy, and (after verification) what it looks like
                     "copy_id", "copy_parent_id", "copy_storage_location_id", "copy_content_md5"]


def write_manifest(path, manifest):
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_MANIFEST_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(manifest)


def print_report(issues):
    if not issues:
        print("No issues found.")
        return
    for issue in issues:
        print(f"{issue['level']}: [{issue['column']}] {issue['message']} (value: {issue['value']!r})")


# ==============================================================================
# Copying (only runs when dry_run is False)
# ==============================================================================

def ensure_folders(rel_dir, folder_ids):
    """synID of rel_dir under the destination (folder_ids[""]), creating any missing folders."""
    if rel_dir not in folder_ids:
        parent_id = ensure_folders(os.path.dirname(rel_dir), folder_ids)
        # create_or_update (the default) returns the existing folder if one has this name
        folder_ids[rel_dir] = Folder(name=os.path.basename(rel_dir), parent_id=parent_id).store().id
    return folder_ids[rel_dir]


def _worth_retrying(e):
    """
    Retry a dropped connection or a server-side error; don't retry "you don't have
    access" or "bad request", which will fail again just as fast three times over.
    """
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status is None:
        return True  # timeout, reset connection, DNS - transient until shown otherwise
    return status == 429 or status >= 500


def _download_and_upload(m, parent_id, download_dir):
    """
    Download one file and upload it under parent_id. Returns the copy's synID. The
    local download is deleted whether or not the upload worked, so a retry starts
    clean and only one file is ever on disk.
    """
    source = File(id=m["file_id"], path=download_dir, if_collision="overwrite.local").get()
    try:
        # create_or_update=False: fail rather than add a version to a same-named file
        return File(path=source.path, name=source.name, parent_id=parent_id, annotations=source.annotations,
                    description=source.description, create_or_update=False).store().id
    finally:
        if source.path and os.path.isfile(source.path):
            os.remove(source.path)


def _already_landed(syn, m, parent_id):
    """
    An attempt can fail after Synapse has already stored the file - a timeout waiting
    for the response, say. Because create_or_update=False, a blind retry would then
    fail forever on a name clash. So before retrying, look for a file of that name
    already in place: return its synID if its MD5 matches, else None.
    """
    try:
        existing_id = syn.findEntityId(m["file_name"], parent_id)
        if existing_id and file_info(syn, existing_id)["content_md5"] == m["content_md5"]:
            return existing_id
    except Exception:
        pass  # this is a best-effort check; a failure here just means "retry normally"
    return None


def copy_row(syn, row_plan, manifest, run_dir, ticket_id, download_dir):
    """
    Download each not-yet-copied file in this row and upload it to the same relative
    path under the destination, with the same name, annotations and description. One
    file at a time; the local download is deleted after each upload. Each file is
    retried a few times on a transient error. Stops at the first file that will not
    copy, or whose copy's MD5 or storage location doesn't match. Returns True if all
    copied; a stopped run is resumable, since completed copies are recorded.
    """
    dest_id, dest_storage = row_plan["destination_id"], str(row_plan["destination_storage_location_id"])
    to_copy = [m for m in manifest if m["origin_id"] == row_plan["origin_id"] and not m["copy_id"]]
    folder_ids = {"": dest_id}
    os.makedirs(download_dir, exist_ok=True)
    for n, m in enumerate(to_copy, start=1):
        print(f"  [{n}/{len(to_copy)}] {m['relative_path']} ({(m['content_size'] or 0) / 1e9:.2f} GB)")
        try:
            parent_id = ensure_folders(os.path.dirname(m["relative_path"]), folder_ids)
        except Exception as e:
            _log_action(run_dir, ticket_id, "folder_failed", file_id=m["file_id"],
                        relative_path=m["relative_path"], error=f"{type(e).__name__}: {e}")
            print(f"\nStopping: couldn't create the folders for '{m['relative_path']}' "
                  f"({type(e).__name__}: {e}).")
            return False

        copy_id = None
        for attempt in range(1, _MAX_COPY_ATTEMPTS + 1):
            try:
                copy_id = _download_and_upload(m, parent_id, download_dir)
                break
            except Exception as e:
                _log_action(run_dir, ticket_id, "copy_attempt_failed", file_id=m["file_id"],
                            relative_path=m["relative_path"], attempt=attempt,
                            error=f"{type(e).__name__}: {e}")
                copy_id = _already_landed(syn, m, parent_id)
                if copy_id:
                    print(f"      attempt {attempt} errored, but a matching copy ({copy_id}) is already in "
                          "the destination - carrying on.")
                    break
                last = attempt == _MAX_COPY_ATTEMPTS or not _worth_retrying(e)
                if last:
                    print(f"\nStopping at '{m['relative_path']}' after {attempt} attempt(s): "
                          f"{type(e).__name__}: {e}")
                    return False
                print(f"      attempt {attempt} failed ({type(e).__name__}: {e}); "
                      f"retrying in {_RETRY_WAIT_SECONDS}s")
                time.sleep(_RETRY_WAIT_SECONDS)

        try:
            info = file_info(syn, copy_id)
        except Exception as e:
            _log_action(run_dir, ticket_id, "verify_failed", file_id=m["file_id"], copy_id=copy_id,
                        error=f"{type(e).__name__}: {e}")
            print(f"\nStopping: copied {m['file_id']} to {copy_id} but couldn't read the copy back to check "
                  f"it ({type(e).__name__}: {e}). Re-run to pick up from here.")
            return False
        if info["content_md5"] != m["content_md5"] or str(info["storage_location_id"]) != dest_storage:
            _log_action(run_dir, ticket_id, "copy_mismatch", file_id=m["file_id"], copy_id=copy_id,
                        content_md5=m["content_md5"], copy_content_md5=info["content_md5"],
                        copy_storage_location_id=info["storage_location_id"])
            print(f"Stopping: copy {copy_id} of {m['file_id']} has MD5 {info['content_md5']} (expected "
                  f"{m['content_md5']}) and storage location {info['storage_location_id']} (expected {dest_storage}).")
            return False
        m["copy_id"] = copy_id
        _log_action(run_dir, ticket_id, "copy", file_id=m["file_id"], copy_id=copy_id,
                    relative_path=m["relative_path"], content_md5=m["content_md5"])
    print(f"Copied {len(to_copy)} file(s) from {row_plan['origin_id']} to {dest_id}.")
    return True


def verify_copies(syn, row_plans, manifest):
    """
    Every original has a copy with the same MD5, in the destination's storage location,
    getting its sharing settings from the destination. Returns (manifest_after, issues).
    """
    by_origin = {p["origin_id"]: p for p in row_plans}
    after, issues = [], []
    for m in manifest:
        plan = by_origin[m["origin_id"]]
        row = dict(m)
        after.append(row)
        if not m["copy_id"]:
            issues.append(_issue("ERROR", "verify", f"{m['file_id']} ('{m['relative_path']}') has no copy", ""))
            continue
        info = file_info(syn, m["copy_id"])
        row.update({"copy_parent_id": info["parent_id"], "copy_storage_location_id": info["storage_location_id"],
                    "copy_content_md5": info["content_md5"]})
        if info["content_md5"] != m["content_md5"]:
            issues.append(_issue("ERROR", "verify", f"copy {m['copy_id']} of {m['file_id']} has a different MD5",
                                 (m["content_md5"], info["content_md5"])))
        if str(info["storage_location_id"]) != str(plan["destination_storage_location_id"]):
            issues.append(_issue("ERROR", "verify", f"copy {m['copy_id']} is not in the destination storage location",
                                 info["storage_location_id"]))
        benefactor_id = get_benefactor(syn, m["copy_id"])
        if benefactor_id != plan["destination_benefactor_id"]:
            issues.append(_issue("ERROR", "verify",
                                 f"copy {m['copy_id']} gets its sharing settings from {benefactor_id}, not the "
                                 f"destination's ({plan['destination_benefactor_id']})", benefactor_id))
    return after, issues


# ==============================================================================
# Entry point
# ==============================================================================

def main(config):
    # A long run is normally watched through `tee` or `tail -f`. Python block-buffers
    # stdout when it isn't a terminal, which makes a working run look frozen for
    # minutes at a time; line buffering keeps the log honest.
    sys.stdout.reconfigure(line_buffering=True)

    rows, plan_issues = load_plan(config["plan_csv"])
    print(f"=== Copy plan: {len(rows)} row(s) from {config['plan_csv']} ===")
    for r in rows:
        print(f"  {r['origin_id']} -> {r['destination_id']}  {r.get('destination_path', '')}")
    if any(i["level"] == "ERROR" for i in plan_issues):
        print_report(plan_issues)
        return

    dry_run, dry_run_source = resolve_dry_run(config)
    script_path, script_md5 = script_fingerprint()
    print(f"dry_run={dry_run} (from {dry_run_source}); script md5 {script_md5}")

    syn = login_once()
    run_dir = make_run_dir(config["ticket_id"])
    _log_action(run_dir, config["ticket_id"], "run_start", script_path=script_path,
                script_md5=script_md5, dry_run=dry_run, plan_csv=os.path.abspath(config["plan_csv"]))

    print("\n=== Audit (read-only) ===")
    row_plans, all_issues, manifest_before, names_claimed = [], list(plan_issues), [], {}
    for row in rows:
        try:
            row_plan, issues, manifest = audit_row(syn, row, names_claimed)
        except Exception as e:  # one bad row shouldn't end the run with a traceback
            all_issues.append(_issue("ERROR", "plan_csv",
                                     f"{row['origin_id']} -> {row['destination_id']}: couldn't audit this row "
                                     f"({type(e).__name__}: {e}). Nothing was changed.", row["origin_id"]))
            continue
        all_issues += issues
        manifest_before += manifest
        if row_plan:
            row_plans.append(row_plan)
            print(f"  {row_plan['origin_id']} '{row_plan['origin_name']}' -> {row_plan['destination_id']} "
                  f"'{row_plan['destination_name']}': {len(row_plan['items'])} item(s), "
                  f"{row_plan['file_count']} file(s), {row_plan['total_bytes'] / 1e9:.1f} GB, "
                  f"{row_plan['already_copied']} already copied, "
                  f"{row_plan['bytes_to_copy'] / 1e9:.1f} GB to copy")

    # One file is downloaded at a time, so there must be room for the largest one.
    download_dir = config["download_dir"] or os.path.join(run_dir, "_downloads")
    os.makedirs(download_dir, exist_ok=True)
    largest = max((m["content_size"] or 0 for m in manifest_before if not m["copy_id"]), default=0)
    free = shutil.disk_usage(download_dir).free
    if free < largest * 1.5:
        all_issues.append(_issue("ERROR", "download_dir",
                                 f"only {free / 1e9:.1f} GB free in {download_dir}; the largest file to copy "
                                 f"is {largest / 1e9:.1f} GB", download_dir))

    manifest_path = os.path.join(run_dir, "manifest_before.csv")
    write_manifest(manifest_path, manifest_before)
    print(f"\nWrote {len(manifest_before)} file(s) to {manifest_path}")

    print("\n=== Validation report ===")
    print_report(all_issues)

    if dry_run:
        print("\ndry_run is True - nothing was created. Once the report above looks right, start the "
              "real run with:  COPY_DATA_DRY_RUN=0 python copy_data.py")
        return
    if any(i["level"] == "ERROR" for i in all_issues):
        print("\nNot copying: fix the ERROR-level issue(s) above first.")
        return

    for plan in row_plans:
        print(f"\nCopying {plan['origin_id']} -> {plan['destination_id']}...")
        if not copy_row(syn, plan, manifest_before, run_dir, config["ticket_id"], download_dir):
            print(f"\nStopped. Copies made so far are kept and logged in {run_dir}; re-running skips them.")
            return

    print("\n=== Verification ===")
    manifest_after, verify_issues = verify_copies(syn, row_plans, manifest_before)
    write_manifest(os.path.join(run_dir, "manifest_after.csv"), manifest_after)
    print_report(verify_issues)

    print("\nThe contributor's files were not changed. Nothing was deleted.")
    print(f"Done. Run folder (manifests + audit log): {run_dir}")


if __name__ == "__main__":
    main(CONFIG)
