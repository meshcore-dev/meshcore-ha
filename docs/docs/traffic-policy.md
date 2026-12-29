---
sidebar_position: 5
---

# Mesh Traffic Policy

The traffic policy limits the requests that the integration sends over the mesh: polls, logins, neighbor pages, path discoveries and messages. New entries use the **Governed** policy. For the terms on this page, see [Concepts](concepts.md).

## Why the integration limits mesh traffic

The mesh is shared. All nodes in range use one radio channel, and every repeater in range retransmits each flood request. Uncontrolled polls and retry loops from one installation can congest a busy mesh. Then the messages of other users do not get through.

Governed protects the mesh:

- It sets a fixed limit on the flood traffic of each companion.
- It gives routed requests a larger budget, because only the repeaters on the route retransmit them.
- It repairs a broken route immediately, in place of repeated floods.
- It backs off from nodes that do not answer.

On a busy mesh in September 2026, one installation at the full flood budget added approximately 2% to a channel load of 22%.

## Policy setting {#choosing-a-policy}

The setting is **Global Settings > Mesh Traffic Policy**. For installs from 2.x that still use the deprecated Legacy policy, see [Legacy traffic policy](legacy-traffic-policy.md).

## Routed and flood requests

A **routed** request uses a known route. The companion and each repeater on that route transmit it one time. A **flood** request has no route, so each repeater that receives it transmits it again. On a mesh with 50 repeaters in range, one flood request can cause 50 transmissions.

```mermaid
flowchart LR
    subgraph routed["Routed: one send per hop"]
        direction LR
        A1[HA companion] --> B1[Repeater A] --> C1[Target]
    end
    subgraph flood["Flood: all repeaters retransmit"]
        direction LR
        A2[HA companion] --> B2[Repeater A]
        A2 --> D2[Repeater B]
        B2 --> C2[Target]
        B2 --> E2[Repeater C]
        D2 --> E2
        D2 --> F2[Repeater D]
        E2 --> C2
        F2 --> G2[Repeater E]
    end
```

A contact has a known route when its `out_path_len` is 0 or more. The value 0 means that the companion hears the contact directly. The value `-1` means no route, so the request floods.

## The three lanes

All tracked nodes share one budget. If a lane is empty, the integration defers the poll.

| Lane | Burst capacity | Refill | One credit every | Poll reserve | Carries |
|---|---|---|---|---|---|
| Flood | 10 | 30 / hour | 2 minutes | 2 | Requests to a node with no known route, the first poll after a route reset, route healing, `send_channel_message`, `send_message` with no known route or its flood fallback attempt, `send_path_discovery`, adverts |
| Direct | 30 | 180 / hour | 20 seconds | 5 | Status, telemetry, login, neighbor pages and firmware queries over a known route |
| Messages | 30 | 90 / hour | 40 seconds | 0 | `send_message` and its routed retries, `trace` and the message/CLI commands of `execute_command` over a known route |

```mermaid
flowchart TB
    subgraph F["Flood lane"]
        direction TB
        F1["capacity 10 (2 reserved)"]
        F2["+1 credit / 2 min"]
    end
    subgraph D["Direct lane"]
        direction TB
        D1["capacity 30 (5 reserved)"]
        D2["+1 credit / 20 s"]
    end
    subgraph M["Messages lane"]
        direction TB
        M1["capacity 30"]
        M2["+1 credit / 40 s"]
    end
    P["Automatic polls"] --> F
    P --> D
    U["Routed messages, CLI commands and traces"] --> M
    B["Channel and unrouted messages"] --> F
```

A lane never uses credit from a different lane. Automatic polls also leave the **poll reserve** untouched (2 credits in Flood, 5 in Direct), so manual logins, status queries and channel messages still work when scheduled polling is busy.

### Zero-hop discount and poll floor

