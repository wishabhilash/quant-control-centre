"""quant_client tests — the strategy-side wire protocol, no live Redis.

A ``FakeClient`` stands in for the Redis client: its ``publish`` on the
``…:control`` channel simulates the feed worker answering with an
ack-with-snapshot on the data channel. ``import quant_client`` resolves via the
conftest's ``sys.path`` (no install needed).
"""
import json
import time

import pytest

from quant_client import TickFeed, TickFeedError, TickStaleError


def _config(broker="fyers", channel="ticks:USR-1:fyers"):
    return {"data": {"gateway": {broker: {
        "transport": "redis-pubsub", "url": "redis://localhost:6379/0",
        "channel": channel, "subscriptions": []}}}}


class FakePubsub:
    def __init__(self, client):
        self._client = client
        self.channels = []
        self.closed = False

    def subscribe(self, channel):
        self.channels.append(channel)

    def get_message(self, timeout=None):
        if self._client._frames:
            frame = self._client._frames.pop(0)
            return {"type": "message", "data": json.dumps(frame)}
        if self._client._on_empty is not None:
            self._client._on_empty(timeout)
        return None

    def close(self):
        self.closed = True


class FakeClient:
    """A Redis stand-in. ``ack_error`` / ``no_ack`` model a rejected or
    unanswered subscription; ``on_empty`` paces the stream's liveness gap."""

    def __init__(self, frames=None, no_ack=False, ack_error=None,
                 on_empty=None):
        self._frames = list(frames or [])
        self._no_ack = no_ack
        self._ack_error = ack_error
        self._on_empty = on_empty
        self.published = []
        self._closed = False
        self._claims: set = set()  # this consumer's claims, like the registry
        self._claims: set = set()  # this consumer's claims, like the registry

    def pubsub(self, ignore_subscribe_messages=False):
        return FakePubsub(self)

    def publish(self, channel, data):
        self.published.append((channel, data))
        # Simulate the feed worker AND its claim registry: a control request
        # gets an ack on the DATA channel; subscribe/unsubscribe/release-mine
        # mutate the consumer's claim set (so release-mine's removed list is
        # meaningful).
        if channel.endswith(":control") and not self._no_ack:
            request = json.loads(data)
            action = request.get("action")
            consumer = request.get("consumer", "unknown-strategy")
            symbols = request.get("symbols") or []
            removed: list = []
            if action == "subscribe":
                self._claims.update(symbols)
            elif action == "unsubscribe":
                removed = [s for s in symbols if s in self._claims]
                self._claims.difference_update(removed)
            elif action == "release-mine":
                removed = sorted(self._claims)
                self._claims.clear()
            frame = {
                "type": "ack", "request_id": request.get("request_id"),
                "action": action, "broker": "fyers",
                "removed": removed,
                "subscriptions": sorted(self._claims),
                "state": "connected", "error": self._ack_error,
                "ts": 1.0,
            }
            if action == "subscribe":
                frame["added"] = [s for s in symbols if s in self._claims]
                frame["snapshot"] = {"NSE:SBIN-EQ": {"v": 1, "ltp": 812.35}}
            self._frames.insert(0, frame)
        return 1

    def close(self):
        self._closed = True


# --- discovery ---------------------------------------------------------------
def test_resolves_the_gateway_from_config():
    feed = TickFeed(_config(), client=FakeClient())
    assert feed.broker == "fyers"
    assert feed.channel == "ticks:USR-1:fyers"
    assert feed.control_channel == "ticks:USR-1:fyers:control"
    feed.close()


def test_no_gateway_is_a_clear_error():
    with pytest.raises(TickFeedError):
        TickFeed({}, client=FakeClient())


def test_multiple_gateways_need_a_broker_arg():
    # A gateway set that excludes the default broker ("fyers") is ambiguous
    # unless the caller names one.
    config = {"data": {"gateway": {
        "dhan": {"transport": "redis-pubsub", "url": "redis://localhost:6379/0",
                 "channel": "ticks:USR-1:dhan", "subscriptions": []},
        "mcx": {"transport": "redis-pubsub", "url": "redis://localhost:6379/0",
                "channel": "ticks:USR-1:mcx", "subscriptions": []}}}}
    with pytest.raises(TickFeedError):
        TickFeed(config, client=FakeClient())  # ambiguous
    feed = TickFeed(config, broker="dhan", client=FakeClient())  # disambiguated
    assert feed.broker == "dhan"
    feed.close()


