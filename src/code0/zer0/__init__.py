"""The Zer0 MCP surface at ``/mcp`` (spec/architecture.md → "Zer0 MCP surface"; slice 4F).

Named ``zer0`` — never ``mcp``, which would shadow the SDK. Slice 4A ships only the no-op
``server.mount``; 4F adds ``identity.py``, ``tools.py`` and the real ``server.py``.
"""
