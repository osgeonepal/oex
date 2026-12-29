"""When features were last edited: the ohsome filter, the request, and layers without an answer."""

import json
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import duckdb
import pytest

from oex.boundary import Boundary
from oex.config.schema import (
    CategoryConfig,
    CategoryOsm,
    OutputConfig,
    ReportConfig,
    RootConfig,
)
from oex.exporter import Exporter, _CategoryJob
from oex.recency import Recency, fetch_recency, ohsome_filter
from oex.sources.base import SourceQuery

BOUNDARY = '{"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}'
BUILDINGS = CategoryOsm(filter={"building": True})
RESULT = {
    "description": "11% were edited.\nMany features are out-of-date.",
    "timestampOSM": "2025-12-01T00:00:00Z",
    "figure": {
        "data": [
            {"x": ["2025-12-01T00:00:00Z"], "y": [5]},
            {"name": "50% new", "x": ["2025-12-01T00:00:00Z"], "y": [0.5]},
            {"name": "30% between", "x": ["2021-11-25T00:00:00Z"], "y": [0.3]},
            {"name": "20% old", "x": ["2015-11-25T00:00:00Z"], "y": [0.2]},
        ]
    },
}
TRACES = RESULT["figure"]["data"]
QUERY = SourceQuery(
    "", [], [], "geom", "OSM", "", "", datetime(2025, 12, 25, tzinfo=UTC), "2025-12-25", []
)


class _Ohsome:
    """Answers each request with the next of `answers`; keeps what it was asked."""

    def __init__(self) -> None:
        self.answers: list[tuple[int, dict]] = []
        self.requests: list[tuple[str | None, dict]] = []


@pytest.fixture
def ohsome(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Ohsome]:
    service = _Ohsome()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            service.requests.append((self.headers["Authorization"], body))
            status, answer = service.answers.pop(0)
            payload = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr("oex.recency._CURRENTNESS_URL", f"http://127.0.0.1:{server.server_port}/")
    monkeypatch.setenv("HEIGIT_API_KEY", "k")
    yield service
    server.shutdown()
    server.server_close()


def test_tag_filter_becomes_an_ohsome_filter() -> None:
    osm = CategoryOsm(
        filter={"healthcare": True, "amenity": ["clinic", 'a"b'], "port": "x", "disused": False}
    )
    assert ohsome_filter(osm) == (
        '("healthcare"=* or "amenity" in ("clinic", "a\\"b") or "port"="x") and "disused"!=*'
    )
    assert ohsome_filter(CategoryOsm(filter={"name": False, "ref": False})) == (
        '"name"!=* and "ref"!=*'
    )
    assert ohsome_filter(CategoryOsm(filter={"destroyed:building": True})) == (
        '("destroyed:building"=*)'
    )


def test_only_the_rule_that_drops_points_is_translated_from_sql() -> None:
    tags = {"highway": True}
    roads = CategoryOsm(filter=tags, where=["ST_GeometryType(geometry) <> 'POINT'"])
    assert ohsome_filter(roads) == '("highway"=*) and not geometry:point'
    assert ohsome_filter(CategoryOsm(filter=tags, where=["tags['name'] IS NOT NULL"])) is None


def _answer(**changes: object) -> dict:
    return {"result": [{"result": RESULT | changes}]}


def test_the_indicator_is_read_after_a_rate_limit(ohsome: _Ohsome) -> None:
    ohsome.answers = [(429, {}), (200, _answer())]
    assert fetch_recency(BUILDINGS, BOUNDARY, "[t]") == Recency(
        as_of="2025-12-01",
        description="11% were edited.\nMany features are out-of-date.",
        groups={
            "50% new": {"2025-12": 0.5},
            "30% between": {"2021-11": 0.3},
            "20% old": {"2015-11": 0.2},
        },
    )
    key, body = ohsome.requests[-1]
    assert key == "k"
    [feature] = body.pop("bpolys")["features"]
    assert feature["geometry"] == json.loads(BOUNDARY)
    assert body == {
        "topic": "custom-topic",
        "topicTitle": "Features",
        "topicFilter": '("building"=*)',
        "measure": "count",
    }


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (403, {"error": "Quota Exceeded"}),
        (504, {}),
        (200, {}),
        (200, {"result": []}),
        (200, _answer(description=None)),
        (200, _answer(figure=None)),
        (200, _answer(figure={"data": ["x"]})),
        (200, _answer(figure={"data": []})),
        (200, _answer(figure={"data": TRACES[:3]})),
        (200, _answer(figure={"data": [trace | {"y": [0]} for trace in TRACES]})),
        (200, _answer(figure={"data": [trace | {"y": [None]} for trace in TRACES]})),
    ],
)
def test_no_usable_answer_gives_no_recency(ohsome: _Ohsome, status: int, answer: dict) -> None:
    ohsome.answers = [(status, answer)]
    assert fetch_recency(BUILDINGS, BOUNDARY, "[t]") is None
    assert len(ohsome.requests) == 1


def test_no_request_without_a_key(ohsome: _Ohsome, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEIGIT_API_KEY")
    assert fetch_recency(BUILDINGS, BOUNDARY, "[t]") is None
    assert ohsome.requests == []


@pytest.mark.parametrize(
    ("enabled", "source", "rows", "asked"),
    [(True, "osm", 1, 1), (False, "osm", 1, 0), (True, "overture", 1, 0), (True, "osm", 0, 0)],
)
def test_ohsome_is_asked_only_for_osm_layers_with_features(
    ohsome: _Ohsome,
    make_exporter: Callable[..., Exporter],
    tmp_path: Path,
    enabled: bool,
    source: str,
    rows: int,
    asked: int,
) -> None:
    ohsome.answers = [(200, _answer())]
    cfg = RootConfig(iso3="NPL", output=OutputConfig(report=ReportConfig(recency=enabled)))
    conn = duckdb.connect()
    conn.execute("INSTALL spatial; LOAD spatial")
    conn.execute(f"CREATE TABLE t AS SELECT 'a' AS id, ST_Point(0, 0) AS geom LIMIT {rows}")
    job = _CategoryJob(
        category=CategoryConfig(name="buildings", osm=BUILDINGS),
        query=QUERY,
        boundary=Boundary("NPL", (0, 0, 1, 1), BOUNDARY, "test"),
        out_root=tmp_path,
        publisher=None,
        conn=conn,
        table="t",
        started=0.0,
        log_prefix="[t]",
    )
    metadata = make_exporter(cfg, source)._compute_source_metadata(job)
    assert len(ohsome.requests) == asked
    assert (metadata.recency is not None) == bool(asked)
