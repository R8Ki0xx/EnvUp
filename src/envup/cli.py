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
from envup.errors import EXIT_DOCKER, EXIT_ERROR, EXIT_OK, EXIT_VERIFY, EnvUpError
from envup.generator import GenerationResult, generate
from envup.i18n import SUPPORTED, set_lang, t
from envup.llm.assist import Assistant
from envup.llm.client import LLMClient
from envup.llm.config import load_config
from envup.llm.provider import create_provider
from envup.report import print_checks, print_profile
from envup.scanner import scan as scan_project
from envup.verifier.fixer import print_result, verify_loop
from envup.verifier.repair import AutoRepairer
from envup.verifier.session import VerifySession
from envup.workspace import add_ignore_entry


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


def build_assistant(out: Output, no_llm: bool) -> Assistant | None:
    """The LLM helper, or ``None`` when disabled or not configured."""
    if no_llm:
        return None
    config = load_config()
    if config is None:
        return None
    return Assistant(LLMClient(create_provider(config)), out)


def build_repairer(assistant: Assistant | None) -> AutoRepairer:
    if assistant is None:
        return AutoRepairer()
    return AutoRepairer(assistant.client, announce=assistant.announce)


def print_usage(out: Output, assistant: Assistant | None) -> dict:
    usage = assistant.client.usage() if assistant else {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    if usage["requests"]:
        note = t("llm.usage_estimated") if usage.get("estimated") else ""
        out.info(
            t(
                "llm.usage",
                requests=usage["requests"],
                input=usage["input_tokens"],
                output=usage["output_tokens"],
                note=note,
            )
        )
    else:
        out.info(t("llm.usage_none"))
    return usage


def confirm_overwrite(out: Output) -> Callable[[str], bool] | None:
    if not out.interactive:
        return None
    return lambda path: out.confirm(t("generate.confirm_overwrite", path=path))


def check_env_ignored(out: Output, root: Path, ignored: bool) -> bool:
    """Warn when ``.env`` could be committed and offer to fix it."""
    if ignored:
        return True
    out.warn(t("generate.env_not_ignored"))
    if out.confirm(t("generate.env_add_confirm"), default=True):
        add_ignore_entry(root, ".env")
        out.success(t("generate.env_added"))
        return True
    out.text(t("generate.env_add_hint"), "cyan")
    return False


def print_generation(out: Output, result: GenerationResult) -> None:
    if result.from_existing_spec:
        out.info(t("generate.from_spec"))
    for path in result.files.written:
        out.success(t("generate.written", path=path))
    if result.files.unchanged:
        out.info(t("generate.unchanged", count=len(result.files.unchanged)))
    for path in result.files.skipped:
        out.warn(t("generate.skipped", path=path))
    if result.files.skipped:
        out.warn(t("generate.skipped_note"))
    if result.files.backups:
        out.info(t("generate.backup", path=result.files.backup_dir))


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

    @app.command("generate", help=t("cli.help.generate"))
    def generate_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        target: Annotated[str, typer.Option("--target", help=t("cli.help.target"))] = "all",
        force: Annotated[bool, typer.Option("--force", help=t("cli.help.force"))] = False,
        rescan: Annotated[bool, typer.Option("--rescan", help=t("cli.help.rescan"))] = False,
        no_llm: Annotated[bool, typer.Option("--no-llm", help=t("cli.help.no_llm"))] = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            assistant = build_assistant(out, no_llm)
            result = generate(
                root,
                target=target,
                force=force,
                rescan=rescan,
                confirm=confirm_overwrite(out),
                completer=assistant.complete_profile if assistant else None,
                fallback=assistant.dockerfile_fallback(root) if assistant else None,
            )
            print_generation(out, result)
            ignored = check_env_ignored(out, root, result.env_ignored)
            out.success(t("generate.done"))
            if out.json_mode:
                out.emit_json(
                    {
                        "ok": True,
                        "from_existing_spec": result.from_existing_spec,
                        "env_ignored": ignored,
                        **result.files.as_dict(),
                    }
                )
            return EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("verify", help=t("cli.help.verify"))
    def verify_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        max_retries: Annotated[
            int, typer.Option("--max-retries", min=0, help=t("cli.help.max_retries"))
        ] = 3,
        no_fix: Annotated[bool, typer.Option("--no-fix", help=t("cli.help.no_fix"))] = False,
        timeout: Annotated[int, typer.Option("--timeout", min=1, help=t("cli.help.timeout"))] = 600,
        keep: Annotated[bool, typer.Option("--keep", help=t("cli.help.keep"))] = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            session = VerifySession(root, out, timeout=timeout, keep=keep)
            assistant = build_assistant(out, no_fix)
            repairer = None if no_fix else build_repairer(assistant)
            result = verify_loop(session, repairer=repairer, max_retries=max_retries)
            print_result(out, result, root)
            usage = print_usage(out, assistant)
            if out.json_mode:
                out.emit_json({**result.as_dict(root), "llm_usage": usage})
            return EXIT_OK if result.ok else EXIT_VERIFY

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
