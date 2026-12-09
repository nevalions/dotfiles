# Honcho Persistent Memory

Use the `honcho_honcho` MCP tools to recall and store durable cross-session context:

- `honcho_context`: Fetch peer context, representation, and relevant conclusions (cheap starting point).
- `honcho_profile`: Read or update a peer's structured profile card (`card`).
- `honcho_search`: Search raw conversation messages for a peer.
- `honcho_reasoning`: Run dialectic reasoning/synthesis over a peer's memory (`query`, `reasoning_level`).
- `honcho_conclude`: Record a new conclusion (`conclusion`), list conclusions (`list: true`), or delete one (`delete_id`).

Always pass `peer` explicitly when querying or updating a specific repo or user peer (defaults to `HONCHO_PEER_ID` / `linroot`).
