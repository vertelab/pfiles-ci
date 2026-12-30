#!/usr/bin/env python3
"""pfiles-sync.py -- keep the SAME p-files on every edition branch.

The principle: a p-file is the source for all editions. Every p-file must
therefore exist on every edition branch with identical content -- edition
differences are expressed with '# #if VERSION' inside the file, never by the
file living on only one branch.

Two modes:

  --check   report drift: p-files missing on a branch, p-files with different
            content, whole MODULES missing on a branch, and modules that are
            present but cannot be loaded there (a manifest entry with no file
            behind it, an __init__ importing a module that does not exist).
            Exit 1 on drift.
  --apply   repair the drift: copy each p-file to the branches that lack it,
            update the ones holding older content, copy the missing hand-written
            file of a module that is on every branch, copy a module that exists
            only on the source branch WHOLE, and remove a module that is not
            on the source branch (a rename is the old name gone and the new
            name added).

Which branch is the source when content differs cannot be decided
automatically -- that is a human judgement. --apply therefore requires
--from, and copies from that branch to the others.

Usage:
    pfiles-sync.py --repo . --check
    pfiles-sync.py --repo . --check --json
    pfiles-sync.py --repo . --apply --from 18.0 --push

Exit codes:
    0  no drift (--check) / everything in sync (--apply)
    1  drift found (--check)
    2  invalid usage
    5  environment error (git missing, branch absent)
"""

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys

# Extensions treated as p-files. Same list as the hook and the checker.
EXTENSIONS = (".py", ".xml", ".js", ".csv", ".sh", ".html", ".htm")


def die(msg, code=5):
    print("pfiles-sync: %s" % msg, file=sys.stderr)
    sys.exit(code)


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", repo] + list(args),
                          capture_output=True, text=True)
    if check and proc.returncode != 0:
        die("git %s failed: %s" % (" ".join(args), proc.stderr.strip()[:300]))
    return proc


def edition_branches(repo, wanted):
    """Those of 'wanted' that exist as a branch (local or origin/)."""
    out = git(repo, "for-each-ref", "--format=%(refname:short)",
              "refs/heads", "refs/remotes").stdout
    have = {line.strip().rsplit("/", 1)[-1] for line in out.splitlines() if line.strip()}
    return [e for e in wanted if e in have]


def ref(repo, branch):
    """The ref to read: origin/<branch> when it exists, else the local branch.

    CI always has origin/. A local repo may not, and reading the local branch
    then is the same question asked of the same tree.
    """
    if git(repo, "rev-parse", "--verify", "--quiet", "origin/%s" % branch,
           check=False).returncode == 0:
        return "origin/%s" % branch
    return branch


def pfiles_on(repo, branch):
    """P-files present on the branch, as relative paths."""
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch)).stdout
    return {line.strip() for line in out.splitlines()
            if line.strip().endswith(tuple(".p" + e for e in EXTENSIONS))}


def csv_on(repo, branch):
    """Data CSV files present on the branch, as relative paths.

    A CSV is DATA, not code. It CAN be a p-file -- preprocess reads .p.csv
    and '# #if VERSION' works there (verified) -- but almost never needs to
    be: 72 of 75 CSVs in odoo-account are byte-identical on all three
    branches. Syncing them straight across is a no-op for those, and a
    plain copy beats a p-file that says the same thing on every branch.

    A .p.csv IS a p-file and is left to pfiles_on. So is its OUTPUT: a CSV
    with a .p.csv next to it is generated, and its per-edition content is
    the p-file's business (PAIRED/STALE). Counting it here would report the
    edition difference the p-file was written to express.
    """
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch)).stdout
    paths = {line.strip() for line in out.splitlines() if line.strip()}
    generated = {p[:-len(".p.csv")] + ".csv" for p in paths
                 if p.endswith(".p.csv")}
    return {p for p in paths
            if p.endswith(".csv") and not p.endswith(".p.csv")
            and p not in generated}


def modules_on(repo, branch):
    """Module directories on the branch: those holding a manifest.

    A module is a directory with a __manifest__.py or __manifest__.p.py. The
    manifest is what makes it a module -- a stray directory with a p-file is
    not.
    """
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch)).stdout
    mods = set()
    for line in out.splitlines():
        path = line.strip()
        if path.endswith("/__manifest__.py") or path.endswith("/__manifest__.p.py"):
            mods.add(path.split("/")[0])
    return mods