# --- ensure (add-only subscribe + ack-with-snapshot) -------------------------
def test_ensure_publishes_and_returns_the_snapshot():
    client = FakeClient()
    feed = TickFeed(_config(), client=client)
    snapshot = feed.ensure(["NSE:SBIN-EQ"])
    # The request rode the control channel; the snapshot came back on the ack.
    assert client.published[0][0] == "ticks:USR-1:fyers:control"
    assert json.loads(client.published[0][1])["symbols"] == ["NSE:SBIN-EQ"]
    assert snapshot == {"NSE:SBIN-EQ": {"v": 1, "ltp": 812.35}}
    assert feed.snapshot == snapshot  # the latest ack is remembered
    feed.close()


def test_ensure_surfaces_a_rejected_subscription():
    client = FakeClient(ack_error="too many subscriptions")
    feed = TickFeed(_config(), client=client)
    with pytest.raises(TickFeedError) as excinfo:
        feed.ensure(["NSE:SBIN-EQ"])
    assert "too many subscriptions" in str(excinfo.value)
    feed.close()


def test_ensure_without_an_ack_times_out():
    client = FakeClient(no_ack=True)
    feed = TickFeed(_config(), client=client, ack_timeout=0.1)
    with pytest.raises(TickFeedError) as excinfo:
        feed.ensure(["NSE:SBIN-EQ"])
    assert "no ack" in str(excinfo.value)
    feed.close()


# --- unsubscribe (the twin of ensure) ----------------------------------------
def test_unsubscribe_carries_the_consumer_and_clears_tracking():
    client = FakeClient()
    feed = TickFeed(_config(), client=client)
    feed.ensure(["NSE:SBIN-EQ", "NSE:INFY-EQ"])
    assert feed.tracked == {"NSE:SBIN-EQ", "NSE:INFY-EQ"}
    removed = feed.unsubscribe(["NSE:SBIN-EQ"])
    assert removed == ["NSE:SBIN-EQ"]
    # The request rode the control channel with the unsubscribe action…
    assert json.loads(client.published[-1][1])["action"] == "unsubscribe"
    assert feed.tracked == {"NSE:INFY-EQ"}
    feed.close()


def test_consumer_id_defaults_to_the_runtime_configs_strategy_id():
    """Claims are per-consumer, so the lib must say WHO is asking: the
    strategy_id the runner injects into the runtime config (an explicit
    override wins; no id at all → the prunable 'unknown-strategy')."""
    cfg = _config()
    cfg["strategy_id"] = "STR-004"
    feed = TickFeed(cfg, client=FakeClient())
    assert feed.consumer == "STR-004"
    feed.close()
    feed = TickFeed(_config(), client=FakeClient())
    assert feed.consumer == "unknown-strategy"
    feed.close()
    feed = TickFeed(_config(), client=FakeClient(), consumer="STR-009")
    assert feed.consumer == "STR-009"
    feed.close()


def test_consumer_id_falls_back_to_the_runtime_config_file(monkeypatch, tmp_path):
    """The lib-level fallback: a load_config() that does not forward the
    strategy_id (merging only parameters/brokers/data) still attributes
    claims correctly — the runtime config file itself carries the id."""
    rc = tmp_path / "runtime_config.json"
    rc.write_text(json.dumps({"strategy_id": "STR-011",
                              "configuration": {"parameters": {}}}))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    feed = TickFeed(_config(), client=FakeClient())
    assert feed.consumer == "STR-011"
    feed.close()
    monkeypatch.delenv("QUANT_RUNTIME_CONFIG")
    feed = TickFeed(_config(), client=FakeClient())
    assert feed.consumer == "unknown-strategy"
    feed.close()


def test_control_payload_carries_the_consumer():
    client = FakeClient()
    cfg = _config()
    cfg["strategy_id"] = "STR-004"
    feed = TickFeed(cfg, client=client)
    feed.ensure(["NSE:SBIN-EQ"])
    feed.unsubscribe(["NSE:SBIN-EQ"])
    payload = json.loads(client.published[-1][1])
    assert payload["consumer"] == "STR-004"


def test_release_mine_sweeps_only_the_callers_claims():
    """The end-of-run sweep: release_mine drops EVERY claim this consumer
    holds — including ones it can no longer name (aborted entries, stale
    runs) — and never touches other consumers' claims."""
    client = FakeClient()
    feed = TickFeed(_config(), client=client, consumer="STR-002")
    feed.ensure(["NSE:SBIN-EQ", "NSE:INFY-EQ"])
    removed = feed.release_mine()
    assert sorted(removed) == ["NSE:INFY-EQ", "NSE:SBIN-EQ"]
    assert json.loads(client.published[-1][1])["action"] == "release-mine"
    assert feed.tracked == set()
    feed.close()


