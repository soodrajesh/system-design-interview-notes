# Design a distributed task scheduler

**Source:** [Distributed Task Scheduler: System Design Interview](https://www.youtube.com/watch?v=zl8BPH74GY4) · TechPrep · ~21 min. Read from the transcript. (Hello Interview has a similar problem breakdown, [Job Scheduler](https://www.hellointerview.com/learn/system-design/problem-breakdowns/job-scheduler), but its body is Premium-only so it is not summarised here.) The presenter also promotes TechPrep's paid write-ups; ignore that, the design content stands on its own.

![architecture](architecture.png)

## Requirements

- **Functional:** submit one-off, delayed or recurring (cron) tasks; the system runs the payload (HTTP webhook, script, or message push) at the scheduled time; query status (pending, running, completed, failed, cancelled); cancel an upcoming task; keep execution history and logs for audit.
- **Non-functional:** **10,000+ submissions/s** and bursts of **50,000 executions/s**; 99.99% uptime for submission and routing; **no data loss** once a task is acknowledged; tasks start within **200 ms** of their time.

## Data model (polyglot persistence)

| Store | Use |
|---|---|
| **Postgres** | Source of truth: `task_definition` (payload, retry policy, cron/one-off) and `task_execution` (a state machine: pending → queued → running → success/failed, with an idempotency key and timestamps). Relies on ACID and row locks |
| **Redis** | High-speed timer buffer using **sorted sets** whose score is the epoch run time |
| **Kafka / RabbitMQ** | Durable execution queue; absorbs spikes (back-pressure) between scheduler and workers |
| **Cassandra** | Wide-column store only for execution logs; one recurring task can create millions of rows |

## API

`POST /v1/tasks` (payload, run time or cron, target) → task id · `GET /v1/tasks/{id}` · `DELETE /v1/tasks/{id}` (cancel pending) · `GET /v1/tasks/{id}/executions` (paginated history).

## Architecture

- **Submission:** client → gateway (auth, rate limit) → task management service (validates payload and cron) → Postgres with status pending. Very near-term tasks (say the next 15 minutes) can also be put straight into the Redis timer.
- **Execution:** a **relay** batch wakes every ~5 minutes, queries Postgres for tasks due in the next ~10 minutes, and stages their ids in the Redis ZSET. A fleet of lightweight **scheduler nodes** polls Redis every ~100 ms for tasks with score ≤ now and pushes them to the queue. Workers consume, execute the webhook, update Postgres, and write logs to Cassandra.
- **Noisy neighbours:** route tasks to **per-tenant queues** (hash of tenant id) and have workers round-robin, so one customer submitting 50k tasks doesn't starve others.

## Deep dives

1. **Redis sorted sets.** Internally a hash map (O(1) lookup by task id for cancel or "when does this run?") plus a **skip list** (O(log N) range by time). Polling descends the skip list's express lanes past far-future tasks and returns the sorted prefix that is due.
2. **High-precision scheduling without hammering the database.** Push-pull time partitioning: batch look-ahead from Postgres, sub-second polling in memory. Use a **Lua script** so a read-and-delete of due tasks is atomic (Redis executes it as one indivisible step on its single-threaded loop), guaranteeing each task goes to exactly one scheduler. Add optional **jitter** (e.g. 0-300 s) for non-strict tasks to spread top-of-the-hour cron spikes (thundering herd).
3. **Worker fault tolerance.** Use broker visibility timeouts and explicit acks (SQS/RabbitMQ style): a pulled message is hidden (`invisible_until`) and has a receipt handle; workers send **heartbeats** to extend the timeout on long jobs; on success they ack with the receipt handle and the message is permanently deleted; if a worker crashes the message reappears and another worker takes it.
4. **Execution guarantees.** Retries imply **at-least-once**; exactly-once over an unreliable network is impossible, so make duplicates harmless:
   - **Optimistic concurrency control:** before executing, `UPDATE ... SET status='running', version=version+1 WHERE status='pending' AND version=v`; a duplicate worker's update fails and it discards the message.
   - **Idempotency key** (task id + execution timestamp) injected into outbound webhook headers so the downstream system can ignore repeats.
5. **Scaling storage.** A single Postgres primary near 10k TPS shows latency spikes and lock contention: **shard by tenant id** (10 nodes ≈ 1k TPS each) so a tenant's data stays local, and **partition task tables by week/month** to drop or archive old partitions cheaply and keep the active index small. A single huge sorted set blocks Redis's event loop, so use **time-bucketed keys** (e.g. per minute) spread across a Redis Cluster.

## Notes

- The video is TechPrep's and is framed as interview prep; the numbers (200 ms, 50k bursts) are the stated requirements, not measurements.
- Note: a Postgres primary handles well over 10k simple writes/s on good hardware; the video's "spikes near 10k TPS" is a conservative planning figure, and sharding by tenant is mainly about lock contention, blast radius and per-tenant isolation. Similarly, a Redis sorted set with millions of members is fine (add/pop are O(log N)); the real reasons to bucket by minute are spreading load across cluster shards (one key lives on one shard) and avoiding one hot key. In a Redis Cluster a Lua script may only touch keys in the same hash slot, so keep one script's keys together (e.g. `{bucket}` hash tag).
- Note: visibility timeouts and receipt handles are SQS semantics. RabbitMQ has no visibility timeout (unacked messages are requeued when the consumer's channel closes or its ack timeout expires) and Kafka has no per-message ack (consumers commit offsets), so step 3 of the deep dives assumes an SQS-style queue or equivalent redelivery logic. (Checked: SQS default visibility timeout is 30 s and the maximum is 12 h from first receive; extending it is the "heartbeat".) RabbitMQ's consumer ack timeout defaults to 30 minutes, after which the channel is closed and the message requeued.
- The same building blocks (Postgres source of truth, queue, visibility timeout, idempotency) reappear in [20 Web crawler](../20-web-crawler/) and [19 Ticketmaster](../19-ticketmaster/).

## Today (2026)

- Durable-workflow engines (Temporal Schedules) and managed schedulers (AWS EventBridge Scheduler) are the usual build-vs-buy answer; hand-rolling this is mainly an interview exercise.
- At moderate scale, a Postgres table polled with `FOR UPDATE SKIP LOCKED` replaces the Redis timer and the queue, which removes a consistency boundary.

## Extra depth (my additions, not from the video)

**Plain words.** *Cron* = a text schedule such as `0 9 * * *` ("every day 09:00"). *Idempotent* = doing it twice has the same effect as once. *OCC* (optimistic concurrency control) = update only if nobody changed the row since you read it. *Visibility timeout* = how long a queue hides a message from other workers after one takes it.

### Sizing the numbers
| Item | Math | Result |
|---|---|---|
| Staged window in Redis | 10 min × 10k new tasks/s, worst case all due in the window = 6M ids × ~80 B (id + score + overhead) | ~0.5 GB, fits one node; bucketing is for throughput, not size |
| Top-of-hour spike | 1M tasks all set to `0 9 * * *`; at 50k executions/s | 20 s to drain, so the last task starts 20 s late, which breaks the 200 ms goal |
| With jitter | same 1M tasks spread over 0-300 s | ~3.3k/s, no breach (only for tasks that tolerate a few minutes of lateness) |
| Execution history | 50k/s burst for 60 s × ~500 B | 1.5 GB per burst minute, so history needs Cassandra-style append storage |

### API example
```
POST /v1/tasks  {"tenant":"t_9","cron":"0 9 * * 1-5","timezone":"Europe/Berlin",
                 "target":{"type":"webhook","url":"https://x.example/hook"},
                 "retry":{"max_attempts":5,"backoff":"exponential"},"jitter_s":0}
-> 201 {"task_id":"tk_123","next_run_at":"2026-12-21T08:00:00Z"}
```
Store `next_run_at` in UTC and the timezone name separately; compute the following run after each execution, otherwise daylight-saving changes break "9am local".

### Worked timeline for one task due at 09:00:00.000
1. 08:52: the relay (running every ~5 min, looking 10 min ahead) finds it and does `ZADD due:0900 <epoch> tk_123`. The two windows overlap, so a late relay run misses nothing; `ZADD` of an existing member is harmless.
2. 09:00:00.0-.1: a scheduler node polls (every 100 ms), the Lua script pops tk_123 and a row `queued` is recorded.
3. ~09:00:00.15: published to the tenant queue; a worker takes it, OCC update `pending -> running`, calls the webhook with `Idempotency-Key: tk_123:2026-12-21T09:00`.
4. Worker acks, marks `success`, appends the log. Total is inside 200 ms only if the queue is not backed up; the budget is mostly the poll interval (avg 50 ms) plus the queue hop.

### Failure modes
| What breaks | Effect | Mitigation |
|---|---|---|
| Redis loses its data | staged tasks vanish | Redis is only a cache of the next 10 min; the relay re-stages from Postgres on restart (run it immediately, not on its 5-min tick) |
| Scheduler pops a task then crashes before enqueue | task lost | pop and enqueue are two steps: move to a `processing` zset with a lease instead of deleting, and re-queue expired leases |
| Relay stops | nothing new staged, tasks late | alert on "oldest due task not yet staged"; overlap gives ~one missed cycle of slack |
| Clock skew between scheduler nodes | tasks fire early/late | compare against Redis `TIME`, not the node clock |
| Webhook endpoint is slow or dead | workers pile up | per-call timeout, per-host concurrency cap, backoff, then dead-letter |
| Cancel arrives after staging | cancelled task still runs | worker re-reads status in the OCC update (`WHERE status='pending'`); cancel sets `cancelled` |
| One recurring task misses runs (outage) | catch-up storm | per-task policy: skip missed runs, run once, or run all |
| Poison task crashes workers repeatedly | retry loop | max attempts, then dead-letter queue and alert |

### What is expected at each level
- **Mid:** DB table plus a poller, retries, status API.
- **Senior:** look-ahead plus in-memory timer, queue, at-least-once with idempotency, per-tenant fairness, sizing.
- **Staff+:** exactly-once honesty, missed-run policies, DST and time-zone rules, build-vs-buy (Temporal, EventBridge Scheduler), failure drills for the timer tier.
