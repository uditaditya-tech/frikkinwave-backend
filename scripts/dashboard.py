"""The one dashboard, as code. Each number on it comes from a rule in deploy/operators.yaml.

    uv run python -m scripts.dashboard            print it, to import it by hand
    uv run python -m scripts.dashboard queries    only its queries

tests/cluster asks a real Prometheus every one of them.
"""

import json
import sys
from typing import Any

type Json = dict[str, Any]
SOURCE = {"type": "prometheus", "uid": "${source}"}
# Chosen at the top of the dashboard.
WHERE = 'namespace="$namespace",region=~"$region"'


def p99(of: str, by: str, only: str = WHERE) -> str:
    return f"histogram_quantile(0.99, sum by ({by}, le) ({of}{{{only}}}))"


# title, unit, {legend: query}
type Panel = tuple[str, str, dict[str, str]]
ROWS: dict[str, list[Panel]] = {
    "Global": [
        (
            "Requests by country",
            "reqps",
            {"{{country}}": f'sum by (country) (kept:country_seconds{{{WHERE},le="+Inf"}})'},
        ),
        ("Slowest 1% by country", "s", {"{{country}}": p99("kept:country_seconds", "country")}),
        (
            "Requests by region",
            "reqps",
            {"{{region}}": f"sum by (region) (kept:requests{{{WHERE}}})"},
        ),
    ],
    "Services": [
        (
            "REST requests",
            "reqps",
            {"{{workload}}": f"sum by (workload) (kept:requests{{{WHERE}}})"},
        ),
        (
            "REST errors",
            "percentunit",
            {
                "{{workload}}": (
                    # The second half is zero, for those without any error.
                    f'(sum by (workload) (kept:requests{{{WHERE},status=~"5.."}})'
                    f" or sum by (workload) (kept:requests{{{WHERE}}}) * 0)"
                    f" / sum by (workload) (kept:requests{{{WHERE}}})"
                )
            },
        ),
        ("Slowest 1% of REST", "s", {"{{workload}}": p99("kept:request_seconds", "workload")}),
        (
            "gRPC calls answered",
            "reqps",
            {"{{workload}}": f"sum by (workload) (kept:calls{{{WHERE}}})"},
        ),
        ("Slowest 1% of gRPC", "s", {"{{workload}}": p99("kept:call_seconds", "workload")}),
        ("Slowest 1% of chat frames", "s", {"all": p99("kept:frame_seconds", "namespace")}),
    ],
    "Scaling": [
        ("Pods running", "short", {"{{workload}}": f"sum by (workload) (kept:pods{{{WHERE}}})"}),
        (
            "Pods wanted",
            "short",
            {"{{workload}}": f"sum by (workload) (kept:pods_wanted{{{WHERE}}})"},
        ),
        (
            "Machines, and pods without a place",
            "short",
            {
                "machines, {{region}}": 'kept:nodes{region=~"$region"}',
                "waiting pods, {{region}}": 'kept:pods_without_place{region=~"$region"}',
            },
        ),
        ("CPU cores used", "short", {"{{workload}}": f"sum by (workload) (kept:cpu{{{WHERE}}})"}),
        (
            "Open connections",
            "short",
            {"{{workload}}": f"sum by (workload) (kept:connections{{{WHERE}}})"},
        ),
    ],
    "Kafka": [
        (
            "Messages handled",
            "eps",
            {"{{consumer}}": f'sum by (consumer) (kept:events{{{WHERE},result="handled"}})'},
        ),
        (
            "Messages waiting",
            "short",
            {
                "{{scaledObject}}": f"sum by (scaledObject) (kept:lag{{{WHERE}}})",
            },
        ),
        (
            "Dead letters",
            "eps",
            {"{{consumer}}": f'sum by (consumer) (kept:events{{{WHERE},result="dead"}})'},
        ),
        ("Oldest event not sent yet", "s", {"{{workload}}": f"kept:outbox_seconds{{{WHERE}}}"}),
    ],
    "Data": [
        (
            "Found in the cache",
            "percentunit",
            {
                "{{workload}}": (
                    f'sum by (workload) (kept:cache{{{WHERE},result="hit"}})'
                    f" / sum by (workload) (kept:cache{{{WHERE}}})"
                )
            },
        ),
        (
            "Database connections in use",
            "short",
            {
                "{{workload}}, {{database}}": (
                    "sum by (workload, database)"
                    f' (kept:database_connections{{{WHERE},state="used"}})'
                )
            },
        ),
        (
            "Requests waiting for a connection",
            "short",
            {
                "{{workload}}, {{database}}": (
                    "sum by (workload, database)"
                    f' (kept:database_connections{{{WHERE},state="waited_for"}})'
                )
            },
        ),
        (
            "Copies behind their primary",
            "s",
            {"{{workload}}, {{region}}": f"kept:replica_lag_seconds{{{WHERE}}}"},
        ),
    ],
    "AI": [
        (
            "Model calls",
            "reqps",
            {
                "{{task}}, {{result}}": f"sum by (task, result) (kept:model_calls{{{WHERE}}})",
            },
        ),
        ("Slowest 1% of model calls", "s", {"{{task}}": p99("kept:model_seconds", "task")}),
        (
            "Paid in the last hour",
            "currencyUSD",
            {"{{task}}": f"sum by (task) (kept:model_dollars{{{WHERE}}})"},
        ),
    ],
}
# A line through every chart when a new image appears.
RELEASES = (
    'count by (container) (kept:versions{namespace="$namespace"}'
    ' unless kept:versions{namespace="$namespace"} offset 2m)'
)