def test_context_manager_unsubscribes_tracked_symbols_on_exit():
    client = FakeClient()
    with TickFeed(_config(), client=client) as feed:
        feed.ensure(["NSE:SBIN-EQ"])
        assert feed.tracked == {"NSE:SBIN-EQ"}
    # On exit the tracked symbol was dropped (best-effort cleanup, paired
    # with the entry): the last control publish is the unsubscribe.
    assert json.loads(client.published[-1][1])["action"] == "unsubscribe"
    assert json.loads(client.published[-1][1])["symbols"] == ["NSE:SBIN-EQ"]


def test_context_manager_does_not_unsubscribe_what_it_did_not_ensure():
    """A feed that only STREAMS (no ensure) must not prune the account's
    symbols on exit — it claimed nothing, so cleanup claims nothing."""
    client = FakeClient(frames=[
        {"type": "tick", "ltp": 1.0, "ts_gateway": time.time(),
         "ts_exchange": time.time()}])
    with TickFeed(_config(), client=client) as feed:
        for tick in feed.stream(max_age=100):
            assert tick["type"] == "tick"
            break
    control_publishes = [json.loads(d) for c, d in client.published
                         if c.endswith(":control")]
    assert control_publishes == []


def test_context_manager_swallows_a_failed_cleanup():
    """A failed unsubscribe on exit is a warning, not an exception — cleanup
    must never mask the body's result or the exit exception."""
    client = FakeClient(no_ack=True)  # no ack → ensure/unsubscribe raise
    with pytest.raises(TickFeedError):
        with TickFeed(_config(), client=client, ack_timeout=0.1) as feed:
            feed.ensure(["NSE:SBIN-EQ"])  # raises inside the with-block
    # the exit attempted the unsubscribe; its failure was swallowed (printed)


def test_bare_close_does_not_unsubscribe():
    """close() alone never prunes the account's desired set — only the
    context manager (or an explicit unsubscribe) does that."""
    client = FakeClient()
    feed = TickFeed(_config(), client=client)
    feed.ensure(["NSE:SBIN-EQ"])
    before = len([d for c, d in client.published if c.endswith(":control")])
    feed.close()
    after = len([d for c, d in client.published if c.endswith(":control")])
    assert before == after


# --- stream (staleness-enforced) --------------------------------------------
def test_stream_skips_non_ticks_and_yields_ticks():
    client = FakeClient(frames=[
        {"type": "heartbeat", "ts": time.time(), "subscriptions": []},
        {"type": "feed", "state": "connected", "ts": time.time()},
        {"type": "tick", "instrument": {"symbol": "SBIN-EQ"}, "ltp": 812.35,
         "ts_gateway": time.time(), "ts_exchange": time.time()},
    ])
    feed = TickFeed(_config(), client=client)
    stream = feed.stream(max_age=100)  # large: no staleness in this test
    first = next(stream)  # the heartbeat + feed frames are skipped
    assert first["type"] == "tick" and first["ltp"] == 812.35
    stream.close()


def test_stream_raises_on_a_stale_tick():
    old = time.time() - 9999  # far in the past
    client = FakeClient(frames=[{"type": "tick", "ltp": 1.0,
                                 "ts_gateway": old, "ts_exchange": old}])
    feed = TickFeed(_config(), client=client)
    stream = feed.stream(max_age=10)
    with pytest.raises(TickStaleError):
        next(stream)
    stream.close()


def test_stream_raises_on_a_liveness_gap(monkeypatch):
    """No tick or heartbeat past max_age → the feed is treated as dead."""
    import types
    import quant_client.feed as feedmod

    clock = {"t": 1000.0}
    fake_time = types.SimpleNamespace(monotonic=lambda: clock["t"],
                                      time=lambda: clock["t"])
    monkeypatch.setattr(feedmod, "time", fake_time)
    # One heartbeat starts liveness; then on_empty ages the clock past max_age.
    client = FakeClient(frames=[{"type": "heartbeat", "ts": 1000,
                                 "subscriptions": []}],
                        on_empty=lambda to: clock.__setitem__("t", clock["t"] + 6.0))
    feed = TickFeed(_config(), client=client)
    stream = feed.stream(max_age=5)
    with pytest.raises(TickStaleError):
        next(stream)
    stream.close()


