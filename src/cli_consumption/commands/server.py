"""HTTP server and MCP stdio commands."""

import os
import re
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Annotated, Protocol, cast

import typer

from cli_consumption.commands._common import _open_database


class _ServerProcess(Protocol):
    should_exit: bool

    def run(self) -> None: ...


def mcp_command(
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="Path to an existing local SQLite usage database.",
        ),
    ] = "cli-consumption.sqlite",
    share_safe: Annotated[
        bool, typer.Option(help="Pseudonymize project, model, and tool labels.")
    ] = False,
) -> None:
    """Serve local usage aggregates over MCP stdio without collecting."""
    try:
        from cli_consumption.mcp_server import run_mcp
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        typer.echo("Install cli-consumption[mcp] to enable this command.", err=True)
        raise typer.Exit(2) from None
    try:
        run_mcp(database, share_safe=share_safe)
    except Exception:  # Paths and SQLite errors can contain private values.
        typer.echo(
            "mcp_unavailable: expected a current local SQLite database.", err=True
        )
        raise typer.Exit(2) from None


@dataclass(frozen=True, slots=True)
class _MetricsClientTokens:
    tokens: dict[str, str]
    env_names: frozenset[str]


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def _metrics_client_tokens(
    specs: list[str], label_pattern: re.Pattern[str], other_tokens: set[str | None]
) -> _MetricsClientTokens:
    """Resolve ``LABEL=ENV_VAR`` specs without echoing values in errors."""
    pairs = [spec.partition("=") for spec in specs]
    if any(
        not separator
        or label_pattern.fullmatch(label) is None
        or _ENV_NAME.fullmatch(env_name) is None
        for label, separator, env_name in pairs
    ):
        raise typer.BadParameter(
            "--metrics-client must be LABEL=ENV_VAR with a lowercase label of "
            "at most 32 characters and an environment variable name."
        )
    # Check before any message quotes a label, which could be a mistyped token.
    configured = other_tokens | {os.environ.get(name) for *_, name in pairs}
    if any(label in configured for label, *_ in pairs):
        raise typer.BadParameter("--metrics-client labels must differ from tokens.")
    tokens: dict[str, str] = {}
    env_names: set[str] = set()
    for label, _, env_name in pairs:
        if label in tokens or env_name in env_names:
            raise typer.BadParameter(
                f"--metrics-client {label!r} repeats a label or environment variable."
            )
        value = os.environ.get(env_name)
        if not value:
            raise typer.BadParameter(
                f"--metrics-client {label!r} names an unset or empty environment "
                "variable."
            )
        tokens[label] = value
        env_names.add(env_name)
    return _MetricsClientTokens(tokens, frozenset(env_names))


