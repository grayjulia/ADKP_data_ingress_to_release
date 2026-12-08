"""
Reusable helpers for secure ADKP data ingress: auditing a study's Synapse
folder tree and permissions, safely creating/renaming/moving/removing staging
folders, and uploading contributor files with checksum verification and
provenance.

Business rules come from:
  - SOP "ADTR 1-1.0 Data Ingress" (Confluence AD space, page 3380641793)
  - SOP "ADTR 1-2.0 Data Release" (Confluence AD space, page 2865233921) -
    notes AD Knowledge Portal uses a nested folder structure, and individual
    ADKP studies still vary (assay subfolders, versioned ingest folders).
    THIS SCRIPT MAKES NO ASSUMPTION ABOUT FOLDER ARRANGEMENT - it audits
    whatever tree actually exists under ROOT_SYN_ID and only changes what
    FOLDER_PLAN explicitly declares. Don't add logic elsewhere in this file
    that assumes a "Staging"/"Data" pair, a fixed depth, or any particular
    naming - confirm the real arrangement for a given ticket by running this
    script's audit mode first.
  - "Sage AWS Provisioner" (Confluence IT space, page 708083719) - AWS
    environments and STS credential requirements
  - "Configuration and Maintenance Standard" (Confluence SISP space, page
    2627895297) - Sage's InfoSec requirement for "dynamic encryption of
    connections" (TLS in transit) on any production/priority system
(all fetched 2026-09-17; re-check if conventions seem to have changed).

Setup:
    pip install -r requirements.txt   # synapseclient, and boto3 only if you
                                       # hit an external/STS storage location
                                       # (see check_storage_location() below)
    Authenticate once via `synapse config` (~/.synapseConfig) or by setting
    the SYNAPSE_AUTH_TOKEN env var to a personal access token - do not
    hardcode credentials in this file.

To use: edit the CONFIG dict below (the only thing you should need to
change), then run this file directly (`python folder_setup.py`). It
always prints a validation report (current tree + permission audit +
storage-location check + proposed folder/upload changes); it only writes to
Synapse if CONFIG["dry_run"] is False and there are no ERROR-level issues.

Reading is scoped to what the plan touches (CONFIG["audit_scope"]), so pointing
root_syn_id at a large shared container does not cost a recursive walk of every
unrelated study underneath it. Nested structures are created in a single run
with the "tree" action - each folder is created before its children and its new
ID becomes the parent for the level below, so intermediate IDs never have to be
known up front.

On security:
  - All Synapse API traffic goes over HTTPS by default; login_once() asserts
    this rather than assuming it, since Sage IT has had to fix at least one
    endpoint that allowed plain HTTP (SEC-514).
  - Synapse's own managed storage already lives on Sage-operated, encrypted
    S3 behind that HTTPS-only API - for the common case (default Synapse
    storage location) this script's normal upload path already satisfies
    "encrypted in transit + at rest" with no separate AWS setup needed.
  - Direct AWS/S3 access is only relevant if a folder is bound to an
    *external* STS-enabled storage location (see SYNPY-1049) rather than
    default Synapse storage. check_storage_location() detects this per
    folder; if found, CONFIG["external_storage_confirmed"] must be
    explicitly set True (after verifying with Sage IT that the bucket is
    provisioned in the 'scicomp' AWS environment, per the AWS Provisioner
    SOP - PHI/controlled data may never live in 'sandbox') before this
    script will upload to it.
"""

import hashlib
import json
import os
from datetime import datetime, timezone

import synapseclient
from synapseclient import Folder, File, Activity

# ==============================================================================
# CONFIG - the only section you should need to edit. Everything below this is
# library code. Leave folder_plan / upload_plan empty to run in audit-only
# mode (prints the current tree + permission + storage-location report and
# changes nothing) - useful before the contributor has replied about what the
# folder structure should actually look like.
# ==============================================================================

