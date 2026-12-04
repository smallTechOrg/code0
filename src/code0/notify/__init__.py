"""Notifications (Phase 3, spec/architecture.md → "Notifications", spec/agent.md §11).

Slice 3A ships this package as a stub: ``routes.py`` (an empty router) and ``loop.py`` (no-op
``start``/``stop`` and a ``sweep()`` that sends nothing). Slice 3B replaces it with ``base.py``
(``Notification``, ``SendResult``, ``Notifier``, ``get_notifier``/``reset_notifier``), ``zer0.py``,
``log.py``, ``outbox.py`` (``sweep(limit=50, budget_s=10.0) -> int``), ``messages.py`` and real
``loop.py``/``routes.py``. The outbox table (``notifications``) and the build/user fields
(``notify``, ``notify_cursor``, ``users.notify_default``) already exist (migration ``0003_away_mode``).
"""
