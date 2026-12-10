#!/usr/bin/env python3
"""
pubkit -- helper for Publication Dataset / DOI tickets.

What it does
------------
Keeps one YAML file per ticket holding everything we know, and generates from it:
  * the contributor messages, asking ONLY for what is still missing
  * a completeness check, so you can see at a glance what is blocking
  * the dataset wiki stub, with the required statements already assembled

Commands
--------
  pubkit.py new ADM-1234            start a ticket file
  pubkit.py check ADM-1234          what is still missing, by stage
  pubkit.py draft ADM-1234 1        draft message 1 (ask first, build later)
  pubkit.py draft ADM-1234 1b       draft message 1b (build first: hand over the
                                    draft DOI and ask for the rest in one go)
  pubkit.py draft ADM-1234 2        draft message 2 (everything is ready for you)
  pubkit.py draft ADM-1234 3        draft message 3 (final confirmation)
  pubkit.py wiki ADM-1234           dataset wiki stub
  pubkit.py status                  one line per ticket

Nothing here touches Jira or Synapse, so unlike the other tools in this repo
there is no dry-run switch to set: every command only ever prints. You read the
text, edit it, and paste it yourself, so nothing reaches a contributor unseen.

Every draft is printed AND saved under drafts/, so you can open it rather than
copy it out of a terminal.

Ticket files and drafts hold real ticket numbers, SynIDs, contributor names and
study names. Both folders are git-ignored; only example_ticket.yaml is
committed.
"""

import io
import sys
import textwrap
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("Needs PyYAML.  Install with:  python3 -m pip install pyyaml")

HERE = Path(__file__).resolve().parent
SCHEMA_FILE = HERE / "intake_schema.yaml"
PORTALS_FILE = HERE / "portals.yaml"
# Ticket files sit beside the python/ folder, matching the plans/ folders used
# by move-data and copy-wiki. Real ones are git-ignored; only the example is
# committed.
TICKET_DIR = HERE.parent / "tickets"
# Generated drafts are written here as well as printed, so they are easy to
# find and open. Git-ignored: they carry the same real details the ticket
# files do.
DRAFT_DIR = HERE.parent / "drafts"

WRAP = 78


# --------------------------------------------------------------- loading --

def load_schema():
    return yaml.safe_load(SCHEMA_FILE.read_text())["fields"]


def load_portals():
    return yaml.safe_load(PORTALS_FILE.read_text())


def ticket_path(key):
    return TICKET_DIR / f"{key}.yaml"


def load_ticket(key):
    p = ticket_path(key)
    if not p.exists():
        sys.exit(f"No ticket file at {p}\nMake one with:  pubkit.py new {key}")
    return yaml.safe_load(p.read_text()) or {}


def _scalar_filled(v):
    if v is None:
        return False
    if isinstance(v, bool):
        return True
    s = str(v).strip()
    return bool(s) and not s.upper().startswith(("TODO", "TBD", "?"))


def filled(ticket, name):
    """True when the field holds a real answer (not blank, not a TODO).

    A list of dicts (source_studies) counts as filled only when at least one
    entry has a real value in something other than its name -- otherwise a
    placeholder stub would look complete.
    """
    v = ticket.get(name)
    if isinstance(v, list):
        if not v:
            return False
        for item in v:
            if isinstance(item, dict):
                if any(_scalar_filled(val) for key, val in item.items()
                       if key != "name"):
                    return True
            elif _scalar_filled(item):
                return True
        return False
    if isinstance(v, dict):
        return any(_scalar_filled(val) for val in v.values())
    return _scalar_filled(v)


def applies(ticket, meta):
    """False when a conditional field's trigger is off."""
    gate = meta.get("only_if")
    if not gate:
        return True
    return bool(ticket.get(gate))


def portal_of(ticket, portals):
    p = ticket.get("portal") or "ADKP"
    if p not in portals:
        sys.exit(f"Unknown portal {p!r}. Expected one of: "
                 + ", ".join(k for k in portals if k != "common"))
    return portals[p]


