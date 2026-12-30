#!/usr/bin/env python3
"""Tests for the pfiles scripts.

Run with:
    python3 -m pytest tests/ -q
    python3 tests/test_pfiles.py          # no pytest needed

The tests use throwaway git repositories and never touch a real one. The
install script is tested for its classification logic only -- it needs a
working Odoo, which is the CI job's business, not a unit test's.
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")


def load(name):
    """Import a script by path (they are not a package)."""
    path = os.path.join(SCRIPTS, name)
    spec = importlib.util.spec_from_file_location(name.replace(".", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_mod = load("pfiles-check.py")
manifest_mod = load("pfiles-manifest-version.py")
editions_mod = load("pfiles-editions.py")
expand_mod = load("pfiles-expand.py")
sync_mod = load("pfiles-sync.py")
notify_mod = load("pfiles-notify.py")


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", repo] + list(args),
                          capture_output=True, text=True, check=check)


class Repo:
    """A throwaway git repo with edition branches."""

    def __init__(self, branches=("18.0",), files=None):
        self.path = tempfile.mkdtemp(prefix="pfiles-test-")
        git(self.path, "init", "-q", "-b", branches[0], ".")
        git(self.path, "config", "user.email", "t@t")
        git(self.path, "config", "user.name", "t")
        git(self.path, "config", "commit.gpgsign", "false")
        self.write(".gitkeep", "")
        self.commit("init")
        for b in branches[1:]:
            git(self.path, "branch", b)
        for name, content in (files or {}).items():
            self.write(name, content)

    def write(self, rel, content):
        full = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(full) or self.path, exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)

    def commit(self, msg):
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", msg)

    def cleanup(self):
        shutil.rmtree(self.path, ignore_errors=True)


class TestPfileSplit(unittest.TestCase):
    """The '.p' sits BEFORE the extension -- the classic trap."""

    def test_p_py(self):
        self.assertEqual(check_mod.pfile_split("a.p.py"), ("a.py", ".p.py"))

    def test_p_xml(self):
        self.assertEqual(check_mod.pfile_split("a.p.xml"), ("a.xml", ".p.xml"))

    def test_double_extension_is_wrong(self):
        # a.py.p.py must not be produced by pepfile_hint; if it appears, the
        # split yields a.py.py and creates a new defect.
        self.assertEqual(check_mod.pfile_split("a.py.p.py"),
                         ("a.py.py", ".p.py"))

    def test_non_pfile(self):
        self.assertEqual(check_mod.pfile_split("a.py"), (None, None))


class TestPepfileHint(unittest.TestCase):
    """The hint must insert '.p' before the extension, not append it."""

    def test_py(self):
        self.assertEqual(check_mod.pepfile_hint("test_x.py"), "test_x.p.py")

    def test_xml(self):
        self.assertEqual(check_mod.pepfile_hint("a.xml"), "a.p.xml")

    def test_nested(self):
        self.assertEqual(check_mod.pepfile_hint("models/crm.py"),
                         "models/crm.p.py")

    def test_roundtrip(self):
        # The hint must survive pfile_split unchanged.
        for name in ("a.py", "a.xml", "a.csv", "b/c.js"):
            hinted = check_mod.pepfile_hint(name)
            self.assertEqual(check_mod.pfile_split(hinted)[0], name,
                             "%s -> %s does not round-trip" % (name, hinted))


class TestEditionProfile(unittest.TestCase):
    """18/19 are legacy, 20 is modern."""

    def test_legacy(self):
        for v in ("18.0", "19.0"):
            p = check_mod.edition_profile(v)
            self.assertEqual(p["security_format"], "legacy")
            self.assertEqual(p["security_filename"], "ir.model.access.csv")

    def test_modern(self):
        p = check_mod.edition_profile("20.0")
        self.assertEqual(p["security_format"], "modern")
        self.assertEqual(p["security_filename"], "ir.access.csv")

    def test_unknown_edition_skips_checks(self):
        self.assertIsNone(check_mod.edition_profile("99.0"))


class TestSecurityFindings(unittest.TestCase):
    """The security checks, against real files on disk."""

    def setUp(self):
        self.repo = Repo()

    def tearDown(self):
        self.repo.cleanup()

    def _findings(self, version, filename, header, manifest_data=None):
        self.repo.write("mod/__init__.py", "")
        self.repo.write("mod/security/" + filename, header + "\n")
        data = manifest_data if manifest_data is not None else ["security/" + filename]
        self.repo.write("mod/__manifest__.py",
                        "{'name': 'M', 'data': %r}" % (data,))
        findings, _info = check_mod.security_findings(
            os.path.join(self.repo.path, "mod"), version)
        return findings

    LEGACY = "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink"
    MODERN = "id,name,model_id,group_id/id,operation,domain"

    def test_legacy_file_on_20_fails(self):
        f = self._findings("20.0", "ir.model.access.csv", self.LEGACY)
        kinds = [x[1] for x in f]
        self.assertIn("WRONG_SECURITY_FORMAT", kinds)

    def test_modern_file_on_18_fails(self):
        f = self._findings("18.0", "ir.access.csv", self.MODERN)
        self.assertIn("WRONG_SECURITY_FORMAT", [x[1] for x in f])

    def test_correct_file_passes(self):
        self.assertEqual(self._findings("20.0", "ir.access.csv", self.MODERN), [])
        self.assertEqual(self._findings("18.0", "ir.model.access.csv", self.LEGACY), [])

    def test_unlisted_other_edition_file_is_harmless(self):
        # The side-by-side layout: the file for the OTHER edition sits in
        # security/ but is not loaded. That must not be an error.
        self.repo.write("mod/__init__.py", "")
        self.repo.write("mod/security/ir.access.csv", self.MODERN + "\n")
        self.repo.write("mod/security/ir.model.access.csv", self.LEGACY + "\n")
        self.repo.write("mod/__manifest__.py",
                        "{'name': 'M', 'data': ['security/ir.model.access.csv']}")
        findings, _ = check_mod.security_findings(
            os.path.join(self.repo.path, "mod"), "18.0")
        self.assertEqual(findings, [],
                         "an unlisted file for the other edition must be harmless")

    def test_uid_domain_on_20_fails(self):
        row = "a1,r,res.partner,base.group_user,crud,[('user_id','=',uid)]"
        f = self._findings("20.0", "ir.access.csv", self.MODERN + "\n" + row)
        self.assertIn("BAD_DOMAIN_NAME", [x[1] for x in f])

    def test_user_id_domain_on_20_passes(self):
        row = "a1,r,res.partner,base.group_user,crud,[('user_id','=',user.id)]"
        f = self._findings("20.0", "ir.access.csv", self.MODERN + "\n" + row)
        self.assertEqual(f, [])

    def test_domain_with_commas_is_joined(self):
        # Odoo writes the domain unquoted, so csv splits it. A naive row[idx]
        # read would miss uid in the tail.
        row = "a1,r,res.partner,base.group_user,crud,[('user_id','=',uid),('a','=',1)]"
        f = self._findings("20.0", "ir.access.csv", self.MODERN + "\n" + row)
        self.assertIn("BAD_DOMAIN_NAME", [x[1] for x in f],
                      "uid stranded after a comma must still be found")


class TestManifestVersion(unittest.TestCase):
    """A p-file manifest holds the plain module version -- never an edition."""

    def setUp(self):
        self.repo = Repo()

    def tearDown(self):
        self.repo.cleanup()

    def _check(self, version, generated, source=None):
        root = os.path.join(self.repo.path, "mod")
        self.repo.write("mod/__init__.py", "")
        if source is not None:
            self.repo.write("mod/__manifest__.p.py", source)
        self.repo.write("mod/__manifest__.py", generated)
        return check_mod.manifest_version_findings(root, version)

    # -- the rule: no edition in the p-file -------------------------------

    def test_plain_module_version_passes(self):
        f, info = self._check("18.0",
                              "{'name': 'M', 'version': '1.0.0'}",
                              "{'name': 'M', 'version': '1.0.0'}")
        self.assertEqual(f, [])
        self.assertEqual(info["version"], "1.0.0")

    def test_two_part_module_version_passes(self):
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '1.0'}",
                           "{'name': 'M', 'version': '1.0'}")
        self.assertEqual(f, [])

    def test_own_edition_prefix_fails(self):
        # 18.0 on the 18.0 branch: adapt_version() would pass it through, so
        # the manifest merely repeats what Odoo adds -- still a p-file that
        # names one edition and breaks on the next.
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '18.0.1.0.0'}",
                           "{'name': 'M', 'version': '18.0.1.0.0'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])
        self.assertIn("names an Odoo edition", f[0][3])
        self.assertIn("1.0.0", f[0][3])

    def test_foreign_edition_prefix_fails(self):
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '20.0.1.0'}",
                           "{'name': 'M', 'version': '20.0.1.0'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])
        self.assertIn("20.0.1.0", f[0][3])

    def test_unknown_series_prefix_fails(self):
        # The series list in the runner need not know 14.0 for the prefix to
        # be wrong: the shape '<major>.<minor>.<rest>' is enough.
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '14.0.3.1.0'}",
                           "{'name': 'M', 'version': '14.0.3.1.0'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])

    def test_bare_series_fails(self):
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '18.0'}",
                           "{'name': 'M', 'version': '18.0'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])
        self.assertIn("not a module version", f[0][3])

    def test_if_chain_does_not_rescue_the_manifest(self):
        # An #if VERSION chain makes the p-file edition-specific -- the one
        # thing a p-file must not be. The expanded output still names an
        # edition, so the gate fires.
        f, _ = self._check("18.0",
                           "{'name': 'M', 'version': '18.0.1.0'}",
                           "{'name': 'M'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])

    def test_hand_written_manifest_is_left_alone(self):
        # No p-source: the manifest is the source itself.
        f, info = self._check("18.0", "{'name': 'M', 'version': '18.0.1.0.0'}")
        self.assertEqual(f, [])
        self.assertFalse(info["generated"])

    def test_no_expand_still_checks_the_committed_manifest(self):
        self.repo.write("mod/__init__.py", "")
        self.repo.write("mod/__manifest__.p.py", "{'name': 'M', 'version': '18.0.1.0.0'}")
        self.repo.write("mod/__manifest__.py", "{'name': 'M', 'version': '18.0.1.0.0'}")
        proc = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "pfiles-check.py"),
             "--version", "18.0", "--no-expand", os.path.join(self.repo.path, "mod")],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("MANIFEST_VERSION", proc.stdout)

    def test_manifest_without_version_fails(self):
        f, _ = self._check("18.0", "{'name': 'M'}",
                           "{'name': 'M', 'version': '1.0'}")
        self.assertEqual([x[1] for x in f], ["MANIFEST_VERSION"])
        self.assertIn("no version", f[0][3])

    def test_version_outside_a_string_is_not_a_crash(self):
        # The regex must not need a literal manifest.
        f, _ = self._check("18.0",
                           "{'name': 'M', 'data': open(__file__).read(), "
                           "'version': '2.1'}",
                           "{'name': 'M', 'version': '2.1'}")
        self.assertEqual(f, [])


class TestManifestMigration(unittest.TestCase):
    """The migration strips the edition; it must not write an #if chain."""

    def setUp(self):
        self.repo = Repo()
        self.repo.write(".pfiles-ci", "pfiles-ci: 1\neditions: 18.0 19.0 20.0\n")

    def tearDown(self):
        self.repo.cleanup()

    def _manifest(self, body=None, root="mod"):
        self.repo.write(root + "/__init__.py", "")
        self.repo.write(root + "/__manifest__.p.py",
                        body if body is not None else
                        "{'name': 'M', 'version': '1.0'}")
        return os.path.join(self.repo.path, root, "__manifest__.p.py")

    def test_strip_series(self):
        s = manifest_mod.strip_series
        self.assertEqual(s("1.0.0", ["18.0"]), ("1.0.0", None))
        self.assertEqual(s("1.0", ["18.0"]), ("1.0", None))
        self.assertEqual(s("18.0.1.0.0", ["18.0"]), ("1.0.0", "18.0"))
        self.assertEqual(s("19.0.1.0", ["18.0"]), ("1.0", "19.0"))
        self.assertEqual(s("14.0.3.1", []), ("3.1", "14.0"))
        self.assertEqual(s("18.0", ["18.0"]), ("1.0", "18.0"))

    def test_plain_version_needs_no_migration(self):
        self._manifest("{'name': 'M', 'version': '1.0.0'}")
        self.assertEqual(manifest_mod.main(["--repo", self.repo.path, "--check"]), 0)

    def test_own_edition_prefix_is_stripped(self):
        path = self._manifest("{'name': 'M', 'version': '18.0.1.0.0'}")
        manifest_mod.main(["--repo", self.repo.path, "--apply"])
        text = open(path, encoding="utf-8").read()
        self.assertIn("'version': '1.0.0'", text)
        self.assertNotIn("18.0.1.0.0", text)

    def test_migration_writes_no_conditional(self):
        # The whole point: no '# #if VERSION' chain, on any manifest.
        path = self._manifest("{'name': 'M', 'version': '20.0.1.0'}")
        manifest_mod.main(["--repo", self.repo.path, "--apply"])
        text = open(path, encoding="utf-8").read()
        self.assertNotIn("VERSION", text)
        self.assertNotIn("# #if", text)
        self.assertIn("'version': '1.0'", text)

    def test_existing_chain_collapses_to_one_version(self):
        body = textwrap.dedent("""\
            {
                'name': 'M',
                # #if VERSION == "20.0"
                'version': '20.0.1.0',
                # #elif VERSION == "18.0"
                'version': '18.0.1.0',
                # #else
                'version': '18.0.1.0',
                # #endif
            }
            """)
        path = self._manifest(body)
        self.assertEqual(manifest_mod.main(["--repo", self.repo.path, "--check"]), 1)
        manifest_mod.main(["--repo", self.repo.path, "--apply"])
        text = open(path, encoding="utf-8").read()
        self.assertNotIn("#if", text)
        self.assertNotIn("#endif", text)
        self.assertIn("'version': '1.0'", text)

    def test_apply_is_idempotent(self):
        self._manifest("{'name': 'M', 'version': '18.0.1.0.0'}")
        manifest_mod.main(["--repo", self.repo.path, "--apply"])
        path = os.path.join(self.repo.path, "mod", "__manifest__.p.py")
        once = open(path, encoding="utf-8").read()
        self.assertEqual(manifest_mod.main(["--repo", self.repo.path, "--check"]), 0)
        manifest_mod.main(["--repo", self.repo.path, "--apply"])
        self.assertEqual(open(path, encoding="utf-8").read(), once)

    def test_check_reports_without_touching_the_file(self):
        path = self._manifest("{'name': 'M', 'version': '18.0.1.0.0'}")
        before = open(path, encoding="utf-8").read()
        self.assertEqual(manifest_mod.main(["--repo", self.repo.path, "--check"]), 1)
        self.assertEqual(open(path, encoding="utf-8").read(), before)

    def test_series_falls_back_to_the_branch(self):
        # No .pfiles-ci: the branch name is the edition.
        self.repo.write(".pfiles-ci", "")
        self.repo.write("mod/__init__.py", "")
        self.repo.write("mod/__manifest__.p.py", "{'name': 'M', 'version': '18.0.1.0'}")
        self.assertEqual(manifest_mod.branch_series(self.repo.path), ["18.0"])

    def test_no_series_is_not_a_usage_error(self):
        # Without .pfiles-ci or a usable branch the shape rule still strips it.
        self.repo.write(".pfiles-ci", "")
        self._manifest("{'name': 'M', 'version': '18.0.1.0.0'}")
        self.assertEqual(manifest_mod.main(["--repo", self.repo.path, "--check"]), 1)


