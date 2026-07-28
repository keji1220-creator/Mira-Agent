# Contributing to Mira-Agent

This repository is a developer preview. Small, reviewable changes with explicit
tests are preferred.

## Setup

```bash
MIRA_PYTHON=python3.11 ./scripts/bootstrap_dev.sh
audit_root="$(mktemp -d)"
git archive --format=tar HEAD | tar -xf - -C "$audit_root"
python3 "$audit_root/scripts/check_public_tree.py" "$audit_root"
swift build --package-path mac-app
```

Run Python tests through `agent-runtime/scripts/run_tests.sh`; do not invoke
pytest directly, because the runner fixes worker count, locale, time zone, and
credential scrubbing.

## Pull requests

- Explain the user-visible problem and the narrow change.
- Add or update tests for behavior changes.
- Keep credentials, personal paths, runtime data, and screenshots out of
  commits.
- Preserve `agent-runtime/LICENSE`,
  `agent-runtime/THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt`, and all upstream
  and third-party attribution.
- Do not add media, copied code, fonts, model assets, or datasets without a
  clear source and redistribution license.
- Call out new macOS permissions, network destinations, shell/file authority,
  storage locations, and migration behavior.

By contributing, you agree that your contribution is submitted under the
repository's top-level MIT License. The current non-commercial maintenance
status of this personal project does not impose a non-commercial-use
restriction on contributions or downstream use.
