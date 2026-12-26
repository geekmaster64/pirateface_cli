# Running pf as a systemd service

`pf smart-seed` and `pf work` are long-running: they keep seeding or building
queued models until stopped. A user unit starts them at login (and, with
linger, after a reboot without a login session) and restarts them if they
crash. No root is needed, which fits a `uv tool install pirateface`.

The units are in [`systemd/`](../systemd/): one for Smart Seeding, one for
work. They assume `pf` is at `~/.local/bin/pf`, the default for `uv tool
install pirateface`. If yours is elsewhere, change `ExecStart` in the unit.

## Install

```sh
uv tool install pirateface
mkdir -p ~/.config/systemd/user
cp systemd/pirateface-smart-seed.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pirateface-smart-seed
```

Repeat with `pirateface-work.service` if you also want a build worker.
The work unit passes `-y`: it runs without a terminal, and `pf work` prompts
before taking its first job. That is the explicit OK the flag requires.

To keep the service running across reboots even when nobody is logged in:

```sh
loginctl enable-linger "$USER"
```

## Tune without editing the unit

`systemctl --user edit pirateface-smart-seed` opens a drop-in override in
`~/.config/systemd/user/pirateface-smart-seed.service.d/override.conf`.
Change the budget, or add flags, there, then `systemctl --user restart
pirateface-smart-seed`:

```ini
[Service]
ExecStart=
ExecStart=%h/.local/bin/pf smart-seed --budget 500G
```

An empty `ExecStart=` clears the one from the unit before the new one takes
effect.

For `pf work`, `--log-json` makes the journal machine-readable, and
`--seed --budget 500G` keeps the built files in the Smart Seeding directory
and seeds them while it runs.

## Configuration

Both units read an optional environment file,
`~/.config/pirateface/pf.env`, in `EnvironmentFile=` format (one
`NAME=value` per line). Use it for `PIRATEFACE_KEY`, `PF_API`, `HF_TOKEN`,
`PF_CACHE`, or `PIRATEFACE_SEEDS`. With a `--client qbittorrent` drop-in for
Smart Seeding, also set `QBT_URL` / `QBT_USER` / `QBT_PASS`. The file is
optional: a missing one does not stop the service, but `pf work` needs an
account key and cannot answer a prompt without a terminal.

State stays where pf puts it by default: `~/.cache/pirateface` and
`~/pirateface-seeds`. The units set no directories of their own.

## Logs and control

```sh
journalctl --user -u pirateface-smart-seed -f   # follow the log
systemctl --user status pirateface-smart-seed
systemctl --user stop pirateface-smart-seed     # stops cleanly; pf handles SIGTERM
systemctl --user disable --now pirateface-smart-seed
```

`Restart=on-failure` restarts the service after a crash, but not after a
clean exit. `TimeoutStopSec=120` gives an in-flight download time to stop
before systemd escalates to SIGKILL.

With `--client qbittorrent`, pf only follows the plan; the torrents keep
seeding in qBittorrent after pf stops, so the unit still works the same.

Check the unit files with `systemd-analyze --user verify` before starting
them:

```sh
systemd-analyze --user verify ~/.config/systemd/user/pirateface-smart-seed.service \
  ~/.config/systemd/user/pirateface-work.service
```

Prefer containers? `docker/Dockerfile` runs the same commands.