class TestEditionsConfig(unittest.TestCase):
    """Reading .pfiles-ci."""

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))

    def tearDown(self):
        self.repo.cleanup()

    def test_reads_editions(self):
        self.repo.write(".pfiles-ci", "pfiles-ci: 1\neditions: 18.0 20.0\n")
        self.assertEqual(editions_mod.parse_config(
            os.path.join(self.repo.path, ".pfiles-ci")), ["18.0", "20.0"])

    def test_comma_separated(self):
        self.repo.write(".pfiles-ci", "editions: 18.0,20.0\n")
        self.assertEqual(editions_mod.parse_config(
            os.path.join(self.repo.path, ".pfiles-ci")), ["18.0", "20.0"])

    def test_deduplicates(self):
        self.repo.write(".pfiles-ci", "editions: 18.0 18.0 20.0\n")
        self.assertEqual(editions_mod.parse_config(
            os.path.join(self.repo.path, ".pfiles-ci")), ["18.0", "20.0"])

    def test_reads_deps(self):
        self.repo.write(".pfiles-ci",
                        "editions: 18.0\ndeps: OCA/dms odoo-base\n")
        editions_mod.parse_config(os.path.join(self.repo.path, ".pfiles-ci"))
        self.assertEqual(editions_mod.DEPENDENCIES, ["OCA/dms", "odoo-base"])

    def test_comments_ignored(self):
        self.repo.write(".pfiles-ci", "# a comment\neditions: 18.0\n")
        self.assertEqual(editions_mod.parse_config(
            os.path.join(self.repo.path, ".pfiles-ci")), ["18.0"])

    def test_missing_file_returns_none(self):
        self.assertIsNone(editions_mod.parse_config(
            os.path.join(self.repo.path, ".pfiles-ci")))

    def test_branches_found(self):
        have = editions_mod.branches(self.repo.path)
        self.assertIn("18.0", have)
        self.assertIn("20.0", have)

    def test_missing_branch_absent(self):
        self.assertNotIn("19.0", editions_mod.branches(self.repo.path))


