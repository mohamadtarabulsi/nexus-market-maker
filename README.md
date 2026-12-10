# Nexus Market Maker

Nexus's public edition demonstrates the lifecycle of a resting limit order in a binary market. It tracks partial fills, rejects inconsistent fill events, computes the weighted average entry price, and cancels outstanding quantity. Replayed fills with the same event ID are applied once.

## Quick start

Python 3.11 or newer. There are no external dependencies.

```sh
python3 paper_maker.py
```

The example uses a fictional order and fills. To replay a different lifecycle, import `OrderTracker` and supply your own limit price, order size, and fill events. The simulator runs locally with no exchange account and no live execution.

MIT licensed.
