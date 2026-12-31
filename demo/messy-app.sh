#!/bin/sh
# A deliberately messy app: secrets, JSON, access logs, tracebacks, multi-line SQL, stderr.
# Used by the demo and by the end-to-end test.
emit() {
echo 'INFO starting app version 1.2.3'
echo 'INFO request finished without error'
echo '{"level":"debug","msg":"db connect","host":"db","password":"hunter2-secret"}'
echo 'GET /api/me Authorization: Bearer abc.DEF-ghi_jkl~123'
echo 'token issued: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U'
echo 'callback https://example.com/cb?code=abc&access_token=SECRET123TOKEN&state=x'
echo 'using AKIAIOSFODNN7EXAMPLE for uploads'
echo '127.0.0.1 [03/Mar/2026:00:32:00 +0000] "GET /health HTTP/1.1" 200'
echo 'Traceback (most recent call last):'
echo '  File "app.py", line 10, in <module>'
echo '    main()'
echo 'ValueError: boom'
echo 'DEBUG executing query'
echo '    INSERT INTO records (id, name)'
echo "    VALUES (1, 'x')"
echo 'WARN disk almost full' >&2
echo 'something odd happened' >&2
echo 'INFO ready'
}
emit
# stay up, so start/stop/remove can be tested
exec sleep 3600
