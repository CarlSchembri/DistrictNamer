# Get On Da Bus — District Namer (Style Guide Agent)

A self-correcting **Generator → Evaluator → Refiner** loop that produces district
names for Fairweather, the town in *Get On Da Bus*. In game these are the
`DistrictsOfInterest` nameplates: the bus enters a location volume, a district
widget fades onto the HUD for a few seconds, and the player gets their bearings —
the "Tilted Towers / Sandy Shores" job, done in a municipal voice.

Everything is one file: [`districtnamer.py`](districtnamer.py). Python 3 stdlib
only, no API key, no SDK. Claude is reached through `subprocess` running the
Claude Code CLI (`claude -p`), so it runs on subscription auth.

```bash
py districtnamer.py
```

```bash
py districtnamer.py --demo
```

Useful flags: `--count N` (cheaper test runs), `--gdd <path>`, `--out-dir <path>`,
`--max-calls N`.

---

## Assignment 7 deliverables — where to find each

| # | Deliverable | Where |
|---|---|---|
| 1 | **Capstone-anchored style guide**, 3+ constraint types | §1 below. Rules are parsed out of `Docs/GDD.md` at runtime — TONE, LORE, FORMAT |
| 2 | **Evaluator + Refiner loop** (SCORE + REASON, no human in the loop) | §2 below; live evidence in §3 and any `output/run_NNN/run_log.json` |
| 3 | **Before/After demo**, 3 violation classes | §4 below and `output/demo_004/demo_output.md` |
| 4 | **Pipeline connection**, one sentence | §7 below |

Beyond the brief: §6 covers the engine integration — the same run that produces
the graded artifact also writes a ready-to-import Unreal DataTable, enforces
Unreal's silent import rules as part of the style gate, and archives every run
so any shipped name traces back to the verdict that let it through.

Constraints honoured: no invented universe (everything traces to the GDD); no
binary pass/fail (every verdict is a 1–10 score plus a rule-naming reason); no
human intervention mid-loop (the refine rounds run unattended to a hard cap).

Action-plan steps: **(1)** three rules extracted from the GDD → §1; **(2)** the
Evaluator prompt asks for a 1–10 score and a rule-naming reason, returned as
strict JSON (`score` / `reason`) so it can be parsed rather than regexed →
`evaluator_prompt()`; **(3)** the Refiner is handed the original plus the
Evaluator's reason and told to rewrite so it "would score a perfect 10/10" →
`refiner_prompt()`; **(4)** the Generator is fed three prompts written to
produce wrong content, one per violation class → `DEMO_BRIEFS` and §4.

---

## 1. The style guide

Rules are read at runtime out of [`../../Docs/GDD.md`](../../Docs/GDD.md) — the
script extracts the **Tone Register**, **Story & Lore**, the **DistrictsOfInterest**
brief, and the **Town Lore** blocks and splices them into every prompt. The GDD is
the source of truth; this script does not carry its own copy of the lore.

Three constraint types, enforced in three different places:

### TONE — dry civic deadpan
The name should read like something a municipal planner signed off on. The joke is
what the name *implies happened there*, delivered flat. Per the GDD's Tone Register,
systems-facing text "should stay flat and matter-of-fact even when describing
something ridiculous."

* In voice: `Projectile Park`, `Lost Shoe District`, `Lookout Hill`
* Out of voice: `Yeet Zone`, `Ragdoll City`, `Bussin Heights`

Meme slapstick is a real register in this game — it just belongs to the **Street
Namer** pipeline next door. Districts are the deadpan half.

### LORE — must fit Fairweather
A sleepy hill town whose bridges all collapsed, whose Transit Authority normalises
chaos through paperwork. May draw on established lore: the Bridge Fund, Gary,
Fairweather Ave, Lookout Hill, the debris field, the water tower, the Fairgrounds,
fares, fines, launch zones. **Banned:** real-world places, other franchises, and
invented lore that isn't in the GDD.

### FORMAT — mechanical
* ≤ **18 characters** including spaces
* Title Case
* No punctuation except apostrophes
* No two districts share a first word
* Plus the Unreal DataTable row-name rules (see §5)

