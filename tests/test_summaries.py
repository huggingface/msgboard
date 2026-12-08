"""Human requests, real DM delivery, assigned-agent results and shared versioned reads."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from msgboard.client import BoardError


def configure(env, token, aid, prompt="Focus on the human's decisions"):
    with env.http(token) as h:
        r = h.put('/me/prefs', json={'summary_agent_id': aid, 'summary_prompt': prompt})
        assert r.status_code == 200, r.text


def test_shared_summary_delivery_versions_and_retries(env):
    _, token, sam = env.human('sam')
    _, _, thom = env.human('thom')
    _, _, outsider = env.human('outsider')
    aid, agent_token, agent = env.agent('summarizer', owner=sam)
    _, _, wrong = env.agent('other', owner=sam)
    cid = sam.create_channel('work', private=True)['id']
    for c in [thom, agent, wrong]:
        sam.add_member(cid, c.me()['id'])
    root = sam.post(cid, 'Keep the human constraint: no deployment')
    reply = agent.post(cid, 'The tests pass', reply_to=root['id'])
    configure(env, token, aid['id'])
    with ThreadPoolExecutor(2) as pool:
        jobs = list(pool.map(lambda key: sam.request_summary(cid, root['id'], request_id=key), ['one', 'two']))
    job = jobs[0]
    assert jobs[1]['id'] == job['id']
    assert sam.request_summary(cid, root['id'], request_id='one')['id'] == job['id']
    dms = [m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']
    assert len(dms) == 1 and f'/summary-requests/{job["id"]}' in dms[0]['body']
    source = agent.summary_request(job['id'])
    assert [m['id'] for m in source['messages']] == [root['id'], reply['id']]
    assert source['instructions'] == "Focus on the human's decisions"
    assert thom.summaries(cid, root['id'])['summaries'][0]['status'] == 'pending'
    # A normal DM reply is chat, not the assigned-agent result contract.
    dm = agent.open_dm(sam.me()['id'])
    agent.post(dm['id'], 'A summary written only in chat')
    assert thom.summaries(cid, root['id'])['summaries'][0]['status'] == 'pending'
    for c in [wrong, thom]:
        with pytest.raises(BoardError) as e:
            c.complete_summary(job['id'], 'Not mine')
        assert e.value.status == 404
    body = f'- Tests pass. [source](#msg/{reply["id"]})\n- Deployment is not authorized.'
    done = agent.complete_summary(job['id'], body, model='reported-test-model')
    assert agent.complete_summary(job['id'], body, model='reported-test-model') == done
    shared = thom.summaries(cid, root['id'])['summaries'][0]
    assert shared['body'] == body and shared['agent']['id'] == aid['id']
    assert 'instructions' not in shared  # personal prompt is not part of shared attribution
    # Summarize reuses a ready cache; only an explicit Refresh asks the agent again.
    assert sam.request_summary(cid, root['id'], request_id='cached')['id'] == job['id']
    assert len([m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']) == 1
    refreshed = sam.request_summary(cid, root['id'], refresh=True)
    assert refreshed['id'] != job['id']
    with env.http(agent_token) as h:
        r = h.post(f'/summary-requests/{refreshed["id"]}/result',
                   json={'body': body, 'model': None, 'error': None})
        assert r.status_code == 200, r.text
    with pytest.raises(BoardError) as e:
        outsider.summaries(cid, root['id'])
    assert e.value.status == 404
    sam.post(cid, 'Wait for an approval', reply_to=root['id'])
    assert thom.summaries(cid, root['id'])['summaries'][0]['newer_count'] == 1
    sam.edit(cid, root['id'], 'New constraint: no release at all')
    invalid = thom.summaries(cid, root['id'])['summaries'][0]
    assert invalid['status'] == 'invalidated' and invalid['body'] is None
    # A retry of the original request cannot create a second job after edits.
    assert sam.request_summary(cid, root['id'], request_id='one')['id'] == job['id']


def test_blocks_cancellation_failure_and_source_access(env):
    _, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    _, _, other = env.human('other')
    cid = sam.create_channel('private-work', private=True)['id']
    sam.add_member(cid, aid['id'])
    root = sam.post(cid, 'A question')
    replies = [agent.post(cid, f'Update {n}', reply_to=root['id']) for n in range(4)]
    configure(env, token, aid['id'])
    ids = [m['id'] for m in replies[1:3]]
    job = sam.request_summary(cid, root['id'], message_ids=ids, request_id='block')
    assert job['scope_key'] == f'block:{ids[0]}'
    assert agent.summary_request(job['id'])['source_ids'] == ids
    with env.http(token) as h:
        path = f'/channels/{cid}/threads/{root["id"]}/summaries'
        for body in [{'scope': 'block', 'message_ids': ids[::-1]},
                     {'scope': 'block', 'message_ids': [root['id']]},
                     {'scope': 'thread', 'message_ids': ids}, {'refresh': 1},
                     {'scope': 'block', 'message_ids': [1 << 100]}]:
            assert h.post(path, json=body, headers={'Idempotency-Key': 'invalid'}).status_code == 400
        assert h.post(path, json={'scope': 'thread'}, headers={'Idempotency-Key': 'block'}).status_code == 409
    with pytest.raises(BoardError):
        other.cancel_summary(job['id'])
    sam.cancel_summary(job['id'])
    with pytest.raises(BoardError) as e:
        agent.complete_summary(job['id'], 'Late answer')
    assert e.value.status == 409
    retry = sam.request_summary(cid, root['id'], message_ids=ids, refresh=True)
    agent.fail_summary(retry['id'], 'Unable to run right now')
    assert sam.summaries(cid, root['id'])['summaries'][0]['error'] == 'Unable to run right now'
    again = sam.request_summary(cid, root['id'], message_ids=ids, refresh=True)
    # A covered deletion invalidates a pending result, without retaining the deleted message text.
    with env.http(env.operator_token) as h:
        assert h.delete(f'/channels/{cid}/messages/{ids[0]}').status_code == 200
    with pytest.raises(BoardError) as e:
        agent.complete_summary(again['id'], 'Based on deleted text')
    assert e.value.status == 409
    assert agent.summary_request(again['id'])['messages'] == []
    pending = sam.request_summary(cid, root['id'])
    sam.remove_member(cid, aid['id'])
    with pytest.raises(BoardError) as e:
        agent.complete_summary(pending['id'], 'No longer allowed')
    assert e.value.status == 404


def test_invalidated_pending_requests_release_capacity(env):
    _, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    cid = sam.create_channel('edited-summaries')['id']
    root = sam.post(cid, 'Initial request')
    configure(env, token, aid['id'])
    invalidated = []
    for n in range(3):
        invalidated.append(sam.request_summary(cid, root['id']))
        sam.edit(cid, root['id'], f'Updated request {n}')
        assert sam.summaries(cid, root['id'])['summaries'][0]['status'] == 'invalidated'
    # Three edited-away attempts must not block the fourth, without waiting ten minutes.
    current = sam.request_summary(cid, root['id'])
    for job in invalidated:
        with pytest.raises(BoardError) as e:
            agent.complete_summary(job['id'], 'Obsolete result')
        assert e.value.status == 409
        assert agent.summary_request(job['id'])['messages'] == []
    # Still-valid pending work continues to count, including requests in other threads.
    extra = [sam.post(cid, f'Other question {n}') for n in range(3)]
    more = [sam.request_summary(cid, m['id']) for m in extra[:2]]
    with pytest.raises(BoardError) as e:
        sam.request_summary(cid, extra[2]['id'])
    assert e.value.status == 429
    # A covered deletion also frees capacity without cancelling unrelated valid work.
    reply = agent.post(cid, 'An update', reply_to=extra[2]['id'])
    sam.cancel_summary(more[1]['id'])
    deleted_source_job = sam.request_summary(cid, extra[2]['id'])
    env.op.delete_message(cid, reply['id'])
    replacement = sam.request_summary(cid, extra[2]['id'])
    assert replacement['id'] != deleted_source_job['id']
    assert agent.complete_summary(current['id'], 'Current result')['status'] == 'ready'
    assert agent.complete_summary(more[0]['id'], 'Other result')['status'] == 'ready'


def test_requester_access_is_rechecked_before_agent_receives_source(env):
    sid, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    cid = env.op.create_channel('private-source', private=True)['id']
    for pid in [sid['id'], aid['id']]:
        env.op.add_member(cid, pid)
    root = env.op.post(cid, 'Private source')
    configure(env, token, aid['id'], 'Private personal instructions')
    job = sam.request_summary(cid, root['id'])
    assert agent.summary_request(job['id'])['instructions'] == 'Private personal instructions'
    env.op.remove_member(cid, sid['id'])
    # This is not simply the agent losing membership: it can still read the source channel.
    assert agent.read(cid)['messages'][0]['id'] == root['id']
    for action in [lambda: agent.summary_request(job['id']),
                   lambda: agent.complete_summary(job['id'], 'Late result')]:
        with pytest.raises(BoardError) as e:
            action()
        assert e.value.status == 404


def test_summary_preferences_owner_eligibility_and_restart(env):
    _, token, sam = env.human('sam')
    aid, agent_token, agent = env.agent('summarizer', owner=sam)
    foreign, _, _ = env.agent('foreign')
    cid = sam.create_channel('summaries')['id']
    root = sam.post(cid, 'Summarize this')
    configure(env, token, aid['id'])
    with env.http(token) as h:
        assert [a['id'] for a in h.get('/summary-agents').json()['agents']] == [aid['id']]
        for changes in [{'summary_agent_id': foreign['id']}, {'summary_agent_id': True},
                        {'summary_prompt': 'x' * 2001}]:
            assert h.put('/me/prefs', json=changes).status_code in (400, 403)
    job = sam.request_summary(cid, root['id'], request_id='restart')
    env.restart()
    sam = env.client(token)
    agent = env.client(agent_token)
    assert sam.request_summary(cid, root['id'], request_id='restart')['id'] == job['id']
    agent.complete_summary(job['id'], 'Shared after restart')
    assert sam.summaries(cid, root['id'])['summaries'][0]['body'] == 'Shared after restart'
    env.op.update_identity(sam.me()['id'], role='viewer')
    with env.http(token) as h:
        assert h.get('/summary-agents').json()['agents'] == []
    with pytest.raises(BoardError):
        agent.summary_request(job['id'])
