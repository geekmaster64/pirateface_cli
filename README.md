# Pirate Face CLI

Downloads HF models over BitTorrent from [Pirate Face](https://pirateface.co) seeders.

## Community Contributors

<p align="center">
  <a href="https://github.com/ZeroPointSynergy"><img src="https://github.com/ZeroPointSynergy.png" width="48" height="48" alt="ZeroPointSynergy"></a>
  <a href="https://github.com/dmitryrn"><img src="https://github.com/dmitryrn.png" width="48" height="48" alt="dmitryrn"></a>
  <a href="https://github.com/AndriiZvorygin"><img src="https://github.com/AndriiZvorygin.png" width="48" height="48" alt="AndriiZvorygin"></a>
  <a href="https://github.com/chloecaffeinexo"><img src="https://github.com/chloecaffeinexo.png" width="48" height="48" alt="chloecaffeinexo"></a>
  <a href="https://github.com/Ashwin-Iyer1"><img src="https://github.com/Ashwin-Iyer1.png" width="48" height="48" alt="Ashwin-Iyer1"></a>
  <a href="https://github.com/gl00mt1t4n"><img src="https://github.com/gl00mt1t4n.png" width="48" height="48" alt="gl00mt1t4n"></a>
  <a href="https://github.com/KarlaS99"><img src="https://github.com/KarlaS99.png" width="48" height="48" alt="KarlaS99"></a>
  <a href="https://github.com/nealrauhauser"><img src="https://github.com/nealrauhauser.png" width="48" height="48" alt="nealrauhauser"></a>
  <a href="https://github.com/nfriedly"><img src="https://github.com/nfriedly.png" width="48" height="48" alt="nfriedly"></a>
  <a href="https://github.com/omi-key"><img src="https://github.com/omi-key.png" width="48" height="48" alt="omi-key"></a>
  <a href="https://github.com/petalas"><img src="https://github.com/petalas.png" width="48" height="48" alt="petalas"></a>
  <a href="https://github.com/RIPPERONInCHEEZ"><img src="https://github.com/RIPPERONInCHEEZ.png" width="48" height="48" alt="RIPPERONInCHEEZ"></a>
  <a href="https://github.com/vincentkoc"><img src="https://github.com/vincentkoc.png" width="48" height="48" alt="vincentkoc"></a>
  <a href="https://github.com/visorcraft"><img src="https://github.com/visorcraft.png" width="48" height="48" alt="visorcraft"></a>
  <a href="https://github.com/yuvadm"><img src="https://github.com/yuvadm.png" width="48" height="48" alt="yuvadm"></a>
</p>

## Install

```sh
uv tool install pirateface && pf status
```

On Windows, `libtorrent` needs the [Microsoft Visual C++ Redistributable (x64)](https://aka.ms/vs/17/release/vc_redist.x64.exe).

For the Hugging Face hook (transformers, diffusers, `hf download` pulling from the swarm), install into the environment where you run those tools:

```sh
uv add pirateface        # or: uv pip install pirateface
```

Or without installing: `uv run -p 3.13 --with pirateface python your_script.py`. Needs Python 3.12 or 3.13. With `uvx`, pass `-p 3.13`.

Anything that downloads through HF (transformers, diffusers, `hf download`) now pulls from the swarm. Files are checked against Hugging Face's SHA-256 before they are trusted; offline, with the cached index, the same bytes are checked against the torrent's own piece hashes. If a model isn't on Pirate Face or a peer stalls, that file comes from Hugging Face as usual. Set `PF_HF_FIRST=1` to reverse the order: Hugging Face first, swarm only when it fails.

## Commands

```sh
pf download org/model      # download into the Hugging Face cache (--local-dir DIR for a folder)
                            # (--accept-terms TERMS_ID if the listing is terms-gated)
pf download magnet|infohash  # raw target: the magnet's own trackers and web seeds (bare infohash: DHT only)
pf download org/model --file config.json  # one file only, repeatable (--no-upload, --no-dht, --max-download-rate 20)
pf seed org/model [FOLDER] # seed a model, submitting it after seeding if Pirate Face doesn't list it
                            # (--accept-terms TERMS_ID if the listing is terms-gated)
pf seed magnet|infohash FOLDER # raw target: magnet trackers/web seeds / bare infohash DHT only; FOLDER required, no submit
pf seed --hf-cache          # every complete model in the Hugging Face cache, asking per model
pf seed --from-cache        # seed already-listed torrents from cached files (qBittorrent)
pf seed --comfyui DIR       # also hash ComfyUI weight files, matched by content hash (implies --from-cache)
pf seed --upgrade [repo]    # relist v1 torrents as hybrid v1+v2 (per-file swarms); or switch to replacements
pf seed --dual-seed [repo]  # hardlink and add the v1.1 twin alongside Packing 1.0 (--dry-run to preview)
pf seed --update-trackers   # add your seeding tracker to torrents already seeding
pf seed --per-file          # one swarm per shared file (1 MiB+), on by default (--no-per-file to turn off)
pf seed --budget 200G       # download and seed the most-needed model files, in a dedicated folder
                            # (pf smart-seed --budget 200G is the same command)
                            # a saved account key is announced on its own tracker; seeding points count that
                            # (--client qbittorrent runs the torrents in qBittorrent, which keeps seeding after pf stops)
pf seed --build             # only build queued models and submit them; run it again to add a worker
pf seed --budget 200G --build  # also build queued models, submit them under your account, and seed them
pf submit --repo org/model FOLDER  # package and submit a folder (--dry-run to preview; still writes the output folder)
                                   # stops if a file may hold a private key (--include-key-files packs it)
pf work                    # deprecated: use pf seed --build; still works for --once, --drain, --status, --allowance, --log-json
pf work --seed --budget 500G  # deprecated: use pf seed --budget 500G --build; also keep what it builds and seed it
pf work --hashing-threads 3  # deprecated: use pf seed --build --hashing-threads 3; stream and hash up to three files at once
pf restore PATH            # upload .torrent files to fix a listing whose magnet stalls (prompts first; -y skips the prompt)
pf index [--sync]          # the cached magnet index: what it holds, and mirror the newest build
pf find-model FILE         # which listed models hold this file (sha256)
pf keep publish|resolve    # a model's magnet on the DHT, found by its repo id
pf origin <path...>        # where local files came from (--index for a trust-index.jsonl.gz offline)
pf dedupe                  # duplicate Hugging Face cache blobs (--apply to hardlink, default dry run)
pf status                  # local hook settings, site reachability, cache usage and index state (--json)
```

After the first successful `pf download` or magnet seed on a machine, one line asks for a star. Set `PF_NO_STAR_HINT=1` or `PF_QUIET=1` to suppress it.

`pf work` is deprecated in favor of `pf seed --build` (or `pf seed --budget SIZE --build` to also keep and seed what it builds). It still works for now, including `--once`, `--drain`, `--status`, `--allowance` and `--log-json`.

`pf work` streams queued models from Hugging Face into memory and builds their torrents without saving model bytes to disk. By default it processes one file at a time, saving completed pieces and the unfinished file's SHA-256 state every few seconds. Without the native hasher it saves progress at file boundaries. A job whose file list would make a `.torrent` over the 3 MB upload limit is given back before any file is hashed.

Files are read from Xet, Hugging Face's storage, with its own client `hf_xet`. The plain download link is used when a file is not in Xet, when `hf_xet` is missing or older than 1.7, when `HF_HUB_DISABLE_XET=1` is set, and when Xet sends nothing for a minute, which also happens on connections below about 1 MB/s. A file that makes no progress for three minutes on either route is tried again later. `--max-download-rate` holds on average: `hf_xet` can fetch up to about 64 MB per connection ahead of it.

Run `pf work --drain --name box-1` in another terminal to stop a local worker after its current job. Omit `--name` for the unnamed worker. Both commands must share the checkpoint directory. A claim already in flight can finish, and the worker retries a saved lease before exiting. An idle worker exits without asking for another job. A restart ignores earlier drain requests. Use Ctrl-C to interrupt immediately.

Use `pf work --hashing-threads N` (1–256, default 1) to download and hash up to N files of a model concurrently. All streams share one lease and one `--max-download-rate` budget. This helps with sharded models. A single large file still uses one stream. Parallel jobs checkpoint completed files in torrent order. After an interruption, files beyond that saved prefix are read again. If the checkpoint already contains a partial file, the worker finishes that job sequentially to preserve the saved pieces.

An interrupted run resumes its private checkpoint while the lease is active. A new lease for the same revision and files can reuse it. The worker discards an invalid checkpoint and rebuilds from scratch. `pf work --clear-progress` discards the saved hashes while keeping the lease. `--name` keeps concurrent workers' checkpoints apart.

The worker keeps sending renewal requests during submission and retry delays. If the lease expires before Pirate Face confirms the result, the worker checks the public catalogue for an approved torrent matching the infohash, repository and revision. A match confirms availability. Only Pirate Face can confirm who got credit. If the lookup is inconclusive, the worker keeps the hashes for a matching lease. Starting a different job replaces that checkpoint.

As each held torrent finishes its check, `pf smart-seed` saves resume data for it, and again when it stops cleanly. The data is kept only while every file still has the size and modification time it had when the check began, and can be opened. The next start re-adds those torrents without reading the files again. A kill keeps whatever was saved for torrents whose check had already finished. The same goes for the per-file torrents it seeds. Any other torrent is checked as before. During that check, disk activity can be high even if nothing is uploading. On a large seed directory, allow the check to finish before treating the lack of uploads as a stall.

Run `pf <command> --help` for every flag.

### Monitor a worker

```bash
pf work --name box-1 --log-json   # write JSON events to stdout and human messages to stderr
pf work --status                  # run in another terminal to see local workers
pf work --status --name box-1 --json
```

`--status` reads the local checkpoint directory without an account key or network access. Use `--name` to select one worker. A stopped worker keeps its last snapshot.

`--status --json` prints `{"schema": 1, "lanes": [...]}`. Each item describes one worker. The `active` field tells you whether that run still holds its lock. `--log-json` writes one event per line to stdout, with `"schema": 1` on every event. Human output goes to stderr. Both formats omit account keys, lease IDs and server messages.

Status rows and events share these fields:

| Field | Meaning |
|---|---|
| `name`, `repo` | Worker name or `null` for the unnamed worker, and the current repository or `null`. |
| `phase` | `starting`, `polling` for a job, `resuming` a lease, `verifying` visibility, `hashing`, `submitting`, `idle`, `retrying`, `listed`, `pending` review, `refused`, `unconfirmed` or `failed`. |
| `updated_at` | Unix time in seconds. Workers report each phase change and update progress about every ten seconds while hashing. |
| `bytes_done`, `bytes_total` | Bytes processed, including reused hashes, and job size in bytes. Both start at zero. |
| `retries`, `retry_seconds` | Retry count since the last idle, listed or pending result, and the scheduled wait or `null`. Ordinary failure delays vary by up to 25%. |
| `error`, `http_status` | `lease_held`, `oversize`, `unreachable`, `work_failed` or `null`. The HTTP status is `null` when unavailable or `0` for a reported connection failure. |
| `last_result`, `last_repo` | Most recent `listed`, `pending`, `refused` or `unconfirmed` result and its repository. Both start as `null`. |

`refused` means the site rejected the submission. `http_status` gives the response code, for example `422`. `unconfirmed` means the worker could not determine the outcome, as can happen after a lease expires.

With `--once`, errors that normally trigger `retrying` end the run as `failed`. The `error` and `http_status` stay the same and `retry_seconds` is `null`.

## Seeding what you build

`pf work --seed --budget 500G` keeps the files of each model it builds and seeds them while the next one is built. They go into the Smart Seeding directory (`--dir PATH` to choose it). To seed them again, restart the command, or stop it and run `pf smart-seed` on the same `--dir`.

- `--budget` covers everything in the directory, including unfinished files. A model that does not fit is still built and submitted, but not kept.
- Models built here are never removed, because yours may be the only copy. To free space, stop the command and delete a model's folder.
- Do not run pf 0.3.7 or older on the same directory: it ignores the lock that keeps two commands from using it at once.

`pf seed --budget 200G --build` does both jobs in one command: it downloads what the plan names, and between two plan checks it builds queued models, one at a time, and keeps them while there is room. It needs your Pirate Face key and submits under your account.

- Kept models take at most a quarter of `--budget`. Models that fit in what is left come first. When none is queued, or there is no room, it builds and submits bigger ones without keeping them: their files are never written to disk.
- Nothing that was downloaded is deleted to make room for a build. New downloads leave the rest of the share free, until no model was kept for two hours.
- A build is never interrupted for a plan check, so new downloads wait until it is finished. Seeding goes on. `--max-size GiB` limits how big a model it takes (default: the server's 500 GiB cap, 0 for any size).
- `pf seed --build` without a budget only builds and submits: it downloads nothing, keeps nothing it builds, and goes on seeding the files already in the directory. `--budget 0 --build` is the same.
- To add a build-only worker on the same computer, run `pf seed --build` again. When the default directory is in use, the worker takes the first free name from `builder-2` up, with its own small folder beside the default one, such as `fleet-builder-2`. After a restart, it continues the job that a killed worker left under that name.
- `--name b` picks the name yourself. The folder is then `fleet-b`, and the same name cannot run twice.
- Start a node with a budget before the build-only workers: the first one to start takes the default directory.
- A second node with a budget needs its own `--dir PATH`, because it uses that much more disk space.
- `--hashing-threads N` (or `PF_HASHING_THREADS`) and `--connections N` apply to these builds. The defaults are one file at a time and 4 connections to Xet. Connections can be 1 to 8; the plain download link always uses one. A single large file still uses one hashing thread.
- Without `--build` nothing is built, and models built earlier stay and are seeded.
- The startup line names the worker. `pf work --drain --name NAME` stops its builds and leaves the seeding running.

## What Smart Seeding is doing

In a terminal, `pf seed --budget` keeps three rows at the bottom: `seeding` says what others can get from you, `up` how fast bytes leave and how many leechers take them right now, `down` how fast you download, or when pf looks for new files again. The models being pulled are named below them. Without a terminal it prints one line every 10 minutes on stderr. When it stops, it says how long it ran, how much it sent and to how many leechers. Two leechers behind one address count as one. `PF_QUIET=1` turns this off. With `--build` you get the plain lines; with `--client qbittorrent`, qBittorrent shows its transfers itself.

## Live Smart Seeding statistics

Pass `--stats-dir` to `pf seed --budget` or `pf smart-seed` to get a local JSON snapshot every two seconds. Choose a private directory outside the seed directory.

```sh
pf seed --budget 200G --stats-dir ~/.cache/pirateface/stats
# In another terminal, use the filename printed at startup:
jq 'del(.torrents)' ~/.cache/pirateface/stats/smart-seed-12345.json
```

The CLI replaces `smart-seed-PID.json` atomically with owner-only permissions and removes it on normal exit. Check `pid` and `updated_at` before using a snapshot left by a crash. Timestamps are Unix seconds.

Schema 1 reports `upload_Bps` and `download_Bps` in payload bytes per second, `peers` as connected peers summed across torrents, and `uploaded_bytes` and `downloaded_bytes` for this run. `ratio` is uploaded divided by downloaded, or `null` before the first download. `torrents` lists the same rates, peers and byte counters for each open infohash. Totals retain the last sample of removed torrents. Traffic between the last sample and removal can be missed.

`phase` shows what the planner is doing. Uploads can continue while it waits. `next_plan_at` is the scheduled wake time or `null` during processing. `budget_skips`, `failures` and `stalls` count skipped files, failed fetches and timed-out fetches for the current or most recent plan. Snapshots contain infohashes, so keep them private.

## Run it as a service

`pf smart-seed` and `pf seed --build` keep running until stopped. User units in [`systemd/`](systemd/) start them at login, restart them after a crash, and, with `loginctl enable-linger`, keep them running across reboots without a login session. No root needed. See [`docs/systemd.md`](docs/systemd.md).

## When a torrent is behind the listing

A `.torrent` can be older than the revision Pirate Face lists. `pf download` and `pf seed` compare the two and print a `stale` line naming the listed revision and the files that differ. It is a warning only: a downloaded file that doesn't match Hugging Face's fingerprint still comes from Hugging Face.

## When Pirate Face is down

The site's magnet index lists every model's magnet as a weekly torrent, mirrored into `$PF_CACHE/index/shards/`. When Pirate Face cannot be reached, a listed model in that copy still downloads: checked against the Hugging Face fingerprint first, and when Hugging Face cannot answer, against the torrent's own piece hashes via the infohash the shard commits to.

```sh
pf index          # the build this copy holds, how many models, whether the site has a newer one
pf index --sync   # mirror the build the site names, replacing copies the build has changed
pf index --add    # add every magnet in the index to qBittorrent, your seeding tracker on new ones
```

## Keeping a model findable

`pf keep` stores a pointer from a repo id to a torrent on the BitTorrent DHT (BEP 44), under a key anyone can derive from the id. When a model leaves Hugging Face and is no longer listed, whoever still holds a copy can publish its magnet, and anyone who knows the repo id can find it. The pointer itself is DHT-only; `resolve` also asks Pirate Face first for the witness record it holds for the id.

```sh
pf keep publish FILE.torrent --repo org/model   # add it to the pointer, refresh every 30 min until Ctrl-C
pf keep resolve org/model                       # the magnets the pointer holds
pf keep resolve org/model --files               # with each witnessed file's sha256
```

A pointer keeps up to 4 torrents, newest first; publishing keeps what others published. Anyone can write it, so it is a way to find a torrent, not proof of where it came from: your torrent client checks every piece against the infohash it names. Keep the files seeded (for example `pf seed <magnet> FOLDER`), or the pointer leads nowhere. `resolve` first prints the witness record Pirate Face holds for the id, if any (the revision, file count and size it saw on Hugging Face), then the pointer and the commands to download, seed and republish it.

## Settings

| Variable | |
|---|---|
| `PIRATEFACE_KEY` | Account key (otherwise asked once and saved) |
| `QBT_URL`, `QBT_USER`, `QBT_PASS` | qBittorrent Web UI (default `http://localhost:8080`) |
| `OLLAMA_MODELS` | Ollama model store root (default: the detected Ollama model directory) |
| `TR_HOST`, `TR_AUTH` | Transmission RPC (default `localhost:9091`), `user:pass` |
| `SPILL_SOCKET` | [spill](https://spill.rs) control socket (default: platform user socket; requires spill >= 0.8.4) |
| `HF_TOKEN` | Hugging Face access token for gated repos (read from the environment only). Every `pf work` stream uses it for requests to the configured Hub endpoint; this does not change Pirate Face lease limits. |
| `PF_DISABLE` | Set to `1` to turn the download hook off |
| `PF_HF_FIRST` | `1` = download from Hugging Face first, swarm only when it fails |
| `PF_NO_BLOCK_PROOFS` | `1` = `pf work`, `submit` and `seed` submit without block proofs (default: they prove random 16 KiB blocks against the torrent's v2 hashes) |
| `PF_LISTEN` | libtorrent listen interfaces (default `0.0.0.0:0,[::]:0`; `127.0.0.1:0,[::1]:0` when `PF_NO_INCOMING` is set). Always wins over `PF_NO_INCOMING`. Set a fixed port here (for example `0.0.0.0:6881,[::]:6881`) to accept incoming connections |
| `PF_NO_INCOMING` | `1` = bind localhost only (`127.0.0.1:0,[::1]:0`); explicit `PF_LISTEN` overrides it |
| `PF_CACHE` | cache directory (default `~/.cache/pirateface`); index shards live here |
| `PIRATEFACE_SEEDS` | folder for seeded models and links (default `~/pirateface-seeds`) |
| `PF_API` | site API base (default `https://pirateface.co`) |
| `PF_API_BASE` | trust lookup base for `pf origin` (falls back to `PF_API`) |
| `PF_NO_RESCUE` | `1` = don't send the rescue request for a missing model |
| `PF_DEBUG` | `1` = verbose libtorrent alerts and debug output |
| `PF_NO_UPLOAD` | `1` = cap swarm uploads at 1 byte/s, not zero; cannot be combined with `PF_MAX_UPLOAD_RATE` |
| `PF_MAX_UPLOAD_RATE` | decimal MB/s cap on swarm uploads, e.g. `5` for 5 MB/s (same range and validation as `--max-upload-rate`; invalid values are rejected at startup) |
| `PF_NO_DHT` | `1` = disable DHT and peer exchange (PEX); trackers and web seeds remain available. The DHT announces infohashes to the public distributed hash table; LSD is also disabled |
| `PF_HASHING_THREADS` | files hashed in parallel while building a torrent (1-256; `--hashing-threads` overrides) |
| `PF_METADATA_TIMEOUT` | seconds to wait for a torrent's file list (default 30) |
| `PF_STALL_TIMEOUT` | seconds of no progress before a download gives up (default 60) |
| `PF_ONLY_STALL_TIMEOUT` | the stall budget when the swarm is the only path (default 600) |

The libtorrent session listens on `0.0.0.0:0,[::]:0` by default (change via `PF_LISTEN`; bind loopback only via `PF_NO_INCOMING`), uses DHT peer discovery (LSD is disabled), and uploads without a cap. UPnP and NAT-PMP port mapping are both disabled, so no router port is opened automatically. To accept incoming connections, set a fixed port in `PF_LISTEN` (for example `0.0.0.0:6881,[::]:6881`) and forward that port on your router yourself. With a saved account key, Smart Seeding announces to every tracker in every tier, so the account's seeding tracker beside the public ones is contacted. A key changed during a run takes effect after a restart.

These settings also apply in Hugging Face hook mode, where no CLI flags are parsed: `PF_NO_UPLOAD`, `PF_MAX_UPLOAD_RATE` and `PF_NO_DHT` become the session's defaults, and explicit `pf download` flags still override them. In hook mode the fetched torrent stays open (and seeding) for the life of the Python process with uploads governed by these caps, so a long-running process such as a training run uploads at no limit unless you set one.

## Development

```sh
uv run pytest  # all tests, in parallel
uv run python -m unittest tests.work.test_seed  # one module, class or test
uv run --group dev ruff check
```

## Contributing

- One change per PR, small enough to read in one sitting.
- Please don't add tests for now. We're still settling how we test, so check your change by hand and say how in the PR.
- `uv run --group dev ruff check` and `ruff format --check` should pass with nothing new.
- When you replace code, delete the old code. No disabled flags or leftover branches.
- Fix problems where they start rather than adding special cases around them.
- If Pirate Face can't be reached, say so and carry on. Never crash, and never write outside the model folder.
- Add your Pirate Face username to the PR so we can credit you.
