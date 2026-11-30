# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Home Assistant custom integration (domain `dominion_energy`) for monitoring Dominion Energy electricity usage. It exposes sensors for 30-minute interval data and daily/monthly totals, feeds hourly external statistics to the Energy Dashboard, and estimates cost using one of four calculation modes.

## Architecture

### Key Components

- **`config_flow.py`**: Username/password login through SAP Customer Data Cloud (Gigya), with two-factor authentication. Step order:
  `async_step_user` (email + password) → `async_step_tfa_select` (pick SMS/email target) → `async_step_tfa_code` (enter code) → `async_step_discover_accounts` → `async_step_select_meter`.
  TFA steps are skipped when Gigya does not ask for it. Discovery keeps only meters where `is_active and has_ami`; a single match auto-creates the entry, multiple matches show the selection form.
  Separate paths: `async_step_reauth` / `async_step_reauth_confirm` (retries stored credentials first, falls back to a credential form, then `reauth_tfa_select` / `reauth_tfa_code`) and `async_step_reconfigure`, which re-runs the user step.
  `DominionEnergyOptionsFlow` shows a menu at `init` with two branches: `cost` → `fixed_rate` | `tou` | `schedule1` (or straight to entry creation for API estimate mode), and `insights` for the thermostat list and the budget.
  **Every write goes through `_save()`, which merges into the existing options.** An options flow's `async_create_entry` *replaces* `entry.options` wholesale, so a step that writes only its own keys deletes everything the other steps stored. `tests/test_translations.py` fails if any step calls `async_create_entry` directly.

- **`coordinator.py`**: `DominionEnergyCoordinator` extends `DataUpdateCoordinator`, polling every `UPDATE_INTERVAL_MINUTES` (50). Fetches the bill forecast, then one interval window reaching back `BACKFILL_DAYS`, sliced locally; calculates costs; writes external statistics; and reconciles the recorded days against that window. A cache (`_cached_data_date`, judged by `fetch_can_wait()`) short-circuits repeat cycles once the newest day is complete and its statistics have settled, and all cycles before `PUBLICATION_EARLIEST_HOUR`, so a normal day costs a handful of API calls rather than one set per cycle. Also owns auto-reauth (`_async_attempt_reauth`, using stored credentials and cookies) and token persistence via `_token_update_callback`.

- **`green_button.py`**: Pure ESPI/Green Button parsing and timestamp calibration, **no Home Assistant imports**. Dominion's exports carry a constant timestamp offset that is *not derivable from the file* — a real August export measured **+5h** against the API, a February one **+4h**. `best_alignment()` measures it by correlation against known-good data; `apply_shift()` applies it uniformly.
  **Two traps, both already paid for:**
  1. **Do not model the offset.** An earlier version reconstructed the intended wall clock and re-localized with DST rules. It made two exports agree with each other at 100% while leaving both five hours from the truth. Export-vs-export agreement proves nothing; only comparison against independently-correct data does.
  2. **Trim after shifting, never before.** Whether a day is complete depends on the local hour its readings reach, which is only meaningful once the offset is applied. Trimming first moves the boundary by the size of the offset and discarded ~19 real hours per file.
  3. **Do not score with mean absolute error.** Readings are whole kWh, which leaves MAE nearly flat — 1.24 to 1.57 across shifts on real data, picking the wrong answer — while correlation ranged 0.02 to 0.98 and was unambiguous. MAE is still reported, as a quality signal once the shift is known (≈0.25 is the expected rounding error; ≈1.2 means misaligned).
  4. **Correlation cannot see scale.** A misread unit or multiplier correlates perfectly while being orders of magnitude out, so `magnitude_looks_wrong()` compares daily averages separately. Also guarded: XML entity declarations, and ESPI `flowDirection` other than delivered.