def panel(number: int, place: Json, what: Panel) -> Json:
    title, unit, queries = what
    return {
        "id": number,
        "title": title,
        "type": "timeseries",
        "datasource": SOURCE,
        "gridPos": place,
        "targets": [
            {"refId": chr(65 + i), "expr": query, "legendFormat": legend, "datasource": SOURCE}
            for i, (legend, query) in enumerate(queries.items())
        ],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "min": 0,
                # A workload keeps its colour in every chart.
                "color": {"mode": "palette-classic-by-name"},
                "custom": {"lineWidth": 2, "fillOpacity": 0, "showPoints": "never"},
            },
            "overrides": [],
        },
        "options": {
            "legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull"]},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def dashboard() -> Json:
    panels: list[Json] = []
    y = number = 0
    for row, charts in ROWS.items():
        number += 1
        place = {"x": 0, "y": y, "w": 24, "h": 1}
        panels.append({"id": number, "type": "row", "title": row, "gridPos": place, "panels": []})
        y += 1
        for i, chart in enumerate(charts):
            number += 1
            place = {"x": i % 3 * 8, "y": y + i // 3 * 8, "w": 8, "h": 8}
            panels.append(panel(number, place, chart))
        y += (len(charts) + 2) // 3 * 8

    def choice(name: str, *, every: bool) -> Json:
        return {
            "name": name,
            "type": "query",
            "datasource": SOURCE,
            "query": f"label_values(kept:requests, {name})",
            "refresh": 2,
            "includeAll": every,
            "allValue": ".*",
        }

    return {
        "uid": "frikkinwave",
        "title": "Frikkinwave",
        "timezone": "browser",
        "refresh": "15s",
        "time": {"from": "now-30m", "to": "now"},
        "templating": {
            "list": [
                {"name": "source", "type": "datasource", "query": "prometheus"},
                choice("namespace", every=False),
                choice("region", every=True),
            ]
        },
        "annotations": {
            "list": [
                {
                    "name": "Releases",
                    "enable": True,
                    "iconColor": "purple",
                    "datasource": SOURCE,
                    "expr": RELEASES,
                    "titleFormat": "New version of {{container}}",
                    "step": "15s",
                }
            ]
        },
        "panels": panels,
    }


def queries() -> dict[str, str]:
    charts = [chart for row in ROWS.values() for chart in row]
    return {f"{title}: {name}": q for title, _, all_ in charts for name, q in all_.items()} | {
        "Releases": RELEASES
    }


if __name__ == "__main__":
    print(json.dumps(queries() if sys.argv[1:] == ["queries"] else dashboard(), indent=2))
