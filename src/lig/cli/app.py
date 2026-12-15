"""Typer entry point for the `lig` CLI. Subcommands are stubs until their stories land."""

import functools
import importlib.util
import json
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn
from rich.table import Table
from rich.text import Text

from lig import __version__
from lig.backends.base import Backend, EngineError
from lig.backends.registry import BACKENDS
from lig.cli import scripting
from lig.cli.bench import bench_app
from lig.cli.edit import edit as edit_command
from lig.cli.generate import generate as generate_command
from lig.cli.seeds import seeds as seeds_command
from lig.cli.sizes import sizes as sizes_command
from lig.core import config as cfg
from lig.core import doctor as diag
from lig.core import memory, run
from lig.core.logs import report_engine_error
from lig.models import cache, downloader
from lig.models.registry import RegistryError, load_registry

app = typer.Typer(
    name="lig",
    help="Generate images locally with Qwen-Image-2.1.",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"lig {__version__}")
        raise typer.Exit()


_debug = False  # set by the root callback; read by handle_engine_errors


@app.callback()
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show version and exit."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Echo engine output."),
    debug: bool = typer.Option(False, "--debug", help="Show Python tracebacks on failure."),
) -> None:
    """Generate images locally with Qwen-Image-2.1."""
    global _debug
    ctx.obj = {"verbose": verbose}
    _debug = debug


def handle_engine_errors(func: Callable[..., Any]) -> Callable[..., Any]:
    """Turn an EngineError into a readable report and exit 1; `--debug` re-raises instead."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except EngineError as error:
            if _debug:
                raise
            report_engine_error(error, error.log_path, Console(stderr=True))
            raise typer.Exit(1) from error

    return wrapper


def memory_preflight(estimate: int, available: int | None, force: bool) -> None:
    """Exit 3 when the run would not fit in memory; with `--force`, warn and continue."""
    try:
        warning = memory.check(estimate, available, force)
    except memory.MemoryRefusal as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(3) from exc
    if warning:
        typer.echo(f"warning: {warning}", err=True)


def _stub(name: str) -> None:
    typer.echo(f"lig {name}: not implemented yet")


app.command("generate")(handle_engine_errors(generate_command))


app.command("edit")(handle_engine_errors(edit_command))


app.command("seeds")(handle_engine_errors(seeds_command))


app.command("sizes")(handle_engine_errors(sizes_command))


app.add_typer(bench_app, name="bench")


models_app = typer.Typer(help="Inspect and download model weights.", no_args_is_help=True)
app.add_typer(models_app, name="models")


@models_app.command("list")
def models_list(
    engine: str | None = typer.Option(
        None,
        "--engine",
        help="Only show this engine's artifacts.",
        autocompletion=scripting.complete_engine,
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of a table."),
) -> None:
    """Show each artifact's state, size and license, plus cache size and free disk."""
    try:
        resolved = cfg.load_settings()
        report = cache.build_report(
            load_registry(), cache.ensure_models_dir(resolved.settings.models_dir), engine
        )
    except (cfg.ConfigError, RegistryError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps(report, indent=2))
        return
    table = Table("name", "role", "engines", "size", "license", "status", box=None, pad_edge=False)
    for row in report["artifacts"]:
        table.add_row(
            row["name"],
            row["role"],
            ",".join(row["engines"]),
            cache.human_size(row["size_bytes"]),
            row["license"],
            row["status"],
        )
    console = Console(soft_wrap=True)
    console.print(table)
    console.print(
        f"cache: {cache.human_size(report['cache_bytes'])} used in {report['models_dir']}, "
        f"{cache.human_size(report['free_bytes'])} free"
    )


