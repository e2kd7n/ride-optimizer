# Explore routing benchmark

A regression benchmark for Explore's route planning (#644, epic #643). Run it before and after
**any** change to Explore routing (`static/js/explore.js` `refineRoute`, `static/js/explore-refine.js`,
`static/js/exploration-worker.js`, or the `/api/exploration/route` backend), and put both tables
in the commit or PR. It is the same idea as [scripts/matching_benchmark/](../matching_benchmark/).

Each run plans fixed scenarios on the rider's **real coverage** and **real water**, with **real
ORS routes** through the live app, then measures the routes independently of the planner.

## Run

```bash
# 1. Tunnel to the Pi app (separate shell; leave it running, kill it when done)
ssh -N -L 18083:127.0.0.1:18083 admin@pi4

# 2. All scenarios against this checkout's static/js
node scripts/explore_benchmark/run.js

# Before/after in one run: the "before" files come from a git ref (via git show)
node scripts/explore_benchmark/run.js --before-ref origin/main

# Or against a saved result, or two saved results offline (no app, no ORS calls)
node scripts/explore_benchmark/run.js --compare data/cache/explore_benchmark/7445dcb.json
node scripts/explore_benchmark/run.js --diff before.json after.json
```

| Option | Default | Effect |
|---|---|---|
| `--code DIR` | `static/js` | Code under test: a folder holding `exploration-worker.js`, `explore.js` and `explore-refine.js`. |
| `--label NAME` | git short sha of `--code` (`-dirty` if those files changed) | Name of the saved result. |
| `--before DIR` / `--before-ref REF` | none | Also run a "before" side and print a before/after table. |
| `--compare FILE` | none | Compare this run against a saved result. |
| `--diff A B` | none | Only compare two saved results. |
| `--scenario a,b` | all | Run only these scenarios. `--list` shows them. |
| `--scenarios-file F` | none | Replace the built-in scenarios (same shape as [scenarios.js](scenarios.js)). |
| `--planner NAME` | `ors` | Planner to run (see [Planners](#planners)). |
| `--refine-opts JSON` | none | Extra `refineRoute` options, e.g. `'{"callBudget":1000}'`. |
| `--base URL` | `$E2E_BASE` or `http://127.0.0.1:18083/api` | App API base. |
| `--routes-per-min N` | 30 | Client-side pace for route calls (the Pi allows `exploration.rate_limit_route`, 40/min). |
| `--out DIR` | `data/cache/explore_benchmark/` (gitignored) | Where `<label>.json` (metrics) and `<label>.routes.json` (route polylines + refine stats) go. |

**Cost.** Each scenario makes 10–16 ORS calls (`refineRoute`'s per-plot budget is 16), about 70
for a full side. Calls are paced to 30/min and a 429 waits and retries, so a full side takes
2–3 minutes. The backend memoizes identical route requests, so re-running unchanged code is
cheaper for ORS (not for the app's rate limit). Don't loop it.

**Determinism.** With the same code and the same coverage, results are identical run to run
(checked on all five scenarios). Coverage changes whenever the rider uploads rides, so compare
before/after from the **same run** (`--before-ref`) or the same day; old baselines drift.

## Scenarios

North-side Chicago and the north suburbs, zoom 17 (squadratinhos), "Fill gaps" unless noted.
Start points are deliberately coarse (two decimals, ~1 km) and are not the rider's home; keep
new scenarios that way (CLAUDE.md "Privacy").

| Name | What it covers |
|---|---|
| `drawn-box` | Edgewater loop into a drawn box over Skokie / Lincolnwood / West Ridge, 40 mi: the 2026-11-08 reference scenario. |
| `home-loop` | Edgewater loop with no drawn area (coverage = map viewport): dense, mostly-claimed ground. |
| `frontier` | Edgewater loop in Frontier mode over a wide viewport, 30 mi. |
| `ptp` | Wild point-to-point across West Ridge / Lincolnwood in a drawn area, 35 mi. |
| `lake-cook` | The rider's own example (confirmed 2026-12-11), 10 mi loop: just north of Lake–Cook Rd at Hastings Ave, the Stonegate Dr / Timber Hill streets reach Marion Ave only through a short footway, [OSM way 276426445](https://www.openstreetmap.org/way/276426445) (`highway=footway`, no bicycle tag), so ORS goes around via Green Bay Rd. The private path and steps beside it (ways 1187674063, 1187674059) must not be used. Once the own router has walk connections (M3+), check that its route takes that footway; the results JSON doesn't store geometry yet, so add a via-check then. |

Water comes from the app's own `/api/exploration/roadless-tiles` (the same lookup the Explore
page uses). Water for a cold area downloads in the background, so an incomplete lookup is
retried a few times; a scenario whose water still failed is flagged `! water lookup failed`.

## What it measures

The planner under test only produces a route. Metrics are computed by [lib/metrics.js](lib/metrics.js)
with **this checkout's** `explore-refine.js` tile math as the yardstick, so both sides of a
before/after are measured the same way.

| Column | Meaning |
|---|---|
| `km` | Route length (from the router). |
| `tiles`, `t/km` | New (unvisited, non-water) z17 tiles the route crosses, and per km. Higher is better. |
| `turns`, `turn/km`, `U` | Heading changes of ≥ 60° (U-turns ≥ 150°) on the route resampled to 25 m. Lower is better. |
| `spurs`, `wasted`, `w.km` | Outermost out-and-back stubs/lollipops (`findSpurs`); "wasted" ones claim no tile the rest of the route doesn't, and their km. |
| `left` | **Independent cluster-rule check**: unclaimed tiles edge-adjacent to the route that are part of a cluster, inside the horizon and not water. It can't see road reachability, so it's an upper bound; compare with `unreach`. |
| `unreach` | Cluster tiles the planner's sweep found unreachable (`stats.sweepUnreachable`). |
| `capped` | The sweep stopped at its 1.25× distance cap (`sweepOverBudget`), so leftovers past it are allowed by the cluster rule. |
| `walk m` | Walk-the-bike metres, for planners that report them (the local planner); `-` for ORS. |
| `calls` | Router calls the plan made. `call budget hit` in the flags column means `refineRoute` ran out of its per-plot budget. |
| `s` | Wall time of the plan, **including** pacing and rate-limit waits — noisy, don't compare it. |

In a before/after table each scenario gets a Δ row; `✓`/`✗` mark a better/worse change on
metrics with a direction. A `!` in the flags column (failed route call, failed water lookup,
planner error) means the row isn't trustworthy: re-run it.

## Planners

A planner turns a scenario and its coverage into a route; every planner returns the same shape
(contract at the top of [planners/ors.js](planners/ors.js)), so the same scenarios run on any of them.

- `ors` (default): today's pipeline, Phase 1 (`exploration-worker.js` `optimize`) plus Phase 2
  (`explore.js` `refineRoute`), loaded from the code directory into a Node `vm` with the DOM stubbed.
- `local`: the own router's browser planner (#648/#650). Add `planners/local.js` and register it
  in [planners/index.js](planners/index.js). Merge gate (own-router §6): it must meet the §2 goals
  on every scenario before it becomes the default.

## Baseline

Code 7445dcb (current `main`) on the Pi's coverage of 2026-12-11, real water. Two full runs gave
identical numbers.

| Scenario | km | tiles | t/km | turns | U | spurs | wasted (km) | left | unreach | capped | calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| drawn-box | 78.0 | 101 | 1.30 | 206 | 12 | 26 | 6 (0.7) | 15 | 3 | y | 16 |
| home-loop | 47.8 | 61 | 1.28 | 116 | 4 | 12 | 4 (0.4) | 12 | 3 | y | 16 |
| frontier | 60.3 | 105 | 1.74 | 119 | 5 | 16 | 4 (0.5) | 58 | 0 | y | 12 |
| ptp | 66.9 | 80 | 1.20 | 155 | 7 | 15 | 1 (0.1) | 15 | 3 | y | 16, budget hit |
| lake-cook | 18.5 | 19 | 1.02 | 40 | 6 | 7 | 0 (0.0) | 5 | 0 | y | 12 |

**History of the `drawn-box` scenario:**

| Code | Coverage | km | tiles | turns | U | left |
|---|---|---|---|---|---|---|
| 90a6974 (deployed 2026-11-08) | Nov 8, shoreline approximation | 98.2 | 109 | 278 | 27 | 11 |
| 931e4b2 (pigtail cut) | Nov 8, shoreline approximation | 87.3 | 109 | 228 | 16 | 10 |
| 931e4b2 | Dec 11, real water | 83.1 | 105 | 222 | 15 | 11 |
| 7445dcb | Dec 11, real water | 78.0 | 101 | 206 | 12 | 15 |

Most of the gap between the November reference and today is new rides, not code (931e4b2 on
today's coverage). Since then the cluster sweep's distance cap and the leftover-distance changes
shortened the route by about 5 km for 4 fewer tiles, with fewer turns and U-turns.

The 16-call per-plot ORS budget (#675) doesn't bind on `drawn-box` (an unlimited budget makes the
same 16 calls and the same route). It binds on `ptp`: with `--refine-opts '{"callBudget":1000}'`
that scenario makes 18 calls and gets 69.8 km, 85 tiles (+5), 170 turns (+15), 8 U-turns.

The real water lookup gives the same `drawn-box` result as the old hand-drawn shoreline did.
