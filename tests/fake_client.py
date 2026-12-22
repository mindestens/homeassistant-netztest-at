"""Stand-in for rmbt-client in the tests: no network, only the output the integration reads.

Usage: fake_client.py <server name> <server host> <seconds before measuring>
Like the real client with -v --debug: control-server answers on stderr, then JSON progress on stdout.
"""

import json
import sys
import time

name, host, delay = sys.argv[1], sys.argv[2], float(sys.argv[3])

sys.stderr.write("[debug] POST https://c01.netztest.at/RMBTControlServer/testRequest\n[debug] request body:\n")
sys.stderr.write('{"uuid":"client-uuid","prefer_server":"server-uuid"}\n')
sys.stderr.write("[debug] response body:\n")
sys.stderr.write(json.dumps({"test_token": "secret-token", "test_server_name": name, "test_server_address": host,
                             "test_server_type": "RMBThttp", "test_wait": 0, "error": []}) + "\n")
sys.stderr.flush()

# The real client connects to the measurement server here; the integration must have stopped it by now.
time.sleep(delay)

print("Server:   %s:443 (TLS)" % host)
for ping in (10.0, 12.0, 11.0):
    print(json.dumps({"type": "PING_RESULT", "pingServer": ping}))
print(json.dumps({"type": "FINAL_RESULT", "down": 245.123, "up": 48.5, "pingMedian": 11.0, "pingCount": 3,
                  "downThreads": 4, "upThreads": 4, "testUuid": "t-uuid", "openTestUuid": "Ot-uuid"}))
print(json.dumps({"type": "SUBMIT_RESULT", "success": True}))
sys.stderr.write("plain warning from the client\n")