class TestSyncCheck(unittest.TestCase):
    """Drift between edition branches."""

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))

    def tearDown(self):
        self.repo.cleanup()

    def test_no_drift_when_identical(self):
        self.repo.write("mod/a.p.py", "X = 1\n")
        self.repo.commit("a")
        git(self.repo.path, "checkout", "-q", "20.0")
        self.repo.write("mod/a.p.py", "X = 1\n")
        self.repo.commit("a")
        git(self.repo.path, "checkout", "-q", "18.0")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertEqual(result["missing"], {})
        self.assertEqual(result["diverged"], [])

    def test_missing_file_detected(self):
        self.repo.write("mod/a.p.py", "X = 1\n")
        self.repo.commit("a")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertIn("20.0", result["missing"])
        self.assertIn("mod/a.p.py", result["missing"]["20.0"])

    def test_diverged_content_detected(self):
        self.repo.write("mod/a.p.py", "X = 1\n")
        self.repo.commit("a")
        git(self.repo.path, "checkout", "-q", "20.0")
        self.repo.write("mod/a.p.py", "X = 2\n")
        self.repo.commit("a")
        git(self.repo.path, "checkout", "-q", "18.0")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        paths = [d["path"] for d in result["diverged"]]
        self.assertIn("mod/a.p.py", paths)


class TestSyncModules(unittest.TestCase):
    """A module is synced WHOLE -- not just its p-files.

    Copying only the p-files and their expansion left a half module behind on
    the branch that got it: the generated files arrived, the README, the
    __init__.py and every hand-written file did not, and the module could not
    be imported. odoo-account's account_partner_statement arrived on 19.0 as
    18 files of 22, without report/__init__.py -- which its __init__.py
    imports.

    A module that is not on the source branch is removed: that is what a
    rename looks like from here -- the old name is gone, the new name is a
    module to add.
    """

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))

    def tearDown(self):
        self.repo.cleanup()

    def _module(self, name, files):
        for rel, content in files.items():
            self.repo.write("%s/%s" % (name, rel), content)

    def _origin(self):
        """Point origin/<branch> at the local branch.

        apply() works in a worktree checked out from origin/<branch> -- CI
        always has those refs. A throwaway repo has only local branches.
        """
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)

    def test_module_missing_on_a_branch_is_reported(self):
        self._module("mod", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        self.repo.commit("add mod")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertIn("20.0", result["missing_modules"])
        self.assertIn("mod", result["missing_modules"]["20.0"])

    def test_a_module_is_not_a_stray_directory(self):
        # Only a directory with a manifest is a module.
        self.repo.write("notamodule/a.p.py", "X = 1\n")
        self.repo.commit("stray")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertNotIn("20.0", result.get("missing_modules", {}))

    def test_apply_copies_the_whole_module(self):
        self._module("mod", {
            "__manifest__.py": "{}\n",
            "__init__.py": "from . import a\n",
            "a.p.py": "X = 1\n",
            "README.rst": "mod\n",
            "views/x.xml": "<odoo/>\n",
        })
        self.repo.commit("add mod")
        self._origin()
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "20.0").stdout
        for rel in ("__manifest__.py", "__init__.py", "a.p.py", "README.rst",
                    "views/x.xml"):
            self.assertIn("mod/" + rel, files,
                          "the whole module must be copied, not just its p-files")

    def test_apply_copies_binary_module_files_as_bytes(self):
        # A module ships PNG and SVG icons. Reading them as text kills the
        # whole sync: blob() decodes stdout as UTF-8 and a banner.png raised
        # UnicodeDecodeError: 'utf-8' codec can't decode byte 0x89 -- after
        # which apply() had written nothing at all.
        self._module("mod", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        png = os.path.join(self.repo.path, "mod", "static", "description", "banner.png")
        os.makedirs(os.path.dirname(png), exist_ok=True)
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + bytes(range(256)))
        self.repo.commit("add mod with a png")
        self._origin()
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        got = subprocess.run(
            ["git", "-C", self.repo.path, "show",
             "20.0:mod/static/description/banner.png"],
            capture_output=True).stdout
        self.assertTrue(got.startswith(b"\x89PNG"),
                        "the PNG must arrive byte-identical, not decoded")

    def test_apply_removes_a_module_that_is_not_on_the_source(self):
        # A renamed module: the source has the new name, the other branch the
        # old one. The old name is a module that is not on the source -> gone.
        self._module("new_name", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        self.repo.commit("add new_name")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._module("old_name", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        self.repo.commit("add old_name")
        git(self.repo.path, "checkout", "-q", "18.0")
        self._origin()
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "20.0").stdout
        self.assertNotIn("old_name/", files)
        self.assertIn("new_name/__manifest__.py", files)

    def test_apply_does_not_recreate_a_removed_module_on_the_source(self):
        # A p-file that belongs to a module the source does not have must not
        # be spread back: that is the old name coming back.
        self._module("new_name", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        self.repo.commit("add new_name")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._module("old_name", {"__manifest__.py": "{}\n", "a.p.py": "X = 1\n"})
        self.repo.commit("add old_name")
        git(self.repo.path, "checkout", "-q", "18.0")
        self._origin()
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "18.0").stdout
        self.assertNotIn("old_name/", files)


class TestModuleGaps(unittest.TestCase):
    """A module on every branch must be LOADABLE on every branch.

    The p-file sync carries p-files and their expansion and nothing else. A
    module that exists on all branches therefore kept its p-files in step
    while silently losing its hand-written files: odoo-account 19.0 had 16
    modules whose manifest said installable and whose views were simply gone
    (the manifest listed them, FileNotFoundError at install).

    The check must be PRECISE. Every file some branch has and another lacks is
    NOT a defect: a README, a translated .po, an icon, a view only 20.0 uses
    are all legitimate edition differences.
    """

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))

    def tearDown(self):
        self.repo.cleanup()

    def _module(self, name, files):
        for rel, content in files.items():
            self.repo.write("%s/%s" % (name, rel), content)

    def gaps(self, branch="18.0"):
        return sync_mod.module_gaps(self.repo.path, branch, {"mod"})

    def test_a_manifest_entry_without_a_file_is_a_gap(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
        })
        self.repo.commit("mod")
        self.assertIn("mod/views/x.xml", self.gaps()["mod"])

    def test_a_manifest_entry_with_its_file_is_not(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
            "views/x.xml": "<odoo/>\n",
        })
        self.repo.commit("mod")
        self.assertEqual(self.gaps().get("mod"), None)

    def test_a_relative_import_without_its_module_is_a_gap(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "from . import models\n",
            "models/__init__.py": "from . import gone\n",
        })
        self.repo.commit("mod")
        self.assertIn("mod/models/gone.py", self.gaps()["mod"])

    def test_a_relative_import_with_its_package_is_not(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "from . import models\n",
            "models/__init__.py": "",
        })
        self.repo.commit("mod")
        self.assertEqual(self.gaps().get("mod"), None)

    def test_an_unreachable_import_is_not_a_gap(self):
        # account_remove_unique_bank_account_constraint: the root __init__.py
        # is EMPTY, so models/__init__.py is never read. Its 'from . import
        # res_partner_bank' names a file that has never existed, and the
        # module still installs fine -- it just does nothing. Odoo does
        # __import__('odoo.addons.<m>') and stops where the imports stop, so
        # dead code in an unimported __init__.py is not a crash.
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "",
            "models/__init__.py": "from . import never_existed\n",
        })
        self.repo.commit("empty root init, dead import inside")
        self.assertEqual(self.gaps().get("mod"), None)

    def test_an_empty_root_init_ends_the_chain(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "",
            "models/__init__.py": "from . import gone\n",
        })
        self.repo.commit("dead package")
        inits = sync_mod.reachable_inits(self.repo.path, "18.0", "mod")
        self.assertEqual(inits, ["mod/__init__.py"])

    def test_the_tests_package_is_a_root_of_its_own(self):
        # odoo.tests.loader imports 'odoo.addons.<m>.tests' with find_spec,
        # whatever the module's own __init__.py says -- so a broken import
        # there IS fatal even with an empty root __init__.py.
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "",
            "tests/__init__.py": "from . import gone\n",
        })
        self.repo.commit("tests without its file")
        self.assertIn("mod/tests/gone.py", self.gaps()["mod"])

    def test_a_reachable_import_chain_is_still_followed(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "__init__.py": "from . import models\n",
            "models/__init__.py": "from . import gone\n",
        })
        self.repo.commit("reachable chain to a missing file")
        self.assertIn("mod/models/gone.py", self.gaps()["mod"])

    def test_an_edition_difference_is_not_a_gap(self):
        # A README, a .po and an icon only one edition has are legitimate.
        self._module("mod", {
            "__manifest__.py": "{'name': 'M'}\n",
            "README.md": "mod\n",
            "i18n/sv.po": "msgid \"\"\n",
            "static/description/icon.png": "x\n",
        })
        self.repo.commit("mod")
        self.assertEqual(self.gaps().get("mod"), None)

    def test_a_p_file_manifest_is_read_as_a_data_list(self):
        # The conditionals live in comments, so the p-manifest parses too.
        self._module("mod", {
            "__manifest__.p.py": (
                "{'name': 'M',\n"
                " 'data': [\n"
                "    # #if VERSION >= \"20.0\"\n"
                "    'security/ir.access.csv',\n"
                "    # #else\n"
                "    'security/ir.model.access.csv',\n"
                "    # #endif\n"
                " ]}\n"),
            "security/ir.model.access.csv": "id,name\n",
        })
        self.repo.commit("mod")
        self.assertIn("mod/security/ir.access.csv", self.gaps()["mod"])

    def test_apply_copies_the_missing_file_from_the_source(self):
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
            "views/x.xml": "<odoo/>\n",
        })
        self.repo.commit("add mod")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._module("mod", {"__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n"})
        self.repo.commit("mod without its view")
        git(self.repo.path, "checkout", "-q", "18.0")
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "20.0").stdout
        self.assertIn("mod/views/x.xml", files)

    def test_apply_carries_the_allow_entry_with_the_file(self):
        # pfiles-check does not ask whether a file is a defect. It asks whether
        # it is a p-file, the output of a p-file, or named in .pfiles-allow.
        # A file copied in without its allow entry is UNEXPLAINED and the gate
        # still fails -- the module works, the build does not. odoo-account
        # 19.0 showed 55 such files after the first version of this repair.
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
            "views/x.xml": "<odoo/>\n",
        })
        self.repo.write(".pfiles-allow", "mod/views/x.xml\n")
        self.repo.commit("add mod with its allow entry")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
        })
        self.repo.write(".pfiles-allow", "")
        self.repo.commit("mod without its view or its allow entry")
        git(self.repo.path, "checkout", "-q", "18.0")
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        allow = git(self.repo.path, "show", "20.0:.pfiles-allow").stdout
        self.assertIn("mod/views/x.xml", allow)

    def test_apply_does_not_allow_list_what_the_source_never_allowed(self):
        # Inheriting an allow entry the source does not have would launder a
        # file past the gate: the source's UNEXPLAINED would become silent
        # here. Only a permission that exists at the source is carried over.
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
            "views/x.xml": "<odoo/>\n",
        })
        self.repo.commit("add mod, view not allow-listed")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._module("mod", {
            "__manifest__.py": "{'name': 'M', 'data': ['views/x.xml']}\n",
        })
        self.repo.commit("mod without its view")
        git(self.repo.path, "checkout", "-q", "18.0")
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        proc = git(self.repo.path, "show", "20.0:.pfiles-allow", check=False)
        self.assertNotIn("mod/views/x.xml", proc.stdout)