- **`usage.py`**: Pure helpers with **no Home Assistant imports** — interval filtering, hourly aggregation, period-to-date tier position (`with_period_cumulative()`), UTC de-duplication, cumulative-sum building, billing-period boundary math, `find_mismatched_days()` (see *Reconciling recorded days*), and `find_cost_anomalies()` (see *Catching a bad cost day*). This is where testable logic belongs: `coordinator.py` cannot be imported without Home Assistant, so anything decidable should live here (or as a module-level helper in `coordinator.py`) rather than inside a method.

  **The billing period's end is an estimate, and has to be.** The API publishes no next-meter-read date — `dompower` 0.4 probed 46 leaf keys across actionCodes 1, 3, 4 and 5 and found none — so `billing_period_end()` returns `current_period_start` plus `DEFAULT_BILLING_PERIOD_DAYS`. The field that looks like an end, `usage_through_date` (`current_period_end` before 0.4), is the day `current_usage_kwh` is measured *through*: it advances daily and is never later than today, which is why `period_end_is_trustworthy()` rejects it. Do not carry the previous cycle's length forward instead — a long cycle is followed by a short one that pulls the read date back (33 days in January 2026, then 28 in February), so that propagates the swing the wrong way.

- **`rates.py`**: Full Virginia Residential Schedule 1 tariff (`VA_SCHEDULE_1`) plus the calculation engine — seasonal tiered distribution/generation rates, flat riders, transmission, and tiered consumption tax. `calculate_schedule1_interval_cost()` prices a single interval given cumulative kWh so far in the billing period.

- **`sensor.py`**: Sensors built from a `DominionEnergySensorDescription` dataclass (a `SensorEntityDescription` with a `value_fn`). Three tuples: `SENSORS` (usage, cost, billing period, projection, the insight sensors, and six diagnostic entities), `BUDGET_SENSORS`, and `GENERATION_SENSORS`. The latter two are conditional, and gated differently on purpose — a budget is an option, and an options change reloads the entry, so a check at setup is enough; `has_generation` can flip true on a later refresh, so that one keeps a coordinator listener rather than making people restart. Descriptions set `translation_key`, never `name=`, so names come from the translation files. The three one-day totals (`daily_usage`, `daily_cost`, `daily_generation`) are `total` with a `last_reset_fn`, not `total_increasing`: each day's figure replaces the last, and `total_increasing` records only the difference when a value rises. It added up before only because the value dipped to zero every night.

- **`binary_sensor.py`**: `unusual_usage` (always) and `over_budget_pace` (only with a budget), both device class `PROBLEM`. Their `value_fn` returns `None` rather than `False` when there is not yet enough data — a PROBLEM sensor at `off` asserts that everything is fine, which is a claim the integration has to earn.

- **`entity.py`**: The unique-ID prefix and `DeviceInfo` both platforms share, resolved once per entry by `resolve_identity()`, plus the `DominionEnergyEntity` base that owns the one f-string every unique ID is built from. The prefix is the account number for an account's first meter and `{account}_{meter}` for later ones, so existing installations keep their identity. `_uses_legacy_identity()` enumerates the entry's own registry entries and excludes anything under the meter-scoped prefix — without that exclusion a meter-scoped entry re-reads itself as legacy on the next restart and changes its own identity. Never let a platform build its own unique ID or `DeviceInfo`; `tests/test_entity.py` fails if one does. The device's `model` is a fixed string and must stay set: it used to be the service address, and a field omitted from `DeviceInfo` is left untouched in the registry, so naming one is what overwrites the address on existing installs.

- **`insights.py`**: Pure derived metrics with **no Home Assistant imports** — the daily usage profile, the always-on baseline, and the same-weekday comparison. Two things here are load-bearing:
  1. **The baseline reads `hvac_action`, not the thermostat's state** — and the coordinator must fetch it with `get_significant_states(..., significant_changes_only=False)`. `hvac_action` is an *attribute*, so a cycling thermostat moves only `last_updated` while its state sits on `heat_cool`; `state_changes_during_period()` skips those rows and the filter silently does nothing. That shipped once: against a real ecobee it excluded 10 intervals out of 70 and the sensor reported the air conditioner as standing load. Thermostats reporting no action fall back to the mode (anything but `off` counts as running), which discards usable data rather than folding compressor draw into the answer.
  2. **The quiet hours come from the household, via `quietest_hours()`.** An overnight window assumes the house is asleep and the HVAC is off. On a real meter that cooled at night, midnight was the *second-heaviest* hour of the day and the quietest was 10 AM, so measuring 00:00-05:00 returned 1508 W — near enough the household's average draw. The window is taken from the 30-day profile, so no profile means no baseline.
  3. **Same-weekday, median, not a trailing mean.** Household electricity is strongly weekly; comparing a Saturday against a mostly-weekday window flags every Saturday. The median stops one already-exceptional day raising the bar and hiding the next.

