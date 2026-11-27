"""Typer entry point: argument parsing and output only.

No ``from __future__ import annotations`` here: the option aliases are local to
:func:`build_app`, so Typer must receive real annotation objects.
"""

import os
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Optional

import typer

from envup import __version__
from envup.console import Output, force_utf8
from envup.doctor import run_checks
from envup.errors import EXIT_DOCKER, EXIT_ERROR, EXIT_OK, EnvUpError
from envup.i18n import SUPPORTED, set_lang, t
from envup.report import print_checks, print_profile
from envup.scanner import scan as scan_project


@dataclass
class Options:
    verbose: bool = False
    lang: str | None = None
    json_output: bool = False


def _check_lang(value: str | None) -> str | None:
    if value is not None and value not in SUPPORTED:
        raise typer.BadParameter(" | ".join(SUPPORTED))
    return value


def execute(
    ctx: typer.Context,
    local: Options,
    body: Callable[[Output], int],
) -> None:
    """Merge global and per command options, run ``body`` and map errors to exit codes."""
    base: Options = ctx.obj or Options()
    lang = local.lang or base.lang or os.environ.get("ENVUP_LANG")
    set_lang(lang or "zh")
    out = Output(
        json_mode=local.json_output or base.json_output,
        verbose=local.verbose or base.verbose,
    )
    try:
        code = body(out)
    except KeyboardInterrupt:
        out.warn(t("common.interrupted"))
        code = 130
    except EnvUpError as error:
        code = _report(out, error)
    except Exception as error:  # noqa: BLE001 - never show a raw traceback by default
        if out.verbose:
            out.text(traceback.format_exc())
        code = _report(
            out,
            EnvUpError("unexpected", detail=f"{type(error).__name__}: {error}"),
        )
    raise typer.Exit(code)


def _report(out: Output, error: EnvUpError) -> int:
    out.error(error)
    if out.json_mode:
        out.emit_json({"ok": False, "error": error.as_dict(), "exit_code": error.exit_code})
    return error.exit_code or EXIT_ERROR


def build_app() -> typer.Typer:
    """Create the CLI; help texts use the language that is active at this moment."""
    app = typer.Typer(
        help=t("cli.help.app"),
        no_args_is_help=True,
        add_completion=False,
        rich_markup_mode=None,
        pretty_exceptions_enable=False,
    )
    Verbose = Annotated[bool, typer.Option("--verbose", help=t("cli.help.verbose"))]
    Lang = Annotated[
        Optional[str],
        typer.Option("--lang", help=t("cli.help.lang"), callback=_check_lang),
    ]
    Json = Annotated[bool, typer.Option("--json", help=t("cli.help.json"))]
    ProjectPath = Annotated[Path, typer.Argument(help=t("cli.help.path"))]

    def version_callback(value: bool) -> None:
        if value:
            typer.echo(f"envup {__version__}")
            raise typer.Exit()

    @app.callback()
    def root(
        ctx: typer.Context,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
        version: Annotated[
            bool,
            typer.Option(
                "--version",
                help=t("cli.help.version"),
                callback=version_callback,
                is_eager=True,
            ),
        ] = False,
    ) -> None:
        ctx.obj = Options(verbose, lang, json_output)

    @app.command("scan", help=t("cli.help.scan"))
    def scan_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            profile = scan_project(path)
            if out.json_mode:
                out.emit_json(profile.model_dump(mode="json"))
            else:
                print_profile(out, profile)
            return EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("doctor", help=t("cli.help.doctor"))
    def doctor_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            checks = run_checks(path.resolve())
            broken = any(c.status == "fail" and c.name in ("docker", "compose") for c in checks)
            code = EXIT_DOCKER if broken else EXIT_OK
            if out.json_mode:
                out.emit_json({"ok": not broken, "checks": [c.as_dict() for c in checks]})
            else:
                print_checks(out, checks)
            return code

        execute(ctx, Options(verbose, lang, json_output), body)

    return app


def _language_from_argv(argv: list[str]) -> str:
    for index, argument in enumerate(argv):
        if argument.startswith("--lang="):
            return argument.split("=", 1)[1]
        if argument == "--lang" and index + 1 < len(argv):
            return argv[index + 1]
    return os.environ.get("ENVUP_LANG", "zh")


def main() -> None:
    force_utf8()
    set_lang(_language_from_argv(sys.argv[1:]))
    build_app()(prog_name="envup")


if __name__ == "__main__":
    main()
