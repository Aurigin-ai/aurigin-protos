"""Scenario-driven gRPC simulator for DeepfakeDetection.DetectDeepfake.

Loads YAML scenarios from a directory at startup, validates each against
the JSON Schema in `examples/scenarios/scenario.schema.json`, and serves
them per session.

Client selects a scenario via the `x-scenario-id` request metadata header.
If the header is missing or names an unknown scenario, the server falls
back to the scenario whose id matches `SIM_SCENARIO_DEFAULT` (default `default`).

Env vars — names of the real aurigin-deepfake where it has the setting,
`SIM_` for simulator-only ones:
    GRPC_PORT             gRPC listen port                          (default 50051)
    TLS_MODE              none | tls | mtls; unset = TLS if the example certs exist
    TLS_CERT / TLS_KEY / TLS_CLIENT_CA   PEM paths (default examples/certs/)
    MODEL_NAME            echoed on CreateSessionResponse           (default "aurigin/fake_or_real")
    MODEL_REVISION        echoed as model_version                   (default "sim-<scenario id>")
    SIM_SCENARIOS_DIR     directory of *.yaml scenarios             (default <repo>/examples/scenarios)
    SIM_SCENARIO_DEFAULT  id of the fallback scenario               (default "default")
    SIM_LOG_ANALYSES      log one line per AnalysisResult           (default off)
"""

from __future__ import annotations

import asyncio
import signal
import sys
from pathlib import Path

import grpc
from aurigin.deepfake_detection.v1 import deepfake_detection_pb2_grpc as pb_grpc
from aurigin_simulator_common import (
    env_str,
    grpc_port,
    grpc_server_credentials,
    log_incoming,
    log_startup,
    server_tls,
)

from .sim import Scenario, load_scenarios, run_session

# Default paths resolve to the shared examples/ tree (scenarios + certs live
# with the client examples so both language sims can reference them). The
# Docker image overrides both via env — SIM_SCENARIOS_DIR points at the baked-in
# /scenarios volume, and certs typically arrive via a mounted volume.
# Walk from the package file:
#   deepfake_simulator_service/server.py
#     → parents[0] = deepfake_simulator_service/
#     → parents[1] = src/
#     → parents[2] = deepfake/
#     → parents[3] = simulator/
#     → parents[4] = examples/
_EXAMPLES_DIR = Path(__file__).resolve().parents[4]
DEFAULT_SCENARIOS_DIR = _EXAMPLES_DIR / "scenarios"
DEFAULT_TLS_DIR = _EXAMPLES_DIR / "certs"


def _pick_scenario(
    metadata: tuple[tuple[str, str], ...],
    scenarios: dict[str, Scenario],
    default_id: str,
) -> tuple[Scenario, str | None]:
    """Return (chosen_scenario, requested_id_if_present)."""
    requested = next((v for k, v in metadata if k.lower() == "x-scenario-id"), None)
    if requested and requested in scenarios:
        return scenarios[requested], requested
    return scenarios[default_id], requested


class DeepfakeDetectionImpl(pb_grpc.DeepfakeDetectionServicer):
    def __init__(
        self,
        scenarios: dict[str, Scenario],
        default_id: str,
        model_name: str,
        model_version: str,
    ) -> None:
        self._scenarios = scenarios
        self._default_id = default_id
        self._model_name = model_name
        self._model_version = model_version

    async def DetectDeepfake(self, request_iterator, context):  # noqa: N802 - gRPC RPC name
        scenario, requested = _pick_scenario(
            context.invocation_metadata(), self._scenarios, self._default_id,
        )
        # Log the inbound call before the runner starts so the operator sees
        # *which* scenario the client asked for (and whether we honored it or
        # fell back to the default). The runner's `start` line lands ~1 RTT
        # later with the generated session id once CreateSessionResponse is
        # written.
        peer = context.peer() if context else "?"
        if requested is None:
            log_incoming(peer, scenario=scenario.id, requested="none (default)")
        elif requested == scenario.id:
            log_incoming(peer, scenario=scenario.id)
        else:
            log_incoming(peer, scenario=scenario.id, requested=f"{requested!r} unknown (default)")
        async for response in run_session(
            scenario,
            request_iterator,
            context,
            model_name=self._model_name,
            model_version=self._model_version,
        ):
            yield response


