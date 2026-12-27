# Factory Bead Auto-Label Gate (Jev Gate 16)

`factory-ctl bead create` includes an optional, fail-closed Jev Gate 16 (`bead_auto_label`) that decides whether a newly created bead may receive the `auto-factory` label for autonomous worker spawning.

## Defaults and Record-Only Safety

- **Default OFF:** `DEFAULT_ACTIVE_GATES["bead_auto_label"]` is `False`. Without `--auto-label-jev` and without enabling `bead_auto_label` in `gates.json`, `factory-ctl bead create` never calls Jev and never adds `auto-factory`.
- **`create/SKILL.md` preserved:** Both `codex-skills/.agents/skills/create/SKILL.md` and `claude-skills/.claude/skills/create/SKILL.md` remain record-only by default and do not pass `--auto-label-jev` or `auto-factory`.
- **Opt-in config toggle:** Enable or disable the gate persistently via:
  ```bash
  factory-ctl config gate bead_auto_label on
  factory-ctl config gate bead_auto_label off
  factory-ctl config gate bead_auto_label toggle
  ```
  Override per-process with `FACTORY_JEV_ACTIVE_GATES`.

## CLI Flags

```text
factory-ctl bead create \
  --repo <path> \
  --title <title> \
  [--body <description>] \
  [--acceptance <criteria>] \
  [--priority 0..4] \
  [--type bug|task] \
  [--label <label> ...] \
  [--auto-label-jev] \
  [--no-auto-label] \
  [--record-only] \
  [--proactive-config <path>] \
  [--gates-config <path>] \
  [--json | --plain]
```

- `--auto-label-jev`: Evaluate Gate 16 for this invocation even when `bead_auto_label` is off in `gates.json`.
- `--no-auto-label`: Hard opt-out. Skips Jev and strips `auto-spawn-label` (default `auto-factory`) even if `--auto-label-jev`, `gates.json`, or `--label auto-factory` was supplied.
- `--record-only`: Hard record-only opt-out. Same suppression precedence as `--no-auto-label`.
- `--acceptance`: Passed to both Gate 16 and `bd create --acceptance`.
- `--plain`: Emits a single concise human-readable line including `auto-label=<decision> (<reason>)` when evaluated or explicitly suppressed.
- `--json`: Emits full JSON output (also the default when neither flag is passed).

## Evaluation Precedence and Criteria

1. `--no-auto-label` -> skipped (`explicit_no_auto_label`), never calls Jev, strips `auto-factory`.
2. `--record-only` -> skipped (`record_only_semantics`), never calls Jev, strips `auto-factory`.
3. Gate disabled and `--auto-label-jev` not passed -> skipped (`gate_disabled`), never calls Jev.
4. Target repo matches `proactive.json` `disabled_repos` (by name or path via `is_repo_disabled`) -> `propose` (`repo_disabled_in_proactive`), never calls Jev, no label added.
5. `single_repo_scope` is `False` (when called directly via `gate16_bead_auto_label`) -> `propose` (`multi_repo_scope_blocked`), never calls Jev.
6. Jev Gate 16 evaluation (threshold `0.75`):
   - `auto_label_decision` (`Choice`: `auto_factory | propose | human_only`)
   - `has_concrete_scope_and_acceptance` (`Noul`): concrete file/component path and verifiable acceptance criteria within a single repository (not a vague placeholder UX ask).
   - `has_high_risk_or_human_gate` (`Noul`): secrets/SOPS/vault rotation, live production/hardware/physical ops, destructive data migrations, external-repo dependencies, or explicit human adjudication/approval gates.

## Fail-Closed Decision Matrix

- `has_high_risk_or_human_gate is True` OR `auto_label_decision == "human_only"` -> `action="human_only"`, `allow_auto_label=False` (`jev_human_only_or_high_risk`).
- `auto_label_decision == "auto_factory"` AND `has_concrete_scope_and_acceptance is True` AND `has_high_risk_or_human_gate is False` -> `action="auto_factory"`, `allow_auto_label=True` (`jev_safe_single_repo_auto_factory`).
- `auto_label_decision == "propose"` AND no unsure keys -> `action="propose"`, `allow_auto_label=False` (`jev_propose`).
- Any `Unsure` (`not_configured`, `timeout`, `circuit_open`, HTTP/parse error), sub-threshold confidence (`< 0.75`), missing concrete scope/acceptance, or raised exception -> `action="propose"`, `allow_auto_label=False` (`jev_unsure:<reason>`, `jev_propose_or_unsure`, or `jev_error:<ExcType>`). Bead creation still succeeds without adding `auto-factory`.

## Output Contract

Existing `bead create` JSON keys (`ok`, `repo`, `repo_path`, `issue_id`, `title`, `status`, `priority`, `issue_type`, `labels`, `dolt_pushed`, `warnings`, `recovery_actions`) are unchanged. Four additive keys are emitted:

- `auto_labeled`: boolean (`true` only when Gate 16 returned `auto_factory` with `allow_auto_label=true`).
- `auto_label_decision`: `"auto_factory" | "propose" | "human_only" | "skipped"`.
- `auto_label_reason`: machine-readable reason string.
- `auto_label_jev`: serialized `GateResult` dict (or fallback error dict) when evaluated or blocked by `disabled_repos`/`config_error`; `null` when skipped.

With `--plain`:

```text
Created dotfiles-abc [dotfiles] P2 bug labels=auto-factory auto-label=auto_factory (jev_safe_single_repo_auto_factory)
```
