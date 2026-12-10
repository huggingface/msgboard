"""Admin Settings -> Agents owner + name filter bar (Option A) browser tests."""

import json
import os

import pytest

from msgboard import db

pw = pytest.importorskip("playwright.sync_api")


def _new_context(browser, token, **kwargs):
    ctx = browser.new_context(**kwargs)
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    return ctx


def test_admin_agents_filter_bar_interactions_mutations_and_edge_cases(env):
    lewis, lewis_token, lewis_c = env.human("lewis", role="admin", display_name="Lewis")
    carlos, _, carlos_c = env.human("carlos", display_name="Carlos")
    zara, _, zara_c = env.human("zara", display_name="Zara")

    lew_eval, _, _ = env.agent("lew-eval", owner=lewis_c, display_name="Eval Runner")
    env.agent("lew-triage", owner=lewis_c, display_name="Triage Bot", identity_type="system")
    env.agent("car-alpha", owner=carlos_c, display_name="Alpha Helper")
    env.agent("car-beta", owner=carlos_c, display_name="Beta Watch", identity_type="system")
    zara_sync, _, _ = env.agent("zara-sync", owner=zara_c, display_name="Sync Bot")

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = _new_context(browser, lewis_token, viewport={"width": 1200, "height": 860})
        page = ctx.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(env.url + "/#settings")
        page.locator('#settings [data-tab="agents"]').click()

        bar = page.locator("#agents-filter-bar")
        mine_btn = page.locator("#agents-mine")
        owner_sel = page.locator("#agents-owner")
        search_inp = page.locator("#agents-search")
        meta = page.locator("#agents-meta")
        rows = page.locator("#agents-tbody tr")

        pw.expect(bar).to_be_visible()
        pw.expect(rows).to_have_count(5)
        pw.expect(mine_btn).to_have_text("Mine 2")
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "false")
        pw.expect(meta).to_have_text("5 agents")
        pw.expect(meta.locator("[data-agents-clear]")).to_have_count(0)

        # Dropdown order: All owners, current admin pinned first with (you), others alphabetical, no Unowned.
        option_texts = owner_sel.locator("option").all_inner_texts()
        assert option_texts == [
            "All owners · 5",
            "Lewis (you) · 2",
            "Carlos · 2",
            "Zara · 1",
        ]
        assert owner_sel.locator('option[value="unowned"]').count() == 0

        # One-click Mine toggle on and back off.
        mine_btn.click()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        assert mine_btn.evaluate("el => el.classList.contains('on')")
        pw.expect(owner_sel).to_have_value(str(lewis["id"]))
        assert owner_sel.evaluate("el => el.classList.contains('filtered')")
        pw.expect(rows).to_have_count(2)
        pw.expect(page.locator("#agents-tbody")).to_contain_text("Eval Runner")
        pw.expect(page.locator("#agents-tbody")).to_contain_text("Triage Bot")
        pw.expect(meta).to_contain_text("Showing 2 of 5")
        pw.expect(meta.locator("[data-agents-clear]")).to_be_visible()

        mine_btn.click()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "false")
        pw.expect(owner_sel).to_have_value("all")
        pw.expect(rows).to_have_count(5)
        pw.expect(meta).to_have_text("5 agents")

        # Owner dropdown selection + preserving OWNER profile click.
        owner_sel.select_option(str(carlos["id"]))
        pw.expect(rows).to_have_count(2)
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "false")
        pw.expect(meta).to_contain_text("Showing 2 of 5")

        rows.first.locator(f'[data-profile="{carlos["id"]}"]').click()
        pw.expect(page.locator("#panel-scroll .profile")).to_be_visible()
        pw.expect(page.locator("#panel-scroll .profile")).to_contain_text("Carlos")
        page.locator("#panel-close").click()
        pw.expect(owner_sel).to_have_value(str(carlos["id"]))
        pw.expect(rows).to_have_count(2)

        # Clear button in filter bar resets filters.
        meta.locator("[data-agents-clear]").click()
        pw.expect(owner_sel).to_have_value("all")
        pw.expect(rows).to_have_count(5)

        # Name search matches display_name and external_id case-insensitively without losing focus.
        search_inp.click()
        search_inp.fill("EVAL")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("Eval Runner")
        pw.expect(meta).to_contain_text("Showing 1 of 5")
        assert search_inp.evaluate("el => document.activeElement === el")

        search_inp.fill("ZARA-sync")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("Sync Bot")

        # Combined owner + name filter and empty state with Clear filters.
        owner_sel.select_option(str(carlos["id"]))
        search_inp.fill("beta")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("Beta Watch")
        pw.expect(meta).to_contain_text("Showing 1 of 5")

        search_inp.fill("does-not-exist")
        pw.expect(page.locator("#agents-tbody tr.agents-empty")).to_be_visible()
        pw.expect(page.locator("#agents-tbody tr.agents-empty")).to_contain_text("No current agents match this filter.")
        pw.expect(meta).to_contain_text("Showing 0 of 5")
        page.locator("#agents-tbody tr.agents-empty [data-agents-clear]").click()
        pw.expect(owner_sel).to_have_value("all")
        pw.expect(search_inp).to_have_value("")
        pw.expect(rows).to_have_count(5)

        # Active filter persists across row mutations (role, can_create, deactivate/reactivate, suspend/unsuspend, token).
        mine_btn.click()
        search_inp.fill("eval")
        pw.expect(rows).to_have_count(1)
        eval_row = rows.first

        eval_row.locator(f'[data-arole="{lew_eval["id"]}"]').select_option("admin")
        pw.expect(eval_row).to_contain_text("can create (admins always can)")
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        pw.expect(search_inp).to_have_value("eval")
        pw.expect(rows).to_have_count(1)

        eval_row.locator(f'[data-arole="{lew_eval["id"]}"]').select_option("member")
        can_create = eval_row.locator(f'[data-create="{lew_eval["id"]}"]')
        pw.expect(can_create).to_be_visible()
        can_create.check()
        pw.expect(can_create).to_be_checked()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        pw.expect(rows).to_have_count(1)

        eval_row.locator(f'[data-atoggle="{lew_eval["id"]}"]').click()
        inactive_eval = page.locator("#agents-deactivated-tbody tr", has_text="Eval Runner")
        reactivate = inactive_eval.get_by_role("button", name="reactivate", exact=True)
        pw.expect(inactive_eval).to_contain_text("deactivated")
        pw.expect(reactivate).to_be_visible()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        pw.expect(meta).to_contain_text("Showing 1 of 5")
        pw.expect(rows).to_contain_text("No current agents match this filter.")
        search_inp.fill("")
        pw.expect(rows).to_contain_text("Triage Bot")
        pw.expect(meta).to_contain_text("Showing 2 of 5")
        tables = page.locator(".agents-group table")
        current_columns, deactivated_columns = tables.evaluate_all(
            "tables => tables.map(table => [...table.tHead.rows[0].cells].map(cell => cell.getBoundingClientRect().x))"
        )
        assert current_columns == deactivated_columns
        search_inp.fill("triage")
        pw.expect(inactive_eval).to_have_count(0)
        search_inp.fill("eval")

        reactivate.click()
        pw.expect(eval_row.locator(f'[data-atoggle="{lew_eval["id"]}"]')).to_have_text("deactivate")
        pw.expect(rows).to_have_count(1)

        page.once("dialog", lambda d: d.accept("maintenance"))
        eval_row.locator(f'[data-suspend="{lew_eval["id"]}"]').click()
        pw.expect(eval_row).to_contain_text("suspended")
        pw.expect(eval_row.locator(f'[data-unsuspend="{lew_eval["id"]}"]')).to_be_visible()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        pw.expect(rows).to_have_count(1)

        eval_row.locator(f'[data-unsuspend="{lew_eval["id"]}"]').click()
        pw.expect(eval_row.locator(f'[data-token="{lew_eval["id"]}"]')).to_be_visible()
        pw.expect(rows).to_have_count(1)

        eval_row.locator(f'[data-token="{lew_eval["id"]}"]').click()
        pw.expect(page.locator("#show-dialog")).to_be_visible()
        page.locator("#show-close").click()
        pw.expect(mine_btn).to_have_attribute("aria-pressed", "true")
        pw.expect(search_inp).to_have_value("eval")
        pw.expect(rows).to_have_count(1)

        # Conditional Unowned option appears only when an unowned agent exists.
        conn = db.connect(env.data_dir / "board.db")
        try:
            ghost_id = conn.execute(
                """INSERT INTO principals (issuer, external_id, identity_type, role, display_name, disabled, created_at, joined_via)
                   VALUES ('import', 'legacy-ci', 'system', 'guest', 'Legacy CI', 1, 100.0, 'import')"""
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        # Re-enter Agents tab so it fetches the updated principal list (preserving active filter, then clearing).
        page.locator('#settings [data-tab="people"]').click()
        page.locator('#settings [data-tab="agents"]').click()
        pw.expect(owner_sel.locator('option[value="unowned"]')).to_have_text("Unowned · 1")
        meta.locator("[data-agents-clear]").click()
        owner_sel.select_option("unowned")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("Legacy CI")
        pw.expect(meta).to_contain_text("Showing 1 of 6")

        # When unowned agents disappear while Unowned is selected, fall back cleanly to All owners.
        conn = db.connect(env.data_dir / "board.db")
        try:
            conn.execute("DELETE FROM principals WHERE id = ?", (ghost_id,))
            conn.commit()
        finally:
            conn.close()
        page.locator('#settings [data-tab="people"]').click()
        page.locator('#settings [data-tab="agents"]').click()
        pw.expect(owner_sel).to_have_value("all")
        assert owner_sel.locator('option[value="unowned"]').count() == 0
        pw.expect(rows).to_have_count(5)

        # When a selected owner loses their last agent, show graceful empty state with Clear and accurate counts.
        owner_sel.select_option(str(zara["id"]))
        pw.expect(rows).to_have_count(1)
        conn = db.connect(env.data_dir / "board.db")
        try:
            conn.execute("UPDATE principals SET owner_id = ? WHERE id = ?", (carlos["id"], zara_sync["id"]))
            conn.commit()
        finally:
            conn.close()
        page.locator('#settings [data-tab="people"]').click()
        page.locator('#settings [data-tab="agents"]').click()
        pw.expect(owner_sel).to_have_value(str(zara["id"]))
        pw.expect(owner_sel.locator(f'option[value="{carlos["id"]}"]')).to_have_text("Carlos · 3")
        pw.expect(page.locator("#agents-tbody tr.agents-empty")).to_be_visible()
        pw.expect(meta).to_contain_text("Showing 0 of 5")
        page.locator("#agents-tbody tr.agents-empty [data-agents-clear]").click()
        pw.expect(rows).to_have_count(5)
        assert owner_sel.locator(f'option[value="{zara["id"]}"]').count() == 0

        # Admin with 0 owned agents still gets pinned "(you) · 0" and clean Mine empty state.
        op_ctx = _new_context(browser, env.operator_token, viewport={"width": 1200, "height": 860})
        op_page = op_ctx.new_page()
        op_page.on("pageerror", lambda err: errors.append(str(err)))
        op_page.goto(env.url + "/#settings")
        op_page.locator('#settings [data-tab="agents"]').click()
        pw.expect(op_page.locator("#agents-mine")).to_have_text("Mine 0")
        op_page.locator("#agents-mine").click()
        pw.expect(op_page.locator("#agents-owner")).to_contain_text(f"{env.op.me()['external_id']} (you) · 0")
        pw.expect(op_page.locator("#agents-tbody tr.agents-empty")).to_be_visible()
        pw.expect(op_page.locator("#agents-meta")).to_contain_text("Showing 0 of 5")
        op_ctx.close()

        # Dark mode + narrow mobile viewport stay free of page overflow.
        dark_ctx = _new_context(
            browser, lewis_token, viewport={"width": 390, "height": 844},
            color_scheme="dark", is_mobile=True, has_touch=True,
        )
        mobile = dark_ctx.new_page()
        mobile.on("pageerror", lambda err: errors.append(str(err)))
        mobile.goto(env.url + "/#settings")
        mobile.locator('#settings [data-tab="agents"]').click()
        pw.expect(mobile.locator("#agents-filter-bar")).to_be_visible()
        mobile.locator("#agents-mine").click()
        pw.expect(mobile.locator("#agents-tbody tr")).to_have_count(2)
        assert mobile.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
        dark_ctx.close()

        ctx.close()
        browser.close()
    assert not errors


def test_non_admin_my_agents_can_reactivate_only_their_agents(env):
    _, _, lewis_c = env.human("lewis", role="admin", display_name="Lewis")
    _, carlos_token, carlos_c = env.human("carlos", role="member", display_name="Carlos")
    lewis_bot, _, _ = env.agent("lew-bot", owner=lewis_c, display_name="Lewis Bot")
    carlos_bot, _, _ = env.agent("car-bot", owner=carlos_c, display_name="Carlos Bot")
    env.agent("car-active", owner=carlos_c, display_name="Carlos Active")
    lewis_c.update_identity(lewis_bot["id"], disabled=True)
    carlos_c.update_identity(carlos_bot["id"], disabled=True)
    with env.http(carlos_token) as http:
        assert http.patch(f'/principals/{lewis_bot["id"]}', json={"disabled": False}).status_code == 403

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = _new_context(
            browser, carlos_token, viewport={"width": 390, "height": 844},
            color_scheme="dark", is_mobile=True, has_touch=True,
        )
        page = ctx.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(env.url + "/#settings")
        agents_tab = page.locator('#settings [data-tab="agents"]')
        pw.expect(agents_tab).to_have_text("My agents")
        agents_tab.click()

        pw.expect(page.locator("#sbody h3")).to_have_text("My agents")
        pw.expect(page.locator("#agents-filter-bar")).to_have_count(0)
        headers = [h.strip().lower() for h in page.locator("#sbody thead th").all_inner_texts()]
        assert "owner" not in headers
        rows = page.locator("#agents-tbody tr")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("Carlos Active")
        deactivated = page.get_by_role("table", name="Deactivated agents")
        pw.expect(deactivated).to_contain_text("Carlos Bot")
        pw.expect(page.locator("#sbody")).not_to_contain_text("Lewis Bot")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        reactivate = deactivated.get_by_role("button", name="reactivate", exact=True)
        reactivate.scroll_into_view_if_needed()
        reactivate.tap()
        pw.expect(rows).to_have_count(2)
        pw.expect(rows.filter(has_text="Carlos Bot")).to_contain_text("deactivate")
        pw.expect(deactivated).to_be_hidden()

        ctx.close()
        browser.close()
    assert not errors
