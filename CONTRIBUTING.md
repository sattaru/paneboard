# Contributing

Thanks for your interest in improving this project.

## Setup

1. Install Python 3 (the standard library is all that the tests need).
2. Clone the repository and change into its directory.
3. Run the test suite from the repository root:

   ```
   python -I -m unittest discover -s tests
   ```

   The `-I` flag runs Python in isolated mode, so local files cannot shadow standard library modules.

## Making changes

- Keep pull requests small and focused on one change. Smaller PRs are reviewed faster and are easier to revert.
- Add or update tests for any behaviour you change. All tests should pass before you open a PR.
- Do not commit secrets, tokens, or personal data. This includes real email addresses, account names, site names, and local file paths.
- Test fixtures must use generic values, for example `user@example.com`, `example.atlassian.net`, `PROJ-1`, and `C:/Users/demo`.
- Keep the tool localhost-only. Do not add code that listens on other interfaces without a discussion first.

## Personal-strings check

CI fails when a tracked file matches a maintainer's private list of personal strings (real names, emails, hosts). The list is not in this public repository. `scripts/check_personal_strings.py` reads it, one case-insensitive regex per line (`#` lines and blank lines ignored), from the `PERSONAL_STRINGS` environment variable, else from `.personal-strings.local` at the repository root (gitignored). With no list it prints a notice and passes, so forks and contributors are not blocked. Its output names file, line and pattern number only.

Maintainers, to set or change the list used by CI:

1. On GitHub open the repository, then **Settings > Secrets and variables > Actions > New repository secret** (or edit the existing one).
2. Name: `PERSONAL_STRINGS`. Value: the regexes, one per line. Save.
3. Re-run the `no-personal-strings` job of the **test** workflow and check that it says "No personal strings found (N pattern(s) from env)".

To run the same check locally, put the same lines in `.personal-strings.local` (check with `git check-ignore .personal-strings.local`) and run `python scripts/check_personal_strings.py`.

## Pull requests

Describe what changed and why, list how you tested it, and link any related issue. For security problems, follow the process in [SECURITY.md](SECURITY.md) instead of opening a public PR or issue.
