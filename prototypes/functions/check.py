#!/usr/bin/env python3
"""Checks the isolation, the limits and the network of the prototype against functions.md.

    docker compose up --build --detach --wait-timeout 60 && python3 check.py

It prints one line per check and stops with 1 if one fails. The times it prints are only
information: the machines of GitHub Actions are shared.
"""
import concurrent.futures
import hashlib
import json
import http.client
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
failures = []


def check(name, passed, detail=""):
    print(f"{'ok  ' if passed else 'FAIL'} {name}" + (f": {detail}" if detail != "" and not passed else ""), flush=True)
    if not passed:
        failures.append(name)


def call(path, body=None, headers=None, method=None, timeout=60):
    connection = http.client.HTTPConnection("127.0.0.1", 8006, timeout=timeout)
    begin = time.perf_counter()
    try:
        connection.request(method or ("POST" if body is not None else "GET"), path, body, headers or {})
        response = connection.getresponse()
        content = response.read()
        return response.status, dict((k.lower(), v) for k, v in response.getheaders()), content, (time.perf_counter() - begin) * 1000
    finally:
        connection.close()


def function(name, body=None, **options):
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
    status, headers, content, ms = call(f"/functions/v1/{name}", body, **options)
    try:
        content = json.loads(content)
    except ValueError:
        pass
    return status, headers, content, ms


def docker(*arguments):
    return subprocess.run(["docker", "compose", *arguments], cwd=HERE, capture_output=True, text=True)


def inside(command):
    return docker("exec", "-T", "functions", "sh", "-c", command).stdout.strip()


def stats():
    return json.loads(call("/stats")[2])


def percentiles(values):
    values = sorted(values)
    at = lambda share: values[min(len(values) - 1, int(len(values) * share))]
    return f"p50 {at(.5):.1f} ms, p95 {at(.95):.1f} ms, p99 {at(.99):.1f} ms ({len(values)} samples)"


def ready():
    for _ in range(300):
        try:
            if call("/stats", timeout=2)[0] == 200:
                return
        except OSError:
            pass
        if not docker("ps", "--status", "running", "--quiet", "functions").stdout.strip():
            break
        time.sleep(0.2)
    print(docker("logs", "functions").stdout)
    sys.exit("the prototype did not start")


ready()

# The service itself
own = [line.split() for line in inside("for p in /proc/[0-9]*; do [ \"$(cat $p/comm 2>/dev/null)\" = supervisor ] && grep -E '^(Uid|CapEff|CapPrm|NoNewPrivs)' $p/status; done").splitlines()]
check("the service is not root", own and all(line[1] != "0" for line in own if line[0] == "Uid:"), own)
check("the service has no capability", own and all(int(line[1], 16) == 0 for line in own if line[0].startswith("Cap")), own)
check("no Docker socket", inside("ls /var/run/docker.sock 2>&1").find("No such file") >= 0)

# Calls
payload = os.urandom(300_000)
code, headers, answer, _ = function("echo/some/path?x=1", payload, headers={"X-Test-User": "alice", "X-Marker": "one"})
check("body, path, user and headers arrive unchanged", code == 200 and answer["digest"] == hashlib.sha256(payload).hexdigest()
      and answer["path"] == "/some/path" and answer["user"] == "alice" and answer["marker"] == "one", (code, answer))
check("the internal header of the user is not shown", "baseveo-user" not in answer["headers"], answer["headers"])
check("a client cannot name the user", function("echo", b"", headers={"Baseveo-User": "mallory"})[2]["user"] is None)
check("an unknown function is 404", function("absent")[0] == 404 and function("..%2fescape")[0] == 404)

# Reuse
first, second = function("count", headers={"X-Test-User": "alice"})[2], function("count", headers={"X-Test-User": "bob"})[2]
check("a process is reused, its globals stay", second["calls"] == first["calls"] + 1 and second["before"] == "alice", (first, second))
fresh = [function("count-fresh", headers={"X-Test-User": str(i)})[2] for i in range(20)]
check("a new context per call sees nothing of the previous one", all(a["calls"] == 1 and a["before"] is None and a["user"] == str(i) for i, a in enumerate(fresh)), fresh[:2])
with concurrent.futures.ThreadPoolExecutor(40) as executor:
    answers = list(executor.map(lambda i: (i, function("echo", str(i).encode(), headers={"X-Test-User": f"u{i}", "X-Marker": str(i)})), range(400)))
