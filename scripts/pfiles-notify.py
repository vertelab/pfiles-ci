#!/usr/bin/env python3
"""pfiles-notify.py -- mail the pusher when the p-files do not match.

GitHub's own "workflow failed" mail says that something is red, not WHICH
thing. This writes the mail that says what is needed to act: the file, the
branch, the module, and who pushed.

Two kinds, from the same data:

    sync       the p-files are not the same set on every edition branch.
               No automatic repair -- choosing a source branch (--from) is a
               human decision, and in odoo-knowledge knowledge_ai is gone from
               18.0 on purpose (the other direction would reinstate a crash on
               ai_artifact_type_name_uniq).
    expansion  the output does not match the expansion of its p-file. The
               repair (pfiles-repair.yml) runs anyway; the mail says what
               happened.

Sent over SMTP. Without SMTP_HOST it is a silent no-op -- the gate must never
fail because mail is not configured. With SMTP_HOST but no SMTP_USER/SMTP_PASS
it sends unauthenticated (a local relay usually needs no account).
"""

import argparse
import json
import os
import smtplib
import subprocess
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

# How many files are listed per module before the list is cut. A module can
# have a hundred files, but the reader needs their own module and the extent,
# not a wall of text.
MAX_FILES_PER_MODULE = 6


def git(repo, *args):
    return subprocess.run(["git", "-C", repo] + list(args),
                          capture_output=True, text=True)


def pusher(repo, sha):
    """Who wrote the commit, and who committed it.

    Git does not know who PUSHED it -- that lives only in the server log. The
    closest are the author (who wrote the code) and the committer (who made
    the commit, e.g. a rebase or a bot). When they differ both are worth
    seeing: one has the code, the other had a hand on the button.
    """
    p = git(repo, "log", "-1", "--format=%an%n%ae%n%cn%n%ce", sha)
    if p.returncode != 0 or not p.stdout.strip():
        return None, None, None, None
    lines = p.stdout.strip().splitlines()
    while len(lines) < 4:
        lines.append("")
    return lines[0], lines[1], lines[2], lines[3]


def subject_of(repo, sha):
    p = git(repo, "log", "-1", "--format=%s", sha)
    return p.stdout.strip() if p.returncode == 0 else ""


def module_of(path):
    return path.split("/")[0] if "/" in path else "(rot)"


def paths_of(entries):
    """diverged/diverged_csv are objects ({path, branches}); missing are strings."""
    out = []
    for e in entries or []:
        out.append(e.get("path") if isinstance(e, dict) else e)
    return [p for p in out if p]


def group_by_module(paths):
    out = {}
    for p in paths:
        out.setdefault(module_of(p), []).append(p)
    return out


def bullets(paths, indent="    "):
    """Grouped per module, but each line is the FULL path.

    The module heading makes a 40-line list readable; the full path makes the
    line greppable. Truncating it to the path below the module would be
    prettier and useless -- "views/x.xml" does not tell you which module it
    is when the list is scrolled.
    """
    lines = []
    by_mod = group_by_module(paths)
    for module in sorted(by_mod):
        files = sorted(by_mod[module])
        lines.append("%s%s/" % (indent, module))
        for f in files[:MAX_FILES_PER_MODULE]:
            lines.append("%s  - %s" % (indent, f))
        if len(files) > MAX_FILES_PER_MODULE:
            lines.append("%s  - ... och %d filer till"
                         % (indent, len(files) - MAX_FILES_PER_MODULE))
    return "\n".join(lines)


def who_line(who, email, cname, cemail):
    line = "  author:    %s <%s>" % (who or "unknown", email or "-")
    if cname and cname != who:
        line += "\n  committer: %s <%s>" % (cname, cemail or "-")
    return line