- **`repairs.py`**: One fix flow, for the `cost_anomaly` issue. It calls `coordinator.async_rebuild_cost_statistics()`, which is also what the `rebuild_cost_statistics` service calls. `manifest.json` therefore depends on `repairs`; an `is_fixable=True` issue without this module leaves a dead Repair button.

- **`const.py`**: Config/option keys, the four cost-mode constants, `UPDATE_INTERVAL_MINUTES`, `BACKFILL_DAYS`, and rate defaults.

- **`strings.json`** and **`translations/en.json`**: must be kept identical. Home Assistant only loads `translations/<lang>.json` for custom integrations — `strings.json` alone is dead weight and the UI falls back to raw keys. `tests/test_translations.py` guards this.

### Data Flow

1. Config flow authenticates with Gigya and stores username, password, tokens, cookies, account number, meter device ID, and service address in the entry data.
2. `_async_setup()` builds a `DompowerClient` with a token-update callback that persists refreshed tokens back to the config entry.
3. Every 50 minutes, `_async_update_data()` fetches `async_get_bill_forecast()` and one interval window, then returns a `DominionEnergyData` dataclass that the sensors read from. Repeat cycles within the same completed day are served from cache without any API call.
4. The same refresh calls `_insert_statistics()` to backfill or extend the external statistics.

The Dominion API only publishes **completed days**, and not at midnight: on eleven consecutive mornings yesterday appeared between 06:12 and 06:14 Eastern. Before that the API still returns rows for yesterday, padded with zeros. **"Daily" therefore means the newest *published* day** — `data_day` in `_async_fetch_data`, from `latest_published_day()` over the intervals that survive `filter_incomplete_days_allowing_generation()` — which is yesterday after publication and the day before until then. `data_date`, `month_start`, and `month_end` are exposed as entity attributes and say which.

Taking the zero rows at face value shipped, and cost three things every night from midnight to breakfast: "Yesterday's usage" and "Yesterday's cost" read 0.0, `unusual_usage` turned on (a 0 kWh day is 100% below typical), and the projected bill dropped about 10% because an empty day still counted as a day observed. Nothing in `_async_fetch_data` may be handed `yesterday` in place of `data_day`; `tests/test_features.py` asserts it on the source.

### Cost Modes

Read from `entry.options[CONF_COST_MODE]`, defaulting to `api_estimate`:

- `api_estimate` — `bill_forecast.derived_rate` (last bill charges / usage); falls back to the fixed rate if unavailable.
- `fixed` — one `$/kWh` rate.
- `time_of_use` — peak/off-peak rates with configurable peak start/end hours.
- `schedule_1` — full VA Schedule 1 tariff from `rates.py`; needs no user input.

`_calculate_cost()` prices a list of intervals (for sensors); `_calculate_interval_cost()` prices one interval (for statistics).

### External Statistics

Up to three external statistics per entry: `dominion_energy:{prefix}_energy_consumption` (kWh), `_energy_cost` (USD), and `_energy_generation` (kWh, only once the meter reports export). Inserted with `async_add_external_statistics` at hourly granularity aggregated from the 30-minute intervals.

`{prefix}` is resolved once in `_async_setup` and persisted under `CONF_STATISTIC_ID_PREFIX`: an entry that already has account-scoped statistics keeps them, otherwise the account-scoped prefix goes to a single claimant and siblings get `{account}_{meter}`. **Never re-derive this per cycle and never rename an existing prefix** — statistic IDs are how the Energy Dashboard finds history, and changing one orphans it.

Cost statistics are rebuilt when `CONF_COST_SIGNATURE` shows the cost-affecting options changed; the rebuild reseeds from the cumulative sum immediately *before* the rewritten window rather than from zero.

**Every chain is seeded from the rewrite window, never from its own last row.** `_update_statistics` picks the window to rewrite from the consumption stream and then reseeds consumption, cost and generation alike from `_get_sum_before(start_of_local_day(start_date))`, through one `seed()` closure. This is load-bearing:

