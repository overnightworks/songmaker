"""Report the busiest API and sign-in rate-limit windows of one E2E run from the request lines.

The E2E stack's ``IP_RATE_LIMIT`` override is sized from the API peak and its
``SIGN_IN_RATE_LIMIT`` from the sign-in peak, so the CI workflow prints both after
every Playwright run instead of trusting a dated measurement. Each budget is
measured over its own window. Run inside the web container, where the rate-limit
policy that classifies each path is importable:

    docker compose --project-directory . -f docker/docker-compose.test.yml \\
        logs --no-color --no-log-prefix songmaker-web \\
        | docker compose --project-directory . -f docker/docker-compose.test.yml \\
            exec -T songmaker-web /app/.venv/bin/python \\
            scripts/e2e_rate_window.py

A request line carries the route template, never the path, so the policy classifies
the template. A build asset's line names the asset mount instead of the file, and is not
counted, as the policy exempts the files below that mount. A request no route answered
(a page document, an unknown address) has no template and is not counted. The rate
limiter runs before the session gate, so a signed-out request the gate refuses (a 302 to
sign-in, a 401) spent budget though no route answered it; its line names no path to
classify, so the peak counts it against the API budget. A request the limiter refused is
logged, since the request line sits outside it, but the refusal answers before routing and
has no route, so the peak does not count it.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from logline import REQUEST_EVENT
from webauth.policies import RateLimitBudget, RateLimitPolicy

from songmaker_cli.request_policies import (
    SIGN_IN_PATHS,
    STATIC_ASSET_PREFIX,
    build_rate_limit_policy,
)
from songmaker_cli.settings import get_settings

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# The paths the webauth installer spends the policy's sign-in budget on; the policy built
# here is the one before installation, which does not know them yet.
SIGN_IN_BUDGET_PATHS: Final = frozenset(
    {SIGN_IN_PATHS.start, SIGN_IN_PATHS.callback, SIGN_IN_PATHS.logout_path},
)


# The route a request line names for every build asset: the mount the asset prefix lies below.
ASSET_MOUNT_ROUTE: Final = STATIC_ASSET_PREFIX.removesuffix("/")


# The answers of the session gate to a request without a live session; no route answered them.
SESSION_GATE_REFUSAL_STATUSES: Final = frozenset({HTTPStatus.FOUND, HTTPStatus.UNAUTHORIZED})


@dataclass(frozen=True)
class RequestRecord:
    at: datetime
    client_ip: str
    route: str | None


@dataclass(frozen=True)
class WindowPeak:
    client_ip: str
    request_count: int
    starts_at: datetime


def parse_request_record(line: str) -> RequestRecord | None:
    """The request a JSON log line carries if a route or the session gate answered it; else None."""
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict) or entry.get("event") != REQUEST_EVENT:
        return None
    route = entry.get("route")
    if not route and entry.get("status") not in SESSION_GATE_REFUSAL_STATUSES:
        return None
    return RequestRecord(
        at=datetime.fromisoformat(entry["ts"]),
        client_ip=entry["ip"],
        route=route or None,
    )


def budget_spent_by(record: RequestRecord, policy: RateLimitPolicy) -> RateLimitBudget | None:
    if record.route is None:
        return policy.default
    if record.route == ASSET_MOUNT_ROUTE or policy.is_exempt(record.route):
        return None
    if record.route in SIGN_IN_BUDGET_PATHS:
        return policy.sign_in
    return policy.budget_for(record.route)


def busiest_window_of_one_client(
    client_ip: str, times: Sequence[datetime], window: timedelta,
) -> WindowPeak:
    peak = WindowPeak(client_ip, 0, times[0])
    first = 0
    for last, at in enumerate(times):
        while at - times[first] >= window:
            first += 1
        if last - first + 1 > peak.request_count:
            peak = WindowPeak(client_ip, last - first + 1, times[first])
    return peak


def busiest_window(
    lines: Iterable[str], policy: RateLimitPolicy, budget: RateLimitBudget,
) -> WindowPeak | None:
    """The most requests spending ``budget`` one client sent inside one of its windows."""
    window = timedelta(seconds=budget.window_seconds)
    times_by_client: dict[str, list[datetime]] = defaultdict(list)
    for line in lines:
        record = parse_request_record(line)
        if record is not None and budget_spent_by(record, policy) is budget:
            times_by_client[record.client_ip].append(record.at)
    return max(
        (
            busiest_window_of_one_client(client_ip, sorted(times), window)
            for client_ip, times in times_by_client.items()
        ),
        key=lambda peak: peak.request_count,
        default=None,
    )


def describe_peak(label: str, peak: WindowPeak, budget: RateLimitBudget) -> str:
    return (
        f"Busiest {budget.window_seconds} s {label} window: {peak.request_count} requests "
        f"from {peak.client_ip} starting {peak.starts_at.isoformat()}; "
        f"the {label} budget is {budget.max_requests} "
        f"({budget.max_requests / peak.request_count:.1f}x headroom)."
    )


def main() -> int:
    policy = build_rate_limit_policy(get_settings())
    lines = sys.stdin.readlines()
    api_peak = busiest_window(lines, policy, policy.default)
    if api_peak is None:
        print("No API-class request line in the log; the measurement is broken.", file=sys.stderr)
        return 1
    print(describe_peak("API", api_peak, policy.default))
    sign_in_peak = busiest_window(lines, policy, policy.sign_in)
    if sign_in_peak is None:
        print(
            f"No sign-in request in the log; the sign-in budget is "
            f"{policy.sign_in.max_requests} per {policy.sign_in.window_seconds} s.",
        )
    else:
        print(describe_peak("sign-in", sign_in_peak, policy.sign_in))
    return 0


if __name__ == "__main__":
    sys.exit(main())
