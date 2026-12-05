"""The Zer0 MCP surface at ``/mcp`` (spec/architecture.md → "Zer0 MCP surface"; slice 4F).

Named ``zer0`` — never ``mcp``, which would shadow the SDK. ``identity.py`` verifies the per-call
``X-Zer0-Identity`` token (zer0 ``spec/identity.md`` §A), ``tools.py`` holds ``list_builds`` /
``get_build`` / ``start_build``, and ``server.py`` mounts the SDK's stateless streamable-HTTP server
behind the ``CODE0_MCP_TOKEN`` bearer check.
"""
