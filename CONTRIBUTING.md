# Contributing to Pivot Integration

Thanks for your interest in contributing. Contributions of all kinds are welcome — bug reports, fixes, documentation improvements, and feature suggestions.

## Before you start

- Check the [open issues](https://github.com/alistairmerritt/pivot-integration/issues) to see if your bug or idea is already tracked.
- For large changes, open an issue first to discuss the approach before writing code.

## How to contribute

1. Fork the repository and create a branch from `main`.
2. Make your changes inside `custom_components/pivot/`.
3. Test with real hardware running Pivot firmware. State what you tested in the PR.
4. Open a pull request. Fill in the PR template — describe what changed, why, and how you tested it.

## What to test

Before opening a PR, verify:

- Home Assistant does not log errors on startup after installing the integration
- Entity creation works correctly for a new device (number, switch, text, light entities all appear)
- Bank control works — turning the knob adjusts the assigned entity
- Button toggle works — single press in Control Mode activates or toggles the assigned entity
- The `pivot_knob_turn` and `pivot_button_press` events fire correctly

If your change touches a specific entity type, bank logic, or announcement behaviour, test that path specifically.

## Development setup

Everything CI runs can be run locally. With Python 3.14 and Node 22 or later:

```bash
python3.14 -m venv .venv
.venv/bin/pip install uv==0.13.12
VIRTUAL_ENV=.venv .venv/bin/uv pip install --override requirements_test_overrides.txt -r requirements_test.txt ruff==0.16.5
.venv/bin/python script/run_tests.py -q      # the tests, on Home Assistant 2026.12
.venv/bin/ruff check .                       # lint, with the rules in pyproject.toml
```

Use `script/run_tests.py`, not plain `pytest`: it bridges the test harness to Home Assistant 2026.12 (see the script). If every test errors in setup with `habluetooth.util ... recover_adapter`, `habluetooth` was resolved past Home Assistant's own pin; `requirements_test_overrides.txt` holds it.

The dashboard cards are built from `frontend/` into `custom_components/pivot/frontend/pivot-cards.js`, which is committed. After changing the cards, or the version in `manifest.json` (the bundle embeds it):

```bash
cd frontend && npm ci && npm run typecheck && npm test && npm run build
```

CI fails if the committed bundle differs from a fresh build.

To run Home Assistant's own validator (hassfest) as CI does, check out Home Assistant Core at the matching release, install its `packages/hassfest` and `tqdm`, and run `python -m script.hassfest --action validate --integration-path <this repo>/custom_components/pivot` from the Core checkout.

### The firmware contract

`tests/firmware_contract.json` is a copy of `ci/contract.json` in [pivot-firmware](https://github.com/alistairmerritt/pivot-firmware): every Pivot entity the firmware reads and writes, and the actions it offers with their arguments. `tests/test_firmware_contract.py` checks the integration matches it. If a change needs a new entity or action argument on both sides, change the firmware, run `python ci/contract.py --write` there, and copy the file here in the same release.

## HACS compliance

- `hacs.json` must be kept valid
- `manifest.json` must include accurate `requirements`, `dependencies`, and `version`
- Do not introduce new Python dependencies without updating `manifest.json`

## Coding style

Follow the patterns already in `custom_components/pivot/`. Use type hints. Keep Home Assistant API usage compatible with the minimum HA version declared in `hacs.json` (`homeassistant`).

## Reporting bugs

Use the [bug report template](https://github.com/alistairmerritt/pivot-integration/issues/new?template=bug_report.md). Include your integration version, Home Assistant version, and relevant log output.

## Questions

If you have a question about how Pivot works, open a [discussion](https://github.com/alistairmerritt/pivot-integration/discussions) rather than an issue.
