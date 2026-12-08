# Small-host deployment: Cardea for Telos routines

One small Debian 13 VM runs Cardea, SPIRE and the agent sessions. The Telos host (Ubuntu + Docker) reaches it over the private network. See [ADR-030](../../docs/decisions/030-small-host-profile.md) for the design and its limits.

**Status:** configuration is validated against the current models and the root helper's checks by `tests/service/test_deploy_examples.py`. Sections 1–3 were first run on a real Debian 13 host on 2026-10-20, and the fixes from that run are included: store permissions, SPIRE units, and certificates that strict TLS clients accept. Section 4 (confined workers) has **not yet been run on a real host**.

```
Telos host (Ubuntu, Docker)            Cardea host (Debian 13, 2 GB)
├── telos  ──HTTPS:8443 + JWT-SVID──►  ├── cardea-kernel (systemd)
├── cardea-identity (spiffe-helper)    ├── spire-server :8081 (private net only)
└── spire-agent ───────:8081────────►  └── spire-agent (unix attestor)
```

## 1. Hosts

- Create a Debian 13 VM with at least 2 GB of RAM, in the same region and VPC as the Telos host. Note both private IPs.
- Firewall the Cardea host so that ports 8081 (SPIRE) and 8443 (kernel API) accept only the Telos host's private IP. Expose nothing publicly except SSH. The kernel itself makes the model calls once sessions use its model proxy (section 4, step 6), so it needs outbound HTTPS to `api.anthropic.com`; the kit restricts only inbound traffic, so nothing needs changing unless you filter the kernel's outbound traffic too.
- On a 2 GB host, add 2 GB of swap. Confined workers run with `MemorySwapMax=0`, so swap only absorbs the kernel service, SPIRE and the OS during peaks:

```sh
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

## 2. SPIRE (Cardea host)

1. Install SPIRE v1.15.3: download the release tarball from github.com/spiffe/spire/releases, verify its checksum and unpack it so that the binaries are `/opt/spire/bin/spire-server` and `/opt/spire/bin/spire-agent`. Create a `spire` system user for the server.
2. Place `spire/server.conf` as `/etc/spire/server.conf` and `spire/agent-cardea.conf` as `/etc/spire/agent.conf`. Install the units `spire/spire-server.service` and `spire/spire-agent.service` in `/etc/systemd/system/`.
3. Start the server, export its bundle for the agents, and create one join token per node. The server's admin socket is `/run/spire-server/api.sock`:

```sh
systemctl enable --now spire-server
S="/opt/spire/bin/spire-server"; A="-socketPath /run/spire-server/api.sock"
$S bundle show $A > /etc/spire/bootstrap-bundle.crt
$S token generate $A -spiffeID spiffe://cardea.internal/node/cardea
$S token generate $A -spiffeID spiffe://cardea.internal/node/telos
```

4. Start the local agent with the first token. The token goes in an environment file that the unit reads, and is cleared once the agent has attested. Join tokens are single-use, and later starts re-attest with the SVID the agent stored:

```sh
install -m 0600 /dev/null /etc/spire/agent-join-token.env
echo 'SPIRE_AGENT_JOIN=-joinToken <cardea-node-token>' > /etc/spire/agent-join-token.env
systemctl enable --now spire-agent
/opt/spire/bin/spire-agent healthcheck -socketPath /run/spire/agent.sock
: > /etc/spire/agent-join-token.env
```

5. Register the two workloads:

```sh
$S entry create $A -parentID spiffe://cardea.internal/node/cardea \
  -spiffeID spiffe://cardea.internal/runtime/kernel -selector unix:user:cardea-kernel
$S entry create $A -parentID spiffe://cardea.internal/node/telos \
  -spiffeID spiffe://cardea.internal/service/telos \
  -selector docker:label:com.docker.compose.service:cardea-identity
```

## 3. Cardea (Cardea host)

1. Create a `cardea-kernel` system user. Clone the repository to `/opt/cardea` at a reviewed commit, then run `uv sync --locked --python /usr/bin/python3` in `apps/api`. A system Python keeps the venv usable inside confined workers, which see only `/usr` and their read-only binds. `uv sync` does not install the kernel itself (`apps/api` is not a built package). The service finds it through `PYTHONPATH`, but confined workers start with `python -I`, which ignores `PYTHONPATH`. So put the source on the venv's own path, or every worker fails with `No module named 'cardea'`:

```sh
echo /opt/cardea/apps/api/src > /opt/cardea/apps/api/.venv/lib/python3.13/site-packages/cardea-api-src.pth
/opt/cardea/apps/api/.venv/bin/python -I -c 'import cardea.hosts.operation_worker'
```
2. Create the store directory. It must be owned by `cardea-kernel` with mode `0700`; otherwise `init` fails with `unsafe_directory`:

```sh
install -d -o cardea-kernel -g cardea-kernel -m 0700 /var/lib/cardea
```
3. Install the Telos operations package into the same environment:

```sh
uv pip install --python /opt/cardea/apps/api/.venv/bin/python \
  "git+https://github.com/pasinit/telos@<commit>#subdirectory=packages/telos-cardea"
