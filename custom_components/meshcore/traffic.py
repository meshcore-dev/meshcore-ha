"""Mesh traffic policy: the lanes every RF send crosses and the node schedule.

Every mesh request the integration makes is classified into a lane and paid
for here, and every tracked node's next poll comes from these pure helpers, so
the difference between the frozen ``legacy`` numbers and the ``governed`` ones
is a flag rather than a second code path.

``legacy`` (the default) reproduces the integration's historical arithmetic
exactly: one 20-token bucket refilling a token every 120 s, one token per mesh
request whatever it costs the mesh, lanes ignored, a denial counted as a node
failure, a backoff sized to fit five retries inside the refresh window, and
auto-disable that only ever reaches repeaters in the status loop.

``governed`` governs flood traffic, which is what actually costs the mesh. The
budget is flat per radio -- tracking more nodes shares it rather than growing
it -- and split into three independent lanes so unrouted polling can never
starve a routed poll or a message the user sent. It defers instead of failing
when a lane runs dry, and applies auto-disable to clients and telemetry too.
A node failing over a known route retries on the legacy spacing; only flooded
attempts pay the long backoff. When a failing node's route is reset, governed
rediscovers it at once rather than waiting out that backoff.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

from .config import get_conf
from .const import (
    CONF_DEVICE_DISABLED,
    CONF_REPEATER_NEIGHBORS_ENABLED,
    CONF_REPEATER_TELEMETRY_ENABLED,
    CONF_TRAFFIC_POLICY,
    DEFAULT_TRAFFIC_POLICY,
    MAX_FAILURES_BEFORE_PATH_RESET,
    MAX_REPEATER_FAILURES_BEFORE_LOGIN,
    MIN_UPDATE_INTERVAL,
    RATE_LIMITER_CAPACITY,
    RATE_LIMITER_REFILL_RATE_SECONDS,
    REPEATER_BACKOFF_BASE,
)
from .rate_limiter import TokenBucket

TrafficPolicy = Literal["legacy", "governed"]
Lane = Literal["flood", "direct", "messages"]

POLICY_LEGACY: Final[TrafficPolicy] = "legacy"
POLICY_GOVERNED: Final[TrafficPolicy] = "governed"
TRAFFIC_POLICIES: Final = (POLICY_LEGACY, POLICY_GOVERNED)

LANE_FLOOD: Final[Lane] = "flood"
LANE_DIRECT: Final[Lane] = "direct"
LANE_MESSAGES: Final[Lane] = "messages"

# The governed budget, flat per radio and shared by every tracked node:
# lane -> (burst capacity, credits refilled per hour). Flood carries everything
# that rebroadcasts across the mesh (including channel messages and unrouted
# sends); routed polling runs in direct; routed user messages and repeater CLI
# commands get their own generous burst so manual admin is not throttled.
GOVERNED_LANES: Final[dict[Lane, tuple[int, int]]] = {
    LANE_FLOOD: (10, 30),
    LANE_DIRECT: (30, 180),
    LANE_MESSAGES: (30, 90),
}

# Credits scheduled background polling must leave untouched in each lane so
# manual logins, status checks, and user sends always have headroom.
GOVERNED_POLL_RESERVE: Final[dict[Lane, int]] = {
    LANE_FLOOD: 2,
    LANE_DIRECT: 5,
    LANE_MESSAGES: 0,
}

# A zero-hop contact (out_path_len == 0) is heard directly by the companion and
# triggers zero repeater retransmissions, so it pays a quarter credit.
ZERO_HOP_COST: Final = 0.25

# Target ceiling (credits/hour) for scheduled polling across all tracked nodes
# on one hub, used to scale the minimum poll interval as tracked nodes grow.
GOVERNED_POLL_BUDGET_PER_HOUR: Final = 120
NEIGHBOURS_POLL_WEIGHT: Final = 2

OP_STATUS: Final = "status"
OP_TELEMETRY: Final = "telemetry"
OP_LOGIN: Final = "login"
OP_NEIGHBOURS: Final = "neighbours"
OP_FIRMWARE: Final = "firmware"
OP_MESSAGE: Final = "message"
OP_CHANNEL_MESSAGE: Final = "channel_message"
OP_TRACE: Final = "trace"
OP_ADVERT: Final = "advert"
OP_PATH_DISCOVERY: Final = "path_discovery"

# User-driven unicast/source-routed operations; unrouted targets still flood.
MESSAGE_OPS: Final = frozenset({OP_MESSAGE, OP_TRACE})
# Operations that reach the whole mesh however much it knows about the target.
FLOOD_OPS: Final = frozenset({OP_ADVERT, OP_PATH_DISCOVERY, OP_CHANNEL_MESSAGE})

NODE_REPEATER: Final = "repeater"
NODE_CLIENT: Final = "client"

LOGIN_COOLDOWN_SECONDS: Final = 3600
LEGACY_RETRY_WINDOW_DIVISOR: Final = 31 * 2
GOVERNED_BACKOFF_CAP_SECONDS: Final = 86400
GOVERNED_BACKOFF_JITTER: Final = 0.1
# Path discoveries sent back to back after a route reset, charged one flood
# credit between them.
PATH_HEAL_ATTEMPTS: Final = 3
SECONDS_PER_HOUR: Final = 3600


def resolve_policy(config_entry: Any) -> TrafficPolicy:
    """Return the entry's traffic policy, reading options before data."""
    value = get_conf(config_entry, CONF_TRAFFIC_POLICY, DEFAULT_TRAFFIC_POLICY)
    return POLICY_GOVERNED if value == POLICY_GOVERNED else POLICY_LEGACY