def module_files(repo, branch, module):
    """Every file in the module directory on the branch, as relative paths."""
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch),
              module).stdout
    return sorted(l.strip() for l in out.splitlines() if l.strip())


def blob(repo, branch, path):
    """The file's content on the branch, or None if absent."""
    proc = git(repo, "show", "%s:%s" % (ref(repo, branch), path), check=False)
    return proc.stdout if proc.returncode == 0 else None


def blob_bytes(repo, branch, path):
    """The file's content as bytes, or None if absent.

    Used for hand-written module files, which include PNGs and icons: read as
    text they are corrupted on the way out.
    """
    proc = subprocess.run(
        ["git", "-C", repo, "show", "%s:%s" % (ref(repo, branch), path)],
        capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def module_gaps(repo, branch, modules):
    """Files a module on this branch NEEDS and does not have.

    Returns {module: sorted([relative path, ...])}.

    Two kinds of reference, both fatal for an installable module:

      * the manifest's data/demo lists a file that is not in the module
      * an __init__.py does 'from . import X' where neither X.py nor X/ exists

    This is the precise form of "a module lost its hand-written files". The
    broad form -- every file some branch has and this one lacks -- flags
    legitimate edition differences: a README, a translated .po, an icon, a
    view only 20.0 uses. Those are not defects. A manifest entry with no file
    behind it is: Odoo raises FileNotFoundError and the module cannot be
    installed at all. 19.0 in odoo-account had 16 modules whose manifest said
    installable and whose views were simply gone.

    The import check follows the REACHABLE chain only. An __init__.py that
    nothing imports is never read -- Odoo does __import__('odoo.addons.<m>')
    and stops there, so 'from . import models' in a models/__init__.py with an
    EMPTY root __init__.py is dead code, not a crash. odoo-account's
    account_remove_unique_bank_account_constraint is exactly that: its root
    __init__.py has been empty since 2023, so its models/__init__.py (which
    names a res_partner_bank that never existed) is unreachable and the module
    installs fine. Reporting it would be a false alarm.

    The tests package is a second root: odoo.tests.loader imports
    'odoo.addons.<m>.tests' by find_spec, independently of the module's own
    __init__.py.

    **modules** is the set to examine. Migrations are named after the version
    they migrate and are per-edition by construction.
    """
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch)).stdout
    present = {l.strip() for l in out.splitlines() if l.strip()}
    gaps = {}

    for module in sorted(modules):
        need = set()
        manifest = (blob(repo, branch, "%s/__manifest__.py" % module)
                    or blob(repo, branch, "%s/__manifest__.p.py" % module))
        if manifest:
            for entry in manifest_data_files(manifest):
                if "%s/%s" % (module, entry) not in present:
                    need.add("%s/%s" % (module, entry))
        for init in reachable_inits(repo, branch, module, present):
            folder = init.rsplit("/", 1)[0]
            for name in relative_imports(blob(repo, branch, init) or ""):
                if ("%s/%s.py" % (folder, name) not in present
                        and not any(p.startswith("%s/%s/" % (folder, name))
                                    for p in present)):
                    need.add("%s/%s.py" % (folder, name))
        if need:
            gaps[module] = sorted(need)
    return gaps


def reachable_inits(repo, branch, module, present=None):
    """The __init__.py files Python actually imports, starting at the root.

    A 'from . import X' in a file nothing imports is dead code, not a defect:
    Odoo loads 'odoo.addons.<module>' and stops where the imports stop. The
    tests package is a root of its own -- odoo.tests.loader reaches it with
    find_spec('.tests', mod) regardless of the module's __init__.py.

    An empty root __init__.py ends the chain at once: the module installs and
    does nothing. That is the account_remove_unique_bank_account_constraint
    case -- empty since 2023, with a models/__init__.py naming a file that
    never existed.
    """
    if present is None:
        out = git(repo, "ls-tree", "-r", "--name-only",
                  ref(repo, branch)).stdout
        present = {l.strip() for l in out.splitlines() if l.strip()}
    seen = set()
    stack = [p for p in ("%s/__init__.py" % module,
                         "%s/tests/__init__.py" % module) if p in present]
    while stack:
        path = stack.pop()
        if path in seen:
            continue
        seen.add(path)
        folder = path.rsplit("/", 1)[0]
        for name in relative_imports(blob(repo, branch, path) or ""):
            sub = "%s/%s/__init__.py" % (folder, name)
            if sub in present:
                stack.append(sub)
    return sorted(seen)


