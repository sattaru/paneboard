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

## Pull requests

Describe what changed and why, list how you tested it, and link any related issue. For security problems, follow the process in [SECURITY.md](SECURITY.md) instead of opening a public PR or issue.