- The chains are written by separate `async_add_external_statistics` calls and read back by separate queries, so an interrupted cycle — an unclean shutdown between two writes, a reload landing on a recovery cycle after an outage — can leave one chain ending a day later than another. Seeding a chain from its own end then adds the overlapping day on top of a sum that already contains it.
- The failure is invisible in the hourly rows. Every one of them stays individually correct; the whole duplicate lands in the cumulative sum at the *first hour* of the window, and only the Energy Dashboard's day totals (differences of cumulative sums) show it. **Shipped once**: 2026-08-15 recorded 90.25 kWh at $32.95 instead of $16.34 — 0.365 $/kWh against a sixty-day band of 0.174–0.185 — written when the API returned from an eight-hour outage and the integration was reloaded ninety seconds later.
- Seeding from `start_date` also cannot land mid-day. `_find_last_complete_day_stat()` accepts the first row at hour 22 *or later*, which on a day whose 23:00 row was written as a stale zero is the 22:00 row; seeding from there while rewriting from the next day drops 23:00 out of the running total. That is why the helper returns a date and nothing else.
- `_warn_if_chains_disagree()` logs when the chains do not end at the same hour. It heals nothing — the seeding rule already did — but it is the fingerprint of an interrupted write, and a bug report that names the cause is worth the one line.

**The tier position is seeded from the rewrite window too.** A tiered tariff prices a kWh by how many came before it in the billing period, and a statistics update is usually one day. `_async_write_statistics_window()` therefore asks `_async_period_usage_before(start_date)` — the difference of two cumulative sums on the consumption chain — and hands it to `aggregate_hourly()` as `initial_cumulative_kwh`. Left at its default of zero, every incremental update is priced in the first tier. **Shipped for months**: recorded cost was exactly linear in kWh at the under-800 rate on every daily-written day, however deep into the period (0.17827 $/kWh on 2026-08-15 and -18, against 0.18121 on the backfilled 08-08 before them). `SCHEDULE_1_PRICING_REVISION` is part of the cost signature so an upgrade re-prices recorded history once. The sensors get the same treatment by a different route: `_interval_costs()` prices the whole fetched window once and each slice sums its share, because pricing a day or a calendar month on its own starts its count from zero too.

### Reconciling Recorded Days

`_async_reconcile_statistics()` runs after every settled update, before the cost audit. It compares each recorded day's total (hourly `change` rows, bucketed in the interval data's own time zone) with the same day in the window just fetched, and rewrites from the first day `find_mismatched_days()` returns through `data_day`.

- **Why it exists.** The update path decides what to fetch from where the chain *ends*, so a day recorded short sits behind the end forever. 2026-11-01 (the DST fall-back day) first arrived as four real readings and 44 zeros, passed `filter_incomplete_days()` with exactly `MIN_NONZERO_INTERVALS`, and was recorded as 2.9 kWh. The API was reporting 44.7 by the 3rd; the statistics kept 2.9 for a month.
- **The cost audit cannot see it.** A day missing its usage is missing its cost in the same proportion, so its $/kWh is unremarkable.
- **It must not read back the window written in the same cycle.** `async_add_external_statistics` queues; the rows are not committed yet and would read as missing. `_written_from` marks that window and reconciliation stops short of it.
- **A day is rewritten once per run** (`_reconciled_days`). One that still differs afterwards is left alone rather than rewritten every cycle.
- **It returns False after queuing a rewrite**, which leaves the day uncached so the next cycle looks again.

`filter_incomplete_days()` also drops a day whose readings are followed by more than `MAX_TRAILING_ZERO_INTERVALS` (12) zero intervals, which is what that padded day looked like. Six hours rather than two so a household that imports nothing for an evening is not discarded; shorter gaps are left to the reconciliation a day later.

Sharp edges already handled — do not regress them:

- `_async_last_statistic()` asks for `state` by name. A statistic type that is not requested comes back absent, absent read as zero, and for a long time every up-to-date chain took the stale-zero branch on every restart.
- `_filter_incomplete_days()` drops days that are zero or barely populated, so partial days are not frozen into permanent zero statistics.
- `_deduplicate_hourly_by_utc()` merges local hours that collapse to the same UTC instant on DST changeover days. With `dompower` 0.4.1 it should have nothing to do — spring-forward now arrives as 46 correctly stamped intervals and fall-back as 48 — and it stays as the guard against a source that does it differently.
- `_find_last_complete_day_stat()` walks backwards past stale zero-value statistics written by older versions, and `_get_sum_before()` recovers the correct running sum when a day is re-processed.
- `_backfill_initiated` guards against a second backfill firing before the recorder has committed the first.

