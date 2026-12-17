"""
Offline checks for copy_data.py. No network, no Synapse account: every Synapse
call is stubbed. Run from anywhere:

    python3 test_copy_data.py

Covers the access-requirement branches and the copy loop's retry behaviour -
the two places where getting it wrong is expensive and a live test is not
practical.
"""
import importlib.util, os, sys, types

HERE = os.path.dirname(os.path.abspath(__file__))


def _find_script():
    """copy_data.py sits one level up, or under python/ - handle both layouts."""
    for candidate in (os.path.join(HERE, "..", "copy_data.py"),
                      os.path.join(HERE, "..", "python", "copy_data.py")):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    sys.exit("Can't find copy_data.py next to this test.")


TARGET = _find_script()

spec = importlib.util.spec_from_file_location("copy_data_under_test", TARGET)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.time.sleep = lambda *_a, **_k: None           # no real waiting
m._log_action = lambda *_a, **_k: None          # no run folder

# the stubs below replace m.file_info; keep the real one to test it directly
REAL_FILE_INFO = m.file_info

FOLDER = "org.sagebionetworks.repo.model.Folder"
results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"        got  {got!r}\n        want {want!r}")


def http_error(status):
    e = m.SynapseHTTPError("stub")
    e.response = types.SimpleNamespace(status_code=status)
    return e


# ---------------------------------------------------------------- audit_row --
class FakeSyn:
    def restGET(self, path):
        return {"path": [{"id": "syn1"}, {"id": "synDEST"}]}

    def findEntityId(self, name, parent):
        return None


def stub_audit(origin_level, dest_level, dest_storage=41208, raise_on_dest=False):
    m.fetch_entity = lambda syn, eid, col, lab: ({"id": eid, "name": eid, "concreteType": FOLDER}, None)
    m.get_permissions = lambda syn, eid: {"canDownload": True, "canAddChild": True}
    m.check_destination_private = lambda syn, eid: []
    m.get_upload_storage = lambda syn, eid: (dest_storage, False)
    m.get_benefactor = lambda syn, eid: "synBEN"
    m.list_top_level_items = lambda syn, o: [{"id": "synF1", "name": "f1", "type": m._FILE_TYPE}]
    m.files_under = lambda syn, item: [("synF1", "f1", "f1")]
    m.file_info = lambda syn, fid: {"file_id": fid, "file_name": "f1", "parent_id": "synORIG",
                                    "storage_location_id": 1, "content_md5": "abc", "content_size": 10,
                                    "restriction_level": origin_level}
    m.match_existing_copies = lambda syn, d, man, cl, lab: []

    def restriction_level(syn, eid):
        # only the destination is looked up now; per-file levels ride along in the
        # manifest from the same /bundle2 call that fetches the MD5
        assert eid == "synDEST", f"unexpected per-entity restriction lookup for {eid}"
        if raise_on_dest:
            raise http_error(403)
        return dest_level
    m.restriction_level = restriction_level


def audit(origin_level, dest_level, **kw):
    stub_audit(origin_level, dest_level, **kw)
    _, issues, _ = m.audit_row(FakeSyn(), {"origin_id": "synORIG", "destination_id": "synDEST",
                                           "destination_path": ""}, {})
    return issues


def levels(issues, needle):
    return sorted(i["level"] for i in issues if needle in i["message"])


print("\nAccess requirements")
check("restricted -> OPEN errors",
      levels(audit("CONTROLLED_BY_ACT", "OPEN"), "access requirement"), ["ERROR"])
check("restricted -> restricted warns only",
      levels(audit("CONTROLLED_BY_ACT", "CONTROLLED_BY_ACT"), "access requirement"), ["WARNING"])
check("restricted -> terms-of-use warns only (settled: not an error)",
      levels(audit("CONTROLLED_BY_ACT", "RESTRICTED_BY_TERMS_OF_USE"), "access requirement"), ["WARNING"])
check("open origin stays silent",
      levels(audit("OPEN", "OPEN"), "access requirement"), [])
check("open origin into restricted destination stays silent",
      levels(audit("OPEN", "CONTROLLED_BY_ACT"), "access requirement"), [])
check("unreadable destination errors",
      levels(audit("CONTROLLED_BY_ACT", None, raise_on_dest=True), "restriction level"), ["ERROR"])

print("\nDestination storage location (item 7)")
check("missing storage location errors",
      levels(audit("OPEN", "OPEN", dest_storage=None), "no upload storage location"), ["ERROR"])
check("present storage location is silent",
      levels(audit("OPEN", "OPEN"), "no upload storage location"), [])