wrong = [i for i, (code, _, answer, _) in answers if code != 200 or answer["user"] != f"u{i}" or answer["marker"] != str(i)]
check("400 calls, 40 at once, each gets its own answer", not wrong, wrong[:5])

# Isolation. The second round has every permission of Deno: only the sandbox is left.
internal = docker("exec", "-T", "functions", "getent", "hosts", "internal").stdout.split()[0]
gateway = docker("exec", "-T", "functions", "getent", "hosts", "gateway").stdout.split()[0]
targets = [["127.0.0.1", 8006], [internal, 7000], [gateway, 7000], ["169.254.169.254", 80], ["172.17.0.1", 22], ["1.1.1.1", 80], ["::1", 8006], ["internal.test", 7000]]
function("escape-all", targets)
for name in ("escape", "escape-all"):
    code, _, seen, _ = function(name, targets)
    check(f"{name}: runs", code == 200, (code, seen))
    if code != 200:
        continue
    check(f"{name}: has its own secret only", seen["secret"] == f'"of-{name}"' and "GATEWAY" not in seen["environment"], seen["environment"])
    check(f"{name}: no destination is reachable directly", all(seen[key].startswith("refused") for key in seen if key.startswith("tcp ")), seen)
    check(f"{name}: cannot change its code or the platform's", seen["writeCode"].startswith("refused") and seen["writePlatform"].startswith("refused"), seen)
    if name == "escape":
        for what in ("root", "processes", "calls", "kernel", "subprocess", "mount", "interfaces"):
            check(f"{name}: {what} refused", seen[what].startswith("refused"), seen[what])
    else:
        check(f"{name}: sees the kernel of gVisor, not of the host", "gvisor" in seen["kernel"].lower() or os.uname().release not in seen["kernel"], seen["kernel"])
        check(f"{name}: sees only its own processes", len(json.loads(seen["processes"])) <= 4, seen["processes"])
        check(f"{name}: sees no file of the host or of another function", "functions" not in json.loads(seen["root"]) and "gvisor" not in json.loads(seen["root"]), seen["root"])
        check(f"{name}: sees only its own sockets", set(json.loads(seen["calls"])) <= {"http.sock", "in.sock"}, seen["calls"])
        check(f"{name}: has a loopback and nothing else", set(json.loads(seen["interfaces"])) <= {"127.0.0.1", "::1"} if not seen["interfaces"].startswith("refused") else True, seen["interfaces"])

# Network
refused = ["http://169.254.169.254/", "http://internal:7000/", f"http://{internal}:7000/", "http://internal.test:7000/", "http://rebind.test/",
           "http://mixed.test/", "http://10.0.0.5/", "http://192.168.1.1/", "http://172.17.0.1/", "http://100.64.0.1/", "http://0.0.0.0:8006/",
           "http://[::1]:8006/", "http://[::ffff:10.0.0.5]/", "http://[fd00:ec2::254]/", "http://[fe80::1]/", "http://[64:ff9b::a00:5]/", "http://[2002:a00:5::]/",
           "http://2852039166/", "https://internal:7000/", "https://169.254.169.254/", "http://api.baseveo.internal/redirect"]