CONFIG = {
    "dry_run": True,  # True: only print the validation report, change nothing.
                       # False: apply folder_plan/upload_plan if there are no ERROR-level issues.

    "ticket_id": "EXAMPLE-000",
    "ticket_url": "https://sagebionetworks.jira.com/browse/EXAMPLE-000",

    # Root of the subtree to audit/manage - any Synapse Project or Folder ID.
    # This script does not assume this is a "Staging" folder in any general
    # sense, or any particular depth/naming below it - it's just whatever
    # root you point it at.
    "root_syn_id": "syn00000000",

    "is_human_data": True,  # Set False only for non-human data - enforces the stricter private-folder check.

    # Set True only after confirming with Sage IT that an external storage
    # location this script is about to upload to is provisioned in the
    # 'scicomp' AWS environment with STS-only access. Leave False until
    # check_storage_location() actually reports one is in use - see the
    # module docstring's "On security" section.
    "external_storage_confirmed": False,

    # How much of the tree to read and permission-audit.
    #   "plan" (default): only the entities folder_plan/upload_plan actually touch,
    #       plus their subtrees. Use this when root_syn_id is a large shared
    #       container - auditing every unrelated study under it is slow, makes
    #       thousands of REST calls, and buries this ticket's findings in noise.
    #   "root": the entire subtree under root_syn_id. Only appropriate when
    #       root_syn_id is already scoped to one study.
    "audit_scope": "plan",

    # Declarative desired-state folder operations under root_syn_id. Each item is one of:
    #   {"action": "ensure",  "parent": "syn...", "name": "..."}                 - create if missing
    #   {"action": "tree",    "parent": "syn...", "tree": {...}}                 - create a NESTED
    #       structure in one pass. Keys are folder names; a value of None (or {})
    #       means "leaf". Each folder is created before its children, and the new
    #       folder's ID becomes the parent for the level below, so you do NOT need
    #       to know the intermediate IDs in advance. Idempotent: a level that
    #       already exists is reused, not duplicated.
    #   {"action": "rename",  "target": "syn...", "name": "..."}                 - rename in place
    #   {"action": "move",    "target": "syn...", "new_parent": "syn..."}        - reparent
    #   {"action": "remove",  "target": "syn..."}                                - delete, only if empty
    # Fill this in once the contributor responds about the folder structure they need.
    "folder_plan": [
        # {"action": "ensure", "parent": "syn00000000", "name": "example_folder_1"},
        # {"action": "tree", "parent": "syn00000000", "tree": {
        #     "example_study": {
        #         "example_public_folder": None,
        #         "example_private_folder": {
        #             "example_subfolder_1": None,
        #             "example_subfolder_2": None,
        #         },
        #     },
        # }},
    ],

    # Declarative permission changes, applied AFTER folder_plan so folders created
    # in the same run can be referenced by path. Each item:
    #   {"target_path": "study/private_folder",   # path from folder_plan's tree, OR
    #    "target": "syn...",                      # an existing folder ID
    #    "private": True,                         # strip PUBLIC + AUTHENTICATED_USERS
    #    "contributors": ["0000000"],             # Synapse profile IDs
    #    "access_level": "edit"}                  # "edit" (DEFAULT) or "edit_and_delete"
    #
    # "edit" is the default on purpose: most contributors should be able to upload
    # and update their own files but NOT delete. Only set "edit_and_delete" when a
    # contributor genuinely needs to remove files, and say why in the ticket.
    #
    # Note on inheritance: setting permissions on a folder that currently inherits
    # creates a LOCAL ACL seeded from its benefactor, so existing admin/team access
    # is carried over rather than dropped - only the principals named here change.
    "permission_plan": [
        # {"target_path": "example_study/example_private_folder",
        #  "private": True,
        #  "contributors": ["0000000"],
        #  "access_level": "edit"},
    ],

    # Files to upload once target folders exist. Each item:
    #   {"target_folder_id": "syn...", "local_dir": "/path/to/files"}
    # or, to reference a folder created by folder_plan above by name:
    #   {"target_folder_name": "example_folder_1", "under": "syn00000000", "local_dir": "/path/to/files"}
    "upload_plan": [
        # {"target_folder_name": "example_folder_1", "under": "syn00000000", "local_dir": "/path/to/raw"},
    ],
}

# ==============================================================================
# SOP / SECURITY REFERENCE - condensed notes used in report messages below.
# ==============================================================================

# Synapse's reserved principal IDs (per Synapse REST API docs) - used to flag
# accidental public/broad exposure on what should be a private staging folder.
PUBLIC_PRINCIPAL_ID = 273949
AUTHENTICATED_USERS_PRINCIPAL_ID = 273948
_BROAD_PRINCIPAL_IDS = {PUBLIC_PRINCIPAL_ID, AUTHENTICATED_USERS_PRINCIPAL_ID}

# Access types that count as "can see/download the data" for the purposes of
# the private-staging-folder check below.
_EXPOSING_ACCESS_TYPES = {"READ", "DOWNLOAD"}

# Synapse access-type presets. "edit" is the default for contributors; it allows
# upload and update but NOT deletion. "edit_and_delete" adds DELETE and should be
# the documented exception, not the norm.
ACCESS_LEVELS = {
    "edit": ["READ", "DOWNLOAD", "CREATE", "UPDATE"],
    "edit_and_delete": ["READ", "DOWNLOAD", "CREATE", "UPDATE", "DELETE"],
}
DEFAULT_ACCESS_LEVEL = "edit"