### Catching a Bad Cost Day

After every settled statistics update, `_async_audit_cost_statistics()` reads the last `COST_AUDIT_DAYS` (14) of day totals back out of the recorder — `statistics_during_period` with `types={"change"}`, which is the per-day difference the Energy Dashboard actually draws — and hands them to `find_cost_anomalies()`. Days whose implied $/kWh is off the window's median by more than `COST_ANOMALY_TOLERANCE` (1.5×) in *either* direction raise a `cost_anomaly` repair issue, cleared automatically once they no longer do.

Why the numbers are what they are:

- **1.5× catches a duplicate and ignores a tariff.** A duplicated day is exactly twice its own rate, which measured 1.98× the median in the real incident. Sixty days of Schedule 1 on a real meter spanned 0.174–0.185 $/kWh — a factor of 1.06. The threshold sits well clear of both.
- **Both directions.** High is a duplicated cost; low is a duplicated consumption day, or a chain reseeded from a sum that was too small. Neither is a billing fact.
- **The median, over ≥ 7 days, ignoring days under 1 kWh.** A fresh install is not evidence, and dividing a cost by a nearly-empty day measures rounding rather than the tariff.
- **The audit judges day totals, not the raw sums.** The entire fault class it exists for leaves every hourly value correct and corrupts only the joins between windows; auditing sums would miss all of it.

**The repair's wording is the point, not decoration.** A day at twice the going rate looks exactly like a billing error, and the reasonable response to a billing error is to phone the utility — about a number the utility never produced, cannot see, and cannot explain. The issue text says whose fault it is, that the bill is unaffected, and offers the fix. `tests/test_translations.py` fails if a registered service or a fixable issue loses its strings.

### Surviving a Bad API Day

The API is behind a WAF and has bad hours. A real one: from 00:33 to at least 02:31 every cycle re-authenticated successfully and then took HTTP 400 on *both* the bill forecast and the interval export; by 15:05 the same requests worked untouched. Nothing about the requests had changed.

`_async_update_data()` therefore catches `UpdateFailed` and falls back to the last good payload for `STALE_DATA_GRACE` (24 hours) instead of letting a refused poll take every entity unavailable. Four things about that are load-bearing:

1. **The grace window spans a full publication cycle.** The API publishes exactly one new day per day, so a payload under 24 hours old is as current as the source ever gets, and `data_date` says which day it belongs to. Anything shorter and one bad night still empties the sensors and stalls the Energy Dashboard.
2. **Only `UpdateFailed` is absorbed** — `tests/test_features.py` asserts it twice, once on the handler list and once by driving a `ConfigEntryAuthFailed` through a real cycle. It must pass straight through, or the "Reauthenticate" button never appears and the integration sits frozen on day-old numbers instead. It is also not counted as a degraded cycle: the failure counter is for an API that has stopped answering, not for credentials that need attention.
3. **Serving a stale payload must not re-stamp it.** `_serve_last_good_data()` returns the cached object untouched; only the success path calls `replace(data, last_success=dt_util.now())`. Stamping the served copy is the natural-looking mistake, and it would turn a 24-hour window into an unbounded one — each failed cycle handing back data marked fresh as of that failure, so the window measures the outage instead of the data's age and never closes.
4. **`last_successful_update` is the entity that tells the truth.** Since the other sensors keep reading through a failure, "the sensors have values" no longer proves the API is answering; this one stops advancing the moment cycles start failing. Diagnostics reports `consecutive_failures` alongside it.

Before this, the first failure raised, which took the entity unavailable *and* — when it happened during setup — left the entry retrying. A user reload landing on an in-flight retry cancels it (`Setup of config entry ... cancelled`), and Home Assistant schedules no further retry after a cancellation: the observed result was twelve hours with the integration entirely gone.

`describe_api_error()` carries the response body into the log, squashed onto one line, truncated, with the account and meter numbers masked. `str(ApiError)` is `"API error: 400"` and nothing more, which cannot distinguish an inverted date window from an unentitled account from a WAF block page — the incident above was undiagnosable for exactly that reason.

### Authentication and Reauth

