"""Run the four profiles with the real services: start-up, outages, and changes of profile.

    python3 compose/check-profiles.py

Run only against a local Docker engine, with the sibling baseveo-* checkouts. It builds the
stack's own images in a project with a random name, publishes only the gateway, on a random
loopback port, and removes everything at the end.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import uuid

here = Path(__file__).resolve().parent
project = f"profiles-{uuid.uuid4().hex[:12]}"
folder = tempfile.TemporaryDirectory()
environment_file = Path(folder.name) / ".env"
ports_file = Path(folder.name) / "ports.yml"
ports_file.write_text("""services:
  gateway:
    ports: !override ["127.0.0.1::8000"]
  studio:
    ports: !reset []
""")
clean = {name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")}
services = {
    "auth": {"auth"},
    "api": {"auth", "rest"},
    "backend": {"auth", "rest", "realtime", "storage"},
    "full": {"auth", "rest", "realtime", "storage", "meta", "studio"},
}
prefixes = ("auth", "rest", "realtime", "storage", "meta")
logins = {
    "auth": {"baseveo_auth"},
    "api": {"baseveo_auth", "baseveo_api", "baseveo_platform", "baseveo_authenticator"},
}
logins["backend"] = logins["full"] = logins["api"] | {"baseveo_realtime"}
# What compose/.env needs from each profile up.
required = {
    "auth": ("POSTGRES_PASSWORD", "AUTH_DB_PASSWORD", "ANON_KEY", "SERVICE_ROLE_KEY", "AUTH_SERVICE_SECRET"),
    "api": ("API_DB_PASSWORD", "AUTHENTICATOR_DB_PASSWORD", "PLATFORM_DB_PASSWORD", "REST_SERVICE_SECRET"),
    "backend": ("REALTIME_DB_PASSWORD", "REALTIME_SERVICE_SECRET", "STORAGE_SERVICE_SECRET"),
    "full": ("META_SERVICE_SECRET",),
}
settings = {}
# The keys of two server-rendered applications.
applications = {name: secrets.token_hex(32) for name in ("web", "other")}
credentials = {"email": "profiles@example.org", "password": secrets.token_hex(20)}
contents = secrets.token_bytes(4096)
port = 0
started = time.monotonic()


def step(message):
    print(f"[{time.monotonic() - started:5.0f}s] {message}", flush=True)


def expect(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*arguments, check=True, timeout=1500):
    command = ["docker", "compose", "--project-name", project, "--env-file", str(environment_file),
               "--file", str(here / "docker-compose.yml"), "--file", str(ports_file), *arguments]
    result = subprocess.run(command, env=clean, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"failed: {arguments}\n{result.stdout}{result.stderr}")
    return result


def compose(*arguments):
    return run(*arguments).stdout.strip()


def sql(statement):
    return compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "baseveo", "-d", "baseveo",
                   "-c", statement)


def configure(profile):
    """Writes compose/.env with the profile, and only the secrets it needs."""
    settings["COMPOSE_PROFILES"] = profile
    for name, names in required.items():
        for variable in names:
            settings.setdefault(variable, secrets.token_hex(32))
        if name == profile:
            break
    environment_file.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    environment_file.chmod(0o600)


def containers():
    return {item["Service"]: item for item in map(json.loads, compose("ps", "--all", "--format", "json").splitlines())}


def processes():
    """The container and start time of each service: a restart changes one or the other."""
    identifiers = compose("ps", "--quiet").split()
    output = subprocess.check_output(["docker", "inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}",
                                      *identifiers], text=True)
    return {line.split()[0]: line for line in output.splitlines()}


def health(name):
    return containers()[name]["Health"]


def request(path, body=None, *, status=200, token=None, admin=False, method=None, timeout=30, application=None):
    headers = {"apikey": settings["SERVICE_ROLE_KEY" if admin else "ANON_KEY"]}
    if application:
        headers["Baseveo-Application-Key"] = applications[application]
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    elif body is not None:
        headers["Content-Type"] = "application/octet-stream"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method or ("GET" if body is None else "POST"), path, body, headers)
        response = connection.getresponse()
        data = response.read()
    finally:
        connection.close()
    expect(status is None or response.status == status, f"{path}: expected {status}, received {response.status} {data[:300]}")
    if response.getheader("Content-Type", "").startswith("application/json") and data:
        data = json.loads(data)
    return data if status is not None else (response.status, data)


def readiness(name):
    return request(f"/{name}/v1/readyz", status=None, admin=True)


def wait_for(condition, message, seconds=60):
    deadline = time.monotonic() + seconds
    while not condition():
        expect(time.monotonic() < deadline, f"not within {seconds} seconds: {message}")
        time.sleep(0.5)


def up():
    global port
    begun = time.monotonic()
    compose("up", "--detach", "--no-build", "--wait", "--wait-timeout", "180")
    port = int(compose("port", "gateway", "8000").split(":")[-1])
    return time.monotonic() - begun


def check_profile(profile):
    """Only the profile's services run, ready; the others are named as disabled; logins match."""
    states = containers()
    expected = {"postgres", "gateway"} | services[profile]
    running = {name for name, item in states.items() if item["State"] == "running"}
    expect(running == expected, f"{profile}: running {running}")
    expect(all(states[name]["Health"] == "healthy" for name in expected), f"{profile}: not all healthy: {states}")
    # Right after --wait, without a retry: the first real call works.
    for name in prefixes:
        status, body = readiness(name)
        if name in services[profile]:
            expect(status == 200 and body["status"] == "ready", f"{profile}: {name} answered {status} {body}")
        else:
            expect(status == 404 and body["error"] == "service_disabled", f"{profile}: {name} answered {status} {body}")
    users = set(sql("SELECT rolname FROM pg_authid WHERE rolname LIKE 'baseveo\\_%' AND rolcanlogin "
                    "AND rolpassword IS NOT NULL").split())
    expect(users == logins[profile], f"{profile}: these users can log in: {users}")