async def _serve_async(
    port: int,
    scenarios_dir: Path,
    default_id: str,
    model_name: str,
    model_version: str,
) -> None:
    scenarios = load_scenarios(scenarios_dir)
    if default_id not in scenarios:
        raise SystemExit(
            f"Default scenario id '{default_id}' not found in {scenarios_dir}. "
            f"Available: {sorted(scenarios)}"
        )
    server = grpc.aio.server()
    pb_grpc.add_DeepfakeDetectionServicer_to_server(
        DeepfakeDetectionImpl(
            scenarios,
            default_id,
            model_name=model_name,
            model_version=model_version,
        ),
        server,
    )

    tls = server_tls(DEFAULT_TLS_DIR)
    creds = grpc_server_credentials(tls)
    if creds is not None:
        server.add_secure_port(f"[::]:{port}", creds)
    else:
        server.add_insecure_port(f"[::]:{port}")
    await server.start()
    # Match runner.py's _log: write to stderr + explicit flush so process
    # supervisors (uv, hatch entry-point shim, just) don't swallow startup
    # output before the loop returns to handle requests.
    log_startup(
        "DeepfakeDetection",
        port,
        tls=f"{tls.mode} ({tls.label})",
        # Revision per session: MODEL_REVISION, else sim-<scenario id>.
        model=f"{model_name}@{model_version or 'sim-<scenario>'}",
        sim_scenario_default=default_id,
        scenarios=len(scenarios),
        sim_scenarios_dir=scenarios_dir,
    )

    # Install SIGINT/SIGTERM handlers that flip a shutdown event. This lets
    # Ctrl-C unwind through the loop cleanly: we wait for either the server
    # to terminate on its own (it won't, normally) or for a signal, then call
    # server.stop() with a small grace window for in-flight RPCs to finish.
    # Without this, asyncio.run() cancels every coroutine mid-flight and the
    # gRPC handler tears down with a noisy AbortError + Event-loop-is-closed
    # warning during __del__.
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _request_shutdown(signame: str) -> None:
        if not shutdown_event.is_set():
            print(f"\nReceived {signame}, shutting down...", file=sys.stderr, flush=True)
            shutdown_event.set()

    for sig, name in ((signal.SIGINT, "SIGINT"), (signal.SIGTERM, "SIGTERM")):
        loop.add_signal_handler(sig, _request_shutdown, name)

    await shutdown_event.wait()
    # 2 s drain window — long enough for the typical per-session timeline
    # to push its FinalResult, short enough that Ctrl-C feels snappy.
    await server.stop(grace=2.0)
    print("DeepfakeDetection simulator stopped.", file=sys.stderr, flush=True)


def serve(port: int | None = None) -> None:
    port = grpc_port(50051) if port is None else port
    scenarios_dir = Path(env_str("SIM_SCENARIOS_DIR", str(DEFAULT_SCENARIOS_DIR)))
    default_id = env_str("SIM_SCENARIO_DEFAULT", "default")
    # Real aurigin-deepfake names; the revision is reported as model_version.
    model_name = env_str("MODEL_NAME", "aurigin/fake_or_real")
    model_version = env_str("MODEL_REVISION")  # empty → sim-<scenario id>, per session
    # We deliberately do NOT use asyncio.run() here. Its Runner installs its
    # own SIGINT handler at the Python signal.signal() level, which races our
    # loop.add_signal_handler in _serve_async — the result is a CancelledError
    # injected into server.stop() mid-shutdown and the noisy traceback that
    # this whole rework is meant to eliminate. Driving the loop manually keeps
    # add_signal_handler as the only SIGINT path.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _serve_async(port, scenarios_dir, default_id, model_name, model_version)
        )
    finally:
        loop.close()


if __name__ == "__main__":
    serve()
