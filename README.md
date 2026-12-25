# S-Lean V4

English · [简体中文](README.zh-CN.md)

**Let the program run the checks. Let AI explain the results.**

## What's New in V4

- **Dynamic verification engine (`python -m slean dynamic <OUT> <TARGET>`)**: Runs target `pytest` suites (when `tests/` exists) and performs safe headless Qt UI probing in an isolated environment—switching tabs, clicking non-destructive controls with Qt-faithful modal dialog stubs, capturing uncaught exceptions and Qt warnings, writing `02_slean_verified/dynamic_report.json`, and separating real **`code_defect`** issues from expected **`env_missing`** hardware/offline dependencies.
- **Runtime dynamic widget numbering**: `capture-live` enumerates real visible interactive widgets missed by static extraction (e.g., loop-generated or unnamed controls), and `capture-ui` idempotently registers them as `UI-01`… with real blue-box annotations and clickable coordinates in `index.html`.
- **Cleaner defaults**: Excludes `vendor/`, `third_party/`, `build/`, `dist/`, and `slean_report/` from static scans and live class lookup.
- **Sound false-positive fixes (no real bugs suppressed)**:
  - R1: Resolves lambda default-parameter bindings (`lambda _, fn=target: fn()`) and tracks local/loop variable bindings while still flagging missing targets;
  - R2: Tracks literal-string `getattr(self, "attr", ...)` as reads;
  - R6: Stops flagging `try/except: pass; raise ...`, boolean validator returns (`except ...: return True/False`), and `except UnicodeDecodeError: continue` loops as `silent_except`.
- **Stricter Skill contract**: Requires persistent output strictly inside the target project directory (timestamped on collision, no ad-hoc extra files, no temp-only checks), treats `03_natural_language/index.html` as a mandatory primary deliverable, requires proactive `--live` authorization for Qt apps, and mandates domain-grounded user-facing explanations.