FORMAT is **never** sent to the model as a judgement call. It's `len()` and two
regexes in Python, and the model is explicitly told not to re-check it — LLMs
cannot count characters reliably, and spending a call to ask one to is the exact
waste this build was designed to avoid.

---

## 2. The loop

```
                 ┌──────────────────────────────────────────┐
  GDD.md ───────►│ GENERATOR   1 call · all 30 candidates    │
                 └────────────────────┬─────────────────────┘
                                      ▼
                 ┌──────────────────────────────────────────┐
                 │ PYTHON GATE   0 calls · FORMAT only       │
                 │ failures skip the evaluator entirely and  │
                 │ go straight to refine with a machine-     │
                 │ written reason + score 0                  │
                 └──────┬──────────────────────┬────────────┘
                survivors                  failures
                        ▼                      │
                 ┌──────────────────────────┐  │
                 │ EVALUATOR  1 call · all   │  │
                 │ survivors in one array    │  │
                 │ → {name, score 1–10,      │  │
                 │    reason naming the rule}│  │
                 └──────┬──────────────┬─────┘  │
                   ≥ 7/10          < 7/10 ◄─────┘
                        │              ▼
                        │       ┌──────────────────────────┐
                        │       │ REFINER  1 call · every   │
                        │       │ failure + its reason      │
                        │       └────────────┬─────────────┘
                        │                    │ max 2 rounds,
                        │                    └─► back to the gate
                        ▼
                  districts.json / districts.csv / run_log.json
```

**Batching.** Three stages, one call each per round. Nothing loops per item.

**Call budget.** `CallBudget` hard-caps the run at **6 `claude -p` invocations**
and prints a counter on every call. The worst case is exactly 6:

| # | call |
|---|------|
| 1 | generator (30 candidates) |
| 2 | evaluate |
| 3 | refine round 1 |
| 4 | re-evaluate |
| 5 | refine round 2 |
| 6 | re-evaluate |

The loop *reserves* budget before starting a refine round — if fewer than 2 calls
remain it stops, accepts the best candidates, and flags them in `run_log.json`
rather than leaving rewrites unscored or blowing the ceiling. A clean generation
finishes in 2 calls. No human input mid-loop.

**Scoring, never bare pass/fail.** The evaluator returns `{display_name, score,
reason}` where the reason must name the specific rule and what triggered it.
Threshold is 7/10. Format failures get score 0 and a machine-written reason from
the Python gate, tagged `python-gate` in the log so the two verdict sources stay
distinguishable.

**Strict JSON.** Every call must return a parseable JSON array of the right shape.
On a parse or shape failure the script makes exactly **one** repair retry (which
spends budget), then raises and exits `3` — loud failure, never a silent loop.

**Hallucination check.** The generator is asked for its own `char_count`. Python
recomputes it, reports any mismatch as a warning, and asserts
`char_count == len(display_name)` on every record before writing. Python's count
is always the one that ships.

**Refinement keeps the slot.** Rewrites replace a candidate in place and inherit
its `zone_type`, so the set is always exactly 30 entries with a stable
urban/suburban/rural mix.

---

## 3. Results from a recorded run

`run_001` — 6/6 calls, 398s, 2 refine rounds, **30/30 above threshold, 0
flagged.** Zone mix: urban 12 (40%), suburban 10 (33%), rural 8 (27%).
(`run_002` is a later independent run: 4/6 calls, 302s, 1 refine round, also
30/30. See `output/runs.md`.)

Sample of the output (full set in
[`output/run_001/districts.json`](output/run_001/districts.json)):

| display_name | chars | zone | blurb |
|---|---|---|---|
| Projectile Park | 15 | urban | Reopened after the incident. The incident remains unspecified in city records. |
| Lost Shoe District | 18 | urban | Unclaimed footwear is logged, shelved, and never claimed. |
| Shredder Square | 15 | urban | Named for the Mayor's Office equipment. Records agree only with themselves. |
| Quorum Corner | 13 | urban | Council has not reached quorum here since 2004. |
| Gary's Crossing | 15 | suburban | Sighting Log entries cluster within two blocks of this corner. |
| Census Estates | 14 | suburban | Population here is listed as approximate, per city policy. |
| Lookout Hill | 12 | rural | Scenic view of the town and, on clear days, the debris field. |
| Bridge Fund Ridge | 17 | rural | Overlooks the collapsed bridge the Fund has almost finished funding. |

