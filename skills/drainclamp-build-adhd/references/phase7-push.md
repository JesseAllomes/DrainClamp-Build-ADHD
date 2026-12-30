# Gate P — Push

Nothing pushed to a remote may carry PII or a secret. Local files may; what leaves the machine
must not. Gate P runs before every `git push`, compulsory, on every host.

## Two layers

1. **Machine-wide hook.** `dc_pushgate.py install` (once per machine) points
   `git config --global core.hooksPath` at DrainClamp's dispatchers, so every push from any tool
   (Claude, Codex, Grok, an editor, the user's terminal) runs `dc_pii.py prepush` first. The
   repository's own hooks still run after it. Pushes are refused when the scanner finds anything,
   is missing, or crashes.
2. **The gate.** Before you push, run:

```
dc_pushgate.py --root <repo> check
```

It scans what pushing the current branch would publish (every unpushed commit: added lines,
commit messages, added file names, Office text; unreadable binaries refused), prints the hook
status and any pii-redact drift, and ends with one verdict line. **Push only on `PUSH: go`**
(exit 0); on `PUSH: hold (<reason>)` tell the user the reason and stop.

In a group repo a push publishes the whole branch, so a sibling project's never-ran check,
failed milestone or final check, or damaged records hold it too. Run that project's tier, then check again.

A local user path (`C:\Users\<name>\`, `/Users/<name>/`, `/home/<name>/`; kind `USERPATH`)
holds a push to a public remote only; a remote `gh` can't call private counts as public.
A path that ends at the name counts too (`/home/<name>`), and so does a web route of that shape
(`/home/<page>`), which needs an allow rule. Removing a path in a later commit doesn't clean the
history.

## On a refusal

The report names commit, file, line and kind. It never prints the value, and neither do you: do
not open the flagged line into the conversation to look. Tell the user what was found (file and
kind) and stop. They decide:

- **It is PII.** Remove it. If it is in an earlier commit, the commit must be rewritten before
  the push (amend, or an interactive rebase the user runs); deleting it in a new commit does not
  help, because the old commit is still published.
- **It is not PII.** `dc_pii.py allow --at <rev>:<file>:<line> --kind <KIND> --reason "..."`
  writes a hashed rule to `.drainclamp-pii-allow`; commit that file with the change. Binary path
  rules (`path assets/*.png  icons, no people`) are added by hand.
- **The user's own name or address.** `pii_allow` in `~/.drainclamp/config.json`, never the repo.

## Never

- `git push --no-verify`, unsetting or overriding `core.hooksPath`, or pushing through another
  tool to get around a refusal. A refusal is the gate working.
- Printing, echoing or quoting a flagged value.
- Allowing a finding the user has not confirmed is not PII.

## Verdicts

- `PUSH: go` — push.
- `PUSH: go (manual pushes from this repo are not covered by the hook)` — the repo has its own
  `core.hooksPath` (husky and similar). Push, and tell the user once.
- `PUSH: hold (PII found ...)` — see "On a refusal".
- `PUSH: hold (push gate not installed ...)` — the user runs `dc_pushgate.py install` (a global
  git config change is theirs to approve).
- `PUSH: hold (installed scanner differs from this plugin ...)` — the user installs from the
  installed plugin. From a source checkout ahead of the release, don't install from it (that puts
  unreleased code in front of every repository's push): run the installed plugin's
  `dc_pushgate.py --root <repo> check` instead.
- `PUSH: hold (the scanner failed ...)` — report the error; nothing was checked.
- `PUSH: hold (NOT RUN: the final check never ran; run dc_verify.py --tier final again)`: a check
  never got its turn. Run the tier the line names until it passes, then check again.
- `PUSH: hold (FAILED: the <tier> check failed on these files; run dc_verify.py --tier <tier> until
  it passes)`: a milestone or final check failed on the files as they are now. Fix, run that tier
  until it passes, then check again.
- `PUSH: hold (DAMAGED RECORDS: .agent/verify-records.json <what>; move that file away, then run
  the tier again)`: move the file, don't delete it, run the tier, then check again.
- `PUSH: hold (sibling project <path>: <NOT RUN, FAILED or DAMAGED RECORDS line> with --root <path>)`:
  as above, for that project; run its tier with that `--root`. For a folder name a shell could read
  as more than a name, the line says `with --root set to that folder`. Several are listed up to three,
  then counted.
- `PUSH: hold (the check records could not be read: <error type>)`: report the error type. Nothing
  says the checks passed; fix what stops the read, then check again.
- A `WARN: pii-redact ... changed since the port` line never holds a push; tell the user the
  detectors need porting again (`dc_pii.py drift`).
