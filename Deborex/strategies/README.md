# Deborex Strategies

Independent strategy programs live here.

They **must not** import `deborex.engine` internals for signal generation.
They submit versioned `OrderIntent` JSON (or call the broker CLI/API).

See `examples/submit_market_intent_example.py` for a minimal external client.
