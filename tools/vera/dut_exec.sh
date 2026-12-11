#!/bin/bash
# Execute a shell command on the Vera DUT via the avms MCP endpoint.
# The token is read from the Qoder MCP config (never stored here).
# usage: dut_exec.sh "shell command" [timeout_seconds]
set -euo pipefail

CMD=${1:?usage: dut_exec.sh "shell command" [timeout_seconds]}
TIMEOUT=${2:-60}
MID=1bfc38f9-eb09-4852-ab9a-a9a7a309fe52
TOKEN=$(python3 -c "import json;print(json.load(open('/home/fengjiangtian.fjt/.qoder/mcp.json'))['mcpServers']['avms-server']['headers']['Authorization'].split()[1])")

RESP=$(curl -sS -m "$((TIMEOUT + 20))" -X POST \
  "https://kk.alibaba-inc.com/api/capability/mcp/avms-server/mcp" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d "$(python3 -c 'import json,sys
print(json.dumps({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
  "name":"machine_exec","arguments":{"testMachineId":sys.argv[1],
  "command":sys.argv[2],"timeoutSeconds":int(sys.argv[3])}}}))' \
  "$MID" "$CMD" "$TIMEOUT")")

python3 -c 'import json, sys
raw = sys.stdin.read()
lines = [l for l in raw.splitlines() if l.startswith("data:")]
if not lines:
    print(raw[:2000], file=sys.stderr)
    sys.exit(1)
obj = json.loads(lines[-1][len("data:"):])
result = obj.get("result") or {}
data = (result.get("structuredContent") or {}).get("data") or {}
if not data:
    print(json.dumps(obj, ensure_ascii=False)[:2000], file=sys.stderr)
    sys.exit(1)
sys.stdout.write(data.get("stdout", ""))
sys.stderr.write(data.get("stderr", ""))
print("[exit=%s timedOut=%s durationMs=%s]" % (
    data.get("exitCode"), data.get("timedOut"), data.get("durationMs")),
    file=sys.stderr)
sys.exit(data.get("exitCode") if isinstance(data.get("exitCode"), int) else 1)' \
  <<< "$RESP"
