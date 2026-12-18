"""
Offline checks for sync_transfer.py, the bulk-transfer prototype. No network.

The test that matters most is the first group: the source `ID` column must never
reach sync_to_synapse, because sync_to_synapse would then store a new version of
the contributor's own file instead of creating a copy.

    python3 test_sync_transfer.py
"""
import csv, importlib.util, os, shutil, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def _find_dir():
    for candidate in (os.path.join(HERE, ".."), os.path.join(HERE, "..", "python")):
        if os.path.isfile(os.path.join(candidate, "sync_transfer.py")):
            return os.path.normpath(candidate)
    sys.exit("Can't find sync_transfer.py next to this test.")


sys.path.insert(0, _find_dir())
import copy_data                      # noqa: E402  (sync_transfer imports it)
import sync_transfer as st            # noqa: E402

copy_data._log_action = lambda *a, **k: None
st._log_action = lambda *a, **k: None

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"        got  {got!r}\n        want {want!r}")


class FakeSyn:
    """
    findEntityId as Synapse really behaves across a run: `existing` is there from
    the start (a genuine name collision), `after_upload` only appears once the
    real upload has run. Seeding both at once is what made an earlier version of
    this test lie - the collision check saw copies that did not exist yet.
    """

    def __init__(self, existing=None, after_upload=None, state=None):
        self.existing = existing or {}
        self.after_upload = after_upload or {}
        self.state = state if state is not None else {"uploaded": False}

    def findEntityId(self, name, parent):
        if (name, parent) in self.existing:
            return self.existing[(name, parent)]
        if self.state["uploaded"]:
            return self.after_upload.get((name, parent))
        return None


class FakeFolder:
    """Records what the two sync calls were asked to do."""
    calls = []
    fail_on = None
    state = {"uploaded": False}

    def __init__(self, id=None):
        self.id = id

    def sync_from_synapse(self, **kw):
        FakeFolder.calls.append(("from", self.id, kw))
        if FakeFolder.fail_on == "from":
            raise RuntimeError("download blew up")

    def sync_to_synapse(self, **kw):
        FakeFolder.calls.append(("to", self.id, kw))
        if FakeFolder.fail_on == "to" and not kw.get("dry_run"):
            raise RuntimeError("upload blew up")
        if not kw.get("dry_run"):
            FakeFolder.state["uploaded"] = True


def entry(path, file_id, md5="aaa", size=10):
    return {"origin_id": "synORIGIN", "relative_path": path, "file_id": file_id,
            "file_name": os.path.basename(path), "content_md5": md5,
            "content_size": size, "copy_id": ""}


def make_tree(root, rels, empty=()):
    for rel in rels:
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("" if rel in empty else "data")