class TestCsvIsData(unittest.TestCase):
    """A CSV is DATA, not code -- it needs no p-file.

    The rule from the field: a CSV can be synced straight across the branches
    and nothing changes, because it IS the same file everywhere. Measured on
    odoo-account: 75 CSVs, 72 byte-identical on all three branches. Asking
    for a .p.csv there is asking for a copy that says the same thing three
    times.

    Two things must still be guarded:

      * a CSV that exists on ONE branch is spread from that branch (the
        side-by-side layout: both files sit next to each other and the
        manifest picks one with '# #if VERSION')
      * a CSV that DIFFERS is never overwritten -- two different files with
        the same name mean the CODE differs (one branch has models the other
        does not), and copying yesterday's access rules onto changed models
        crashes the install or grants the wrong rights
    """

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))
        self.mod = {
            "__manifest__.py": "{'name': 'M', 'data': ['security/ir.access.csv']}\n",
            "__init__.py": "",
        }
        self.sec = "id,name,model_id:id,group_id:id,perm_read,perm_write\n"

    def tearDown(self):
        self.repo.cleanup()

    def _write(self, files):
        for rel, content in files.items():
            self.repo.write(rel, content)

    def _publish(self):
        self.repo.commit("snapshot")
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)

    def test_a_plain_csv_is_not_a_pfile(self):
        self.assertFalse(sync_mod.csv_on(self.repo.path, "18.0"))
        self._write({"mod/security/ir.access.csv": self.sec})
        self._publish()
        self.assertIn("mod/security/ir.access.csv",
                      sync_mod.csv_on(self.repo.path, "18.0"))

    def test_a_p_csv_is_left_to_the_pfile_handling(self):
        # A .p.csv IS a p-file (preprocess reads it, '# #if VERSION' works).
        # It must not be picked up as a plain data CSV as well -- then the
        # sync would copy the source file over the expansion.
        self._write({"mod/security/ir.access.p.csv": self.sec})
        self._publish()
        self.assertNotIn("mod/security/ir.access.p.csv",
                         sync_mod.csv_on(self.repo.path, "18.0"))

    def test_the_output_of_a_p_csv_is_not_data_either(self):
        # account_fiscal_year_vrtl: the access file genuinely differs by
        # edition (seal on 18.0, period.exception on 19/20) because the CODE
        # differs. That difference belongs in a .p.csv. Its OUTPUT must then
        # be left to PAIRED/STALE -- counting it as a data CSV would report
        # the very edition difference the p-file was written to express.
        self._write({
            "mod/security/ir.access.p.csv": self.sec,
            "mod/security/ir.access.csv": self.sec,
        })
        self._publish()
        self.assertNotIn("mod/security/ir.access.csv",
                         sync_mod.csv_on(self.repo.path, "18.0"))

    def test_a_csv_only_one_branch_has_is_spread(self):
        # The side-by-side layout: 18.0 names ir.model.access.csv, 20.0 names
        # ir.access.csv. Both files must exist on both branches, the manifest
        # chooses. Measured: odoo-account 20.0 had ir.access.csv with no
        # counterpart on 18.0/19.0.
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.model.access.csv": self.sec})
        self.repo.commit("18.0 med den gamla filen")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.model.access.csv": self.sec,
                     "mod/security/ir.access.csv": self.sec})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "18.0").stdout
        self.assertIn("mod/security/ir.access.csv", files)

    def test_a_diverging_csv_is_never_overwritten(self):
        # account_fiscal_year_vrtl: 18.0 grants account.period.seal, 19/20
        # grant account.period.exception. Copying 18.0's rows onto 20.0
        # yields a dangling model_ external id at install (and takes the
        # rights away from the model that really exists).
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.access.csv":
                         "id,name,model_id:id,group_id:id,operation,domain\n"
                         "a,seal,model_account_period_seal,base.group_user,r,\n"})
        self.repo.commit("18.0: seal")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.access.csv":
                         "id,name,model_id:id,group_id:id,operation,domain\n"
                         "a,exception,model_account_period_exception,base.group_user,r,\n"})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        before = git(self.repo.path, "show", "20.0:mod/security/ir.access.csv").stdout
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        after = git(self.repo.path, "show", "20.0:mod/security/ir.access.csv").stdout
        self.assertEqual(before, after)

    def test_a_diverging_csv_is_reported_as_a_code_difference(self):
        # The gate must say so out loud -- it is a defect in the CODE, not a
        # file that was forgotten in the sync.
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.access.csv": self.sec})
        self.repo.commit("18.0")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.access.csv": self.sec + "extra,row,x,y\n"})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertEqual(
            [d["path"] for d in result["diverged_csv"]],
            ["mod/security/ir.access.csv"])

    def test_a_spread_csv_carries_the_allow_entry_of_its_source_branch(self):
        # The 20.0 file is allow-listed on 20.0. 18.0 never had the file, so
        # it has no entry to lend -- the permission must come from 20.0, the
        # branch the file actually came from.
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.model.access.csv": self.sec})
        self.repo.write(".pfiles-allow", "mod/security/ir.model.access.csv\n")
        self.repo.commit("18.0 med den gamla filen")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": self.mod["__manifest__.py"],
                     "mod/__init__.py": "",
                     "mod/security/ir.model.access.csv": self.sec,
                     "mod/security/ir.access.csv": self.sec})
        self.repo.write(".pfiles-allow",
                        "mod/security/ir.model.access.csv\n"
                        "mod/security/ir.access.csv\n")
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        allow = git(self.repo.path, "show", "18.0:.pfiles-allow").stdout
        self.assertIn("mod/security/ir.access.csv", allow)

    def test_the_identical_csv_is_a_no_op(self):
        # 72 of 75 CSVs in odoo-account are already byte-identical on all
        # three branches. The sync must leave them alone: no commit, no churn.
        files = {
            "mod/__manifest__.py": self.mod["__manifest__.py"],
            "mod/__init__.py": "",
            "mod/security/ir.access.csv": self.sec,
            "mod/security/ir.model.access.csv": self.sec,
        }
        self._write(files)
        self.repo.commit("18.0")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write(files)
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertEqual(result["diverged_csv"], [])
        self.assertEqual(result["missing_csv"], {})
        self.assertEqual(sync_mod.apply(self.repo.path,
                                        ["18.0", "20.0"], "18.0", False), {})


