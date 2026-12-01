# Run Sensei core in a container

Sensei's core gateway as a reproducible container (#46). This page explains the
image and its configuration. To set up your own deployment from nothing,
follow the runbook: [DEPLOY.md](DEPLOY.md). It covers scoped tokens and OIDC
(#50), the first run, memory, and operations. One container, one machine, one
owner.

## Build

From a clean checkout, at the repository root:

```
docker build -t sensei-core:$(git rev-parse --short HEAD) packages/core
```

- **Base image:** `python:3.12-slim-bookworm`, pinned by digest in the
  `Dockerfile`.
- **Dependencies:** they come from `pyproject.toml`, pinned by
  `container/constraints.txt`.
- **Build context:** `.dockerignore` lets in only `pyproject.toml`,
  `sensei_core/` and the constraints file. No virtualenv, cache, local state or
  secret can enter the image.
- **The running user:** `sensei` (uid 10001), not root. The package, its
  guardrail manifests (`tools.toml`, `models.toml`, `egress.toml`) and the UI
  are root-owned and read-only to that user.

## Configure

Everything is set through the environment at `docker run`. Nothing
configurable is baked into the image.

| Variable | Default in the image | Meaning |
|---|---|---|
| `SENSEI_GATEWAY_TOKEN` | none (required) | The owner token: every scope, no expiry, at least 16 characters. Without it the gateway won't start. Day to day, use scoped tokens (DEPLOY.md, step 6). |
| `SENSEI_OIDC_ISSUER`, `SENSEI_OIDC_AUDIENCE` | unset | Accept JWTs from your own OIDC issuer (DEPLOY.md, step 6). The issuer becomes an egress destination for OIDC only. |
| `SENSEI_HOME` | `/data` | Memory, run records, traces (the cost ledger), the egress log and the kill switch. Mount a volume here. |
| `SENSEI_BACKENDS` | `real` | `real`: Ollama for `local_private`, Kimi for `cheap_api`, a fake `frontier_api`. `fake`: a fake client on every route (smoke checks; the posture probe names them). |
| `SENSEI_KEY_SOURCE` | `env` | Where API keys come from. In the container this is the environment, read per call. On a Mac outside a container, the default is the Keychain. One or the other, never a fallback. |
| `KIMI_API_KEY` | none | The Moonshot key for `cheap_api`. Without it that route fails closed and the run stops. |
| `SENSEI_LOCAL_MODEL` | `models.toml`'s | The Ollama model for `local_private`. |
| `SENSEI_OLLAMA_URL` | unset | Where Ollama is (see below). |
| `SENSEI_GATEWAY_PORT` | `8765` | The port inside the container. |
| `SENSEI_GATEWAY_ALLOW_LAN` | `1` | Binds `0.0.0.0` inside the container, so the port can be published. |

**Keys arrive at run time only.** Pass them with `--env-file` from a file that
only you can read, or from your platform's secret store. Never use `--build-arg`
or a `Dockerfile` `ENV` for a key. The CI smoke check plants a canary secret
beside the build and in the build's environment, then checks that it isn't
anywhere in the image's filesystem or history, and that no key, token or secret
is set in the image's environment.

## Run

```
docker volume create sensei-data
docker run -d --name sensei-core --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -v sensei-data:/data \
  --env-file ~/.sensei-core.env \
  -e SENSEI_OLLAMA_URL=http://host.docker.internal:11434 \
  sensei-core:<version>
curl -s http://127.0.0.1:8765/health
```

**Publish the port on `127.0.0.1` only.** Anything wider exposes the gateway
to your network, protected only by its token.

The gateway prints its containment probe at startup, and serves it at
`GET /posture`. The egress check passes only after it sees the guard refuse an
unlisted destination without sending anything.

## The local model, and egress

**Egress enforcement stays on in the container,** and the allowlist is
unchanged. Kimi, Anthropic, Deepgram and ElevenLabs are reachable as before;
anything else is refused before a byte leaves, and logged.

**The problem:** `egress.toml` allows Ollama only on loopback
(`localhost:11434`). Inside a container, loopback is the container itself, not
the machine running Ollama. There are two supported ways round this, and
neither widens the allowlist silently.

- **Ollama on the host machine** (the usual Mac setup, with the GPU):
  - **Set** `SENSEI_OLLAMA_URL=http://host.docker.internal:11434`.
    `host.docker.internal` is Docker's name for the machine running the
    container. On Linux, add `--add-host=host.docker.internal:host-gateway`.
  - **What the policy accepts:** `egress.toml`'s `[local_model_hosts]`
    recognises this host as the local model server. It accepts it for the
    `ollama` backend only, over http on port 11434 only. No other backend gains
    it.
  - **What refuses to start:** any other value. A different host, scheme or
    port stops the gateway with an error ending "the allowlist is not widened".
  - **Where it's shown:** the posture probe names the configured server.
  - **Ollama's own setting:** on a Mac (Docker Desktop or Colima),
    `host.docker.internal` reaches the host's loopback, so Ollama's default
    `127.0.0.1:11434` works as it is. On Linux, `host-gateway` is the bridge
    address, so Ollama must also listen there, for example
    `OLLAMA_HOST=0.0.0.0`. Keep that port off the public internet with your
    firewall.
  - **Checked:** in the Colima container, `qwen3:14b` on the Mac answered a
    LOCAL_ONLY `/run` this way, and nothing reached the egress log.
- **Ollama in its own container:**
  - **Network:** run Sensei in Ollama's network namespace,
    `docker run --network container:<ollama container> ...`. Then `localhost`
    inside Sensei is Ollama's loopback.
  - **Settings:** no `SENSEI_OLLAMA_URL` and no policy change are needed. Don't
    use `-p` on the Sensei container; publish the port on the Ollama container.

Without either, `local_private` runs fail closed with "cannot reach Ollama",
and LOCAL_ONLY content is never sent anywhere else.

## Where the data lives

Everything Sensei writes is under `SENSEI_HOME` (`/data`) on the volume:
- `memory/`, the memory store;
- `runs/`;
- `traces/`, which is also the cost ledger;
- `briefs/`;
- `egress.jsonl`;
- `killed.json`, the kill switch.

The directory is owner-only (0700, uid 10001), and so are the files in it. A
new container on the same volume keeps them: the smoke check writes a memory
fact, removes the container, starts a new one, and checks the fact is recalled.

**Back up the volume** to back up Sensei, for example:

```
docker run --rm -v sensei-data:/data -v "$PWD":/backup busybox tar czf /backup/sensei-data.tgz -C /data .
```

The archive holds personal data. Keep it owner-only.

## Update to a new version

1. **Build the new version's image**, tagged with its commit. Run
   `bash packages/core/container/smoke.sh` against it; that's CI's check.
2. **Replace the container, keeping the volume:**

   ```
   docker rm -f sensei-core
   docker run -d --name sensei-core ... sensei-core:<new version>
   ```

3. **Check it:** `curl -s http://127.0.0.1:8765/health`, then
   `GET /posture` with your token.
4. **To roll back,** run the previous tag on the same volume.

Data formats haven't changed between versions so far. When one does, its
release notes will say so before you update.

## Not covered here

These are follow-ups:
- Bedrock and Azure backends (#48 has the qualification checklist);
- cloud keyless federation, which waits for a cloud account;
- orchestration (Compose, Kubernetes);
- TLS in front of the gateway;
- multi-user setups: a deployment is single-owner.

The public demo has its own image and Fly deployment (`packages/demo`).
