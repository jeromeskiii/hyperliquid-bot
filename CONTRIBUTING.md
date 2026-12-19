# Contributing

`main` is the release branch. It is expected to update only through a reviewed
pull request.

## Flow

1. Branch from `main`: `<type>/<short-description>`.
2. One coherent change per commit, Conventional Commit subjects, finding IDs in
   the body when the work comes from an audit.
3. Open a PR against `main` using the template. Keep it small enough to review in
   one sitting.
4. Wait for CI (`test (3.11)`, `test (3.13)`) to pass. Merge only on green.
5. Rebase-merge to keep history linear; delete the branch.

## Merge rules

- **CI green is a gate, even where it is not enforced** (see below).
- A test that exercises the changed behaviour ships with the change; a negative
  control where a protection is involved.
- No secrets in diffs, fixtures or commit messages.
- Live-trading changes state which path was exercised: fake exchange (`LOCAL`),
  testnet, or funded mainnet (`LIVE`). Overclaiming is worse than a gap.

## Enforcement status (2026-12-19)

The repository is public and the `protect-main` ruleset (id 29990318) is active
on `main`:

- no deletion and no force-push,
- changes land through a pull request merged by rebase only,
- `test (3.11)` and `test (3.13)` must pass on the latest `main` (strict).

One approving review for non-trivial changes is still a **manual rule**: the
ruleset sets required approvals to 0 because the single maintainer account
cannot approve its own PRs. Add a second reviewer (or raise the required count
to 1) if that changes.
