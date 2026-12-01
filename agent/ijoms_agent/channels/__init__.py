"""Customer channels (Phase 2): the WhatsApp Business Platform (Cloud API). Switched on by
ENABLE_WHATSAPP (default off); while off, nothing in this package is imported.

What goes here (architecture Phase 2/3 section 6):
  - a module exposing ``router`` (fastapi.APIRouter) with GET/POST /v1/channels/whatsapp/webhook.
    Verify X-Hub-Signature-256 on the RAW body first: ``webhooks.raw_body`` + ``webhooks.verify_signature``.
  - ``jobs.py`` with ``register(worker)``: the ``inbound_message`` job handler. It loads the session,
    runs ``engine.run_turn(..., order_sink=RepoOrderSink(...).with_customer(id), mode=cfg.mode)``,
    saves the state, then ``await events.emit_turn_complete(business, result.state, result)``.
  - the Graph API client, outbound mapping, STOP/START/HUMAN commands, the 24-hour window.
Use ``channels_config`` for per-business config and secrets, ``repos`` for storage and
``ratelimit.Limits.check_business`` / ``daily_for`` for per-business caps.
"""
