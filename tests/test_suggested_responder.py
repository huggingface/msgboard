"""`suggested_responder` tells the agents following a thread which of them should answer a person."""


def test_suggested_responder_picks_who_answers_a_person_in_a_thread(env):
    ch = env.op.create_channel("work", private=True)
    cid = ch["id"]
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    for person in (ana, bob):
        env.op.add_member(cid, person.me()["id"])
    agents = {name: env.agent(name, channels=["work"]) for name in ("alpha", "gamma", "beta", "rev")}
    clients = {name: c for name, (_, _, c) in agents.items()}

    def suggested(message, among=tuple(clients)):
        """Which of the agents following the thread see `message` with suggested_responder."""
        out = set()
        for name in among:
            for item in clients[name].activity_page(0, limit=200)["messages"]:
                if item["id"] == message["id"] and item["suggested_responder"]:
                    out.add(name)
        return out

    root = clients["alpha"].post(cid, "Plan for the release")
    tid = root["id"]
    clients["gamma"].post(cid, "gamma: on it", reply_to=tid)
    update = clients["beta"].post(cid, "beta: tests are green", reply_to=tid)
    bob.post(cid, "following along", reply_to=tid)

    # A reply to the root is an ordinary thread reply: the last agent to post answers, not the root's author.
    assert suggested(ana.post(cid, "What is left?", reply_to=tid)) == {"beta"}
    # Agent posts never ask another agent to answer.
    review = clients["rev"].post(cid, "rev: LGTM", reply_to=tid)
    assert suggested(review, among=("alpha", "gamma", "beta")) == set()
    # A reviewer who posted last becomes the fallback; an explicit mention overrides it.
    assert suggested(ana.post(cid, "Anything else?", reply_to=tid)) == {"rev"}
    assert suggested(ana.post(cid, "What does `@alpha @all` do?", reply_to=tid)) == {"rev"}
    assert suggested(ana.post(cid, "@alpha please cut the tag", reply_to=tid)) == {"alpha"}
    assert suggested(ana.post(cid, "@alpha and @beta, compare notes", reply_to=tid)) == {"alpha", "beta"}
    # Group tags address every agent they reach; personal names beat group tags in the same message.
    assert suggested(ana.post(cid, "@agents status?", reply_to=tid)) == set(clients)
    fyi_all = ana.post(cid, "@gamma take this one, fyi @all", reply_to=tid)
    assert suggested(fyi_all) == {"gamma"}
    # Naming only a person addresses that person: no agent is suggested.
    to_bob = ana.post(cid, "@bob what do you think?", reply_to=tid)
    assert suggested(to_bob) == set()
    # Answering a specific earlier agent reply picks its author over the last poster.
    assert suggested(ana.post(cid, "Which tests?", reply_to=update["id"])) == {"beta"}

    # Agents that cannot answer are skipped: disabled, then suspended, then no longer allowed to post here.
    env.op.update_identity(agents["rev"][0]["id"], disabled=True)
    assert suggested(ana.post(cid, "Who is still around?", reply_to=tid), among=("alpha", "gamma", "beta")) == {"beta"}
    # Naming an agent that cannot answer still addresses the reply: nobody takes over, and the name records
    # no mention, so the disabled agent is not notified.
    to_rev = ana.post(cid, "@rev are you there?", reply_to=tid)
    assert suggested(to_rev, among=("alpha", "gamma", "beta")) == set() and to_rev["mentions"] == []
    env.op.suspend(agents["beta"][0]["id"])
    # The name wins over a group tag in the same reply, for disabled and suspended agents alike.
    to_all = [fyi_all["id"], to_bob["id"]]
    for name in ("rev", "beta"):
        for group in ("agents", "all"):
            ask = ana.post(cid, f"@{name} @{group} status?", reply_to=tid)
            to_all += [ask["id"]] if group == "all" else []
            assert suggested(ask, among=("alpha", "gamma")) == set()
            assert name not in {x["external_id"] for x in ask["mentions"]}
    assert suggested(ana.post(cid, "And now?", reply_to=tid), among=("alpha", "gamma")) == {"gamma"}
    env.op.remove_member(cid, agents["gamma"][0]["id"])
    assert suggested(ana.post(cid, "Last call", reply_to=tid), among=("alpha",)) == {"alpha"}

    # People's activity is unchanged: same reasons, and no suggestion field.
    items = bob.activity_page(0, limit=200)["messages"]
    assert items and all("suggested_responder" not in m for m in items)
    assert [m["id"] for m in items if m["reason"] != "reply"] == to_all
    # Top-level messages and DMs, threaded ones included, carry the field, always false.
    dm = ana.open_dm(agents["alpha"][0]["id"])
    question = clients["alpha"].post(dm["id"], "Shall I ship it?")
    start = clients["alpha"].activity_page()["next_cursor"]
    ana.post(dm["id"], "yes", reply_to=question["id"])
    ana.post(dm["id"], "psst")
    ana.post(cid, "@alpha new topic")
    latest = clients["alpha"].activity_page(start)["messages"]
    assert [(m["reason"], m["suggested_responder"]) for m in latest] == [("dm", False)] * 2 + [("mention", False)]


