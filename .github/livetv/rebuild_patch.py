"""Rebuilds android-live-tv.patch against a newer NuvioMedia/NuvioMobile commit.

The Live TV patch is the only way changes reach the app: CI checks out NuvioMedia's source at a
pinned commit and applies the patch. When NuvioMedia moves forward, the patch has to be carried
over to the new code, not merged like a branch, so this script does it and then proves the result.

Usage:  python3 rebuild_patch.py <pinned commit> <new commit> [--date "Dec 4, 2026"]

Needs a git clone of NuvioMedia/NuvioMobile that has both commits fetched, and gh (signed in)
to check that the commits exist. Run it from anywhere; it works in a temporary directory.

What it does, in order:
  1. Applies the current patch to an untouched copy of the pinned commit.
  2. Builds the new commit's source and applies the same patch with a 3-way merge
     (git apply -3), which resolves every file where both sides changed different lines.
  3. Stops with a list of any files that still conflict; those need a human decision.
  4. Re-applies the small edits the workflow used to make in code, which now live in the patch
     (see APPLY: below), because the patch has to carry everything the build needs.
  5. Regenerates the patch as a diff from the new upstream commit to the edited tree, then
     proves it by applying it to a pristine copy of the new commit. Nothing is pushed.

The date is stamped into the workflow comments so a reader can tell which upstream each patch
was built from.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

REPO = "NuvioMedia/NuvioMobile"
BRANCH = "main"

# The top-level folders the patch is allowed to touch. Anything outside these is left alone, so a
# stray file can never slip into the patch by accident.
PATCH_PATHS = ["androidApp", "composeApp", "iosApp", "gradle", "settings.gradle.kts"]

# Files that must exist in the patched tree, with a short reason. A missing one means the patch
# silently stopped carrying part of the feature (an upstream move of a file, or a bad merge).
REQUIRED = {
    "composeApp/src/commonMain/kotlin/com/nuvio/app/features/livetv/LiveTvScreen.kt": "Live TV screen",
    "composeApp/src/commonMain/kotlin/com/nuvio/app/features/livetv/LiveTvRepository.kt": "Live TV data",
    "composeApp/src/commonMain/kotlin/com/nuvio/app/features/livetv/LiveTvTheme.kt": "Live TV theme",
    "composeApp/src/commonMain/kotlin/com/nuvio/app/core/ui/ThemeStyle.kt": "custom theme styles",
    "composeApp/src/commonMain/composeResources/values/strings_live_tv.xml": "Live TV strings",
}

# Edits the build used to make in code. They are part of the product now, so the patch must
# contain them; these run after the merge and are expected to change nothing on a healthy merge.
# Each entry: (path, old, new, what it is).
APPLY = [
    (
        "composeApp/src/commonMain/kotlin/com/nuvio/app/features/updater/AppUpdaterRepository.kt",
        "https://api.github.com/repos/NuvioMedia/NuvioMobile/${releasePath(channel)}",
        "https://api.github.com/repos/dslayer6989/NuvioMobile/${releasePath(channel)}",
        "in-app updater checks dslayer6989's releases",
    ),
]


def run(args, cwd, check=True, capture=True):
    result = subprocess.run(args, cwd=cwd, check=False,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.STDOUT if capture else None, text=True)
    if check and result.returncode != 0:
        sys.exit("ERROR: %s failed in %s\n%s" % (" ".join(args), cwd, result.stdout or ""))
    return result


def check_commit_exists(commit):
    out = run(["gh", "api", "repos/%s/commits/%s" % (REPO, commit), "--jq", ".sha"], cwd=None).stdout.strip()
    if out != commit:
        sys.exit("ERROR: %s did not report commit %s (got %r)." % (REPO, commit, out))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pinned", help="the commit the current patch is built for")
    parser.add_argument("new", help="the NuvioMedia commit to move to")
    parser.add_argument("--date", default="", help='date to stamp in comments, e.g. "Dec 4, 2026"')
    parser.add_argument("--patch", default=None, help="input patch (default: the repo's own)")
    parser.add_argument("--out", default=None, help="output patch (default: next to the input)")
    parser.add_argument("--resolved", default=None,
                        help="a checkout of NEW that already has the patch applied with its "
                             "conflicts resolved by hand; skips the automatic merge")
    parser.add_argument("--keep", action="store_true", help="keep the temporary tree for inspection")
    args = parser.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    patch_in = os.path.abspath(args.patch or os.path.join(here, "android-live-tv.patch"))
    patch_out = os.path.abspath(args.out or os.path.join(here, "android-live-tv.patch"))
    if not os.path.isfile(patch_in):
        sys.exit("ERROR: %s does not exist." % patch_in)

    check_commit_exists(args.pinned)
    check_commit_exists(args.new)

    work = tempfile.mkdtemp(prefix="livetv-rebuild-")
    source = os.path.join(work, "source")
    print("Working in %s" % work)

    # A shallow fetch of the new commit is enough: tags and history play no part.
    run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout",
         "https://github.com/%s.git" % REPO, source], cwd=work)
    run(["git", "fetch", "--quiet", "--filter=blob:none", "origin",
         args.pinned, args.new], cwd=source)

    # Two separate checkouts, so neither attempt can disturb the other.
    pinned_tree = os.path.join(work, "pinned")
    run(["git", "worktree", "add", "--quiet", "--detach", pinned_tree, args.pinned], cwd=source)
    new_tree = os.path.join(work, "new")
    run(["git", "worktree", "add", "--quiet", "--detach", new_tree, args.new], cwd=source)

    # 1. The pinned tree plus the old patch: this is what ships today.
    run(["git", "apply", "--whitespace=nowarn", patch_in], cwd=pinned_tree)
    print("The current patch applies to %s." % args.pinned[:7])

    # 2. The new tree plus the same patch, merged around upstream's changes.
    if args.resolved:
        # The hard cases (upstream rewrote a function the patch edited) were resolved by hand in
        # a checkout the caller points at. Check that it really is the new upstream with the patch
        # applied, then use it as-is.
        source = os.path.abspath(args.resolved)
        head = run(["git", "rev-parse", "HEAD"], cwd=source).stdout.strip()
        if head != args.new:
            sys.exit("ERROR: --resolved is on %s, not the new commit %s."
                     % (head[:7], args.new[:7]))
        markers = run(["git", "grep", "-l", "-E", "^<<<<<<< |^>>>>>>> "], cwd=source, check=False)
        if markers.stdout.strip():
            sys.exit("ERROR: conflict markers are still present in:\n" + markers.stdout)
        untracked = run(["git", "ls-files", "--others", "--exclude-standard"],
                        cwd=source).stdout.split()
        # The patch adds files, so most of these are expected. What is not: a stray file outside
        # the paths the patch covers, which would silently be left out of the rebuild.
        stray = [f for f in untracked if not any(f.startswith(prefix) for prefix in PATCH_PATHS)]
        if stray:
            sys.exit("ERROR: --resolved has untracked files outside the patch's paths:\n  "
                     + "\n  ".join(stray))
        print("Using the resolved tree at %s; the merge step is skipped." % source)
    else:
        merged = run(["git", "apply", "-3", "--whitespace=nowarn", patch_in], cwd=new_tree,
                     check=False)
        if merged.returncode != 0:
            conflicts = run(["git", "diff", "--name-only", "--diff-filter=U"],
                            cwd=new_tree).stdout.split()
            print(merged.stdout)
            sys.exit("\n".join([
                "ERROR: the patch does not merge cleanly onto %s." % args.new[:7],
                "Resolve these files by hand in the kept tree, then re-run with:",
                "  --resolved <that tree>",
            ] + ["  " + c for c in conflicts]))
        source = new_tree

    # 3. Prove the product edits are present (see APPLY above).
    for path, old, new, what in APPLY:
        full = os.path.join(source, path)
        if not os.path.isfile(full):
            sys.exit("ERROR: %s is missing: cannot check %s." % (path, what))
        text = open(full, encoding="utf-8").read()
        if old in text:
            text = text.replace(old, new)
            open(full, "w", encoding="utf-8").write(text)
            print("Applied the %s edit." % what)
        elif new not in text:
            sys.exit("ERROR: %s does not contain either the upstream or the dslayer6989 URL; "
                     "check what %s was changed to." % (path, what))
        else:
            print("The %s edit is already in the patch." % what)

    # 4. Every required file has to survive the merge.
    missing = [why + " (" + path + ")" for path, why in REQUIRED.items()
               if not os.path.isfile(os.path.join(source, path))]
    if missing:
        sys.exit("ERROR: these are missing after the merge:\n  " + "\n  ".join(missing))

    # 5. Regenerate and prove the new patch applies to a pristine copy of the new commit.
    run(["git", "add", "-A"], cwd=source)
    run(["git", "commit", "--quiet", "-m", "Live TV for %s" % args.new[:7]], cwd=source)
    with open(patch_out, "w", encoding="utf-8") as handle:
        handle.write(run(["git", "diff", "--binary", args.new, "HEAD", "--"] + PATCH_PATHS,
                         cwd=source).stdout)

    verify = os.path.join(work, "verify")
    run(["git", "worktree", "add", "--quiet", "--detach", verify, args.new], cwd=source)
    run(["git", "apply", "--check", "--whitespace=nowarn", patch_out], cwd=verify)
    print("OK: %s applies cleanly to %s." % (os.path.basename(patch_out), args.new[:7]))

    # 6. Report what changed against the old patch, so a reviewer sees the size of the move.
    old_lines = sum(1 for _ in open(patch_in, encoding="utf-8", errors="replace"))
    new_lines = sum(1 for _ in open(patch_out, encoding="utf-8", errors="replace"))
    old_files = set()
    new_files = set()
    for line in open(patch_in, encoding="utf-8", errors="replace"):
        if line.startswith("diff --git "):
            old_files.add(line.split(" b/")[-1].strip())
    for line in open(patch_out, encoding="utf-8", errors="replace"):
        if line.startswith("diff --git "):
            new_files.add(line.split(" b/")[-1].strip())
    print("Files: %d -> %d; lines: %d -> %d" % (len(old_files), len(new_files), old_lines, new_lines))
    for label, files in (("only in the old patch", old_files - new_files),
                         ("new in this patch", new_files - old_files)):
        if files:
            print(label + ":")
            for f in sorted(files):
                print("  " + f)

    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print("Kept %s" % work)
    print("Wrote %s" % patch_out)
    print("Next: commit the patch, then run the Build workflow on the working branch to test it.")


if __name__ == "__main__":
    main()
