"""Run the stack with edge functions and the real services: every way to call a function, the rights
it gets, an outage, a new encryption key, a restore, and functions turned off again.

    python3 compose/check-functions.py

Run only against a local Docker engine that can isolate functions (README, "Edge functions"), with
the sibling baseveo-* checkouts. It builds the stack in a project with a random name, publishes only
the gateway, on a random loopback port, and removes everything at the end. About a minute once the
images are built.

With a command, it runs that instead, with URL, ANON_KEY, SERVICE_ROLE_KEY and FUNCTIONS_CONTAINER in
its environment, and without the gateway's limit per address: the load test of baseveo-functions
sends every call from one.
"""
import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

here = Path(__file__).resolve().parent
project = f"functions-{uuid.uuid4().hex[:12]}"
folder = tempfile.TemporaryDirectory()
environment_file = Path(folder.name) / ".env"
ports_file = Path(folder.name) / "ports.yml"
command = sys.argv[1:]
ports_file.write_text('services:\n  gateway:\n    ports: !override ["127.0.0.1::8000"]\n' +
                      ('    environment: {RATE_LIMIT_PER_MINUTE: "10000000"}\n' if command else ""))
clean = {name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")}
application = secrets.token_hex(32)
deploy_key = secrets.token_hex(32)
settings = {name: secrets.token_hex(32) for name in (
    "POSTGRES_PASSWORD", "AUTH_DB_PASSWORD", "ANON_KEY", "SERVICE_ROLE_KEY", "AUTH_SERVICE_SECRET", "API_DB_PASSWORD",
    "AUTHENTICATOR_DB_PASSWORD", "PLATFORM_DB_PASSWORD", "REST_SERVICE_SECRET", "REALTIME_DB_PASSWORD",
    "REALTIME_SERVICE_SECRET", "STORAGE_SERVICE_SECRET", "FUNCTIONS_DB_PASSWORD", "FUNCTIONS_SERVICE_SECRET")}
settings |= {
    "COMPOSE_PROFILES": "backend", "JWT_SIGNING_KEY": "pending", "JWT_PUBLIC_KEYS": "pending",
    "SSR_APPLICATION_KEYS": f"web:{application}", "CORS_ALLOWED_ORIGINS": "https://app.example.org",
    "FUNCTIONS_ENCRYPTION_KEYS": "k1:" + base64.b64encode(secrets.token_bytes(32)).decode(),
    "FUNCTIONS_DEPLOY_KEYS": f"ci:{deploy_key}",
    "FUNCTIONS_APPARMOR_PROFILE": os.environ.get("FUNCTIONS_APPARMOR_PROFILE", ""),
}
credentials = {"email": "functions@example.org", "password": secrets.token_hex(20)}
port = 0
started = time.monotonic()

# What a function sees and can do with it.
CALLER = """
export default async (request, context) => {
  const headers = { apikey: Deno.env.get('BASEVEO_ANON_KEY'), 'Content-Type': 'application/json' }
  const authorization = request.headers.get('Authorization')
  if (authorization && context.user) headers.Authorization = authorization
  const notes = await fetch(Deno.env.get('BASEVEO_URL') + '/rest/v1/notes?select=title', { headers })
  return Response.json({
    user: context.user?.id ?? null, trigger: context.trigger, authorization, body: await request.text(),
    seen: Object.fromEntries(request.headers), status: notes.status, notes: await notes.json(), secret: Deno.env.get('SECRET') ?? null,
  })
}
"""
LOOP = """
export default (request) => fetch(Deno.env.get('BASEVEO_URL') + '/functions/v1/loop', { headers: { apikey: Deno.env.get('BASEVEO_ANON_KEY') } })
"""
RECORD = "export default async (request, context) => { console.log(context.trigger, await request.text()); return new Response() }"


def step(message):
    print(f"[{time.monotonic() - started:5.0f}s] {message}", flush=True)


def expect(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*arguments, functions=True, check=True):
    files = ["docker-compose.yml"] + (["docker-compose.functions.yml"] if functions else [])
    docker = ["docker", "compose", "--project-name", project, "--env-file", str(environment_file)]
    for name in files:
        docker += ["--file", str(here / name)]
    result = subprocess.run([*docker, "--file", str(ports_file), *arguments], env=clean, text=True, capture_output=True, timeout=1500)
    if check and result.returncode:
        raise RuntimeError(f"failed: {arguments}\n{result.stdout}{result.stderr}")
    return result


def compose(*arguments, **options):
    return run(*arguments, **options).stdout.strip()


def configure():
    environment_file.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    environment_file.chmod(0o600)


def up(wait=True, **options):
    global port
    compose("up", "--detach", "--no-build", "--remove-orphans", *(("--wait", "--wait-timeout", "180") if wait else ()), **options)
    port = int(compose("port", "gateway", "8000", **options).split(":")[-1])


def sql(statement, role="baseveo"):
    return compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", role, "-d", "baseveo", "-c", statement)


def request(path, body=None, headers=None, *, key="ANON_KEY", status=200, method=None):
    headers = dict(headers or {})
    if key:
        headers["apikey"] = settings[key]
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request(method or ("GET" if body is None else "POST"), path, body, headers)
        response = connection.getresponse()
        data = response.read()
    finally:
        connection.close()
    if response.getheader("Content-Type", "").startswith("application/json") and data:
        data = json.loads(data)
    expect(status is None or response.status == status, f"{path}: expected {status}, received {response.status} {data}")
    return data if status is not None else (response.status, data, response)


def admin(path, body=None, **options):
    return request(f"/functions/v1/admin/{path}", body, key="SERVICE_ROLE_KEY", **options)


def deploy(name, code, **settings):
    admin(f"functions/{name}", {"settings": settings, "bundle": code, "sources": {"index.js": code}}, method="PUT")


def answers():
    try:
        return all(request(f"/{name}/v1/readyz", status=None)[0] == 200 for name in ("auth", "rest"))
    except OSError:
        return False


def wait_for(condition, message, seconds=60):
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if value:
            return value
        expect(time.monotonic() < deadline, f"not within {seconds} seconds: {message}")
        time.sleep(0.5)


def record(wanted):
    """The output of a call that ran in the background."""
    def find():
        for one in admin("executions?function=record")["executions"]:
            output = admin(f"executions/{one['id']}").get("output") or ""
            if one["status"] == "succeeded" and wanted in output:
                return output
    return wait_for(find, f"a call with {wanted}")


def check_callers():
    request("/auth/v1/signup", credentials, status=201)
    session = request("/auth/v1/token?grant_type=password", credentials)
    bearer = {"Authorization": "Bearer " + session["access_token"]}
    sql("""SET ROLE baseveo_api;
        CREATE TABLE public.notes (id int PRIMARY KEY, owner uuid NOT NULL DEFAULT baseveo.user_id(), title text);
        ALTER TABLE public.notes ENABLE ROW LEVEL SECURITY;
        GRANT SELECT ON public.notes TO anon; GRANT SELECT, INSERT ON public.notes TO authenticated;
        CREATE POLICY own_notes ON public.notes USING (owner = baseveo.user_id()) WITH CHECK (owner = baseveo.user_id())""")
    wait_for(lambda: request("/rest/v1/notes", headers=bearer, status=None)[0] == 200, "rest sees the new table")
    request("/rest/v1/notes", {"id": 1, "title": "mine"}, bearer, status=201)
    admin("functions/caller/secrets", {"secrets": {"SECRET": "kept"}}, method="PATCH")
    deploy("caller", CALLER)
    deploy("hook", CALLER, access="public")
    user = session["user"]["id"]

    answer = request("/functions/v1/caller", b"hello", bearer)
    expect(answer["user"] == user and answer["notes"] == [{"title": "mine"}] and answer["secret"] == "kept", f"a user: {answer}")
    session = request("/auth/v1/token?grant_type=password", credentials, {"Baseveo-Application-Key": application})["session"]
    answer = request("/functions/v1/caller", b"hello", {"Baseveo-Application-Key": application, "Authorization": "Bearer " + session["credential"]})
    expect(answer["user"] == user and answer["notes"] == [{"title": "mine"}], f"an application: {answer}")
    expect(session["credential"] not in json.dumps(answer) and application not in json.dumps(answer), "a function sees the session")
    step("a user and the user of a server-rendered application: the function reads their rows only")

    status, answer, _ = request("/functions/v1/caller", b"", status=None)
    expect(status == 401 and answer["error"] == "invalid_token", f"a visitor: {status} {answer}")
    status, answer, _ = request("/functions/v1/caller", b"", key=None, status=None)
    expect(status == 401 and answer["error"] == "invalid_api_key", f"without key: {status} {answer}")
    answer = request("/functions/v1/hook/paid", b'{"a":  1}', {"Authorization": "Bearer of-the-provider", "Signature": "abc"}, key=None)
    expect(answer["authorization"] == "Bearer of-the-provider" and answer["body"] == '{"a":  1}' and answer["seen"]["signature"] == "abc"
           and answer["notes"] == [] and answer["user"] is None, f"a webhook: {answer}")
    answer = request("/functions/v1/caller", b"", {"Authorization": "Bearer " + settings["SERVICE_ROLE_KEY"]}, key="SERVICE_ROLE_KEY")
    text = json.dumps(answer).lower()
    expect(settings["SERVICE_ROLE_KEY"] not in text and "x-baseveo" not in text and "apikey" not in text, f"a server: {answer}")
    status, answer, _ = request("/functions/v1/admin/functions", status=None)
    expect(status == 403, f"the administration with the anon key: {status} {answer}")
    status, _, response = request("/functions/v1/hook", headers={"Origin": "https://app.example.org"}, key=None, status=None)
    expect(response.getheader("Access-Control-Allow-Origin") == "https://app.example.org" and response.getheader("Baseveo-Function-Version") == "1", "a browser")
    step("a visitor, a webhook, a server and a browser get what the access rule says")

    # One process for each call of the chain, or the function would be busy first.
    deploy("loop", LOOP, access="key", processes=6)
    status, answer, _ = request("/functions/v1/loop", b"", status=None)
    expect(status == 508 and answer["error"] == "function_loop", f"a loop: {status} {answer}")
    step("functions that call each other without end are stopped")


def check_deploy_key():
    """The key of a CI deploys and goes back. It opens nothing else, here or in another service."""
    bearer = {"apikey": deploy_key}
    code = "export default () => new Response('from git')"
    for version, access in ((1, "key"), (2, "public")):
        answer = request("/functions/v1/admin/functions/shipped", {"settings": {"access": access}, "bundle": code, "sources": {"index.js": code}},
                         bearer, key=None, method="PUT")
        expect(answer["active_version"] == version, f"deployed: {answer}")
    expect(request("/functions/v1/shipped", b"", key=None) == b"from git", "the deployed function")
    request("/functions/v1/admin/functions/shipped/activate", {"version": 1}, bearer, key=None)
    for method, path in (("GET", "functions/caller/secrets"), ("GET", "functions/caller/versions/1/source"), ("GET", "executions"),
                         ("GET", "metrics"), ("DELETE", "functions/shipped"), ("POST", "functions/shipped/disable")):
        status, answer, _ = request(f"/functions/v1/admin/{path}", None, bearer, key=None, method=method, status=None)
        expect(status == 403, f"a deploy key on {method} {path}: {status} {answer}")
    for path in ("/functions/v1/caller", "/rest/v1/notes", "/auth/v1/admin/users", "/storage/v1/bucket"):
        status, answer, _ = request(path, None, bearer, key=None, status=None)
        expect(status == 401, f"a deploy key on {path}: {status} {answer}")
    expect('by="deploy key ci"' in compose("logs", "functions"), "the log does not say who deployed")
    step("a deploy key deploys and goes back, and opens nothing else")


def check_background():
    deploy("record", RECORD, access="key")
    expect(request("/functions/v1/record", b"from a client", {"Prefer": "respond-async"}, status=202)["status"] == "queued", "not queued")
    expect(record("from a client").startswith("async"), "an asynchronous call")
    # As Studio and db push do.
    sql("""SET ROLE baseveo_api;
        CREATE TRIGGER call AFTER INSERT ON public.notes FOR EACH ROW EXECUTE FUNCTION baseveo_functions.call_on_change('record');
        CREATE TRIGGER baseveo_call_record AFTER INSERT ON storage.objects FOR EACH ROW EXECUTE FUNCTION baseveo_functions.call_on_change('record');
        CREATE POLICY files ON storage.objects FOR ALL TO authenticated USING (true) WITH CHECK (true)""")
    bearer = {"Authorization": "Bearer " + request("/auth/v1/token?grant_type=password", credentials)["access_token"]}
    request("/rest/v1/notes", {"id": 2, "title": "second"}, bearer, status=201)
    expect('"type":"INSERT"' in record("second").replace(" ", ""), "a new row")
    request("/storage/v1/bucket", {"id": "files"}, key="SERVICE_ROLE_KEY", status=201)
    request("/storage/v1/object/files/invoice.txt", b"file", {**bearer, "Content-Type": "text/plain"}, status=201)
    record("invoice.txt")
    step("an asynchronous call, a new row and a new file each call the function")


def script(name, *arguments):
    """Runs backup.sh or restore.sh as an operator does, with the files of the stack in the environment."""
    files = ":".join(map(str, (here / "docker-compose.yml", here / "docker-compose.functions.yml", ports_file)))
    result = subprocess.run([str(here / name), *map(str, arguments)], text=True, capture_output=True, timeout=300,
                            env={**clean, "COMPOSE_PROJECT_NAME": project, "COMPOSE_FILE": files, "COMPOSE_ENV_FILES": str(environment_file)})
    expect(result.returncode == 0, f"{name}: {result.stdout}{result.stderr}")


def check_restore():
    """A new server gets the backup, first with another key: the secrets stay closed, and nothing is lost."""
    archive = Path(folder.name) / "archive"
    script("backup.sh", archive)
    compose("down", "--volumes")
    script("restore.sh", archive)
    key = settings["FUNCTIONS_ENCRYPTION_KEYS"]
    settings["FUNCTIONS_ENCRYPTION_KEYS"] = "other:" + base64.b64encode(secrets.token_bytes(32)).decode()
    configure()
    # Without its key the service says that it is not ready, for as long as it runs. The rest works.
    up(wait=False)
    wait_for(answers, "the stack after the restore")
    bearer = {"Authorization": "Bearer " + request("/auth/v1/token?grant_type=password", credentials)["access_token"]}
    wait_for(lambda: request("/functions/v1/hook", b"", key=None, status=None)[0] == 200, "a function without secrets")
    status, answer, _ = request("/functions/v1/readyz", status=None)
    expect(status == 503, f"ready without its key: {answer}")
    status, answer, _ = request("/functions/v1/caller", b"", bearer, status=None)
    expect(status == 503 and answer["error"] == "functions_unavailable", f"without its key: {status} {answer}")

    settings["FUNCTIONS_ENCRYPTION_KEYS"] = key
    configure()
    up()
    answer = request("/functions/v1/caller", b"", bearer)
    expect(answer["secret"] == "kept" and answer["notes"], f"after the restore: {answer}")
    step("restored from a backup: closed with another key, complete with its own")


def check_operations():
    # The service answers for itself while the database is away, and its functions are back with it.
    compose("stop", "postgres")
    status, answer, _ = wait_for(lambda: (lambda one: one if one[0] == 503 else None)(
        request("/functions/v1/readyz", status=None)), "not ready without Postgres")
    expect(answer["checks"]["database"] == "unavailable", f"readiness: {answer}")
    # Alive all the same: an outage of the database is no reason to restart it.
    request("/functions/v1/healthz")
    compose("start", "postgres")
    wait_for(lambda: request("/functions/v1/readyz", status=None)[0] == 200, "ready with Postgres")
    wait_for(lambda: request("/functions/v1/hook", b"", key=None, status=None)[0] == 200, "functions with Postgres")
    step("Postgres stopped, then back")

    # A new key for the secrets, then the old one goes.
    old = settings["FUNCTIONS_ENCRYPTION_KEYS"]
    settings["FUNCTIONS_ENCRYPTION_KEYS"] = "k2:" + base64.b64encode(secrets.token_bytes(32)).decode() + "," + old
    configure()
    up()
    compose("exec", "-T", "functions", "/functions", "reencrypt")
    settings["FUNCTIONS_ENCRYPTION_KEYS"] = settings["FUNCTIONS_ENCRYPTION_KEYS"].split(",")[0]
    configure()
    up()
    bearer = {"Authorization": "Bearer " + request("/auth/v1/token?grant_type=password", credentials)["access_token"]}
    expect(request("/functions/v1/caller", b"", bearer)["secret"] == "kept", "the secret is lost")
    step("the encryption key was replaced")
    check_restore()

    logs = compose("logs", "functions", "gateway")
    for name in ("SERVICE_ROLE_KEY", "FUNCTIONS_SERVICE_SECRET", "FUNCTIONS_DB_PASSWORD"):
        expect(settings[name] not in logs, f"a log holds {name}")
    expect(deploy_key not in logs, "a log holds the deploy key")
    expect("from a client" not in logs, "the output of a function is in the logs of the service")

    # Without the overlay, nothing of it is left running, and the triggers of the project do not fail.
    settings.pop("FUNCTIONS_DB_PASSWORD")
    configure()
    up(functions=False)
    status, answer, _ = request("/functions/v1/hook", b"", key=None, status=None)
    expect(status == 404 and answer["error"] == "service_disabled", f"turned off: {status} {answer}")
    expect(sql("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'baseveo_functions'") == "f", "its user can still log in")
    request("/rest/v1/notes", {"id": 3, "title": "third"}, bearer, status=201)
    step("functions turned off: the rest of the project goes on")


try:
    configure()
    compose("build")
    step("images built")
    keys = compose("run", "--rm", "--no-deps", "auth", "generate-signing-key")
    settings.update(line.split("=", 1) for line in keys.splitlines() if line.startswith("JWT_"))
    configure()
    up()
    step("the stack is ready")
    if command:
        subprocess.run(command, check=True, env=clean | {
            "URL": f"http://127.0.0.1:{port}", "ANON_KEY": settings["ANON_KEY"], "SERVICE_ROLE_KEY": settings["SERVICE_ROLE_KEY"],
            "FUNCTIONS_CONTAINER": compose("ps", "--quiet", "functions")})
    else:
        check_callers()
        check_deploy_key()
        check_background()
        check_operations()
        print("Edge functions work with the real services as documented", flush=True)
except BaseException:
    # The settings are disposable. The logs of the services never hold them.
    print(run("ps", "--all", check=False).stdout, flush=True)
    print(run("logs", "--tail", "40", check=False).stdout, flush=True)
    raise
finally:
    settings["FUNCTIONS_DB_PASSWORD"] = "removed"
    configure()
    run("down", "--volumes", "--rmi", "local", "--remove-orphans", check=False)
    folder.cleanup()
