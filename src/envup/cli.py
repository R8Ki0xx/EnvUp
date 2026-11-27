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

from envup import __version__, runtime
from envup.console import Output, force_utf8
from envup.doctor import run_checks
from envup.errors import EXIT_DOCKER, EXIT_ERROR, EXIT_OK, EXIT_VERIFY, EnvUpError
from envup.generator import SPEC_NAME, GenerationResult, generate
from envup.gitops import DEFAULT_MESSAGE, commit, plan_commit
from envup.i18n import SUPPORTED, set_lang, t
from envup.llm.assist import Assistant
from envup.llm.client import LLMClient
from envup.llm.config import load_config
from envup.llm.provider import create_provider
from envup.report import print_checks, print_profile
from envup.scanner import scan as scan_project
from envup.verifier.fixer import VerifyResult, print_result, verify_loop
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


def execute(ctx: typer.Context, local: Options, body: Callable[[Output], int]) -> None:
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
        code = _report(out, EnvUpError("unexpected", detail=f"{type(error).__name__}: {error}"))
    raise typer.Exit(code)


def _report(out: Output, error: EnvUpError) -> int:
    out.error(error)
    if out.json_mode:
        out.emit_json({"ok": False, "error": error.as_dict(), "exit_code": error.exit_code})
    return error.exit_code or EXIT_ERROR


# --- shared pieces of the commands -------------------------------------------


def build_assistant(out: Output, no_llm: bool) -> Assistant | None:
    """The LLM helper, or ``None`` when disabled or not configured."""
    if no_llm:
        return None
    config = load_config()
    if config is None:
        return None
    return Assistant(LLMClient(create_provider(config)), out)


def command_approval(out: Output, allowed: bool) -> Callable[[], bool] | None:
    """Who decides about LLM edits to commands: the flag, the user, or nobody."""
    if allowed:
        return lambda: True
    if not out.interactive:
        return None
    return lambda: out.confirm(t("llm.confirm_commands"), default=False)


def build_repairer(
    assistant: Assistant | None, approve: Callable[[], bool] | None = None
) -> AutoRepairer:
    if assistant is None:
        return AutoRepairer()
    return AutoRepairer(assistant.client, announce=assistant.announce, approve=approve)


def print_usage(out: Output, assistant: Assistant | None) -> dict:
    empty = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "estimated": False}
    usage = assistant.client.usage() if assistant else empty
    if usage["requests"]:
        note = t("llm.usage_estimated") if usage["estimated"] else ""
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


def check_env_ignored(out: Output, root: Path, ignored: bool, *, ask: bool = True) -> bool:
    """Warn when ``.env`` could be committed and offer to fix it."""
    if ignored:
        return True
    out.warn(t("generate.env_not_ignored"))
    if ask and out.confirm(t("generate.env_add_confirm"), default=True):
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
    for path in result.exposed_contexts:
        out.warn(t("generate.env_in_image", path=path))


def run_generate(
    out: Output,
    root: Path,
    assistant: Assistant | None,
    *,
    ask: bool = True,
    **options,
) -> tuple[GenerationResult, bool]:
    result = generate(
        root,
        confirm=confirm_overwrite(out),
        completer=assistant.complete_profile if assistant else None,
        fallback=assistant.dockerfile_fallback(root) if assistant else None,
        **options,
    )
    print_generation(out, result)
    ignored = check_env_ignored(out, root, result.env_ignored, ask=ask)
    return result, ignored


def generation_payload(result: GenerationResult, ignored: bool) -> dict:
    return {
        "from_existing_spec": result.from_existing_spec,
        "env_ignored": ignored,
        "exposed_contexts": result.exposed_contexts,
        **result.files.as_dict(),
    }


def run_verify(
    out: Output,
    session: VerifySession,
    assistant: Assistant | None,
    *,
    fix: bool,
    max_retries: int,
    allow_commands: bool = False,
) -> VerifyResult:
    approve = command_approval(out, allow_commands)
    repairer = build_repairer(assistant, approve) if fix else None
    result = verify_loop(session, repairer=repairer, max_retries=max_retries)
    print_result(out, result, session.root)
    return result