- `TokenExpiredError` triggers `_async_attempt_reauth()`; only if that fails (or TFA is required) does the coordinator raise `ConfigEntryAuthFailed` and hand off to the reauth flow.
- `InvalidAuthError`, and `ApiError` with status 401/403, raise `ConfigEntryAuthFailed` directly.
- **`_async_attempt_reauth()` returns a `ReauthOutcome`, not a bool.** `ConfigEntryAuthFailed` bypasses `STALE_DATA_GRACE`, so raising it empties every entity at once and demands a two-factor round trip. That is right for `InvalidCredentialsError`/`TFARequiredError` (`NEEDS_USER`) and wrong for `CannotConnectError` (`UNREACHABLE`), which `_async_handle_token_expiry` turns into `UpdateFailed` so the grace window absorbs it. The tokens do not outlive the hour, so before this any WAN outage spanning one cycle ended with the integration demanding credentials that were never the problem. An unexpected exception is `UNREACHABLE` too: it says nothing about the credentials, and waiting out the grace window is the cheaper way to be wrong.
- Gigya cookies are stored so reauth can often skip TFA.
- **A reauth on most real fetches is normal, not a fault.** The cache skips whole cycles, so the tokens usually sit untouched for hours and have expired by the time the next real fetch comes round; `_async_attempt_reauth()` logs in again. What was measured on a live account: stored tokens were accepted 33, 42 and 49 minutes after a login and refused at 60 minutes 4 seconds, six polls out of six. Polls an hour apart therefore each cost a full login, which is why the interval is 50 minutes and why nothing is polled before `PUBLICATION_EARLIEST_HOUR` — the overnight polls were six or seven logins a night to be handed zeros. **The 50-minute interval is a hypothesis, not a result**: nobody has yet watched two real fetches 50 minutes apart. If each still logs `Refresh token expired, attempting auto-reauth`, the interval is not the lever. The reauth log line must not name the user; the username is an email address.

### External Dependencies

- **`dompower`**: Python library for the Dominion Energy API. **Installed from the fork at `negative-video/dompower`, not from PyPI** — see below. Keep it in sync with the API surface used here. Three things about 0.4.1 that the coordinator leans on: a 200 response it cannot use is an `ApiError` with **no** `status_code` (so it becomes `UpdateFailed` and the grace window covers it, where the `BadZipFile` it used to escape as covered nothing); every request is given up after 120 seconds as a `CannotConnectError`, a ceiling its author chose without timing the export, so a usage fetch that starts failing as "cannot connect" should be checked against that first; and it passes an unpublished day's zeros through untouched, which is why deciding what is published is this integration's job.
- `recorder` is a Home Assistant dependency (external statistics).

#### Installing the forked `dompower`

The PyPI name `dompower` belongs to upstream, so the fork ships from its own GitHub releases. **Three files name the release and must stay in step**: `manifest.json`, the `[tool.uv.sources]` entry in `pyproject.toml`, and mypy's `additional_dependencies` in `.pre-commit-config.yaml`. They deliberately reach it two different ways.

**Home Assistant installs the release wheel by URL**, written as a **bare URL with a `#dompower==X.Y.Z` fragment**. HA parses this field itself (`homeassistant/util/package.py: is_installed`) and decides from it whether to install anything at all. Written the ordinary PEP 508 way — `dompower @ https://...` — the string parses as a requirement with an *empty* version specifier, which any installed version satisfies, so an existing PyPI `dompower` is judged good enough and the fork never installs. The fragment form fails that parse deliberately, sending HA down the branch that reads the version out of the fragment. Hassfest also rejects a requirement containing a space, which is the other reason the `name @ url` form cannot go here.

The version in the fragment must match the version the wheel actually carries. Name a version the wheel does not have and HA either never installs it or reinstalls it on every restart; the fork's release workflow fails the release rather than publish a mismatch.

**Local work and CI clone the tag instead**, via `[tool.uv.sources]` and a `git+https://...@vX.Y.Z` entry in pre-commit. This is not a stylistic difference. GitHub answers release-asset downloads from Actions runners with an HTTP/2 `REFUSED_STREAM` often enough to fail a job outright — twice consecutively here, the second time after eight retries over 80 seconds, while `curl` fetched the same asset from a laptop without complaint. That status means the server hit `SETTINGS_MAX_CONCURRENT_STREAMS`; reqwest, which uv is built on, funnels one origin down a single reused HTTP/2 connection, and runner egress addresses are shared between concurrent jobs, so the pressure is not all ours to reduce. Retrying into it only fails more slowly, which is why `UV_HTTP_RETRIES` was tried and abandoned.

