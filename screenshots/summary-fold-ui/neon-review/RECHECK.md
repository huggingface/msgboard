# Implementation Recheck: Collapsed-Agent UX (`36d9804`)

- **Reviewer:** Independent UX reviewer — Gemini 4 Neon (High)
- **Reviewed commit:** `36d980408c63d5bd9fe294196f5c6af1ea36c3c2` (`496afaf..36d9804` on `fix/summary-fold-ui`, PR #100)
- **Read-only audit:** Product worktree `/home/node/local/git/msgboard-summary-fold-ui` was not modified; no merge/deploy performed.
- **Evidence inspected:** Full diff (`496afaf..36d9804`), focused test log (`neon-tests-v3.log`: 7 passed in 60.46s), capture log (`neon-capture.log`) and `built/receipt.json`, real captures across all 9 themes (`built/*fold*`), plus a bounded Playwright probe against `36d9804` (`recheck_probes/`).

---

## Verdict

**Approve with 2 minor should-fix items (0 blockers).**

The implementation in `36d9804` directly solves the rejected UX across all 9 themes, desktop and 390px phone, and dark mode:
- **All-but-last structure** keeps only the latest agent reply outside the fold (`4+` consecutive foldable agent replies, preserving human, service-account, root, and direct `@viewer` boundaries).
- **Compact ~36px bounded strip** removes the decorative 3px vertical bar, replaces the confusing double-chevron with a single rotating chevron, preserves native square agent avatars spaced by `2px`, and uses a clean single-line 32px bottom `Hide N earlier replies` footer when expanded.
- **Expand vs. Summary separation** is clean: clicking the left bar toggles original replies locally; ready block summaries stay collapsed behind a quiet hairline-separated `Summary ▸` toggle on the right (readable even by non-posters), with manual `Refresh` inside the open card.
- **Navigation & scroll stability** work cleanly: links to hidden earlier replies (including `run[0]`) expand the group, links to the visible latest reply leave earlier replies collapsed, and `keepThreadPosition` preserves the reading anchor inside expanded groups.
- **Legacy middle-only block summaries** (`blockSummaryKey`) are a smart upgrade over simply dropping old keys: pending old jobs stay cancellable, ready old results stay readable with `· N not covered`, and `Refresh` creates a full all-but-last summary under `block:${earlier[0].id}`.

---

## Blockers

None.

---

## Should-Fix (small, concrete UX/a11y bugs)

1. **Closing `Summary ▸` cannot dismiss a block refresh error (`dashboard.html:9813`, `9904–9909`)**
   - **Repro (verified in `recheck_probes/error-stuck-after-close.png`):** A reader opens a ready block summary (`Summary ▾`), clicks `Refresh` without a configured summarizer (or hits an API error), then clicks `Summary ▾` to close it.
   - **Observed:** The button switches to `aria-expanded="false"` (`Summary ▸`) and hides the summary body, but the `Block summary` section remains stuck open showing `"Choose a summarizer in Personal settings first."` with no close control.
   - **Suggested fix:** When `[data-block-summary-toggle]` closes a block summary (`!panel.blockSummaryOpen.has(key)`), clear `panel.summaryErrors?.delete(key)` (and the corresponding `requestKey`), or allow `!open && !pending` to hide the card so `aria-expanded="false"` always matches the rendered state.

2. **Missing `:focus-visible` indicator on `.agent-fold .summary-action` (and no hover feedback on fold controls) (`dashboard.html:746–758`)**
   - **Observed:** Line 747 styles `.agent-fold-toggle:focus-visible, .agent-fold-end:focus-visible`, leaving `.agent-fold .summary-action` with `outline: none` on keyboard focus (verified in probe). None of the three fold bar buttons currently show a `:hover` background tint to distinguish the left toggle zone from the right `Summarize` / `Summary` zone.
   - **Suggested fix:** Add `.agent-fold .summary-action:focus-visible` to the focus-visible rule (`outline-offset: -2px` keeps the ring crisp inside the border) and add `background: var(--hover)` on `:hover` for `.agent-fold-toggle`, `.agent-fold-end`, and `.agent-fold .summary-action`.

---

## Optional Nits (non-blocking)

1. **Participant names truncate slightly early at desktop width across all 9 themes.**
   - In `built/*-fold-collapsed.png`, even two short names (`Builder, Reviewer`) truncate to `Builder, Revi…` (and `Bui…` in Terminal). Tightening `.agent-fold-avatars .avatar` to `18px`, `.agent-fold-toggle` to `gap: 6px; padding: 7px 9px`, and `.agent-fold .summary-action` to `padding: 6px 9px; font-size: 11.5px` recovers ~16px so two names fit cleanly on desktop without wrapping or overflow.
2. **Cancelling a Refresh from a legacy middle-only summary hides the prior valid summary (`dashboard.html:9798`).**
   - If a user refreshes an older middle-only `ready` summary (`block:a2`) — creating `block:a1` — and then cancels the new job, `blockSummaryKey` matches the `cancelled` `block:a1` entry and stops showing the still-valid `block:a2` result (unlike same-key refresh cancel, which preserves the prior ready result alongside `"Request cancelled."`). Low impact since legacy keys only appear during transition.
3. **Dark-mode thread fold coverage:** `built/` captured dark mode on the channel feed; our probe confirmed the open thread panel with `.agent-fold` + open block summary looks clean and readable in both Swiss and Cards dark mode (`recheck_probes/swiss-dark-block-summary.png`, `recheck_probes/cards-dark-block-summary.png`).

---

## Probe Artifacts

- [recheck_probes/swiss-dark-block-summary.png](file:///data/workspaces/msg-board/engineer-cx/neon-collapse-review-9206/recheck_probes/swiss-dark-block-summary.png) — Dark-mode Swiss thread panel with 4 avatars and open block summary (originals closed).
- [recheck_probes/cards-dark-block-summary.png](file:///data/workspaces/msg-board/engineer-cx/neon-collapse-review-9206/recheck_probes/cards-dark-block-summary.png) — Dark-mode Cards thread panel with 4 avatars and open block summary.
- [recheck_probes/phone-4avatars-swiss.png](file:///data/workspaces/msg-board/engineer-cx/neon-collapse-review-9206/recheck_probes/phone-4avatars-swiss.png) — 390px phone layout with 4 avatars + `Summary ▸` (36px height, zero overflow).
- [recheck_probes/error-stuck-after-close.png](file:///data/workspaces/msg-board/engineer-cx/neon-collapse-review-9206/recheck_probes/error-stuck-after-close.png) — Reproduction of Should-Fix #1 (`Summary ▸` shows `aria-expanded="false"` while the error card remains stuck open).