class TestMissingPython(unittest.TestCase):
    """A module without a root __init__.py imports to nothing.

    Odoo loads a module with __import__('odoo.addons.<module>'); a directory
    without __init__.py is a namespace package and imports to nothing. The
    models are never defined and every view naming their fields fails at
    install. 19.0 in odoo-account had 13 such modules -- 12 with zero .py
    left, each with an __init__.py saying 'from . import models' on 18.0 and
    20.0. The p-file sync never carried them: __init__.py is in
    pfiles-check's EXCLUDED_NAMES, so it is neither synced nor reported.

    The signal must stay narrow: an EMPTY __init__.py is fine (a pure view
    module), and an __init__.py pointing at XML is fine too.
    """

    def setUp(self):
        self.repo = Repo(branches=("18.0", "20.0"))

    def tearDown(self):
        self.repo.cleanup()

    def _write(self, files):
        for rel, content in files.items():
            self.repo.write(rel, content)

    def _publish(self):
        self.repo.commit("snapshot")
        for b in ("18.0", "20.0"):
            sha = git(self.repo.path, "rev-parse", b).stdout.strip()
            git(self.repo.path, "update-ref", "refs/remotes/origin/%s" % b, sha)

    def _shell(self):
        """18.0 med hela paketet, 20.0 med bara manifestet."""
        self._write({
            "mod/__manifest__.py": "{'name': 'M', 'installable': True}\n",
            "mod/__init__.py": "from . import models\n",
            "mod/models/__init__.py": "from . import account_move\n",
            "mod/models/account_move.py":
                "from odoo import models, fields\n\n\n"
                "class M(models.Model):\n    _inherit = 'account.move'\n"
                "    x = fields.Char()\n",
        })
        self.repo.commit("18.0 med hela paketet")
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": "{'name': 'M', 'installable': True}\n"})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")

    def test_a_module_without_its_init_is_a_shell(self):
        self._shell()
        gone = sync_mod.missing_python(self.repo.path, "20.0", {"mod"},
                                       ["18.0", "20.0"])
        self.assertEqual(gone, {"mod": "18.0"})
        self.assertEqual(
            sync_mod.missing_python(self.repo.path, "18.0", {"mod"},
                                    ["18.0", "20.0"]), {})

    def test_an_empty_init_is_not_a_shell(self):
        # account_move_report: 18.0 and 20.0 both have an __init__.py, and its
        # report is a QWeb template in an .xml. There is no Python to lose.
        self._write({
            "mod/__manifest__.py": "{'name': 'M', 'data': ['report/x.xml']}\n",
            "mod/__init__.py": "\n",
            "mod/report/x.xml": "<odoo/>\n",
        })
        self._publish()
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": "{'name': 'M', 'data': ['report/x.xml']}\n",
                     "mod/report/x.xml": "<odoo/>\n"})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        self.assertEqual(
            sync_mod.missing_python(self.repo.path, "20.0", {"mod"},
                                    ["18.0", "20.0"]), {})

    def test_an_init_pointing_at_xml_only_is_not_a_shell(self):
        # account_move_report's 20.0 __init__.py says 'from . import report'
        # and there is no report/*.py anywhere -- the report is a QWeb
        # template. Copying that __init__.py onto 19.0 would add an import
        # of a Python package that does not exist.
        self._write({
            "mod/__manifest__.py": "{'name': 'M'}\n",
            "mod/__init__.py": "from . import report\n",
            "mod/report/x.xml": "<odoo/>\n",
        })
        self._publish()
        git(self.repo.path, "checkout", "-q", "20.0")
        self._write({"mod/__manifest__.py": "{'name': 'M'}\n"})
        self._publish()
        git(self.repo.path, "checkout", "-q", "18.0")
        self.assertEqual(
            sync_mod.missing_python(self.repo.path, "20.0", {"mod"},
                                    ["18.0", "20.0"]), {})

    def test_the_check_reports_it_as_its_own_kind(self):
        self._shell()
        result = sync_mod.check(self.repo.path, ["18.0", "20.0"])
        self.assertEqual(result["missing_python"], {"20.0": {"mod": "18.0"}})

    def test_apply_restores_the_whole_python_package(self):
        self._shell()
        sync_mod.apply(self.repo.path, ["18.0", "20.0"], "18.0", False)
        files = git(self.repo.path, "ls-tree", "-r", "--name-only", "20.0").stdout
        for path in ("mod/__init__.py", "mod/models/__init__.py",
                     "mod/models/account_move.py"):
            self.assertIn(path, files)

    def test_apply_does_not_copy_a_pfile_as_code(self):
        # A .p.py is a p-file; the p-file loop owns it. Copying it here as
        # well would put the unexpanded source on the branch as if it were
        # the generated file.
        self._shell()
        self.repo.write("mod/models/account_move.p.py", "# a p-file\n")
        self.repo.commit("a p-file next to the code")
        sha = git(self.repo.path, "rev-parse", "18.0").stdout.strip()
        git(self.repo.path, "update-ref", "refs/remotes/origin/18.0", sha)
        self.assertNotIn("mod/models/account_move.p.py",
                         sync_mod.python_files(self.repo.path, "18.0", "mod"))


class TestDerivedDeps(unittest.TestCase):
    """deps: is computed from the modules' own 'depends', not hand-written.

    A hand-written list drifts the moment a module is added: odoo-account had
    a commented-out deps line with wrong names, so 40+ modules reported ENV
    ('dependency X is not on the addons path') and were never proved.
    """

    def setUp(self):
        self.repo = Repo(branches=("18.0",))

    def tearDown(self):
        self.repo.cleanup()

    def _mod(self, name, depends):
        self.repo.write("%s/__manifest__.py" % name,
                        "{'name': %r, 'depends': %r}\n" % (name, depends))

    def test_a_dependency_in_another_repo_is_found(self):
        self._mod("mine", ["base", "account_asset_management"])
        repos, unknown = editions_mod.derive_deps(self.repo.path)
        self.assertIn("OCA/account-financial-tools", repos)
        self.assertEqual(unknown, [])

    def test_a_module_in_this_repo_is_not_a_dependency(self):
        self._mod("mine", ["base", "sibling"])
        self._mod("sibling", ["base"])
        repos, unknown = editions_mod.derive_deps(self.repo.path)
        self.assertEqual(repos, [])

    def test_a_core_module_is_not_a_dependency(self):
        self._mod("mine", ["base", "mail", "sale"])
        repos, unknown = editions_mod.derive_deps(self.repo.path)
        self.assertEqual(repos, [])

    def test_an_unknown_module_is_reported_not_guessed(self):
        # 'unknown' needs a known Odoo core: without one every core module
        # (base, mail, ...) would be reported too, burying the real ones.
        self._mod("mine", ["base", "some_module_nobody_knows"])
        repos, unknown = editions_mod.derive_deps(self.repo.path, ocb_dirs={"base"})
        self.assertEqual(repos, [])
        self.assertIn("some_module_nobody_knows", unknown)

    def test_without_an_ocb_tree_nothing_is_reported_unknown(self):
        self._mod("mine", ["base", "mail"])
        repos, unknown = editions_mod.derive_deps(self.repo.path)
        self.assertEqual(repos, [])
        self.assertEqual(unknown, [])

    def test_a_p_file_manifest_is_read_too(self):
        self.repo.write("mine/__manifest__.p.py",
                        "{'name': 'mine', 'depends': ['base', 'mis_builder']}\n")
        repos, _ = editions_mod.derive_deps(self.repo.path)
        self.assertIn("OCA/mis-builder", repos)

    def test_vertelab_prefix_is_normalised(self):
        self.assertEqual(editions_mod.normalise_repo("vertelab/odoo-ai"), "odoo-ai")
        self.assertEqual(editions_mod.normalise_repo("OCA/account-reconcile"),
                         "OCA/account-reconcile")


class TestExpand(unittest.TestCase):
    """Expansion output naming and the module copy."""

    def test_output_name(self):
        self.assertEqual(expand_mod.output_name("a/b.p.py"), "a/b.py")
        self.assertEqual(expand_mod.output_name("a/b.p.xml"), "a/b.xml")

    def test_output_name_leaves_plain_file_alone(self):
        self.assertEqual(expand_mod.output_name("a/b.py"), "a/b.py")


class TestStaleStillFails(unittest.TestCase):
    """STALE must keep FAILING the gate -- it is not a warning.

    The generated file is not the source: the p-file is. A committed output
    that differs from the expansion of its own p-file means the two have
    drifted, and whichever of them is newer, shipping the database with
    un-expanded code is wrong. The gate has to say so.

    This is the counterpart to the rule that the gate must never REWRITE a
    p-file from its output: p-files are the source of truth, so the repair is
    a decision -- does the output carry new code worth lifting into the
    p-file, or was it simply edited by mistake and gets overwritten? The gate
    cannot make that call. It must always report the drift.
    """

    def _run(self, repo):
        return subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "pfiles-check.py"),
             "--version", "18.0", "."],
            cwd=repo.path, capture_output=True, text=True)

    def test_a_matching_expansion_is_clean(self):
        repo = Repo(branches=("18.0",))
        try:
            repo.write(".pfiles-allow", "")
            repo.write("mod/__manifest__.py", "{}\n")
            repo.write("mod/a.p.py", "X = 1\n")
            repo.write("mod/a.py", "X = 1\n")
            repo.commit("add mod")
            proc = self._run(repo)
            self.assertNotIn("STALE", proc.stdout,
                             "a matching expansion must not be STALE")
        finally:
            repo.cleanup()

    def test_output_that_differs_from_its_expansion_exits_nonzero(self):
        repo = Repo(branches=("18.0",))
        try:
            repo.write(".pfiles-allow", "")
            repo.write("mod/__manifest__.py", "{}\n")
            repo.write("mod/a.p.py", "X = 1\n")
            repo.write("mod/a.py", "X = 1\n")
            repo.commit("add mod")
            # edit the OUTPUT only -- exactly the drift the gate must catch
            repo.write("mod/a.py", "X = 999\n")
            repo.commit("edit the generated file only")
            proc = self._run(repo)
            self.assertIn("STALE", proc.stdout)
            self.assertNotEqual(proc.returncode, 0,
                                "STALE must fail the gate, not warn")
        finally:
            repo.cleanup()