def wrap(text, indent="", hang=False):
    """Wrap a paragraph without ever splitting a URL across lines."""
    text = " ".join(str(text).split())
    return textwrap.fill(
        text, WRAP,
        initial_indent=indent,
        subsequent_indent=indent + ("  " if hang else ""),
        break_long_words=False,
        break_on_hyphens=False,
    )


def as_lines(value, field=None):
    """Render a scalar or list for display in a message.

    study_folder is stored as "Name|synID" so the wiki can build a link from
    it; contributors should see it spelled out, not the raw pipe form.
    """
    if field == "study_folder" and isinstance(value, str) and "|" in value \
:
        nm, sid = value.split("|", 1)
        return [f"  {nm.strip()} (https://www.synapse.org/Synapse:{sid.strip()})"]
    if isinstance(value, list):
        return [f"  - {v}" for v in value]
    return [f"  {value}"]


def emit(filename, render):
    """Run `render`, print its output, and save a copy under drafts/.

    Drafts get read, edited and pasted elsewhere, so they need to live
    somewhere findable rather than only scrolling past in a terminal.
    """
    buf = io.StringIO()
    with redirect_stdout(buf):
        render()
    text = buf.getvalue()
    print(text, end="")

    DRAFT_DIR.mkdir(exist_ok=True)
    path = DRAFT_DIR / filename
    path.write_text(text)
    print("-" * WRAP)
    print(f"saved to: {path}")
    print()


# ------------------------------------------------------------------- new --

def cmd_new(key):
    schema = load_schema()
    p = ticket_path(key)
    if p.exists():
        sys.exit(f"{p} already exists -- edit it, or delete it first.")
    TICKET_DIR.mkdir(exist_ok=True)

    out = [
        f"# {key} -- Publication Dataset / DOI",
        f"# started {date.today().isoformat()}",
        "#",
        "# Fill in what you know. Leave the rest blank; `pubkit.py check` lists",
        "# the gaps and `pubkit.py draft` asks the contributor for exactly those.",
        "",
        "adel_ticket:        # the ADEL ticket this supports, e.g. ADEL-1234",
        "contributor_name:   # how you address them in the message",
        "",
    ]
    for stage in ("intake", "setup", "finalize"):
        out.append(f"# ---------- {stage} ----------")
        for name, meta in schema.items():
            if meta["stage"] != stage:
                continue
            flag = "required" if meta["required"] else "optional"
            if meta.get("only_if"):
                flag += f", only if {meta['only_if']}"
            out.append(f"{name}:{' ' * max(1, 28 - len(name))}# {meta['label']} ({flag})")
        out.append("")

    out += [
        "# Free-text log. Anything that does not fit a field above.",
        "notes: |",
        "  ",
    ]
    p.write_text("\n".join(out) + "\n")
    print(f"Created {p}")
    print(f"Open it, fill in what you know, then run:  pubkit.py check {key}")


# ----------------------------------------------------------------- check --

def cmd_check(key):
    schema = load_schema()
    ticket = load_ticket(key)

    print(f"\n{key}  --  Publication Dataset / DOI")
    if ticket.get("adel_ticket"):
        print(f"supports {ticket['adel_ticket']}")
    print("=" * WRAP)

    blocking_total = 0
    for stage, title in (("intake", "1. Intake -- confirm with contributor"),
                         ("setup", "2. Setup -- we build it"),
                         ("finalize", "3. Finalize -- version and close")):
        rows = [(n, m) for n, m in schema.items() if m["stage"] == stage]
        have, missing_req, missing_opt, skipped = [], [], [], []
        for name, meta in rows:
            if not applies(ticket, meta):
                skipped.append(meta["label"])
            elif filled(ticket, name):
                have.append(meta["label"])
            elif meta["required"]:
                missing_req.append((name, meta))
            else:
                missing_opt.append((name, meta))

        print(f"\n{title}")
        print("-" * WRAP)
        print(f"  have: {len(have)}   "
              f"missing (required): {len(missing_req)}   "
              f"missing (optional): {len(missing_opt)}")
        blocking_total += len(missing_req)

        for name, meta in missing_req:
            who = "ASK CONTRIBUTOR" if meta["asks"] else "WE DO THIS"
            print(f"\n  [ ] {meta['label']}   <- {who}")
            print(wrap(meta["why"], "      ", hang=True))
        for name, meta in missing_opt:
            who = "ask contributor" if meta["asks"] else "we do this"
            print(f"\n  ( ) {meta['label']}   <- {who}  (optional)")
        if skipped:
            print(f"\n  n/a: {', '.join(skipped)}")

    print("\n" + "=" * WRAP)
    if blocking_total:
        print(f"{blocking_total} required item(s) outstanding.")
        print(f"Next:  pubkit.py draft {key} 1    (asks only for what is missing)")
    else:
        print("Nothing required is outstanding.")
    print()


