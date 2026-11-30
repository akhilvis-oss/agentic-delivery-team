# Contributing

Thanks for your interest. This kit is early and maintained by one person. Small,
focused contributions are easiest to review. Read the [Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

- Use the [bug or question form](https://github.com/akhilvis-oss/agentic-delivery-team/issues/new/choose)
  to discuss a problem or proposal before building anything beyond a small fix.
- Read [AGENTS.md](AGENTS.md) for the repository boundaries, review categories
  and merge policy. They apply to human and agent contributions.
- The lifecycle guard leaves bug reports and questions alone if they have never
  had a `status:` label. An issue with status-label history is a story, and
  only the owner approves work on it.

## Making a change

1. Fork the repository and work on a branch. Keep the change to one purpose.
2. Add tests for behaviour changes and failure cases. Keep the change generic
   and remove private paths, account names, tokens and project data.
3. Run the local checks:
   ```sh
   python -m pip install -r requirements-dev.txt
   python scripts/check_private_content.py
   python -m ruff check .
   python -m pytest -q -p no:cacheprovider -n auto
   ```
   The serial command also works without `-n auto`.
4. Open a pull request using the template. Declare the review tier your files
   require, copy any acceptance criteria verbatim and report what you tested.

The maintainer reviews outside pull requests and records the Checker review.
The maintainer may rebuild the contribution as an agent story and credit you
for the original work.

## Maintainer notes

For a hand-built story PR, use `Refs #N`. The configured owner closes the
story by adding `status:merged` after the PR is merged. Wait for the finish
record and issue closure. Runner-managed PRs keep their closing keyword.
Close an open runner PR before finishing the story by hand.

## Licence

Contributions are offered under the [MIT licence](LICENSE). Contributions to
template files listed as `adopter` or `settings` in
[`release-files.json`](release-files.json) are also offered under
[MIT No Attribution (MIT-0)](LICENSE-templates).