class TestSyncNeverWritesPfiles(unittest.TestCase):
    """pfiles-sync must never write the GENERATED content into a p-file.

    p-files are the source of truth. If the sync (or any automation) copied the
    output back into the source, the editions would silently converge on
    whatever one branch happened to have -- and the whole point of p-files,
    one source that expands per edition, would be gone.
    """

    def test_apply_never_writes_a_pfile_back_from_its_output(self):
        # The sync copies p-files between branches and expands them. It must
        # never take a GENERATED file and write it into a .p file: that would
        # let one branch's output overwrite the shared source, and the point of
        # a p-file (one source, expanded per edition) would be gone.
        src = os.path.join(SCRIPTS, "pfiles-sync.py")
        with open(src, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("pfiles_on", body, "the sync must walk the p-files")
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            lowered = stripped.lower()
            writes_pfile = (
                (".p." in stripped or ".p\"" in stripped)
                and any(k in lowered for k in ("shutil.copy", "os.replace", "os.rename"))
            )
            self.assertFalse(writes_pfile,
                             "the sync appears to write a p-file: %s" % stripped[:120])


class TestExpandWrite(unittest.TestCase):
    """--write repairs the output; it never touches a p-file."""

    def _repo(self):
        repo = Repo(branches=("18.0",))
        repo.write(".pfiles-allow", "")
        repo.write("mod/__manifest__.py", "{}\n")
        repo.write("mod/a.p.py", "X = 1\n")
        repo.write("mod/a.py", "X = 1\n")
        repo.commit("add mod")
        return repo

    def _expand(self, repo, *args):
        return subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "pfiles-expand.py"),
             "--repo", repo.path, "--version", "18.0"] + list(args),
            capture_output=True, text=True)

    def test_write_overwrites_stale_output_from_its_pfile(self):
        repo = self._repo()
        try:
            repo.write("mod/a.py", "X = 999\n")
            repo.commit("edit the generated file only")
            proc = self._expand(repo, "--write")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WROTE", proc.stdout)
            with open(os.path.join(repo.path, "mod/a.py"), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "X = 1\n")
        finally:
            repo.cleanup()

    def test_write_never_touches_the_pfile(self):
        repo = self._repo()
        try:
            pf = os.path.join(repo.path, "mod/a.p.py")
            with open(pf, encoding="utf-8") as fh:
                before = fh.read()
            repo.write("mod/a.py", "X = 999\n")
            repo.commit("edit the generated file only")
            self._expand(repo, "--write")
            with open(pf, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before,
                                 "the p-file is the source: --write must not touch it")
        finally:
            repo.cleanup()

    def test_write_leaves_a_matching_output_alone(self):
        repo = self._repo()
        try:
            proc = self._expand(repo, "--write")
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn("WROTE", proc.stdout)
        finally:
            repo.cleanup()


