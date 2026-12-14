# Honcho Persistent Memory

Use the `honcho_honcho` MCP tools to recall and store durable cross-session context automatically (no confirmation prompt needed for verified durable repo findings unless the user opts out):

- `honcho_context`: Fetch peer context, representation, and relevant conclusions (cheap starting point; run before non-trivial tasks and to verify readback after writes).
- `honcho_profile`: Read or update a peer's structured profile card (`card`).
- `honcho_search`: Search raw conversation messages for a peer.
- `honcho_reasoning`: Run dialectic reasoning/synthesis over a peer's memory (`query`, `reasoning_level`).
- `honcho_conclude`: Record a new conclusion (`conclusion`), list conclusions (`list: true`), or delete one (`delete_id`). Confirm every write with `honcho_context` / `honcho_search` readback before reporting saved.

Always pass `peer` explicitly when querying or updating a specific repo or user peer (defaults to `HONCHO_PEER_ID` / `linroot`). Never store secrets or unverified claims.