SOP_NOTES = {
    "staging_private": "Staging folders must always remain Private. ADKP's backend Project uses "
        "folder-level local sharing for the Staging folder regardless of whether the data is human "
        "or not - add the uploader's Synapse username directly to the Staging folder with 'edit' "
        "(or 'edit and delete') access. (ADTR 1-1.0 5.4.2)",
    "no_release_before_governance": "Never release (make public / apply Access Requirements) "
        "before the linked PCO governance ticket(s) are closed. Staging folders don't need "
        "ARs because they must always remain Private. (ADTR 1-1.0 5.3)",
    "remove_only_if_empty": "Never remove a folder that still has files or sub-folders in it - "
        "surface it as an issue for a human to resolve instead of silently deleting contents.",
    "aws_phi_environment": "PHI and other controlled-access data may only live in the 'scicomp' AWS "
        "environment, never 'sandbox'. Programmatic access must use short-lived STS credentials, "
        "never long-lived IAM keys, and MFA is required for any human AWS console/CLI access. "
        "(Sage AWS Provisioner)",
    "folder_arrangement_varies": "ADKP studies don't all share one folder layout (nested "
        "Staging/Data, assay subfolders, versioned vN_ingest folders). Don't assume this ticket's "
        "arrangement matches another one - always audit the actual current tree first. (ADTR 1-2.0 5)",
}

AUDIT_LOG_PATH = os.path.join(os.path.dirname(__file__), "ingress_audit_log.jsonl")


# ==============================================================================
# Setup - runs exactly once per invocation, from main() at the bottom.
# ==============================================================================

def login_once(auth_token=None):
    """
    Log in to Synapse exactly once for this run. Falls back to ~/.synapseConfig
    or the SYNAPSE_AUTH_TOKEN env var if auth_token is None. Asserts the
    connection is HTTPS rather than assuming it - see module docstring.
    """
    syn = synapseclient.Synapse()
    syn.login(authToken=auth_token)
    if not syn.repoEndpoint.startswith("https://"):
        raise RuntimeError(
            f"Refusing to proceed: Synapse repoEndpoint is not HTTPS ({syn.repoEndpoint!r}). "
            "Human data must only be transferred over an encrypted connection."
        )
    return syn


def _log_action(ticket_id, action, **fields):
    """Append one JSON line to the local audit log. Never pass file contents or PHI fields in here."""
    record = {"timestamp": datetime.now(timezone.utc).isoformat(), "ticket": ticket_id,
              "action": action, **fields}
    with open(AUDIT_LOG_PATH, "a") as f:
        f.write(json.dumps(record) + "\n")


# ==============================================================================
# Tree + permission audit
# ==============================================================================

def get_subtree(syn, root_id, max_depth=None):
    """
    Recursively walk a Synapse container and return a tree dict:
    {"id", "name", "type", "children": [...], "file_count"}. Makes no
    assumption about depth or naming - just reports what's actually there.

    max_depth limits how far down to walk (0 = this entity only, None =
    unlimited). Always pass a bound, or scope root_id tightly, when the root
    could be a large shared container.
    """
    root = syn.get(root_id, downloadFile=False)
    node = {"id": root_id, "name": root.name, "type": type(root).__name__, "children": [], "file_count": 0}
    if max_depth is not None and max_depth <= 0:
        node["truncated"] = True
        return node
    for child in syn.getChildren(root_id):
        if child["type"] == "org.sagebionetworks.repo.model.Folder":
            node["children"].append(
                get_subtree(syn, child["id"], None if max_depth is None else max_depth - 1))
        else:
            node["file_count"] += 1
    return node


def print_tree(node, indent=0):
    label = f"{node['name']} ({node['id']})"
    if node["file_count"]:
        label += f" - {node['file_count']} file(s)"
    if node.get("truncated"):
        label += " - [not expanded]"
    print("  " * indent + label)
    for child in node["children"]:
        print_tree(child, indent + 1)


def describe_arrangement(node):
    """
    Best-effort, informational-only description of the observed tree shape -
    NOT used to drive any branching logic elsewhere in this file. Just a
    sanity-check aid for the human reviewing the report, per
    SOP_NOTES['folder_arrangement_varies'].
    """
    depths = []

    def _walk(n, depth):
        depths.append(depth)
        for child in n["children"]:
            _walk(child, depth + 1)

    _walk(node, 0)
    max_depth = max(depths)
    child_names = [c["name"] for c in node["children"]]
    looks_versioned = all(n.lower().startswith("v") and any(ch.isdigit() for ch in n) for n in child_names) \
        if child_names else False

    if not node["children"] and node["file_count"] == 0:
        return "Empty container - no existing structure to infer from."
    if looks_versioned:
        return f"Top-level children look like versioned release folders ({child_names}) rather than a Staging/Data pair."
    if max_depth <= 1:
        return "Flat/shallow structure (children hold files directly, little or no nesting)."
    return f"Nested structure, {max_depth} level(s) deep under the root."


def _is_empty(node):
    return node["file_count"] == 0 and not node["children"]