@models_app.command("pull")
def models_pull(
    name: str | None = typer.Argument(
        None, help="Artifact name to download.", autocompletion=scripting.complete_artifact
    ),
    engine: str | None = typer.Option(
        None,
        "--for",
        "--engine",
        help="Download the set this engine needs on this platform.",
        autocompletion=scripting.complete_engine,
    ),
    quant: str | None = typer.Option(
        None, "--quant", help="Pick the engine's set with this quantization (default: registry's)."
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-download verified files and skip the free-disk check."
    ),
) -> None:
    """Download weights with resume, progress and sha256 verification."""
    if (name is None) == (engine is None):
        typer.echo("error: give exactly one of NAME or --for ENGINE", err=True)
        raise typer.Exit(2)
    if quant is not None and engine is None:
        typer.echo("error: --quant needs --for ENGINE", err=True)
        raise typer.Exit(2)
    err = Console(stderr=True, soft_wrap=True)
    try:
        registry = load_registry()
        if engine:
            _check_engine_set(registry, engine, quant)
            set_name, chosen = registry.select_set(engine, sys.platform, quant)
            origin = "" if quant else ", registry default"
            typer.echo(f"set: {set_name} (quant {chosen.quant or 'n/a'}{origin})")
            artifacts = registry.set_for(engine, sys.platform, quant)
        else:
            artifacts = [registry.get(name)]
        models_dir = cache.ensure_models_dir(cfg.load_settings().settings.models_dir)
    except (cfg.ConfigError, RegistryError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc

    total = downloader.remaining_bytes(models_dir, artifacts, force)
    free = downloader.free_bytes(models_dir)
    typer.echo(f"to download: {cache.human_size(total)}, free disk: {cache.human_size(free)}")
    if not force and free < total + downloader.DISK_MARGIN_BYTES:
        typer.echo(
            f"error: not enough disk: need {cache.human_size(total)} plus "
            f"{cache.human_size(downloader.DISK_MARGIN_BYTES)} headroom; use --force to override",
            err=True,
        )
        raise typer.Exit(1)

    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=err,
    )
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, read=60.0)) as client, progress:
            for artifact in artifacts:
                task = progress.add_task(artifact.name, total=artifact.size_bytes)

                def update(done: int, _total: int, task=task) -> None:
                    progress.update(task, completed=done)

                outcome = downloader.pull_artifact(
                    artifact, models_dir, client, force=force, on_progress=update
                )
                for warning in outcome.warnings:
                    progress.console.print(f"warning: {warning}")
                if outcome.skipped:
                    progress.console.print(f"{artifact.name}: already installed")
                else:
                    progress.update(task, completed=artifact.size_bytes)
    except downloader.ChecksumMismatch as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    except (downloader.DownloadError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _check_engine_set(registry: Any, engine: str, quant: str | None) -> None:
    """Exit 2 when the engine has no set on this platform or no set with ``quant``."""
    sets = registry.platform_sets(sys.platform, engine)
    if not sets:
        typer.echo(
            f"error: unsupported platform: engine '{engine}' has no artifact set "
            f"for '{sys.platform}'",
            err=True,
        )
        raise typer.Exit(2)
    quants = [s.quant for s in sets.values() if s.quant]
    if quant is not None and quant not in quants:
        typer.echo(
            f"error: engine '{engine}' has no '{quant}' set here; choose one of: "
            + ", ".join(quants),
            err=True,
        )
        raise typer.Exit(2)


def _load_cache() -> tuple[Any, Path, cfg.Settings]:
    try:
        settings = cfg.load_settings().settings
        return load_registry(), cache.ensure_models_dir(settings.models_dir), settings
    except (cfg.ConfigError, RegistryError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _lookup(registry: Any, name: str) -> Any:
    try:
        return registry.get(name)
    except RegistryError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


@models_app.command("verify")
def models_verify(
    name: str | None = typer.Argument(
        None,
        help="Artifact to check; default: all installed.",
        autocompletion=scripting.complete_artifact,
    ),
) -> None:
    """Re-hash installed artifacts; exit 1 on any sha256 mismatch."""
    registry, models_dir, _ = _load_cache()
    artifacts = [_lookup(registry, name)] if name else registry.artifacts
    failed = False
    err = Console(stderr=True, soft_wrap=True)
    progress = Progress(
        TextColumn("{task.description}"), BarColumn(), DownloadColumn(), console=err
    )
    with progress:
        for artifact in artifacts:
            if not (models_dir / artifact.filename).is_file():
                progress.console.print(f"{artifact.name}: not installed")
                continue
            task = progress.add_task(artifact.name, total=artifact.size_bytes)
            try:
                actual = cache.verify_artifact(
                    models_dir,
                    artifact,
                    lambda done, task=task: progress.update(task, completed=done),
                )
            except OSError as exc:
                progress.console.print(f"{artifact.name}: error: {exc}")
                failed = True
                continue
            if actual is None:
                progress.console.print(f"{artifact.name}: ok")
            else:
                failed = True
                progress.console.print(
                    f"{artifact.name}: mismatch: expected {artifact.sha256.lower()}, got {actual}"
                )
    if failed:
        raise typer.Exit(1)


@models_app.command("rm")
def models_rm(
    name: str = typer.Argument(
        ..., help="Artifact to delete.", autocompletion=scripting.complete_artifact
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Delete an artifact (and any partial download) from the cache."""
    registry, models_dir, settings = _load_cache()
    artifact = _lookup(registry, name)
    files = cache.artifact_files(models_dir, artifact)
    if not files:
        typer.echo(f"error: {name} is not in the cache", err=True)
        raise typer.Exit(1)
    size = cache.human_size(sum(f.stat().st_size for f in files))
    try:
        needed_by = registry.set_for(settings.engine, sys.platform)
    except RegistryError:
        needed_by = []  # "auto", "remote" or an engine without a set here
    if artifact in needed_by:
        typer.echo(
            f"warning: {name} is needed by the default engine '{settings.engine}'; "
            "it becomes unavailable after removal"
        )
    if not yes and not typer.confirm(f"Delete {name} ({size})?"):
        raise typer.Exit(1)
    try:
        for path in files:
            path.unlink()
    except OSError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"removed {name} ({size})")


@models_app.command("prune")
def models_prune(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Delete cached artifacts that belong to no engine set for this platform."""
    registry, models_dir, _ = _load_cache()
    wanted = {n for s in registry.platform_sets(sys.platform).values() for n in s.artifacts}
    orphans = [
        (artifact, files)
        for artifact in registry.artifacts
        if artifact.name not in wanted and (files := cache.artifact_files(models_dir, artifact))
    ]
    if not orphans:
        typer.echo("nothing to prune")
        return
    total = 0
    for artifact, files in orphans:
        size = sum(f.stat().st_size for f in files)
        total += size
        typer.echo(f"{artifact.name} ({cache.human_size(size)})")
    if not yes and not typer.confirm(
        f"Delete {len(orphans)} artifact(s) ({cache.human_size(total)})?"
    ):
        raise typer.Exit(1)
    try:
        for _artifact, files in orphans:
            for path in files:
                path.unlink()
    except OSError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"pruned {len(orphans)} artifact(s) ({cache.human_size(total)})")


@models_app.command("path")
def models_path(
    name: str = typer.Argument(
        ..., help="Artifact name.", autocompletion=scripting.complete_artifact
    ),
) -> None:
    """Print an installed artifact's absolute path; exit 1 (silently) if it is not installed."""
    registry, models_dir, _ = _load_cache()
    artifact = _lookup(registry, name)
    target = models_dir / artifact.filename
    if not target.is_file() or (models_dir / f"{artifact.filename}.part").exists():
        raise typer.Exit(1)
    typer.echo(str(target.resolve()))


def _platform_info(models_dir: Path) -> diag.PlatformInfo:
    return diag.collect_platform_info(models_dir)


def _engine_factories(settings: cfg.Settings) -> dict[str, Callable[[], Backend]]:
    """One zero-arg factory per engine, built from the same settings the commands use."""
    return {name: partial(run.make_backend, name, settings) for name in BACKENDS}


def _fmt_bytes(value: int | None) -> str:
    return "unknown" if value is None else f"{value / 1024**3:.1f} GiB"


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


@app.command()
@handle_engine_errors
def doctor(
    as_json: bool = typer.Option(False, "--json", help="Emit the report as JSON."),
) -> None:
    """Diagnose the local setup: platform facts and per-engine availability."""
    try:
        resolved = cfg.load_settings()
    except cfg.ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    report = diag.build_report(
        _platform_info(resolved.settings.models_dir),
        _engine_factories(resolved.settings),
        hosts=resolved.settings.hosts,
        host_key_env=resolved.settings.host_key_env,
        mlx_model_path=resolved.settings.engines.mlx.model_path,
    )
    if as_json:
        typer.echo(json.dumps(report, indent=2))
        return
    plat = report["platform"]
    facts = Table("platform", "value", box=None, pad_edge=False)
    for label, value in [
        ("os", plat["os"]),
        ("arch", plat["arch"]),
        ("Vulkan ICD", _yes_no(plat["vulkan_icd"])),
        ("Metal", _yes_no(plat["metal"])),
        ("oneAPI", _yes_no(plat["oneapi"])),
        ("RAM total", _fmt_bytes(plat["ram_total"])),
        ("RAM available", _fmt_bytes(plat["ram_available"])),
        ("models dir", plat["models_dir"]),
        ("disk free", _fmt_bytes(plat["disk_free"])),
    ]:
        facts.add_row(label, Text(str(value)))
    engines = Table("engine", "cached weights", "status", box=None, pad_edge=False)
    for row in report["engines"]:
        status = row["status"] + (f": {row['reason']}" if row["reason"] else "")
        cached = f"{row['cached_files']} file(s), {_fmt_bytes(row['cached_bytes'])}"
        engines.add_row(row["engine"], cached, Text(status))
    console = Console(soft_wrap=True)
    console.print(facts)
    console.print()
    console.print(engines)
    mlx_path = report["mlx_model_path"]
    if mlx_path["set"]:
        kind = "directory" if mlx_path["is_dir"] else "NOT a directory"
        console.print(Text(f"engines.mlx.model_path: {mlx_path['path']} ({kind})"))
    else:
        console.print("engines.mlx.model_path: not set")
    if report["hosts"]:
        hosts = Table("host", "url", "status", "engine", box=None, pad_edge=False)
        for row in report["hosts"]:
            status = row["status"] + (f": {row['reason']}" if row["reason"] else "")
            hosts.add_row(row["host"], row["url"], Text(status), row["engine"] or "-")
        console.print()
        console.print(hosts)


config_app = typer.Typer(help="Show or initialise configuration.", no_args_is_help=True)
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show() -> None:
    """Print every effective setting and the layer it came from."""
    try:
        resolved = cfg.load_settings()
    except cfg.ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    for warning in resolved.warnings:
        typer.echo(f"warning: {warning}", err=True)
    exists = "" if resolved.path.is_file() else " (not found)"
    table = Table("key", "value", "source", box=None, pad_edge=False)
    for key, value, source in cfg.effective_values(resolved):
        table.add_row(key, Text(str(value)), source)
    Console(soft_wrap=True).print(table)
    typer.echo(f"config file: {resolved.path}{exists}")


@config_app.command("init")
def config_init() -> None:
    """Write a commented config.toml to the platform config dir."""
    path = cfg.default_config_path()
    try:
        cfg.write_config_template(path)
    except cfg.ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"wrote {path}")


@app.command()
@handle_engine_errors
def serve(
    engine: str | None = typer.Option(
        None,
        "--engine",
        help="Local engine to serve; default: the configured engine.",
        autocompletion=scripting.complete_engine,
    ),
    bind: str | None = typer.Option(
        None,
        "--bind",
        help="HOST:PORT to listen on; default: serve.bind from config, else the "
        "Tailscale address on port 7860, else 127.0.0.1:7860.",
    ),
    i_know: bool = typer.Option(
        False, "--i-know", help="Allow binding 0.0.0.0 without Tailscale (no auth!)."
    ),
    idle_ttl: float | None = typer.Option(
        None,
        "--idle-ttl",
        min=0,
        help="Seconds a warm engine stays loaded when idle (0 = unload after every job); "
        "default: serve.idle_ttl from config.",
    ),
) -> None:
    """Serve one local backend to other hosts (needs the serve extra)."""
    if any(importlib.util.find_spec(mod) is None for mod in ("fastapi", "uvicorn")):
        typer.echo(
            "lig serve needs the 'serve' extra: uv tool install 'local-image-generator[serve]'",
            err=True,
        )
        raise typer.Exit(2)
    import uvicorn

    from lig.server.app import create_app, parse_bind
    from lig.server.bind import BindRefused, resolve_bind

    try:
        settings = cfg.load_settings().settings
        decision = resolve_bind(
            parse_bind(bind) if bind else None,
            parse_bind(settings.serve.bind) if settings.serve.bind else None,
            i_know=i_know,
        )
        host, port = decision.host, decision.port
        backend = run.make_backend(engine or run.resolve_engine_name(settings), settings)
        ttl = settings.serve.idle_ttl if idle_ttl is None else idle_ttl
        api = create_app(
            backend,
            load_registry(),
            cache.ensure_models_dir(settings.models_dir),
            idle_ttl_s=ttl,
        )
    except BindRefused as exc:
        Console(stderr=True).print(f"[bold red]error: {exc}[/]", soft_wrap=True)
        raise typer.Exit(2) from exc
    except (ValueError, cfg.ConfigError, RegistryError, OSError) as exc:
        # run.UsageError is a ValueError, so a bad --engine or --bind lands here too.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2 if isinstance(exc, ValueError) else 1) from exc
    if decision.warning:
        Console(stderr=True).print(f"[bold red]warning: {decision.warning}[/]")
    if decision.notice:
        typer.echo(decision.notice)
    typer.echo(f"serving {backend.name} on {host}:{port}")
    uvicorn.run(api, host=host, port=port)
