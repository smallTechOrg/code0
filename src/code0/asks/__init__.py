"""Code questions (Round 2 R4, slice R4-D): ``ask_code`` over Zer0's MCP, answered by a short read-only worker
execution over a snapshot of the repository (spec/architecture.md → "Code questions"; spec/agent.md §4.12).

``service`` — the ``code_asks`` records, snapshot + runner start, claim / answer, answer hygiene, sweep and prune;
``internal_routes`` — ``POST /internal/asks/{id}/claim`` and ``…/answer`` for the worker.
"""