def _find_by_id(node, entity_id):
    if node["id"] == entity_id:
        return node
    for child in node["children"]:
        found = _find_by_id(child, entity_id)
        if found:
            return found
    return None


def get_acl(syn, entity_id):
    """
    Return (benefactor_id, acl) for an entity - the benefactor is the entity that
    actually owns the ACL in effect here (itself, if it has a local ACL, otherwise
    the nearest ancestor that does). This is how Synapse resolves ACL inheritance.
    """
    benefactor_id = syn.restGET(f"/entity/{entity_id}/benefactor")["id"]
    acl = syn.restGET(f"/entity/{benefactor_id}/acl")
    return benefactor_id, acl


def audit_permissions(syn, root_id, expect_private=True, max_depth=None):
    """
    Walk the subtree under root_id and flag any folder whose effective ACL grants
    READ/DOWNLOAD to PUBLIC or AUTHENTICATED_USERS - i.e. any folder that isn't
    actually private, when expect_private is True. Returns a list of issue dicts
    (column/level/value/message, matching the other tool's report format).

    max_depth bounds the walk (0 = check root_id's own ACL and stop, None =
    unlimited). This costs two REST calls per folder visited, so an unbounded
    walk of a large shared container is expensive - bound it, or point root_id
    at a single study.
    """
    issues = []

    def _walk(entity_id, name, depth):
        benefactor_id, acl = get_acl(syn, entity_id)
        for ra in acl.get("resourceAccess", []):
            if ra["principalId"] in _BROAD_PRINCIPAL_IDS and _EXPOSING_ACCESS_TYPES & set(ra["accessType"]):
                level = "ERROR" if expect_private else "WARNING"
                principal = "PUBLIC" if ra["principalId"] == PUBLIC_PRINCIPAL_ID else "AUTHENTICATED_USERS"
                issues.append({
                    "column": name, "level": level, "value": entity_id,
                    "message": f"{principal} has {sorted(_EXPOSING_ACCESS_TYPES & set(ra['accessType']))} "
                               f"via benefactor {benefactor_id} - {SOP_NOTES['staging_private']}",
                })
        if max_depth is not None and depth >= max_depth:
            return
        for child in syn.getChildren(entity_id):
            if child["type"] == "org.sagebionetworks.repo.model.Folder":
                _walk(child["id"], child["name"], depth + 1)

    _walk(root_id, root_id, 0)
    return issues


# ==============================================================================
# Storage location check (default Synapse storage vs. external/STS S3)
# ==============================================================================

def check_storage_location(syn, folder_id):
    """
    Ask Synapse what storage backs uploads to this folder. Returns a dict
    describing whether it's Synapse's own default storage (S3 behind the
    HTTPS API, already satisfying "encrypted in transit + at rest") or an
    external/STS-enabled storage location that this script would need
    explicit sign-off to use (see CONFIG["external_storage_confirmed"] and
    the module docstring's "On security" section).
    """
    dest = syn.restGET(f"/entity/{folder_id}/uploadDestination", endpoint=syn.fileHandleEndpoint)
    concrete_type = dest.get("concreteType", "")
    sts_enabled = bool(dest.get("stsEnabled", False))
    is_default_synapse_storage = concrete_type.endswith("S3UploadDestination") and not sts_enabled
    return {
        "folder_id": folder_id,
        "concrete_type": concrete_type,
        "sts_enabled": sts_enabled,
        "is_default_synapse_storage": is_default_synapse_storage,
    }


def audit_storage_locations(syn, folder_ids, external_storage_confirmed):
    """Run check_storage_location() over a set of folders and turn the results into report issues."""
    issues = []
    for folder_id in folder_ids:
        info = check_storage_location(syn, folder_id)
        if not info["is_default_synapse_storage"] and not external_storage_confirmed:
            issues.append({
                "column": folder_id, "level": "ERROR", "value": info["concrete_type"],
                "message": f"{folder_id} uses non-default storage (sts_enabled={info['sts_enabled']}) - "
                           f"confirm with Sage IT this is provisioned in 'scicomp' with STS-only access "
                           f"({SOP_NOTES['aws_phi_environment']}), then set "
                           f"CONFIG['external_storage_confirmed'] = True to proceed.",
            })
    return issues


# ==============================================================================
# Folder plan (create/rename/move/remove/tree)
#
# Planning uses TARGETED lookups (one getChildren per parent actually named by
# the plan), never a full recursive walk of root_syn_id. Pointing this script at
# a large shared container must not cost a scan of every unrelated study in it.
# ==============================================================================

def list_child_folders(syn, parent_id, cache=None):
    """Return {name: child_dict} for the immediate Folder children of parent_id."""
    if cache is not None and parent_id in cache:
        return cache[parent_id]
    children = {c["name"]: c for c in syn.getChildren(parent_id, includeTypes=["folder"])}
    if cache is not None:
        cache[parent_id] = children
    return children