# ----------------------------------------------------------------- draft --

def cmd_draft(key, which):
    schema = load_schema()
    portals = load_portals()
    ticket = load_ticket(key)
    portal = portal_of(ticket, portals)
    common = portals["common"]
    who = ticket.get("contributor_name") or "{{Responder}}"

    which = str(which).strip().lower()
    fns = {"1": draft_one, "1b": draft_one_b, "combined": draft_one_b,
           "2": draft_two, "3": draft_three}
    if which not in fns:
        sys.exit("Message must be 1, 1b, 2 or 3.")
    label = "1b" if which == "combined" else which
    emit(f"{key}_message_{label}.txt",
         lambda: fns[which](key, ticket, schema, portal, common, who))


def banner(key, label):
    print("\n" + "=" * WRAP)
    print(f"DRAFT -- {key} -- {label}")
    print("Read it, edit it, then paste into the ADEL ticket.")
    print("=" * WRAP + "\n")


def draft_one(key, ticket, schema, portal, common, who):
    """Initial outreach: echo back what we have, ask for what we lack."""
    banner(key, "message 1, initial outreach")

    confirm, ask = [], []
    for name, meta in schema.items():
        if meta["stage"] != "intake" or not meta["asks"]:
            continue
        if not applies(ticket, meta):
            continue
        if filled(ticket, name):
            confirm.append((meta["label"], ticket[name], name))
        elif meta.get("needed_by", 1) <= 1:
            ask.append(meta)   # draft 1 has no review block; ask everything

    print(f"Hello {who},\n")
    print(wrap(
        "We have received your request for a publication dataset and look forward "
        "to supporting you through this process. Our first step is to confirm the "
        "information we need so that we can create your Dataset and a DOI in "
        "Synapse for you to edit."))
    print()

    if confirm:
        print(wrap("Here is what we have from your request. Could you check that "
                   "each of these is correct?"))
        print()
        for label, value, field in confirm:
            if label is not None:
                print(f"* {label}:")
            for line in as_lines(value, field):
                print(f"  {line}")
        print()

    if ask:
        print(wrap("We still need the following:"))
        print()
        for meta in ask:
            print(f"* {meta['label']}")
            print(wrap(render_prompt(ticket, meta), "    ", hang=True))
            print()

    print(wrap(
        "A note on acknowledgements: studies in the portal already have "
        "acknowledgement statements attached to them, and we will assemble those "
        "for you once we know which data types you used. You only need to send us "
        "statements for sources outside the portal."))
    print()
    print(wrap(
        "Examples of analytical outputs: summary-level data such as differential "
        "expression results, summary statistics or model estimates; new "
        "individual-level data; code or processing scripts; and other "
        "manuscript-related files such as supplementary tables, protocols, images "
        "or diagrams that help contextualize your analysis and that contain no "
        "identifying or sensitive information."))
    print()
    print(wrap(f"Full instructions for your reference: {portal['help_doc']}"))
    print()
    print(wrap("Please let me know if you have any questions -- I am happy to "
               "meet and walk through any of this."))
    print()
    print("Best,\n")

    internal_notes(ticket, schema, stage="intake")


# Prompts may reference a value the ticket already holds, e.g.
# "{dataset_contact_name}". When it is unknown the fallback below is used, so
# the ask still reads correctly. This matters when the person we correspond
# with is not the dataset contact -- a lab member submitting on behalf of a PI,
# say -- where "the dataset contact" alone leaves them guessing who we mean.
PROMPT_FALLBACKS = {
    "dataset_contact_name": "the dataset contact",
}


