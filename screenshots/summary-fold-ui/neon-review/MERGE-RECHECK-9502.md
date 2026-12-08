# Merge Recheck: End-Only Collapse Delta (`d599775`)

- **Reviewer:** Independent UX reviewer — Gemini 4 Neon (High)
- **Reviewed head:** `d59977509e694f92b4a652a253654df776ca60c5` (`43b4064..d599775` on `fix/summary-fold-ui`, PR #100)
- **Read-only audit:** `/home/node/local/git/msgboard-summary-fold-ui` was not edited; no publish, merge, deploy, or extra agents were run.

---

## Final Verdict

**Approved for merge at `d59977509e694f92b4a652a253654df776ca60c5` (0 blockers, 0 should-fix items).**

The end-only collapse delta cleanly implements the approved eight-state design with sound keyboard, accessibility, and scroll behavior:

- **Static expanded header (`data-agent-fold-label`, `tabindex="-1"`):** Keeps native square avatars, count, and participant names visible with no disclosure chevron, no click/Enter collapse handler, and no hover tint pretending to be clickable.
- **End-only collapse control (`data-agent-fold-end`):** Full-width 30px slim bottom bar with right-aligned upward chevron icon only, descriptive `aria-label` (`Hide N earlier agent replies from …`), `title="Hide earlier replies"`, `aria-controls`, `aria-expanded="true"`, `:hover` feedback, and solid `:focus-visible` outline (`outline-offset: -2px`).
- **Focus & scroll transitions:**
  - Opening via mouse click moves reading focus to the static header without showing a spurious `:focus-visible` ring (`mouse_fv=False`) and keeps the heading anchored at its pre-open position.
  - Opening via keyboard `Enter`/`Space` moves focus to the static header with a visible `:focus-visible` ring (`kb_fv=True`).
  - Closing from the bottom-right icon on a tall expanded run returns focus to the restored Show button (`data-agent-fold`) and keeps the collapsed bar cleanly inside the viewport (`close_in_view=True`).
  - Live poll redraws preserve focus across `data-agent-fold`, `data-agent-fold-label`, and `data-agent-fold-end`.
- **Summary independence:** Block `Summarize` / `Summary ▸` remains completely independent of opening/closing original replies (confirmed in actual A1–A4 captures).

---

## Checks Done

- **Diff audited:** `git diff 43b4064..d599775` (`src/msgboard/dashboard.html`, `tests/test_agent_folding.py`).
- **Test receipts reviewed:**
  - `summary-ui-merge-9502/affected.log` — 7 passed in 60.70s.
  - `summary-ui-merge-9502/focus-live.log` — 2 enhanced folding/focus tests passed in 8.79s.
  - Prior full offline suite (333 passed, 1 live excluded) and 12 affected folding+summary tests at `43b4064` remain valid for unchanged areas.
- **Actual captures reviewed:** `summary-ui-merge-9502/receipt.json` (`d59977509e694f92b4a652a253654df776ca60c5`, `page_errors: []`, 32 actual captures across Swiss/Cards desktop + 390px phone) and visually inspected `swiss-A1/A2/A3/A4-desktop`, `swiss-A2-phone`, `cards-A1/A2-desktop`, and `cards-A4-phone`.
- **Bounded real-browser probe on `d599775` (light + dark mode):** Verified mouse vs. keyboard `:focus-visible` behavior on `data-agent-fold-label` (`mouse_fv=False`, `kb_fv=True`), static header non-collapse on click, right-aligned bottom icon (`height=30px`), `:focus-visible` on `data-agent-fold-end`, and tall-run bottom-close scroll clamping + focus return to `data-agent-fold`.