def manifest_data_files(text):
    """The data/demo entries of a manifest, as relative paths.

    literal_eval: a p-manifest's conditionals live in comments (# #if), so the
    dict literal still parses. A manifest that cannot be read yields nothing --
    this must not turn into a manifest linter.
    """
    try:
        value = ast.literal_eval(text)
    except (SyntaxError, ValueError):
        return []
    if not isinstance(value, dict):
        return []
    entries = []
    for key in ("data", "demo", "init_xml", "update_xml"):
        for entry in value.get(key) or []:
            if not isinstance(entry, str) or not entry:
                continue
            if "/" not in entry and "." not in entry:
                continue      # a bare name is not a path we can check
            entries.append(entry)
    return entries


def missing_python(repo, branch, modules, others):
    """Modules on this branch that lost their Python entry point.

    Returns {module: donor_branch}.

    A module needs a root __init__.py for Odoo to load ANY of its code:
    load_openerp_module does __import__('odoo.addons.<module>'), and a
    directory without __init__.py is a namespace package that imports to
    nothing. The models are never defined, and every view that names one of
    their fields fails at install with 'Field ... does not exist'. 19.0 in
    odoo-account had 14 such modules -- 12 of them with ZERO .py files left
    (account_notice_period, project_tags_company, res_config_quests, ...),
    each with an __init__.py that says 'from . import models' on both 18.0
    and 20.0.

    Signal: THIS branch has no root __init__.py, and another branch has a
    NON-EMPTY one AND real implementation code (a .py that is neither the
    manifest nor an __init__.py, with content). An empty __init__.py is not a
    defect -- a pure view module legitimately has one. Nor is an __init__.py
    that only points at XML: account_move_report's 20.0 __init__.py says
    'from . import report' and there is no report/*.py anywhere, its report
    being a QWeb template in an .xml.

    The p-file sync never carried these files: __init__.py is in
    pfiles-check's EXCLUDED_NAMES, so it is neither synced nor reported.

    **others** is the branches to borrow from, in order of preference.
    """
    present = {l.strip() for l in git(
        repo, "ls-tree", "-r", "--name-only", ref(repo, branch)).stdout.splitlines()
        if l.strip()}
    out = {}
    for module in sorted(modules):
        if "%s/__init__.py" % module in present:
            continue
        for other in others:
            if other == branch:
                continue
            text = blob(repo, other, "%s/__init__.py" % module)
            if not text or not text.strip():
                continue
            if _implementation_files(repo, other, module):
                out[module] = other
                break
    return out


def _implementation_files(repo, branch, module):
    """The module's .py files that are real code: not a manifest, not an
    __init__.py, not a p-file, and not empty."""
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch),
              module).stdout
    keep = []
    for line in out.splitlines():
        path = line.strip()
        if not path or not path.endswith(".py") or path.endswith(".p.py"):
            continue
        name = path.rsplit("/", 1)[-1]
        if name in ("__manifest__.py", "__init__.py"):
            continue
        if (blob(repo, branch, path) or "").strip():
            keep.append(path)
    return sorted(keep)


def python_files(repo, branch, module):
    """Every .py file to copy for a module shell: the code and the __init__.py.

    Not a .p.py -- those are p-files and belong to the p-file loop.
    """
    out = git(repo, "ls-tree", "-r", "--name-only", ref(repo, branch),
              module).stdout
    keep = []
    for line in out.splitlines():
        path = line.strip()
        if not path or not path.endswith(".py") or path.endswith(".p.py"):
            continue
        if path.rsplit("/", 1)[-1] == "__manifest__.py":
            continue
        keep.append(path)
    return sorted(keep)


ALLOW_FILE = ".pfiles-allow"


def allow_entries(repo, branch):
    """The paths in .pfiles-allow on the branch, as a set.

    One path per line; '#' starts a comment (pfiles-check.py skips it). Read
    through the same rule so the two scripts cannot disagree about what a
    line means.
    """
    text = blob(repo, branch, ALLOW_FILE) or ""
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(os.path.normpath(line).replace(os.sep, "/"))
    return out


RELATIVE_IMPORT = re.compile(r"^\s*from\s+\.\s+import\s+(\w+)\s*$")


def relative_imports(text):
    """Module names in 'from . import X' lines of an __init__.py."""
    names = []
    for line in text.splitlines():
        match = RELATIVE_IMPORT.match(line)
        if match:
            names.append(match.group(1))
    return names


