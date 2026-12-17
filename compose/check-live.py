"""Exercise backup and recovery through the real loopback gateway."""
import base64
import hmac
import http.client
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time

settings = dict(line.split("=", 1) for line in Path(".env").read_text().splitlines()
                if line and not line.startswith("#") and "=" in line)
source = os.environ["COMPOSE_PROJECT_NAME"]
control, destination = sys.argv[1:]
credentials = {"email": "recovery@example.org", "password": secrets.token_hex(20)}
object_path = "/storage/v1/object/backup/marker"


def compose(*arguments):
    return subprocess.check_output(["docker", "compose", *arguments], text=True).strip()


def sql(statement):
    return compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                   "-U", "baseveo", "-d", "baseveo", "-c", statement)


def request(path, body=None, *, status=200, token=None, admin=False):
    headers = {"apikey": settings["SERVICE_ROLE_KEY" if admin else "ANON_KEY"]}
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    elif body is not None:
        headers.update({"Content-Type": "application/octet-stream", "X-Metadata": '{"test":true}'})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST" if body is not None else "GET", path, body, headers)
        response = connection.getresponse()
        data = response.read()
        if response.status != status:
            raise RuntimeError(f"{path}: expected {status}, received {response.status}")
        if status != 404 and response.getheader("Content-Type", "").startswith("application/json"):
            return json.loads(data)
        return data
    finally:
        connection.close()


def ready():
    deadline = time.monotonic() + 30
    while True:
        try:
            request("/storage/v1/bucket", admin=True)
            request("/auth/v1/healthz")
            return
        except (OSError, RuntimeError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.3)


def start(project):
    global port
    os.environ["COMPOSE_PROJECT_NAME"] = project
    compose("up", "--pull", "never", "--no-build", "--detach", "--wait", "postgres", "auth", "storage", "gateway")
    port = int(compose("port", "gateway", "8000").split(":")[-1])
    ready()


