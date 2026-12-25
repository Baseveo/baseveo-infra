# baseveo-functions

The service that runs edge functions. How it works and how to configure it in `README.md`; the contract is `functions.md` of `baseveo-docs`.

## Structure

- `cmd/functions/main.go`: start-up (root step, checks, probe), wiring, stop
- `internal/api`: routes, access rule, headers in and out
- `internal/service`: active versions, secrets, async calls, schedules, records, metrics
- `internal/sandbox`: `host.go` (privileges, cgroups), `process.go` (one gVisor sandbox), `manager.go` (which process takes a call), `invoke.go` (one call), `inside.go` (first process of the sandbox), `permissions.go` (what Deno allows)
- `internal/egress`: the only way out of a sandbox
- `internal/postgres`: storage; `migrations/` is embedded, and a released file never changes
- `sandbox/`: the JavaScript around a function, in the sandbox
- `docker/`: seccomp and AppArmor profiles; `seccomp.py` writes `seccomp.json` from Docker's default
- `tests/`: the whole service in real sandboxes; the build tag `everypermission` removes the barrier of Deno there, to test gVisor alone

## Conventions

- A function is hostile code. Nothing it sends is trusted: its answer, headers, output and exit are limited and checked outside the sandbox.
- Fail closed: no isolation, no key or no valid settings means no call. Never run with less protection.
- A call is started once at most. Nothing retries it.
- Secrets and output of functions never go in the logs of the container.
- A new way out of the sandbox goes through `internal/egress` and gets its case in `tests/functions/fetch` or `tcp`.
- An update of gVisor or Deno in the `Dockerfile` is a change of its own, with its digests for both architectures.