Both paths land on the same code, and the tag is what guarantees it: the release workflow builds the wheel from the tagged commit, and `uv.lock` pins the commit the tag resolves to. Verified for v0.3.0 and again for v0.4.0 — all nine files in the release wheel are byte-identical to the git-installed copies.

**A change in the `dompower` working tree does not reach either path until it is tagged and released.** For local work against an unreleased library, install it over the top after syncing:

```bash
uv sync --frozen --extra dev --extra test-ha --python 3.14
uv pip install -e ../dompower
```

### Services

`dominion_energy.rebuild_cost_statistics` recomputes recorded cost history from the meter's own interval data, over the window the API still serves. It is where both the `cost_anomaly` repair flow and the service land, and it exists because the alternative — Developer Tools → Statistics, or a `recorder/adjust_sum_statistics` WebSocket call — is well past what most people installing a HACS integration will attempt. Consumption is left alone; only the pricing built on top of it is recalculated.

`dominion_energy.import_green_button` (see `services.yaml`) imports Green Button XML as statistics history, extending the Energy Dashboard past the API's ~68 day ceiling to roughly 13 months. It writes into the same statistic IDs and recomputes the whole cumulative sum chain, so the series stays continuous. Adding a service means adding its strings to **both** `strings.json` and `translations/en.json` under `services:`.

## Development Notes

### Home Assistant Integration Patterns Used

- `ConfigEntry.runtime_data` holds the coordinator; type alias `type DominionEnergyConfigEntry = ConfigEntry[DominionEnergyCoordinator]` (PEP 695, needs Python 3.12+).
- Platforms are `binary_sensor` and `sensor`, forwarded from `PLATFORMS` in `__init__.py`.
- Config entry unique ID is `f"{account_number}_{meter_device_id}"` so several meters on one account can each be added. `ConfigFlow.VERSION = 2`; the v1 → v2 unique ID migration lives in `__init__.py`.
- Token persistence via `hass.config_entries.async_update_entry()` inside the client callback.
- `ConfigEntryAuthFailed` triggers the reauth flow.
- Minimum Home Assistant version is **2025.11.0**, set in `hacs.json`. Driven by `StatisticMetaData["unit_class"]` (added in 2025.11) and `StatisticMeanType` (added in 2025.4). Bump it if you adopt newer core APIs.

### Testing

`pytest` (see `[tool.pytest.ini_options]` in `pyproject.toml`); run with `python3 -m pytest tests/ -q`. Tests are plain stdlib pytest and deliberately avoid importing `homeassistant`, so they run without a HA checkout.