def iso_timestamp(epoch_seconds: float) -> str:
    """Format an epoch second as a UTC ISO timestamp for entity attributes."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).isoformat()


def classify_lane(op: str, contact: Any = None, *, path_reset: bool = False) -> Lane:
    """Return the lane an operation spends from.

    Operations that broadcast across the mesh (adverts, path discovery, channel
    messages, and sends to contacts with no known path) spend from ``flood``.
    Routed user messages, repeater CLI commands, and explicit traces spend from
    ``messages``. Routed status/telemetry/login/neighbour queries use ``direct``.
    """
    if op in FLOOD_OPS or path_reset:
        return LANE_FLOOD
    out_path_len = contact.get("out_path_len") if isinstance(contact, Mapping) else None
    if op == OP_TRACE:
        if contact is not None and (out_path_len is None or out_path_len < 0):
            return LANE_FLOOD
        return LANE_MESSAGES
    if out_path_len is None or out_path_len < 0:
        return LANE_FLOOD
    if op in MESSAGE_OPS:
        return LANE_MESSAGES
    return LANE_DIRECT


def request_cost(lane: Lane, contact: Any = None) -> float:
    """Return the credit cost for a send on ``lane`` to ``contact``.

    Floods always pay a full credit. Zero-hop direct neighbours (``out_path_len == 0``)
    cause no repeater retransmissions on ``direct`` or ``messages`` and pay
    ``ZERO_HOP_COST``.
    """
    if lane == LANE_FLOOD:
        return 1.0
    if isinstance(contact, Mapping) and contact.get("out_path_len") == 0:
        return ZERO_HOP_COST
    return 1.0


def poll_units(
    repeaters: Iterable[Mapping[str, Any]] = (),
    clients: Iterable[Mapping[str, Any]] = (),
    auto_disabled: Iterable[str] = (),
) -> int:
    """Count per-cycle poll requests across active tracked repeaters and clients."""
    disabled_prefixes = set(auto_disabled)
    units = 0
    for repeater in repeaters:
        if repeater.get(CONF_DEVICE_DISABLED, False):
            continue
        if repeater.get("pubkey_prefix", "") in disabled_prefixes:
            continue
        units += 1
        if repeater.get(CONF_REPEATER_TELEMETRY_ENABLED, False):
            units += 1
        if repeater.get(CONF_REPEATER_NEIGHBORS_ENABLED, False):
            units += NEIGHBOURS_POLL_WEIGHT
    for client in clients:
        if client.get(CONF_DEVICE_DISABLED, False):
            continue
        if client.get("pubkey_prefix", "") in disabled_prefixes:
            continue
        units += 1
    return units


def min_poll_interval(policy: TrafficPolicy, units: int) -> int:
    """Return the minimum poll interval (seconds) for ``units`` active poll units."""
    if policy != POLICY_GOVERNED or units <= 0:
        return MIN_UPDATE_INTERVAL
    seconds_per_unit = SECONDS_PER_HOUR // GOVERNED_POLL_BUDGET_PER_HOUR
    return max(MIN_UPDATE_INTERVAL, units * seconds_per_unit)


def effective_poll_interval(policy: TrafficPolicy, configured: int, units: int) -> int:
    """Clamp ``configured`` up to the policy's minimum poll interval."""
    if policy != POLICY_GOVERNED:
        return configured
    return max(configured, min_poll_interval(policy, units))