def download_manifest(root, rels, extra=None):
    """What sync_from_synapse would have written, including the source ID column."""
    rows = []
    for i, rel in enumerate(rels):
        row = {"path": os.path.join(root, rel), "parentId": "synSOURCEPARENT",
               "name": os.path.basename(rel), "ID": f"synSRC{i}",
               "synapseStore": "True", "contentType": "text/plain",
               "used": "synPROV", "executed": ""}
        row.update((extra or {}))
        rows.append(row)
    path = os.path.join(root, "manifest.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


# ---------------------------------------------------------------- the ID trap
print("\nThe source ID must never reach sync_to_synapse")

tmp = tempfile.mkdtemp()
rels = ["a.txt", "sub/b.txt"]
make_tree(tmp, rels)
download_manifest(tmp, rels, extra={"assay": "rnaSeq"})
downloaded = st._read_download_manifest(os.path.join(tmp, "manifest.csv"))
folder_ids = {"": "synDEST"}
st_ensure = st.ensure_folders
st.ensure_folders = lambda rel, ids: ids.setdefault(rel, "synDEST" if rel == "" else "synSUB")
rows, keys, problems = st._upload_rows(
    [entry("a.txt", "synSRC0"), entry("sub/b.txt", "synSRC1")], tmp, folder_ids, downloaded)

check("no row carries an ID", [r for r in rows if "ID" in r], [])
check("no row carries provenance", [r for r in rows if "used" in r or "executed" in r], [])
check("annotation column kept", keys, ["assay"])
check("annotation value kept", rows[0]["assay"], "rnaSeq")
check("parentId points at the destination", [r["parentId"] for r in rows], ["synDEST", "synSUB"])
check("no problems on a clean tree", problems, [])

out = os.path.join(tmp, "upload.csv")
st.write_upload_manifest(out, rows, keys)
with open(out, newline="") as f:
    header = next(csv.reader(f))
check("written manifest has no ID column", "ID" in header, False)
check("written manifest header", header, ["path", "parentId", "name", "contentType",
                                          "synapseStore", "assay"])

try:
    st.write_upload_manifest(out, rows, ["ID"])
    check("writing an ID column is refused", False, True)
except AssertionError:
    check("writing an ID column is refused", True, True)

# -------------------------------------------------------------- bad local files
print("\nFiles that cannot be uploaded are caught before anything moves")

tmp2 = tempfile.mkdtemp()
make_tree(tmp2, ["ok.txt", "empty.txt"], empty=["empty.txt"])
download_manifest(tmp2, ["ok.txt", "empty.txt"])
dl2 = st._read_download_manifest(os.path.join(tmp2, "manifest.csv"))
rows2, _, problems2 = st._upload_rows(
    [entry("ok.txt", "s0"), entry("empty.txt", "s1"), entry("missing.txt", "s2")],
    tmp2, {"": "synDEST"}, dl2)
check("zero-byte and missing files are problems", len(problems2), 2)
check("only the good file is queued", [r["name"] for r in rows2], ["ok.txt"])
check("zero-byte message", "zero bytes" in problems2[0]["message"], True)
check("missing-file message", "did not produce" in problems2[1]["message"], True)

# ------------------------------------------------------------- name collisions
print("\nA name already in the destination is refused, not versioned")

syn = FakeSyn({("a.txt", "synDEST"): "synEXISTING"})
check("collision found", st.names_already_taken(syn, [{"name": "a.txt", "parentId": "synDEST"}]),
      [("a.txt", "synDEST", "synEXISTING")])
check("no collision", st.names_already_taken(FakeSyn(), [{"name": "a.txt", "parentId": "synDEST"}]),
      [])

st.ensure_folders = st_ensure

# ------------------------------------------------------------------ copy_row_sync
print("\ncopy_row_sync end to end")

PLAN = {"origin_id": "synORIGIN", "destination_id": "synDEST",
        "destination_storage_location_id": "99"}


def run_sync(manifest, *, existing=None, fail_on=None, free=10 ** 12, md5="aaa",
             storage="99", missing_copy=False):
    FakeFolder.calls, FakeFolder.fail_on = [], fail_on
    FakeFolder.state = {"uploaded": False}
    work = tempfile.mkdtemp()
    run_dir = tempfile.mkdtemp()
    local_root = os.path.join(work, "synORIGIN")
    rels = [m["relative_path"] for m in manifest]
    make_tree(local_root, rels)
    download_manifest(local_root, rels)

    st.Folder = FakeFolder
    st.shutil = type("S", (), {"disk_usage": staticmethod(lambda p: type("U", (), {"free": free})),
                               "rmtree": staticmethod(shutil.rmtree)})
    st.ensure_folders = lambda rel, ids: ids.setdefault(rel, "synDEST")
    st.file_info = lambda s, i: {"content_md5": md5, "storage_location_id": storage}
    found = {} if missing_copy else {(m["file_name"], "synDEST"): f"synCOPY{n}"
                                     for n, m in enumerate(manifest)}
    syn = FakeSyn(existing=existing, after_upload=found, state=FakeFolder.state)
    ok = st.copy_row_sync(syn, PLAN, manifest, run_dir, "TICKET-1", work)
    return ok, manifest, local_root


man = [entry("a.txt", "synSRC0"), entry("sub/b.txt", "synSRC1")]
ok, man, local_root = run_sync(man)
check("clean run succeeds", ok, True)
check("both copies recorded", [m["copy_id"] for m in man], ["synCOPY0", "synCOPY1"])
check("downloads cleaned up", os.path.exists(local_root), False)
kinds = [(c[0], c[2].get("dry_run")) for c in FakeFolder.calls]
check("download, then a dry upload, then the real one", kinds,
      [("from", None), ("to", True), ("to", False)])

ok, man, _ = run_sync([entry("a.txt", "synSRC0")], fail_on="from")
check("download failure stops the row", ok, False)
check("nothing recorded after a failed download", man[0]["copy_id"], "")

ok, man, local_root = run_sync([entry("a.txt", "synSRC0")], fail_on="to")
check("upload failure stops the row", ok, False)
check("downloads cleaned up after a failed upload", os.path.exists(local_root), False)

ok, man, _ = run_sync([entry("a.txt", "synSRC0")],
                      existing={("a.txt", "synDEST"): "synALREADYTHERE"})
check("a taken name stops the row before uploading", ok, False)
check("no upload was attempted", [c for c in FakeFolder.calls if c[0] == "to"], [])

ok, man, _ = run_sync([entry("a.txt", "synSRC0")], md5="DIFFERENT")
check("an MD5 mismatch stops the row", ok, False)
check("a mismatched copy is not recorded", man[0]["copy_id"], "")

ok, man, _ = run_sync([entry("a.txt", "synSRC0")], storage="1")
check("the wrong storage location stops the row", ok, False)

ok, man, _ = run_sync([entry("a.txt", "synSRC0", size=10 ** 11)], free=1000)
check("too little disk stops the row before downloading", ok, False)
check("nothing was downloaded", FakeFolder.calls, [])

ok, man, _ = run_sync([entry("a.txt", "synSRC0")], missing_copy=True)
check("a copy that is not there afterwards stops the row", ok, False)

done = [entry("a.txt", "synSRC0")]
done[0]["copy_id"] = "synALREADY"
check("a fully copied row is a no-op",
      st.copy_row_sync(FakeSyn(), PLAN, done, tempfile.mkdtemp(), "T", tempfile.mkdtemp()), True)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
