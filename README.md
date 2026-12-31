# logtidy

**Readable, secret-free Docker logs, finalized correctly when containers stop.**

A small pipeline around Fluent Bit. It turns raw container output into one clean line per event, masks tokens and passwords before anything reaches the disk, and closes each container's log file properly when the container stops or is removed.

```
before (docker logs):
{"level":"debug","msg":"db connect","host":"db","password":"hunter2-secret"}
GET /api/me Authorization: Bearer abc.DEF-ghi_jkl~123
127.0.0.1 [03/Mar/2026:00:32:00 +0000] "GET /health HTTP/1.1" 200
Traceback (most recent call last):
  File "app.py", line 10, in <module>
    main()
ValueError: boom
something odd happened                      (stderr)

after (logs/logtidy-demo-1.log, from a CI run):
DEBUG 2026-12-31 06:01:25.021 logtidy-demo-1 | db connect  {"level":"debug","msg":"db connect","host":"db","password":"<masked>"}
INFO  2026-12-31 06:01:25.021 logtidy-demo-1 | GET /api/me Authorization: <masked>
INFO  2026-12-31 06:01:25.021 logtidy-demo-1 | 127.0.0.1 "GET /health HTTP/1.1" 200
INFO  2026-12-31 06:01:25.021 logtidy-demo-1 | Traceback (most recent call last):
          |   File "app.py", line 10, in <module>
          |     main()
          | ValueError: boom
ERROR 2026-12-31 06:01:25.021 logtidy-demo-1 | something odd happened
```

## Why

Container logs are written for machines, and they fight you during an incident:

- **Secrets leak.** Tokens, `Authorization` headers and passwords end up in log files, and from there in tickets, chats and backups.
- **One event becomes many.** Stack traces and multi-line SQL arrive line by line, interleaved with everything else.
- **Every app formats differently.** JSON here, an access log with its own timestamp there, no level at all on stderr.
- **Files are not finalized.** When a container stops, nothing marks its log as complete. When it is recreated, old and new runs mix in one file.

## How it works

```mermaid
flowchart LR
    C[containers<br/>fluentd log driver] -->|forward :24224| FB
    subgraph FB[Fluent Bit]
        direction TB
        P[reassemble lines<br/>Docker split at 16 KB] --> M[join tracebacks and<br/>indented blocks] --> L["logtidy.lua<br/>mask · level · UTC time · format"]
    end
    FB --> F["logs/&lt;container&gt;.log<br/>or logs/&lt;group&gt;.log"]
    D[(Docker events)] --> W[watcher]
    W -->|"stopped and not back within<br/>DOWN_WINDOW, or removed"| A["logs/archive/&lt;container&gt;_&lt;time&gt;.log"]
    F -.-> A
```

**Fluent Bit** receives logs from Docker's `fluentd` logging driver and runs them through three filters:

1. puts back together lines that Docker split into 16 KB "partial" messages;
2. joins indented continuation lines into one event: Python tracebacks (including the final `…Error:` line), Java stack traces with `Caused by:`, multi-line SQL, pretty-printed JSON;
3. [`logtidy.lua`](fluent-bit/logtidy.lua) masks secrets, picks the level, stamps UTC time with milliseconds, formats the line and decides which file it goes to.

**The watcher** ([`watcher.py`](watcher/watcher.py), Python standard library only) follows Docker container events and moves a file to `logs/archive/` once **every** container writing to it is gone:

| What happened | When the file is finalized |
|---|---|
| the last container of the file was removed (`docker compose down`, `docker rm`) | right away, after a short flush grace |
| the last running container stopped and none started again | after `DOWN_WINDOW_SECONDS` (default 10) |
| a quick restart within the window | not at all: the same file continues |
| the container was recreated (`up --force-recreate`, a new image) | right away: the new container gets a new file |
| some replicas of a group stopped, at least one still runs | not at all: the file stays open, and restarted replicas keep writing to it |

The window is what makes restarts safe. Without it, every restart would chop the log into pieces, or a fast stop/start would race with the rename.

Two safety rules keep it from closing a file too early or never:

- Right before finalizing, the watcher asks Docker again whether any container of that file is running. If Docker can't be reached, the file is **not** finalized and the check is retried: an API error never counts as "stopped".
- Restart and recreate are told apart by container ID, not by name: Compose renames a container before removing it, and a new container with the old name is a new run.
- After (re)connecting to the event stream, it rebuilds its state from the container list, so events missed during a disconnect can't leave a file open forever.

Renaming is safe at any moment, because Fluent Bit's file output opens and closes the file on every flush: the next write simply creates a new file.

## What gets masked

