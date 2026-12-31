from __future__ import annotations

from dataclasses import dataclass, field
from sys import float_info
from typing import Awaitable, Callable, Literal

DEFAULT_VM_PROFILE: Literal["xian_vm_v2"] = "xian_vm_v2"

# Response-size caps: a node or paid API must not make the SDK buffer an unbounded body.
# 32 MiB leaves room for the largest legitimate answer: a full 8 MiB block is
# about 10.7 MiB of base64 in /block, and /block_results carries its outputs.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_X402_CHALLENGE_BYTES = 64 * 1024


@dataclass(frozen=True)
class TransportConfig:
    total_timeout_seconds: float = 15.0
    connect_timeout_seconds: float = 3.0
    read_timeout_seconds: float = 10.0
    connection_limit: int = 100
    dns_cache_ttl_seconds: int = 300
    max_response_bytes: int = MAX_RESPONSE_BYTES


@dataclass(frozen=True)
class RetryEvent:
    operation: Literal["read", "broadcast"]
    attempt: int
    max_attempts: int
    next_delay_seconds: float
    error: Exception


RetryCallback = Callable[[RetryEvent], object | Awaitable[object]]


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_delay_seconds: float = 0.25
    max_delay_seconds: float = 2.0
    backoff_multiplier: float = 2.0
    retry_transport_errors: bool = True
    retry_rpc_errors: bool = False
    on_retry: RetryCallback | None = None


def validate_wait_timing(
    timeout_seconds: float, poll: float, *, poll_name="poll_interval_seconds"
) -> None:
    """Reject invalid waits before an irreversible broadcast. Zero poll yields immediately."""
    if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= float_info.max:
        raise ValueError("timeout_seconds must be finite and positive")
    if type(poll) not in (int, float) or not 0 <= poll <= float_info.max:
        raise ValueError(f"{poll_name} must be finite and non-negative")


@dataclass(frozen=True)
class SubmissionConfig:
    mode: Literal["async", "checktx", "commit"] = "checktx"
    wait_for_tx: bool = False
    timeout_seconds: float = 30.0
    poll_interval_seconds: float = 0.25

    def __post_init__(self):
        validate_wait_timing(self.timeout_seconds, self.poll_interval_seconds)


@dataclass(frozen=True)
class WatcherConfig:
    mode: Literal["auto", "poll", "websocket"] = "auto"
    poll_interval_seconds: float = 1.0
    batch_limit: int = 100
    websocket_url: str | None = None
    websocket_heartbeat_seconds: float = 25.0


def watch_interval(value: float | None, default: float | None) -> float:
    delay = default if value is None else value
    if type(delay) not in (int, float) or not 0 < delay <= float_info.max:
        raise ValueError("poll_interval_seconds must be finite and positive")
    return delay


def watch_batch_limit(value: int | None, default: int | None) -> int:
    limit = default if value is None else value
    if type(limit) is not int or limit <= 0:
        raise ValueError("batch limit must be a positive integer")
    return limit


@dataclass(frozen=True)
class XianClientConfig:
    transport: TransportConfig = field(default_factory=TransportConfig)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    submission: SubmissionConfig = field(default_factory=SubmissionConfig)
    watcher: WatcherConfig = field(default_factory=WatcherConfig)
    vm_profile: Literal["xian_vm_v1", "xian_vm_v2"] = DEFAULT_VM_PROFILE
    graphql_url: str | None = None

    def __post_init__(self):
        if self.vm_profile not in ("xian_vm_v1", "xian_vm_v2"):
            raise ValueError(f"Unsupported VM profile: {self.vm_profile}")