```

4. Copy its descriptors to `/etc/cardea/operations/`. Each file must be owned by `cardea-kernel` with mode `0600`. Configure the operations' credentials (SMTP/Brevo and so on) as that package's README describes.
5. Credentials, each in a `0600` file owned by `cardea-kernel`:
   - `/etc/cardea/claude-oauth-token`: a Claude subscription OAuth token, or switch `agent_session` in `config.json` to `api_key_file`.
   - TLS: `cardea/make-tls.sh <cardea-private-ip> /etc/cardea/tls`. Keep `ca.key` offline and copy `ca.crt` to the Telos host as `cardea-ca.crt`.
6. Edit `cardea/config.json` (replace `CARDEA_PRIVATE_IP`) and save it as `/etc/cardea/config.json` (`0600`, `cardea-kernel`).
7. Initialize, provision and start:

```sh
sudo -u cardea-kernel env PYTHONPATH=/opt/cardea/apps/api/src \
  /opt/cardea/apps/api/.venv/bin/python -m cardea.service init --config /etc/cardea/config.json
sudo -u cardea-kernel env PYTHONPATH=/opt/cardea/apps/api/src \
  /opt/cardea/apps/api/.venv/bin/python -m cardea.service provision \
  --config /etc/cardea/config.json /etc/cardea/provision.telos.json