def serve(
    database: Annotated[
        str,
        typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE"),
    ] = "cli-consumption.sqlite",
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8765,
    token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the ingestion bearer token."
        ),
    ] = "CLI_CONSUMPTION_API_TOKEN",  # noqa: S107
    read_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the reporting read bearer token."
        ),
    ] = "CLI_CONSUMPTION_READ_TOKEN",  # noqa: S107
    export_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the reporting export bearer token."
        ),
    ] = "CLI_CONSUMPTION_EXPORT_TOKEN",  # noqa: S107
    layout_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the dashboard layout mutation token."
        ),
    ] = "CLI_CONSUMPTION_LAYOUT_TOKEN",  # noqa: S107
    metrics_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the OTLP metrics bearer token."
        ),
    ] = "CLI_CONSUMPTION_METRICS_TOKEN",  # noqa: S107
    metrics_client: Annotated[
        list[str] | None,
        typer.Option(
            "--metrics-client",
            envvar="CLI_CONSUMPTION_METRICS_CLIENTS",
            help=(
                "Additional OTLP metrics client as LABEL=ENV_VAR, where ENV_VAR "
                "holds its bearer token. Repeat for each client."
            ),
        ),
    ] = None,
    otlp_identity: Annotated[
        str,
        typer.Option(help="OTLP identity storage: off (default), hmac, or raw."),
    ] = "off",
    budgets_config: Annotated[
        Path | None,
        typer.Option(
            "--budgets-config", help="Publish a summary from this operator budget file."
        ),
    ] = None,
    front: Annotated[
        bool,
        typer.Option(help="Also run the bundled persistent Next.js dashboard."),
    ] = False,
    front_host: Annotated[
        str,
        typer.Option(help="Loopback address for the bundled dashboard."),
    ] = "127.0.0.1",
    front_port: Annotated[
        int,
        typer.Option(help="Port for the bundled dashboard."),
    ] = 3000,
    front_password_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the dashboard login password."
        ),
    ] = "CLI_CONSUMPTION_DASHBOARD_PASSWORD",  # noqa: S107
) -> None:
    """Run the central HTTP collector and optionally its dashboard."""
    import secrets

    from cli_consumption.storage import MissingOptionalDependencyError
    from cli_consumption.usage_report import UsageQueryError

    try:
        import uvicorn

        from cli_consumption.api import METRICS_CLIENT_LABEL, create_app
    except ModuleNotFoundError:
        raise typer.BadParameter(
            "serve requires FastAPI and Uvicorn; reinstall cli-consumption"
        ) from None

    if front and front_host not in {"127.0.0.1", "localhost", "::1"}:
        raise typer.BadParameter("--front-host must be a loopback address.")
    if front and port == front_port:
        raise typer.BadParameter("--port and --front-port must be different.")
    if not 1 <= port <= 65535 or not 1 <= front_port <= 65535:
        raise typer.BadParameter("Server ports must be between 1 and 65535.")

    token = os.environ.get(token_env)
    read_token = os.environ.get(read_token_env)
    export_token = os.environ.get(export_token_env)
    layout_token = os.environ.get(layout_token_env) or None
    metrics_clients = _metrics_client_tokens(
        metrics_client or [],
        METRICS_CLIENT_LABEL,
        {
            token,
            read_token,
            export_token,
            layout_token,
            os.environ.get(metrics_token_env),
        },
    )
    if metrics_token_env in metrics_clients.env_names:
        # Removing such a client would silently re-enable its token as default.
        raise typer.BadParameter(
            "--metrics-client cannot use the single metrics token variable."
        )
    metrics_token = os.environ.get(metrics_token_env)
    if any(value == "" for value in (token, read_token, export_token, metrics_token)):
        raise typer.BadParameter(
            "Configured token environment variables must be non-empty."
        )
    metrics_enabled = metrics_token is not None or bool(metrics_clients.tokens)
    if otlp_identity not in {"off", "hmac", "raw"}:
        raise typer.BadParameter("--otlp-identity must be off, hmac, or raw.")
    if otlp_identity != "off" and not metrics_enabled:
        raise typer.BadParameter("--otlp-identity requires a configured metrics token.")
    identity_key = None
    if otlp_identity == "hmac":
        identity_key = os.environ.get("CLI_CONSUMPTION_IDENTITY_KEY", "")
        if len(identity_key.encode()) < 32:
            raise typer.BadParameter(
                "--otlp-identity hmac requires CLI_CONSUMPTION_IDENTITY_KEY "
                "with at least 32 bytes."
            )
    if front:
        read_token = read_token or secrets.token_urlsafe(32)
        export_token = export_token or secrets.token_urlsafe(32)
        layout_token = layout_token or secrets.token_urlsafe(32)
    if (
        token is None
        and read_token is None
        and export_token is None
        and layout_token is None
        and not metrics_enabled
        and host not in {"127.0.0.1", "localhost", "::1"}
    ):
        raise typer.BadParameter(
            "Set at least one configured token environment variable before exposing "
            "the service beyond localhost."
        )
    if (
        token is None
        and read_token is None
        and export_token is None
        and layout_token is None
        and not metrics_enabled
    ):
        typer.echo(
            "Warning: service authentication is disabled on localhost.", err=True
        )
    budgets = None
    if budgets_config is not None:
        from cli_consumption.budget import load_budgets

        try:
            budgets = load_budgets(budgets_config, collector=True)
        except UsageQueryError:
            raise typer.BadParameter(
                "budget_config_invalid", param_hint="--budgets-config"
            ) from None
        if read_token is None and export_token is None:
            typer.echo("Warning: budget_summary_requires_read_token", err=True)
    engine = _open_database(database)
    try:
        if metrics_enabled:
            try:
                application = create_app(
                    engine,
                    token,
                    read_token=read_token,
                    export_token=export_token,
                    layout_token=layout_token,
                    metrics_token=metrics_token,
                    metrics_clients=metrics_clients.tokens,
                    metrics_identity=otlp_identity,
                    identity_key=identity_key,
                    budgets=budgets,
                )
            except MissingOptionalDependencyError as error:
                raise typer.BadParameter(str(error)) from None
            except ValueError as error:
                # Messages name only non-secret labels.
                raise typer.BadParameter(str(error)) from None
        else:
            application = create_app(
                engine,
                token,
                read_token=read_token,
                export_token=export_token,
                layout_token=layout_token,
                budgets=budgets,
            )
        if not front:
            uvicorn.run(application, host=host, port=port, access_log=False)
            return
        _serve_with_frontend(
            uvicorn,
            application,
            host=host,
            port=port,
            front_host=front_host,
            front_port=front_port,
            front_password_env=front_password_env,
            read_token=cast(str, read_token),
            export_token=cast(str, export_token),
            layout_token=cast(str, layout_token),
        )
    finally:
        engine.dispose()