def backoff_delay(
    policy: TrafficPolicy, failure_count: int, interval: int, *, routed: bool = False
) -> int:
    """Return the seconds a failing node waits before its next attempt.

    Legacy sizes a base interval so five retries fit inside half the refresh
    window and never delays past one refresh interval. Governed does the same
    when the failed attempt went over a known route, since a routed retry costs
    the mesh little. A flooded attempt keeps doubling the configured interval
    up to a day, jittered so a mesh-wide outage does not resynchronise every
    node onto the same second.
    """
    if policy != POLICY_GOVERNED or routed:
        base_interval = max(1, interval // LEGACY_RETRY_WINDOW_DIVISOR)
        return min(base_interval * (REPEATER_BACKOFF_BASE**failure_count), interval)

    delay = min(interval * (REPEATER_BACKOFF_BASE**failure_count), GOVERNED_BACKOFF_CAP_SECONDS)
    return min(
        int(delay * (1 + random.uniform(-GOVERNED_BACKOFF_JITTER, GOVERNED_BACKOFF_JITTER))),
        GOVERNED_BACKOFF_CAP_SECONDS,
    )


def should_login(
    policy: TrafficPolicy, failures: int, last_login_ts: float, now: float
) -> bool:
    """Whether a repeater has failed enough, and waited long enough, to re-login."""
    if failures < MAX_REPEATER_FAILURES_BEFORE_LOGIN:
        return False
    return now - last_login_ts >= LOGIN_COOLDOWN_SECONDS


def should_reset_path(
    policy: TrafficPolicy, failures: int, has_path: bool, disabled: bool
) -> bool:
    """Whether a failing node's routing path should be rediscovered.

    Both policies honour the per-node toggle and only reset a path the node
    actually has: clearing an unknown path would force a flood.
    """
    if disabled or not has_path:
        return False
    return failures >= MAX_FAILURES_BEFORE_PATH_RESET


def denial_counts_as_failure(policy: TrafficPolicy) -> bool:
    """Whether a budget denial is recorded against the node.

    Legacy blames the node for traffic HA chose not to send. Governed defers
    the poll to the moment its lane has credit again instead.
    """
    return policy != POLICY_GOVERNED


def heals_path(policy: TrafficPolicy) -> bool:
    """Whether a path reset is followed at once by a burst of path discoveries."""
    return policy == POLICY_GOVERNED


def auto_disable_applies(
    policy: TrafficPolicy, node_type: str, *, telemetry: bool = False
) -> bool:
    """Whether inactivity auto-disable covers this node type in this loop.

    Legacy only ever disables repeaters, and only from the status loop: the
    telemetry loops keep polling a node the status loop gave up on, and a
    client is never added to the set at all. Governed covers both node types
    in both loops.
    """
    if policy == POLICY_GOVERNED:
        return True
    return node_type == NODE_REPEATER and not telemetry


class MeshBudget:
    """The credits every mesh send spends, flat per radio.

    Under ``legacy`` this is the historical single token bucket -- capacity
    20, one token every 120 s, one token per request -- and the lane a caller
    names is ignored. Under ``governed`` each lane owns a bucket from
    ``GOVERNED_LANES``, so polling a node the mesh has no route to cannot
    spend the credit a routed poll or a user's message needs.
    """

    def __init__(self, policy: TrafficPolicy) -> None:
        """Build the buckets for the policy; the rates never move after this."""
        self._policy: TrafficPolicy = policy
        self._legacy_bucket = TokenBucket(
            capacity=RATE_LIMITER_CAPACITY,
            refill_rate_seconds=float(RATE_LIMITER_REFILL_RATE_SECONDS),
        )
        self._lanes: dict[str, TokenBucket] = {
            lane: TokenBucket(capacity=capacity, refill_rate_seconds=SECONDS_PER_HOUR / per_hour)
            for lane, (capacity, per_hour) in GOVERNED_LANES.items()
        }

    @property
    def policy(self) -> TrafficPolicy:
        """Return the policy this budget is enforcing."""
        return self._policy

    def _bucket(self, lane: Lane) -> TokenBucket:
        """Return the bucket a lane spends from; legacy pools them into one."""
        if self._policy != POLICY_GOVERNED:
            return self._legacy_bucket
        return self._lanes[lane]

    def get_tokens(self) -> int:
        """Return the credits the rate-limiter sensor reports as its state."""
        return self._bucket(LANE_DIRECT).get_tokens()

    def try_consume(
        self, lane: Lane = LANE_DIRECT, cost: float = 1.0, *, scheduled: bool = False
    ) -> bool:
        """Spend ``cost`` credits in a lane; False means the send must not happen."""
        if self._policy != POLICY_GOVERNED:
            return self._legacy_bucket.try_consume(1)
        reserve = GOVERNED_POLL_RESERVE[lane] if scheduled else 0.0
        return self._lanes[lane].try_consume(cost, reserve=reserve)

    def next_eligible(
        self, lane: Lane = LANE_DIRECT, cost: float = 1.0, *, scheduled: bool = False
    ) -> float:
        """Return the seconds until this lane can pay ``cost`` credits."""
        bucket = self._bucket(lane)
        tokens = bucket.get_tokens()
        if self._policy != POLICY_GOVERNED:
            return max(0.0, (1 - tokens) * bucket.refill_rate)
        needed = cost + (GOVERNED_POLL_RESERVE[lane] if scheduled else 0.0)
        if bucket.tokens >= needed - 1e-9:
            return 0.0
        ticks = max(1, math.ceil(needed - bucket.tokens - 1e-9))
        return max(0.0, ticks * bucket.refill_rate - (bucket.now() - bucket.last_refill))

    def attributes(self) -> dict[str, Any] | None:
        """Return the per-lane rates for the sensor; legacy has no lanes."""
        if self._policy != POLICY_GOVERNED:
            return None
        now = time.time()
        attributes: dict[str, Any] = {"policy": self._policy}
        for lane, (capacity, per_hour) in GOVERNED_LANES.items():
            wait = self.next_eligible(lane)
            attributes[f"{lane}_credits"] = self._lanes[lane].get_tokens()
            attributes[f"{lane}_capacity"] = capacity
            attributes[f"{lane}_refill_per_hour"] = per_hour
            attributes[f"{lane}_next_eligible"] = iso_timestamp(now + wait) if wait else None
        return attributes

    def snapshot(self) -> dict[str, Any]:
        """Return the lane credits and the wall-clock second they were counted."""
        if self._policy != POLICY_GOVERNED:
            return {}
        lanes: dict[str, int | float] = {}
        for lane, bucket in self._lanes.items():
            bucket.get_tokens()
            lanes[lane] = (
                int(bucket.tokens) if bucket.tokens.is_integer() else round(bucket.tokens, 4)
            )
        return {
            "at": time.time(),
            "lanes": lanes,
        }

    def restore(self, stored: dict[str, Any] | None) -> None:
        """Re-apply persisted credits, refilled for the time the restart took."""
        if self._policy != POLICY_GOVERNED or not stored:
            return
        elapsed = max(0.0, time.time() - float(stored.get("at", 0.0)))
        for lane, credits in (stored.get("lanes") or {}).items():
            bucket = self._lanes.get(lane)
            if bucket is None:
                continue
            bucket.tokens = min(
                float(bucket.capacity),
                round(float(credits) + int(elapsed / bucket.refill_rate), 6),
            )
            bucket.last_refill = bucket.now()
