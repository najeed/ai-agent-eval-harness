import logging
import os
import sys

from .events import CoreEvents, Event
from .plugins import BaseEvalPlugin

logger = logging.getLogger(__name__)


class OTelTelemetryBridge(BaseEvalPlugin):
    """
    Standardized OpenTelemetry Telemetry Bridge.
    Intercepts core system events and maps them to OpenTelemetry Semantic Conventions.
    """

    _subscribed = False

    def __init__(self, *, event_bus=None, initialize_provider=True):
        self._event_bus = event_bus
        if initialize_provider:
            self._initialize_otel()
        if event_bus is not None:
            event_bus.subscribe(self.handle_event)
            return

        if not OTelTelemetryBridge._subscribed:
            from . import events

            events.subscribe(self.handle_event)
            OTelTelemetryBridge._subscribed = True

    def cleanup(self):
        if self._event_bus is not None:
            self._event_bus.unsubscribe(self.handle_event)
            self._event_bus = None

    def _initialize_otel(self):
        """Initializes the global TracerProvider if OTLP endpoint is configured."""
        otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        service_name = os.getenv("OTEL_SERVICE_NAME", "agentv-core")

        if not otlp_endpoint:
            return

        try:
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,  # type: ignore[import-not-found]
            )
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as err:
            sys.stderr.write(
                f"   [OTel Bridge] Required OTel packages missing for OTLP exporter: {err}. "
                "Install via 'pip install opentelemetry-exporter-otlp-proto-grpc'.\n"
            )
            return

        try:
            try:
                provider = trace.get_tracer_provider()
                if hasattr(provider, "shutdown"):
                    return
            except Exception as _e:
                logger.debug("Tracer provider check skipped: %s", _e, exc_info=True)

            resource = Resource.create(attributes={"service.name": service_name})
            provider = TracerProvider(resource=resource)
            processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint))
            provider.add_span_processor(processor)
            trace.set_tracer_provider(provider)
        except Exception as e:
            logging.getLogger(__name__).debug(
                "Failure in OTelTelemetryBridge._initialize_otel", exc_info=True
            )
            sys.stderr.write(f"   [OTel Bridge] OTLP Initialization failed: {e}\n")

    def handle_event(self, event: Event):
        """Standard listener callback to map AgentV events to active OTel Spans."""
        try:
            from opentelemetry import trace

            ev_name = event.name
            ev_data = event.data

            # Map events to OTel Spans or Events on active Spans
            if ev_name in (CoreEvents.TOOL_CALL, CoreEvents.EXTERNAL_TOOL_CALL):
                current_span = trace.get_current_span()
                if current_span and current_span.is_recording():
                    span_event_name = (
                        "tool.call" if ev_name == CoreEvents.TOOL_CALL else "external_tool.call"
                    )
                    current_span.add_event(
                        span_event_name,
                        {
                            "tool.name": str(
                                ev_data.get("tool") or ev_data.get("name") or "unknown"
                            ),
                            "tool.arguments": str(ev_data.get("arguments", {})),
                            "source": str(ev_data.get("source", "sandbox")),
                            "provenance": str(ev_data.get("provenance", "authoritative")),
                        },
                    )
            elif ev_name in (CoreEvents.TOOL_RESULT, CoreEvents.EXTERNAL_TOOL_RESULT):
                current_span = trace.get_current_span()
                if current_span and current_span.is_recording():
                    span_event_name = (
                        "tool.result"
                        if ev_name == CoreEvents.TOOL_RESULT
                        else "external_tool.result"
                    )
                    current_span.add_event(
                        span_event_name,
                        {
                            "tool.name": str(
                                ev_data.get("tool") or ev_data.get("name") or "unknown"
                            ),
                            "tool.result": str(ev_data.get("result", "")),
                            "source": str(ev_data.get("source", "sandbox")),
                            "provenance": str(ev_data.get("provenance", "authoritative")),
                        },
                    )
            elif ev_name == CoreEvents.ERROR:
                current_span = trace.get_current_span()
                if current_span and current_span.is_recording():
                    current_span.set_attribute("error", True)
                    current_span.add_event(
                        "error",
                        {
                            "error.message": ev_data.get("message", ""),
                            "error.traceback": ev_data.get("traceback", ""),
                        },
                    )
        except Exception as _e:
            logger.debug("OTel handle_event skipped: %s", _e, exc_info=True)