def _serve_with_frontend(
    uvicorn: ModuleType,
    application: object,
    *,
    host: str,
    port: int,
    front_host: str,
    front_port: int,
    front_password_env: str,
    read_token: str,
    export_token: str,
    layout_token: str,
) -> None:
    import secrets

    from cli_consumption.frontend import (
        FrontendRuntimeError,
        find_node_runtime,
        frontend_environment,
        materialize_frontend_runtime,
        start_frontend,
        stop_frontend,
    )

    password = os.environ.get(front_password_env)
    if password is None:
        password = typer.prompt("Dashboard password", hide_input=True)
    if len(password) < 12:
        raise typer.BadParameter(
            f"{front_password_env} must contain at least 12 characters."
        )
    session_secret = os.environ.get("CLI_CONSUMPTION_SESSION_SECRET")
    if session_secret is not None and len(session_secret.encode("utf-8")) < 32:
        raise typer.BadParameter(
            "CLI_CONSUMPTION_SESSION_SECRET must contain at least 32 bytes."
        )
    session_secret = session_secret or secrets.token_urlsafe(32)
    api_host = {
        "0.0.0.0": "127.0.0.1",  # noqa: S104 - converts an explicit bind address
        "::": "::1",
    }.get(host, host)
    api_origin = _http_origin(api_host, port)
    front_origin = _http_origin(front_host, front_port)

    try:
        node = find_node_runtime()
        environment = frontend_environment(
            api_url=api_origin,
            origin=front_origin,
            host=front_host,
            port=front_port,
            password=password,
            read_token=read_token,
            export_token=export_token,
            layout_token=layout_token,
            session_secret=session_secret,
        )
        with materialize_frontend_runtime() as runtime:
            frontend = start_frontend(node, runtime, environment)
            typer.echo(f"Dashboard: {front_origin}")
            _supervise_servers(
                uvicorn,
                application,
                frontend,
                host=host,
                port=port,
                stop_frontend=stop_frontend,
            )
    except FrontendRuntimeError as error:
        messages = {
            "frontend_node_missing": "serve --front requires Node.js 20.9 or newer.",
            "frontend_node_invalid": "The Node.js runtime could not be validated.",
            "frontend_node_unsupported": (
                "serve --front requires Node.js 20.9 or newer."
            ),
            "frontend_runtime_missing": "The bundled dashboard runtime is missing.",
            "frontend_runtime_invalid": "The bundled dashboard runtime is invalid.",
            "frontend_start_failed": "The bundled dashboard could not be started.",
            "frontend_stop_failed": "The bundled dashboard could not be stopped.",
        }
        typer.echo(f"Error: {messages[str(error)]}", err=True)
        raise typer.Exit(1) from None


def _supervise_servers(
    uvicorn: ModuleType,
    application: object,
    frontend: subprocess.Popen[bytes],
    *,
    host: str,
    port: int,
    stop_frontend: Callable[[subprocess.Popen[bytes]], None],
) -> None:
    server = uvicorn.Server(
        uvicorn.Config(application, host=host, port=port, access_log=False)
    )
    failures: list[BaseException] = []

    def run_backend() -> None:
        try:
            server.run()
        except BaseException as error:
            failures.append(error)

    backend = threading.Thread(target=run_backend, name="cli-consumption-api")
    backend.start()
    frontend_failed = False
    try:
        while backend.is_alive() and frontend.poll() is None:
            backend.join(timeout=0.1)
        frontend_failed = frontend.poll() is not None and backend.is_alive()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        stop_frontend(frontend)
        backend.join(timeout=10)
    if backend.is_alive() or failures:
        typer.echo("Error: The API server stopped unexpectedly.", err=True)
        raise typer.Exit(1)
    if frontend_failed:
        typer.echo("Error: The dashboard server stopped unexpectedly.", err=True)
        raise typer.Exit(1)


def _http_origin(host: str, port: int) -> str:
    rendered_host = f"[{host}]" if ":" in host else host
    return f"http://{rendered_host}:{port}"