def render_prompt(ticket, meta):
    text = " ".join(str(meta["prompt"]).split())
    for field, fallback in PROMPT_FALLBACKS.items():
        token = "{" + field + "}"
        if token in text:
            value = ticket.get(field) if filled(ticket, field) else None
            text = text.replace(token, str(value) if value else fallback)
    return text


def outstanding_asks(ticket, schema, upto=99, skip_review_block=False):
    """Intake questions still unanswered, in schema order."""
    out = []
    for name, meta in schema.items():
        if meta["stage"] != "intake" or not meta["asks"]:
            continue
        if not applies(ticket, meta):
            continue
        # always_ask fields are listed even when partly filled: knowing one
        # editor is no reason not to ask whether there are others.
        if filled(ticket, name) and not meta.get("always_ask"):
            continue
        # Covered by the "review these two statements" block, so listing it
        # again as a numbered question just asks twice.
        if meta.get("in_review_block") and not skip_review_block:
            continue
        if meta.get("needed_by", 1) <= upto:
            out.append(meta)
    return out


def confirmed_so_far(ticket, schema):
    """Intake answers we already hold, for the contributor to verify.

    Fields covered by the statements-review block are left out: what we store
    for them is an internal note about where the text came from, not something
    to show a contributor, and the block already asks them to check it.
    """
    out = []
    for n, m in schema.items():
        if m["stage"] != "intake" or not m["asks"]:
            continue
        if not applies(ticket, m) or not filled(ticket, n):
            continue
        note = m.get("confirm_text")
        if note and m.get("confirm_text_only"):
            # Stored value is an internal note; show only the contributor text.
            out.append((m["label"], note, None))
        elif note:
            # Explanation introduces the value rather than replacing it.
            out.append((m["label"], note, None))
            out.append((None, ticket[n], n))
        else:
            out.append((m["label"], ticket[n], n))
    return out


def analysis_folder_block(ticket):
    """The analysis-folder lines, when one has been created."""
    if not ticket.get("analysis_files_planned"):
        return
    folder = ticket.get("analysis_folder_synid") or "[ADD LINK]"
    parent = ticket.get("analysis_parent_folder_synid")
    print()
    print(f"* A folder for your analysis files: {folder}")
    if ticket.get("access_controls_to_mirror"):
        print(wrap("This folder already carries the same access requirements "
                   f"as {ticket['access_controls_to_mirror']}, so your files "
                   "are protected from the moment you upload them.", "  "))
    if parent:
        print(wrap(f"Please note this folder sits inside a parent folder "
                   f"({parent}) that does NOT carry the same access "
                   "requirements. Share only the subfolder above, not the "
                   "parent.", "  "))


def dataset_handover_block(ticket, portal):
    """The 'here is your dataset and DOI' lines, shared by 1b and 2."""
    doi = ticket.get("draft_doi") or "[ADD DOI LINK]"
    ds = ticket.get("dataset_synid") or "[ADD SYNID]"
    parent = ticket.get("analysis_parent_folder_synid")
    folder = ticket.get("analysis_folder_synid") or "[ADD LINK]"

    ds_link = (f"{ds} (https://www.synapse.org/Synapse:{ds})"
               if str(ds).startswith("syn") else ds)
    print(f"* Your draft Dataset: {ds_link}")
    print(wrap("This is the DOI link, which resolves to your Dataset. You can "
               f"put it in your manuscript draft now: {doi}", "  "))
    print(wrap("The DOI stays the same from here on. Once you have finished "
               "editing and create a stable version, we point it at that "
               "version, and any link you have already shared resolves to it.",
               "  "))
    if ticket.get("analysis_files_planned"):
        print()
        print(f"* A folder for your analysis files: {folder}")
        if ticket.get("access_controls_to_mirror"):
            print(wrap("This folder already carries the same access "
                       f"requirements as {ticket['access_controls_to_mirror']}, "
                       "so your files are protected from the moment you "
                       "upload them.", "  "))
        if parent:
            print(wrap(f"Please note this folder sits inside a parent folder "
                       f"({parent}) that does NOT carry the same access "
                       "requirements. Share only the subfolder above, not the "
                       "parent. We set it up this way so that any future "
                       "manuscripts of yours can have their own access "
                       "settings.", "  "))


