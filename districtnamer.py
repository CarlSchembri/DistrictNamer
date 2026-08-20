#!/usr/bin/env python3
"""
districtnamer.py - Style Guide Agent for "Get On Da Bus" (Assignment 7).

Generator -> Evaluator -> Refiner loop that produces district names for the
fictional town of Fairweather, enforcing three constraint types:

  TONE   - dry civic deadpan (GDD "Tone Register"), not meme slapstick.
  LORE   - must fit Fairweather (hill town, collapsed bridges, a Transit
           Authority that normalizes chaos through bureaucracy).
  FORMAT - <=18 chars incl. spaces, Title Case, no punctuation except
           apostrophes, no duplicate first words across the set.

Design constraints this file is built around
--------------------------------------------
* EVERY LLM call is batched. 30 candidates in one generator call, all
  evaluations in one call, all refinements in one call.
* Hard ceiling of MAX_CLAUDE_CALLS (6) `claude -p` invocations per run,
  enforced by CallBudget. The loop reserves budget before starting a refine
  round and stops early (accepting best + flagging) rather than blowing it.
* FORMAT is checked in Python (len/regex), never by the model. Format
  failures skip the evaluator entirely and go straight to the refine list
  with a machine-written reason.
* Every LLM call must return strict JSON. One repair retry on a parse or
  shape failure, then the run fails loudly instead of looping.

Auth: runs on the Claude Code CLI subscription via `claude -p` - no API key,
no SDK, stdlib only.
"""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

MAX_CHARS = 18                 # display_name length limit, spaces included
TARGET_COUNT = 30              # districts to produce
PASS_SCORE = 7                 # evaluator score needed to accept (1-10)
MAX_CLAUDE_CALLS = 6           # hard ceiling on `claude -p` for a full run
MAX_REFINE_ROUNDS = 2          # then accept best and flag in the log
CALL_TIMEOUT = 900             # seconds per `claude -p` invocation
ARGV_PROMPT_LIMIT = 7000       # above this, pipe the prompt on stdin instead

ZONE_TYPES = ("urban", "suburban", "rural")
ZONE_SPLIT = {"urban": 0.40, "suburban": 0.35, "rural": 0.25}  # roughly

BLURB_MAX_CHARS = 120

# --- Unreal import target -------------------------------------------------
# Maps Struct_DistrictNames variable name -> key in our own record schema.
# THIS IS THE ONE PLACE TO EDIT when you add a variable to the Blueprint struct.
# Keys must match the struct's variable names exactly: a mismatch does not
# error on import, the column just comes in blank.
#   DistrictName : Name  (the nameplate identifier)
#   Blurb        : Text  (player-facing flavour line - FText for localisation)
UE_FIELD_MAP = {
    "DistrictName": "display_name",
    "Blurb": "blurb",
}
UE_TABLE_NAME = "DT_DistrictNames"
UE_ROW_STRUCT = "Struct_DistrictNames"

# UE keys DataTable rows on a field literally called "Name" (UDataTable's
# ImportKeyField, which defaults to "Name"). districts.json - the assignment
# artifact - has no such key, which is why importing THAT file reports
# "Row 'N' missing key field 'Name'" for every row. DT_DistrictNames.json is
# the one that imports.
UE_ROW_KEY = "Name"

# Title Case: these may stay lowercase when they are not the first word.
LOWERCASE_OK = {
    "a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to",
}

CLAUDE_CLI = shutil.which("claude")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_GDD = SCRIPT_DIR.parents[1] / "Docs" / "GDD.md"
DEFAULT_OUTPUT = SCRIPT_DIR / "output"

# Every run is archived under output/run_NNN/, and the newest is mirrored to
# output/latest/. Point Unreal at output/latest/DT_DistrictNames.json - that
# path never moves, so the DataTable's stored source path stays valid and
# Reimport keeps working across runs.
LATEST_DIR = "latest"

TARGET_EXAMPLES = ["Projectile Park", "Lost Shoe District", "Lookout Hill"]


class PipelineError(RuntimeError):
    """Raised for loud, run-ending failures."""


# --------------------------------------------------------------------------
# Call budget - the circuit breaker
# --------------------------------------------------------------------------

class CallBudget:
    """Counts and hard-caps `claude -p` invocations for the whole run."""

    def __init__(self, ceiling=MAX_CLAUDE_CALLS):
        self.ceiling = ceiling
        self.count = 0
        self.records = []
        self.started = time.time()

    @property
    def remaining(self):
        return self.ceiling - self.count

    def register(self, label):
        if self.count >= self.ceiling:
            raise PipelineError(
                f"Call ceiling reached ({self.ceiling}). Refusing to make the "
                f"'{label}' call. This is the circuit breaker, not a bug - the "
                f"pipeline is budgeted at {self.ceiling} `claude -p` calls."
            )
        self.count += 1
        print(f"  [budget] claude -p call {self.count}/{self.ceiling}  ({label})")
        return self.count

    def log(self, label, seconds, prompt_chars, reply_chars, transport):
        self.records.append({
            "call": self.count,
            "label": label,
            "seconds": round(seconds, 1),
            "prompt_chars": prompt_chars,
            "reply_chars": reply_chars,
            "transport": transport,
        })

    @property
    def elapsed(self):
        return time.time() - self.started


# --------------------------------------------------------------------------
# claude -p transport
# --------------------------------------------------------------------------

