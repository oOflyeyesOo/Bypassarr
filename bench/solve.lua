-- Usage: wrk -t4 -c16 -d60s -s bench/solve.lua http://localhost:8191/v1
-- The target URL comes from the wrk command line; edit the JSON for your challenge URL.
wrk.method = "POST"
wrk.headers["Content-Type"] = "application/json"
wrk.body = '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