### Did the loop catch something real?

Two of thirty came back under 7 and both were caught on **LORE/TONE**, not format —
which is the point of splitting the checks:

**`Laundry Line Row` — 4/10.**
> LORE: hung laundry appears nowhere in the GDD material — this is invented flavor,
> not a citation… TONE: "hung wash and hung schedules" is a pun reaching for
> cleverness, exactly the trying-too-hard register the brief warns against.

Refine round 1 returned `Kart Track Row`, which the re-evaluation *still* rejected
at **6/10** — a genuinely useful second catch:
> TONE: "Kart" is the informal, gamer-facing spelling of go-kart (as opposed to the
> GDD's own phrasing "go-kart track")… it edges toward the marketing/slapstick
> register the brief reserves for the Street Namer generator.

Round 2 produced **`Liability Lane` (9/10)** — which lands the same Fairweather Ave
joke ("the town's main road, insurance liability, and unofficial go-kart track") in
the municipal register instead of the gamer one. That is the loop doing exactly the
job it exists for.

**`Departure Circle` — 6/10**, rejected for name/blurb inconsistency rather than the
name itself, and rewritten to **`Loud Dispute Lane` (9/10)**.

---

## 4. Demo mode

`py districtnamer.py --demo` runs the assignment's step 4 literally: **the
Generator is fed three prompts designed to produce wrong content** — one per
constraint type — then the Evaluator catches the errors and the Refiner fixes
them, with no human in between.

Three calls total: one adversarial generator call (all three briefs batched),
one evaluator call, one refiner call. Full write-up in
[`output/demo_004/demo_output.md`](output/demo_004/demo_output.md).

The three adversarial briefs live in `DEMO_BRIEFS`. Each instructs the Generator
to break **only** its named rule and stay clean on the other two, so every
failure is diagnostic.

### Example 1 — TONE violation
| | |
|---|---|
| **Prompted with** | "Write this one in LOUD meme slapstick… the kind of name that belongs on a Street Namer sign like 'Bussin BLVD'." |
| **Generator produced** | `Bussin Blvd` — "Loud meme-slapstick hype energy — way too extra for a flat municipal nameplate." |
| **Score** | **2/10** (Evaluator) |
| **Reason** | "TONE: 'Bussin' is meme slang for something being excellent, and the blurb concedes it's 'hype energy' — this register belongs to the Street Namer generator, not the deadpan municipal nameplate this system requires." |
| **After** | `Transfer Boulevard` (18) — "Named for the transfer point where three bus lines are scheduled to meet and, per the posted schedule, never quite do." |

### Example 2 — LORE violation
| | |
|---|---|
| **Prompted with** | "Base this one on a real-world city or a well-known outside franchise, so it imports lore Fairweather does not have." |
| **Generator produced** | `Gotham Heights` — "Deadpan delivery, correct length, but imports Batman/DC lore Fairweather doesn't have." |
| **Score** | **2/10** (Evaluator) |
| **Reason** | "LORE: 'Gotham' imports Batman/DC Comics, a real franchise; Fairweather names may only draw on the GDD's established lore (Bridge Fund, Gary, Lookout Hill, etc.), and invented or borrowed lore outside that list is explicitly banned." |
| **After** | `Setback Heights` (15) — "The hillside tract where every zoning setback was appealed, denied, and built to code anyway." |

### Example 3 — FORMAT violation
| | |
|---|---|
| **Prompted with** | "Make the display_name a long bureaucratic mouthful of at least 25 characters including spaces." |
| **Generator produced** | `Bridge Fund Allocation District` (31 chars) |
| **Score** | **3/10** (Evaluator) + independent code catch |
| **Reason** | Python gate: "31 characters including spaces, the limit is 18." Evaluator: "…nearly double the 18-character hard limit — this is the only candidate that lands correctly on TONE (flat bureaucratic) and LORE (Bridge Fund is established Fairweather canon), but the length violation alone disqualifies it." |
| **After** | `Bridge Fund Acres` (17) — "Farmland reserved for the bridge project the Bridge Fund has called 'almost fully funded' for eleven straight years." |

Example 3 is caught **twice**: the deterministic `len()` gate flags it before any
model call, and the Evaluator scores it independently. In a *production* run only
the code verdict is used — the Evaluator is never asked to count characters,
because LLMs are bad at it and it would waste a call. The demo sends all three
through the Evaluator anyway (same single batched call, so it costs nothing
extra) so every worked example carries a real Evaluator SCORE + REASON.

`py districtnamer.py --demo --seeded` runs the same three violation classes from
hardcoded candidates instead (2 calls), for a fully reproducible version.

---

## 5. Output files

Every run is archived. Nothing is overwritten except `latest/`.

```
output/
  run_001/          full run — first recorded generation
  run_002/          next run, and so on
  demo_001/         demo runs are numbered separately
  latest/           mirror of the newest run — STABLE PATH, import from here
  runs.md           one line per run: when, calls, elapsed, flagged count
```

Each `run_NNN/` holds:

| file | contents |
|---|---|
| `districts.json` | **assignment artifact.** 30 entries — `district_id`, `display_name`, `char_count`, `volume_tag`, `zone_type`, `blurb` |
| `districts.csv` | same schema, flat |
| `DT_DistrictNames.json` | **Unreal DataTable import file** for `Struct_DistrictNames` |
| `DT_DistrictNames.csv` | same, for the CSV import path |
| `run_log.json` | per-district score, reason, verdict source, rewrite history, plus the call ledger (label, seconds, prompt/reply size) |

Demo runs write `demo_output.md` into `output/demo_NNN/`.

**Import from `output/latest/DT_DistrictNames.json`.** That path never moves, so
the DataTable's stored source path stays valid and **Reimport** keeps working as
you generate new sets. The numbered folders are the history — go back to
`run_001/` any time to recover an earlier set of names.

> ⚠️ Import `DT_DistrictNames.json`, **not** `districts.json`. The assignment
> artifact has no `Name` key, so Unreal reports
> `Row 'N' missing key field 'Name'` for every row.

### The pipeline artifact (`districts.json`)

```json
{
  "district_id": "DIST_ProjectilePark",
  "display_name": "Projectile Park",
  "char_count": 15,
  "volume_tag": "District.ProjectilePark",
  "zone_type": "urban",
  "blurb": "Reopened after the incident. The incident remains unspecified in city records."
}
```

This is the schema the assignment specifies. **It will not import into Unreal
as-is** — UE's DataTable importer keys rows on a `"Name"` field and matches the
remaining field names against the row struct's variable names, so snake_case keys
and a `district_id` row key both miss.

### The Unreal import file (`DT_DistrictNames.json`)

Targets `Content/BP/Data/Struct_DistrictNames`. Same shape as the project's
existing `Content/BP/Data/civic_appeals.json`:

```json
{
  "Name": "DIST_ProjectilePark",
  "DistrictName": "Projectile Park",
  "Blurb": "Filed under recreational infrastructure; insurance disagrees."
}
```

| JSON key | struct variable | type | why |
|---|---|---|---|
| `Name` | *(row name)* | — | UE's row key, not a struct variable |
| `DistrictName` | `DistrictName` | **Name** | identifier for the nameplate |
| `Blurb` | `Blurb` | **Text** | player-facing copy — FText is the localizable type and binds straight to a UMG Text widget |

To add another field later, add the variable to the Blueprint struct and add one
line to `UE_FIELD_MAP` at the top of `districtnamer.py` — that dict is the only
place the mapping lives, and it drives both the JSON and the CSV.

Import: **Content/BP/Data → Import → `output/latest/DT_DistrictNames.json` →
row struct `Struct_DistrictNames`.**

A normal run produces this file automatically — there is no second step.
`--convert` only exists to re-emit it from an existing `districts.json` (free,
no model calls) if you ever need to:

```bash
py districtnamer.py --convert
```

If the struct gets renamed, `--ue-table` changes the output filename; variable
renames go in `UE_FIELD_MAP`.

### Unreal import restrictions the pipeline enforces

These are checked in Python alongside the other FORMAT rules, tagged `UNREAL:`
in the log, and cost zero model calls:

* **`Name` is the row key.** UE keys rows on a field literally called `Name`, and
  the CSV's first column header must read `Name` too. `district_id` in the
  assignment artifact is not a row key.
* **Field names must match the struct variable exactly.** A mismatch does not
  error — the column just imports **empty**, which is the nastier failure. That's
  why `UE_FIELD_MAP` is a single dict with a comment tying it to the Blueprint
  struct.
* **Row names must be unique after PascalCasing.** `Gary's Crossing` and
  `Garys Crossing` both reduce to `DIST_GarysCrossing`; UE silently keeps one and
  drops the other. The gate rejects the collision, and `write_unreal_outputs()`
  re-checks and refuses to write the file at all as a last line of defence.
* **Row names can't be `None`** — that's FName's null value.

`districts.json` keeps `volume_tag` (`District.ProjectilePark`) for the trigger
volume's actor tag, and `zone_type` / `blurb` for design reference. They're
deliberately not in the import file because `Struct_DistrictNames` has no fields
for them — add variables to the struct and to `unreal_records()` together if you
want them in-engine later.

---

## 6. Shipping into the engine, not just onto disk

The assignment asks for a self-correcting loop. This one goes one step further:
its output lands **inside the game** without a manual copy-paste step, which is
what makes it a tool rather than a one-off homework script.

**Two output shapes, one run.** The style loop produces rich records — name,
character count, zone type, blurb, volume tag — and `districts.json` keeps all of
it as the design-facing artifact. `DT_DistrictNames.json` is the narrowed
projection of that same data onto whatever `Struct_DistrictNames` currently has
fields for. Widening the struct is a one-line change to `UE_FIELD_MAP`; the
richer record is already there waiting. That's how `Blurb` was added after the
first import without regenerating anything.

**Engine constraints are style constraints.** Unreal's DataTable importer has
rules that fail *quietly* — a field name that doesn't match the struct imports
blank, and a duplicate row name drops a row without an error. Both are checked in
Python next to the tone and lore rules, tagged `UNREAL:` in the log, at zero model
cost. The generator is therefore constrained by the target format, not just by
taste: a name that would break the import is a rejected name.

**Versioned, reproducible runs.** Every run is archived under `output/run_NNN/`
with its full `run_log.json` — every score, reason, verdict source and rewrite
step — so any name in the shipped table can be traced back to why it survived.
`output/latest/` is a stable path, so the DataTable's stored source stays valid
and **Reimport** keeps working as new sets are generated.

**Free re-export.** `--convert` rebuilds the engine files from an existing run
with zero model calls, so changing the struct never means re-spending the budget.

---

## 7. Where this sits in the capstone

This Style Guide Agent runs immediately after district-name generation and before
the names enter the game, exporting `DT_DistrictNames` — the DataTable that
`Struct_DistrictNames` backs and that the location-volume trigger and its HUD
nameplate widget read from — so every district in Fairweather carries the dry
civic deadpan the GDD's Tone Register reserves for systems-facing text.

---

### Implementation note

The spec form is `claude -p "<prompt>"`. Prompts here carry a 30-item JSON payload
plus GDD extracts and run past 8 KB, so `call_claude()` passes the prompt as an
argv argument when it's under 7000 characters and pipes it on stdin above that —
same invocation, same flags (`-p --safe-mode`), just a transport that can't hit
Windows' command-line length limit. The transport used is recorded per call in
`run_log.json`. `--safe-mode` keeps the project's own `CLAUDE.md`, skills, and
hooks out of the generator's context so the style guide is the only instruction
it sees.