# ----------------------------------------------------------------- copy_row --
def run_copy(upload_side_effects, landed=None, copy_md5="abc", copy_storage=41208):
    """One file; upload_side_effects is what each successive attempt does."""
    calls = {"n": 0}

    def fake_upload(mrow, parent_id, download_dir):
        i = calls["n"]
        calls["n"] += 1
        effect = upload_side_effects[min(i, len(upload_side_effects) - 1)]
        if isinstance(effect, Exception):
            raise effect
        return effect
    m._download_and_upload = fake_upload
    m.ensure_folders = lambda rel, folder_ids: "synPARENT"
    m.file_info = lambda syn, fid: {"file_id": fid, "file_name": "f1", "parent_id": "synPARENT",
                                    "storage_location_id": copy_storage, "content_md5": copy_md5,
                                    "content_size": 10, "restriction_level": "OPEN"}
    m._already_landed = lambda syn, mrow, parent: landed

    manifest = [{"origin_id": "synORIG", "file_id": "synF1", "file_name": "f1", "relative_path": "f1",
                 "content_md5": "abc", "content_size": 10, "copy_id": ""}]
    plan = {"origin_id": "synORIG", "destination_id": "synDEST", "destination_storage_location_id": 41208}
    ok = m.copy_row(FakeSyn(), plan, manifest, "/tmp", "T-0", "/tmp/_dl_test")
    return ok, manifest[0]["copy_id"], calls["n"]


print("\nCopy loop retries (item 1)")
ok, copy_id, attempts = run_copy(["synNEW"])
check("clean copy succeeds first try", (ok, copy_id, attempts), (True, "synNEW", 1))

ok, copy_id, attempts = run_copy([http_error(503), http_error(503), "synNEW"])
check("two 5xx then success", (ok, copy_id, attempts), (True, "synNEW", 3))

ok, copy_id, attempts = run_copy([http_error(503)])
check("exhausts retries and stops cleanly", (ok, copy_id, attempts), (False, "", 3))

ok, copy_id, attempts = run_copy([http_error(403)])
check("403 is not retried", (ok, copy_id, attempts), (False, "", 1))

ok, copy_id, attempts = run_copy([TimeoutError("reset")], landed="synLANDED")
check("file already landed is reused, not re-uploaded", (ok, copy_id, attempts), (True, "synLANDED", 1))

ok, copy_id, attempts = run_copy(["synNEW"], copy_md5="WRONG")
check("md5 mismatch stops the run", (ok, copy_id, attempts), (False, "", 1))

ok, copy_id, attempts = run_copy(["synNEW"], copy_storage=1)
check("wrong storage location stops the run", (ok, copy_id, attempts), (False, "", 1))

print("\nRetry classifier")
check("timeout with no response is retried", m._worth_retrying(TimeoutError("x")), True)
check("500 is retried", m._worth_retrying(http_error(500)), True)
check("429 is retried", m._worth_retrying(http_error(429)), True)
check("403 is not retried", m._worth_retrying(http_error(403)), False)
check("400 is not retried", m._worth_retrying(http_error(400)), False)

print("\nDefault paths (item 4)")
check("runs dir sits beside the script",
      os.path.normpath(m.RUNS_DIR), os.path.join(os.path.dirname(TARGET), "runs"))
check("example plan resolves to a real file", os.path.isfile(m.CONFIG["plan_csv"]), True)

print("\nfile_info reads one bundle (items 2 and 6)")


class BundleSyn:
    """Counts calls so the per-file round trips are actually asserted, not assumed."""
    def __init__(self, bundle):
        self.bundle, self.calls = bundle, []

    def restPOST(self, uri, body):
        self.calls.append(uri)
        return self.bundle


bundle = {"entity": {"name": "f1.fastq", "parentId": "synP", "dataFileHandleId": "9"},
          "fileHandles": [{"id": "8", "contentMd5": "wrong", "contentSize": 1, "storageLocationId": 1},
                          {"id": "9", "contentMd5": "abc", "contentSize": 42, "storageLocationId": 41208}],
          "restrictionInformation": {"restrictionLevel": "CONTROLLED_BY_ACT"}}
bs = BundleSyn(bundle)
info = REAL_FILE_INFO(bs, "synF1")
check("picks the handle the entity points at", (info["content_md5"], info["content_size"]), ("abc", 42))
check("reads name, parent and storage location", (info["file_name"], info["parent_id"],
      info["storage_location_id"]), ("f1.fastq", "synP", 41208))
check("restriction level rides along", info["restriction_level"], "CONTROLLED_BY_ACT")
check("exactly one round trip per file", bs.calls, ["/entity/synF1/bundle2"])

empty = BundleSyn({"entity": {"name": "f", "parentId": "synP"}})
check("a bundle with no file handle degrades to OPEN, not a crash",
      REAL_FILE_INFO(empty, "synF2")["restriction_level"], "OPEN")

print("\nDry run comes from the environment (item 5)")
os.environ.pop("COPY_DATA_DRY_RUN", None)
check("unset falls back to CONFIG", m.resolve_dry_run({"dry_run": True}), (True, "CONFIG"))
for value, want in [("0", False), ("false", False), ("NO", False), ("off", False),
                    ("1", True), ("true", True), ("", True)]:
    os.environ["COPY_DATA_DRY_RUN"] = value
    check(f"COPY_DATA_DRY_RUN={value!r} -> dry_run={want}",
          m.resolve_dry_run({"dry_run": True})[0], want)
os.environ.pop("COPY_DATA_DRY_RUN", None)

print("\nScript fingerprint (item 8)")
path, md5 = m.script_fingerprint()
check("fingerprints the script that is actually running", os.path.abspath(path), TARGET)
check("md5 looks like an md5", (len(md5), set(md5) <= set("0123456789abcdef")), (32, True))

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