def second_factor(session, factor, counter):
    path = "/auth/v1/factors/" + factor["id"]
    token = session["access_token"]
    challenge = request(path + "/challenge", {}, token=token)
    secret = base64.b32decode(factor["totp"]["secret"])
    digest = hmac.digest(secret, counter.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    number = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    verified = request(path + "/verify", {"challenge_id": challenge["id"], "code": f"{number % 1000000:06}"},
                       token=token)
    claims = verified["access_token"].split(".")[1]
    if json.loads(base64.urlsafe_b64decode(claims + "==="))["aal"] != "aal2":
        raise RuntimeError("Missing second factor assurance")
    return verified["access_token"]


def rows():
    return sql("SELECT row_to_json(objects) FROM storage.objects ORDER BY name")


def account_state():
    # Compare complete rows without printing credentials or encrypted secrets.
    return sql("SELECT sha256(convert_to(row_to_json(users)::text, 'UTF8')) FROM auth.users "
               "UNION ALL SELECT sha256(convert_to(row_to_json(mfa_factors)::text, 'UTF8')) "
               "FROM auth.mfa_factors ORDER BY 1")


def verify_files(token):
    request(object_path, status=404)
    if request(object_path, token=token) != contents:
        raise RuntimeError("Restored bytes differ")
    if rows() != metadata:
        raise RuntimeError("Restored metadata differs")


def backup(folder, fault=None):
    result = subprocess.run(["./backup.sh", folder], env={**os.environ, "FAULT": fault or ""},
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=100)
    if not fault:
        if result.returncode:
            raise RuntimeError(result.stdout)
        return
    if not result.returncode or "done in" in result.stdout or Path(folder, "SHA256SUMS").exists():
        raise RuntimeError(f"Incorrect success after {fault}")
    if fault in ("after-stop", "copy", "during-start") and result.returncode != 143:
        raise RuntimeError(f"Signal status lost after {fault}")
    if "dump" in fault and result.returncode != 41:
        raise RuntimeError("Dump failure masked by cleanup")
    if "restart" in fault:
        if "docker compose start storage" not in result.stdout:
            raise RuntimeError("Missing recovery instructions")
        compose("start", "storage")
    if "dump" in fault and "dump fault" not in result.stdout:
        raise RuntimeError("Original diagnostic lost")
    rejected = subprocess.run(["./restore.sh", "--check", folder], capture_output=True, text=True)
    if not rejected.returncode or "invalid backup" not in rejected.stderr:
        raise RuntimeError(f"Partial archive passed verification after {fault}")
    ready()
    verify_files(token)


start(control)
request("/storage/v1/bucket", {"id": "backup"}, status=201, admin=True)
request(object_path, b"control", status=201, admin=True)
start(source)
session = request("/auth/v1/signup", credentials, status=201)
factor = request("/auth/v1/factors", {"factor_type": "totp", "issuer": "Recovery"}, token=session["access_token"])
counter = int(time.time()) // 30
token = second_factor(session, factor, counter)
sql("CREATE POLICY own_files ON storage.objects FOR ALL TO authenticated USING (owner = baseveo.user_id())")
request("/storage/v1/bucket", {"id": "backup"}, status=201, admin=True)
contents = secrets.token_bytes(1024 * 1024)
request(object_path, contents, status=201, token=token)
metadata = rows()
verify_files(token)
print("Live Storage, ownership policy and MFA verified", flush=True)

# Forward all commands except the one fault under test. Signals target only the backup process.
os.environ["REAL_DOCKER"] = shutil.which("docker")
wrapper = Path("docker")
wrapper.write_text(r"""#!/usr/bin/env bash
set -eu
case "${FAULT:-}:$*" in
  after-stop:compose\ stop\ storage|during-start:compose\ start\ storage)
    "$REAL_DOCKER" "$@"
    kill -TERM "$PPID"
    exit ;;
  dump*:compose\ exec*pg_dump*)
    "$REAL_DOCKER" "$@" | head -c 1024
    echo 'dump fault' >&2
    exit 41 ;;
  *restart:compose\ start\ storage) echo 'restart fault' >&2; exit 42 ;;
  copy:run*tar\ --create*)
    "$REAL_DOCKER" "$@" | head -c 1024
    kill -TERM "$PPID"
    exit 43 ;;
  write:run*tar\ --create*) exec "$REAL_DOCKER" "$@" >/dev/full ;;
  upload:compose\ stop\ storage) touch stopping ;;
esac
exec "$REAL_DOCKER" "$@"
""")
wrapper.chmod(0o700)
os.environ["PATH"] = str(Path.cwd()) + ":" + os.environ["PATH"]
for fault in ("after-stop", "dump", "write", "copy", "restart", "dump-restart", "during-start"):
    backup(fault, fault)
    print("Verified failure:", fault, flush=True)
# Send the last bytes while Storage drains its active HTTP requests.
connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
try:
    connection.putrequest("POST", object_path + "-active")
    connection.putheader("apikey", settings["ANON_KEY"])
    connection.putheader("Authorization", "Bearer " + token)
    connection.putheader("Content-Type", "application/octet-stream")
    connection.putheader("Content-Length", str(len(contents)))
    connection.endheaders()
    connection.send(contents[:-1])
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(subprocess.run, ["./backup.sh", "archive"], check=True,
                           env={**os.environ, "FAULT": "upload"}, timeout=100)
        deadline = time.monotonic() + 10
        while not Path("stopping").exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("Storage did not begin shutdown")
            time.sleep(0.05)
        time.sleep(0.5)
        connection.send(contents[-1:])
        if connection.getresponse().status != 201:
            raise RuntimeError("Storage did not drain the active upload")
        task.result()
finally:
    connection.close()
metadata = rows()
account = account_state()
ready()
verify_files(token)
compose("stop", "storage")
backup("stopped")
if compose("ps", "--quiet", "--status", "running", "storage"):
    raise RuntimeError("Backup started a stopped service")
os.environ["COMPOSE_PROJECT_NAME"] = destination
subprocess.run(["./restore.sh", "archive"], check=True)
start(destination)
if account_state() != account:
    raise RuntimeError("Account or MFA row changed")
session = request("/auth/v1/token?grant_type=password", credentials)
if session["user"]["id"] != json.loads(metadata.splitlines()[0])["owner"]:
    raise RuntimeError("Account identity changed")
while int(time.time()) // 30 <= counter:
    time.sleep(0.2)
restored = second_factor(session, factor, int(time.time()) // 30)
verify_files(restored)
if request(object_path + "-active", token=restored) != contents:
    raise RuntimeError("Active upload lost on restore")
start(control)
if request(object_path, admin=True) != b"control":
    raise RuntimeError("Control project changed")
print("Fresh restore, file bytes, metadata, access, account, MFA and control verified")