def check(repo, branches):
    """Return the drift between the edition branches.

    Four kinds, because they need different repairs:

      missing_files         p-files that exist on some branch but not on another
      diverged              the same p-file with different content on two branches
      missing_modules       a whole MODULE that exists on some branch but not on
                            another -- a module added on one branch, or renamed
                            there (the old name is then a module that should go)
      missing_module_files  a module that IS on the branch but cannot be loaded
                            there: its manifest lists a data file that is not
                            in the module, or an __init__.py imports a module
                            that does not exist
      missing_python        a module on the branch that lost its Python entry
                            point: no root __init__.py, while another branch
                            has a non-empty one. The module imports to
                            nothing, its models are never defined, and every
                            view naming their fields fails at install
      missing_csv           a data CSV that exists on some branch but not on
                            another -- CSV needs no p-file, it is copied whole
      diverged_csv          the same CSV with different content on two branches
                            -- NOT a sync job: the code differs, and copying a
                            side over the other breaks it

    The module list is the outer question: a module that is absent on a
    branch is not a handful of missing files, it is a module that was never
    carried over. Repairing only its p-files (what --apply used to do) left a
    broken half-module behind: the generated files came along, the README,
    the __init__.py and every hand-written file did not.
    """
    per_branch = {b: pfiles_on(repo, b) for b in branches}
    union = set()
    for files in per_branch.values():
        union |= files

    missing = {}
    for b in branches:
        absent = sorted(union - per_branch[b])
        if absent:
            missing[b] = absent

    # A module on every branch that cannot be loaded on one of them: its
    # manifest lists a file that is not there, or an __init__.py imports a
    # module that does not exist. The p-file sync carries p-files and their
    # expansion and nothing else, so a module that exists everywhere kept its
    # p-files in step while silently losing the rest -- 19.0 in odoo-account
    # had 16 modules whose manifest said installable and whose views were gone.
    modules_by_branch = {b: modules_on(repo, b) for b in branches}
    common_modules = set.intersection(*modules_by_branch.values()) \
        if modules_by_branch else set()
    missing_plain = {}
    for b in branches:
        gaps = module_gaps(repo, b, common_modules)
        if gaps:
            missing_plain[b] = ["%s" % path
                                for module in sorted(gaps)
                                for path in gaps[module]]

    # A module on every branch whose Python entry point is gone: no root
    # __init__.py while another branch's is non-empty. Different defect from
    # the file gaps above -- there the module's own manifest or __init__
    # points at a missing file; here the module cannot be imported at all.
    missing_python_branch = {}
    for b in branches:
        gone = missing_python(repo, b, common_modules, branches)
        if gone:
            missing_python_branch[b] = dict(sorted(gone.items()))

    # CSV is DATA, not code. It needs no p-file: the file is copied straight
    # across and says the same thing on every edition. A CSV that is missing
    # on a branch is therefore drift of its own kind -- the manifest of that
    # branch may be loading it.
    csv_by_branch = {b: csv_on(repo, b) for b in branches}
    csv_union = set()
    for files in csv_by_branch.values():
        csv_union |= files
    missing_csv = {}
    diverged_csv = []
    for b in branches:
        absent = sorted(csv_union - csv_by_branch[b])
        if absent:
            missing_csv[b] = absent
    for path in sorted(csv_union):
        contents = {b: blob(repo, b, path) for b in branches
                    if path in csv_by_branch[b]}
        if len(set(contents.values())) > 1:
            # CSV cannot hold '# #if VERSION' in a way that makes the rows
            # differ (preprocess can, but the file then IS a p-file). Two
            # different CSVs with the same name on two editions means the
            # CODE differs: one branch has models the other does not. The
            # sync will not pick a side -- copying yesterday's access rules
            # onto a branch whose models changed either crashes the install
            # (dangling model_ external id) or silently grants the wrong
            # rights. Repair the code. Then the file is identical by itself.
            diverged_csv.append({"path": path, "branches": sorted(contents)})

    diverged = []
    for path in sorted(union):
        contents = {}
        for b in branches:
            if path in per_branch[b]:
                contents[b] = blob(repo, b, path)
        if len(set(contents.values())) > 1:
            diverged.append({"path": path, "branches": sorted(contents)})

    modules = modules_by_branch
    all_modules = set()
    for mods in modules.values():
        all_modules |= mods
    missing_modules = {}
    for b in branches:
        absent = sorted(all_modules - modules[b])
        if absent:
            missing_modules[b] = absent

    return {"missing": missing, "diverged": diverged,
            "missing_modules": missing_modules,
            "missing_module_files": missing_plain,
            "missing_python": missing_python_branch,
            "missing_csv": missing_csv,
            "diverged_csv": diverged_csv,
            "editions": branches,
            "counts": {b: len(per_branch[b]) for b in branches}}


