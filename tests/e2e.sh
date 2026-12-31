#!/usr/bin/env bash
# End-to-end test: real Docker, real Fluent Bit, real watcher, the messy demo app.
#   ./tests/e2e.sh        (needs Docker with the compose plugin; uses ports 127.0.0.1:24224)
set -euo pipefail
cd "$(dirname "$0")/.."

export DOWN_WINDOW_SECONDS=8 FLUSH_GRACE_SECONDS=2
FAILS=0
ok()   { printf '  \033[32mok\033[0m   %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$1"; FAILS=$((FAILS+1)); }
check() { if eval "$2"; then ok "$1"; else bad "$1"; fi; }
wait_for() {  # <description> <condition> <seconds>
  local i; for ((i = 0; i < $3; i++)); do eval "$2" && return 0; sleep 1; done
  bad "$1 (timed out after $3 s)"; return 1
}
# stdout and stderr reach Fluent Bit independently, in no guaranteed order:
# a run is complete only when the last line of each stream is in the file
complete() { [ -e "$1" ] && grep -q '| ready$' "$1" && grep -q '| something odd happened$' "$1"; }
dump() {
  echo "----- compose logs"; docker compose logs --no-color --tail 50 || true
  echo "----- files"; find logs -type f -exec sh -c 'echo "== $1"; cat "$1"' _ {} \; || true
}
trap 'rc=$?; [ $rc -ne 0 ] && dump; docker compose down -v --remove-orphans >/dev/null 2>&1; exit $rc' EXIT

rm -rf logs && mkdir logs
docker compose up -d fluent-bit watcher
sleep 5
docker compose up -d demo
NAME=$(docker compose ps -a --format '{{.Name}}' demo)
F="logs/$NAME.log"
echo "== container $NAME -> $F"
wait_for "demo output reached the file" "complete '$F'" 30

echo "== formatting and masking"
check "no raw secret survives" \
  "! grep -E 'hunter2-secret|SECRET123TOKEN|AKIAIOSFODNN7EXAMPLE|dozjgNry|abc\.DEF-ghi' '$F'"
check "secrets are marked as masked (>= 5)" "[ \"\$(grep -o '<masked>' '$F' | wc -l)\" -ge 5 ]"
check "every first line has LEVEL, UTC timestamp, container" \
  "! grep -vE '^ ' '$F' | grep -vqE '^(TRACE|DEBUG|INFO|WARN|ERROR|FATAL) +[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} [^ ]+ \| '"
check "leading level word is not duplicated" "grep -qE '^INFO .*\| starting app version 1\.2\.3\$' '$F'"
check "first level word wins (\"without error\" stays INFO)" "grep -qE '^INFO .*\| request finished without error\$' '$F'"
check "JSON line: level and msg taken from the JSON" "grep -qE '^DEBUG .*\| db connect  \{' '$F'"
check "embedded access-log timestamp removed" "grep -q '\"GET /health HTTP/1.1\" 200' '$F' && ! grep -q '03/Mar/2026' '$F'"
check "traceback joined into one entry" "grep -A1 '| Traceback (most recent call last):' '$F' | grep -qE '^ +\| +File \"app.py\"'"
check "indented SQL joined into one entry" "grep -A1 '| executing query' '$F' | grep -qE '^ +\| +INSERT INTO records'"
check "stderr with a level keeps it" "grep -qE '^WARN .*\| disk almost full\$' '$F'"
check "stderr without a level becomes ERROR" "grep -qE '^ERROR .*\| something odd happened\$' '$F'"
check "each traceback appears once" "[ \"\$(grep -c '| Traceback' '$F')\" -eq \"\$(grep -c '| ready\$' '$F')\" ]"
check "final exception line stays inside the traceback" "! grep -qE '^[A-Z]+ .*\| ValueError: boom\$' '$F'"
check "timestamps carry milliseconds" "grep -vE '^ ' '$F' | grep -qvE ' [0-9:]{8}\.000 '"
echo "----- sample of $F"; cat "$F"; echo "-----"

echo "== lifecycle"
docker compose stop -t 1 demo
wait_for "stopped container finalized after the down window" \
  "[ ! -e '$F' ] && ls logs/archive/${NAME}_*.log >/dev/null 2>&1" 20 && ok "stopped container finalized after the down window"
ARCH=$(ls logs/archive | wc -l)

docker compose start demo
wait_for "new output after finalization goes to a fresh file" "complete '$F'" 30 \
  && ok "new output after finalization goes to a fresh file"
docker compose restart -t 1 demo
sleep $((DOWN_WINDOW_SECONDS + FLUSH_GRACE_SECONDS + 4))
check "quick restart keeps writing to the same file" "[ -e '$F' ] && [ \"\$(ls logs/archive | wc -l)\" -eq $ARCH ]"

ARCH=$(ls logs/archive | wc -l)
docker compose up -d --force-recreate -t 1 demo
wait_for "recreated container starts a new file" \
  "[ \"\$(ls logs/archive | wc -l)\" -eq $((ARCH + 1)) ] && complete '$F'" 30 \
  && ok "recreated container starts a new file"
check "the new file holds only the new run" "[ \"\$(grep -c '| ready\$' '$F')\" -eq 1 ]"

# stop first (die starts the 8 s window), then remove: destroy must cut the wait to the flush grace
docker compose stop -t 1 demo >/dev/null 2>&1
START=$(date +%s)
docker compose rm -f demo >/dev/null 2>&1
wait_for "removed container finalized" "[ ! -e '$F' ]" 20 && {
  ELAPSED=$(( $(date +%s) - START ))
  check "removal finalizes without waiting for the down window (${ELAPSED}s)" "[ $ELAPSED -lt $((DOWN_WINDOW_SECONDS - 1)) ]"
}

echo "== replicas sharing one file (label logtidy.file=workers)"
docker compose up -d workers
G=logs/workers.log
read -r W1 W2 <<<"$(docker compose ps -a --format '{{.Name}}' workers | sort | tr '\n' ' ')"
echo "== replicas $W1 $W2 -> $G"
wait_for "both replicas reached the shared file" "[ -e '$G' ] && [ \"\$(grep -c '| ready\$' '$G')\" -ge 2 ]" 30
check "both replicas write to one file" "grep -q ' $W1 | ' '$G' && grep -q ' $W2 | ' '$G'"
check "no per-replica files" "[ ! -e 'logs/$W1.log' ] && [ ! -e 'logs/$W2.log' ]"
check "tracebacks of replicas are not mixed up" "[ \"\$(grep -c '| Traceback' '$G')\" -eq \"\$(grep -c '| ready\$' '$G')\" ]"

docker stop -t 1 "$W1" >/dev/null
sleep $((DOWN_WINDOW_SECONDS + FLUSH_GRACE_SECONDS + 3))
check "one replica stopped: the shared file stays open" "[ -e '$G' ] && ! ls logs/archive/workers_*.log >/dev/null 2>&1"
docker start "$W1" >/dev/null
wait_for "restarted replica writes to the same file" "[ -e '$G' ] && [ \"\$(grep -c '| ready\$' '$G')\" -ge 3 ]" 30 \
  && ok "restarted replica writes to the same file"

docker compose stop -t 1 workers >/dev/null 2>&1
wait_for "all replicas stopped: the shared file is finalized" \
  "[ ! -e '$G' ] && ls logs/archive/workers_*.log >/dev/null 2>&1" 25 \
  && ok "all replicas stopped: the shared file is finalized"
check "finalized exactly once" "[ \"\$(ls logs/archive/workers_*.log 2>/dev/null | wc -l)\" -eq 1 ]"

echo
if [ "$FAILS" -eq 0 ]; then printf '\033[32mall checks passed\033[0m\n'; else printf '\033[31m%s check(s) failed\033[0m\n' "$FAILS"; exit 1; fi
