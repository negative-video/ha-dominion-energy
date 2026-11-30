---
name: release
description: Validate, bump, tag and publish a release, then install it on the live Home Assistant, restart, and check that it loaded
disable-model-invocation: true
argument-hint: [patch|minor|major|x.y.z]
---

# Release workflow for ha-dominion-energy

Run the steps below in order and stop at the first failure. The argument is a
bump type or an explicit version; default to **patch** (see "Versioning" in
`RELEASING.md` before reaching for anything else).

`RELEASING.md` is the reference for the publishing half and explains why each
step is the way it is. This file adds the half it does not cover: getting the
release onto a real instance and proving it runs there.

## 1. Validate

All of these must pass. They are what CI runs, plus one thing CI does not.

```bash
uv run --frozen --extra dev ruff check custom_components tests
uv run --frozen --extra dev ruff format --check custom_components tests
uv run --frozen --extra dev python -m pytest tests/ -q
uv run --frozen --extra dev --extra test-ha --python 3.14 python -m pytest tests/ -q
uv run --frozen --extra dev --extra test-ha --python 3.14 mypy custom_components/dominion_energy --ignore-missing-imports
```

Then **import every module against real Home Assistant**. The suite reads
`sensor.py`, `binary_sensor.py`, `entity.py` and `config_flow.py` with `ast`
and never executes them, so a bad import or a description Home Assistant
rejects at class-definition time passes every test above:

```bash
uv run --frozen --extra dev --extra test-ha --python 3.14 python -c "import importlib, pkgutil, custom_components.dominion_energy as p; [importlib.import_module(m.name) for m in pkgutil.walk_packages(p.__path__, p.__name__ + '.')]; print('all modules import')"
```

## 2. Working tree

`git status`. If there are uncommitted changes, stop and ask whether they
belong in this release.

## 3. Version

Read the current version from `custom_components/dominion_energy/manifest.json`,
work out the new one, show `X.Y.Z -> A.B.C`, and ask for confirmation.

Update all three, which must agree:

- `custom_components/dominion_energy/manifest.json` (`version`)
- `pyproject.toml` (`version`)
- `uv.lock` (the `ha-dominion-energy` package entry)

If the README's *What this fork adds* numbers are touched, re-measure them
(`CLAUDE.md`, "HACS Distribution").

## 4. Commit, push, wait for CI

Commit the bump as `Bump version to A.B.C` and push `main`. Then wait for the
`Validate` workflow on that commit; there is no `gh` here, so read it from the
public API:

```bash
curl -s "https://api.github.com/repos/negative-video/ha-dominion-energy/actions/runs?head_sha=$(git rev-parse HEAD)" \
  | python3 -c "import sys, json; [print(r['name'], r['status'], r['conclusion']) for r in json.load(sys.stdin)['workflow_runs']]"
```

Do not tag a commit whose CI is red. Hassfest and HACS validation only run
there.

If no run appears within a couple of minutes, the workflow is probably not
running at all rather than slow. GitHub disables a scheduled workflow after
sixty days without repository activity, and a disabled workflow ignores
pushes too. Check, and tell the user if it says `disabled_inactivity`; turning
it back on is a button in the repository's Actions tab that needs their login:

```bash
curl -s https://api.github.com/repos/negative-video/ha-dominion-energy/actions/workflows \
  | python3 -c "import sys, json; [print(w['name'], w['state']) for w in json.load(sys.stdin)['workflows']]"
```

`Release` has no schedule, so it is never disabled this way.

## 5. Tag and publish

Ask before this step: it publishes a public release.

Write the release notes to a file, for the person deciding whether to
upgrade: what changed for them, and anything that happens on first start.
Then:

```bash
git tag -a vA.B.C --cleanup=verbatim -F <notes file>
git push origin vA.B.C
```

The `Release` workflow publishes the GitHub release from the tag. Confirm it:

```bash
curl -s https://api.github.com/repos/negative-video/ha-dominion-energy/releases/tags/vA.B.C \
  | python3 -c "import sys, json; d = json.load(sys.stdin); print(d.get('tag_name'), [a['name'] for a in d.get('assets', [])])"
```

## 6. Install on Home Assistant

Uses the Home Assistant MCP tools (deferred; load them with ToolSearch). Skip
this half, and say so, if they are not connected.

1. `ha_manage_backup(scope="snapshot", action="list")`. A release that
   rewrites recorded statistics on first start cannot be undone from here. If
   there is no backup with `database_included` from the last day or so, ask
   whether to take one first.
2. `ha_manage_hacs(action="update_information", repository_id="negative-video/ha-dominion-energy")`,
   then `ha_get_hacs_info(action="info", ...)` and confirm `available_version`
   is the new tag. The Marketplace only re-reads a custom repository every 48
   hours by itself.
3. `ha_manage_hacs(action="download", repository_id="negative-video/ha-dominion-energy", version="vA.B.C")`.
4. Ask before restarting unless the request already said to. Then
   `ha_restart(confirm=True)` and wait for the instance to come back.

## 7. Check that it runs

Not optional, and not the same as the tests passing.

- `ha_get_integration(query="dominion")`: the entry is `loaded`.
- `ha_get_integration(entry_id=..., include_diagnostics=True)`:
  `integration_manifest.version` is the new version, `coordinator.last_update_success`
  is true, and no account number, meter number or address appears anywhere in
  the dump.
- `ha_get_logs(source="error_log", search="dominion")`: no ERROR lines and no
  tracebacks since the restart. Read the INFO lines too; they say which
  statistics path the first cycle took.
- Every entity has a state: none `unavailable`, and none `unknown` that had a
  value before the restart.
- Anything this release changed, checked directly on the instance. For a
  change to recorded statistics, read the days back with
  `ha_get_history(source="statistics", ...)` and compare them with what the
  change was meant to produce.

A cycle that reaches the API runs at most every 50 minutes. To see the next
one without waiting, call `homeassistant.update_entity` on
`sensor.dominion_energy_meter_last_successful_update`, give the recorder a
minute to commit, and read the log again.

## 8. Report

Say what was released, what was verified on the instance, and what was not.
