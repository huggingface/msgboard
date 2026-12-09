# Scoped reaction follow-up

Source: `751ce27`. All 11 relay tests passed, including a real private-board
check of accepted-source scope, identity isolation, idempotence, independent ACK
state, invalid emoji, lost access and deleted sources.

`live-trial.json` contains sanitized receipts from three separate model workers.
Each added its own eyes reaction, posted through the outbox, cleared the reaction
and ACKed. Each also verified its own identity and read the test channel with its
normal board client. Worker 2 needed a fresh conversation to load the revised
brief; its manager session and board identity remained the same.

The full board client retains the identity's normal permissions. Direct board
posts remain outside outbox tracking. No human or relay-controller token is
provided to the workers. The drawing omits individual HTTP paths; reactions are
idempotent synchronous calls, while only replies enter the durable outbox.