cp cardea/cardea-kernel.service /etc/systemd/system/ && systemctl enable --now cardea-kernel
```

Edit `provision.telos.json` first: one `telos-<user>` namespace per Telos user, one `telos-<agent>` principal per agent that has routines, and real expiry dates.

## 4. Confined workers (Cardea host)

Without this section, sessions and installed operations run inside the kernel's own service cgroup with no egress limit. ADR-028 confines each one in a systemd transient unit plus bubblewrap. Debian enforcement is still to be verified (ADR-028).

1. Packages and user: `apt install bubblewrap squid`, then `systemctl stop squid` at once. Debian's default configuration relays anything for loopback clients until step 4 replaces it. Create a locked `cardea-worker` system user. The helper refuses a setuid `bwrap` and checks the exact systemd and bubblewrap package versions.
2. The root helper, **from the same commit as `/opt/cardea`**. The kernel compares the helper's SHA-256 with its own copy and refuses to start on a mismatch:

```sh
install -o root -g root -m 0755 /opt/cardea/apps/api/src/cardea/hosts/launcher.py /usr/libexec/cardea-host
echo "{\"kernel_uid\": $(id -u cardea-kernel)}" > /etc/cardea-host.json && chmod 0644 /etc/cardea-host.json
echo 'cardea-kernel ALL=(root) NOPASSWD: /usr/libexec/cardea-host ""' > /etc/sudoers.d/cardea-host
chmod 0440 /etc/sudoers.d/cardea-host && visudo -cf /etc/sudoers.d/cardea-host
```

   The helper accepts Debian 13's 6.12 generic and cloud kernels. For any other kernel, add `"kernel_release_pattern": "<regex>"` to `/etc/cardea-host.json`, and only after checking that kernel's confinement.
3. Profiles and workers: edit `cardea/cardea-host-workers.json` and install it as `/etc/cardea-host-workers.json` (owned by root, mode `0644`).
   - The `session` profile runs the agent session ([ADR-043](../../docs/decisions/043-per-principal-credentials-and-model-proxy.md)). Its credential is a root-only file such as `/etc/cardea/credentials/claude` (`0600 root`), which systemd hands to the unit: the subscription token (`claude setup-token`) the session sends as its own. With `"model": "proxy"` the session reaches the model only through the kernel's tool endpoint on its one loopback address, and its egress proxy allows no host. The kernel's model proxy authenticates the attempt, meters the call, enforces the run's budget and forwards the session's own `Authorization` and `anthropic-beta` unchanged; it never reads or stores the token. Anthropic's terms bar intermediating subscription credentials, so pass-through is the only way a subscription is used through the proxy. Without `"model": "proxy"` (and with `"hosts": ["api.anthropic.com"]`) the profile is the earlier shape and the session calls the provider itself.
   - The `claude-proxy` profile is for principals bound to an **API key**, the one binding that keeps the key out of the session. It has `"model": "proxy"` and loads no credential, and its egress proxy (`127.0.10.9`) allows no host; the kernel adds the key it reads from its own file. Recommended for hosts that run several agents or teams.
   - The `browser` profile runs browser operations. Set its `hosts` to the sites they need.
   - The `web` profile (`"policy": "public_web"`, a proxy and no host list) is for read-only operations that must reach the open public web. Its proxy port allows any public destination and refuses private, loopback, link-local, CGNAT and multicast addresses.
   - `concurrency` bounds how many workers of a profile run at once. JIT profiles default to 1. `queue_timeout_seconds` (default 600) bounds how long a call may wait for a free slot. The wait does not count against the operation's own timeout. A call that waits too long fails with the retryable code `executor_busy`.
   - Worker paths depend on the operations package. A browser needs its browser build bound read-only under `/opt/`.
   - Workspace sessions see the host's `/usr` read-only, so `cardea-preview` (the in-workspace UI preview, ADR-037 amendment 2026-12-05) uses the host's own browser: `apt install chromium fonts-dejavu-core` (the package Recommends both). It starts `/usr/lib/chromium/chromium` directly, inside the session's sandbox, reaching only loopback. Without it the tool says no Chromium was found and everything else works. Give the `session` profile enough memory for the session plus one headless page: about 300 MiB more at peak (measured for the teams dashboard, full page at 1280 px).
4. The egress proxy for networked profiles. `cardea/squid-workers.conf` is a **complete** `squid.conf`. It replaces Debian's default, and is not a `conf.d` snippet. The default allows every destination for loopback clients (`http_access allow localhost`) before it reads `conf.d`, and it also listens on a wildcard port 3128, so an allow-list placed in `conf.d` is bypassed. Keep the file's host lists identical to the profiles' `hosts`. The proxy is what enforces them, and units can reach only the proxy's address.

```sh
cp -a /etc/squid/squid.conf /etc/squid/squid.conf.debian-default
install -o root -g root -m 0644 cardea/squid-workers.conf /etc/squid/squid.conf
squid -k parse -f /etc/squid/squid.conf
systemctl restart squid
```

   Check that only the profile ports listen and that only listed hosts pass, each through its own profile's port:

```sh
ss -ltnp | grep squid    # only 127.0.10.1:3128 and 127.0.10.2:3128
P=http://127.0.10.1:3128 # the browser profile's proxy
curl -s -o /dev/null -w '%{http_code}\n' -x $P https://www.example.org/  # 200 (listed)
curl -s -o /dev/null -w '%{http_code}\n' -x $P http://example.com/       # 403 (unlisted)
curl -s -o /dev/null -w '%{http_connect}\n' -x $P https://example.com/   # 403 (unlisted)
curl -s -o /dev/null -w '%{http_connect}\n' -x $P https://api.anthropic.com/  # 403 (another profile's host)
curl -s -x http://127.0.0.1:3128 https://www.example.org/ || echo refused  # refused: no default port
W=http://127.0.10.3:3128 # the public_web profile's proxy
curl -s -o /dev/null -w '%{http_connect}\n' -x $W https://example.com/            # 200 (public)
curl -s -o /dev/null -w '%{http_code}\n' -x $W http://169.254.169.254/           # 403 (link-local)
curl -s -o /dev/null -w '%{http_code}\n' -x $W http://10.0.0.1/                  # 403 (private)
curl -s -o /dev/null -w '%{http_code}\n' -x $W http://localhost:8443/            # 403 (loopback name)
curl -s -o /dev/null -w '%{http_connect}\n' -x $W https://example.com:8443/       # 403 (non-443 CONNECT)
```
5. Let the kernel use the helper: install the drop-in `cardea/cardea-kernel.service.d/host-execution.conf` as `/etc/systemd/system/cardea-kernel.service.d/host-execution.conf`. It drops `NoNewPrivileges` (sudo needs it) and makes `/var/lib/cardea-host` writable inside the unit's read-only file system.
6. Switch `/etc/cardea/config.json` to `cardea/config.confined.json`: `host_execution: true` and a confined `agent_session` in the `session` profile, served by the model proxy (`model_proxy`, with `price` to meter the model's calls, in USD per million tokens: set it from the provider's current price list). The session keeps the subscription token its profile loads (`/etc/cardea/credentials/claude`). No secret is configured in the kernel: a host on a subscription token only gains metering and each run's budget. To give a team or an owner an API key the session never holds instead, add a file secret (`{"file": "/etc/cardea/credentials/team-api"}`, `0600 cardea-kernel`) and a `model:anthropic` binding under `credentials`, and run that principal's harness in the keyless `claude-proxy` profile (see [Operating the host](../../docs/operations.md#credentials-the-model-proxy-and-http-egress-adr-043)). A subscription token can never be a secret there: the kernel refuses it at load. To keep the earlier shape, drop `model_proxy` and `price`, and give the profile `"hosts": ["api.anthropic.com"]` and no `"model"`. Then run `systemctl daemon-reload && systemctl restart cardea-kernel`.

Check: `sudo -u cardea-kernel sudo -n /usr/libexec/cardea-host <<< '{"action":"probe"}'` prints the profile and source hash. An error means the kernel version, package versions or helper bytes do not match.

7. Optional: several confined harnesses ([ADR-033](../../docs/decisions/033-pluggable-agent-harnesses.md)). Use this to run agent runs on Claude and on another provider, such as OpenRouter through OpenCode, each in its own profile. It replaces step 6's `agent_session`.
   1. Install the pinned OpenCode binary under the workers' read-only bind. The script checks the archive's SHA-256 and prints the binary's path and SHA-256:

```sh
python3 /opt/cardea/packaging/fetch_opencode.py /opt/cardea/opencode
```

   2. Put the printed SHA-256 into `cardea/cardea-host-harnesses.json`; the example holds the linux-x64 value. Install it as `/etc/cardea-host-harnesses.json` (root, `0644`).
      - Each entry names its `confined` profile and worker. The `claude` entry is served by the model proxy (`model_proxy: true`, profile `session`) and prices its model; its sessions keep the subscription token their profile loads. `openrouter` keeps its own credential.
      - The `openrouter` profile reaches only `openrouter.ai` through its own proxy port, `127.0.10.4`.
      - Its credential is `/etc/cardea/credentials/openrouter` (`0600 root`).
      - The `opencode` worker runs `cardea.hosts.session_worker` with `CARDEA_HARNESS_KIND=opencode`, and refuses to run if its binary does not match the registry's pin.
   3. Switch `/etc/cardea/config.json` to `cardea/config.harnesses.json`, provision `harness:claude` and `harness:openrouter` for the platform and the supervisors that may use them, and restart.

   Checks:
   - `ss -ltnp | grep squid` also lists `127.0.10.4:3128` and the `claude-proxy` port `127.0.10.9:3128`. Neither `127.0.10.2` (`session`) nor `127.0.10.9` allows any host: `curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.10.2:3128 https://api.anthropic.com/` prints 403.
   - `curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.10.4:3128 https://openrouter.ai/` prints 200, and the same request for `https://api.anthropic.com/` prints 403.
   - `sha256sum /opt/cardea/opencode/opencode` matches the registry.
   - The kernel starts. On a mismatched pin it refuses with `harness_pin_mismatch`, and on a missing profile or worker with `worker_profile_not_installed` at the first admission.

