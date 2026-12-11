import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")


def load(name):
    import importlib.util
    path = os.path.join(SCRIPTS, name)
    spec = importlib.util.spec_from_file_location(name.replace(".", "-"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate_version = load("pfiles-gate-version.py")


class TestRewrite(unittest.TestCase):
    """The caller's workflow must name the tag in both places, or the file
    contradicts itself: the uses: line runs one version and the comment
    claims another."""

    BODY = (
        "name: pfiles\n"
        "# Skripten hamtas fran vertelab/pfiles-ci@v1, inte kopierade hit.\n"
        "jobs:\n"
        "  pfiles:\n"
        "    uses: vertelab/pfiles-ci/.github/workflows/pfiles.yml@v1\n"
    )

    def test_uses_and_comment_both_move(self):
        out = gate_version.rewrite(self.BODY, "v4")
        self.assertIn("pfiles-ci@v4, inte kopierade", out)
        self.assertIn("pfiles.yml@v4", out)
        self.assertNotIn("@v1", out)

    def test_main_is_rewritten_too(self):
        body = self.BODY.replace("@v1", "@main")
        out = gate_version.rewrite(body, "v4")
        self.assertNotIn("@main", out)
        self.assertIn("pfiles.yml@v4", out)

    def test_already_current_is_unchanged(self):
        body = self.BODY.replace("@v1", "@v4")
        self.assertEqual(gate_version.rewrite(body, "v4"), body)

    def test_other_actions_untouched(self):
        body = self.BODY + "    - uses: actions/checkout@v4\n"
        out = gate_version.rewrite(body, "v5")
        self.assertIn("actions/checkout@v4", out)
        self.assertIn("pfiles.yml@v5", out)


class TestLatestTag(unittest.TestCase):
    """v10 must beat v9 -- a lexical sort would pick v9."""

    def test_numeric_order(self):
        repo = tempfile.mkdtemp(prefix="gate-tags-")
        try:
            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "t"], check=True)
            open(os.path.join(repo, "f"), "w").write("x")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            for tag in ("v1", "v2", "v9", "v10"):
                subprocess.run(["git", "-C", repo, "tag", tag], check=True)
            self.assertEqual(gate_version.latest_tag(repo), "v10")
        finally:
            subprocess.run(["rm", "-rf", repo])


if __name__ == "__main__":
    unittest.main(verbosity=2)