def is_empty_container(syn, entity_id):
    """True if entity_id has no children of any type. Streams - stops at the first child."""
    for _ in syn.getChildren(entity_id):
        return False
    return True


def plan_tree(syn, parent_id, tree, cache):
    """
    Expand a nested {name: subtree_or_None} spec into a depth-first, pre-order list
    of 'ensure' ops covering only the folders that are actually MISSING.

    Each op names its parent one of two ways:
      "parent"      - a concrete syn ID, when the parent already exists
      "parent_path" - the slash-joined path of a folder created earlier in this
                      same list, resolved at apply time
    A folder that already exists is reused, and its real ID is handed to the level
    below, which is what makes the whole thing idempotent and re-runnable.
    """
    ops = []

    def _walk(node, parent, path_prefix):
        if not node:
            return
        for name, children in node.items():
            path = f"{path_prefix}/{name}" if path_prefix else name
            existing = list_child_folders(syn, parent, cache).get(name) if parent else None
            if existing is not None:
                _walk(children, existing["id"], path)
                continue
            op = {"action": "ensure", "name": name, "path": path}
            if parent:
                op["parent"] = parent
            else:
                op["parent_path"] = path_prefix
            ops.append(op)
            # Children of a folder that does not exist yet cannot exist either.
            _walk(children, None, path)

    _walk(tree, parent_id, "")
    return ops


def plan_folder_changes(syn, folder_plan, cache=None):
    """
    Resolve folder_plan against what is actually in Synapse. Returns (ops, issues):
    ops is the list of concrete actions to apply, in order; issues is a list of
    ERROR/WARNING dicts (e.g. "remove" targeting a non-empty folder).
    """
    cache = {} if cache is None else cache
    ops = []
    issues = []

    def _err(step, message):
        issues.append({"column": "folder_plan", "level": "ERROR", "value": step, "message": message})

    def _get(entity_id):
        try:
            return syn.get(entity_id, downloadFile=False)
        except Exception:
            return None

    for step in folder_plan:
        action = step.get("action")
        if action == "ensure":
            if step["name"] in list_child_folders(syn, step["parent"], cache):
                continue  # already exists - nothing to do
            ops.append({**step, "path": step["name"]})
        elif action == "tree":
            if _get(step["parent"]) is None:
                _err(step, f"tree parent {step['parent']} not found")
                continue
            ops.extend(plan_tree(syn, step["parent"], step["tree"], cache))
        elif action == "rename":
            if _get(step["target"]) is None:
                _err(step, f"rename target {step['target']} not found")
                continue
            ops.append(step)
        elif action == "move":
            if _get(step["target"]) is None:
                _err(step, f"move target {step['target']} not found")
                continue
            if _get(step["new_parent"]) is None:
                _err(step, f"move new_parent {step['new_parent']} not found")
                continue
            ops.append(step)
        elif action == "remove":
            if _get(step["target"]) is None:
                _err(step, f"remove target {step['target']} not found")
                continue
            if not is_empty_container(syn, step["target"]):
                _err(step, f"{step['target']} is not empty - {SOP_NOTES['remove_only_if_empty']}")
                continue
            ops.append(step)
        else:
            _err(step, f"unknown action {action!r}")

    return ops, issues


def describe_ops(ops):
    """One human-readable line per planned op, for the dry-run report."""
    lines = []
    for step in ops:
        if step["action"] == "ensure":
            parent = step.get("parent") or f"<{step['parent_path']}>"
            lines.append(f"create folder {step.get('path', step['name'])!r} under {parent}")
        elif step["action"] == "rename":
            lines.append(f"rename {step['target']} -> {step['name']!r}")
        elif step["action"] == "move":
            lines.append(f"move {step['target']} -> parent {step['new_parent']}")
        elif step["action"] == "remove":
            lines.append(f"remove {step['target']} (verified empty)")
    return lines


def apply_folder_changes(syn, ops, ticket_id):
    """
    Execute the resolved folder operations from plan_folder_changes(), in order.
    Returns created_by_name, keyed both by (parent_id, name) and by path, so
    upload targets can be referenced either way.
    """
    created_by_name = {}
    created_paths = {}
    for step in ops:
        action = step["action"]
        if action == "ensure":
            parent = step.get("parent") or created_paths[step["parent_path"]]
            folder = syn.store(Folder(step["name"], parent=parent))
            created_by_name[(parent, step["name"])] = folder.id
            if "path" in step:
                created_paths[step["path"]] = folder.id
                created_by_name[step["path"]] = folder.id
            _log_action(ticket_id, "folder_ensure", entity_id=folder.id, parent=parent, name=step["name"],
                        path=step.get("path"))
        elif action == "rename":
            entity = syn.get(step["target"], downloadFile=False)
            entity.name = step["name"]
            syn.store(entity)
            _log_action(ticket_id, "folder_rename", entity_id=step["target"], new_name=step["name"])
        elif action == "move":
            entity = syn.get(step["target"], downloadFile=False)
            entity.parentId = step["new_parent"]
            syn.store(entity)
            _log_action(ticket_id, "folder_move", entity_id=step["target"], new_parent=step["new_parent"])
        elif action == "remove":
            syn.delete(step["target"])
            _log_action(ticket_id, "folder_remove", entity_id=step["target"])
    return created_by_name