# --- the application ------------------------------------------------------------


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
    Target = Annotated[str, typer.Option("--target", help=t("cli.help.target"))]
    Force = Annotated[bool, typer.Option("--force", help=t("cli.help.force"))]
    NoLlm = Annotated[bool, typer.Option("--no-llm", help=t("cli.help.no_llm"))]
    Yes = Annotated[bool, typer.Option("--yes", "-y", help=t("cli.help.yes"))]
    AllowCommands = Annotated[
        bool, typer.Option("--allow-command-changes", help=t("cli.help.allow_commands"))
    ]
    Timeout = Annotated[int, typer.Option("--timeout", min=1, help=t("cli.help.timeout"))]
    MaxRetries = Annotated[
        int, typer.Option("--max-retries", min=0, help=t("cli.help.max_retries"))
    ]

    def version_callback(value: bool) -> None:
        if value:
            typer.echo(f"envup {__version__}")
            raise typer.Exit()

    @app.callback()
    def root_options(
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

    @app.command("init", help=t("cli.help.init"))
    def init_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        no_llm: NoLlm = False,
        yes: Yes = False,
        target: Target = "all",
        force: Force = False,
        max_retries: MaxRetries = 3,
        timeout: Timeout = 600,
        allow_commands: AllowCommands = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            if not yes and not out.interactive:
                raise EnvUpError("needs_yes", command="init")
            assistant = build_assistant(out, no_llm)
            out.step(t("init.step.scan"))
            profile = scan_project(root)
            if (root / SPEC_NAME).is_file():
                # envup.yaml is authoritative; nothing to decide from the scan.
                profile = None
            else:
                if assistant:
                    profile = assistant.complete_profile(root, profile)
                print_profile(out, profile)
                if not profile.services:
                    raise EnvUpError("no_services")
            if not yes and not out.confirm(t("init.confirm"), default=True):
                out.warn(t("init.cancelled"))
                return EXIT_ERROR

            out.step(t("init.step.generate"))
            options = {"target": target, "force": force}
            if profile is not None:
                options["profile"] = profile
            generated, ignored = run_generate(out, root, assistant, ask=not yes, **options)
            payload = {"generate": generation_payload(generated, ignored)}

            out.step(t("init.step.verify"))
            try:
                session = VerifySession(root, out, timeout=timeout)
            except EnvUpError as error:
                if error.exit_code == EXIT_DOCKER:
                    out.warn(t("init.generated_not_verified"))
                raise
            result = run_verify(
                out,
                session,
                assistant,
                fix=True,
                max_retries=max_retries,
                allow_commands=allow_commands,
            )
            payload["verify"] = result.as_dict(root)
            payload["llm_usage"] = print_usage(out, assistant)
            if result.ok:
                out.success(t("init.done"))
            if out.json_mode:
                out.emit_json({"ok": result.ok, **payload})
            return EXIT_OK if result.ok else EXIT_VERIFY

        execute(ctx, Options(verbose, lang, json_output), body)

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
        target: Target = "all",
        force: Force = False,
        rescan: Annotated[bool, typer.Option("--rescan", help=t("cli.help.rescan"))] = False,
        no_llm: NoLlm = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            assistant = build_assistant(out, no_llm)
            result, ignored = run_generate(
                out, root, assistant, target=target, force=force, rescan=rescan
            )
            usage = print_usage(out, assistant) if assistant else None
            out.success(t("generate.done"))
            if out.json_mode:
                payload = {"ok": True, **generation_payload(result, ignored)}
                if usage:
                    payload["llm_usage"] = usage
                out.emit_json(payload)
            return EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("verify", help=t("cli.help.verify"))
    def verify_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        max_retries: MaxRetries = 3,
        no_fix: Annotated[bool, typer.Option("--no-fix", help=t("cli.help.no_fix"))] = False,
        timeout: Timeout = 600,
        keep: Annotated[bool, typer.Option("--keep", help=t("cli.help.keep"))] = False,
        no_llm: NoLlm = False,
        allow_commands: AllowCommands = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            session = VerifySession(root, out, timeout=timeout, keep=keep)
            assistant = build_assistant(out, no_fix or no_llm)
            result = run_verify(
                out,
                session,
                assistant,
                fix=not no_fix,
                max_retries=max_retries,
                allow_commands=allow_commands,
            )
            usage = print_usage(out, assistant)
            if out.json_mode:
                out.emit_json({**result.as_dict(root), "llm_usage": usage})
            return EXIT_OK if result.ok else EXIT_VERIFY

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("up", help=t("cli.help.up"))
    def up_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        build: Annotated[bool, typer.Option("--build", help=t("cli.help.build"))] = False,
        detach: Annotated[
            bool, typer.Option("--detach", "-d", help=t("cli.help.detach"))
        ] = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            result = runtime.up(path.resolve(), out, build=build, detach=detach)
            if out.json_mode:
                out.emit_json(result)
            return EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("down", help=t("cli.help.down"))
    def down_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        volumes: Annotated[bool, typer.Option("--volumes", help=t("cli.help.volumes"))] = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            result = runtime.down(path.resolve(), out, volumes=volumes)
            if out.json_mode:
                out.emit_json(result)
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
            if out.json_mode:
                out.emit_json({"ok": not broken, "checks": [c.as_dict() for c in checks]})
            else:
                print_checks(out, checks)
            return EXIT_DOCKER if broken else EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    @app.command("commit", help=t("cli.help.commit"))
    def commit_command(
        ctx: typer.Context,
        path: ProjectPath = Path("."),
        message: Annotated[
            str, typer.Option("--message", "-m", help=t("cli.help.message"))
        ] = DEFAULT_MESSAGE,
        yes: Yes = False,
        verbose: Verbose = False,
        lang: Lang = None,
        json_output: Json = False,
    ) -> None:
        def body(out: Output) -> int:
            root = path.resolve()
            plan = plan_commit(root)
            if plan.env_tracked:
                out.warn(t("commit.env_tracked"))
            if plan.gitignore_left_out:
                out.warn(t("commit.gitignore_left_out"))
            if not plan.files:
                out.info(t("commit.nothing"))
                if out.json_mode:
                    out.emit_json({"ok": True, "committed": [], "commit": None})
                return EXIT_OK
            out.info(t("commit.files"))
            for name in plan.files:
                out.info(f"    {name}")
            if not yes:
                if not out.interactive:
                    raise EnvUpError("needs_yes", command="commit")
                if not out.confirm(t("commit.confirm")):
                    out.warn(t("commit.cancelled"))
                    return EXIT_ERROR
            revision = commit(root, plan.files, message)
            out.success(t("commit.done", revision=revision))
            if out.json_mode:
                out.emit_json({"ok": True, "committed": plan.files, "commit": revision})
            return EXIT_OK

        execute(ctx, Options(verbose, lang, json_output), body)

    return app


def _language_from_argv(argv: list[str]) -> str:
    for index, argument in enumerate(argv):
        if argument.startswith("--lang="):
            return argument.split("=", 1)[1]
        if argument == "--lang" and index + 1 < len(argv):
            return argv[index + 1]
    return os.environ.get("ENVUP_LANG", "zh")


def main(argv: list[str] | None = None) -> None:
    force_utf8()
    arguments = sys.argv[1:] if argv is None else argv
    set_lang(_language_from_argv(arguments))
    try:
        code = build_app()(args=arguments, prog_name="envup", standalone_mode=False)
    except Exception as error:
        # Click's usage errors exit with 2, which here means "Docker unavailable".
        show = getattr(error, "show", None)
        if show is not None:
            show()
            # A bare ``envup`` only prints the help, which is not a mistake.
            sys.exit(EXIT_OK if type(error).__name__ == "NoArgsIsHelpError" else EXIT_ERROR)
        if type(error).__name__ == "Abort":
            sys.exit(130)
        raise
    sys.exit(code if isinstance(code, int) else EXIT_OK)


if __name__ == "__main__":
    main()