def sign_in():
    session = request("/auth/v1/token?grant_type=password", credentials)
    session = request("/auth/v1/token?grant_type=refresh_token", {"refresh_token": session["refresh_token"]})
    return session["access_token"]


def check_data(profile, token):
    if "rest" in services[profile]:
        notes = request("/rest/v1/notes?select=title", token=token)
        expect(notes == [{"title": "kept"}], f"{profile}: notes are {notes}")
    if "storage" in services[profile]:
        expect(request("/storage/v1/object/files/marker", token=token) == contents, f"{profile}: the file differs")


def volumes():
    names = [f"{project}_postgres-data", f"{project}_storage-data"]
    output = subprocess.run(["docker", "volume", "inspect", "--format", "{{.Name}} {{.CreatedAt}}", *names],
                            text=True, capture_output=True).stdout
    return set(output.splitlines())


def check_growth():
    """Each profile starts on the data of the smaller one, and needs only its own secrets."""
    configure("auth")
    step(f"auth ready in {up():.0f}s, on an empty volume")
    check_profile("auth")
    request("/auth/v1/signup", credentials, status=201)
    sign_in()
    first = volumes()

    configure("api")
    step(f"api ready in {up():.0f}s")
    check_profile("api")
    sql("""SET ROLE baseveo_api;
        CREATE TABLE public.notes (id int PRIMARY KEY, owner uuid NOT NULL DEFAULT baseveo.user_id(), title text);
        ALTER TABLE public.notes ENABLE ROW LEVEL SECURITY;
        GRANT SELECT, INSERT ON public.notes TO authenticated;
        CREATE POLICY own_notes ON public.notes USING (owner = baseveo.user_id()) WITH CHECK (owner = baseveo.user_id())""")
    token = sign_in()
    wait_for(lambda: request("/rest/v1/notes", status=None, token=token)[0] == 200, "rest sees the new table")
    request("/rest/v1/notes", {"id": 1, "title": "kept"}, status=201, token=token)
    check_data("api", token)

    configure("backend")
    step(f"backend ready in {up():.0f}s")
    check_profile("backend")
    sql("""SET ROLE baseveo_api; CREATE POLICY own_files ON storage.objects FOR ALL TO authenticated
        USING (owner = baseveo.user_id()) WITH CHECK (owner = baseveo.user_id())""")
    request("/storage/v1/bucket", {"id": "files"}, status=201, admin=True)
    token = sign_in()
    request("/storage/v1/object/files/marker", contents, status=201, token=token)
    check_data("backend", token)

    configure("full")
    step(f"full ready in {up():.0f}s")
    check_profile("full")
    check_data("full", sign_in())
    expect(first <= volumes(), "the volumes were replaced")