8. Optional: `code.session` ([ADR-037](../../docs/decisions/037-coding-and-vcs-operations.md)), a coding agent that changes a repository in a scratch checkout and runs its gates. It has no repository-host credential and pushes nothing. Its gates may install dependencies from package registries (ADR-037 question 8, decided by the owner). The kit allows PyPI only; other registries are an opt-in. The strict option is no registry at all. The proxy allows a profile's registries to every process in the unit, the coding agent included, so it takes a profile and proxy without them plus a read-only, pre-provisioned cache. [`cardea/strict-cache/`](cardea/strict-cache/README.md) holds that set.
   1. Lay out the read-only inputs under `/opt/cardea-code` (owned by root, readable by `cardea-worker`):
      - `/opt/cardea-code/repos/<alias>.git`: a bare mirror of each allowed repository. Keep it current from outside the sandbox, for example with `git fetch` from a timer.
      - `/opt/cardea-code/cache/`: only for the strict option, the package caches the gates use offline (`uv`, wheels, `npm`).
      - `/opt/cardea-code/repositories.json`: `cardea/repositories.json`, the host's one repository registry (ADR-037). Each alias holds its read-only mirror `source`, its gates, its branch prefix and, for `vcs.*`, the repository host (`owner`, `name`, `api_url`, `git_url`). Install `cardea/cardea-kernel.service.d/repositories.conf` so the kernel reads it too; it refuses to start if an older package file disagrees with it. The drop-in also lists the mirrors in `ReadWritePaths`: the root helper runs inside the kernel unit, and it fetches into the mirrors after a push and when `env.try` misses a commit (they stay root-owned, so the kernel's own user still cannot write them). Without it those fetches fail with `mirror_read_only` and a fresh push waits for the timer.
      - `/opt/cardea-code/coding.json`: `cardea/cardea-coding.json`, edited for your harness. It sets `"dependencies": "registries"`. For the strict option, install all of `cardea/strict-cache/` instead: its coding file (`"dependencies": "cache"`), the profile network without `registries`, and the proxy lines without them. A coding file that disagrees with its profile is refused at each call with `dependencies_mismatch`. Repositories no longer go here; for one release a coding file that still lists them works, with a deprecation warning.
   2. The `coding` profile and the `code-session` worker are in `cardea/cardea-host-workers.json`.
      - The profile allows up to an hour of wall time and 4 GiB each of memory and scratch.
      - Its `output_kb` is sized for a 10 MiB change bundle.
      - Its proxy port `127.0.10.5` allows `api.anthropic.com` and the profile's `registries` (`pypi.org` and `files.pythonhosted.org`), the registries by CONNECT to port 443 only. A registry entry must be an exact hostname: the helper refuses IP addresses, wildcards and ports. To add one, such as `registry.npmjs.org`, add it to the profile's `registries` and to `coding_registries` in `cardea/squid-workers.conf`, then restart squid. The unit still reaches only the proxy's address, never 127.0.0.1.
      - Its credential is a Claude subscription token from `claude setup-token`, stored as `/etc/cardea/credentials/claude-code` (`0600 root`).
      - The worker binds `/opt/cardea`, which holds the Claude Code CLI pinned by the Agent SDK, and `/opt/cardea-code`.
   3. Install the operation: copy `packages/cardea-coding-ops/src/cardea_coding_ops/descriptors/code.session.json` into the kernel's `operations_dir`, and install `packages/cardea-coding-ops` into `/opt/cardea/apps/api/.venv`. Then provision `code.session` and each repository's `repo:<alias>` grant for the platform and the supervisors that may use them (`code.session` needs `repo:<alias>` for the repository it works on), and restart.

   Checks:
   - `curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.10.5:3128 https://api.anthropic.com/` prints 200, and so does `https://pypi.org/`; any other host prints 403.
   - `experiments/debian-acceptance/registry_egress.py` checks this, the proxy's rules against the profile, plain HTTP and other ports, and 127.0.0.1, and records evidence.
   - `experiments/code-session/debian.sh` runs one session on a fixture repository and records evidence (see its README).