def review_statements_block(ticket, portal, common):
    """Ask the contributor to check the two statements we drafted for them.

    Both are pre-filled by us: the portal's required text plus whatever we
    could look up for their study. The contributor's job is to correct and
    complete, not to compose from scratch.
    """
    print(wrap("Two statements on the Dataset wiki need your eyes. I have "
               "filled both in already -- please read them and edit anything "
               "that is wrong or missing:"))
    print()
    for bullet in (
        "Acknowledgement Statement -- the portal's required wording plus the "
        "funding text for your study. Please check the funding sources and "
        "grant numbers are correct and complete.",
        "Data Availability Statement -- currently worded generically. If you "
        "would like it to describe your content specifically, send me a "
        "sentence or two, or edit it directly. This is the statement to "
        "include in the final text of your publication.",
    ):
        print(textwrap.fill(" ".join(bullet.split()), WRAP,
                            initial_indent="* ", subsequent_indent="  ",
                            break_long_words=False, break_on_hyphens=False))
        print()
    print(wrap("To edit the wiki, open the Dataset and choose "
               "Tools > Edit Wiki. For more information on editing wikis, "
               f"see: {common['synapse_wiki_doc']}"))


def draft_one_b(key, ticket, schema, portal, common, who):
    """Combined: hand over the draft DOI AND ask for what is still missing.

    The SOP collects every detail before building anything. In practice it
    works better the other way round: create the draft Dataset and DOI first,
    then open with the DOI in hand. The contributor gets the citable link they
    actually wanted, and the remaining questions are easier to answer against
    something concrete.
    """
    banner(key, "message 1b, draft DOI ready + remaining questions")

    gaps = [m["label"] for n, m in schema.items()
            if m["stage"] == "setup" and m["required"]
            and applies(ticket, m) and not filled(ticket, n)]
    if gaps:
        print("!! Create these before sending: " + ", ".join(gaps))
        print("!! Draft shown anyway, with gaps marked [ADD ...].\n")

    doi = ticket.get("draft_doi") or "[ADD DOI LINK]"
    ds = ticket.get("dataset_synid") or "[ADD SYNID]"

    print(f"Hello {who},\n")
    # The DOI is the thing they actually need, so it leads; the Dataset link
    # follows as a detail rather than burying the DOI underneath it.
    print(wrap("We have received your request for a publication dataset and "
               "look forward to supporting you through this process. To get "
               "you started, I have already created a draft Dataset and minted "
               "a DOI for it, so you have a citable link for your manuscript "
               f"that you can provide to the publisher: {doi}. The DOI stays "
               "the same from here on. Once you have finished editing and "
               "create a stable version, we point it at that version, and any "
               "link you have already shared resolves to it."))
    print()
    print(f"* Your draft Dataset: https://www.synapse.org/Synapse:{ds}")
    analysis_folder_block(ticket)
    print()

    confirm = confirmed_so_far(ticket, schema)
    if confirm:
        print(wrap("I have filled in the following from your request. Could "
                   "you check that each is correct?"))
        print()
        for label, value, field in confirm:
            if label is not None:
                print(f"* {label}:")
            for line in as_lines(value, field):
                print(f"  {line}")
        print()

    asks = outstanding_asks(ticket, schema)
    if asks:
        print(wrap("A few things I still need from you:"))
        print()
        for i, meta in enumerate(asks, 1):
            body = textwrap.fill(render_prompt(ticket, meta), WRAP,
                                 initial_indent=f"{i}. ",
                                 subsequent_indent="   ",
                                 break_long_words=False,
                                 break_on_hyphens=False)
            print(body)
            print()

    review_statements_block(ticket, portal, common)
    print()
    if ticket.get("study_data_released"):
        print(wrap("In the meantime you can start adding items to the Dataset "
                   "and editing its wiki whenever you like -- none of that has "
                   "to wait on the questions above. When you have finished, "
                   "create a stable version and reply here, and I will point "
                   "the DOI at it."))
    else:
        print(wrap("One note: your study's data has not been released on the "
                   "portal yet. You will be able to add files to the Dataset, "
                   "but those will not be viewable to external parties until "
                   "the data is released. You can edit the wiki in the "
                   "meantime, and the DOI above is already citable and will "
                   "not change."))
    print()
    print(wrap(f"Full instructions: {portal['help_doc']}"))
    print(wrap(f"Adding files to a Dataset: {common['synapse_datasets_doc']}"))
    print()
    print(wrap("Please let me know if you have any questions -- I am happy to "
               "meet and walk through any of this."))
    print()
    print("Best,\n")

    internal_notes(ticket, schema, stage="intake")