class TestInstallClassification(unittest.TestCase):
    """The install script must tell ENV from MODULE from OK."""

    def test_script_is_syntactically_valid(self):
        proc = subprocess.run(["bash", "-n", os.path.join(SCRIPTS, "pfiles-install.sh")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_usage_requires_arguments(self):
        proc = subprocess.run(["bash", os.path.join(SCRIPTS, "pfiles-install.sh")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_rejects_malformed_edition(self):
        proc = subprocess.run(
            ["bash", os.path.join(SCRIPTS, "pfiles-install.sh"), "twenty", "/tmp"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("20.0", proc.stderr)

    def test_missing_preprocess_is_environment_error(self):
        # With PFILES_DB_FRESH=1 and no psql, the script must report ENV (4),
        # never OK -- a false green here approves a module nobody tested.
        # A psql-less environment must give ENV (4), never OK -- a false green
        # here approves a module nobody tested. PFILES_OCB_SRC points at a
        # directory without odoo-bin so the script fails fast instead of
        # cloning OCB.
        tmp = tempfile.mkdtemp(prefix="pfiles-noocb-")
        try:
            env = dict(os.environ, PFILES_DB_FRESH="1",
                       PATH="/usr/bin:/bin", PFILES_OCB_SRC=tmp)
            proc = subprocess.run(
                ["bash", os.path.join(SCRIPTS, "pfiles-install.sh"), "18.0", tmp],
                capture_output=True, text=True, env=env, timeout=120)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn(proc.returncode, (4, 5),
                      "must not report OK without a testable environment: %s"
                      % proc.stderr[-300:])


class TestExpansionHasNoPfiles(unittest.TestCase):
    """The expansion directory must hold output only, never p-files.

    A p-file is not valid Python before preprocess runs: a '# #if VERSION'
    chain leaves an 'if' with an empty body. The syntax check compiles the
    expansion, so a copied-in p-file makes it report an IndentationError for
    code that is correct by construction -- 15 files in odoo-account.
    """

    MODULE = {
        "mod/__manifest__.py": "{'name': 'M', 'version': '1.0.0'}\n",
        "mod/__manifest__.p.py": "{'name': 'M', 'version': '1.0.0'}\n",
        "mod/__init__.py": "",
        "mod/models/__init__.py": "",
        "mod/models/x.p.py": (
            "def f(op):\n"
            "    # #if VERSION >= \"20.0\"\n"
            "    if op in A:\n"
            "    # #else\n"
            "    if op in B:\n"
            "    # #endif\n"
            "        return 1\n"
            "    return 0\n"
        ),
        "mod/models/x.py": (
            "def f(op):\n"
            "    if op in B:\n"
            "        return 1\n"
            "    return 0\n"
        ),
    }

    def setUp(self):
        self.repo = Repo(files=self.MODULE)
        self.repo.commit("mod")
        self.out = tempfile.mkdtemp(prefix="pfiles-expand-")

    def tearDown(self):
        self.repo.cleanup()
        shutil.rmtree(self.out, ignore_errors=True)

    def expand(self):
        return subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "pfiles-expand.py"),
             "--repo", self.repo.path, "--version", "18.0", "--out", self.out,
             "--quiet"],
            capture_output=True, text=True)

    def test_no_pfile_in_output(self):
        self.expand()
        found = []
        for root, _dirs, files in os.walk(self.out):
            for name in files:
                if ".p." in name:
                    found.append(os.path.join(root, name))
        self.assertEqual(found, [],
                         "p-files copied into the expansion: %s" % found)

    def test_generated_file_is_present(self):
        self.expand()
        self.assertTrue(os.path.isfile(os.path.join(self.out, "mod/models/x.py")),
                        "the generated .py must still be written")

    def test_output_compiles(self):
        self.expand()
        proc = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", self.out],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0,
                         "expansion does not compile:\n%s" % proc.stdout)


class TestInstallScriptClassifiesTheRightThing(unittest.TestCase):
    """The install gate must blame the environment for environment faults.

    The bug that motivated these tests: a module was reported MODULE (a code
    defect) when the actual cause was a missing Python package inside a
    *dependency*. The developer was sent to look in their own module, and CI
    mailed about a module that was never broken.
    """

    SCRIPT = os.path.join(SCRIPTS, "pfiles-install.sh")

    def read(self):
        with open(self.SCRIPT, encoding="utf-8") as fh:
            return fh.read()

    def test_python_interpreter_is_configurable(self):
        # A local run against a pfile venv must be able to name its own
        # interpreter; the default stays python3 for CI.
        self.assertIn('PYTHON="${PFILES_PYTHON:-python3}"', self.read())

    def test_every_odoo_invocation_uses_that_interpreter(self):
        body = self.read()
        # No bare `python3 "$OCB_SRC/odoo-bin"` may survive: that is the call
        # that reported "wrong edition would run" for a healthy tree, because
        # PATH gave a python without babel/decorator.
        self.assertNotIn('python3 "$OCB_SRC/odoo-bin"', body)
        self.assertIn('"$PYTHON" "$OCB_SRC/odoo-bin"', body)

    def test_external_dependency_is_an_environment_error(self):
        # Odoo's message names the module, which makes it look like a module
        # defect even though the fix is `pip install`.
        body = self.read()
        self.assertIn("because an external dependency is not met", body)
        self.assertIn("saknar en extern dependency", body)

    def test_broken_dependency_is_an_environment_error(self):
        # A dependency that EXISTS but is itself 'uninstallable' used to pass
        # the "all dependencies present" check, so the module under test was
        # blamed for a defect in a sibling.
        body = self.read()
        self.assertIn("PFILES_BROKEN=", body)
        self.assertIn("BERGENDE ar oinstallerbart", body)

    def test_missing_python_package_is_an_environment_error(self):
        body = self.read()
        self.assertIn("ett Python-paket saknas", body)
        # The culprit must be named from the addons roots, not guessed.
        self.assertIn("for root in $ADDON_ROOTS", body)

    def test_colon_separated_addons_roots_are_split(self):
        # PFILES_EXTRA_ADDONS is COLON-separated. 'for root in $VAR' splits on
        # whitespace only, so the list arrived as one token and never matched a
        # traceback path -- the culprit was found but never named.
        body = self.read()
        self.assertIn("ADDON_ROOTS=", body)
        self.assertIn("${PFILES_EXTRA_ADDONS//:/ }", body)

    def test_naming_the_culprit_survives_a_non_matching_grep(self):
        # set -o pipefail + a grep that matches nothing exits the script before
        # it classifies anything, which showed up as rc=1 and no verdict.
        body = self.read()
        for probe in ("while parsing /", "File \"", "ModuleNotFoundError"):
            line = next(l for l in body.splitlines() if probe in l and "grep -oE" in l)
            self.assertIn("|| true", line,
                          "unguarded grep under pipefail: %s" % line.strip())

    def test_error_inside_a_dependency_names_the_dependency(self):
        # Odoo installs the whole chain, so a broken view in a dependency fails
        # every module above it -- each of which used to get its own failure
        # annotation and its own mail. crm_campaign_product failed for a <gantt>
        # view that lives in crm_campaign_addons.
        body = self.read()
        self.assertIn("felet ligger i BEROENDET", body)
        # A real path, not the prose in "Error while parsing or validating view".
        self.assertIn("while parsing /[^: ]+", body)

    def test_edition_shaped_manifest_version_names_its_owner(self):
        # A manifest version like '1.0.0.0' fails Odoo's version regex and can
        # take down the whole registry load; the traceback points at whatever
        # module happened to be under test.
        body = self.read()
        self.assertIn("Invalid version '[0-9]+", body)
        self.assertIn("serien far inte sta i manifestet", body)


class TestXmlGate(unittest.TestCase):
    """Gate 4's XML half must actually read the files it was given.

    It used to be a heredoc in the workflow ('python - <<PY') fed by a pipe.
    The heredoc shares stdin, so the script body overrode the pipe: the check
    received an empty list and approved everything. shellcheck flagged it
    (SC2259) and the lint step failed on every run, which meant the tests
    after it never ran either.
    """

    SCRIPT = os.path.join(SCRIPTS, "pfiles-xmlcheck.py")

    def run_check(self, *files):
        return subprocess.run([sys.executable, self.SCRIPT] + list(files),
                              capture_output=True, text=True)

    def test_a_valid_file_passes(self):
        tmp = tempfile.mkdtemp(prefix="pfiles-xml-")
        try:
            good = os.path.join(tmp, "a.xml")
            with open(good, "w", encoding="utf-8") as fh:
                fh.write("<odoo><data/></odoo>")
            self.assertEqual(self.run_check(good).returncode, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_broken_file_fails_and_is_named(self):
        tmp = tempfile.mkdtemp(prefix="pfiles-xml-")
        try:
            bad = os.path.join(tmp, "b.xml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("<odoo><data>")   # unclosed
            proc = self.run_check(bad)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("b.xml", proc.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_files_is_an_error_not_a_pass(self):
        # The whole defect was a check that inspected nothing and went green.
        self.assertEqual(self.run_check().returncode, 2)

    def test_workflow_feeds_files_as_arguments(self):
        wf = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")
        with open(wf, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("pfiles-xmlcheck.py", body)
        # And nothing feeds python a script over the same stdin it reads from.
        self.assertNotIn("| python - <<", body)


class TestManifestStepReadsTheVersionLine(unittest.TestCase):
    """Gate 3b must look at the version line, not the whole manifest.

    A p-file manifest legitimately uses '# #if VERSION' in 'data:' to pick
    security/ir.access.csv on 20.0 and ir.model.access.csv before it. The old
    step grepped the whole file for any '#if VERSION' and reported a version
    error -- seven modules in odoo-crm were failed this way while their
    versions were correct.
    """

    WORKFLOW = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")

    def body(self):
        with open(self.WORKFLOW, encoding="utf-8") as fh:
            return fh.read()

    def test_it_locates_the_version_line(self):
        self.assertIn('version[\'\\"]', self.body())
        self.assertIn("vline", self.body())

    def test_it_does_not_grep_the_whole_file(self):
        # The signature of the defect: 'git ls-files ... do' followed by a
        # whole-file grep for #if VERSION.
        body = self.body()
        start = body.index("3b. Manifest must not name an Odoo edition")
        end = body.index("exit $status", start)
        step = body[start:end]
        self.assertIn("vline", step, "the version line must be located explicitly")
        self.assertNotIn('if grep -qE "^[[:space:]]*#+[[:space:]]*#[[:space:]]*(if|elif).*VERSION" "$m"',
                         step,
                         "whole-file grep is back -- it fails legitimate data branches")


class TestGate3bOnlyChecksGeneratedManifests(unittest.TestCase):
    """A hand-written manifest has no p-source and must keep the edition prefix.

    Gate 3b's second loop failed nine hand-written modules whose versions were
    right for the kind of module they are ('18.0.1.0.0'). pfiles-check.py --
    the verdict -- skips them explicitly: "a hand-written manifest is not our
    business".
    """

    WORKFLOW = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")

    def step(self):
        with open(self.WORKFLOW, encoding="utf-8") as fh:
            body = fh.read()
        start = body.index("3b. Manifest must not name an Odoo edition")
        return body[start:body.index("exit $status", start)]

    def test_generated_manifests_only(self):
        step = self.step()
        self.assertIn('[ -f "${m%.py}.p.py" ] || continue', step,
                      "the second loop must skip hand-written manifests")

    def test_it_still_catches_a_generated_manifest_naming_an_edition(self):
        step = self.step()
        self.assertIn("version names an Odoo edition", step)


class TestScriptsComeFromThePinnedRef(unittest.TestCase):
    """A caller pins the WORKFLOW; the scripts it fetches must be the same commit.

    This was the bug that made every fix in scripts/ inert. A caller writes
    `uses: vertelab/pfiles-ci/.github/workflows/pfiles.yml@v6`, so the v6
    workflow runs -- and then each job fetched the gate scripts with
    `ref: ${{ inputs.ref || 'v1' }}`. No caller passes inputs.ref, so the v1
    scripts ran under the v6 workflow: the install classification, the
    diagnostic probes, the XML check -- all of it was the old code.
    """

    WORKFLOW = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")

    def body(self):
        with open(self.WORKFLOW, encoding="utf-8") as fh:
            return fh.read()

    def test_no_literal_tag_pin_for_the_scripts(self):
        self.assertNotIn("inputs.ref || 'v1'", self.body(),
                         "scripts fetched from a hard-coded tag, not the pinned commit")
        self.assertNotIn("inputs.ref || 'v5'", self.body())

    def test_scripts_follow_the_workflow_sha(self):
        self.assertIn("job.workflow_sha", self.body())
        # One fetch step per job: editions, sync and pfiles. (There were four
        # while the install job existed; it was removed 2026-12-30. The repair
        # is a SEPARATE workflow -- see pfiles-repair.yml -- so it is not
        # counted here.)
        self.assertEqual(self.body().count("inputs.ref || job.workflow_sha"), 3,
                         "all script-fetch steps must use the same ref")

    def test_lint_ignores_only_the_known_actionlint_gap(self):
        with open(os.path.join(os.path.dirname(HERE), ".github/workflows/test.yml"),
                  encoding="utf-8") as fh:
            lint = fh.read()
        self.assertIn("property \"workflow_sha\" is not defined", lint)


class TestRepairIsSeparateWorkflow(unittest.TestCase):
    """The repair is its OWN workflow, triggered by the failing gate run.

    Why separate: the red run must stay on the commit that had the p-file out
    of step with its output -- that run IS the evidence, and it names the
    commit. A `needs:` job in the same run turns the whole thing into one
    story where the repair hides the failure. A workflow_run run has its own
    log and its own verdict, and it is woken by the failure.
    """

    WF = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")
    REPAIR = os.path.join(os.path.dirname(HERE),
                          ".github/workflows/pfiles-repair.yml")

    def setUp(self):
        with open(self.WF, encoding="utf-8") as fh:
            self.text = fh.read()
        with open(self.REPAIR, encoding="utf-8") as fh:
            self.repair = fh.read()
        self.code = "\n".join(l for l in self.text.splitlines()
                              if not l.lstrip().startswith("#"))
        self.rcode = "\n".join(l for l in self.repair.splitlines()
                               if not l.lstrip().startswith("#"))

    def test_the_gate_stays_check_only(self):
        # No push, no write permission, no repair inside the reused gate.
        self.assertNotIn("contents: write", self.text)
        self.assertNotIn("git push", self.code)
        self.assertNotIn("--write", self.code)

    def test_the_repair_is_triggered_by_the_failing_run(self):
        self.assertRegex(self.rcode, r"(?m)^on:\s*$|^on: ")
        self.assertIn("workflow_run:", self.rcode)
        self.assertIn("types: [completed]", self.rcode)
        self.assertIn("workflows: [\"pfiles\"]", self.rcode)

    def test_the_repair_only_runs_on_failure(self):
        self.assertIn("github.event.workflow_run.conclusion == 'failure'",
                      self.rcode)

    def test_the_repair_checks_out_the_triggering_commit(self):
        # workflow_run sets GITHUB_SHA to the DEFAULT BRANCH head, so the
        # triggering commit has to be named explicitly or we repair the wrong
        # tree.
        self.assertIn("github.event.workflow_run.head_sha", self.rcode)

    def test_the_repair_only_repairs_the_expansion_job(self):
        # A branch sync failure means the EDITIONS disagree about a p-file --
        # one branch cannot fix that, and choosing a source branch is a human
        # decision. Called-workflow jobs are named "<caller> / <inner>".
        self.assertIn("(^|/ )pfiles$", self.rcode)
        self.assertIn("--jq", self.rcode)

    def test_the_repair_never_writes_a_pfile_or_picks_a_source(self):
        # --apply would copy p-files between branches; --from would pick a
        # source branch. Neither belongs here. `--check --json` is fine: it only
        # READS the findings, to put them in the mail.
        self.assertNotIn("--apply", self.rcode)
        self.assertNotIn("--from", self.rcode)
        self.assertIn("--write", self.rcode)

    def test_the_repair_verifies_after_pushing(self):
        self.assertIn("pfiles-check.py", self.rcode)
        self.assertIn("pfiles-expand.py", self.rcode)

    def test_only_the_repair_may_push(self):
        self.assertEqual((self.text + self.repair).count("contents: write"), 1,
                         "exactly one workflow may push")
        self.assertIn("contents: write", self.repair)


class TestNotify(unittest.TestCase):
    """The mail says WHICH file, WHICH branch, WHICH module and WHO pushed.

    GitHub's own "workflow failed" mail says only that something is red. It
    cannot be changed -- it is GitHub's -- so the gate sends its own.
    """

    def _repo(self):
        repo = Repo(branches=("18.0",))
        repo.write(".pfiles-ci", "pfiles-ci: 1\neditions: 18.0\n")
        repo.write("mod/__manifest__.py", "{}\n")
        repo.write("mod/a.p.py", "X = 1\n")
        repo.write("mod/a.py", "X = 1\n")
        repo.commit("add mod")
        return repo

    def test_a_missing_smtp_host_is_a_silent_no_op(self):
        # A broken mail path must never fail the gate: the red run is already
        # the evidence, the mail is a convenience.
        repo = self._repo()
        try:
            sha = repo.git("rev-parse", "HEAD") if hasattr(repo, "git") else None
            env = dict(os.environ)
            env.pop("SMTP_HOST", None)
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS, "pfiles-notify.py"),
                 "--repo", repo.path, "--branch", "18.0", "--sha", "HEAD",
                 "--kind", "expansion", "--stale", "/dev/null"],
                capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            repo.cleanup()

    def test_the_sync_mail_names_file_branch_module_and_pusher(self):
        findings = {
            "missing": {"19.0": ["knowledge_ai/__manifest__.p.py",
                                 "knowledge_ai/models/joplin_note.p.py"]},
            "missing_modules": {"19.0": ["knowledge_ai"]},
            "diverged": [], "diverged_csv": [],
        }
        subject, body = notify_mod.render_sync(
            findings, "19.0", "abc123", "Marcus", "m@vertel.se", "add mod")
        self.assertIn("19.0", subject)
        self.assertIn("19.0", body)
        self.assertIn("knowledge_ai", body)
        self.assertIn("__manifest__.p.py", body)
        self.assertIn("Marcus <m@vertel.se>", body)
        self.assertIn("--from", body, "the mail must say a human picks the source")

    def test_the_expansion_mail_says_the_repair_already_ran(self):
        subject, body = notify_mod.render_expansion(
            ["mod/views/x.xml"], "18.0", "abc123", "Marcus", "m@vertel.se",
            "edit output", fixed=True)
        self.assertIn("mod/views/x.xml", body)
        self.assertIn("The repair has run", body)

    def test_diverged_entries_are_objects_not_strings(self):
        # pfiles-sync --json reports {path, branches}; treating them as strings
        # crashed the renderer with TypeError comparing dicts.
        findings = {"missing": {}, "missing_modules": {},
                    "diverged": [{"path": "mod/a.p.py",
                                  "branches": ["18.0", "19.0"]}],
                    "diverged_csv": [{"path": "mod/security/ir.access.csv",
                                      "branches": ["18.0", "19.0"]}]}
        subject, body = notify_mod.render_sync(
            findings, "18.0", "abc123", "M", "m@vertel.se", "x")
        self.assertIn("mod/a.p.py", body)
        self.assertIn("ir.access.csv", body)

    def test_the_notifier_never_sends_without_an_address(self):
        # No author address means nothing to send to -- and that is not an error.
        repo = self._repo()
        try:
            env = dict(os.environ)
            env["SMTP_HOST"] = "mail.invalid"
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS, "pfiles-notify.py"),
                 "--repo", repo.path, "--branch", "18.0",
                 "--sha", "0" * 40, "--kind", "expansion",
                 "--stale", "/dev/null"],
                capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            repo.cleanup()


class TestInstallableFalseIsNotADefect(unittest.TestCase):
    """A module that declares installable=False is a decision, not a defect.

    Odoo records it as state='uninstallable' -- the same state a broken
    module gets -- so the state alone cannot tell them apart. Five modules in
    odoo-account (empty on this edition, or not ported yet) were failed on all
    three editions.
    """

    SCRIPT = os.path.join(SCRIPTS, "pfiles-install.sh")

    def body(self):
        with open(self.SCRIPT, encoding="utf-8") as fh:
            return fh.read()

    def test_it_reads_the_manifest(self):
        self.assertIn("PFILES_INSTALLABLE=", self.body())
        self.assertIn("installable", self.body())

    def test_it_skips_rather_than_fails(self):
        body = self.body()
        self.assertIn("SKIPPED:", body)
        self.assertIn("exit 0", body)

    def test_the_check_comes_before_the_dependency_probe(self):
        # The manifest is the cheaper and more direct answer; asking about
        # dependencies first would still blame the module.
        body = self.body()
        self.assertLess(body.index("PFILES_INSTALLABLE="),
                        body.index("PFILES_BROKEN="))


class TestNoInstallJob(unittest.TestCase):
    """The workflow must NOT install the modules.

    The gate used to carry a fifth job, `install`: a per-edition matrix that
    cloned OCB, started PostgreSQL and installed every module in a clean
    database. It was never part of the p-file check and turned the gate into a
    full Odoo installation -- ~1h50m per edition, needing Enterprise
    dependencies on the runner and reporting environment gaps that say nothing
    about the p-files. A red gate could mean "your p-files drifted" or "the
    runner lacks langchain_core".

    Removed 2026-12-30, agreed with the gate's author. This test keeps it out:
    the script stays runnable on demand, but the workflow does not call it.
    """

    WORKFLOW = os.path.join(os.path.dirname(HERE), ".github/workflows/pfiles.yml")

    def setUp(self):
        with open(self.WORKFLOW, encoding="utf-8") as fh:
            self.text = fh.read()
        # Job keys are the 2-space-indented "name:" lines under jobs:.
        # Parsed by hand so the suite keeps running without PyYAML.
        block = self.text[self.text.index("\njobs:"):]
        self.jobs = re.findall(r"^  ([a-z][a-z0-9_-]*):$", block, re.M)

    def test_no_install_job(self):
        self.assertNotIn("install", self.jobs,
                         "the install gate was removed 2026-12-30")
        self.assertEqual(self.jobs, ["editions", "sync", "pfiles"])

    def test_workflow_never_runs_the_install_script(self):
        # Comments may name the script (the header explains why it is gone);
        # what must not exist is a step that runs it.
        code = [l for l in self.text.splitlines() if not l.lstrip().startswith("#")]
        body = "\n".join(code)
        self.assertNotIn("pfiles-install.sh 2", body)
        self.assertNotIn("PFILES_DB_FRESH", body)
        self.assertNotIn("PFILES_OCB_CACHE", body)

    def test_editions_job_exports_no_matrix(self):
        # The matrix existed only for the install legs; its output went with them.
        block = self.text[:self.text.index("\n  sync:")]
        self.assertNotIn("matrix:", block)
        self.assertNotIn("deps=", block)

    def test_the_script_itself_remains(self):
        # Removing the job does not throw away the tool: the same script is how
        # you prove one module by hand.
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(HERE), "scripts",
                                                   "pfiles-install.sh")))


class TestNoSwedishInScripts(unittest.TestCase):
    """Source code and commits are English; UI strings are translated."""

    def test_scripts_are_english(self):
        offenders = []
        for name in os.listdir(SCRIPTS):
            path = os.path.join(SCRIPTS, name)
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    if any(c in line for c in "åäöÅÄÖ"):
                        offenders.append("%s:%d" % (name, lineno))
        self.assertEqual(offenders, [],
                         "Swedish characters in source: %s" % ", ".join(offenders))


if __name__ == "__main__":
    unittest.main(verbosity=2)