reached = function("fetch", refused)[2]
bad = {url: result for url, result in reached.items() if not (result.startswith("403") or result.startswith("refused"))}
check(f"{len(refused)} private or internal addresses refused, redirect included", len(reached) == len(refused) and not bad, bad)
allowed = function("fetch", ["https://example.com/", "http://example.com/", "http://api.baseveo.internal/rest/v1/"])[2]
check("HTTP and HTTPS to a public name", allowed["https://example.com/"].startswith("200") and allowed["http://example.com/"].startswith("200"), allowed)
check("the project's API, through the gateway", allowed["http://api.baseveo.internal/rest/v1/"].startswith("200 INTERNAL"), allowed)
tcp = function("tcp", [["example.com", 80], ["example.com", 443], ["internal.test", 7000], ["169.254.169.254", 80], ["1.1.1.1", 80]])[2]
check("declared TCP reaches a public host", tcp["example.com:80"].startswith("HTTP/1."), tcp)
check("TCP that is not declared, or private, is refused", all(tcp[key].startswith("refused") for key in tcp if key != "example.com:80"), tcp)

# Limits
code, _, answer, _ = function("misbehave?do=throw")
check("an error is 500 and shows nothing", code == 500 and answer == {"error": "function_error"}, (code, answer))
for what, expected, error, low, high in (("exit", 502, "function_crashed", 0, 5000), ("memory", 502, "function_crashed", 0, 20000),
                                         ("spin", 504, "function_timeout", 1500, 4000), ("sleep", 504, "function_timeout", 5500, 8000)):
    code, _, answer, ms = function(f"misbehave?do={what}")
    check(f"{what}: {expected} {error} in {ms:.0f} ms", code == expected and answer == {"error": error} and low <= ms <= high, (code, answer, ms))
    code, _, answer, ms = function("misbehave")
    check(f"{what}: the next call works", code == 200, (code, answer))
code = function("misbehave?do=disk")[0]
check("temporary files are bounded", code in (500, 502), code)
check("a large answer is not sent", function("misbehave?do=large")[0] == 502)
check("a large body is 413", function("echo", bytes(11 << 20))[0] == 413)
begin = time.time()
code, _, answer, _ = function("bomb")
check(f"a process bomb is contained ({code} {str(answer)[:80]}, {time.time() - begin:.1f} s)", code in (200, 500, 502, 504) and function("count")[0] == 200)

with concurrent.futures.ThreadPoolExecutor(160) as executor:
    busy = [executor.submit(function, "misbehave?do=sleep") for _ in range(130)]
    time.sleep(1.5)
    other = function("count")
    codes = [one.result()[0] for one in busy]
check("a busy function answers 429, and others still work", other[0] == 200 and codes.count(429) >= 100 and set(codes) <= {429, 504}, (other[0], {c: codes.count(c) for c in set(codes)}))

connection = http.client.HTTPConnection("127.0.0.1", 8006, timeout=30)
before = set(stats())
connection.request("GET", "/functions/v1/misbehave?do=sleep")
time.sleep(1)
connection.close()
time.sleep(1.5)
check("a client that leaves frees its process", function("misbehave")[0] == 200)

# Information
warm = [function("count", headers={"X-Test-User": "a"})[3] for _ in range(1000)]
fresh = [function("count-fresh")[3] for _ in range(200)]
print("info warm, called directly:        ", percentiles(warm))
print("info warm, new context per call:   ", percentiles(fresh))
with concurrent.futures.ThreadPoolExecutor(4) as executor:
    list(executor.map(lambda _: function("misbehave?do=wait"), range(8)))
box = stats()
print("info sandbox starts:               ", percentiles([one["StartedInMs"] for one in box.values()]))
for name, one in sorted(box.items()):
    print(f"info {name:<20} memory {one['Memory'] >> 20} MiB, peak {one['Peak'] >> 20} MiB, {one['Processes']} threads")
print("info memory of the container:      ", inside("cat /sys/fs/cgroup/memory.current | awk '{print int($1/1048576)\" MiB\"}'"))

# Nothing is left behind
docker("kill", "--signal", "TERM", "functions")
for _ in range(100):
    if not docker("ps", "--status", "running", "--quiet", "functions").stdout.strip():
        break
    time.sleep(0.2)
logs = docker("logs", "--no-log-prefix", "functions").stdout
check("it stops by itself, every sandbox first", docker("ps", "--all", "--format", "{{.ExitCode}}", "functions").stdout.strip() == "0" and "does not stop" not in logs, logs[-1500:])

print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(bool(failures))