- `tests/test_rates.py` — Schedule 1 tariff math and the effective-dated schedule registry. The engine tests pin `get_schedule_for_date(date(2026, 1, 1))` on purpose: their expected values come from that worksheet, so they are regression tests of the calculation, not of current rates.
- `tests/test_usage.py` — the pure helpers in `usage.py`, including the DST and billing-period regressions, `find_cost_anomalies()` against the real August 2026 day totals, and the three regressions found on a live recorder in November 2026: the padded day (`filter_incomplete_days`, `latest_published_day`), the tier position (`with_period_cumulative`), and `find_mismatched_days()` against the real 2026-11-01 figures. The fall-back day has 48 intervals like any other — the export has one column for the hour that happens twice — so its fixtures are built like an ordinary day's.
- `tests/test_features.py` — projection math, rate-drift comparison, generation aggregation, statistic-ID resolution, and the transient-failure policy. That last part is tested three ways: the pure helpers (`describe_api_error`, `stale_data_is_serviceable`) directly, the handler list by parsing `_async_update_data`, and the update cycle itself by borrowing `_async_update_data` and `_serve_last_good_data` off the real class onto `_StandInCoordinator` — a plain object with a `data` attribute, a failure counter and a scripted `_async_fetch_data`, which is all those two methods touch. They are driven with `asyncio.run()` from synchronous tests because the fast gate has no asyncio plugin, where an `async def test_` is skipped rather than failed. The same borrowing trick covers `_async_handle_token_expiry` (`_StandInExpiry`), which is how the connectivity-versus-rejection distinction is tested without a Gigya endpoint. The chain-seeding rule, the tier-position seed, and the rule that `_async_fetch_data` works from `data_day` rather than `yesterday` are asserted on the source, since those methods need a live recorder to run. `fetch_can_wait()` is pure and tested directly.
- `tests/test_sensor.py` — translation-key coverage in both directions, entity naming, device/state class legality, and the conditional-group gating.
- `tests/test_binary_sensor.py` — the same contract for the binary sensor platform, plus that "off" and "unknown" stay distinguishable.
- `tests/test_entity.py` — the unique-ID and device-identifier schemes, and that no platform reimplements either. Treat this the way `test_diagnostics.py` is treated: a regression here silently discards every user's recorded history.
- `tests/test_insights.py` — the derived metrics. Loads `insights.py` and `usage.py` into a private synthetic package so their relative imports resolve without executing the integration's `__init__.py`.
- `tests/astkit.py` — not a test module; the shared `ast` plumbing the source-inspecting tests use.
- `tests/test_diagnostics.py` — redaction. Treat this as security-relevant: it asserts no fake credential appears anywhere in the output.
- `tests/test_translations.py` — `translations/en.json` exists, matches `strings.json`, and covers every step, error, and abort reason parsed out of `config_flow.py`, plus every service registered in `__init__.py` (name, description, `services.yaml` block, per-field strings) and every `translation_key` passed to `async_create_issue` (title, description, and a `fix_flow` step for the fixable ones).
- `tests/test_green_button.py` — ESPI parsing and the timestamp realignment. Fixtures are generated in-process and reproduce Dominion's fixed-offset defect deliberately; a real export embeds an account number and a full hourly record of household occupancy and **must never enter the repository** (`.gitignore` covers `GreenButton*.xml`).

Two CI test jobs: `test` (Python 3.12/3.13, `dev` extra only) enforces that the suite stays runnable without Home Assistant, and `test-ha` (Python 3.14, `test-ha` extra) runs it against the pinned HA release. `pytest-homeassistant-custom-component` pins one exact HA version and needs Python >= 3.14.2, which is why it is an optional extra rather than a base dependency. Keep new tests importable without `homeassistant` — files that need it follow the loader pattern in `test_diagnostics.py`.

Not covered by tests: coordinator orchestration that genuinely needs a `hass` object (statistic-prefix resolution against a live recorder, backfill branch selection, the recorder reads in `_async_reconcile_statistics` and `_async_period_usage_before`, the entity-registry probe in `entity.py`, and the recorder read in `_async_hvac_windows`), and the config flow state machine. Verifying those needs a real HA instance and a mocked `DompowerClient`.

Lint and format run over `custom_components/` **and** `tests/`, with Ruff pinned in both CI and pre-commit — keep those two versions in sync. `[tool.ruff.lint.isort]` in `pyproject.toml` mirrors Home Assistant's import convention; without it Ruff's defaults reorder imports away from the style used throughout this integration.

### HACS Distribution

- `hacs.json` holds HACS metadata, including the minimum Home Assistant version.
- `manifest.json` carries the integration version and the `dompower` requirement URL.
- **A release is a pushed tag.** `.github/workflows/release.yml` runs on `v*` tags, refuses a tag that disagrees with `manifest.json`, and publishes the GitHub release with the annotated tag's message as its notes. HACS installs this repo from releases, not from the branch, so an unreleased commit never reaches an install. `/release` (`.claude/skills/release/SKILL.md`) runs the whole path: validate, bump, tag, then install on the live Home Assistant through its MCP tools, restart, and check that it loaded. Its validation imports every module against real Home Assistant, which the test suite does not: `sensor.py`, `entity.py` and `config_flow.py` are only ever read with `ast`.
- This repo is a fork of `YeomansIII/ha-dominion-energy`, whose most recent commit is from August 2026 (four commits this fork does not have: a brand icon and lint fixes). The fork's own URLs are what `manifest.json`, `README.md` and the badges point at, so the release badge reads this fork's version and bug reports reach the code that has them. Keep the upstream coding style — a change written in it is still one an upstream maintainer could take.
- The README's *What this fork adds* section carries numbers (commits ahead, test count, source size, sensor count). They were measured, not estimated. Re-measure before editing them rather than adjusting them by feel; `git rev-list --count upstream/main..main` against a clone of upstream is how the first one was taken.