- **Zero-hop contacts (`out_path_len == 0`):** On the Direct and Messages lanes, a contact that the companion hears directly causes zero repeater retransmissions and costs **0.25 credits** instead of 1 credit. Flood operations always cost 1 credit.
- **Dynamic minimum poll interval:** Under Governed, the minimum update interval scales with active tracked poll load (`max(300, poll_units * 30)` seconds, where status = 1 unit, telemetry = 1 unit, neighbors = 2 units) so large repeater lists automatically space out background polling.

### Metered requests

Each request in this table uses one credit (or 0.25 credits on Direct/Messages when `out_path_len == 0`):

| Request | Lane |
|---|---|
| Automatic status, telemetry and login of a tracked node | Flood or direct, from the route |
| Each neighbor page of a repeater | Flood or direct, from the route |
| Route healing (up to 3 path discoveries) | Flood, one credit for the full burst |
| `send_channel_message` | Flood |
| `send_message`, `trace` | Messages if the contact has a known route, else Flood. With `send_message` retries, each retry uses the lane of its attempt: Messages over the route, Flood for the flood fallback. |
| **Add Repeater Station**: the login, then the firmware query | Flood or direct, from the route |
| **Edit Repeater** save and the **Refresh firmware version** button: the login and the firmware query together | Flood or direct, from the route |
| `execute_command`: mesh commands, for example `send_advert`, `send_msg` and `req_status` | Flood, messages, or from the route. See [CLI Command Reference: Traffic policy](cli-commands.md#traffic-policy). |

Other `execute_command` commands do not use credit.

### When a lane is empty {#when-a-lane-runs-dry}

The integration never sends an automatic poll without credit. It **defers** the poll to the time of the next credit of the lane, and records no failure. It logs this at INFO, one time per node per lane every 10 minutes:

```
Deferring status for myrepeater (flood lane empty, next at 2026-09-26T01:45:00+00:00)
```

Example: ten polls must flood in the first minute, for example after you add ten nodes with no route. Eight use the flood burst down to the 2-credit poll reserve, and the flood lane gets new credits at minute 2 and 4.

| Minute | What occurs | Flood credits after |
|---|---|---|
| 0 | Polls 1 to 8 spend down to the 2-credit reserve | 2 |
| 0.5 | Polls 9 and 10 see only the reserve. The integration defers both to minute 2. | 2 |
| 2 | One credit arrives (total 3). Poll 9 uses it; Poll 10 defers to minute 4. | 2 |
| 4 | One credit arrives (total 3). Poll 10 uses it. | 2 |

The integration cannot defer a **service call**. Service calls can use the reserve; if the lane is at 0, the call fails. The error gives the time to the next credit: a maximum of 120 seconds (flood), 20 seconds (direct) or 40 seconds (messages).

```
Mesh traffic messages lane is empty; try again in 40 seconds
```

For `send_message` with `max_attempts` above 1, each retry is checked before it is sent. If its lane is empty, the retries stop and the message ends as not acknowledged; the call does not raise. Only the first send fails with an error when its lane is empty. See [Send Message: Retries and flood fallback](services.md#retries-and-flood-fallback).

## When a node does not answer {#when-a-node-stops-answering}

A poll fails when the node does not answer, or when it sends a status with an uptime of 0. Status polls and telemetry polls have separate failure counts.

| Condition | Action |
|---|---|
| 1 or more consecutive failures | Retry. See [Retry spacing](#retry-spacing). |
| 3 or more failures with no answer, and a known route | Reset the route. Then start [route healing](#route-healing-governed). |
| 5 or more status failures of a repeater since its last answer or login. An advert or a new route does not reset this count. | Send a new login before the next status poll, a maximum of one time each hour. The login uses the lane of that poll. |
| No successful request for 120 hours | [Auto-disable](#auto-disable) the node |

### Retry spacing

| Next attempt | Wait |
|---|---|
| Over a known route | `interval / 62 x 2^failures`, never more than the poll interval |
| Must flood (no route, or route healing found no route) | `interval x 2^failures`, +/-10% jitter, a maximum of 24 h |

Example: for a 30-minute poll interval, the routed retries come 58 s, 116 s and 232 s after the first three failures. Thus the integration resets a bad route in a few minutes.

### Route healing {#route-healing-governed}

After a route reset, the integration immediately sends up to three **path discoveries**. A path discovery asks the mesh for a new route. The full burst costs one flood credit.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant C as Companion
    participant R as Repeater
    Note over HA: poll interval 30 min
    HA->>C: status request (known route)
    C--xR: no answer (failure 1, retry in ~1 min)
    HA->>C: status request
    C--xR: no answer (failure 2, retry in ~2 min)
    HA->>C: status request
    C--xR: no answer (failure 3)
    HA->>C: reset route
    HA->>C: path discovery 1 of 3 (1 flood credit for the burst)
    C--xR: no answer
    HA->>C: path discovery 2 of 3
    R-->>C: path response (2 hops)
    Note over HA: failures = 0, route updated
    HA->>C: status request over the new route
    R-->>C: status
```

- If a discovery finds a route, the failure count goes to 0, except the count that leads to a new login. The next poll uses the new route.
- If no discovery finds a route, or the flood lane is empty, the next poll floods with the long backoff.
- Each discovery waits 15 to 30 s for an answer. Other requests wait during the burst, because the companion has one slot for a pending mesh request.
- The integration keeps the first route that answers. This can be the same weak route again. If healing finds the same weak route two or more times, [pin a better route](#pinning-a-route-and-turning-off-route-resets).

In a 4.7-hour test on a weak repeater, the longest gap between successful polls was 25 minutes, against up to 46 minutes without route healing.

### Pin a route {#pinning-a-route-and-turning-off-route-resets}

When **Disable Path Reset** is on for a tracked node, the integration never resets its route. Polls flood only when the companion has no route to the node.

To send requests through a specific repeater:

1. Set the route with the `change_contact_path` command of `meshcore.execute_command`. See [CLI Command Reference](cli-commands.md).
2. Enable **Disable Path Reset** for the node.

If you do not do step 2, three failures in a row will reset the route that you set.

### Auto-disable

When a repeater or a client has no successful request for **120 hours**, the integration disables its status and telemetry polls. The count starts when the entry starts, or when you add or edit the node. The log shows a warning:

```
Repeater myrepeater has had no successful requests in 120.0 hours. Automatically disabling to reduce network traffic. Edit the node or wait for its next advert to resume.
```

The node stays disabled after a restart. It resumes when one of these occurs:

- You edit the node in **Manage Monitored Devices** and select **Submit**, also with no change.
- The companion hears the node again: an advert, or a contact update from the node.
- The node answers a `req_status_sync` command.

## State across restarts

Approximately 30 seconds after a change, the integration saves the node schedules, the failure counts, the auto-disabled nodes and the lane credits. At startup, it restores them and refills each lane for the downtime. Thus a restart does not give a new burst or reset a backoff.

## Monitor the budget {#watching-the-budget}

The **Request Rate Limiter** sensor, for example `sensor.meshcore_abc123_rate_limiter_tokens_mynode`, shows the credits of the direct lane. Its attributes:

| Attribute | Meaning |
|---|---|
| `policy` | `governed` |
| `flood_credits`, `direct_credits`, `messages_credits` | Credits that remain in each lane |
| `flood_capacity`, `direct_capacity`, `messages_capacity` | Burst size of each lane |
| `flood_refill_per_hour`, `direct_refill_per_hour`, `messages_refill_per_hour` | Refill rate of each lane |
| `flood_next_eligible`, `direct_next_eligible`, `messages_next_eligible` | Estimated ISO time (UTC) of the next credit, or `null` when the lane has a credit now |
| `deferred_nodes` | Each node that waits now, as `{name, lane, until}` |

The recorder does not save the credit, next-eligible or `deferred_nodes` attributes.

To share the budget and the schedule of each node, download the diagnostics. See [Download diagnostics](troubleshooting.md#download-diagnostics).

At the `info` log level, the integration also logs `Successfully reset path for <name>`, `Rediscovered path to <name> on attempt <n>: <hops> hops` and `No route to <name> after 3 path discoveries`.