def render_sync(findings, branch, sha, who, email, title, cname=None, cemail=None):
    """The p-files are not the same set on every edition branch."""
    missing = findings.get("missing", {}) or {}
    missing_modules = findings.get("missing_modules", {}) or {}
    diverged = findings.get("diverged", []) or []
    diverged_csv = findings.get("diverged_csv", []) or []

    # Amnesraden ska ga att lasa i en lista: en rad, inte sex. Fyra brancher
    # med 8 filer var ar en roman i subject -- filerna star i kroppen.
    bits = []
    for b, files in sorted(missing.items()):
        bits.append("%d files missing on %s" % (len(files), b))
    for b, mods in sorted(missing_modules.items()):
        bits.append("%d module%s missing on %s"
                    % (len(mods), "" if len(mods) == 1 else "s", b))
    head = "; ".join(bits) or "drift"
    if len(head) > 90:
        head = "%d files/modules differ between the branches" % (
            sum(len(v) for v in missing.values())
            + sum(len(v) for v in missing_modules.values()))

    subject = "[pfiles] %s: %s" % (branch, head)

    body = [
        "The p-files do not match between the edition branches.",
        "",
        "  branch:   %s" % branch,
        "  commit:   %s" % sha[:12],
        who_line(who, email, cname, cemail),
        "  subject:  %s" % (title or "-"),
        "",
        "NO automatic repair: choosing the source branch (--from) is a human",
        "decision. Run the sync once you have decided which branch is the",
        "source:",
        "",
        "  python .github/pfiles-sync.py --repo . --editions \"%s\" \\"
        % ",".join(findings.get("editions")
                   or sorted(set(list(missing) + list(missing_modules))))
        + "\n      --apply --from <branch> --push",
    ]

    for b, files in sorted(missing.items()):
        body += ["", "Missing on %s (%d p-files):" % (b, len(files)), bullets(files)]
    for b, mods in sorted(missing_modules.items()):
        body += ["", "Modules that are not on %s (%d):" % (b, len(mods))]
        body += ["    - %s" % m for m in sorted(mods)]
    if diverged:
        body += ["", "Same file, different content (%d) -- a CODE difference, not synced:"
                 % len(diverged), bullets(paths_of(diverged))]
    if diverged_csv:
        body += ["", "Same CSV, different content (%d) -- a CODE difference:"
                 % len(diverged_csv), bullets(paths_of(diverged_csv))]

    body += ["", "-- ", "the pfiles gate (vertelab/pfiles-ci)"]
    return subject, "\n".join(body)


def render_expansion(stale, branch, sha, who, email, title, fixed,
                     cname=None, cemail=None):
    subject = "[pfiles] %s: %d file(s) differ from their p-file" % (branch, len(stale))
    body = [
        "The committed output does not match the expansion of its own p-file.",
        "",
        "  gren:     %s" % branch,
        "  commit:   %s" % sha[:12],
        who_line(who, email, cname, cemail),
        "  subject:  %s" % (title or "-"),
        "",
    ]
    if fixed:
        body += [
            "The repair has run: the output was regenerated from the p-file",
            "and pushed. Nothing for you to do -- but if the output held new",
            "code that belonged in the p-file, that code is now gone.",
        ]
    else:
        body += [
            "The repair has not run (or could not).",
        ]
    body += ["", "Files (%d):" % len(stale), bullets(stale)]
    body += ["", "Rule: the p-file is the source. New code belongs in the p-file,",
             "not in the output.", "", "-- ", "the pfiles gate (vertelab/pfiles-ci)"]
    return subject, "\n".join(body)


def send(subject, body, to, dry_run):
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host and not dry_run:
        print("pfiles-notify: SMTP_HOST not set -- skipping the mail",
              file=sys.stderr)
        return 0
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip() or user or \
        "pfiles-noreply@vertel.se"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="vertel.se")
    msg.set_content(body)

    if dry_run:
        print("-- dry run: would send --")
        print("To: %s\nSubject: %s\n" % (to, subject))
        print(body)
        return 0

    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            smtp = smtplib.SMTP(host, port, timeout=30)
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                smtp.starttls()
                smtp.ehlo()
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg, sender, [to])
        smtp.quit()
    except Exception as exc:                      # noqa: BLE001
        # A broken mail path must not fail the gate. The red run is already
        # the evidence; the mail is a convenience.
        print("pfiles-notify: could not send: %s: %s"
              % (type(exc).__name__, exc), file=sys.stderr)
        return 0
    print("pfiles-notify: sent to %s" % to)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--branch", required=True)
    ap.add_argument("--sha", required=True)
    ap.add_argument("--kind", choices=("sync", "expansion"), required=True)
    ap.add_argument("--findings", help="JSON from pfiles-sync --check --json")
    ap.add_argument("--stale", help="file with one stale path per line")
    ap.add_argument("--fixed", action="store_true",
                    help="the repair already ran (expansion)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    who, email, cname, cemail = pusher(args.repo, args.sha)
    title = subject_of(args.repo, args.sha)

    if args.kind == "sync":
        with open(args.findings, encoding="utf-8") as fh:
            findings = json.load(fh)
        subject, body = render_sync(findings, args.branch, args.sha,
                                    who, email, title, cname, cemail)
    else:
        with open(args.stale, encoding="utf-8") as fh:
            stale = [l.strip() for l in fh if l.strip()]
        subject, body = render_expansion(stale, args.branch, args.sha,
                                         who, email, title, args.fixed,
                                         cname, cemail)

    if not email:
        print("pfiles-notify: no author address for %s -- nothing to send to"
              % args.sha[:12], file=sys.stderr)
        return 0
    return send(subject, body, email, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