def apply(repo, branches, source, push):
    """Copy every p-file from 'source' to the other branches and expand there."""
    if source not in branches:
        die("source branch %s does not exist (have: %s)"
            % (source, ", ".join(branches)), 2)

    # The union of all p-files, not just the source's: a file present on only
    # ONE branch is drift too and must reach the others. The source decides
    # the content when the file exists on several branches.
    src_files = set()
    for b in branches:
        src_files |= pfiles_on(repo, b)
    changed = {}

    # A MODULE that exists on the source branch and not on another is copied
    # whole -- every file, not just its p-files. Copying only the p-files and
    # their expansion left a half module behind: the generated files arrived,
    # the README, the __init__.py and every hand-written file did not, and the
    # module could not be imported (its __init__ imports a package whose
    # __init__.py was never copied).
    #
    # A module that exists on another branch but NOT on the source is removed
    # there. That is what a rename looks like from here: the new name is a
    # module to add, the old name is a module that is gone.
    src_modules = modules_on(repo, source)
    changed_modules = {}

    for branch in branches:
        # The source branch is not skipped: it may lack a file that only
        # exists on another branch, and then it should get it too.
        theirs = pfiles_on(repo, branch)
        todo = []
        wanted = {}
        for path in sorted(src_files):
            want = blob(repo, source, path)
            if want is None:
                # The file exists only on branches other than the source.
                # Then the branch that HAS the file is the source for that
                # particular file -- a unique file is spread, not ignored.
                for other in branches:
                    if other == branch:
                        continue
                    cand = blob(repo, other, path)
                    if cand is not None:
                        want = cand
                        break
            if want is None:
                continue
            have = blob(repo, branch, path) if path in theirs else None
            if have != want:
                todo.append(path)
                wanted[path] = want

        # Modules to add (on the source, not here) and to remove (here, not
        # on the source). A module that is on the source and here is synced
        # file by file above.
        here_modules = modules_on(repo, branch)
        add_modules = sorted(src_modules - here_modules)
        drop_modules = sorted(here_modules - src_modules)

        # A p-file that belongs to a module the source branch does NOT have is
        # not spread: the module is gone (it was renamed, or removed), and
        # copying its files back would recreate it. That is what happened to
        # partner_statement_vrtl -- the old name of account_partner_statement.
        # The file loop above takes the union of every branch, so it would
        # otherwise put the old module back on the source branch.
        #
        # The test is against the SOURCE, not against drop_modules: on the
        # source branch itself drop_modules is empty by definition (here ==
        # source), so it would filter nothing exactly where it matters most.
        todo = [p for p in todo if p.split("/")[0] in src_modules]

        # A module on every branch that cannot be loaded on THIS one: the
        # source has the file its manifest or __init__ points at, this branch
        # does not. The p-file loop above carries p-files and their expansion
        # and nothing else, so a module present on both branches kept its
        # p-files in step while losing the rest -- 19.0 in odoo-account had 16
        # modules whose manifest said installable and whose views were gone.
        #
        # Only what is genuinely MISSING is copied. The broad form (every file
        # the source has) would overwrite legitimate edition differences: a
        # README, a .po, an icon, a view only one edition uses.
        #
        # Kept in a list of its own: these are copied as BYTES. A module ships
        # PNGs and icons, and decoding those as text corrupts them.
        common_modules = src_modules & here_modules
        plain_todo = []
        for module, paths in module_gaps(repo, branch, common_modules).items():
            for path in paths:
                if blob_bytes(repo, source, path) is not None:
                    plain_todo.append(path)

        # A module on this branch that lost its Python entry point. The root
        # __init__.py is in pfiles-check's EXCLUDED_NAMES, so the p-file sync
        # neither carried it nor reported it -- and a module without it
        # imports to nothing: 19.0 had 14 such shells, 12 with zero .py left.
        shells = missing_python(repo, branch, common_modules, branches)
        python_todo = []
        for module, _donor in sorted(shells.items()):
            for path in python_files(repo, source, module):
                python_todo.append(path)

        # CSV is DATA. It needs no p-file and no manifest condition to be the
        # same on every edition -- it just IS the same file on every edition.
        # A CSV that is missing here is copied across as bytes, like any other
        # data file.
        #
        # But a CSV that DIFFERS is never overwritten. Two different files
        # with the same name mean the CODE differs: one branch has models the
        # other does not, and its access rules name those models. Copying
        # yesterday's rules onto changed models crashes the install
        # (dangling model_<name> external id) or silently grants the wrong
        # rights. That is a code repair, not a sync. The two such files in
        # odoo-account (account_fiscal_year_vrtl, account_deferred_revenue_
        # expenses_lms) are exactly this case.
        csv_by_branch = {b: csv_on(repo, b) for b in branches}
        csv_union = set()
        for files in csv_by_branch.values():
            csv_union |= files
        csv_here = csv_by_branch[branch]
        csv_todo = []
        csv_from = {}
        for path in sorted(csv_union - csv_here):
            if path.split("/")[0] not in src_modules:
                continue                    # module is gone: do not resurrect
            # The source decides the content; a CSV that exists on ONE branch
            # only is spread from the branch that has it, like a unique
            # p-file. odoo-account 20.0 had ir.access.csv with no counterpart
            # on 18.0/19.0 -- the side-by-side layout needs both files on
            # every branch, the manifest picks one with '# #if VERSION'.
            origin = source if path in csv_by_branch[source] else next(
                b for b in branches if path in csv_by_branch[b])
            # Two different CSVs with the same name on two editions mean the
            # CODE differs -- one branch has models the other does not, and its
            # access rules name those models. Never pick a side: copying
            # yesterday's rules onto changed models crashes the install
            # (dangling model_<name> external id) or silently grants the wrong
            # rights. Repair the code instead; then the file is identical by
            # itself. odoo-account's account_fiscal_year_vrtl and
            # account_deferred_revenue_expenses_lms are exactly this case.
            if any(path in csv_by_branch[other]
                   and blob(repo, other, path) != blob(repo, origin, path)
                   for other in branches):
                continue
            csv_todo.append(path)
            csv_from[path] = origin

        if not todo and not plain_todo and not python_todo and not csv_todo \
                and not add_modules and not drop_modules:
            continue

        # Work in a temporary worktree so the checked-out branch is untouched.
        work = os.path.join(repo, ".git", "pfiles-sync-%s" % branch)
        subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", work],
                       capture_output=True)
        git(repo, "worktree", "add", "-f", "--detach", work, "origin/%s" % branch)

        for path in todo:
            content = wanted[path]
            dest = os.path.join(work, path)
            os.makedirs(os.path.dirname(dest) or work, exist_ok=True)
            with open(dest, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)

        # The hand-written files of a module that is on every branch. Bytes,
        # not text: a module ships PNGs and icons.
        #
        # Each written file must also stay ALLOW-LISTED on this branch.
        # pfiles-check does not ask whether a file is a defect -- it asks
        # whether the file is a p-file, the output of a p-file, or named in
        # .pfiles-allow. A file copied in without its allow entry is therefore
        # UNEXPLAINED and the gate fails: syncing the file but not its
        # permission repairs the module and breaks the build. odoo-account
        # 19.0 showed 55 such files after the first version of this repair.
        #
        # Only entries the DELIVERING branch already allows are carried over.
        # A file that was never allow-listed there has no permission to
        # inherit, and inventing one would launder an UNEXPLAINED.
        allow_here = allow_entries(repo, branch)
        written = []
        # Which branch each written file came from. A file spread from another
        # branch inherits THAT branch's permission, not the source's: the
        # source never had the file and has nothing to lend.
        written_from = {}

        for path in plain_todo:
            content = blob_bytes(repo, source, path)
            if content is None:
                continue
            dest = os.path.join(work, path)
            os.makedirs(os.path.dirname(dest) or work, exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(content)
            written.append(path)
            written_from[path] = source

        for path in csv_todo:
            content = blob_bytes(repo, csv_from[path], path)
            if content is None:
                continue
            dest = os.path.join(work, path)
            os.makedirs(os.path.dirname(dest) or work, exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(content)
            written.append(path)
            written_from[path] = csv_from[path]

        for path in python_todo:
            # The module's Python package, taken from the branch that is the
            # source. Never a .p.py: those are p-files and come from the
            # p-file loop.
            content = blob_bytes(repo, source, path)
            if content is None:
                continue
            dest = os.path.join(work, path)
            os.makedirs(os.path.dirname(dest) or work, exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(content)
            written.append(path)
            written_from[path] = source

        # A whole module from the source branch: every file it has there.
        #
        # BYTES, not text. A module ships PNG and SVG icons, and blob() reads
        # stdout as UTF-8: a banner.png raised
        #   UnicodeDecodeError: 'utf-8' codec can't decode byte 0x89
        # and killed the whole sync before it wrote anything.
        for module in add_modules:
            for path in module_files(repo, source, module):
                content = blob_bytes(repo, source, path)
                if content is None:
                    continue
                dest = os.path.join(work, path)
                os.makedirs(os.path.dirname(dest) or work, exist_ok=True)
                with open(dest, "wb") as fh:
                    fh.write(content)
                written.append(path)
                written_from[path] = source

        allow_src_of = {b: allow_entries(repo, b) for b in branches}
        need_allow = sorted(
            p for p in set(written)
            if p not in allow_here
            and p in allow_src_of.get(written_from.get(p, source), ()))
        if need_allow:
            allow_path = os.path.join(work, ALLOW_FILE)
            existing = ""
            if os.path.exists(allow_path):
                with open(allow_path, encoding="utf-8") as fh:
                    existing = fh.read()
            if existing and not existing.endswith("\n"):
                existing += "\n"
            with open(allow_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(existing)
                for path in need_allow:
                    fh.write(path + "\n")

        # A module that is not on the source branch does not belong here.
        # This is what a rename looks like: the old name is gone.
        for module in drop_modules:
            shutil.rmtree(os.path.join(work, module), ignore_errors=True)

        # Expand for THIS edition and put the generated code in the tree.
        # The expansion writes to a directory outside the tree, so nothing
        # half-finished ends up in the commit.
        expand = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "pfiles-expand.py")
        outroot = os.path.join(repo, ".git", "pfiles-sync-expand-%s" % branch)
        subprocess.run(["rm", "-rf", outroot], capture_output=True)
        copied = 0
        if os.path.exists(expand):
            subprocess.run([sys.executable, expand, "--repo", work,
                            "--version", branch, "--out", outroot],
                           capture_output=True, text=True)
            for root, _dirs, files in os.walk(outroot):
                for name in files:
                    srcf = os.path.join(root, name)
                    rel = os.path.relpath(srcf, outroot)
                    if rel.endswith(tuple(".p" + e for e in EXTENSIONS)):
                        continue        # the p-files are already copied
                    dst = os.path.join(work, rel)
                    os.makedirs(os.path.dirname(dst) or work, exist_ok=True)
                    with open(srcf, "rb") as a, open(dst, "wb") as b:
                        b.write(a.read())
                    copied += 1
            subprocess.run(["rm", "-rf", outroot], capture_output=True)
        print("pfiles-sync: %s -- %d p-files, %d module files, %d python, %d csv, "
              "%d generated"
              % (branch, len(todo), len(plain_todo), len(python_todo),
                 len(csv_todo), copied),
              file=sys.stderr)

        git(work, "add", "-A")
        msg = ("pfiles: sync from %s\n\n"
               "The same p-files must exist on every edition branch; edition\n"
               "differences are expressed with '# #if VERSION' inside the file.\n"
               "The generated files are expanded for %s." % (source, branch))
        if add_modules:
            msg += ("\n\nModules copied whole from %s: %s"
                    % (source, ", ".join(add_modules)))
        if drop_modules:
            msg += ("\n\nModules removed -- they are not on %s: %s"
                    % (source, ", ".join(drop_modules)))
        if csv_todo:
            msg += ("\n\nData files copied straight across (a CSV needs no "
                    "p-file): %s" % ", ".join(csv_todo))
        if python_todo:
            msg += ("\n\nPython entry point restored -- the module imported to "
                    "nothing: %s" % ", ".join(sorted(
                        {p.split("/")[0] for p in python_todo})))
        proc = git(work, "-c", "user.email=ci@vertel.se",
                   "-c", "user.name=pfiles-sync", "commit", "-q", "-m", msg,
                   check=False)
        if proc.returncode != 0:
            changed[branch] = "nothing to commit"
        else:
            sha = git(work, "rev-parse", "--short", "HEAD").stdout.strip()
            changed[branch] = "%s (%d files)" % (
                sha, len(todo) + len(plain_todo) + len(csv_todo)
                + len(python_todo))
            # The commit lives on a detached HEAD inside a temporary worktree
            # that is removed below. Without moving the branch, the commit is
            # unreachable and is garbage-collected -- the sync reports success
            # and changes nothing. Always advance the local branch.
            full = git(work, "rev-parse", "HEAD").stdout.strip()
            mv = git(repo, "branch", "-f", branch, full, check=False)
            if mv.returncode != 0:
                # 'git branch -f' refuses to move a branch that is checked out
                # in a worktree -- and the branch you ran the sync FROM is
                # always checked out. That is the usual case, so the silent
                # failure made the sync report success and change nothing: the
                # commit was made on a detached HEAD in a temporary worktree
                # and then thrown away with it.
                #
                # If the branch is checked out HERE, move HEAD instead (the
                # index and working tree are updated to match, which is what
                # the user wants after a sync anyway).
                if git(repo, "rev-parse", "--abbrev-ref", "HEAD",
                       check=False).stdout.strip() == branch:
                    git(repo, "reset", "--hard", full, check=False)
                    mv = git(repo, "rev-parse", branch, check=False)
                    if mv.returncode == 0 and mv.stdout.strip() == full:
                        mv = subprocess.CompletedProcess([], 0)
                if mv.returncode != 0:
                    changed[branch] += " BRANCH NOT MOVED"
            if push:
                # Push the branch we just moved, not HEAD: HEAD lives in a
                # temporary worktree that was checked out from origin/<branch>
                # and is removed below. Pushing HEAD from there sent the OLD
                # commit and left the sync commit unreachable.
                p = git(repo, "push", "origin", "%s:refs/heads/%s" % (branch, branch),
                        check=False)
                changed[branch] += " pushed" if p.returncode == 0 else " PUSH FAILED"
        subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", work],
                       capture_output=True)

    return changed


def main():
    ap = argparse.ArgumentParser(description="Sync p-files between edition branches.")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--editions", default="18.0,19.0,20.0")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--from", dest="source", help="source branch for --apply")
    ap.add_argument("--push", action="store_true", help="push after --apply")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if not args.check and not args.apply:
        die("specify --check or --apply", 2)

    wanted = [e.strip() for e in args.editions.split(",") if e.strip()]
    branches = edition_branches(args.repo, wanted)
    if not branches:
        die("no edition branches found (wanted: %s)" % ", ".join(wanted))
    git(args.repo, "fetch", "-q", "origin", check=False)

    if args.check:
        result = check(args.repo, branches)
        drift = bool(result["missing"] or result["diverged"]
                     or result["missing_modules"]
                     or result["missing_module_files"]
                     or result["missing_python"]
                     or result["missing_csv"] or result["diverged_csv"])
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print("p-files per branch: %s" % ", ".join(
                "%s=%d" % (b, n) for b, n in result["counts"].items()))
            for b, files in result["missing"].items():
                print("\nMissing on %s (%d):" % (b, len(files)))
                for f in files:
                    print("  - %s" % f)
            if result["diverged"]:
                print("\nSame file, different content (%d):" % len(result["diverged"]))
                for d in result["diverged"]:
                    print("  - %s  [%s]" % (d["path"], ", ".join(d["branches"])))
            for b, mods in result["missing_modules"].items():
                print("\nModule missing on %s (%d):" % (b, len(mods)))
                for m in mods:
                    print("  - %s" % m)
            for b, files in result["missing_module_files"].items():
                print("\nModule file missing on %s (%d):" % (b, len(files)))
                for f in files:
                    print("  - %s" % f)
            for b, mods in result["missing_python"].items():
                print("\nModule has no Python entry point on %s (%d) -- it "
                      "imports to nothing:" % (b, len(mods)))
                for module, donor in sorted(mods.items()):
                    print("  - %s  (borrow the package from %s)"
                          % (module, donor))
            for b, files in result["missing_csv"].items():
                print("\nCSV missing on %s (%d):" % (b, len(files)))
                for f in files:
                    print("  - %s" % f)
            if result["diverged_csv"]:
                print("\nSame CSV, different content (%d) -- a CODE difference, "
                      "not synced:" % len(result["diverged_csv"]))
                for d in result["diverged_csv"]:
                    print("  - %s  [%s]" % (d["path"], ", ".join(d["branches"])))
            if not drift:
                print("\nNo drift: same p-files, same content.")
        return 1 if drift else 0

    if not args.source:
        die("--apply requires --from <branch> -- which branch is the source is "
            "a judgement call, not something the script can decide", 2)
    changed = apply(args.repo, branches, args.source, args.push)
    if args.json:
        print(json.dumps({"source": args.source, "changed": changed}, ensure_ascii=False))
    else:
        for b, what in changed.items():
            print("%s: %s" % (b, what))
        if not changed:
            print("Nothing to do -- the branches are already in sync.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