9. Optional: the repository-host operations (`vcs.*`, [ADR-037](../../docs/decisions/037-coding-and-vcs-operations.md)), confined in the `vcs` profile.
   1. `cardea/cardea-host-workers.json` holds the `vcs` profile and one worker per operation:
      - the profile allows only `api.github.com` and `github.com`, through proxy port `127.0.10.6`;
      - `kernel_callback` lets the worker reach the content gate's loopback endpoint;
      - `input_kb` admits a 10 MiB change bundle as a staged, read-only input;
      - each worker runs `cardea.hosts.operation_worker` with the operation's handler, then its reconciler.
   2. The profile loads two named credentials, fine-grained personal access tokens for two accounts on the repository host (ADR-037 question 7 and the amendment of 2026-11-17). Every pull request an agent opens is authored by the first account, and the host refuses an author's approval of its own pull request, so approving needs the second:
      - `github-author`, for the team's bot account: repository access only to the registry's repositories; permissions Contents read and write, Pull requests read and write, Issues read and write and Metadata read; an expiry.
      - `github-reviewer`, for the reviewing account (for example the owner's): repository access to the one repository; permissions Pull requests read and write only; an expiry.

      Store them as root-only files, `/etc/cardea/credentials/github-author` and `/etc/cardea/credentials/github-reviewer` (`0600 root`). systemd loads both into each unit (`LoadCredential`). The worker picks one per call from the kernel-resolved caller, so no argument can choose it. The kernel never reads either, and agents never see them.
   3. Install `cardea/cardea-vcs.json` as `/opt/cardea-vcs/vcs.json` (root, `0644`) and set each token's `expires_on` to its expiry. From that day on, calls that would use it are refused with `credential_unavailable` and nothing is sent. Rotate each token before then: replace its file and update `expires_on`. The file holds no secret. As installed, every caller uses `github-author`, `APPROVE` is refused and `vcs.merge` is refused. To let a team's reviewers approve and its developers merge their own approved, green pull requests:
      - `"allow_approve": ["<group>.<reviewer pool>"]`;
      - `"pools": {"<group>.<reviewer pool>": "github-reviewer"}` under `credentials`;
      - `"merge": {"reviewer_login": "<the reviewing account's login>"}`;
      - grant `vcs.merge` (with `repo:<alias>`) to the developers' pool only.

      Repositories, their hosts and branch prefixes come from the registry `/opt/cardea-code/repositories.json`: each vcs worker binds it read-only and names it in `CARDEA_REPOSITORIES`.
   4. Install `packages/cardea-vcs-ops` into `/opt/cardea/apps/api/.venv`, copy its `descriptors/` into the kernel's `operations_dir`, and configure the content gate. Provision `vcs.*` and `repo:<alias>` for the supervisors that may use them, and restart.

   Checks:
   - `curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.10.6:3128 https://api.github.com/` prints 200, and `https://api.anthropic.com/` prints 403.
   - A supervisor's `vcs.check_repository` on each repository reports `ready: true`. Otherwise its `missing` list names the rule to add on the host. The default branch's ruleset must require one approving review and approval of the most recent push, and block force pushes and deletion. Keep update restrictions off the default branch, or `vcs.merge` is refused by the host.

10. Optional: throwaway test environments (`env.try`, [ADR-038](../../docs/decisions/038-throwaway-test-environments.md)), in the `try` profile. Reviewers and product-manager agents use it to run a commit's scenarios before accepting it.
   1. `cardea/cardea-host-workers.json` holds the `try` profile and the `env-try` worker.
      - The profile allows only `pypi.org`, `files.pythonhosted.org` and `github.com` (the repository host, for fetching a commit the mirror has not caught up with, without credentials), through proxy port `127.0.10.7`. It has no credential and a concurrency of 1.
      - It has 3 GiB of memory and 2 GiB of scratch, sized to run beside `coding` (4 GiB) on an 8 GB host. Scratch is a tmpfs charged to the unit's memory, so the helper refuses a profile whose `scratch_mb` exceeds its `memory_mb`.
      - The worker binds the registry, the repository mirrors and `/opt/cardea-try/toolchain` read-only.
   2. Add an `environment` catalog to each repository that offers `env.try` in `/opt/cardea-code/repositories.json`. The catalog holds the scenarios' fixed argv, time limits and artifact paths; see `cardea/repositories.json`.
   3. Build and pin the toolchain image as root, from a checkout of the same commit as `/opt/cardea`: `make try-toolchain`. Then install `cardea/cardea-try-toolchain.service` and `.timer` under `/etc/systemd/system/` and run `systemctl enable --now cardea-try-toolchain.timer` for the weekly refresh. A refresh changes the image digest, and so every run key.
   4. Install `packages/cardea-env-ops` into `/opt/cardea/apps/api/.venv` and copy its `descriptors/` into `operations_dir`. Provision `env.try` and `repo:<alias>` for the supervisors that may use it, and restart.

   Checks:
   - `curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.10.7:3128 https://pypi.org/` prints 200, and `https://example.com/` prints 403.
   - `sudo sh experiments/debian-acceptance/env_try.sh` passes (see its README).

11. Optional: workspace sessions that run the repository's own checks ([ADR-042](../../docs/decisions/042-trust-at-the-workspace-boundary.md)), in the `workspace` profile. A member with a workspace then runs lint, type check, tests and the UI preview in its own sandbox, and calls `env.try` only on the heads it pushes or merges. It needs a host with room for the larger unit (3 GiB, beside `coding` and `try`); a smaller host keeps the `session` profile and its members test through `env.try`.
   1. `apt install socat`. Do step 10 first: the workspace shell uses the toolchain image `try` pins (`/opt/cardea-try/toolchain`).
   2. `cardea/cardea-host-workers.json` holds the `workspace` profile and the `agent-workspace` worker.
      - The profile has the `workspace` network policy. Its unit has a private network namespace with only its own loopback, so its tests and preview can serve and connect there, and it reaches nothing else. The package registries (`registries`: `pypi.org`, `files.pythonhosted.org`) arrive through `relay`, a Unix socket the helper binds into the unit; the tool endpoint of the attempt arrives the same way. The model does too, through that endpoint: the profile has `"model": "proxy"` and no host of its own, so the kernel's model proxy ([ADR-043](../../docs/decisions/043-per-principal-credentials-and-model-proxy.md)) makes the calls, and `ANTHROPIC_BASE_URL` is the endpoint's address in the unit (`http://127.0.11.1:18211`).
      - 3 GiB of memory, 2 CPUs, 512 tasks, 2 GiB of scratch (a tmpfs, charged to the memory), one hour, a persistent cache for `uv` and `mypy` for each agent principal (`cache_per_agent`: `/var/lib/cardea-host/cache/workspace/<agent id>`, at most 3 GiB each, then it starts over; never shared between agents or with `try`, whose runs are the gate), and the same model credential as `session` (the subscription token the session keeps and the proxy passes through). Give a profile that is not `try`'s a cache name of its own; the helper refuses a workers file in which another profile names a per-agent profile's cache.
      - The worker binds the repository registry, the mirrors, `/opt/cardea-try/toolchain` and `/etc/ssl/certs` read-only; its shell has the toolchain image first on `PATH`, as `env.try` has.
   3. The relay: install `cardea/cardea-proxy-workspace.socket` and `.service` under `/etc/systemd/system/` and run `systemctl daemon-reload && systemctl enable --now cardea-proxy-workspace.socket`. The socket (`/run/cardea-proxy/workspace.sock`, root, group `cardea-worker`, `0660`) must equal the profile's `network.relay`, and the service's address the profile's `network.proxy`. `cardea/squid-workers.conf` already has the matching port (`127.0.10.8`) and rules; install it again if yours is older, and restart squid.
   4. The tool endpoint's sockets need nothing from you: the helper makes `/var/lib/cardea-host/.endpoints` (the kernel's own, `0700`, inside the spool the kernel unit already may write) at its first call, and the kernel creates one owner-only socket there per workspace attempt. The helper moves each into the job's own staging directory, which only root can write, checks it and hands it to the worker account; the unit binds it from there, so a path the kernel controls is never one the sandbox opens.
   5. The caches' own filesystem. An agent can fill its cache while a job runs, and a full disk under the kernel's store crash-loops the kernel, so the caches live on a filesystem of fixed size: a sparse ext4 image, mounted at `/var/lib/cardea-host/cache` by `cardea/var-lib-cardea\x2dhost-cache.mount` (a mount unit is named for its mount point). `teamsetup` makes the image (`setup.cache_size_gib`, 16 by default, so the most the caches can take from the disk; `setup.cache_image`, `/var/lib/cardea-host-cache.img`) and enables the unit. By hand: `truncate -s 16G /var/lib/cardea-host-cache.img.partial && mkfs.ext4 -q -F -m 0 /var/lib/cardea-host-cache.img.partial && mv /var/lib/cardea-host-cache.img.partial /var/lib/cardea-host-cache.img`, install the unit under `/etc/systemd/system/`, then `systemctl daemon-reload && systemctl enable --now 'var-lib-cardea\x2dhost-cache.mount'`. Any size must leave the disk room for the image to fill. The helper refuses a per-agent cache job (`cache_unavailable`) unless that mount is there, so a host with no mount never falls back to the shared disk; `"allow_shared_disk_cache": true` in `/etc/cardea-host.json` allows it, for a development host only. It also refuses a job once the filesystem is more than 90% used, after resetting that agent's own cache (`cache_full`), and removes per-agent caches unused for 30 days, a few at each start. A running kernel sees a mount made after it started.
   6. Name the profile for runs with a workspace. With a single `agent_session`, add `"workspace_profile": "workspace", "workspace_worker": "agent-workspace"` to it in `/etc/cardea/config.json`. With a harness registry, add `"workspace": {"profile": "workspace", "worker": "agent-workspace"}` to the entry's `confined`. Runs without a workspace keep their profile. The team kit does this when `workspace_roles` is set (see its README).

   Checks:
   - `printf 'CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n' | sudo -u cardea-worker socat - UNIX-CONNECT:/run/cardea-proxy/workspace.sock | head -1` prints `HTTP/1.1 200 Connection established`, and the same for `example.com:443` prints `403`.
   - On a disposable host, `experiments/workspace-boundary-fit/host-setup.sh` installs all of this from these files, and `CARDEA_CONFINED_DEBIAN=1 CARDEA_WORKSPACE_DEBIAN=1 pytest tests/hosts/test_confined_debian.py` (in `apps/api`, as the kernel's account; the script's header lists the steps) checks it: the unit's own loopback, no route to the host's, a `uv sync` through the proxy, `make test` and the preview.


