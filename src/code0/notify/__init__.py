"""Notifications (Phase 3, slice 3B; spec/architecture.md → "Notifications", spec/agent.md §11).

- ``base.py`` — ``Notification``, ``SendResult``, ``Notifier``, ``get_notifier``/``reset_notifier``.
- ``log.py`` — ``NullNotifier`` (``CODE0_NOTIFIER=none``, rows ``skipped``) and ``LogNotifier``
  (``log``: one JSON ``event=notify`` line).
- ``zer0.py`` — ``Zer0HubNotifier`` (spec/api.md → "Outbound: Zer0 notify").
- ``messages.py`` — the fixed texts.
- ``outbox.py`` — ``sweep(limit=50, budget_s=10.0, build_id=None) -> int`` over the ``notifications``
  table (``build_id``: that build's rows first).
- ``loop.py`` — the 5 s sweep loop; ``routes.py`` — prefs + per-build toggle API, lifespan hooks.

``POST /internal/builds/{id}/finished`` also runs one bounded ``outbox.sweep(budget_s=5, build_id=<caller>)``
before answering.
"""