def resolve_upload_targets(syn, upload_plan, created_by_name, cache=None):
    """
    Resolve each upload_plan entry to a concrete target_folder_id, using an explicit
    target_folder_id, a path created by apply_folder_changes(), or a
    (target_folder_name, under) pair looked up directly in Synapse.
    """
    cache = {} if cache is None else cache
    resolved = []
    issues = []
    for entry in upload_plan:
        if "target_folder_id" in entry:
            resolved.append(dict(entry))
            continue
        name = entry["target_folder_name"]
        under = entry.get("under")
        folder_id = created_by_name.get(name) or created_by_name.get((under, name))
        if folder_id is None and under:
            existing = list_child_folders(syn, under, cache).get(name)
            folder_id = existing["id"] if existing else None
        if folder_id is None:
            issues.append({"column": "upload_plan", "level": "ERROR", "value": entry,
                            "message": f"could not resolve folder {name!r} under {under} - "
                                       f"check folder_plan creates it"})
            continue
        resolved.append({**entry, "target_folder_id": folder_id})
    return resolved, issues


# ==============================================================================
# Permission plan
# ==============================================================================

def plan_permission_changes(syn, permission_plan, cache=None):
    """
    Validate permission_plan. Returns (ops, issues). A target named by path may not
    exist yet at plan time (folder_plan creates it in the same run), which is fine -
    it is resolved at apply time. A target named by ID must already exist.
    """
    cache = {} if cache is None else cache
    ops, issues = [], []

    def _err(step, message):
        issues.append({"column": "permission_plan", "level": "ERROR", "value": step, "message": message})

    for step in permission_plan:
        level = step.get("access_level", DEFAULT_ACCESS_LEVEL)
        if level not in ACCESS_LEVELS:
            _err(step, f"unknown access_level {level!r} - expected one of {sorted(ACCESS_LEVELS)}")
            continue
        if "target" not in step and "target_path" not in step:
            _err(step, "needs either 'target' (syn ID) or 'target_path'")
            continue
        if "target" in step:
            try:
                syn.get(step["target"], downloadFile=False)
            except Exception:
                _err(step, f"permission target {step['target']} not found")
                continue
        contributors = [str(c) for c in step.get("contributors", [])]
        if not contributors and not step.get("private"):
            _err(step, "no contributors and private is not set - nothing to do")
            continue
        if level == "edit_and_delete":
            issues.append({"column": "permission_plan", "level": "WARNING", "value": step,
                           "message": "granting edit AND DELETE - confirm the contributor actually "
                                      "needs to remove files; 'edit' is the default for a reason"})
        ops.append({**step, "access_level": level, "contributors": contributors})

    return ops, issues


def describe_permission_ops(ops):
    lines = []
    for step in ops:
        target = step.get("target") or f"<{step['target_path']}>"
        if step.get("private"):
            lines.append(f"{target}: remove PUBLIC + AUTHENTICATED_USERS (make private)")
        for c in step["contributors"]:
            lines.append(f"{target}: grant {c} {step['access_level']} "
                         f"{ACCESS_LEVELS[step['access_level']]}")
    return lines


def apply_permission_changes(syn, ops, created_by_name, ticket_id):
    """
    Apply the planned ACL changes. Setting permissions on a folder that inherits
    creates a local ACL seeded from its benefactor, so admin/team access already in
    effect is preserved; only the principals named here are changed.
    """
    issues = []
    for step in ops:
        target = step.get("target") or created_by_name.get(step.get("target_path"))
        if target is None:
            issues.append({"column": "permission_plan", "level": "ERROR", "value": step,
                           "message": f"could not resolve permission target "
                                      f"{step.get('target_path')!r} - check folder_plan creates it"})
            continue
        if step.get("private"):
            for principal_id in sorted(_BROAD_PRINCIPAL_IDS):
                syn.setPermissions(target, str(principal_id), accessType=[])
                _log_action(ticket_id, "acl_revoke", entity_id=target, principal=str(principal_id))
        access = ACCESS_LEVELS[step["access_level"]]
        for contributor in step["contributors"]:
            syn.setPermissions(target, contributor, accessType=list(access))
            _log_action(ticket_id, "acl_grant", entity_id=target, principal=contributor,
                        access_level=step["access_level"], access=access)
    return issues


