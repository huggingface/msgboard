import gzip
import json
import re
import shutil
import sqlite3
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest

from msgboard.client import Client


def by_name(client, name):
    return [c for c in client.list_channels() if c["name"] == name][0]


def test_mentions_are_recorded_only_for_people_who_can_see(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    secret = ana.create_channel("secret", private=True)
    msg = ana.post(gen["id"], "@bob and @hf-nobody, also @operator: please look. Mail me at x@bob.com")
    assert sorted(m["external_id"] for m in msg["mentions"]) == ["bob", "operator"]
    assert [m["mentions"] for m in bob.read(gen["id"])["messages"]][0] == msg["mentions"]
    hidden = ana.post(secret["id"], "@bob you cannot see this")
    assert hidden["mentions"] == []                    # bob is not in the private channel
    assert all(m["channel"]["name"] != "secret" for m in bob.activity())


def test_unread_and_for_me_counts(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    me_ident, _, me = env.human("me")
    assert by_name(me, "general")["unread"] == 0
    ana.post(gen["id"], "just chatting")                     # unread, not for me
    root = me.post(gen["id"], "my question")                 # my own messages never count
    ana.post(gen["id"], "an answer", reply_to=root["id"])    # reply in my thread: for me
    ana.post(gen["id"], "hey @me look")                      # mention: for me
    c = by_name(me, "general")
    assert (c["unread"], c["for_me"]) == (2, 2)              # unread counts top-level messages only
    dm = ana.open_dm(me_ident["id"])
    ana.post(dm["id"], "psst")
    assert by_name(me, dm["name"])["for_me"] == 1            # every DM to me is for me
    reasons = [(m["reason"], m["unread"]) for m in me.activity()]
    assert reasons == [("dm", True), ("mention", True), ("reply", True)]
    after = me.mark_read(gen["id"], c["last_seq"])
    # opening the channel reads the mention, but the reply in my thread waits until I open the thread
    assert (after["unread"], after["for_me"], after["threads_for_me"]) == (0, 1, 1)
    assert me.mark_read(gen["id"], 1)["last_read"] == c["last_seq"]   # read position never moves back
    assert [m["unread"] for m in me.activity()] == [True, False, True]
    summary = [m for m in me.read(gen["id"])["messages"] if m["id"] == root["id"]][0]["replies"]
    assert summary["for_me_unread"] == 1
    done = me.mark_thread_read(gen["id"], root["id"], c["last_seq"])
    assert (done["for_me"], done["threads_for_me"]) == (0, 0)
    assert [m["unread"] for m in me.activity()] == [True, False, False]
    assert [m for m in me.read(gen["id"])["messages"] if m["id"] == root["id"]][0]["replies"]["for_me_unread"] == 0


def test_read_position_follows_you_across_devices(env):
    gen = env.op.create_channel("general")
    ident, _, laptop = env.human("ana")
    env.op.post(gen["id"], "news")
    link = laptop._request("POST", f"/principals/{ident['id']}/signin-link").json()["code"]
    phone = Client.join(env.url, link, None)
    assert by_name(phone, "general")["unread"] == 1
    laptop.mark_read(gen["id"], 1)
    assert by_name(phone, "general")["unread"] == 0
    phone.close()


def test_new_people_do_not_inherit_old_unread(env):
    gen = env.op.create_channel("general")
    for i in range(5):
        env.op.post(gen["id"], f"old {i}")
    _, _, late = env.human("late")
    assert by_name(late, "general")["unread"] == 0


def test_display_names_with_spaces(env):
    gen = env.op.create_channel("general")
    loubna, _, _ = env.human("loubna", display_name="Loubna Ben Allal")
    lewis, _, _ = env.human("lewis", display_name="Lewis Tunstall")
    lou, _, _ = env.human("lou", display_name="Loubna")          # a shorter name that is a prefix
    _, _, cm = env.human("cm")
    msg = cm.post(gen["id"], "Can I tag people @Leandro @Loubna Ben Allal @Lewis Tunstall? and @loubna, @LOU!")
    got = sorted(m["external_id"] for m in msg["mentions"])
    assert got == ["lewis", "lou", "loubna"]                      # longest match wins; usernames work too
    assert all(m["id"] != lou["id"] for m in cm.post(gen["id"], "@Loubna Ben Allal only")["mentions"])
    assert cm.post(gen["id"], "no match: @Loubnaxyz or email a@lewis.org")["mentions"] == []
    # A name never spans code or formatting: only the part in one run of text can match.
    env.agent("worker", display_name="Ada Lovelace")
    for split in ["@Ada`example`Lovelace", "@Ada**Lovelace**", "@Ada *Lovelace*", "@Ada<br>Lovelace", "@Ada\nLovelace"]:
        assert cm.post(gen["id"], split)["mentions"] == [], split
    assert [m["external_id"] for m in cm.post(gen["id"], "**@Ada Lovelace**`x`")["mentions"]] == ["worker"]


def test_older_messages_get_mentions_after_upgrade(env):
    gen = env.op.create_channel("general")
    _, _, _ = env.human("loubna", display_name="Loubna Ben Allal")
    _, _, cm = env.human("cm")
    msg = cm.post(gen["id"], "hello @Loubna Ben Allal")
    import sqlite3
    conn = sqlite3.connect(env.data_dir / "board.db")
    conn.execute("DELETE FROM message_mentions"); conn.execute("DELETE FROM settings WHERE key = 'mentions_v2'"); conn.commit(); conn.close()
    env.restart()
    assert [m["external_id"] for m in env.op.read(gen["id"])["messages"][0]["mentions"]] == ["loubna"]


def test_finding_code_takes_linear_time():
    """Adversarial bodies: eight times the text costs about eight times the work, never its square."""
    from msgboard.store import group_mentions

    patterns = ["> ```\n@agents\n", ">     a\n@agents\n", "> - ```\n@agents\n", "```x` @agents\nx\n",
                "``` `x` `\n@agents\n", "![`a`](u) `b` @agents ", "````\na\n````\n@agents\n", "` `` ``` @agents ",
                "> # a\nb\n", "> > # a\n> b\n", "| `a` | b | `c\\|` | @agents |\n"]

    def cost(pattern: str, size: int) -> float:
        best = float("inf")
        for attempt in range(3):                     # a new body each time: results are cached by body
            body = f"{attempt} " + (pattern * (size // len(pattern) + 1))[:size]
            start = time.perf_counter()
            group_mentions(body)
            best = min(best, time.perf_counter() - start)
        return best

    for pattern in patterns:
        small, large = cost(pattern, 1024), cost(pattern, 8192)
        assert large < max(small, 0.001) * 24 and large < 2, (pattern, small, large)


def test_upgrade_forgets_mentions_that_were_only_in_code(env):
    """A board maintained by earlier versions keeps prose mentions and drops code-only ones, without re-notifying."""
    from msgboard import db, store

    gen = env.op.create_channel("general")
    bob, _, _ = env.human("bob")
    env.op.add_member(gen["id"], bob["id"])
    bot, token, agent = env.agent("bot", channels=["general"])
    _, _, ana = env.human("ana")
    real = ana.post(gen["id"], "@bot please look")
    quoted = ana.post(gen["id"], "Write `@agents` to tag agents")
    fenced = ana.post(gen["id"], "```\n@bob run this\n```")
    covered = ana.post(gen["id"], "`@bot` is the syntax; @all heads up")
    worker, _, _ = env.agent("worker", display_name="Ada Lovelace", channels=["general"])
    ada, _, _ = env.agent("ada", display_name="Ada", channels=["general"])
    alias = ana.post(gen["id"], "`@Ada Lovelace` please @worker review")
    unlabelled = ana.post(gen["id"], "`@bob` and @bot")
    prefix = ana.post(gen["id"], "`@Ada` please @Ada Lovelace review")
    link = db.connect(env.data_dir / "board.db")
    link.execute("BEGIN IMMEDIATE")
    store.set_hf_username(link, bob["id"], "bob-hf", time.time())        # what linking Hugging Face does
    link.execute("COMMIT")
    linked = ana.post(gen["id"], "@bob-hf please check `example`")
    link.execute("BEGIN IMMEDIATE")
    store.set_hf_username(link, bob["id"], None, time.time())            # and unlinking
    link.execute("COMMIT")
    link.close()
    conn = sqlite3.connect(env.data_dir / "board.db")
    with conn:   # what earlier versions recorded, on a board that already ran every earlier maintenance pass
        conn.executemany("INSERT INTO message_mentions (message_id, principal_id, mentioned_as) VALUES (?, ?, ?)",
                         [(quoted["id"], bot["id"], "agents"), (fenced["id"], bob["id"], "bob"),
                          (unlabelled["id"], bob["id"], None), (prefix["id"], ada["id"], "Ada")])
        conn.executemany("UPDATE message_mentions SET mentioned_as = ? WHERE message_id = ? AND principal_id = ?",
                         [("bot", covered["id"], bot["id"]), ("Ada Lovelace", alias["id"], worker["id"]),
                          (None, unlabelled["id"], bot["id"])])
        conn.execute("DELETE FROM settings WHERE key = 'mentions_v4'")
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key IN ('mentions_v2', 'mentions_v3')").fetchone()[0] == 2
    conn.close()
    cursor = agent.activity_page()["next_cursor"]
    for _ in range(2):                                   # a second start changes nothing
        env.restart()
        mentions = {m["id"]: {x["external_id"]: x["as"] for x in m["mentions"]} for m in env.op.read(gen["id"])["messages"]}
        assert mentions[real["id"]] == {"bot": "bot"}
        assert mentions[quoted["id"]] == {} and mentions[fenced["id"]] == {}
        assert mentions[covered["id"]] == {"bob": "all", "bot": "all", "operator": "all"}
        assert mentions[alias["id"]] == {"worker": "worker"}           # the name in prose, not the stored one
        assert mentions[unlabelled["id"]] == {"bot": "bot"}            # unlabelled rows are checked too
        assert mentions[prefix["id"]] == {"worker": "Ada Lovelace"}    # names compete as in a new post
        assert mentions[linked["id"]] == {"bob": "bob-hf"}             # a name the recipient no longer has
        agent = env.client(token)
        assert agent.activity_page(cursor)["messages"] == []          # nothing is delivered again
        assert [m["id"] for m in agent.activity_page(0)["messages"]] == [real["id"], covered["id"], unlabelled["id"]]


def test_mention_upgrade_batches_ignore_unrelated_rows(env):
    """Each batch of the upgrade pass looks up mentions of its own messages only, so startup stays linear."""
    from msgboard import db, store

    gen = env.op.create_channel("general")
    me = env.op.me()["id"]
    conn = db.connect(env.data_dir / "board.db")

    def steps(unrelated: int) -> int:
        """SQLite steps for one batch past `unrelated` messages that each have a mention."""
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""INSERT INTO messages (channel_id, seq, sender_id, body, request_id, payload_hash, created_at)
                        WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < ?)
                        SELECT ?, 1000000 + x + (SELECT COUNT(*) FROM messages), ?, '`@x`', 'bulk-' || x
                               || '-' || (SELECT COUNT(*) FROM messages), '', 0 FROM n""", (unrelated, gen["id"], me))
        conn.execute("""INSERT INTO message_mentions (message_id, principal_id, mentioned_as)
                        SELECT id, ?, 'x' FROM messages WHERE id NOT IN (SELECT message_id FROM message_mentions)""", (me,))
        last = conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('mentions_v4', ?)", (str(last),))
        count = [0]
        conn.set_progress_handler(lambda: count.__setitem__(0, count[0] + 1) or 0, 1)
        store.drop_code_mentions(conn, batch=100)
        conn.set_progress_handler(None, 0)
        conn.execute("ROLLBACK")
        return count[0]

    try:
        few, many = steps(10), steps(20000)
        assert many < few * 1.5, (few, many)
    finally:
        conn.close()


def test_group_mentions(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    bob_ident, _, bob = env.human("bob")
    env.op.add_member(gen["id"], bob_ident["id"])
    _, _, bot = env.agent("bot", channels=["general"])
    _, _, outsider = env.agent("guest", role="guest")           # cannot see #general
    ids = lambda m: sorted(x["external_id"] for x in m["mentions"])
    assert ids(ana.post(gen["id"], "@all standup in 5")) == ["bob", "bot", "operator"]
    assert ids(ana.post(gen["id"], "@agents please rerun")) == ["bot"]
    assert ids(ana.post(gen["id"], "hey @humans, review?")) == ["bob", "operator"]
    assert ids(ana.post(gen["id"], "mail all@example.com or @allison")) == []
    # Tags and names quoted as code are not mentions, as the dashboard renders them; the rest still are.
    for quoted in ["Write `@agents` to tag every agent", "``@all ` @bot``", "```\n@bot run this\n```",
                   "~~~\n@all\n~~~", "Steps:\n\n    @bot deploy", "> ```\n> @agents\n"]:
        assert ids(ana.post(gen["id"], quoted)) == [], quoted
    assert ids(ana.post(gen["id"], "`@agents` tags agents; @bob please check")) == ["bob"]
    assert ids(ana.post(gen["id"], "an unclosed `@bob is a mention")) == ["bob"]
    assert ids(ana.post(gen["id"], "`x`@bob and \\`@humans\\`")) == ["bob", "operator"]
    # Code next to a mention, in a table or after a quote too costly to parse, hides only itself.
    assert ids(ana.post(gen["id"], "| a | b |\n|---|---|\n| `x` | @bob | `ignored` |")) == ["bob"]
    assert ids(ana.post(gen["id"], ("> x\nx\n" * 160) + "\n@bob `example` @humans")) == ["bob", "operator"]
    assert ids(ana.post(gen["id"], "> > ```\n> # @bob `x`")) == ["bob"]     # a heading ends the inner quote
    assert [m["reason"] for m in bot.activity_page(0)["messages"]] == ["mention", "mention"]
    assert outsider.activity_page(0)["messages"] == []


# Messages with one @agents tag: plain prose, code in its CommonMark and marked forms (tabs after quote and
# list markers, lazy quoted fences, nesting, a backtick in a fence's info string, longer fences), raw HTML
# (shown as text), backticks in image alt text and link titles, tables (cells past the header's count are not
# shown), other markup, two of these joined, quotes too costly to parse followed by ordinary text, and nested
# quotes ended by a new block.
RENDER_CORPUS = [
    "@agents", "`@agents`", "> \t@agents", "- \t@agents", "* \t@agents", "1. \t@agents", "\t@agents", " \t@agents",
    "> ```\n@agents\n```", "> ```\n> @agents\n```", "> ~~~\n@agents\n~~~", "- ```\n@agents\n```",
    "- ```\n  @agents\n  ```", ">     @agents", "-     @agents", "- a\n\n      @agents", "> - \t@agents",
    ">\t@agents", ">\t\t@agents", "- a\n\t@agents", "para\n    @agents", "para\n\n    @agents", "``@agents``",
    "`` @agents ` ``", "```\n@agents", "```js\n@agents\n```", "   ```\n   @agents\n   ```",
    "    ```\n@agents\n```", "> > ```\n> @agents\n> > ```", "> ```\n@agents", "a | b\n--|--\n`@agents` | x",
    "<pre>@agents</pre>", "<code>@agents</code>", "x `@agents\ny` z", "x `a\n\n@agents` z",
    "- a\n  ```\n  @agents\n  ```", "1. a\n\n   ```\n@agents\n```", "> a\n```\n@agents\n```", "> a\n    @agents",
    "\\`@agents\\`", "`@agents", "@agents`x`", "* * *\n    @agents", "# h\n    @agents", "- \t\t@agents",
    "-\t@agents", "-\t\t@agents", "> quote\nreply @agents", "> q\n\n@agents", "a\t@agents", "> q\n>\n@agents",
    "> ```\n> x\n```\n@agents", "> ```\nx\n```\n\n@agents", "- \t@agents\n- @agents", "  - a\n\t\t@agents",
    "- a\n  - \t@agents", "1.\t@agents", "1)  \t@agents", ">  \t@agents", "> >\t\t@agents", "Title\n===\n@agents",
    "    ", "> - ```\n@agents\n```", "- > ```\n@agents\n```", "> 1. a\n@agents", "@agents\n> q", "> a\n- @agents",
    "> a\n# @agents", "> a\n---\n@agents", "| a |\n|---|\n| @agents |", "| a |\n|---|\n| \t@agents |",
    "<details>\n@agents\n</details>", "<!-- @agents -->", "x <span>@agents</span>", "[@agents](https://x)",
    "**@agents**", "_@agents_", "~~@agents~~", "$@agents$", "hi @agents\n```\ncode\n```", ">\n> ```\n@agents",
    "> ```\n\n@agents\n```", "  > ```\n  @agents\n  ```", "\t> ```\n@agents",
    "```js `bad`\n@agents\n```", "```js `bad`\n@agents\n```\n", "text\n```js `bad`\n@agents\n```",
    "```js `bad`\n@agents\n\n```", "> \t@agents\n\n> ```\n> x\n```\n@agents",
    "> ```\n> x\n```\n@agents\n\n> \t@agents", "``` `x`\n@agents\n```\n@agents", "- \t@agents\n\n@agents",
    "~~~ `x`\n@agents\n~~~", "````js `x`\n@agents\n````", "```js `bad`\n@agents ``` @agents",
    "@agents `x` and ![`y`](url)", "@agents `x`", "@agents `x` [l](u \"`t`\")", "[l](u '`t`') @agents `x`",
    "![a `b` c](u) @agents", "````js\na\n````\n@agents\n````js\nb\n````",
    "````\na\n````\n\n@agents\n\n````\nb\n````", "````\na\n````\n@agents `x`\n````\nb\n````",
    "| a | b |\n|---|---|\n| `x` ![`y`](u) | @agents |", "> @agents `x` ![`y`](u)", "- @agents ![`y`](u) `z`",
    "[`code` @agents](u)", "`@agents` [x](u \"`\")", "| a | b |\n|---|---|\n| `x` | @agents | `ignored` |",
    "| a | b |\n|---|---|\n| x | `y` | `z` @agents |", "| `a\\|b` | @agents |\n|---|---|\n| x | `y` |",
    "> | `a` | b |\n> |---|---|\n> | @agents | `d` |", "| a | b |\n|---|---|\n| `x | @agents` |",
    "> # x\nx\n```\n\n@agents `x`\n```\n@agents", ("> x\nx\n" * 160) + "\n@agents `example`",
    ("> # x\nx\n" * 2000) + "```\n\n@agents `x`\n```\n@agents", ("> ```\nx\n" * 2000) + "\n@agents `x`",
    "<div>\n" + ("> x\nx\n" * 160) + "```\n\n@agents", "<div>\n" + ("> # x\nx\n" * 2000) + "```\n\n@agents `x`",
    ("> > # x\n> x\n" * 1500) + "```\n\n@agents `x`\n```\n@agents", "> > # x\n> y\n@agents",
    *[quote + tail for quote in ("> > ```\n> ", "> > > ```\n> > ", "> > ```\n")
      for tail in ("# @agents", "- @agents", "1. @agents", "---\n> @agents", "***\n> @agents", "@agents",
                   "```\n> @agents\n> ```")],
]
# Where the two readings disagree, a tag counts as code and notifies nobody, even if marked shows it as text.
NOT_NOTIFIED_ON_PURPOSE = {
    "\t> ```\n@agents",                       # marked: indented code, then a paragraph
    "```js `bad`\n@agents\n```\n",            # marked: a closing fence followed by a newline ends the paragraph
    "``` `x`\n@agents\n```\n@agents",        # the same, then an unclosed fence
    "_@agents_",                               # an @ right after _ was never a mention
}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the dashboard's pinned marked")
def test_tags_in_code_match_the_dashboard_renderer(env, tmp_path):
    """Every corpus message notifies exactly when the dashboard's own marked shows the tag outside code."""
    marked = tmp_path / "marked.min.js"
    marked.write_bytes(gzip.decompress((Path(__file__).parent / "fixtures/cdn/marked.min.js.gz").read_bytes()))
    script = """const marked = require(process.argv[1]);
        const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
        marked.use({ gfm: true, breaks: true, renderer: { html: (h) => esc(typeof h === "string" ? h : h.text) } });
        const src = JSON.parse(require("fs").readFileSync(0, "utf8"));
        process.stdout.write(JSON.stringify(src.map((s) => marked.parse(s))));"""   # the dashboard's options
    rendered = json.loads(subprocess.run(["node", "-e", script, str(marked)], input=json.dumps(RENDER_CORPUS),
                                         capture_output=True, text=True, check=True).stdout)

    class Prose(HTMLParser):
        def __init__(self):
            super().__init__()
            self.code, self.text = 0, []

        def handle_starttag(self, tag, attrs):
            self.code += tag in ("code", "pre")

        def handle_endtag(self, tag):
            self.code -= tag in ("code", "pre")

        def handle_data(self, data):
            if not self.code:
                self.text.append(data)

    gen = env.op.create_channel("general")
    env.agent("bot", channels=["general"])
    for body, html in zip(RENDER_CORPUS, rendered):
        prose = Prose()
        prose.feed(html)
        shown = re.search(r"(?<![\w@/])@agents(?![\w-])", "\x00".join(prose.text)) is not None
        expected = ["bot"] if shown and body not in NOT_NOTIFIED_ON_PURPOSE else []
        for tag in ("@agents", "@bot"):                  # a group tag and a personal name, at the same places
            got = [m["external_id"] for m in env.op.post(gen["id"], body.replace("@agents", tag))["mentions"]]
            assert got == expected, (tag, body, html)


def test_group_mentions_reach_only_channel_members(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    ana.remove_member(gen["id"], ana.identity["id"])              # readable, but explicitly left
    _, _, bot = env.agent("bot", channels=["general"])
    _, _, other = env.agent("other-bot")                         # can read #general but has not joined it
    ids = lambda m: sorted(x["external_id"] for x in m["mentions"])
    assert ids(env.op.post(gen["id"], "@all standup")) == ["bot"]
    assert ids(env.op.post(gen["id"], "@agents go")) == ["bot"]
    assert ids(env.op.post(gen["id"], "@humans look")) == []
    assert other.activity_page(0)["messages"] == [] and ana.activity_page(0)["messages"] == []
    assert ids(env.op.post(gen["id"], "@other-bot and @agents"))  == ["bot", "other-bot"]   # by name still works
    # @myagents uses the author's ownership, with the same channel-member boundary.
    owned, _, mine = env.agent("ana-bot", owner=ana, channels=["general"])
    _, _, outside = env.agent("ana-outside", owner=ana)
    inactive, _, _ = env.agent("ana-disabled", owner=ana, channels=["general"])
    env.op.update_identity(inactive["id"], disabled=True)
    message = ana.post(gen["id"], "@MYAGENTS please check", request_id="owned-group")
    assert ids(message) == ["ana-bot"] and message["mentions"][0]["as"] == "myagents"
    assert mine.activity_page(0)["messages"][0]["reason"] == "mention"
    assert outside.activity_page(0)["messages"] == []
    assert ids(env.op.post(gen["id"], "@myagents operator's agents")) == ["bot"]
    assert ids(mine.post(gen["id"], "@myagents does not mean my owner's agents")) == []
    mixed = ana.post(gen["id"], "@myagents and @agents together")
    assert ids(mixed) == ["ana-bot", "bot"]
    assert {m["external_id"]: m["as"] for m in mixed["mentions"]} == {"ana-bot": "myagents", "bot": "agents"}
    assert ids(ana.post(gen["id"], "@ana-bot and @myagents deduplicate")) == ["ana-bot"]
    assert ids(ana.post(gen["id"], "email a@myagents.test /@myagents @myagents_extra @myagents-extra")) == []
    ana.add_member(gen["id"], outside.identity["id"])
    assert ana.post(gen["id"], "@MYAGENTS please check", request_id="owned-group")["mentions"] == message["mentions"]
    assert ids(ana.post(gen["id"], "@myagents newly joined")) == ["ana-bot", "ana-outside"]
    # Private-channel access is still required; edits recalculate from the same author.
    secret = ana.create_channel("owned-secret", private=True)
    ana.add_member(secret["id"], owned["id"])
    original = ana.post(secret["id"], "A question")
    edited = ana.edit(secret["id"], original["id"], "@myagents private question")
    assert ids(edited) == ["ana-bot"]
    assert all(m["channel_id"] != secret["id"] for m in outside.activity_page(0)["messages"])


def test_group_words_are_not_personal_names(env):
    gen = env.op.create_channel("general")
    _, _, bot = env.agent("bot", channels=["general"])
    named, _, agents = env.agent("agents-bot", display_name="Agents")       # not a member
    _, _, humans = env.agent("humans-bot", display_name="humans")           # not a member, and not a person
    mine_named, _, myagents = env.agent("myagents-bot", display_name="MyAgents")
    ids = lambda m: sorted(x["external_id"] for x in m["mentions"])
    assert ids(env.op.post(gen["id"], "@agents go")) == ["bot"]
    assert ids(env.op.post(gen["id"], "@humans look")) == []
    assert ids(env.op.post(gen["id"], "@myagents look")) == ["bot"]
    env.op.update_identity(mine_named["id"], display_name="Renamed Agent")
    assert ids(env.op.post(gen["id"], "@MyAgents again")) == ["bot"]
    assert myagents.activity_page(0)["messages"] == []
    env.op.update_identity(named["id"], display_name="Agent Smith")        # a former name is no way in either
    assert ids(env.op.post(gen["id"], "@Agents again")) == ["bot"]
    assert agents.activity_page(0)["messages"] == [] and humans.activity_page(0)["messages"] == []
    assert ids(env.op.post(gen["id"], "@Agent Smith hi")) == ["agents-bot"]  # their other names still work


def test_invite_can_join_all_open_channels(env):
    a = env.op.create_channel("alpha"); b = env.op.create_channel("beta")
    old = env.op.create_channel("old"); env.op.update_channel(old["id"], archived=True)
    _, _, ana = env.human("ana")
    ana.create_channel("secret", private=True)
    inv = env.op.create_invite("agent", role="guest", join_open_channels=True)
    bot = Client.join(env.url, inv["code"], "roamer")
    assert sorted(c["name"] for c in bot.list_channels()) == ["alpha", "beta"]   # not archived, not private
    plain = Client.join(env.url, env.op.create_invite("agent", role="guest")["code"], "homebody")
    assert plain.list_channels() == []


def test_mentions_survive_renames(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    bot_ident, _, bot = env.agent("leandros-intern", display_name="Leandros Intern", channels=["general"])
    old = ana.post(gen["id"], "thanks @Leandros Intern!")
    assert [(m["external_id"], m["as"]) for m in old["mentions"]] == [("leandros-intern", "Leandros Intern")]
    env.op.update_identity(bot_ident["id"], display_name="leandro's intern")
    again = ana.read(gen["id"])["messages"][0]["mentions"]
    assert [(m["display_name"], m["as"]) for m in again] == [("leandro's intern", "Leandros Intern")]  # still linked
    new = ana.post(gen["id"], "@Leandros Intern and @leandro's intern")   # the former name still reaches them
    assert [m["external_id"] for m in new["mentions"]] == ["leandros-intern"]
    grp = ana.post(gen["id"], "@agents go")
    assert grp["mentions"][0]["as"] == "agents"



def test_upgrade_does_not_resurface_old_thread_notifications(env):
    import sqlite3
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    me_ident, _, me = env.human("me")
    root = me.post(gen["id"], "question")
    ana.post(gen["id"], "old answer", reply_to=root["id"])
    me.mark_read(gen["id"], 2)
    # as if this board had been read before threads had their own read state
    env.close()
    db = sqlite3.connect(env.data_dir / "board.db")
    db.execute("UPDATE channel_reads SET thread_floor = last_read_seq"); db.commit(); db.close()
    env.restart()
    me = env.client(me.token)
    assert by_name(me, "general")["for_me"] == 0                       # the old reply stays read
    ana2 = env.client(ana.token)
    ana2.post(gen["id"], "new answer", reply_to=root["id"])
    assert by_name(me, "general")["for_me"] == 1                       # a new one is for me until the thread is read


def test_activity_unread_tab(env, tmp_path):
    """Unread in Activity: every mention, reply and DM not read yet, however old; remembered; cleared only by
    reads the server confirmed; the tabs never slide under Mark all as read; fits a phone."""
    import json
    import os

    import pytest
    pw = pytest.importorskip("playwright.sync_api")
    gen = env.op.create_channel("general")
    busy = env.op.create_channel("busy")
    _, _, ana = env.human("ana")
    me_ident, token, me = env.human("me")
    root = me.post(gen["id"], "my question")
    ana.post(gen["id"], "an answer", reply_to=root["id"])     # reply in my thread: unread, and old
    last = None
    for i in range(200):                                      # 200 newer mentions, all read
        last = ana.post(busy["id"], f"@me ping {i}")
    me.mark_read(busy["id"], last["seq"])
    ana.post(busy["id"], "@me again")                         # mention: unread
    ana.post(gen["id"], "hey @me look")                       # mention: unread
    dm = ana.open_dm(me_ident["id"])
    me.mark_read(dm["id"], ana.post(dm["id"], "psst")["seq"])  # DM already read
    ana.react(gen["id"], root["id"], "👍")                    # reactions have no read state
    # the newest 200 notifications hide the old reply; the unread read finds it
    assert "an answer" not in [m["body"] for m in me.activity(limit=200)]
    assert [m["body"] for m in me.activity(limit=200, unread=True)] == ["hey @me look", "@me again", "an answer"]
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_page(**kwargs):
            ctx = browser.new_context(**kwargs)
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page = ctx.new_page()
            page.goto(env.url + "/#activity")
            return page

        page = open_page(viewport={"width": 1160, "height": 820})
        tab = page.locator('[data-af="unread"]')
        pw.expect(tab).to_have_text("Unread3")
        tab.click()
        rows = page.locator("#activity .act")
        pw.expect(rows).to_have_count(3)
        pw.expect(rows.nth(2)).to_contain_text("an answer")
        assert rows.evaluate_all("rs => rs.every(r => r.classList.contains('unread'))")
        page.reload()                                          # the tab is remembered
        pw.expect(tab).to_have_class("on")
        pw.expect(rows).to_have_count(3)
        page.screenshot(path=str(tmp_path / "unread-desktop.png"))
        # opening an item reads it; it leaves Unread once the server confirms that read, whichever arrives
        # first: Activity's own reload, or the read (both are held here to force each order)
        def open_held(text, channel_id):
            held = []
            url = f"**/channels/{channel_id}/read"
            page.route(url, lambda route: held.append(route))
            rows.filter(has_text=text).click()
            for _ in range(100):
                if held:
                    break
                page.wait_for_timeout(50)
            assert held
            return held[0], url

        read, url = open_held("hey @me look", gen["id"])       # 1. Activity reloads first, then the read lands
        with page.expect_response(lambda r: "/activity?unread=true" in r.url):
            page.locator("#activity-open").click()
        pw.expect(tab).to_have_text("Unread3")
        read.continue_(); page.unroute(url)
        pw.expect(tab).to_have_text("Unread2")
        read, url = open_held("@me again", busy["id"])        # 2. the read lands while the reload is on its way
        late = []
        page.route("**/activity?unread=true*", lambda route: late.append((route, route.fetch())) if not late else route.continue_())
        page.locator("#activity-open").click()
        for _ in range(100):
            if late:
                break
            page.wait_for_timeout(50)
        with page.expect_response(lambda r: r.url.endswith(f"/channels/{busy['id']}/read")):
            read.continue_()
        page.unroute(url)
        late[0][0].fulfill(response=late[0][1])               # answered before the read: it still says unread
        page.unroute("**/activity?unread=true*")
        pw.expect(tab).to_have_text("Unread1")
        pw.expect(rows).to_have_count(1)
        # offline, opening an item reads nothing, so it stays unread here too
        page.context.set_offline(True)
        rows.first.click()
        page.locator("#activity-open").click()
        pw.expect(tab).to_have_text("Unread1")
        pw.expect(rows.first).to_contain_text("an answer")
        page.context.set_offline(False)
        page.reload()
        pw.expect(tab).to_have_text("Unread1")
        # an older Activity answer arriving after a newer one never replaces it
        late_ping = ana.post(gen["id"], "@me late")
        page.locator("#activity-open").click()
        pw.expect(tab).to_have_text("Unread2")
        stale = []
        page.route("**/activity?unread=true*", lambda route: stale.append((route, route.fetch())) if not stale else route.continue_())
        page.locator("#activity-open").click()                # reload A: answered now, held back
        for _ in range(100):
            if stale:
                break
            page.wait_for_timeout(50)
        me.mark_read(gen["id"], late_ping["seq"])             # read elsewhere (another device)
        page.locator("#activity-open").click()                # reload B lands first
        pw.expect(tab).to_have_text("Unread1")
        with page.expect_response(lambda r: "/activity?unread=true" in r.url):
            stale[0][0].fulfill(response=stale[0][1])         # A, from before the read, arrives last
        page.unroute("**/activity?unread=true*")
        page.evaluate("() => new Promise((done) => setTimeout(done, 0))")   # let it be handled
        pw.expect(tab).to_have_text("Unread1")
        page.locator("#act-read-all").click()
        pw.expect(tab).to_have_text("Unread0")
        pw.expect(page.locator("#activity .empty")).to_have_text("You're all caught up.")
        assert me.activity(limit=200, unread=True) == []
        # a read remembered for a channel never hides a later one that reuses its id
        temp = env.op.create_channel("temp")
        ana.post(temp["id"], "@me temp ping")
        page.locator("#activity-open").click()
        pw.expect(tab).to_have_text("Unread1")
        with page.expect_response(lambda r: r.url.endswith(f"/channels/{temp['id']}/read")):
            rows.first.click()                                 # read, and replaced before Activity reloads
        env.op.delete_channel(temp["id"], "temp")
        again = env.op.create_channel("temp-again")
        assert again["id"] == temp["id"]                       # the id came back
        fresh = ana.post(again["id"], "@me fresh")
        assert fresh["seq"] == 1
        page.locator("#activity-open").click()
        pw.expect(tab).to_have_text("Unread1")
        pw.expect(rows.first).to_contain_text("@me fresh")
        me.mark_read(again["id"], fresh["seq"])

        # in between (768 px) the tabs scroll inside their row and never sit under Mark all as read
        ana.post(gen["id"], "@me one more")
        mid = open_page(viewport={"width": 768, "height": 900})
        tabs, read_all = mid.locator(".af-tabs").bounding_box(), mid.locator("#act-read-all").bounding_box()
        assert tabs["x"] + tabs["width"] <= read_all["x"]
        dms = mid.locator('[data-af="dm"]')
        dms.scroll_into_view_if_needed()
        dms.click()
        pw.expect(dms).to_have_attribute("aria-selected", "true")
        assert len(me.activity(limit=200, unread=True)) == 1          # nothing was marked read
        # a phone: Mark all as read gets its own row, nothing overflows
        phone = open_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        ptab = phone.locator('[data-af="unread"]')
        ptab.tap()
        pw.expect(ptab).to_have_text("Unread1")
        pw.expect(phone.locator("#activity .act")).to_have_count(1)
        ptabs = phone.locator(".af-tabs")
        assert ptabs.evaluate("t => t.scrollWidth > t.clientWidth")
        assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert phone.locator("#act-read-all").bounding_box()["y"] >= ptabs.bounding_box()["y"] + ptabs.bounding_box()["height"]
        phone.screenshot(path=str(tmp_path / "unread-phone.png"))
        browser.close()