def draft_two(key, ticket, schema, portal, common, who):
    """Second outreach: here is your dataset, here is what to do next."""
    banner(key, "message 2, dataset and DOI are ready")

    missing = [m["label"] for n, m in schema.items()
               if m["stage"] == "setup" and m["required"]
               and applies(ticket, m) and not filled(ticket, n)]
    if missing:
        print("!! NOT READY TO SEND. Still to create: " + ", ".join(missing))
        print("!! Draft shown anyway, with gaps marked [ADD LINK].\n")

    print(f"Hello {who},\n")
    print(wrap("We have created the following for you:"))
    print()
    dataset_handover_block(ticket, portal)
    print()

    print("What we need you to do:\n")
    steps = []
    if ticket.get("analysis_files_planned"):
        steps.append("Upload your analysis files to the folder above.")
    if not ticket.get("study_data_released"):
        steps.append(
            "NOTE: your study's data is not released on the portal yet. You "
            "can add files to the Dataset now, but they will not be viewable "
            "to external parties until the data is released.")
    steps += [
        "Add items to your Dataset. Any file already in the portal keeps the "
        "access settings it has where it lives -- linking it into a Dataset does "
        "not move it or change who can see it.",
        "Add annotations to your files if you would like them to be more findable. "
        "For files already in the portal you can choose \"Add Existing "
        "Annotations\" to carry over the ones we apply.",
        "Edit the Dataset schema, if you want to.",
        "Review the Acknowledgement and Data Availability statements on the "
        "wiki -- both are pre-filled, and need checking rather than writing. "
        "To edit, open the Dataset and choose Tools > Edit Wiki.",
        "Create a stable version of the Dataset.",
        "Reply here to let me know you are done, and we will version the DOI to "
        "point at it.",
    ]
    for i, step in enumerate(steps, 1):
        body = textwrap.fill(" ".join(step.split()), WRAP,
                             initial_indent=f"{i}. ",
                             subsequent_indent="   ",
                             break_long_words=False, break_on_hyphens=False)
        print(body)
        print()

    print(wrap(f"Instructions: {portal['help_doc']}"))
    print(wrap(f"Adding files to a Dataset: {common['synapse_datasets_doc']}"))
    print(wrap(f"Editing a wiki: {common['synapse_wiki_doc']}"))
    print(wrap(f"Doing it in Python instead: {common['python_dataset_tutorial']}"))
    print()
    print(wrap("If you have a lot of files, adding them one at a time in the web "
               "interface is slow -- the Python client can add a whole folder at "
               "once. Happy to walk you through it."))
    print("\nBest,\n")

    internal_notes(ticket, schema, stage="setup")


