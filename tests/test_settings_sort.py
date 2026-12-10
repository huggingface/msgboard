"""Settings sorting through real boards and the normal table controls."""

import json
import os
import re

import pytest

from msgboard.client import Client

pw = pytest.importorskip("playwright.sync_api")


def test_settings_column_sorting_keeps_filters_actions_and_raw_values(env, tmp_path):
    _, admin_token, admin = env.human("zara", role="admin", display_name="Zara")
    _, member_token, member = env.human("ana", display_name="Ana")
    bots = [env.agent(name, owner=owner, can_create_channels=create)
            for name, owner, create in [("gamma", admin, False), ("alpha", member, True), ("beta", admin, True)]]
    deactivated = [env.agent(name, owner=admin)[0] for name in ["old-z", "old-a"]]
    for bot in deactivated:
        admin.update_identity(bot["id"], disabled=True)
    channel = admin.create_channel("sort-check")
    for i in range(12):
        admin.post(channel["id"], f"Message {i}")
    for (_, _, bot), cursor in zip(bots, [12, 0, 2]):
        bot.activity_page(cursor, channels=[channel["id"]])

    labels = ["Sort 12", "Sort 2", "Sort 0"]
    for label, uses, expiry in zip(labels, [12, 2, 0], [3600, 7200, None]):
        invite = admin.create_invite(label=label, expires_in_seconds=expiry)
        for i in range(uses):
            with Client.join(env.url, invite["code"], f"joined-{uses}-{i}"):
                pass
    suspended = [env.agent(name)[0] for name in ["susp-z", "susp-a", "susp-m"]]
    for bot, reason in zip(suspended, ["Zulu", None, "Alpha"]):
        admin.suspend(bot["id"], reason)

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1440, "height": 960})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(admin_token) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#settings")
        table = page.locator("#sbody table").first
        rows = table.locator("tbody tr")

        def tab(name):
            page.locator(f'#settings [data-tab="{name}"]').click()
            pw.expect(table).to_be_visible()

        def sort(name, direction="ascending", keyboard=False):
            button = table.get_by_role("button", name="Sort by " + name, exact=True)
            if keyboard:
                button.focus()
                button.press("Enter")
                pw.expect(button).to_be_focused()
            else:
                button.click()
            pw.expect(button.locator("..")).to_have_attribute("aria-sort", direction)
            pw.expect(table.locator(".settings-sort-arrow")).to_have_count(1)

        def ids(column):
            return rows.evaluate_all("(rows, col)=>rows.map(r=>Number(r.cells[col].querySelector('[data-profile]').dataset.profile))", column)

        def labelled():
            return [r.locator("td").first.inner_text() for r in rows.all()
                    if r.locator("td").first.inner_text() in labels]

        # The default server order is unchanged until a heading is selected.
        tab("agents")
        pw.expect(table.locator(".settings-sort-arrow")).to_have_count(0)
        for name, count in [("agents", 6), ("people", 5), ("invites", 7), ("listening", 7), ("suspended", 5)]:
            tab(name)
            pw.expect(table.locator(".settings-sort-heading")).to_have_count(count)
            pw.expect(table.locator("th:empty .settings-sort-heading")).to_have_count(0)

        tab("invites")
        sort("Uses", keyboard=True)
        assert labelled() == ["Sort 0", "Sort 2", "Sort 12"]
        sort("Uses", "descending", keyboard=True)
        assert labelled() == ["Sort 12", "Sort 2", "Sort 0"]
        sort("Joined")
        assert labelled() == ["Sort 0", "Sort 2", "Sort 12"]
        for direction in ["ascending", "descending"]:
            sort("Expires", direction)
            assert labelled() == (["Sort 12", "Sort 2", "Sort 0"] if direction == "ascending"
                                  else ["Sort 2", "Sort 12", "Sort 0"])
        # Invalidation still targets the clicked row after a move, and preserves its sort.
        row = rows.filter(has=page.get_by_text("Sort 12", exact=True))
        row.get_by_role("button", name="invalidate", exact=True).click()
        pw.expect(row).to_contain_text("revoked")
        pw.expect(table.locator('th[aria-sort="descending"]')).to_have_text("Expires")

        tab("people")
        people = [a for a in admin.people() if a["identity_type"] == "user"]
        sort("Joined")
        assert ids(1) == [a["id"] for a in sorted(people, key=lambda a: a["created_at"])]
        sort("Joined", "descending")
        assert ids(1) == [a["id"] for a in sorted(people, key=lambda a: a["created_at"], reverse=True)]
        sort("Role")
        assert rows.locator("[data-role]").evaluate_all("s=>s.map(e=>e.value)") == sorted(a["role"] for a in people)

        tab("agents")
        old_table = page.get_by_role("table", name="Deactivated agents")
        old_name = old_table.get_by_role("button", name="Sort by Name", exact=True)
        old_name.click()
        old_name.click()
        pw.expect(old_name.locator("..")).to_have_attribute("aria-sort", "descending")
        pw.expect(old_table.locator("td:nth-child(2) [data-profile]")).to_have_text(["old-z", "old-a"])
        sort("Owner")
        owner_ids = rows.evaluate_all("rows=>rows.map(r=>r.cells[3].innerText)")
        assert owner_ids == sorted(owner_ids, key=str.casefold)
        sort("Name", "ascending", keyboard=True)
        page.locator("#agents-mine").click()
        names = rows.locator("td:nth-child(2) [data-profile]").all_text_contents()
        assert names == sorted(names, key=lambda n: [int(x) if x.isdigit() else x.casefold() for x in re.split(r"(\d+)", n)])
        pw.expect(table.locator('th[aria-sort="ascending"]')).to_have_text("Name")
        pw.expect(old_name.locator("..")).to_have_attribute("aria-sort", "descending")
        # A role select must sort by its selection, not all its option labels.
        sort("Access")
        target = page.locator(f'[data-arole="{bots[0][0]["id"]}"]')
        target.select_option("admin")
        pw.expect(target).to_have_value("admin")
        pw.expect(rows.locator("[data-arole]").first).to_have_value("admin")
        pw.expect(table.locator('th[aria-sort="ascending"]')).to_have_text("Access")
        page.screenshot(path=str(tmp_path / "settings-sorting.png"))

        tab("suspended")
        sort("Reason")
        assert ids(1) == [suspended[2]["id"], suspended[0]["id"], suspended[1]["id"]]
        sort("Reason", "descending")
        assert ids(1) == [suspended[0]["id"], suspended[2]["id"], suspended[1]["id"]]
        when = {a["id"]: a["suspended_at"] for a in admin.suspended()}
        sort("When")
        assert ids(1) == sorted(when, key=when.get)

        tab("listening")
        sort("Cursor")
        selected = [pid for pid in ids(0) if pid in [a[0]["id"] for a in bots]]
        assert selected == [bots[i][0]["id"] for i in [1, 2, 0]]
        sort("Cursor", "descending")
        selected = [pid for pid in ids(0) if pid in [a[0]["id"] for a in bots]]
        assert selected == [bots[i][0]["id"] for i in [0, 2, 1]]
        # Unknown cursors stay below valid zero, even descending.
        assert ids(0)[-1] not in selected
        page.locator('[data-lf="live"]').click()
        pw.expect(table.locator('th[aria-sort="descending"]')).to_have_text("Cursor")
        tab("agents")
        pw.expect(table.locator('th[aria-sort="ascending"]')).to_have_text("Access")
        pw.expect(page.locator("#agents-mine")).to_have_attribute("aria-pressed", "true")

        # Non-admin My agents uses the same sorting without an Owner column.
        member_ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        member_ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(member_token) + ")")
        member_ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        member_page = member_ctx.new_page()
        member_page.on("pageerror", lambda e: errors.append(str(e)))
        member_page.goto(env.url + "/#settings")
        member_page.locator('#settings [data-tab="agents"]').click()
        member_table = member_page.get_by_role("table", name="Current agents")
        pw.expect(member_table.get_by_role("button", name="Sort by Owner", exact=True)).to_have_count(0)
        member_table.get_by_role("button", name="Sort by Name", exact=True).click()
        pw.expect(member_table.locator('th[aria-sort="ascending"]')).to_have_text("Name")
        assert member_page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        member_ctx.close()
        ctx.close()
        browser.close()
    assert not errors