def check_outages():
    before = processes()
    compose("stop", "postgres")
    needing = ("auth", "rest", "realtime", "storage", "meta")
    wait_for(lambda: all(health(name) == "unhealthy" for name in needing), "unhealthy without Postgres")
    for name in needing:
        status, body = readiness(name)
        expect(status == 503 and body["checks"]["database"] == "unavailable", f"{name} answered {status} {body}")
        alive = request(f"/{name}/v1/healthz", admin=True)
        expect(alive["status"] == "ok", f"{name} is not alive: {alive}")
        shown = json.dumps(body)
        expect(not any(value in shown for value in settings.values() if len(value) > 20) and "postgres:" not in shown,
               f"{name} shows its configuration: {shown}")
    expect(health("gateway") == "healthy" and health("studio") == "healthy", "gateway and studio need no database")
    compose("start", "postgres")
    wait_for(lambda: all(health(name) == "healthy" for name in needing), "healthy again with Postgres")
    after = processes()
    changed = {name for name in before if before[name] != after.get(name) and not name.endswith("-postgres-1")}
    expect(not changed, f"restarted: {changed}")
    check_data("full", sign_in())
    step("Postgres stopped, then back: every service recovered in the same process")

    sql("ALTER ROLE baseveo_realtime NOLOGIN")
    sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE backend_type = 'walsender'")
    wait_for(lambda: readiness("realtime")[1]["checks"] == {"database": "ready", "replication": "unavailable"},
             "realtime misses its replication stream")
    sql("ALTER ROLE baseveo_realtime LOGIN")
    wait_for(lambda: readiness("realtime")[0] == 200, "realtime streams again")
    step("replication cut, then back")

    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(request, "/meta/v1/query", {"query": "SELECT pg_sleep(4), 'done' AS state"}, admin=True)
        wait_for(lambda: sql("SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(4)%'") == "1",
                 "the slow query runs", 10)
        compose("stop", "meta")
        expect("done" in json.dumps(slow.result()), "the query under way was cut off")
    status, body = readiness("meta")
    expect(status == 503 and body["error"] == "service_unavailable", f"stopped meta answered {status} {body}")
    request("/rest/v1/notes?select=title", token=sign_in())
    compose("start", "meta")
    wait_for(lambda: readiness("meta")[0] == 200, "meta is back")
    step("meta stopped during a query, which got its answer, then back")


def check_application_sessions():
    """The sessions of server-rendered applications survive restarts, not a sign-out."""
    if "SSR_APPLICATION_KEYS" not in (here.parent.parent / "baseveo-gateway" / "README.md").read_text():
        step("SKIPPED: this gateway has no sessions for server-rendered applications")
        return
    session = request("/auth/v1/token?grant_type=password", credentials, application="web")
    expect("access_token" not in session, "an application received a token")
    credential = session["session"]["credential"]

    def notes(application="web"):
        return request("/rest/v1/notes?select=title", token=credential, application=application, status=None)

    expect(notes() == (200, [{"title": "kept"}]), f"the application's user reads {notes()}")
    status, body = notes("other")
    expect(status == 401 and body["error"] == "invalid_session", f"another application got {status} {body}")

    compose("stop", "postgres")
    begun = time.monotonic()
    status, body = notes()
    expect(status == 503 and time.monotonic() - begun < 4, f"without Postgres: {status} {body}")
    compose("start", "postgres")
    wait_for(lambda: notes()[0] == 200, "the session is back with Postgres")
    compose("restart", "auth", "gateway")
    wait_for(lambda: health("gateway") == "healthy" and health("auth") == "healthy", "gateway and auth are back")
    global port
    port = int(compose("port", "gateway", "8000").split(":")[-1])
    wait_for(lambda: notes()[0] == 200, "the session outlives a restart")

    request("/auth/v1/logout", b"", token=credential, application="web", status=204)
    status, body = notes()
    expect(status == 401 and body["reason"] == "session_revoked", f"after the sign-out: {status} {body}")
    expect(credential not in compose("logs"), "a log holds the credential")
    step("application session: kept through an outage and restarts, over at sign-out")