| Pattern | Example → result |
|---|---|
| JWTs, anywhere | `eyJhbGciOiJIUzI1NiJ9.eyJz…` → `eyJhbGciOi...<masked>` |
| Bearer / Basic credentials | `Authorization: Bearer abc…` → `Authorization: <masked>` |
| AWS access key IDs | `AKIAIOSFODNN7EXAMPLE` → `AKIA<masked>` |
| Secret keys in JSON | `"password": "hunter2"` → `"password": "<masked>"` |
| …in key=value and query strings | `access_token=SECRET&state=x` → `access_token=<masked>&state=x` |
| …in header style | `X-Api-Key: 12345` → `X-Api-Key: <masked>` |

The key list (`password`, `secret`, `token`, `api_key`, `authorization`, `cookie`, …) is at the top of `logtidy.lua`, case-insensitive, easy to extend. JWTs keep their first 10 characters, so two different tokens can still be told apart while debugging.

Masking by pattern catches what it knows about, so treat it as a strong safety net, not a guarantee. Add your own formats to `SECRET_KEYS` and cover them in `tests/test_lua.lua`.

## Try it

```bash
git clone https://github.com/layer9ops/logtidy.git && cd logtidy
docker compose up -d
sleep 5 && cat logs/*.log          # the demo app's messy output, tidied
docker compose stop demo           # ~10 s later the file moves to logs/archive/
docker compose down
```

## Use it with your containers

Run `fluent-bit` and `watcher` from [`docker-compose.yml`](docker-compose.yml), then give each container this logging block (the compose file defines it once as `x-logtidy`):

```yaml
    logging:
      driver: fluentd
      options:
        fluentd-address: "127.0.0.1:24224"
        fluentd-async: "true"
        fluentd-sub-second-precision: "true"
        tag: "ctr.{{.Name}}"
        labels: "logtidy.file"
```

Logging options only apply to new containers: after changing them, recreate the containers (`docker compose up -d --force-recreate`); `restart` keeps the old settings.

### Several containers, one file

By default every container gets its own `logs/<container name>.log`. To make replicas of one service share a file, label them:

```yaml
  worker:
    scale: 4
    labels:
      logtidy.file: worker        # -> logs/worker.log
    logging: *logtidy
```

Each line still names the container it came from, and multi-line events are joined per container before they reach the shared file, so a traceback from one replica never swallows lines from another. The file is finalized only when all four have stopped.

`fluentd-async` lets containers start even if Fluent Bit is not up yet; `fluentd-sub-second-precision` keeps milliseconds (Docker sends whole seconds by default). Since Docker 20.10, `docker logs` keeps working with the fluentd driver thanks to dual logging.

| Setting | Where | Default |
|---|---|---|
| `DOWN_WINDOW_SECONDS` | watcher env | `10` |
| `FLUSH_GRACE_SECONDS` | watcher env | `2` |
| `LOGTIDY_STDOUT_LEVEL` / `LOGTIDY_STDERR_LEVEL` | Fluent Bit env | `INFO` / `ERROR` |
| `LOGTIDY_MAX_EVENT_BYTES` (longer events are cut before masking; 0 = off) | Fluent Bit env | `65536` |
| secret keys, timestamp stripping | top of `logtidy.lua` | see file |

### Size-based rotation

Lifecycle finalization doesn't limit the size of a file whose containers run for weeks. For that, [`examples/`](examples) has a logrotate config and a systemd timer that runs it every 5 minutes:

- `logs/*.log` only ever matches active files, because finished ones are in `archive/`;
- a plain rename instead of `copytruncate`, which loses whatever is written between the copy and the truncate;
- its own config and state file, outside `/etc/logrotate.d/`, so the system's daily run doesn't process the same files;
- a wall-clock timer (`OnCalendar=*:0/5`) rather than `OnBootSec` + `OnUnitActiveSec`, which can end up with no next run after a reboot.

## Tests

```bash
lua5.1 tests/test_lua.lua                    # masking and formatting, no Fluent Bit needed
python3 -m unittest discover -s tests        # watcher decisions with a fake clock
./tests/e2e.sh                               # the whole thing in Docker, ~2 minutes
```

The end-to-end test starts real Fluent Bit, the watcher and the messy demo app. It checks that no secret survives, the format of every line, joined tracebacks and SQL, and the lifecycle: stop → finalized after the window, quick restart → same file, removal → finalized without waiting. Two replicas then share one file: stopping one leaves it open, a restarted replica keeps writing to it, stopping both finalizes it exactly once. CI runs all three on every push.

## Limitations

- Container names (or `logtidy.file` labels) are the file names, so give long-lived services stable names (Compose does).
- Level detection is heuristic: the first level word in the first 64 characters, or the JSON `level` field.
- Masking is pattern-based (see above).

## License

MIT
