"""
Offline tests for folder_setup's nested "tree" action and audit scoping.

Runs against a fake Synapse - no network, no credentials, nothing is created.
The fixture deliberately models a LARGE shared parent (100 unrelated studies,
each with a child) so the scoping tests fail loudly if planning ever goes back
to walking the whole container.

    python test_folder_setup.py      # exit 0 = all pass
"""
import os, sys, tempfile, types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import folder_setup as fs

# Keep the test's own apply() calls out of the real run audit log.
fs.AUDIT_LOG_PATH = os.path.join(tempfile.mkdtemp(prefix="folder_setup_test_"), "audit.jsonl")

FOLDER = "org.sagebionetworks.repo.model.Folder"

class FakeSyn:
    """Minimal stand-in. Records every getChildren call so we can assert scoping."""
    def __init__(self, entities):
        self.entities = dict(entities)   # id -> {"name","parentId"}
        self.calls = []
        self._n = 0
    def getChildren(self, parent_id, includeTypes=None):
        self.calls.append(parent_id)
        for eid, e in self.entities.items():
            if e["parentId"] == parent_id:
                yield {"id": eid, "name": e["name"], "type": FOLDER}
    def get(self, eid, downloadFile=False):
        if eid not in self.entities: raise ValueError(f"404 {eid}")
        o = types.SimpleNamespace(**self.entities[eid]); o.id = eid; return o
    def store(self, folder):
        self._n += 1
        eid = f"synNEW{self._n}"
        self.entities[eid] = {"name": folder["name"], "parentId": folder["parentId"]}
        return types.SimpleNamespace(id=eid, name=folder["name"])

# A big shared container with many unrelated studies, like Models.
BASE = {"synROOT": {"name": "SharedContainer", "parentId": None}}
BASE.update({f"synOLD{i}": {"name": f"unrelated_study_{i}", "parentId": "synROOT"} for i in range(100)})
BASE.update({f"synDEEP{i}": {"name": "sub", "parentId": f"synOLD{i}"} for i in range(100)})

TREE = {"study_x": {"public_data": None,
                    "private_staging": {"meta": None, "assay_a": None, "assay_b": None}}}

def fresh(): return FakeSyn(BASE)

fails = []
def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label + (f"  -- {detail}" if detail and not cond else ""))
    if not cond: fails.append(label)

# --- 1. nested creation in ONE pass -----------------------------------------
syn = fresh()
ops, issues = fs.plan_folder_changes(syn, [{"action":"tree","parent":"synROOT","tree":TREE}])
check("1a plan has no errors", not issues, str(issues))
check("1b plans all 6 folders", len(ops) == 6, f"got {len(ops)}: {[o['path'] for o in ops]}")
paths = [o["path"] for o in ops]
check("1c pre-order: parent before child",
      paths.index("study_x") < paths.index("study_x/private_staging") <
      paths.index("study_x/private_staging/meta"), str(paths))
check("1d only top folder has a concrete parent",
      sum(1 for o in ops if "parent" in o) == 1, str(ops))

created = fs.apply_folder_changes(syn, ops, "TEST-1")
built = {}
for eid, e in syn.entities.items():
    if eid.startswith("synNEW"): built[e["name"]] = e["parentId"]
check("1e created 6 folders", len(built) == 6, str(built))
sx = created["study_x"]; st = created["study_x/private_staging"]
check("1f study_x under root", syn.entities[sx]["parentId"] == "synROOT")
check("1g staging under study_x", syn.entities[st]["parentId"] == sx)
check("1h leaves under staging",
      all(syn.entities[created[f"study_x/private_staging/{n}"]]["parentId"] == st
          for n in ("meta","assay_a","assay_b")))

# --- 2. scoping: planning must not walk the 100 unrelated studies ------------
check("2a planning only read the parent", set(syn.calls) == {"synROOT"}, str(set(syn.calls)))
check("2b one call, not 100+", syn.calls.count("synROOT") <= 2, f"{len(syn.calls)} calls")

syn2 = fresh()
full, shallow = fs.collect_scope(syn2, {"folder_plan":[{"action":"tree","parent":"synROOT","tree":TREE}],
                                        "upload_plan":[]})
check("2c nothing exists yet -> no full-depth audit", full == [], str(full))
check("2d parent audited shallowly only", shallow == ["synROOT"], str(shallow))

# --- 3. idempotency: re-run is a no-op --------------------------------------
ops2, issues2 = fs.plan_folder_changes(syn, [{"action":"tree","parent":"synROOT","tree":TREE}])
check("3a re-plan produces no ops", ops2 == [], str([o['path'] for o in ops2]))
check("3b re-plan has no errors", not issues2, str(issues2))

# --- 4. partial tree: only the missing leaf is created ----------------------
TREE2 = {"study_x": {"public_data": None,
                     "private_staging": {"meta": None, "assay_a": None,
                                         "assay_b": None, "assay_c": None}}}