> **Original idea and design**
> [@cjf312](https://github.com/cjf312) conceived S-Lean and defined its analysis goals, two-level feature guide, and interface.
>
> **Code and documentation**
> AI wrote the project code, tests, Skill, and documentation, including this README, under the direction of [@cjf312](https://github.com/cjf312).

## Why S-Lean?

If a user turns on **Auto-save**, will the application actually save an image? A checkbox tells you what the interface promises. To investigate what happens, you need to trace who reads that setting, whether acquisition leads to a file write, and what the user sees if the write fails.

S-Lean puts that investigation into repeatable checks. The analyzer extracts evidence and reports findings and gaps locally, even without an AI model. An optional AI assistant then explains the results in everyday language. Changing the model leaves the underlying checks and findings unchanged.

The idea draws on Lean’s emphasis on explicit assumptions and checkable evidence. S-Lean is an independent static analysis project. It does not use the Lean theorem prover or produce formal proofs.

## How it works

1. **Extract facts.** S-Lean records entry points, state, calls, resources, and external dependencies in `facts.json`. For Python Qt applications, numbered controls connect source locations to screenshots of running windows.
2. **Check behavior.** Rules flag potential interaction conflicts, thread contention, resource leaks, unhandled failures, and violations of declared limits. Each finding has an ID that links it to the available evidence.
3. **Explain at two levels.** The optional [AI Skill](skills/SKILL.md) groups operations by what users want to accomplish, then explains what each action does. It lists alternative interpretations when evidence is ambiguous. The analyzer retains control of findings and status labels.
4. **Look up a feature.** Search by goal, symptom, or ID. In the offline Qt report, click a blue ID to locate a control, or click the control in the screenshot to read its explanation.

The current report interface, generated text, and Skill instructions are primarily in Chinese. This English guide covers installation, analysis, and interpretation.

## Quick start

Use Python 3.10 or later. Run these commands from a checkout so S-Lean can find its bundled dependency descriptions in `stubs/`. Core static analysis uses the Python standard library.

```sh
git clone https://github.com/cjf312/S-Lean.git
cd S-Lean
python -m slean --help
```

For a non-Qt project, replace the paths below with your source directory and a fresh output directory.

```sh
python -m slean run-all ../my-project --out ../my-report
python -m slean query ../my-report "save"
```

Open `../my-report/03_natural_language/index.html` locally. The initial report works without AI. Use a separate output directory for each revision to avoid mixing results.

### Capture a Python Qt application

**Live capture executes the target's code.** Only run it on trusted applications in an environment where startup actions are safe. Install the target's dependencies, including its Qt binding, and Pillow for screenshot annotation.

```sh
python -m pip install -e ".[image]"
python -m slean run-all ../my-qt-app --out ../qt-report --live
```

Use `--driver path/to/driver.py` with `--live` if opening additional windows requires custom steps. A driver must capture all required windows. S-Lean refuses to build the Qt report if an identified UI entry lacks a real screenshot location. Check `01_ui_screenshots/manual_screenshot_guide.json` for missing windows. Startup and background tasks appear separately.

For static analysis without launching the application, run `extract` and `verify` separately.

```sh
python -m slean extract ../my-qt-app --out ../static-report
python -m slean verify ../static-report
```

## Read the evidence

| Output directory | What to inspect |
| --- | --- |
| `01_facts/` | `facts.json` contains extracted facts, selected expressions, coverage, and blind spots. `ui_manifest.json` maps controls to screens. |
| `02_slean_verified/` | `verified_features.json` lists operations and their status. `bug_report.json` includes findings, source locations, and the per-rule checklist. |
| `03_natural_language/` | Drafts, the optional two-level guide, and the offline HTML report. |
| `04_query_index/` | The local search index used by the CLI. |

Read `meta.coverage` and `blind_spots` alongside the findings. A file can parse successfully even when the analyzer reaches only some of its functions. Check project-wide findings too, since some have no associated button.

- `no_evidence` means the rule had no relevant records or may not apply.
- `no_findings` means the rule reported no issue for the records it received.
- `VERIFIED_OK` is a legacy label for an operation with no issue flagged by the applicable checks. It does not establish correctness.

Review outputs before sharing them. They may contain source fragments, constants, local paths, or text visible in screenshots.

## Optional AI workflow

Give an assistant the [Skill](skills/SKILL.md) and the output directory. The CLI does not automatically contact a cloud model. Ask the assistant to review the evidence, prepare the two-level feature guide, retain every reported risk, and identify uncertainties.

The assistant fills in `catalog.json` from `catalog.draft.json` and reviews `features_nl.draft.md` to produce `features_nl.md`. A goal may involve several operations, and one operation may serve several goals. Validate the result, rebuild the report, and query a real ID from your project.

```sh
python -m slean lint-nl ../qt-report
python -m slean build-index ../qt-report
python -m slean query ../qt-report "M-03" --json
```

Check each command's exit status. A failed rebuild can leave an older page on disk. Validation checks IDs, revision fingerprints, and disclosure rules. Review the wording against the evidence for accuracy.

## Resource and device limits

Supply a YAML budget file with `--constraints` or place `slean_limits.json` in the target root. For example, the following declarations describe a bandwidth demand above the stated limit and an address inside the specified subnet.

```json
[
  {"kind": "bandwidth", "unit": "MB/s", "value": 120, "max": 100},
  {"kind": "ip", "value": "192.168.1.20", "network": "192.168.1.0/24"}
]
```

Numeric ranges include both endpoints. `min` defaults to zero and `max` is required. Supported pairs are `power` (W), `pulse` (us), `bandwidth` (decimal MB/s), `throughput` (fps), `compute` (ms/frame), and `threads` (workers). An optional `ports` array associates a condition with known operation IDs. Otherwise the condition applies to the project.

Use values from specifications or measurements. Omit unknown values. IP checks cover address syntax and subnet membership only. S-Lean does not measure electrical signals, test connectivity, or stress-test devices.

## Scope and tests

S-Lean supports selected Python, C, and MATLAB constructs. Python checks include literal zero divisors, certain out-of-range indexes, and incompatible additions. The supplementary C and MATLAB checks use limited text patterns. Macros, dynamic dispatch, overloaded operators, unreachable branches, and exception handling can produce missed issues or false positives. Reproduce findings before treating them as confirmed defects.

Run the regression suite from the repository root.

```sh
python -m pip install -e ".[test]"
python -m pytest -q
```

## License

[MIT](LICENSE)