## 5. Telos host

1. Run a SPIRE agent with `spire/agent-telos.conf` (replace `CARDEA_PRIVATE_IP`), using the second join token. Its socket must be at `/run/spire/agent.sock`.
2. Copy `telos/spiffe-helper.conf` and `cardea-ca.crt` next to the Telos compose file, then add the overlay:

```sh
docker compose -f docker-compose.yml -f docker-compose.cardea.yml up -d
```

3. Telos starts in **shadow** mode:
   - routines are mirrored to Cardea with `mail.preview` in place of email;
   - Telos still runs them itself;
   - each run's evidence is at `GET /v0.2/tasks/{id}/run`.

   Once shadow runs match, set `TELOS_CARDEA_MODE=live`. Cardea then sends the emails and Telos stops running mirrored routines.

## Checks after install

- `systemctl status cardea-kernel spire-server spire-agent`, and `free -m` while a routine runs.
- With confined workers: `systemctl list-units 'cardea-host-*'` shows one unit per running worker, and none after a run.
- From the Telos container: a request to `https://CARDEA_PRIVATE_IP:8443/v0.2/system` using the token file gets 200; without the token it gets 401.
- `GET /v0.2/triggers` lists `telos.<routine-id>` triggers within a minute of Telos starting.

## Unattended updates

