"""What pf seed --dual-seed prints: the batch header, the dry-run plan of one torrent, and the closing summary."""

from pirateface import ui
from pirateface.seed.upgrade.models import MAX_PROBLEMS

_DRY_RUN_SAMPLE = 10


def _fmt_bytes(n):
    """Format a byte count in binary units (B, KiB, MiB, GiB, TiB)."""
    if n >= 1 << 40:
        return f"{n / (1 << 40):.2f} TiB"
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GiB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MiB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KiB"
    return f"{n} B"


def _command_hint(repo, mine, limit, max_ram_gb):
    cmd = "pf seed --dual-seed"
    if repo:
        cmd += f" {repo}"
    elif mine:
        cmd += " --mine"
    if limit is not None:
        cmd += f" --limit {limit}"
    if max_ram_gb is not None:
        cmd += f" --max-ram-gb {max_ram_gb:g}"
    return cmd


def _print_header(client_name, repo, mine, found):
    what = "your listed v1-only torrents" if mine else (repo if repo else "your Packing 1.0 torrents")
    order_note = ", smallest first" if found > 1 else ""
    print(f"==> Dual-seeding {what} with their v1.1 twins ({found} found{order_note})")
    if mine:
        print(
            "    Note: --mine lists only your v1-only submissions from the site; "
            f"omit --mine to scan every Packing 1.0 torrent (including hybrid 1.0) in {client_name}."
        )


def _print_batch_guard(ram_budget, safety_floor, initial_avail, budget_source, limit):
    parts = []
    if budget_source == "disabled":
        parts.append("RAM guard disabled (--max-ram-gb 0)")
    elif budget_source == "override":
        detail = (
            f"--max-ram-gb; {_fmt_bytes(initial_avail)} available, floor {_fmt_bytes(safety_floor)}"
            if initial_avail is not None
            else "--max-ram-gb"
        )
        parts.append(f"RAM budget {_fmt_bytes(ram_budget)} ({detail})")
    elif budget_source == "auto":
        parts.append(
            f"RAM budget {_fmt_bytes(ram_budget)} "
            f"(auto from {_fmt_bytes(initial_avail)} available, floor {_fmt_bytes(safety_floor)})"
        )
    else:
        parts.append(f"RAM budget {_fmt_bytes(ram_budget)} (fallback; available RAM unavailable)")
    if limit is not None:
        parts.append(f"limit {limit}")
    print(f"    Batch guard: {'; '.join(parts)}")


def _print_dry_run(
    plan,
    source_path,
    old_v1,
    save_dir,
    twin,
    links,
    bep47_pads,
    payload_bytes,
    est_ram,
    cumulative_ram,
):
    dest_root = save_dir / twin.name
    to_link, reused, to_zero_pads = links
    plan(f"keep 1.0 {source_path.name} ({old_v1}) active")
    plan(
        f"payload {_fmt_bytes(payload_bytes)}, est. client RAM +{_fmt_bytes(est_ram)} "
        f"(batch total {_fmt_bytes(cumulative_ram)})"
    )
    if to_link:
        extra = f", {len(reused)} already linked" if reused else ""
        plan(f"would hardlink {len(to_link)} file(s) into {dest_root}/ (same bytes, no copy{extra})")
        for src_real, dst_file in to_link[:_DRY_RUN_SAMPLE]:
            plan(f"  {dst_file} <- {src_real}")
        if len(to_link) > _DRY_RUN_SAMPLE:
            plan(f"  ... and {len(to_link) - _DRY_RUN_SAMPLE} more file(s)")
    else:
        plan(f"all {len(reused)} file(s) already hardlinked in {dest_root}/")
    if bep47_pads:
        plan(f"ignoring {bep47_pads} BEP 47 .pad/ entry(s) (virtual zero padding)")
    if to_zero_pads:
        plan(f"would create {len(to_zero_pads)} zero-filled .pad/ file(s) under {dest_root}/")
    plan(f"would add the v1.1 torrent {twin.name} ({twin.v1}) (recheck, then seed)")


def _budget_pause_reason(label, next_est, est_ram_used, ram_budget):
    return (
        f"next torrent ({label}, est. +{_fmt_bytes(next_est)} RAM) would exceed "
        f"the {_fmt_bytes(ram_budget)} run RAM budget ({_fmt_bytes(est_ram_used)} used)"
    )


def _low_ram_pause_reason(avail, safety_floor, upgraded):
    verb = "dropped below" if upgraded else "is below"
    return f"available system RAM ({_fmt_bytes(avail)}) {verb} the {_fmt_bytes(safety_floor)} safety floor"


def _summary_rows(batch, dry_run):
    """The rows of the closing block."""
    summary = f"{len(batch.done)} {'planned' if dry_run else 'dual-seeded'}, {len(batch.already)} already dual-seeded"
    if batch.collisions:
        summary += f", {len(batch.collisions)} skipped (collision)"
    if batch.remaining:
        summary += f", {batch.remaining} remaining"
    rows = [("model", summary)]
    if batch.pause_reason:
        rows.append(
            ("ram", f"+{_fmt_bytes(batch.est_ram_used)} est. ({_fmt_bytes(batch.total_payload_bytes)} payload)")
        )
        rows.append(("paused", f"would pause: {batch.pause_reason}" if dry_run else batch.pause_reason))
    if batch.problems:
        rows.append(("problem", str(len(batch.problems))))
    return rows


def _print_pause(batch, dry_run, cmd_hint):
    """Why the batch stopped early, and how to resume it."""
    if dry_run:
        print(
            f"    Dry-run stopped at batch boundary ({len(batch.done)} planned, {batch.remaining} remaining; "
            f"{batch.pause_reason}). Run `{cmd_hint}` and re-run it after each batch to resume safely."
        )
        return
    extra = " Free memory first, or pass --max-ram-gb 0 to disable the RAM guard." if batch.paused_for_low_ram else ""
    print(
        f"    Paused: {len(batch.done)} upgraded, {batch.remaining} remaining ({batch.pause_reason}). "
        f"Re-run `{cmd_hint}` to safely resume where you left off.{extra}"
    )


def _print_problems(problems):
    print("    Could not dual-seed:")
    for line in problems[:MAX_PROBLEMS]:
        print(f"      {line}")
    if len(problems) > MAX_PROBLEMS:
        print(f"      ... and {len(problems) - MAX_PROBLEMS} more")


def _print_summary(batch, dry_run, cmd_hint):
    """Everything printed after the last torrent."""
    if dry_run and batch.done:
        print(
            f"    Estimated batch RAM impact: +{_fmt_bytes(batch.est_ram_used)} across {len(batch.done)} torrent(s) "
            f"({_fmt_bytes(batch.total_payload_bytes)} payload)"
        )
    if batch.done or batch.already or batch.collisions or batch.problems or batch.pause_reason:
        ui.layer_block(
            _summary_rows(batch, dry_run), cmd_hint if (batch.pause_reason or (dry_run and batch.done)) else None
        )
    if batch.pause_reason:
        _print_pause(batch, dry_run, cmd_hint)
    if batch.problems:
        _print_problems(batch.problems)