# ==============================================================================
# Upload
# ==============================================================================

def compute_md5(path, chunk_size=8 * 1024 * 1024):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload_files(syn, target_folder_id, local_dir, ticket_id, ticket_url):
    """
    Upload every file in local_dir (recursively) to target_folder_id via Synapse's
    normal storage path (synapseclient handles multipart upload for large files,
    and transparently uses STS/external storage under the hood when the folder is
    configured for it - see check_storage_location() for the pre-flight gate on
    that). Skips files whose name and MD5 already match an existing file in that
    folder (idempotent re-run). Verifies the checksum Synapse reports back matches
    the local one, and attaches provenance (Activity) referencing the ticket.
    Logs each action.
    """
    existing_by_name = {}
    for child in syn.getChildren(target_folder_id):
        if child["type"] == "org.sagebionetworks.repo.model.FileEntity":
            existing_by_name[child["name"]] = child["id"]

    results = []
    for dirpath, _, filenames in os.walk(local_dir):
        for filename in filenames:
            local_path = os.path.join(dirpath, filename)
            local_md5 = compute_md5(local_path)

            existing_id = existing_by_name.get(filename)
            if existing_id is not None:
                existing = syn.get(existing_id, downloadFile=False)
                if getattr(existing, "md5", None) == local_md5:
                    results.append({"file": filename, "status": "skipped_unchanged", "entity_id": existing_id})
                    continue

            activity = Activity(
                name=f"Data ingress for {ticket_id}",
                description=f"Uploaded per data contribution ticket {ticket_url}",
            )
            entity = syn.store(File(local_path, parent=target_folder_id), activity=activity)

            if entity.md5 != local_md5:
                raise RuntimeError(
                    f"Checksum mismatch after upload for {filename}: local={local_md5} synapse={entity.md5}"
                )

            _log_action(ticket_id, "file_upload", entity_id=entity.id, filename=filename, md5=local_md5,
                        target_folder_id=target_folder_id)
            results.append({"file": filename, "status": "uploaded", "entity_id": entity.id})

    return results


def print_report(issues):
    if not issues:
        print("No issues found.")
        return
    for issue in issues:
        print(f"{issue['level']}: [{issue['column']}] {issue['message']} (value: {issue['value']!r})")


# ==============================================================================
# Audit scoping
# ==============================================================================

def _dedupe(ids):
    seen, out = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def collect_scope(syn, config, cache=None):
    """
    Work out what the plan actually touches, so the report and the permission
    audit stay proportional to this ticket instead of to whatever happens to sit
    under root_syn_id.

    Returns (full_ids, shallow_ids):
      full_ids    - existing folders this plan operates on; walked to full depth.
      shallow_ids - containers the plan only creates *into* (e.g. a shared parent
                    holding many unrelated studies); we check their own ACL and
                    stop, rather than walking every sibling study.
    """
    cache = {} if cache is None else cache
    full, shallow = [], []

    for step in config.get("folder_plan", []):
        action = step.get("action")
        if action == "ensure":
            shallow.append(step.get("parent"))
            existing = list_child_folders(syn, step["parent"], cache).get(step["name"])
            if existing:
                full.append(existing["id"])
        elif action == "tree":
            shallow.append(step.get("parent"))
            for name in step.get("tree", {}):
                existing = list_child_folders(syn, step["parent"], cache).get(name)
                if existing:
                    full.append(existing["id"])
        elif action in ("rename", "remove"):
            full.append(step.get("target"))
        elif action == "move":
            full.append(step.get("target"))
            shallow.append(step.get("new_parent"))

    for entry in config.get("upload_plan", []):
        if "target_folder_id" in entry:
            full.append(entry["target_folder_id"])
        elif entry.get("under"):
            shallow.append(entry["under"])

    full = _dedupe(full)
    shallow = [i for i in _dedupe(shallow) if i not in set(full)]
    return full, shallow


# ==============================================================================
# Entry point - one pass: log in once, audit once, then act.
# ==============================================================================