`cardea/cardea-update.py` (with `cardea-update.service` and `cardea-update.timer`, every 10
minutes) deploys the newest `main` commit once every GitHub check on it has passed:

- **Hot** (team kit, role instructions, dashboard pages, operation workers, docs): check out,
  reinstall ops packages installed as copies, add new descriptors, worker profiles and
  workers, re-apply the team. No restart, no run cancelled. The kernel reads the helper's
  worker profiles again every minute, so a changed profile needs no restart either.
- **Restart** (kernel code and dependencies, operation descriptors): `teamkit.py drain`
  first (no new runs; the running ones finish), then the same steps, a kernel restart and
  `apply`, which admits again.
- **Owner approval**: a change to the host helper or to `deploy/small-host` (what runs as
  root) waits until the script is run with `--approve`.

It then checks the kernel, the helper and the team's status and goes back to the previous
commit if any check fails. Each run appends a JSON line to `/var/log/cardea-update.log`.

### Readiness check

`cardea/cardea-ready.py` tells whether the host actually works. Run it as root:

```sh
python3 -I /opt/cardea/deploy/small-host/cardea/cardea-ready.py --host /etc/cardea/team.host.json
```

It prints one line per check and exits 0 when all pass, 1 otherwise (`--json` for
machine output, `--allow-paused` to accept a paused team). It checks:

