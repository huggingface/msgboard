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
    # A disabled agent cannot be mentioned, so naming it falls back like an unaddressed reply.
    assert suggested(ana.post(cid, "@rev are you there?", reply_to=tid), among=("alpha", "gamma", "beta")) == {"beta"}
    env.op.suspend(agents["beta"][0]["id"])
    assert suggested(ana.post(cid, "And now?", reply_to=tid), among=("alpha", "gamma")) == {"gamma"}
    env.op.remove_member(cid, agents["gamma"][0]["id"])
    assert suggested(ana.post(cid, "Last call", reply_to=tid), among=("alpha",)) == {"alpha"}

    # People's activity is unchanged: same reasons, and no suggestion field.
    items = bob.activity_page(0, limit=200)["messages"]
    assert items and all("suggested_responder" not in m for m in items)
    assert [m["id"] for m in items if m["reason"] != "reply"] == [fyi_all["id"], to_bob["id"]]
    # Top-level messages and DMs carry the field, always false.
    dm = ana.open_dm(agents["alpha"][0]["id"])
    ana.post(dm["id"], "psst")
    top = ana.post(cid, "@alpha new topic")
    latest = {m["id"]: m for m in clients["alpha"].activity_page(top["id"] - 2)["messages"]}
    assert [(m["reason"], m["suggested_responder"]) for m in latest.values()] == [("dm", False), ("mention", False)]
