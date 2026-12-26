"""Private worker executable; stdout belongs exclusively to JSON-RPC."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.resources
import logging
import os
import sys
import time

from .contracts import (
    MAX_FRAME_BYTES,
    OwnedResource,
    PluginDefinition,
    PluginError,
    load_object,
    validate,
)
from .logging import LoggingSession, log_context
from .rpc import RpcPeer
from .runtime import RuntimeContext, call_context, resolve
from .tracing import configure_tracing


class Worker:
    def __init__(self, entrypoint):
        self.entrypoint, self.definition, self.plugin, self.context = (
            entrypoint,
            None,
            None,
            None,
        )
        self.peer = None
        self.logging = None
        self.local_log_level = logging.INFO
        self.framed_logs = False
        self.lifecycle_lock = asyncio.Lock()

    def describe(self):
        if self.definition is None:
            value = load_object(self.entrypoint)
            if not isinstance(value, PluginDefinition):
                raise PluginError(
                    "invalid_definition", "Entry point must export a PluginDefinition"
                )
            self.definition = value
        documents = {}
        assets = {}
        for resource in self.definition.resources:
            if resource.kind == "llms.document":
                package = importlib.resources.files(resource.data["package"])
                text = package.joinpath(resource.data["path"]).read_text(
                    encoding="utf-8"
                )
                if len(text.encode()) > 256 * 1024:
                    raise PluginError("document_too_large", "Document exceeds 256 KiB")
                documents[resource.id] = text
            elif resource.kind == "mcp.resource" and resource.data.get("path"):
                from .mcp import read_asset

                assets[resource.id] = read_asset(self.entrypoint, resource)
        return {
            **({"mcp_assets": assets} if assets else {}),
            "protocol": 1,
            "definition": self.definition.model_dump(mode="json"),
            "documents": documents,
        }

    async def handle(self, method, params):
        attributes = {"toolframe.operation": method}
        for key, attribute in (
            ("service", "toolframe.service.name"),
            ("method", "toolframe.method.name"),
        ):
            if isinstance(params.get(key), str):
                attributes[attribute] = params[key][:256]
        context = params.get("context")
        if isinstance(context, dict) and isinstance(context.get("root_id"), str):
            attributes["toolframe.root.id"] = context["root_id"][:128]
        with log_context(attributes, replace=True):
            started = time.monotonic()
            if self.context and method == "runtime.invoke":
                self.context.log.debug("Plugin call started")
            try:
                result = await self._handle(method, params)
            except Exception as error:
                if self.context:
                    self.context.log.error(
                        "Plugin operation failed",
                        extra={
                            "error.type": error.code
                            if isinstance(error, PluginError)
                            else type(error).__name__,
                        },
                    )
                raise
            if self.context and method == "runtime.invoke":
                self.context.log.debug(
                    "Plugin call completed",
                    extra={
                        "toolframe.duration_ms": (time.monotonic() - started) * 1000,
                    },
                )
            return result

    async def _handle(self, method, params):
        if method == "runtime.describe":
            if self.peer.tracing is None:
                self.peer.tracing = configure_tracing(
                    "toolframe.worker", params.get("tracing", {}), install_global=True
                )
            if self.logging is None:
                local = params.get("local_logging")
                self.framed_logs = isinstance(local, dict)
                if self.framed_logs and local.get("debug") is True:
                    self.local_log_level = logging.DEBUG
                self.logging = LoggingSession(
                    logging.getLogger(),
                    params.get("logging", params.get("tracing", {})),
                    tracing=self.peer.tracing,
                    local_level=self.local_log_level,
                    framed=self.framed_logs,
                )
            report = self.describe()
            self.logging.attributes.setdefault(
                "toolframe.plugin.id", self.definition.id
            )
            if self.framed_logs:
                report["framed_logs"] = True
            return report
        if method == "runtime.activate":
            async with self.lifecycle_lock:
                if self.plugin:
                    raise PluginError("already_active", "Worker has already activated")
                self.describe()
                validate(self.definition.config_schema, params.get("config", {}))
                self.context = RuntimeContext(
                    self.peer,
                    plugin_id=self.definition.id,
                    generation=params["generation"],
                    config=params.get("config"),
                    state_directory=params.get("state_directory"),
                    private_secrets=params.get("private_secrets"),
                    endpoints=params.get("endpoints"),
                    local_log_level=self.local_log_level,
                )
                factory = load_object(self.definition.factory)
                self.plugin = await resolve(factory(self.context))
                token = call_context.set(params.get("context", {}))
                try:
                    await self.plugin.activate()
                    health = await self.plugin.health()
                    self.context.log.info("Plugin activated")
                    return health
                finally:
                    call_context.reset(token)
        if not self.plugin:
            raise PluginError("not_active", "Worker is not active")
        if method == "runtime.invoke":
            service, name, payload = (
                params["service"],
                params["method"],
                params.get("params", {}),
            )
            specification = self.definition.services.get(service)
            if specification is None or name not in specification.methods:
                raise PluginError(
                    "method_not_found", f"Unknown method {service}/{name}"
                )
            method_spec = specification.methods[name]
            validate(method_spec.input_schema, payload)
            token = call_context.set(params.get("context", {}))
            try:
                result = await self.plugin.invoke(service, name, payload)
                validate(method_spec.output_schema, result)
                return result
            finally:
                call_context.reset(token)
        if method == "runtime.health":
            token = call_context.set(params.get("context", {}))
            try:
                health = await self.plugin.health()
            finally:
                call_context.reset(token)
            if self.context.task_errors:
                return {"runtime": "failed", "errors": list(self.context.task_errors)}
            return health
        async with self.lifecycle_lock:
            if method == "runtime.quiesce":
                await self.plugin.quiesce()
            elif method == "runtime.resume":
                await self.plugin.resume()
            elif method == "runtime.dispose":
                try:
                    await self.plugin.dispose()
                finally:
                    await self.context.close()
                self.plugin = None
            elif method == "provider.prepare":
                return await self.plugin.prepare(
                    [OwnedResource.model_validate(x) for x in params["resources"]],
                    params["epoch"],
                )
            elif method == "provider.commit":
                return await self.plugin.commit(params["epoch"])
            elif method == "provider.published":
                return await self.plugin.published(params["epoch"])
            elif method == "provider.abort":
                return await self.plugin.abort(params["epoch"])
            else:
                raise PluginError(
                    "method_not_found", f"Unknown control method {method}"
                )
        return {}


async def run(entrypoint):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_FRAME_BYTES)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    # Duplicate the protocol FD, then send accidental print()/library stdout to stderr.
    protocol_output = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    transport, protocol = await loop.connect_write_pipe(
        lambda: asyncio.streams.FlowControlMixin(loop=loop), protocol_output
    )
    writer = asyncio.StreamWriter(transport, protocol, None, loop)
    worker = Worker(entrypoint)
    peer = RpcPeer(reader, writer, worker.handle)
    worker.peer = peer
    try:
        await peer.run()
    finally:
        # Losing the parent is terminal: dispose without accepting another owner.
        if worker.plugin:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(10):
                    await worker.plugin.dispose()
        if worker.context:
            await worker.context.close()
        if worker.logging:
            worker.logging.close()
        if peer.tracing:
            await asyncio.to_thread(peer.tracing.shutdown)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--entrypoint", required=True)
    parser.add_argument("--host-token", help=argparse.SUPPRESS)
    args = parser.parse_args()
    asyncio.run(run(args.entrypoint))


if __name__ == "__main__":
    main()