ops3, _ = fs.plan_folder_changes(syn, [{"action":"tree","parent":"synROOT","tree":TREE2}])
check("4a only the new leaf is planned",
      len(ops3) == 1 and ops3[0]["path"] == "study_x/private_staging/assay_c", str([o['path'] for o in ops3]))
check("4b new leaf parented by concrete existing id", ops3[0].get("parent") == st, str(ops3[0]))

# --- 5. after creation, scope audits the study, not the container -----------
full2, shallow2 = fs.collect_scope(syn, {"folder_plan":[{"action":"tree","parent":"synROOT","tree":TREE}],
                                         "upload_plan":[]})
check("5a existing study audited at full depth", full2 == [sx], str(full2))
check("5b container still shallow-only", shallow2 == ["synROOT"], str(shallow2))

# --- 6. depth limiting ------------------------------------------------------
syn3 = fresh()
node = fs.get_subtree(syn3, "synROOT", max_depth=0)
check("6a max_depth=0 does not expand", node["children"] == [] and node.get("truncated"), str(node)[:120])
check("6b max_depth=0 made no getChildren call", syn3.calls == [], str(syn3.calls))
node1 = fs.get_subtree(fresh(), "synROOT", max_depth=1)
check("6c max_depth=1 gets children but not grandchildren",
      len(node1["children"]) == 100 and all(c["children"] == [] for c in node1["children"]))

# --- 7. errors still surface ------------------------------------------------
syn4 = fresh()
_, iss = fs.plan_folder_changes(syn4, [{"action":"tree","parent":"synMISSING","tree":TREE}])
check("7a missing tree parent is an ERROR", len(iss) == 1 and iss[0]["level"] == "ERROR", str(iss))
_, iss2 = fs.plan_folder_changes(syn4, [{"action":"remove","target":"synOLD0"}])
check("7b remove of non-empty folder blocked", len(iss2) == 1 and "not empty" in iss2[0]["message"], str(iss2))
_, iss3 = fs.plan_folder_changes(syn4, [{"action":"bogus"}])
check("7c unknown action is an ERROR", len(iss3) == 1, str(iss3))

# --- 8. permissions: defaults, presets, and ordering -------------------------
class PermSyn(FakeSyn):
    def __init__(self, entities):
        super().__init__(entities); self.perms = []
    def setPermissions(self, entity, principalId=None, accessType=None, **kw):
        self.perms.append((entity, str(principalId), list(accessType or [])))

check("8a edit is the documented default", fs.DEFAULT_ACCESS_LEVEL == "edit")
check("8b edit does NOT grant DELETE", "DELETE" not in fs.ACCESS_LEVELS["edit"],
      str(fs.ACCESS_LEVELS["edit"]))
check("8c edit_and_delete does grant DELETE", "DELETE" in fs.ACCESS_LEVELS["edit_and_delete"])

syn5 = PermSyn(BASE)
pops, piss = fs.plan_permission_changes(syn5, [
    {"target_path": "study_x/private_staging", "private": True, "contributors": ["1234567"]}])
check("8d access_level defaults to edit when omitted",
      pops[0]["access_level"] == "edit", str(pops[0]))
check("8e no errors for a path target that does not exist yet",
      not [i for i in piss if i["level"] == "ERROR"], str(piss))

fs.apply_permission_changes(syn5, pops, {"study_x/private_staging": "synSTG"}, "TEST-8")
check("8f strips PUBLIC and AUTHENTICATED_USERS",
      [p for p in syn5.perms if p[2] == []] ==
      [("synSTG", "273948", []), ("synSTG", "273949", [])], str(syn5.perms))
check("8g grants contributor exactly edit",
      ("synSTG", "1234567", ["READ", "DOWNLOAD", "CREATE", "UPDATE"]) in syn5.perms, str(syn5.perms))
check("8h contributor grant has no DELETE",
      all("DELETE" not in p[2] for p in syn5.perms), str(syn5.perms))

syn6 = PermSyn(BASE)
pops2, piss2 = fs.plan_permission_changes(syn6, [
    {"target_path": "s/x", "contributors": ["999"], "access_level": "edit_and_delete"}])
check("8i edit_and_delete warns but is allowed",
      len(pops2) == 1 and any(i["level"] == "WARNING" for i in piss2), str(piss2))

syn7 = PermSyn(BASE)
_, piss3 = fs.plan_permission_changes(syn7, [{"target_path": "s/x", "access_level": "god_mode",
                                              "contributors": ["1"]}])
check("8j unknown access_level is an ERROR",
      len(piss3) == 1 and piss3[0]["level"] == "ERROR", str(piss3))
_, piss4 = fs.plan_permission_changes(syn7, [{"target": "synMISSING", "contributors": ["1"]}])
check("8k missing ID target is an ERROR", len(piss4) == 1, str(piss4))
unresolved = fs.apply_permission_changes(syn7, [{"target_path": "nope", "contributors": ["1"],
                                                 "access_level": "edit"}], {}, "TEST-8")
check("8l unresolvable path reports instead of crashing",
      len(unresolved) == 1 and unresolved[0]["level"] == "ERROR", str(unresolved))

print("\n" + ("ALL PASS" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
