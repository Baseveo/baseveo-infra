# Prototype of Edge Functions

The feasibility check of Baseveo/baseveo-docs#112 for the contract `functions.md` of `baseveo-docs`: can a function run in its own sandbox, without privileges and without a network, on the machines of self-hosters? It is disposable, never published, and no service uses it.

```bash
sudo apparmor_parser --replace apparmor.profile   # Ubuntu and Debian
docker compose build functions
APPARMOR_PROFILE=baseveo-functions docker compose up --detach
python3 check.py          # isolation, network, limits, stop
bash check-refusal.sh     # refuses to run when a protection is missing
docker compose down
```

It needs Linux, cgroups v2 and Docker 28.4 or later. On a host without AppArmor, leave out the first line and set `APPARMOR_PROFILE=unconfined`.

## How it works

1. `supervisor serve` starts as root with three capabilities, only to hand its cgroup to the user 65532. It then becomes that user for good, and refuses to go on if it still holds a capability.
2. For each process, it makes a cgroup (memory, CPU, number of processes), a folder with Unix sockets, and starts gVisor in it.
3. The sandbox has a loopback and no other network. `supervisor inside` runs there first: it joins local ports to the sockets, then starts Deno. `HTTP_PROXY` and `HTTPS_PROXY` point to one of these ports, and each declared TCP host is a local address in `/etc/hosts`, so ordinary libraries work.
4. On the other side of the sockets, `egress.go` resolves the name, checks every address and connects to the one it checked.

| File | |
| --- | --- |
| `seccomp.json`, `seccomp.py` | Docker's default profile and the seven calls that gVisor needs |
| `apparmor.profile` | user namespaces and mounts, refused by the default profile |
| `functions/escape` | tries to leave the sandbox, with the permissions of a function, then with all those of Deno |
| `check.py` | every check, and times for information |

The times come from shared machines and are no measure of the budgets. Those need rented machines, a load generator on another one, and runs of 60 minutes and 24 hours: see the plan in `functions.md`.