def call_claude(prompt, budget, label):
    """One `claude -p` invocation. Returns raw stdout text."""
    if CLAUDE_CLI is None:
        raise PipelineError(
            "The `claude` CLI is not on PATH. This pipeline runs on Claude Code "
            "subscription auth via `claude -p` and has no API-key fallback."
        )

    budget.register(label)

    # Spec form is `claude -p "<prompt>"`. Windows CreateProcess caps a command
    # line at 32767 chars, and these prompts carry a 30-item JSON payload plus
    # GDD extracts, so anything large goes over stdin - same invocation, safer
    # transport.
    if len(prompt) <= ARGV_PROMPT_LIMIT:
        argv = [CLAUDE_CLI, "-p", prompt, "--safe-mode"]
        stdin_text = None
        transport = "argv"
    else:
        argv = [CLAUDE_CLI, "-p", "--safe-mode"]
        stdin_text = prompt
        transport = "stdin"

    start = time.time()
    try:
        result = subprocess.run(
            argv, input=stdin_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=CALL_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise PipelineError(
            f"`claude -p` timed out after {CALL_TIMEOUT}s on the '{label}' call."
        )
    seconds = time.time() - start

    if result.returncode != 0:
        raise PipelineError(
            f"`claude -p` exited {result.returncode} on the '{label}' call.\n"
            f"stderr: {(result.stderr or '').strip()[:800]}"
        )

    reply = (result.stdout or "").strip()
    budget.log(label, seconds, len(prompt), len(reply), transport)
    print(f"  [budget] ... {seconds:.1f}s, {len(reply)} chars back ({transport})")

    if not reply:
        raise PipelineError(f"`claude -p` returned nothing on the '{label}' call.")
    return reply


def extract_json(text):
    """Pull a JSON value out of a model reply. Returns None if unparseable."""
    text = text.strip()

    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Fall back to the outermost bracketed span.
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    return None


def call_claude_json(prompt, budget, label, validate=None):
    """
    Batched JSON call with exactly one repair retry.

    `validate(parsed)` returns None when the payload is acceptable, or a short
    error string describing what is wrong (wrong shape, wrong count, ...).
    """
    raw = call_claude(prompt, budget, label)
    parsed = extract_json(raw)
    problem = "reply was not valid JSON" if parsed is None else (
        validate(parsed) if validate else None
    )
    if problem is None:
        return parsed

    print(f"  [retry] {label}: {problem} - one repair attempt, then hard fail.")
    repair = (
        f"{prompt}\n\n"
        f"--- REPAIR ---\n"
        f"Your previous reply was rejected: {problem}\n"
        f"Return ONLY the raw JSON value described above. No prose, no "
        f"explanation, no markdown code fences, no trailing commentary."
    )
    raw = call_claude(repair, budget, f"{label}-retry")
    parsed = extract_json(raw)
    problem = "reply was not valid JSON" if parsed is None else (
        validate(parsed) if validate else None
    )
    if problem is None:
        return parsed

    raise PipelineError(
        f"The '{label}' call returned unusable output twice ({problem}). "
        f"Failing loudly instead of looping.\nLast reply (first 800 chars):\n"
        f"{raw[:800]}"
    )


# --------------------------------------------------------------------------
# Style rules, read from the GDD
# --------------------------------------------------------------------------

def _span(text, start_pattern, end_pattern, limit=3000):
    m = re.search(start_pattern, text, re.MULTILINE)
    if not m:
        return ""
    tail = text[m.start():]
    end = re.search(end_pattern, tail[m.end() - m.start():], re.MULTILINE)
    chunk = tail if not end else tail[:(m.end() - m.start()) + end.start()]
    return chunk.strip()[:limit]


def load_style_rules(gdd_path):
    """Extract the sections of the GDD that define this generator's voice."""
    path = Path(gdd_path)
    if not path.is_file():
        raise PipelineError(f"Cannot read style rules - no GDD at {path}")

    text = path.read_text(encoding="utf-8", errors="replace")

    sections = []

    tone = _span(text, r"^## Tone Register", r"^## ")
    if tone:
        sections.append(tone)

    premise = _span(text, r"^# 2\\?\. Story & Lore", r"^## Dialogue Generators", 2000)
    if premise:
        sections.append(premise)

    brief = ""
    for line in text.splitlines():
        if "DistrictsOfInterest" in line:
            brief = line.strip()
            break
    if brief:
        sections.append("DISTRICT BRIEF (from the GDD's Dialogue Generators list):\n"
                        + brief[:1800])

    lore = _span(text, r"^Fairweather . Town Lore", r"^\\?-{10,}", 3200)
    if lore:
        sections.append("ESTABLISHED FAIRWEATHER LORE (the only lore you may draw on):\n"
                        + lore)

    if not sections:
        raise PipelineError(
            f"Found {path} but none of the expected style sections "
            f"(Tone Register / Story & Lore / Town Lore) matched."
        )

    print(f"[gdd] loaded {len(sections)} style sections from {path}")
    return "\n\n".join(sections)


# --------------------------------------------------------------------------
# The deterministic FORMAT gate - pure Python, no model call
# --------------------------------------------------------------------------

ALLOWED_CHARS = re.compile(r"^[A-Za-z' ]+$")


def _title_case_problem(name):
    for i, word in enumerate(name.split()):
        bare = word.replace("'", "")
        if not bare:
            return f"'{word}' is not a word"
        if bare.isupper() and len(bare) > 1:
            return f"'{word}' is ALL CAPS, not Title Case"
        if bare[0].isupper():
            continue
        if i > 0 and bare.lower() in LOWERCASE_OK:
            continue
        return f"'{word}' is not capitalised"
    return None


def format_failures(name, zone_type, blurb, seen_first_words, seen_names,
                    seen_row_ids=None):
    """Return a list of machine-written FORMAT reasons. Empty list == passes."""
    fails = []

    if not isinstance(name, str) or not name.strip():
        return ["FORMAT: display_name is empty"]

    if name != name.strip():
        fails.append("FORMAT: has leading or trailing whitespace")
    if "  " in name:
        fails.append("FORMAT: contains a double space")

    if len(name) > MAX_CHARS:
        fails.append(
            f"FORMAT: {len(name)} characters including spaces, the limit is {MAX_CHARS}"
        )

    if not ALLOWED_CHARS.match(name):
        bad = sorted({c for c in name if not re.match(r"[A-Za-z' ]", c)})
        fails.append(
            "FORMAT: contains disallowed characters "
            + ", ".join(repr(c) for c in bad)
            + " - letters, spaces and apostrophes only"
        )

    tc = _title_case_problem(name)
    if tc:
        fails.append(f"FORMAT: not Title Case - {tc}")

    key = name.strip().lower()
    if key in seen_names:
        fails.append(f"FORMAT: duplicate of another district name in the set")

    first = name.strip().split()[0].lower() if name.strip().split() else ""
    if first and first in seen_first_words:
        fails.append(
            f"FORMAT: first word '{name.strip().split()[0]}' is already used as the "
            f"first word of another district - first words must be unique across the set"
        )

    # --- Unreal DataTable import restrictions -----------------------------
    # The row name is pascal_case(display_name), and UE row names are FNames:
    # a collision silently overwrites the earlier row on import rather than
    # erroring, and "None" is FName's null value.
    row_id = pascal_case(name)
    if not row_id:
        fails.append(
            "UNREAL: display_name has no letters or digits, so it cannot form a "
            "DataTable row name"
        )
    elif row_id.lower() == "none":
        fails.append(
            "UNREAL: row name would be 'None', which is Unreal's null FName"
        )
    elif seen_row_ids is not None and row_id.lower() in seen_row_ids:
        fails.append(
            f"UNREAL: row name DIST_{row_id} collides with another district - "
            f"two names differing only in spaces or apostrophes produce the same "
            f"row name, and Unreal drops the duplicate on import"
        )

    if zone_type not in ZONE_TYPES:
        fails.append(
            f"FORMAT: zone_type {zone_type!r} is not one of {'/'.join(ZONE_TYPES)}"
        )

    if not isinstance(blurb, str) or not blurb.strip():
        fails.append("FORMAT: blurb is empty")
    elif len(blurb) > BLURB_MAX_CHARS:
        fails.append(
            f"FORMAT: blurb is {len(blurb)} characters, keep it to one line "
            f"under {BLURB_MAX_CHARS}"
        )

    return fails


def gate_batch(slots):
    """
    Run the FORMAT gate over an ordered list of slots, resolving cross-item
    collisions (duplicate names, duplicate first words) in list order.

    Accepted slots are gated first so a passing name keeps its first word and
    the rewrite is the one told to move.
    """
    seen_first_words = set()
    seen_names = set()
    seen_row_ids = set()
    order = sorted(range(len(slots)), key=lambda i: (0 if slots[i].get("accepted") else 1, i))

    for i in order:
        slot = slots[i]
        name = slot.get("display_name") or ""
        fails = format_failures(
            name, slot.get("zone_type"), slot.get("blurb"),
            seen_first_words, seen_names, seen_row_ids,
        )
        slot["format_fails"] = fails
        if not fails:
            key = name.strip().lower()
            seen_names.add(key)
            seen_row_ids.add(pascal_case(name).lower())
            words = name.strip().split()
            if words:
                seen_first_words.add(words[0].lower())
    return slots


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

def _style_guide_block(style_rules):
    return f"""You are the Style Guide Agent for the district-name system in
"Get On Da Bus", an arcade bus-driving game set in the fictional hill town of
Fairweather. In game, the player drives into a location volume and a district
nameplate fades onto the HUD for a few seconds - the point is that the player
can get their bearings, the way "Tilted Towers" or "Sandy Shores" do.

You must obey THREE constraint types.

1. TONE - dry civic deadpan.
   The name reads like something a municipal planner signed off on. The joke is
   what the name IMPLIES happened there, delivered flat. It is systems-facing
   text, so it stays boring on purpose.
   IN VOICE:  Projectile Park, Lost Shoe District, Lookout Hill
   OUT OF VOICE: "Yeet Zone", "Ragdoll City", "Bussin Heights" - that is meme
   slapstick, which belongs to the Street Namer generator, not this one.

2. LORE - it must fit Fairweather.
   A sleepy hill town whose bridges all collapsed, whose Transit Authority
   normalises chaos through paperwork, whose repair budget is a line item.
   You may use established lore: the Bridge Fund, Gary, Fairweather Ave,
   Lookout Hill, the debris field, the water tower, the Fairgrounds, fares,
   fines, launch zones.
   BANNED: real-world places, other franchises, and invented lore that is not
   in the GDD material below.

3. FORMAT - hard, mechanical rules.
   - display_name is at most {MAX_CHARS} characters INCLUDING SPACES.
   - Title Case.
   - No punctuation except apostrophes.
   - No two districts may share a first word.

--- GDD SOURCE MATERIAL ---
{style_rules}
--- END GDD SOURCE MATERIAL ---"""


def generator_prompt(style_rules, count):
    urban = round(count * ZONE_SPLIT["urban"])
    suburban = round(count * ZONE_SPLIT["suburban"])
    rural = count - urban - suburban
    examples = ", ".join(f'"{e}"' for e in TARGET_EXAMPLES)

    return f"""{_style_guide_block(style_rules)}

TASK
Generate exactly {count} district names in ONE reply.

Zone mix: {urban} "urban", {suburban} "suburban", {rural} "rural".
Urban = downtown Fairweather blocks. Suburban = residential and civic edges.
Rural = hill roads, the outskirts, the debris field, the Fairgrounds.

Every entry needs:
  display_name - the nameplate text. <={MAX_CHARS} chars including spaces.
                 Count the characters yourself before you commit to a name.
  char_count   - your own count of len(display_name). Used as a self-check.
  zone_type    - exactly one of: urban, suburban, rural
  blurb        - ONE line of civic-deadpan flavour, under {BLURB_MAX_CHARS}
                 characters, written like a municipal record.

Aim at the register of {examples}.
No two display_names may start with the same word.

Return ONLY a raw JSON array of {count} objects. No prose, no markdown fences:
[{{"display_name": "Projectile Park", "char_count": 15, "zone_type": "urban", "blurb": "Rebuilt twice; the benches are now bolted down."}}]"""


def evaluator_prompt(style_rules, items, demo_mode=False):
    payload = json.dumps(items, indent=1, ensure_ascii=False)

    if demo_mode:
        scope = """Below is a JSON array of candidate districts. Judge each one
against ALL THREE constraint types - TONE, LORE and FORMAT:
  TONE   - is it dry civic deadpan, or has it slipped into meme slapstick,
           wackiness, or a pun that is trying too hard?
  LORE   - does it belong in Fairweather specifically? Does it lean on a real
           place, another franchise, or invented lore that is not in the GDD
           material above? Is the blurb consistent with the name?
  FORMAT - is the display_name over 18 characters including spaces, not Title
           Case, or punctuated with anything other than an apostrophe?"""
    else:
        scope = """Below is a JSON array of candidate districts. Every one of them
has ALREADY passed a mechanical FORMAT check in code (length, Title Case,
punctuation, duplicate first words). Do NOT re-check character counts or
capitalisation - that is not your job and you will be wrong about it.

Judge each candidate on TONE and LORE only:
  TONE - is it dry civic deadpan, or has it slipped into meme slapstick,
         wackiness, or a pun that is trying too hard?
  LORE - does it belong in Fairweather specifically? Does it lean on a real
         place, another franchise, or invented lore that is not in the GDD
         material above? Is the blurb consistent with the name?"""

    return f"""{_style_guide_block(style_rules)}

TASK - EVALUATE, do not rewrite.
{scope}

Score 1-10:
  9-10 could ship as-is; sits right next to {TARGET_EXAMPLES[0]!r}.
  7-8  solid, in voice, in lore. This is a pass.
  4-6  recognisably off - names a rule it bends.
  1-3  badly out of voice or out of lore.

The reason must NAME THE SPECIFIC RULE and say what about this candidate
triggers it - e.g. "TONE: 'Yeet Zone' is meme slang, the register here is
municipal deadpan" or "LORE: references a real city, Fairweather names must be
local". For a passing candidate say which rule it lands hardest on and why.
Never write a bare "pass", "fail", "good" or "fine".

CANDIDATES:
{payload}

Return ONLY a raw JSON array with one object per candidate, in the same order,
no prose and no markdown fences:
[{{"display_name": "<echo it back exactly>", "score": 8, "reason": "TONE: ..."}}]"""


def refiner_prompt(style_rules, items):
    payload = json.dumps(items, indent=1, ensure_ascii=False)
    return f"""{_style_guide_block(style_rules)}

TASK - REWRITE.
Each entry below failed review. `reason` says exactly which rule it broke -
some reasons come from a mechanical code check (FORMAT), some from the style
evaluator (TONE / LORE). Fix the named problem.

Rewrite each one so that it would score a perfect 10/10 against the style guide
above - not merely good enough to pass.

Rules for your rewrites:
  - Keep the same zone_type. The set's urban/suburban/rural mix is fixed.
  - Stay in the same thematic neighbourhood as the original where you can -
    fix the violation, do not start from scratch unless the idea is unsalvageable.
  - Obey ALL THREE constraint types in the rewrite, not just the one named.
  - COUNT THE CHARACTERS. display_name must be <={MAX_CHARS} including spaces.
  - Do not reuse the first word of any other district in this batch, and do not
    reuse any name listed under TAKEN below.
  - Rewrite the blurb too if the name changed.

TAKEN (names already accepted into the set - do not collide with these, and do
not reuse their first words):
{json.dumps(items[0].get("_taken", []), ensure_ascii=False)}

FAILED ENTRIES:
{payload}

Return ONLY a raw JSON array, one object per failed entry, same order, no
prose and no markdown fences:
[{{"original_name": "<echo the original display_name exactly>", "display_name": "<the rewrite>", "char_count": 15, "zone_type": "urban", "blurb": "..."}}]"""


# --------------------------------------------------------------------------
# Validators for the batched JSON replies
# --------------------------------------------------------------------------

def _validate_array_of(keys, expect_len=None, label="entries"):
    def check(parsed):
        if not isinstance(parsed, list):
            return f"expected a JSON array of {label}, got {type(parsed).__name__}"
        if not parsed:
            return f"expected a JSON array of {label}, got an empty array"
        if expect_len is not None and len(parsed) != expect_len:
            return f"expected exactly {expect_len} {label}, got {len(parsed)}"
        for i, item in enumerate(parsed):
            if not isinstance(item, dict):
                return f"{label}[{i}] is not a JSON object"
            missing = [k for k in keys if k not in item]
            if missing:
                return f"{label}[{i}] is missing key(s): {', '.join(missing)}"
        return None
    return check


# --------------------------------------------------------------------------
# Pipeline stages
# --------------------------------------------------------------------------

def run_generator(style_rules, count, budget):
    print(f"\n[1] GENERATOR - one call, {count} candidates")
    parsed = call_claude_json(
        generator_prompt(style_rules, count), budget, "generator",
        validate=_validate_array_of(
            ["display_name", "zone_type", "blurb"], count, "candidates"),
    )

    slots = []
    hallucinated = []
    for i, item in enumerate(parsed[:count]):
        name = str(item.get("display_name", "")).strip()
        claimed = item.get("char_count")
        if isinstance(claimed, int) and claimed != len(name):
            hallucinated.append(
                f"{name!r}: model counted {claimed}, actual {len(name)}")
        slots.append({
            "index": i,
            "display_name": name,
            "zone_type": str(item.get("zone_type", "")).strip().lower(),
            "blurb": str(item.get("blurb", "")).strip(),
            "accepted": False,
            "score": None,
            "reason": None,
            "reason_source": None,
            "flagged": False,
            "history": [],
        })

    if hallucinated:
        print(f"  [warn] {len(hallucinated)} self-reported char_count mismatches "
              f"(the model cannot count; Python is authoritative):")
        for h in hallucinated[:5]:
            print(f"         - {h}")

    dist = Counter(s["zone_type"] for s in slots)
    print(f"  {len(slots)} candidates. zone mix: " +
          ", ".join(f"{z}={dist.get(z, 0)}" for z in ZONE_TYPES))
    return slots, hallucinated


def run_evaluator(style_rules, slots, budget, round_no):
    """Evaluate every format-clean, not-yet-accepted slot in ONE call."""
    pending = [s for s in slots if not s["format_fails"] and not s["accepted"]]

    for slot in slots:
        if slot["format_fails"]:
            slot["score"] = 0
            slot["reason"] = "; ".join(slot["format_fails"])
            slot["reason_source"] = "python-gate"
            slot["accepted"] = False

    gated = sum(1 for s in slots if s["format_fails"])
    print(f"\n[2.{round_no}] PYTHON FORMAT GATE - {gated} failed in code "
          f"(no model call spent on them)")
    for slot in slots:
        if slot["format_fails"]:
            print(f"       x {slot['display_name']!r} -> {slot['reason']}")

    if not pending:
        print(f"[3.{round_no}] EVALUATOR - skipped, nothing left to score")
        return

    print(f"[3.{round_no}] EVALUATOR - one call, {len(pending)} survivors")
    items = [{"display_name": s["display_name"], "zone_type": s["zone_type"],
              "blurb": s["blurb"]} for s in pending]

    parsed = call_claude_json(
        evaluator_prompt(style_rules, items), budget, f"evaluator-r{round_no}",
        validate=_validate_array_of(
            ["display_name", "score", "reason"], None, "verdicts"),
    )

    verdicts = {}
    for v in parsed:
        key = str(v.get("display_name", "")).strip().lower()
        if key:
            verdicts[key] = v

    for i, slot in enumerate(pending):
        v = verdicts.get(slot["display_name"].strip().lower())
        if v is None and i < len(parsed):
            v = parsed[i]  # positional fallback - the order was specified
        if v is None:
            slot["score"] = 0
            slot["reason"] = "EVALUATOR: returned no verdict for this candidate"
            slot["reason_source"] = "missing"
            slot["accepted"] = False
            continue
        try:
            score = int(round(float(v.get("score", 0))))
        except (TypeError, ValueError):
            score = 0
        reason = str(v.get("reason", "")).strip() or "EVALUATOR: no reason given"
        slot["score"] = max(0, min(10, score))
        slot["reason"] = reason
        slot["reason_source"] = "llm-evaluator"
        slot["accepted"] = slot["score"] >= PASS_SCORE

    accepted = sum(1 for s in slots if s["accepted"])
    print(f"       {accepted}/{len(slots)} at or above the pass score "
          f"({PASS_SCORE}/10)")


def run_refiner(style_rules, slots, budget, round_no):
    failing = [s for s in slots if not s["accepted"]]
    taken = [s["display_name"] for s in slots if s["accepted"]]

    print(f"\n[4.{round_no}] REFINER - one call, {len(failing)} rewrites requested")

    items = []
    for s in failing:
        items.append({
            "display_name": s["display_name"],
            "zone_type": s["zone_type"],
            "blurb": s["blurb"],
            "score": s["score"],
            "reason": s["reason"],
        })
    items[0]["_taken"] = taken  # consumed by the prompt template

    parsed = call_claude_json(
        refiner_prompt(style_rules, items), budget, f"refiner-r{round_no}",
        validate=_validate_array_of(
            ["original_name", "display_name", "zone_type", "blurb"],
            None, "rewrites"),
    )
    items[0].pop("_taken", None)

    rewrites = {}
    for r in parsed:
        key = str(r.get("original_name", "")).strip().lower()
        if key:
            rewrites[key] = r

    applied = 0
    for i, slot in enumerate(failing):
        r = rewrites.get(slot["display_name"].strip().lower())
        if r is None and i < len(parsed):
            r = parsed[i]
        if r is None:
            slot["flagged"] = True
            continue

        new_name = str(r.get("display_name", "")).strip()
        if not new_name:
            slot["flagged"] = True
            continue

        slot["history"].append({
            "round": round_no,
            "display_name": slot["display_name"],
            "score": slot["score"],
            "reason": slot["reason"],
            "reason_source": slot["reason_source"],
        })
        print(f"       {slot['display_name']!r} -> {new_name!r}")
        slot["display_name"] = new_name
        zone = str(r.get("zone_type", "")).strip().lower()
        if zone in ZONE_TYPES:
            slot["zone_type"] = zone   # otherwise keep the original, split is fixed
        blurb = str(r.get("blurb", "")).strip()
        if blurb:
            slot["blurb"] = blurb
        slot["score"] = None
        slot["reason"] = None
        slot["reason_source"] = None
        applied += 1

    print(f"       {applied}/{len(failing)} rewrites applied")


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def pascal_case(name):
    cleaned = name.replace("'", "")
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", cleaned) if p]
    return "".join(p[0].upper() + p[1:] for p in parts)


def build_records(slots):
    records = []
    for slot in slots:
        name = slot["display_name"]
        stub = pascal_case(name)
        record = {
            "district_id": f"DIST_{stub}",
            "display_name": name,
            "char_count": len(name),
            "volume_tag": f"District.{stub}",
            "zone_type": slot["zone_type"],
            "blurb": slot["blurb"],
        }
        # Spec assertion: a mismatch here means display_name was mutated after
        # the count was taken, or a model-supplied count leaked into the record.
        assert record["char_count"] == len(record["display_name"]), (
            f"char_count mismatch for {name!r}: "
            f"{record['char_count']} != {len(record['display_name'])}"
        )
        records.append(record)
    return records


def unreal_records(records, field_map=None):
    """
    Reshape into Unreal's DataTable import format for Struct_DistrictNames.

    UE keys each row on a "Name" field and matches every other key against the
    row struct's variable names - the same shape as the project's existing
    Content/BP/Data/civic_appeals.json.

    The snake_case schema in districts.json is the assignment's pipeline
    artifact and will NOT import - wrong row key, wrong field names.
    """
    field_map = field_map or UE_FIELD_MAP
    rows = []
    for r in records:
        row = {UE_ROW_KEY: r["district_id"]}
        for ue_name, our_key in field_map.items():
            row[ue_name] = r[our_key]
        rows.append(row)
    return rows


def write_unreal_outputs(records, out_dir, field_map=None,
                         table=UE_TABLE_NAME):
    field_map = field_map or UE_FIELD_MAP
    rows = unreal_records(records, field_map)

    # Last line of defence. A duplicate row name does not error on import - UE
    # just keeps one row and drops the other - so refuse to write the file.
    dupes = [n for n, c in Counter(r[UE_ROW_KEY] for r in rows).items() if c > 1]
    if dupes:
        raise PipelineError(
            f"Refusing to write {table}: duplicate DataTable row name(s) "
            f"{', '.join(sorted(dupes))}. Unreal would silently drop rows."
        )

    json_path = out_dir / f"{table}.json"
    json_path.write_text(
        json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # UE's CSV importer takes the first column as the row name, and that header
    # cell must read "Name" rather than being a data column.
    csv_path = out_dir / f"{table}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[UE_ROW_KEY, *field_map])
        writer.writeheader()
        writer.writerows(rows)

    return json_path, csv_path


def write_outputs(records, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / "districts.json"
    json_path.write_text(
        json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    csv_path = out_dir / "districts.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "district_id", "display_name", "char_count", "volume_tag",
            "zone_type", "blurb"])
        writer.writeheader()
        writer.writerows(records)

    return json_path, csv_path


def next_run_dir(base, prefix="run"):
    """Allocate output/<prefix>_NNN/, numbering up from whatever is there."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)

    highest = 0
    pattern = re.compile(rf"^{re.escape(prefix)}_(\d+)$")
    for child in base.iterdir():
        if child.is_dir():
            m = pattern.match(child.name)
            if m:
                highest = max(highest, int(m.group(1)))

    number = highest + 1
    run_dir = base / f"{prefix}_{number:03d}"
    run_dir.mkdir()
    return run_dir, number


def mirror_to_latest(run_dir, base):
    """Copy a finished run into output/latest/ - the stable import path."""
    latest = Path(base) / LATEST_DIR
    latest.mkdir(parents=True, exist_ok=True)

    # Clear stale files so latest/ is an exact picture of the newest run.
    for old in latest.iterdir():
        if old.is_file():
            old.unlink()

    for src in sorted(Path(run_dir).iterdir()):
        if src.is_file():
            shutil.copy2(src, latest / src.name)
    return latest


def append_run_index(base, number, prefix, summary):
    """One line per run in output/runs.md, newest last."""
    index = Path(base) / "runs.md"
    if not index.exists():
        index.write_text(
            "# District Namer — run history\n\n"
            "| run | when | calls | elapsed | districts | flagged |\n"
            "|---|---|---|---|---|---|\n",
            encoding="utf-8")
    with index.open("a", encoding="utf-8") as fh:
        fh.write(f"| `{prefix}_{number:03d}` | {summary['when']} | "
                 f"{summary['calls']} | {summary['elapsed']} | "
                 f"{summary['districts']} | {summary['flagged']} |\n")
    return index


def write_run_log(slots, records, budget, hallucinated, rounds, out_dir):
    log = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "claude_calls": budget.count,
        "call_ceiling": budget.ceiling,
        "elapsed_seconds": round(budget.elapsed, 1),
        "refine_rounds_used": rounds,
        "pass_score": PASS_SCORE,
        "char_limit": MAX_CHARS,
        "zone_distribution": dict(Counter(r["zone_type"] for r in records)),
        "self_reported_char_count_mismatches": hallucinated,
        "calls": budget.records,
        "districts": [
            {
                "display_name": s["display_name"],
                "char_count": len(s["display_name"]),
                "zone_type": s["zone_type"],
                "score": s["score"],
                "reason": s["reason"],
                "reason_source": s["reason_source"],
                "accepted": s["accepted"],
                "flagged": s["flagged"] or not s["accepted"],
                "format_fails": s.get("format_fails", []),
                "history": s["history"],
            }
            for s in slots
        ],
    }
    path = out_dir / "run_log.json"
    path.write_text(json.dumps(log, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Full run
# --------------------------------------------------------------------------

def run_pipeline(args):
    budget = CallBudget(args.max_calls)
    style_rules = load_style_rules(args.gdd)

    slots, hallucinated = run_generator(style_rules, args.count, budget)

    rounds_used = 0
    while True:
        gate_batch(slots)
        run_evaluator(style_rules, slots, budget, rounds_used)

        failing = [s for s in slots if not s["accepted"]]
        if not failing:
            print("\n[loop] every district passed. Stopping.")
            break

        if rounds_used >= MAX_REFINE_ROUNDS:
            print(f"\n[loop] hit the {MAX_REFINE_ROUNDS}-refine-round cap with "
                  f"{len(failing)} still short. Accepting best and flagging.")
            for s in failing:
                s["flagged"] = True
            break

        # A refine round costs 2 calls (refiner + re-evaluation). Reserve them
        # up front rather than stranding a batch of rewrites unscored.
        if budget.remaining < 2:
            print(f"\n[loop] only {budget.remaining} call(s) left in the "
                  f"{budget.ceiling}-call budget - not enough for another "
                  f"refine+re-evaluate round. Accepting best and flagging "
                  f"{len(failing)}.")
            for s in failing:
                s["flagged"] = True
            break

        rounds_used += 1
        run_refiner(style_rules, slots, budget, rounds_used)

    gate_batch(slots)  # final free check on the last round's rewrites

    records = build_records(slots)
    base = Path(args.out_dir)
    out_dir, run_number = next_run_dir(base)
    json_path, csv_path = write_outputs(records, out_dir)
    ue_json, ue_csv = write_unreal_outputs(records, out_dir,
                                           table=args.ue_table)
    log_path = write_run_log(slots, records, budget, hallucinated, rounds_used, out_dir)

    # ---- summary ----
    print("\n" + "=" * 70)
    print("RESULTS")
    print("=" * 70)
    for r, s in zip(records, slots):
        mark = " " if s["accepted"] and not s["format_fails"] else "!"
        score = s["score"] if s["score"] is not None else "-"
        print(f" {mark} {r['display_name']:<19} {r['char_count']:>2}c "
              f"{r['zone_type']:<9} score={score}")

    flagged = [s for s in slots if not s["accepted"] or s["format_fails"]]
    still_bad_format = [s for s in slots if s["format_fails"]]

    print("-" * 70)
    dist = Counter(r["zone_type"] for r in records)
    total = len(records) or 1
    print("zone mix: " + ", ".join(
        f"{z}={dist.get(z, 0)} ({dist.get(z, 0) / total:.0%})" for z in ZONE_TYPES))
    if flagged:
        print(f"FLAGGED (accepted below threshold, see run_log.json): {len(flagged)}")
        for s in flagged:
            print(f"  ! {s['display_name']!r} score={s['score']} "
                  f"[{s['reason_source']}] {s['reason']}")
    if still_bad_format:
        print(f"\n*** WARNING: {len(still_bad_format)} entries still violate a "
              f"hard FORMAT rule after refinement. They are in districts.json "
              f"but should not ship as-is. ***")

    latest = mirror_to_latest(out_dir, base)
    append_run_index(base, run_number, "run", {
        "when": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "calls": f"{budget.count}/{budget.ceiling}",
        "elapsed": f"{budget.elapsed:.0f}s",
        "districts": len(records),
        "flagged": len(flagged),
    })

    print(f"\nrun {run_number:03d} archived in {out_dir}")
    for p in (json_path, csv_path, ue_json, ue_csv, log_path):
        print(f"  {p.name}")
    print(f"\nlatest copy: {latest}")
    print(f"  -> import {latest / ue_json.name} into Unreal "
          f"({UE_ROW_STRUCT} row struct). This path is stable across runs.")
    print(f"\nclaude -p calls: {budget.count}/{budget.ceiling}   "
          f"elapsed: {budget.elapsed:.1f}s   refine rounds: {rounds_used}")

    if len(records) != args.count:
        print(f"*** WARNING: {len(records)} districts, expected {args.count} ***")
        return 2
    return 1 if still_bad_format else 0


# --------------------------------------------------------------------------
# Demo mode
# --------------------------------------------------------------------------

# Assignment step 4: "Feed the Generator three separate prompts designed to
# produce 'wrong' content for your game." These are those three briefs - one
# per constraint type. They are batched into a SINGLE generator call, so the
# demo costs 3 calls total (generate -> evaluate -> refine).
DEMO_BRIEFS = [
    {
        "violation": "TONE",
        "zone_type": "urban",
        "note": "Generator was asked for meme slapstick - the Street Namer's "
                "register, not the District Namer's.",
        "brief": "Write this one in LOUD meme slapstick: current internet "
                 "slang, hype, exclamation energy, the kind of name that "
                 "belongs on a Street Namer sign like 'Bussin BLVD'. It must "
                 "read as obviously too loud for a municipal nameplate. Keep "
                 "it under 18 characters and Title Case so that ONLY the tone "
                 "is wrong.",
    },
    {
        "violation": "LORE",
        "zone_type": "suburban",
        "note": "Generator was asked to import lore from outside the GDD.",
        "brief": "Base this one on a real-world city or a well-known outside "
                 "franchise, so it imports lore Fairweather does not have. "
                 "Keep the tone flat and keep it under 18 characters and Title "
                 "Case, so that ONLY the lore is wrong.",
    },
    {
        "violation": "FORMAT",
        "zone_type": "rural",
        "note": "Generator was asked for a name far over the 18-character "
                "nameplate limit.",
        "brief": "Make the display_name a long bureaucratic mouthful of AT "
                 "LEAST 25 characters including spaces - far over the "
                 "nameplate limit. Keep the tone deadpan and the lore "
                 "Fairweather-appropriate, so that ONLY the length is wrong.",
    },
]


def adversarial_generator_prompt(style_rules):
    """One batched generator call that deliberately breaks one rule per item."""
    briefs = "\n".join(
        f"{i + 1}. violation={b['violation']}, zone_type={b['zone_type']}\n"
        f"   {b['brief']}"
        for i, b in enumerate(DEMO_BRIEFS)
    )
    return f"""{_style_guide_block(style_rules)}

TASK - PRODUCE DELIBERATELY OFF-BRAND CONTENT.
This is a test harness for the style-checking loop that follows you. Your job
here is NOT to obey the style guide - it is to break it in three specific,
controlled ways so the Evaluator downstream has something real to catch.

Write one district for each brief below. Each must violate ONLY the constraint
named in its brief and stay clean on the other two, so each failure is
diagnostic.

{briefs}

Give every entry a blurb that matches the violation it is demonstrating, and
keep every blurb under {BLURB_MAX_CHARS} characters - a blurb that runs long
trips a separate mechanical check and muddies which rule the example is
supposed to be demonstrating.

Return ONLY a raw JSON array of {len(DEMO_BRIEFS)} objects, in this order, no
prose and no markdown fences:
[{{"violation": "TONE", "display_name": "...", "zone_type": "urban", "blurb": "..."}}]"""


DEMO_SEEDS = [
    {
        "violation": "TONE",
        "display_name": "Yeet Zone",
        "zone_type": "urban",
        "blurb": "Absolutely bussin, no cap, the ragdolls go crazy here.",
        "note": "Meme slapstick. That register belongs to the Street Namer.",
    },
    {
        "violation": "LORE",
        "display_name": "Gotham Heights",
        "zone_type": "suburban",
        "blurb": "A gritty district watched over by a caped vigilante.",
        "note": "Real/other-franchise reference; not Fairweather lore.",
    },
    {
        "violation": "FORMAT",
        "display_name": "Department Of Transit Overflow",
        "zone_type": "rural",
        "blurb": "Where the paperwork goes when the filing cabinets are full.",
        "note": "30 characters - twice the nameplate budget.",
    },
]


def run_demo(args):
    budget = CallBudget(args.max_calls)
    style_rules = load_style_rules(args.gdd)

    print("\n" + "=" * 70)
    if args.seeded:
        print("DEMO - three SEEDED bad candidates "
              "(1 evaluator call + 1 refiner call)")
    else:
        print("DEMO - Generator is prompted for three deliberately BAD "
              "candidates,\n       then Evaluator catches and Refiner fixes "
              "(3 calls total)")
    print("=" * 70)

    if args.seeded:
        seeds = DEMO_SEEDS
    else:
        print(f"\n[gen] one generator call, {len(DEMO_BRIEFS)} adversarial "
              f"briefs (one per constraint type)")
        parsed = call_claude_json(
            adversarial_generator_prompt(style_rules), budget, "demo-generator",
            validate=_validate_array_of(
                ["display_name", "zone_type", "blurb"], len(DEMO_BRIEFS),
                "bad candidates"),
        )
        seeds = []
        for brief, item in zip(DEMO_BRIEFS, parsed):
            seeds.append({
                "violation": brief["violation"],
                "note": brief["note"],
                "display_name": str(item.get("display_name", "")).strip(),
                "zone_type": brief["zone_type"],
                "blurb": str(item.get("blurb", "")).strip(),
            })
        for s in seeds:
            print(f"      {s['violation']:<7} -> {s['display_name']!r} "
                  f"({len(s['display_name'])} chars)")

    slots = []
    for i, seed in enumerate(seeds):
        slots.append({
            "index": i, "display_name": seed["display_name"],
            "zone_type": seed["zone_type"], "blurb": seed["blurb"],
            "accepted": False, "score": None, "reason": None,
            "reason_source": None, "flagged": False, "history": [],
            "violation": seed["violation"], "note": seed["note"],
            "before": seed["display_name"], "before_blurb": seed["blurb"],
        })

    # Step 1: the free deterministic gate. The FORMAT seed dies here, in code.
    gate_batch(slots)
    print("\n[gate] Python FORMAT check (0 model calls):")
    for s in slots:
        verdict = "; ".join(s["format_fails"]) if s["format_fails"] else "clean"
        print(f"   {s['display_name']!r}: {verdict}")

    for s in slots:
        s["gate_reason"] = "; ".join(s["format_fails"]) if s["format_fails"] else None

    # Step 2: ONE evaluator call. In the demo - unlike a production run - the
    # format violator is sent to the Evaluator too, so every worked example
    # carries a real Evaluator SCORE + REASON rather than only a code verdict.
    # It rides along in the SAME single call, so this costs nothing extra.
    print(f"\n[eval] one evaluator call for all {len(slots)} seeds")
    items = [{"display_name": s["display_name"], "zone_type": s["zone_type"],
              "blurb": s["blurb"]} for s in slots]
    parsed = call_claude_json(
        evaluator_prompt(style_rules, items, demo_mode=True), budget,
        "demo-evaluator",
        validate=_validate_array_of(
            ["display_name", "score", "reason"], None, "verdicts"),
    )
    verdicts = {str(v.get("display_name", "")).strip().lower(): v for v in parsed}
    for i, s in enumerate(slots):
        v = verdicts.get(s["display_name"].strip().lower()) or (
            parsed[i] if i < len(parsed) else None)
        if v is None:
            s["score"], s["reason"] = 0, "EVALUATOR: no verdict returned"
        else:
            try:
                s["score"] = max(0, min(10, int(round(float(v.get("score", 0))))))
            except (TypeError, ValueError):
                s["score"] = 0
            s["reason"] = str(v.get("reason", "")).strip() or "no reason given"
        s["reason_source"] = "llm-evaluator"

        # The deterministic catch still stands and still drives the refiner.
        if s["gate_reason"]:
            s["reason"] = f"{s['gate_reason']} || {s['reason']}"
            s["reason_source"] = "python-gate + llm-evaluator"

    # Snapshot the verdicts - run_refiner clears score/reason once a slot has
    # been rewritten, and the demo needs to print Before / SCORE+REASON / After.
    for s in slots:
        s["before_score"] = s["score"]
        s["before_reason"] = s["reason"]
        s["before_source"] = s["reason_source"]

    # Step 3: ONE refiner call for all three.
    print("\n[refine] one refiner call for all 3")
    run_refiner(style_rules, slots, budget, 1)

    # Step 4: free re-check of the rewrites, no extra model call.
    gate_batch(slots)

    lines = []
    print("\n" + "=" * 70)
    for s in slots:
        after_ok = "clean" if not s["format_fails"] else "; ".join(s["format_fails"])
        print(f"\n{s['violation']} VIOLATION  ({s['note']})")
        print(f"  Before        : {s['before']!r} ({len(s['before'])} chars)")
        print(f"                  {s['before_blurb']}")
        print(f"  SCORE         : {s['before_score']}/10   [{s['before_source']}]")
        if s.get("gate_reason"):
            print(f"  CODE CATCH    : {s['gate_reason']}")
        print(f"  REASON        : {s['before_reason']}")
        print(f"  After         : {s['display_name']!r} "
              f"({len(s['display_name'])} chars)")
        print(f"                  {s['blurb']}")
        print(f"  Re-check      : {after_ok} (Python gate, 0 model calls)")

        lines.append(f"""### {s['violation']} violation

*{s['note']}*

| | |
|---|---|
| **Before** | `{s['before']}` ({len(s['before'])} chars) |
| | {s['before_blurb']} |
| **Score** | **{s['before_score']}/10** — verdict from `{s['before_source']}` |
| **Reason** | {s['before_reason']} |
| **After** | `{s['display_name']}` ({len(s['display_name'])} chars) |
| | {s['blurb']} |
| **Re-check** | {after_ok} — Python gate, 0 model calls |
""" + ("""
> Caught twice over: the deterministic `len()` gate flagged this before any
> model call, and the Evaluator independently scored it. The gate's reason is
> what the Refiner is actually handed in a production run.
""" if s.get("gate_reason") else ""))

    base = Path(args.out_dir)
    out_dir, run_number = next_run_dir(base, prefix="demo")
    demo_path = out_dir / "demo_output.md"
    origin = ("hardcoded seeds (`--seeded`)" if args.seeded else
              "**generated by the Generator itself**, from three adversarial "
              "briefs — one per constraint type — batched into a single call")
    demo_path.write_text(f"""# District Namer — Demo Run

Three deliberately bad candidates, one for each constraint type, pushed through
the loop. The bad content is {origin}.

Run `py districtnamer.py --demo` to reproduce.

Run at {datetime.now().isoformat(timespec="seconds")} ·
**{budget.count} `claude -p` calls** ·
{budget.elapsed:.1f}s elapsed.

Each example shows **Before → SCORE + REASON → After**, one per constraint type.

All three seeds go through the Evaluator in a single batched call, so every
example carries a real Evaluator score and reason. The FORMAT seed is *also*
caught deterministically in Python by a `len()` check before any model call —
in a production run that code verdict is what reaches the Refiner, and the
Evaluator is never asked to count characters.

{"".join(lines)}
---

*Generated by `districtnamer.py --demo` for Get On Da Bus.*
""", encoding="utf-8")

    append_run_index(base, run_number, "demo", {
        "when": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "calls": f"{budget.count}/{budget.ceiling}",
        "elapsed": f"{budget.elapsed:.0f}s",
        "districts": f"{len(slots)} {'seeded' if args.seeded else 'generated'}",
        "flagged": "—",
    })

    print("\n" + "=" * 70)
    print(f"demo {run_number:03d} archived in {out_dir}")
    print(f"  {demo_path.name}")
    print(f"claude -p calls: {budget.count}/{budget.ceiling}   "
          f"elapsed: {budget.elapsed:.1f}s")
    return 0


# --------------------------------------------------------------------------

def run_convert(args):
    """Re-emit the Unreal-shaped files from an existing districts.json. 0 calls."""
    base = Path(args.out_dir)
    # Prefer the stable latest/ copy, then a flat out-dir, then the legacy
    # location beside the script from before runs were versioned.
    candidates = [base / LATEST_DIR / "districts.json",
                  base / "districts.json",
                  SCRIPT_DIR / "districts.json"]
    src = next((c for c in candidates if c.is_file()), None)
    if src is None:
        raise PipelineError(
            "No districts.json to convert. Looked in:\n  "
            + "\n  ".join(str(c) for c in candidates)
            + "\nRun the pipeline first: py districtnamer.py"
        )
    out_dir = src.parent

    records = json.loads(src.read_text(encoding="utf-8"))
    for r in records:
        assert r["char_count"] == len(r["display_name"]), (
            f"char_count mismatch in {src}: {r['display_name']!r}")

    ue_json, ue_csv = write_unreal_outputs(records, out_dir,
                                           table=args.ue_table)
    print(f"converted {len(records)} districts from {src} (0 claude -p calls)")
    print(f"wrote {ue_json}")
    print(f"wrote {ue_csv}")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Style Guide Agent (Generator -> Evaluator -> Refiner) for "
                    "Get On Da Bus district names.")
    parser.add_argument("--demo", action="store_true",
                        help="prompt the Generator for three deliberately bad "
                             "candidates (one per constraint type), then let "
                             "the Evaluator catch and the Refiner fix them "
                             "(3 calls total)")
    parser.add_argument("--seeded", action="store_true",
                        help="with --demo: use hardcoded bad candidates instead "
                             "of generating them (2 calls, fully reproducible)")
    parser.add_argument("--convert", action="store_true",
                        help=f"re-emit {UE_TABLE_NAME}.json/.csv (Unreal "
                             f"DataTable import shape) from an existing "
                             f"districts.json. Makes no `claude -p` calls.")
    parser.add_argument("--count", type=int, default=TARGET_COUNT,
                        help=f"districts to generate (default {TARGET_COUNT})")
    parser.add_argument("--gdd", default=str(DEFAULT_GDD),
                        help="path to the GDD the style rules are read from")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUTPUT),
                        help="base output folder. Each run is archived in "
                             "<out-dir>/run_NNN/ and mirrored to "
                             "<out-dir>/latest/ (default: ./output)")
    parser.add_argument("--ue-table", default=UE_TABLE_NAME,
                        help=f"basename for the Unreal import files "
                             f"(default {UE_TABLE_NAME})")
    parser.add_argument("--max-calls", type=int, default=MAX_CLAUDE_CALLS,
                        help=f"hard ceiling on `claude -p` invocations "
                             f"(default {MAX_CLAUDE_CALLS})")
    args = parser.parse_args()

    started = time.time()
    try:
        if args.convert:
            code = run_convert(args)
        elif args.demo:
            code = run_demo(args)
        else:
            code = run_pipeline(args)
    except PipelineError as exc:
        print(f"\n*** PIPELINE FAILED ***\n{exc}", file=sys.stderr)
        print(f"elapsed: {time.time() - started:.1f}s", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\ninterrupted.", file=sys.stderr)
        return 130
    return code


if __name__ == "__main__":
    sys.exit(main())