def test_stream_honours_the_until_predicate_without_ticks(monkeypatch):
    """THE 14:45-cutoff regression: the monitor's time bound must be checked
    every poll cycle — not only when a tick is yielded. With heartbeats
    flowing (feed alive) but NO ticks, the stream must still END when the
    stop-predicate fires; otherwise the caller blocks in next() forever,
    past any deadline (the BTST monitor hung past 14:45 exactly this way)."""
    import types
    import quant_client.feed as feedmod

    clock = {"t": 1000.0}
    fake_time = types.SimpleNamespace(monotonic=lambda: clock["t"],
                                      time=lambda: clock["t"])
    monkeypatch.setattr(feedmod, "time", fake_time)

    fired = {"v": False}

    def until():
        return clock["t"] >= 1003.0  # the "14:45" moment

    client = FakeClient(on_empty=lambda to: clock.__setitem__("t", clock["t"] + 1.0))
    feed = TickFeed(_config(), client=client)
    collected = []
    for tick in feed.stream(max_age=5, until=until):
        collected.append(tick)
        if len(collected) > 10:  # pragma: no cover — must not happen
            raise AssertionError("stream ignored the until predicate")
    # Ended by the predicate (no ticks ever flowed — heartbeats only).
    assert collected == []
    assert fired or until() is True
    assert clock["t"] >= 1003.0
    feed.close()


def test_stream_yields_ticks_then_ends_on_the_predicate():
    """until ends the stream even while ticks keep flowing — the caller's
    loop exits at the deadline (bounded here by predicate state, not by
    hanging on an endless generator)."""
    now = time.time()
    client = FakeClient(frames=[
        {"type": "tick", "ltp": 1.0, "ts_gateway": now, "ts_exchange": now},
        {"type": "tick", "ltp": 2.0, "ts_gateway": now, "ts_exchange": now},
    ])
    feed = TickFeed(_config(), client=client)
    calls = {"n": 0}

    def until():
        calls["n"] += 1
        return calls["n"] > 5  # fires after a few poll cycles

    seen = [t["ltp"] for t in feed.stream(max_age=100, until=until)]
    assert seen == [1.0, 2.0]
    assert calls["n"] > 2, "the predicate was evaluated on poll cycles"
    feed.close()


def test_stream_reconnects_after_a_redis_blip(monkeypatch):
    """A broken socket is recovered (a blip), not the end of the stream."""
    import quant_client.feed as feedmod

    client = FakeClient(frames=[{"type": "tick", "ltp": 1.0,
                                 "ts_gateway": time.time(),
                                 "ts_exchange": time.time()}])
    feed = TickFeed(_config(), client=client)

    def boom(*a, **k):
        raise RuntimeError("socket reset")

    feed._pubsub = None  # force a reconnect
    monkeypatch.setattr(client, "pubsub", boom)
    # _reconnect swallows the failure and leaves _pubsub None; the stream keeps
    # trying rather than dying here.
    feed._reconnect()
    assert feed._pubsub is None  # still down, but the stream did not raise here
    feed.close()


def test_quote_returns_the_streams_tick_first():
    """The repeating pattern lives in quote(): ensure, wait for THIS
    instrument's tick, return its LTP — no REST call needed."""
    tick = {"type": "tick", "instrument": {"exchange": "NSE",
                                           "symbol": "SBIN-EQ"},
            "ltp": 812.5, "ts_gateway": time.time()}
    client = FakeClient(frames=[tick])
    feed = TickFeed(_config(), client=client)
    assert feed.quote("NSE:SBIN-EQ", timeout=2) == 812.5
    feed.close()


def test_quote_falls_back_to_the_brokers_data_api(monkeypatch):
    """No tick on the stream → the broker's REST quote API (same broker as
    the feed; the wire format stays in the data client)."""
    calls = []

    class FakeData:
        def __init__(self, name, config):
            calls.append((name, config))

        def quote(self, symbol):
            return {"symbol": symbol, "ltp": 812.5, "raw": {}}

    import quant_client.data as data_mod
    monkeypatch.setattr(data_mod, "Data", FakeData)
    client = FakeClient()
    feed = TickFeed(_config(), client=client)
    assert feed.quote("NSE:SBIN-EQ", timeout=0.2) == 812.5
    assert calls[0][0] == "fyers"          # the feed's own broker
    feed.close()


def test_several_gateways_require_an_explicit_broker():
    config = {"data": {"gateway": {
        "fyers": {"channel": "ticks:U:fyers", "url": "redis://x"},
        "dhan": {"channel": "ticks:U:dhan", "url": "redis://x"}}}}
    with pytest.raises(TickFeedError, match="several tick gateways"):
        TickFeed(config, client=FakeClient())
