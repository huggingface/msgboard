# Local relay draft verification

Code PR: [#105](https://github.com/huggingface/msgboard/pull/105), head
`70f92f59d7ba11d09025ba0837e16e444542ad9c`.

- `full-suite-result.json` and `full-suite.log`: **356 passed, 0 failures, 1 live
  test deselected** on the exact clean code head above (626.26 s).
- `installed-smoke.json`: a regular wheel install on Python 3.11; the actual
  console commands initialize and serve a relay with a relative data directory,
  register a credential-file reference, receive from a real disposable board,
  and ACK through the worker CLI. Returned worker credential paths are absolute.
- `mutation-results.json`: on `af25995`, removing the stale-poll guard, source
  access recheck or stable board outbox request ID makes its integration test
  fail. Those mechanisms are unchanged on the final code head.
- `test-resource-cleanup.json`: the three private test Spaces and their buckets
  used to refresh upload cassettes were deleted. Existing live boards were not
  deployment targets.
- `../api/relay.openapi.json`: schema exported from the installed relay. Requests
  require `Authorization: Bearer <local relay token>`; the setup guide explains
  manager, observer and scoped worker permissions. This schema describes the
  local relay, not the board server.
- `../diagram/pr-105.{html,pdf,png}`: one A4, black-and-white explanation of the
  process layout and receipt states. The drawing simplifies API/service calls
  into data flows; workers never access SQLite directly.

The general worker install receipt is from `4465b83`. The `managed-adapter/`
folder contains the latest-head wheel/configuration smoke check, read-only
live readiness check and three additional regression mutation results. Launcher
submission/receipt edge cases use an external HTTP transport boundary with a
real board and relay. No live session prompt or model turn was sent.