def main(config):
    syn = login_once()
    cache = {}
    scope = config.get("audit_scope", "plan")

    if scope == "root":
        full_ids, shallow_ids = [config["root_syn_id"]], []
    else:
        full_ids, shallow_ids = collect_scope(syn, config, cache)
        if not full_ids and not shallow_ids:
            full_ids = [config["root_syn_id"]]

    print(f"=== Current state (audit_scope={scope!r}) ===")
    for entity_id in full_ids:
        print_tree(get_subtree(syn, entity_id))
    for entity_id in shallow_ids:
        node = get_subtree(syn, entity_id, max_depth=0)
        print(f"{node['name']} ({node['id']}) - parent only; "
              f"contents not walked (see audit_scope)")
    if not full_ids:
        print("(nothing this plan touches exists yet)")
    else:
        print(f"\nObserved arrangement: {describe_arrangement(get_subtree(syn, full_ids[0]))}")
    print(f"({SOP_NOTES['folder_arrangement_varies']})")

    print("\n=== Permission audit ===")
    perm_issues = []
    # Folders this plan manages are held to the private-staging expectation.
    for entity_id in full_ids:
        perm_issues += audit_permissions(syn, entity_id, expect_private=True)
    # A shared parent we only create *into* is frequently public by design (a
    # portal-wide container inheriting READ from the project above it). Report
    # its exposure as a WARNING for visibility, not an ERROR - it is not this
    # ticket's folder, and it must not block creating this ticket's folders.
    for entity_id in shallow_ids:
        perm_issues += audit_permissions(syn, entity_id, expect_private=False, max_depth=0)

    print(f"\n=== Folder plan ({len(config['folder_plan'])} step(s) configured) ===")
    folder_ops, folder_issues = plan_folder_changes(syn, config["folder_plan"], cache)
    for line in describe_ops(folder_ops):
        print(f"  planned: {line}")
    if not folder_ops:
        print("  (nothing to do - everything in folder_plan already exists)")

    permission_plan = config.get("permission_plan", [])
    print(f"\n=== Permission plan ({len(permission_plan)} step(s) configured) ===")
    permission_ops, permission_issues = plan_permission_changes(syn, permission_plan, cache)
    for line in describe_permission_ops(permission_ops):
        print(f"  planned: {line}")
    if not permission_ops:
        print("  (no permission changes configured)")

    # Storage-location check covers the scoped roots plus any folder already named
    # as an explicit upload target (folders that don't exist yet get checked after
    # folder_plan is applied, right before uploading to them).
    existing_upload_targets = [e["target_folder_id"] for e in config["upload_plan"] if "target_folder_id" in e]
    storage_issues = audit_storage_locations(
        syn, _dedupe([*full_ids, *shallow_ids, *existing_upload_targets]),
        config["external_storage_confirmed"]
    )

    all_issues = perm_issues + folder_issues + permission_issues + storage_issues
    print("\n=== Validation report ===")
    print_report(all_issues)

    has_errors = any(i["level"] == "ERROR" for i in all_issues)

    if config["dry_run"]:
        print("\ndry_run is True - nothing was changed. Set CONFIG['dry_run'] = False to apply "
              "folder_plan/upload_plan once the report above looks right.")
        return

    if has_errors:
        print("\nNot applying changes: fix the ERROR-level issue(s) above first.")
        return

    created_by_name = apply_folder_changes(syn, folder_ops, config["ticket_id"])
    print(f"\nApplied {len(folder_ops)} folder change(s).")

    # Permissions come after folders so a folder created above can be named by path.
    apply_issues = apply_permission_changes(syn, permission_ops, created_by_name, config["ticket_id"])
    if apply_issues:
        print("\n=== Permission apply issues ===")
        print_report(apply_issues)
    else:
        print(f"Applied {len(describe_permission_ops(permission_ops))} permission change(s).")

    cache.clear()  # folders just created must not be served from the stale cache
    resolved_uploads, upload_issues = resolve_upload_targets(
        syn, config["upload_plan"], created_by_name, cache)
    if upload_issues:
        print("\n=== Upload target resolution issues ===")
        print_report(upload_issues)

    # Re-check storage location for any newly-created folders before uploading to them.
    new_targets = [e["target_folder_id"] for e in resolved_uploads
                   if e["target_folder_id"] not in existing_upload_targets]
    new_storage_issues = audit_storage_locations(syn, new_targets, config["external_storage_confirmed"])
    if new_storage_issues:
        print("\n=== Storage-location issues on newly created folders ===")
        print_report(new_storage_issues)
        print("\nNot uploading: resolve the storage-location issue(s) above first.")
        return

    for entry in resolved_uploads:
        print(f"\nUploading from {entry['local_dir']} to {entry['target_folder_id']}...")
        results = upload_files(syn, entry["target_folder_id"], entry["local_dir"],
                                config["ticket_id"], config["ticket_url"])
        for r in results:
            print(f"  {r['status']}: {r['file']} ({r['entity_id']})")

    # Verify what was actually built. Only the TOP of each created tree is printed -
    # printing every created path would re-print each nested folder as its own root.
    print("\n=== Post-change verification ===")
    created_roots = _dedupe([v for k, v in created_by_name.items()
                             if isinstance(k, str) and "/" not in k])
    for entity_id in created_roots or full_ids:
        print_tree(get_subtree(syn, entity_id))
    print_report([i for eid in created_roots
                  for i in audit_permissions(syn, eid, expect_private=True)])

    print(f"\nDone. Audit log: {AUDIT_LOG_PATH}")


if __name__ == "__main__":
    main(CONFIG)