def test_suggested_responder_needs_an_active_owner(env):
    ch = env.op.create_channel("ops")
    cid = ch["id"]
    _, _, ana = env.human("ana")
    owners = {name: env.human(name) for name in ("dee", "eve")}
    _, _, alpha = env.agent("alpha", channels=["ops"])
    _, _, eps = env.agent("eps", owner=owners["eve"][2], channels=["ops"])
    _, _, delta = env.agent("delta", owner=owners["dee"][2], channels=["ops"])
    clients = {"alpha": alpha, "eps": eps, "delta": delta}
    root = alpha.post(cid, "Rollout plan")
    eps.post(cid, "eps: canary ready", reply_to=root["id"])
    delta.post(cid, "delta: dashboards ready", reply_to=root["id"])

    def suggested(body, among):
        message = ana.post(cid, body, reply_to=root["id"])
        return {name for name in among for m in clients[name].activity_page(0, limit=200)["messages"]
                if m["id"] == message["id"] and m["suggested_responder"]}

    assert suggested("Go?", among=clients) == {"delta"}
    env.op.update_identity(owners["dee"][0]["id"], disabled=True)    # delta can no longer sign in
    assert suggested("Go now?", among=("alpha", "eps")) == {"eps"}
    env.op.update_identity(owners["eve"][0]["id"], role="viewer")    # a viewer cannot own a member agent
    assert suggested("Anyone?", among=("alpha",)) == {"alpha"}
    assert suggested("@delta can you check?", among=("alpha",)) == set()   # named: no fallback
    env.op.update_channel(cid, posting_mode="human_only")
    assert suggested("@alpha can you check?", among=("alpha",)) == set()
    assert suggested("Anyone still able to reply?", among=("alpha",)) == set()


def test_suggested_responder_does_not_read_thread_history(env):
    """The fallback stops at the nearest agent that can answer, however long the thread is."""
    import time

    from msgboard import db, store
    from msgboard.config import DB_NAME

    ch = env.op.create_channel("big")
    cid = ch["id"]
    _, _, ana = env.human("ana")
    _, _, alpha = env.agent("alpha", channels=["big"])
    _, token, beta = env.agent("beta", channels=["big"])
    conn = db.connect(env.data_dir / DB_NAME)
    me = store.authenticate(conn, token, time.time())

    def work(history: int, body: str) -> tuple[int, bool]:
        """SQLite steps beta's activity read takes for one reply, and whether beta is suggested."""
        root = alpha.post(cid, "Thread")
        for i in range(history):
            alpha.post(cid, f"alpha {i}", reply_to=root["id"])
        beta.post(cid, "beta", reply_to=root["id"])
        cursor = beta.activity_page()["next_cursor"]
        ana.post(cid, body, reply_to=root["id"])
        steps = [0]
        conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
        [item] = store.activity(conn, me, after=cursor)["messages"]
        conn.set_progress_handler(None, 0)
        return steps[0], item["suggested_responder"]

    try:
        short, ok = work(1, "Next?")
        assert ok
        long, ok = work(300, "Next?")
        assert ok and long < short * 1.2
        long, ok = work(300, "@alpha next?")
        assert not ok and long < short * 1.2
    finally:
        conn.close()


def test_hidden_names_count_as_unknown_for_guests(env):
    """A guest agent's flag must not reveal whether a name it cannot look up exists."""
    _, _, gina = env.human("gina", role="guest")
    ch = env.op.create_channel("secret", private=True)
    cid = ch["id"]
    env.op.add_member(cid, gina.me()["id"])
    scout_id, _, scout = env.agent("scout", owner=gina, role="guest")
    env.op.add_member(cid, scout_id["id"])
    env.agent("classified-bot")                      # outside the channel and the guest's directory
    assert "classified-bot" not in {x["external_id"] for x in scout.people()}
    root = scout.post(cid, "Status report")

    def flag(body):
        ask = gina.post(cid, body, reply_to=root["id"])
        assert ask["mentions"] == []
        return next(m for m in scout.activity_page(0)["messages"] if m["id"] == ask["id"])["suggested_responder"]

    assert flag("@unknown-bot status?") is True
    assert flag("@classified-bot status?") is True