def check_slow_migrations():
    """The services wait for the lock of the migrations, and up waits for the services."""
    compose("--profile", "*", "down")
    compose("up", "--detach", "--no-build", "--wait", "postgres")
    held = 8
    lock = subprocess.Popen(
        ["docker", "exec", containers()["postgres"]["ID"], "psql", "-XAt", "-U", "baseveo", "-d", "baseveo", "-c",
         f"BEGIN; SELECT pg_advisory_xact_lock(7301412000); SELECT pg_sleep({held})"], stdout=subprocess.DEVNULL)
    begun = time.monotonic()
    wait_for(lambda: sql("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted") == "1", "lock held", 5)
    up()
    expect(time.monotonic() - begun >= held - 1, "up did not wait for the migrations")
    expect(lock.wait() == 0, "the lock was not held")
    check_profile("full")
    step(f"migrations held for {held}s: up waited for them")


def check_reduction():
    before = volumes()
    for profile in ("auth", "full"):
        compose("--profile", "*", "down")
        configure(profile)
        up()
        check_profile(profile)
        check_data(profile, sign_in())
        step(f"down, then {profile}: data kept")
    expect(before == volumes(), "the volumes were replaced")
    owners = sql("SELECT count(*) FROM pg_class WHERE relname = 'objects' AND relowner = 'baseveo_api'::regrole")
    expect(owners == "1", "storage.objects changed owner")


def check_refusals():
    """A stack that lacks something says so, in a bounded time, and never runs a smaller one."""
    compose("--profile", "*", "down")
    for variable, value, source, message in (
        ("REST_SERVICE_SECRET", "", "gateway", "REST_SERVICE_SECRET must be at least 32 bytes"),
        ("PLATFORM_DB_PASSWORD", "", "database-users", "PLATFORM_DB_PASSWORD is required"),
        ("COMPOSE_PROFILES", "auth,api", "database-users", 'BASEVEO_PROFILE: "auth,api" is not a profile'),
    ):
        kept = settings[variable]
        settings[variable] = value
        environment_file.write_text("".join(f"{name}={content}\n" for name, content in settings.items()))
        begun = time.monotonic()
        result = run("up", "--detach", "--no-build", "--wait", "--wait-timeout", "180", check=False)
        expect(result.returncode != 0, f"started with {variable}={value!r}")
        expect(time.monotonic() - begun < 60, f"{variable}: the refusal took too long")
        logs = compose("--profile", "*", "logs", source)
        expect(message in logs, f"{variable}: {source} does not say why: {logs[-600:]}")
        settings[variable] = kept
        configure(settings["COMPOSE_PROFILES"])
        compose("--profile", "*", "down")
    environment_file.write_text("".join(f"{name}={value}\n" for name, value in settings.items() if name != "COMPOSE_PROFILES"))
    result = run("up", "--detach", check=False)
    expect(result.returncode != 0 and "set COMPOSE_PROFILES" in result.stderr, "started without a profile")
    configure("full")
    step("missing secret, missing password, unknown profile and no profile: refused")


try:
    # The keys of auth, which only its own image prints.
    settings.update(JWT_SIGNING_KEY="pending", JWT_PUBLIC_KEYS="pending")
    configure("auth")
    settings["COMPOSE_PROFILES"] = "full"
    environment_file.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    compose("build")
    step("images built")
    keys = compose("run", "--rm", "--no-deps", "auth", "generate-signing-key")
    settings.update(line.split("=", 1) for line in keys.splitlines() if line.startswith("JWT_"))
    settings["SSR_APPLICATION_KEYS"] = ",".join(f"{name}:{key}" for name, key in applications.items())
    settings["MFA_ENCRYPTION_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()

    check_growth()
    check_outages()
    check_application_sessions()
    check_slow_migrations()
    check_reduction()
    check_refusals()
    print("The four profiles start, fail, recover and follow one another as documented", flush=True)
except BaseException:
    # The settings are disposable. The logs of the services never hold them.
    print(run("--profile", "*", "ps", "--all", check=False).stdout, flush=True)
    print(run("--profile", "*", "logs", "--tail", "40", check=False).stdout, flush=True)
    raise
finally:
    if "COMPOSE_PROFILES" in settings and environment_file.exists():
        run("--profile", "*", "down", "--volumes", "--rmi", "local", check=False)
    folder.cleanup()
