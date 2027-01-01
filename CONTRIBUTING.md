# Contributing

Bug reports, test results from real inverters, and pull requests are all welcome. By taking part you agree to the [code of conduct](CODE_OF_CONDUCT.md).

## Reporting

- **Problems, ideas and beta inverters:** [open an issue](https://github.com/tristangrichard/ha-sungrow-battery-optimizer/issues/new/choose) and pick the form that fits. [Reporting a problem](README.md#reporting-a-problem) says what to attach. Look through the files before you post them: they contain your entity IDs, prices and power use.
- **Security problems:** report them privately, see [SECURITY.md](SECURITY.md).

## Changing the code

For anything bigger than a small fix, open an issue first, so we agree on the approach before you spend time on it.

Set up and run the tests:

```bash
uv venv -p 3.13 .venv && uv pip install -p .venv -r requirements_test.txt
.venv/bin/pytest
```

Check the style, as CI does:

```bash
uvx ruff check
uvx ruff format --check
```

CI also runs the tests on the newest Home Assistant the test plugin supports, and validates the integration with hassfest and HACS.

## What to keep in mind

- **Existing setups must keep working.** Never change the integration's domain, an adapter's key or an entity's unique ID.
- **Everything about a maker stays in one file** in `custom_components/sungrow_battery_optimizer/inverters/`. The planner doesn't know which inverter it plans for. [Development](README.md#development) in the README says how to add one.
- **Nothing is sent to the inverter in shadow mode.** Only when **Control** is on.
- **Put things back.** Limits the integration changes return to what they were when it stops controlling.
- **Add a test** for what you change, and update the README if users will notice it.
- **Texts** go in both `strings.json` and `translations/en.json`.

Say in the pull request whether you tried it on a real inverter, and which one. Contributions are released under the [MIT license](LICENSE).