- the kernel's `GET /v0.2/readyz` (database, DBOS, host helper, repository mirrors, runs
  stuck on an expired lease, paused groups; see [operations](../../docs/operations.md#liveness-and-readiness)),
  asked as the team's supervisor through `teamkit.py ready`, run as `cardea-kernel`;
- that `squid` is active;
- each token named in `/opt/cardea-vcs/vcs.json` `credentials.tokens`, read from the file
  the `vcs` profile loads (`/etc/cardea/credentials/<name>`): not past `expires_on`,
  valid, able to read every registry repository `vcs.*` acts on, and holding what its
  pools need: `contents: write` for `default` and the tokens of pools outside
  `allow_approve` (they push), `pull_requests: write` for the tokens of pools in
  `allow_approve`. A classic token must hold the `repo` scope. A fine-grained token's
  permissions are not listed by the API, so each is probed with an empty-body `POST` to
  `git/refs` or `pulls`, which the host refuses with 403 without the permission and with
  422 (invalid body, nothing created) with it. The token is read in-process, sent only to
  the repository host and never printed.

After a deploy, `cardea-update.py` runs the same checks (loaded once, before the checkout
changes) for up to two minutes and rolls back if a check that passed before the deploy
still fails. A check that was already failing (a lapsed token, a stale mirror) is reported
by `cardea-ready.py` but does not roll a deploy back. `cardea-ready.py` lives under
`deploy/small-host`, so its own changes wait for `--approve`.

### Packages in config

A repository entry in `repositories.json` may declare `environment.packages`, a list of Debian packages its scenarios need on top of the toolchain's base (for example `["chromium", "fonts-liberation"]`). `cardea-update` builds the `env.try` toolchain from the union over all entries and pins it whenever the list changed (`try_toolchain.py ensure`), so no code edit or manual build is needed. A name missing from the suite fails the update with `package_unknown`. `chromium` and `fonts-liberation` are also installed on the host for `cardea-preview` in workspaces. The update also runs `uv sync` when `apps/api/pyproject.toml` or `uv.lock` changed, and checks that the kernel imports before `init`.

### Recipe: enable the UI loop for a repository

The UI loop lets developers and the UX designer edit in their own workspace, look at the page with `cardea-preview`, and record a `screenshots` run before review. It is configuration only; four settings:

1. Team host file (`team.host.json`): `"workspace_roles": ["dev", "ux"]`. Only `dev` and `ux` are accepted; any other role fails `render` with `workspace_roles: only dev, ux may have one`.
2. Team host file: add `screenshots` to `env_try.scenarios` (and to `pe_scenarios` if the PE should run it while reviewing), for example `"env_try": {"scenarios": ["try", "screenshots"], "merge_scenarios": ["try"]}`. `teamsetup` checks that every listed scenario exists in the repository entry's `environment.scenarios` and that the toolchain is pinned.
3. Repository entry in `repositories.json`: a `screenshots` scenario (`{"kind": "screenshots", "timeout_seconds": 300}`) and `environment.packages` with `["chromium", "fonts-liberation"]` (see Packages in config above; `cardea-update` rebuilds the toolchain when the list changes).
4. The repository root has a `cardea-preview.json` that declares its preview servers, routes and fixtures.

Then run `cardea-update` (or `render` for the team) and check that `teamsetup` reports no missing scenario. Nothing else needs a code change.
