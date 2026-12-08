# Independent UX Review: Collapsed-Agent Replies (PR #100 at `50799c1`)

**Scope:** Read-only UX review and code-native HTML/CSS/Playwright mock-ups over the real local `msgboard` app using synthetic messages. The product branch (`/home/node/local/git/msgboard-summary-fold-ui` at `50799c1`) was not edited, merged, or deployed.

- **Interactive visual comparison (self-contained, zoom + Escape, copyable feedback):** `comparison.html`
- **All baseline & mock-up screenshots (Swiss & Cards, desktop & 390px phone):** `assets/`

---

## 1. Candid UX Review: What Is Confusing Today

The current PR #100 collapse design has four concrete problems — one structural and three visual/behavioral:

1. **Keeping the *first* and *last* agent replies open splits one burst into three confusing pieces.**
   In practice, the first agent reply is usually boilerplate (*"Starting checks…"*). Leaving it open above a bordered box makes the collapsed box look like a nested sub-thread or attachment *inside* the first agent message (exactly what Thom flagged in #9132). Worse, a 4-reply agent burst shows up as **"2 more agent replies"**, forcing the reader to do mental math (`1 + 2 + 1`) just to know how much happened.
2. **The container looks like a heavy callout card, not a compact disclosure control.**
   The 3px inset left bar (`box-shadow: inset 3px 0`), tall 56px two-line box, and obscure double-chevron (`⌃/⌄` — which reads like a sort/select icon) add visual weight without clarity. When expanded, PR #100 wraps two short replies in **two** heavy collapse bars (plus the `9206-user.png` earlier build suffered a broken vertical word-wrap on the bottom bar).
3. **Avatar styling breaks msgboard's own visual grammar.**
   Msgboard distinguishes agents (square avatars) from people (round avatars). PR #100 forced `.agent-fold-avatars .avatar` to `border-radius: 50%` with `margin-right: -5px` overlap — turning agent avatars into circles in **Swiss**, while **Cards** kept them square so they collided into each other with overlapping borders.
4. **Expand and Summarize fight each other in the same bar.**
   In the collapsed row, the bordered **`Summarize`** button is the loudest visual element, while **`2 more agent replies`** looks like a static card title. Readers cannot tell at a glance that clicking the left opens the original messages instantly, while clicking the right asks an agent to generate a shared summary (especially when a `Summarize thread` button or `Thread summary` card is already sitting right above it).

---

## 2. Recommended Interaction (Plain Language)

Adopt Thom's #9177 direction — **keep only the latest agent reply visible**, and fold all earlier replies in that run into one compact, visibly bounded strip directly above it:

- **What folds:** Consecutive foldable agent replies of **3 or more** fold all earlier replies (`run.slice(0, -1)`) and keep only the latest reply (`run[run.length - 1]`) visible below. Runs of 1–2 replies stay unfolded so a collapse bar never hides just one message. *(If the team prefers a higher bar of 4+ replies, hiding 3+ earlier, that is a one-character threshold change; 3+ preserves the old minimum of 2 hidden messages.)*
- **What never folds (hard boundaries):** Human replies, service-account (`system`) messages, the thread root, and any agent reply that `@mentions` the current viewer always stay visible and split runs.
- **Compact, bounded closed state:** One crisp ~36px bordered strip (`▸ [avatars] 3 earlier replies · Builder, Reviewer`), separated cleanly by margin and a 1px hairline border from adjacent messages. No decorative vertical bar, no big card padding, and native square agent avatars with a 2px gap (matching `.replies .faces`).
- **Clear separation between Expand and Summary:**
  - **Left (primary):** `▸ [avatars] 3 earlier replies · Builder, Reviewer` — instant local toggle to read the original messages. No agent call, no shared state change.
  - **Right (secondary, quiet):** Hairline-separated **`Summarize`** (requests a human-triggered shared summary via the user's configured agent) or **`Summary ▾`** when a shared block summary already exists (toggles the summary card directly below the bar while the original messages can stay closed). Inside an open block summary, show **`Refresh`** instead of duplicating `Hide summary`.
- **Understandable closing control when open:** The bounded frame opens downward around the earlier replies. Clicking either the top bar (`▾`) or a slim, single-line 32px bottom footer (**`▴ Hide 3 earlier replies`**, `white-space: nowrap`, no duplicate avatars or `Summarize` button) closes the block and keeps the reader's place.

### One real product decision (`D2` in `comparison.html`)
- **D2 B (Recommended):** Keep the quiet hairline-separated `Summarize` / `Summary ▾` action on the right of the fold bar. Keeps per-block summarization one click away for long multi-burst threads while visually subordinating it to Expand.
- **D2 C (Alternative — Pure fold bar):** Remove `Summarize` from the fold bar entirely (`Show` / `Hide` only) and let **`Summarize thread`** in the panel header handle summarization. Cleaner bar if per-block summaries are not needed while folded.

---

## 3. Deliverables & Verification

All screenshots were captured directly from the live local `msgboard` server (`Env` fixture + pinned CDN helper, synthetic messages) via Playwright at 2× scale in **Swiss** and **Cards** at desktop (`1100×820`) and touch phone (`390×844`), with zero page errors and zero horizontal overflow:

- `comparison.html` — self-contained single-file comparison sheet (opens locally via `file://`, zero external requests, click-to-zoom modal with Escape & focus restoration, interactive choice/note export with textarea fallback). Verified in Playwright at 1280px desktop and 390px phone.
- `capture_mockups.py` / `build_comparison.py` — reproducible scripts for the captures and review sheet.
- `assets/` — 23 PNG screenshots (`current` baseline at `50799c1`, `proposed` closed/open/detail/summary, and `alt` pure fold bar across Swiss & Cards, desktop & 390px phone) + `assets/receipt.json`.

---

## 4. Implementation Note: Switching Folded Source to All-But-Last

If the team approves **D1 B**, the change is small and stays almost entirely in `src/msgboard/dashboard.html` plus tests and `guide.py` (no database or API schema change is needed):

1. **Grouping & threshold (`foldableAgentRun`, `renderThread`, `dashboard.html:9257–9347`):**
   - Change `foldableAgentRun(run)` from `run.length >= 4` to `run.length >= 3` (keeps the same minimum of 2 folded replies) — or leave at `>= 4` if preferred.
   - Replace `const middle = run.slice(1, -1)` with `const earlier = run.slice(0, -1)` and `const latest = run[run.length - 1]`.
   - Render the `.agent-fold` `<section>` **before** `latest` (stop rendering `run[0]` above the fold). Keeping the `.agent-fold` root class preserves theme-specific rules such as `[data-theme="ruled"] #panel-scroll:has(> .thread-count + :is(.msg, .agent-fold))` and `#panel-scroll > .agent-fold::after { display: none; }`.
   - Use `.avatar.xs` with `gap: 2px` (remove the `border-radius: 50%` and negative margin overrides) and remove `box-shadow: inset 3px 0`.
   - Ensure the slim bottom closing button (`.agent-fold-end`) has `white-space: nowrap` and single-line flex layout so narrow widths or theme rules cannot stack words vertically.

2. **Block-summary scope & cache keys (`renderThread`, `requestThreadSummary`, `sharedSummaryHTML`, `src/msgboard/summaries.py`):**
   - Backend `src/msgboard/summaries.py` (lines 170–183) already accepts any 1–1000 consecutive agent reply IDs and derives `scope_key = f"block:{ids[0]}"`. No backend change is required.
   - In `dashboard.html:9326` and `9577–9579`, change the block key and `message_ids` from `run[1].id` / `run.slice(1, -1)` to `earlier[0].id` (`run[0].id`) / `run.slice(0, -1)`.
   - **Cache & growth behavior:**
     - Old block summaries keyed on `block:${run[1].id}` will simply stop matching (desired, since they did not cover `run[0]`).
     - When a new agent reply arrives at the end of a run, the previous `latest` rolls into `earlier` while `earlier[0].id` (and `scope_key`) stays stable, so `sharedSummaryHTML` naturally shows `· 1 newer`.
     - If `run[0]` is deleted, the backend invalidates the old summary and the new `run[0]` gets a clean key.
   - If using the **Summary ▾** toggle on the bar when a block summary is ready, remove the redundant `Hide summary` link inside `.shared-summary-head` for block summaries and put `Refresh` there instead. (If **D2 C** is chosen, omit `summaryButtonHTML(key)` from the fold bar.)

3. **Source links & reveal navigation (`openThread`, `jumpTo`, `renderThread`, `dashboard.html:9206, 9318, 10733`):**
   - Jumping to `#msg/<id>` (including `[source](#msg/<id>)` links inside summaries) passes `revealId` into `openThread` (`agentExpanded = new Set([revealId])`).
   - Check `const open = earlier.some((m) => panel.agentExpanded.has(m.id))` instead of `run.some(...)` (and add `earlier` IDs when open). That way:
     - Linking to any folded message (`run[0]` through `run[run.length - 2]`) still expands the block and flashes/scrolls to the target.
     - Linking directly to the already-visible `latest` reply (`run[run.length - 1]`) does **not** unnecessarily expand the earlier block.

4. **Focus & scroll stability (`keepThreadPosition`, `toggleAgentFold`, `dashboard.html:9260–9297`):**
   - Keep `keepThreadPosition`'s existing expanded-group guard (anchor on the visible `.msg` inside `.agent-fold-messages:not([hidden])`, not the offscreen header) so live polling or background summary completion never jumps scroll while reading inside an expanded block.
   - Keep `toggleAgentFold` restoring focus to `[data-agent-fold="${id}"]` with `{ preventScroll: true }` after closing from either the top toggle or the slim bottom `Hide` button, and clamping scroll position cleanly when collapsing a tall expanded run from the bottom footer so the collapsed strip lands cleanly in view.

5. **Tests & docs to update when implementing:**
   - `tests/test_agent_folding.py` (update visible/hidden expectations from `[a1, a4]` visible / `[a2, a3]` hidden to `[a4]` visible / `[a1, a2, a3]` hidden, plus 3-reply threshold if adopted, and link-to-`a1` reveal + link-to-`a4` stays collapsed).
   - `tests/test_summary_ui.py` (update `block_key` to `block:{replies[0]["id"]}` and `source_ids` to `replies[:-1]`).
   - `src/msgboard/guide.py` lines 168–172 (update plain-language description from "first and last stay visible" to "only the latest reply stays visible").