def draft_three(key, ticket, schema, portal, common, who):
    """Final confirmation."""
    banner(key, "message 3, final confirmation")

    if not ticket.get("stable_version_confirmed"):
        print("!! The contributor has not confirmed a stable version yet.\n")

    doi = ticket.get("versioned_doi") or "[ADD VERSIONED DOI]"

    print(f"Hello {who},\n")
    print(wrap("Thank you for confirming your dataset is now stable. The DOI has "
               "been versioned to point to this stable version of the dataset. See "
               f"the link here: {doi}. Prior DOI links you have shared will also "
               "resolve to this newly minted version."))
    print()
    print(wrap("Please see a copy of your final acknowledgement statement and the "
               "data availability statement on the wiki of the dataset page. Be "
               "sure to include the data availability statement in the final text "
               "of your publication."))
    print()
    print(wrap("As editor of this dataset, you manage its versions from here. We "
               "recommend creating a new stable version, and a new DOI version, "
               "whenever you make a major change -- adding data, altering files, or "
               "changing methodology. Datasets do not version automatically when "
               "updated, and the DOI will always point at your newest stable "
               "version."))
    print()
    print(wrap(f"Versioning instructions: {common['synapse_versioning_doc']}"))
    print()
    print(wrap("If anything comes up later -- for example when the journal assigns "
               "a final URL -- you can reach us through the help desk at "
               f"{common['help_desk']}, referencing this ticket for context, even "
               "after it is closed."))
    print("\nThank you,\n")

    internal_notes(ticket, schema, stage="finalize")


def internal_notes(ticket, schema, stage):
    """Reminders for you, never for the contributor."""
    print("-" * WRAP)
    print("INTERNAL -- not part of the message")
    print("-" * WRAP)
    todo = [m["label"] for n, m in schema.items()
            if m["stage"] == stage and applies(ticket, m) and not filled(ticket, n)
            and not m["asks"]]
    if todo:
        print("Still for us to do at this stage:")
        for t in todo:
            print(f"  [ ] {t}")
    if stage == "intake" and not filled(ticket, "study_acknowledgement"):
        print("\nLook up the study's acknowledgement statement (study page, or")
        print("the Acknowledgment Statements wiki syn12666371) and pre-fill it on")
        print("the dataset wiki BEFORE sending, so they confirm rather than write.")
    if stage == "intake" and ticket.get("source_studies"):
        print("\nBefore you confirm acknowledgements, check each source study has a")
        print("STUDY DOI minted. Acks and the availability statement must cite the")
        print("study DOI -- never a SynID, never a Synapse DOI.")
    if stage == "setup" and ticket.get("analysis_files_planned") \
            and not ticket.get("pco_ticket"):
        print("\nOpen a PCO ticket to review anything they upload for open-access")
        print("governance before the folder is made public.")
    if not ticket.get("study_data_released"):
        print("\nBLOCKED: study data is not released. The Dataset cannot be")
        print("populated and the DOI cannot be versioned to a stable target")
        print("until it is. Draft Dataset, draft DOI and wiki are fine now.")
    if stage == "finalize":
        print("\nAfter sending: make the analysis subfolder public, drop the")
        print("contributor from edit/delete to view on the parent, update the ADM")
        print("checklist, note status for the business owner, close the ADEL ticket.")
    print()


# ------------------------------------------------------------------ wiki --

def cmd_wiki(key):
    emit(f"{key}_wiki.txt", lambda: _render_wiki(key))


