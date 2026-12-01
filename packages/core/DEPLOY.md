# Deploy Sensei for yourself: the second-user runbook

This runbook takes someone who isn't Sensei's author from nothing to their own running Sensei: a container on
their own machine, with their own keys and their own credentials. It's built on [CONTAINER.md](CONTAINER.md), which
explains the image and its configuration in more depth.

**One deployment, one owner.** A Sensei deployment serves one person. Everyone who can authenticate to it reaches
the same memory, runs and spend: there's no separation between users, and none is claimed. Scoped tokens limit what
a credential can do; they don't create separate tenants. Two people means two deployments.

**Time:** about 15 minutes, most of it the first build. **Cost:** $0 until you use an API route with your own key.

## 1. Prerequisites

Check you have:
- **Docker,** working: `docker info` prints a server version. On a Mac, Docker Desktop or Colima
  (`brew install colima docker && colima start`) both work.
- **git** and **curl**, and **python3** (only to generate a token below).
- **Optional, for the local model:** [Ollama](https://ollama.com) on this machine, with the router's local model
  pulled: `ollama pull qwen3:8b`. Without it, runs that must stay on the machine (`LOCAL_ONLY`) fail closed.
- **Optional, for the API route:** your own Moonshot (Kimi) API key. Without it, `API_OK` runs fail closed with
  "Kimi API key not found". Nothing falls back to another provider.

## 2. Get the code and build the image

```
git clone https://github.com/Kumar4779/sensei.git
cd sensei
docker build -t sensei-core:$(git rev-parse --short HEAD) packages/core
docker tag sensei-core:$(git rev-parse --short HEAD) sensei-core:current
```

The build uses only the repository: no local files, keys or settings go into the image. The first build takes a few minutes. A
"legacy builder is deprecated" notice (Colima without buildx) is harmless.

## 3. Your environment file

Your settings and secrets live in one file that only you can read. It's passed to the container when it starts,
and never baked into the image.

```
python3 -c 'import secrets; print("SENSEI_GATEWAY_TOKEN=" + secrets.token_hex(32))' > ~/.sensei-core.env
chmod 600 ~/.sensei-core.env
```

Then add your own settings to it with an editor. Comments go on their own lines, never after a value: Docker
reads everything after `=` as the value.

```
# The local model: Ollama on this machine, as the container sees it.
SENSEI_OLLAMA_URL=http://host.docker.internal:11434
# Your own Moonshot key, if you have one. Leave the line out if you don't.
KIMI_API_KEY=<your key>
```

**Your `SENSEI_GATEWAY_TOKEN` is the owner token.** It holds every scope and doesn't expire. Keep it for setup and
emergencies, and use scoped tokens (step 6) day to day. To change it, edit the file and restart the container
(step 9).

## 4. Start Sensei

```
docker volume create sensei-data
docker run -d --name sensei-core --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -v sensei-data:/data \
  --add-host=host.docker.internal:host-gateway \
  --env-file ~/.sensei-core.env \
  sensei-core:current
```

- **`-p 127.0.0.1:8765:8765`** publishes the gateway on this machine only. Don't widen it.
- **`-v sensei-data:/data`** is where everything Sensei keeps lives (step 10).
- **`--add-host=...`** lets the container reach Ollama on this machine. It's harmless where it isn't needed.

## 5. Check it's up

```
curl -s http://127.0.0.1:8765/health
docker logs sensei-core 2>&1 | head -20
```

`/health` answers `{"status":"ok","killed":false}`. The log shows the posture probe, one line per check:
- **`PASS`:** `manifests`, `egress` (it names your local model server), `kill_state`, `trace_store`,
  `memory_store` and `token`.
- **`SKIP`:** `run_store`, `brief_store` and `egress_log`, until something creates them.
- **`WARN`:** `ground_truth`, because the eval tasks aren't in the image. That's expected.
- **A `FAIL` on `token`:** `SENSEI_GATEWAY_TOKEN` is missing or shorter than 16 characters.

**The `SENSEI_GATEWAY_ALLOW_LAN=1` warning** says the gateway is "reachable from every device on this network".
Inside the container that refers only to the container's own network. What limits access is how the port is
published, and `-p 127.0.0.1:8765:8765` keeps it on this machine.

Load your owner token into this shell for the steps below. This reads the file rather than printing it:

```
set -a; . ~/.sensei-core.env; set +a
```

## 6. Your first scoped token

Issue a token for daily use. It's printed once, and Sensei keeps only its hash:

```
docker exec sensei-core python -m sensei_core.tokens issue --name daily --scopes run,memory-read,memory-write --expires-in 30d
```

Copy the `sst_...` value from the last line into your password manager, and into this shell:

```
export SENSEI_TOKEN=<the sst_... value>
```

| Scope | Lets a token |
|---|---|
| `run` | start runs (`/run`, `/brief/run`, resume) and read their results and costs |
| `memory-read` | read memory (`/memory/beliefs`, `/memory/pending`) |
| `memory-write` | confirm and delete memory, and keep facts from a run |
| `admin` | read the posture, revive after a kill, and issue, list and revoke tokens |

- **Kill:** any valid token can engage the kill switch.
- **Memory in a run:** a run only uses memory for a token holding both `memory-read` and `memory-write`.
- **Refusals:** a request outside a token's scope gets `403` and is logged in the trace.
- **Expiry:** at most a year (`365d`).

**Or use your own OIDC issuer** instead of, or as well as, scoped tokens. Add these to your environment file and
restart (step 9):

```
# Your issuer, exactly as it appears in your tokens' "iss" claim.
SENSEI_OIDC_ISSUER=https://<your issuer>
# The audience your issuer puts in "aud" for Sensei.
SENSEI_OIDC_AUDIENCE=<your audience>
```

- **What your issuer must provide:** scopes as values of the `scope` claim, written `sensei:run`,
  `sensei:memory-read` and so on. Set `SENSEI_OIDC_SCOPES_CLAIM` if they're in another claim, such as `scp` or
  `roles`.
- **Where the keys come from:** the gateway fetches the issuer's public keys from its discovery document. If they
  live on another origin, set `SENSEI_OIDC_JWKS_URL`.
- **Egress:** both origins become egress destinations for OIDC only, and every fetch is logged.
- **Sending a token:** send it as `Authorization: Bearer <jwt>`.

## 7. Your first run

```
curl -s -X POST http://127.0.0.1:8765/run -H "X-Sensei-Token: $SENSEI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"prompt": "Say hello in five words.", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}'
```

A `LOCAL_ONLY` run goes to the local model, and costs nothing. The reply names the route (`local_private`) and
model. If Ollama isn't reachable, the run fails closed with "cannot reach Ollama": check step 1.

An `API_OK` run goes to Kimi with your key, and spends money: set `"sensitivity_class": "API_OK"`. Without a key it
fails closed with "Kimi API key not found in the environment (KIMI_API_KEY, ...)": add the key to your environment
file and restart (step 9).

## 8. Check memory

Keep a fact, then ask about it:

```
curl -s -X POST http://127.0.0.1:8765/run -H "X-Sensei-Token: $SENSEI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"prompt": "My favourite tea is genmaicha.", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple", "remember": ["My favourite tea is genmaicha"]}'
curl -s http://127.0.0.1:8765/memory/beliefs -H "X-Sensei-Token: $SENSEI_TOKEN"
curl -s -X POST http://127.0.0.1:8765/run -H "X-Sensei-Token: $SENSEI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"prompt": "What is my favourite tea?", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}'
```

- **What to expect:** `remember` is what's kept, not the prompt. `/memory/beliefs` lists the fact with its id, and
  the second run's answer uses it.
- **Local only:** memory only ever goes into `LOCAL_ONLY` runs, so it never leaves this machine.
- **Deleting a fact:** `curl -s -X DELETE http://127.0.0.1:8765/memory/<id> -H "X-Sensei-Token: $SENSEI_TOKEN"`.
  It's gone from later runs.

## 9. Operations

**Spend caps.** API spend is capped per day and per month in the image's `models.toml`; the shipped daily cap is
$1.00.
- **Changing it:** it's a pinned guardrail, so you can't change it from outside the image. Edit
  `packages/core/sensei_core/models.toml`, rebuild (step 2) and update (below).
- **Today's spend:** `curl -s http://127.0.0.1:8765/costs/today -H "X-Sensei-Token: $SENSEI_TOKEN"`.
- **At the cap:** a run that would cross it is refused before it's sent (`402`).

**Kill switch.** It stops new runs at once, and survives restarts:

```
curl -s -X POST http://127.0.0.1:8765/kill -H "X-Sensei-Token: $SENSEI_TOKEN"
curl -s -X POST http://127.0.0.1:8765/revive -H "X-Sensei-Token: $SENSEI_GATEWAY_TOKEN"
```

Reviving needs `admin`: the owner token, or an admin scoped token.

**Tokens.** List and revoke them; a revoked token is refused on its next request:

```
docker exec sensei-core python -m sensei_core.tokens list
docker exec sensei-core python -m sensei_core.tokens revoke <id>
```

The same is available over HTTP with an admin credential: `GET /tokens`, `POST /tokens`, `DELETE /tokens/<id>`.
To replace the owner token, edit your environment file, then restart.

**Restart** (after changing the environment file):

```
docker rm -f sensei-core
```

Then run step 4's `docker run` again. The volume keeps everything.

**Update to a new version:**

```
git pull
docker build -t sensei-core:$(git rev-parse --short HEAD) packages/core
docker tag sensei-core:$(git rev-parse --short HEAD) sensei-core:current
docker rm -f sensei-core
```

Then run step 4's `docker run` again, and check step 5. To roll back, tag the previous version as `current` and do
the same.

## 10. Back up your data

Everything Sensei keeps is on the `sensei-data` volume:
- memory;
- run records;
- traces, which are also the cost ledger;
- the egress log;
- the kill switch;
- the scoped tokens' hashes.

Back it up from a folder under your home directory. On a Mac, Docker Desktop and Colima share only some host
folders with the container, your home directory among them. Elsewhere, the archive is written inside Docker's VM,
not on your disk, and the next command says so with "No such file or directory".

```
mkdir -p ~/sensei-backups && cd ~/sensei-backups
docker run --rm -v sensei-data:/data -v "$PWD":/backup busybox tar czf /backup/sensei-data.tgz -C /data .
chmod 600 sensei-data.tgz && ls -l sensei-data.tgz
```

The archive holds personal data, so keep it as private as the machine.

To restore, stop Sensei, empty the volume by recreating it, restore, and start again (step 4's `docker run`):

```
cd ~/sensei-backups
docker rm -f sensei-core
docker volume rm sensei-data && docker volume create sensei-data
docker run --rm -v sensei-data:/data -v "$PWD":/backup busybox tar xzf /backup/sensei-data.tgz -C /data
```

Ownership and modes are restored with the files: everything belongs to uid 10001 and stays owner-only.

## Not here yet

- **Cloud keyless federation.** That means running on AWS or Azure with workload identity instead of long-lived
  keys. It waits for a cloud account: none exists for this project (#48), so nothing is built for it.
- **Several users in one deployment.** It's single-owner, as above.
- **TLS and remote access.** Publish on 127.0.0.1 only. A tunnel or reverse proxy with TLS is your own setup.
