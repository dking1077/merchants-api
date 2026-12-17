from __future__ import annotations
import contextvars
import logging
from prometheus_client import Counter, Histogram
from app.core.config import settings

request_id_context: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id",
    default="-",
)

REQUESTS = Counter(
    "merchants_api_requests_total",
    "Total requests",
    ["method", "path", "status"],
)

LATENCY = Histogram(
    "merchants_api_request_latency_seconds",
    "Request latency in seconds",
    ["method", "path"],
    buckets=settings.metrics_latency_buckets,
)


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_context.get()
        return True


def setup_logging() -> logging.Logger:
    root = logging.getLogger()

    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s request_id=%(request_id)s %(message)s",
        )

    request_filter = RequestIdFilter()
    for handler in root.handlers:
        handler.addFilter(request_filter)

    root.setLevel(logging.INFO)
    return logging.getLogger("merchants_api")