def _render_wiki(key):
    portals = load_portals()
    ticket = load_ticket(key)
    portal = portal_of(ticket, portals)

    print("\n" + "=" * WRAP)
    print(f"DATASET WIKI STUB -- {key}")
    print("Paste into the Dataset wiki. Anything in <angle brackets> still needs")
    print("filling. Check it against the portal's acknowledgement doc before you")
    print("tell the contributor it is ready.")
    print("=" * WRAP + "\n")

    def show(label, value, fallback="<to be confirmed>"):
        print(f"**{label}:**")
        v = ticket.get(value) if isinstance(value, str) else value
        if not v:
            print(f"  {fallback}")
        elif isinstance(v, list):
            for item in v:
                print(f"  - {item}")
        else:
            print(f"  {v}")
        print()

    show("Title", "publication_title")
    show("Authors", "authors")
    show("Preprint URL", "preprint_url", "<not yet available>")
    show("Publication URL", "publication_url", "<not yet available>")
    contact = ticket.get("dataset_contact_name")
    syn = ticket.get("dataset_contact_synapse")
    print("**Dataset contact:**")
    print(f"  {contact or '<to be confirmed>'}"
          + (f" ({syn})" if syn else ""))
    print()

    sf = ticket.get("study_folder")
    print("**Study Folder:**")
    if sf and "|" in str(sf):
        nm, sid = str(sf).split("|", 1)
        print(f"  [{nm.strip()}](https://www.synapse.org/Synapse:{sid.strip()})")
    else:
        print(f"  {sf or '<portal study folder -- Name|synID>'}")
    print()

    print("**Data Availability Statement**\n")
    das = portal["data_availability_statement"]
    # Generic wording stands on its own; a specific description is a refinement.
    das = das.replace("{CONTENT_DESCRIPTION}",
                      ticket.get("data_content_description")
                      or "Data, analysis, outputs, or tools shared here")
    das = das.replace("{DATASET_DOI}",
                      ticket.get("versioned_doi") or ticket.get("draft_doi")
                      or "<dataset DOI>")
    print(textwrap.indent(das.strip(), "  "))
    print()

    print("**Acknowledgements**\n")
    print(wrap(portal["required_acknowledgement"], "  "))
    print()
    studies = ticket.get("source_studies") or []
    if not studies:
        print("  <no source studies recorded -- add them to the ticket file, then")
        print("   paste each study's acknowledgement statement here>")
    else:
        print(wrap("Paste each study's own acknowledgement statement below, cut "
                   "down to the data types actually used.", "  "))
        print()
        for s in studies:
            if isinstance(s, dict):
                name = s.get("name") or "<study>"
                doi = s.get("study_doi") or "<STUDY DOI MISSING>"
                types = s.get("data_types_used") or "<which data types? ask>"
                print(f"  * {name} ({doi})")
                print(f"      data types used: {types}")
                print(f"      <paste this study's acknowledgement statement>")
            else:
                print(f"  * {s}")
                print(f"      <study DOI and acknowledgement statement needed>")
            print()

    if ticket.get("external_acknowledgements"):
        print("  External sources:")
        print(wrap(ticket["external_acknowledgements"], "    "))
        print()

    print("-" * WRAP)
    print("CHECK: every study cited by its STUDY DOI, not a SynID or Synapse DOI.")
    print("CHECK: acknowledgements name the specific data types, not just the study.")
    print()


# ---------------------------------------------------------------- status --

def cmd_status():
    schema = load_schema()
    TICKET_DIR.mkdir(exist_ok=True)
    files = sorted(TICKET_DIR.glob("*.yaml"))
    if not files:
        print("No tickets yet.  Start one with:  pubkit.py new ADM-1234")
        return

    width = max(14, max(len(f.stem) for f in files) + 2)
    print(f"\n{'ticket':<{width}}{'supports':<12}{'intake':<10}{'setup':<10}"
          f"{'finalize':<10}  next")
    print("-" * WRAP)
    for f in files:
        key = f.stem
        t = yaml.safe_load(f.read_text()) or {}
        counts, first_gap = {}, None
        for stage in ("intake", "setup", "finalize"):
            req = [(n, m) for n, m in schema.items()
                   if m["stage"] == stage and m["required"] and applies(t, m)]
            done = [n for n, m in req if filled(t, n)]
            counts[stage] = f"{len(done)}/{len(req)}"
            if first_gap is None and len(done) < len(req):
                nm, mm = next((n, m) for n, m in req if not filled(t, n))
                first_gap = ("ask: " if mm["asks"] else "do: ") + mm["label"]
        print(f"{key:<{width}}{str(t.get('adel_ticket') or '-'):<12}"
              f"{counts['intake']:<10}{counts['setup']:<10}{counts['finalize']:<10}"
              f"  {first_gap or 'complete'}")
    print()


# ------------------------------------------------------------------ main --

def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    args = sys.argv[2:]

    if cmd == "status":
        cmd_status()
    elif cmd == "new" and args:
        cmd_new(args[0])
    elif cmd == "check" and args:
        cmd_check(args[0])
    elif cmd == "wiki" and args:
        cmd_wiki(args[0])
    elif cmd == "draft" and len(args) >= 2:
        cmd_draft(args[0], args[1])
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
