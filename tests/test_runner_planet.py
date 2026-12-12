"""The planet engine path in OsmRunner with osmium and quackosm mocked: build calls,
caching, the engine-aware query_for and the Geofabrik to planet fallback.
"""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest
import requests
from upath import UPath

from oex.config.schema import (
    BoundaryConfig,
    CategoryConfig,
    CategoryOsm,
    OsmSourceConfig,
    RootConfig,
)
from oex.osm.geofabrik import GeofabrikUnavailableError
from oex.osm.runner import OsmRunner, _ensure_local_pbf, _other_tags_field, _parquet_fingerprint
from oex.sql import build_select_clause


class _StubHead:
    """Geofabrik dates a snapshot by Last-Modified on the PBF; stub it to stay offline."""

    headers = {"Last-Modified": "Sun, 06 Sep 2026 23:09:31 GMT"}

    def raise_for_status(self) -> None:
        return None


def test_ensure_local_pbf_keeps_a_local_path(tmp_path: Path) -> None:
    local = tmp_path / "planet.osm.pbf"
    local.write_bytes(b"pbf")
    assert _ensure_local_pbf(str(local), tmp_path / "cache") == local


def test_ensure_local_pbf_downloads_a_remote_path(tmp_path: Path) -> None:
    UPath("memory://pbfs/monaco.osm.pbf").write_bytes(b"PBFDATA")
    out = _ensure_local_pbf("memory://pbfs/monaco.osm.pbf", tmp_path / "cache")
    assert out == tmp_path / "cache" / "_pbf" / "monaco.osm.pbf"
    assert out.read_bytes() == b"PBFDATA"


def test_country_source_expr_gives_an_extract_without_tags_a_map_tags_column(
    spatial_conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """quackosm omits `tags` for an empty extract, and every category select reads it."""
    parquet = tmp_path / "empty.parquet"
    spatial_conn.execute(
        f"COPY (SELECT 'way/1' AS feature_id WHERE FALSE) TO '{parquet}' (FORMAT PARQUET)"
    )
    runner = OsmRunner()
    runner._country_parquet = parquet
    columns = spatial_conn.execute(
        f"DESCRIBE SELECT * FROM {runner._country_source_expr()}"
    ).fetchall()
    assert ("tags", "MAP(VARCHAR, VARCHAR)") in [(name, kind) for name, kind, *_ in columns]


def test_country_source_expr_reads_the_parquet_directly_when_tags_are_present(
    spatial_conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    parquet = tmp_path / "full.parquet"
    spatial_conn.execute(
        f"COPY (SELECT 'w' AS feature_id, MAP(['building'], ['yes']) AS tags WHERE FALSE) "
        f"TO '{parquet}' (FORMAT PARQUET)"
    )
    runner = OsmRunner()
    runner._country_parquet = parquet
    assert runner._country_source_expr() == f"read_parquet('{parquet}')"


NPL_GEOJSON = {
    "type": "Polygon",
    "coordinates": [[[80, 26], [88, 26], [88, 30], [80, 30], [80, 26]]],
}


def _category(
    name: str,
    osm_filter: dict | None = None,
    *,
    enabled: bool = True,
    select: list[str] | None = None,
) -> CategoryConfig:
    cat = CategoryConfig(name=name)
    cat.osm = CategoryOsm(
        enabled=enabled,
        filter=osm_filter or {},
        select=select or ["feature_id AS id", "tags['name'] AS name"],
        where=[],
    )
    return cat


def _planet_cfg(tmp_path: Path, *, planet_pbf: Path) -> RootConfig:
    cfg = RootConfig(
        iso3="NPL",
        boundary=BoundaryConfig(
            geom=None,
            geoboundaries_level="ADM0",
            buffer_meters=5000,
        ),
        categories=[
            _category("buildings", {"building": True}),
            _category("roads", {"highway": True}),
        ],
    )
    cfg.source["osm"] = OsmSourceConfig(
        engine="planet",
        cache_dir=str(tmp_path / "cache"),
        pbf_path=str(planet_pbf),
    )
    return cfg


def _seed_country_parquet(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect()
    conn.execute("INSTALL spatial; LOAD spatial;")
    conn.execute(
        f"""
        COPY (
            SELECT
                'way/1' AS feature_id,
                MAP(['building', 'name', 'name:ne'], ['yes', 'A', 'ए']) AS tags,
                ST_GeomFromText('POINT (85 28)') AS geometry
            UNION ALL
            SELECT
                'way/2' AS feature_id,
                MAP(['highway', 'name'], ['primary', 'Road']) AS tags,
                ST_GeomFromText('POINT (85.1 28.1)') AS geometry
        ) TO '{path}' (FORMAT PARQUET)
        """
    )
    conn.close()


def test_planet_prepare_calls_osmium_and_quackosm(tmp_path: Path) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    osmium_called: dict = {}

    def fake_osmium_extract(pbf_path, polygon, out_pbf, **_):  # noqa: ANN001
        osmium_called["pbf"] = pbf_path
        osmium_called["polygon_keys"] = sorted(polygon.keys())
        out_pbf.write_bytes(b"\x00")

    quackosm_args: dict = {}

    def fake_quackosm(**kw):
        quackosm_args.update(kw)
        _seed_country_parquet(kw["result_file_path"])

    with (
        patch(
            "oex.osm.runner.resolve_boundary",
            return_value=type("B", (), {"geojson": json.dumps(NPL_GEOJSON)})(),
        ),
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=fake_osmium_extract,
        ),
        patch(
            "quackosm.functions.convert_pbf_to_parquet",
            side_effect=fake_quackosm,
        ),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert osmium_called["pbf"] == planet_pbf
    assert quackosm_args["keep_all_tags"] is True
    assert quackosm_args["tags_filter"] == {"building": True, "highway": True}
    assert runner._engine == "planet"
    assert runner._country_parquet is not None
    assert runner._country_parquet.exists()
    assert runner._snapshot_dir is not None
    manifest = json.loads((runner._snapshot_dir / "manifest.json").read_text())
    assert manifest["engine"] == "planet"
    assert sorted(manifest["filter_keys"]) == ["building", "highway"]


def test_planet_no_clip_skips_osmium_and_feeds_whole_planet(tmp_path: Path) -> None:
    """planet_clip_to_boundary=false: no osmium clip, quackosm gets the planet PBF,
    and the source planet file is never deleted."""
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].planet_clip_to_boundary = False

    quackosm_args: dict = {}

    def fake_quackosm(**kw):
        quackosm_args.update(kw)
        _seed_country_parquet(kw["result_file_path"])

    with (
        patch(
            "oex.osm.runner.resolve_boundary",
            side_effect=AssertionError("must not resolve a boundary when not clipping"),
        ),
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=AssertionError("must not clip when planet_clip_to_boundary=false"),
        ),
        patch("quackosm.functions.convert_pbf_to_parquet", side_effect=fake_quackosm),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert quackosm_args["pbf_path"] == planet_pbf
    assert quackosm_args["geometry_filter"] is None
    assert runner._engine == "planet"
    assert planet_pbf.exists(), "source planet PBF must survive a no-clip run"


def test_planet_prepare_is_idempotent_when_parquet_exists(tmp_path: Path) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)

    snapshot_label = datetime.fromtimestamp(planet_pbf.stat().st_mtime, tz=UTC).date().isoformat()
    snapshot_dir = Path(cfg.source["osm"].cache_dir) / "planet" / "npl" / snapshot_label
    fingerprint = _parquet_fingerprint(cfg, clip=cfg.source["osm"].planet_clip_to_boundary)
    _seed_country_parquet(snapshot_dir / f"country-{fingerprint}.parquet")

    with (
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=AssertionError("must not be called"),
        ),
        patch(
            "quackosm.functions.convert_pbf_to_parquet",
            side_effect=AssertionError("must not be called"),
        ),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert runner._engine == "planet"
    assert runner._country_parquet is not None
    assert runner._country_parquet.exists()


def test_a_snapshot_label_that_is_not_a_date_fails_the_prepare(tmp_path: Path) -> None:
    """The label dates the HDX dataset, so a non-date must not publish as today."""
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].snapshot = "spring-release"
    snapshot_dir = Path(cfg.source["osm"].cache_dir) / "planet" / "npl" / "spring-release"
    fingerprint = _parquet_fingerprint(cfg, clip=cfg.source["osm"].planet_clip_to_boundary)
    _seed_country_parquet(snapshot_dir / f"country-{fingerprint}.parquet")

    with pytest.raises(ValueError, match="'spring-release' is not an ISO date"):
        OsmRunner().prepare(cfg)


def test_planet_query_for_applies_tag_predicate(
    spatial_conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)

    snapshot_label = datetime.fromtimestamp(planet_pbf.stat().st_mtime, tz=UTC).date().isoformat()
    snapshot_dir = Path(cfg.source["osm"].cache_dir) / "planet" / "npl" / snapshot_label
    fingerprint = _parquet_fingerprint(cfg, clip=cfg.source["osm"].planet_clip_to_boundary)
    _seed_country_parquet(snapshot_dir / f"country-{fingerprint}.parquet")

    runner = OsmRunner()
    with (
        patch("oex.osm.runner.osmium_polygon_extract"),
        patch("quackosm.functions.convert_pbf_to_parquet"),
    ):
        runner.prepare(cfg)

    buildings_q = runner.query_for(cfg, cfg.categories[0])
    assert f"country-{fingerprint}.parquet" in buildings_q.source_expr
    assert any("tags['building'] IS NOT NULL" in w for w in buildings_q.where_conditions)

    sql = (
        f"SELECT COUNT(*) FROM {buildings_q.source_expr} "
        f"WHERE {' AND '.join(buildings_q.where_conditions)}"
    )
    row = spatial_conn.execute(sql).fetchone()
    assert row is not None
    assert row[0] == 1


def _prepared_planet_runner(tmp_path: Path) -> tuple[OsmRunner, RootConfig]:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    snapshot_label = datetime.fromtimestamp(planet_pbf.stat().st_mtime, tz=UTC).date().isoformat()
    snapshot_dir = Path(cfg.source["osm"].cache_dir) / "planet" / "npl" / snapshot_label
    fingerprint = _parquet_fingerprint(cfg, clip=cfg.source["osm"].planet_clip_to_boundary)
    _seed_country_parquet(snapshot_dir / f"country-{fingerprint}.parquet")
    runner = OsmRunner()
    with (
        patch("oex.osm.runner.osmium_polygon_extract"),
        patch("quackosm.functions.convert_pbf_to_parquet"),
    ):
        runner.prepare(cfg)
    return runner, cfg


def test_a_category_without_other_tags_gets_no_other_tags_column(tmp_path: Path) -> None:
    runner, cfg = _prepared_planet_runner(tmp_path)
    query = runner.query_for(cfg, cfg.categories[0])
    assert not any("other_tags" in field for field in query.select_fields)


def test_other_tags_holds_only_the_tags_the_select_leaves_out(
    spatial_conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    runner, cfg = _prepared_planet_runner(tmp_path)
    buildings = cfg.categories[0]
    buildings.osm.other_tags = True
    query = runner.query_for(cfg, buildings)
    rows = spatial_conn.execute(
        f"SELECT name, other_tags FROM (SELECT {build_select_clause(query.select_fields)} "
        f"FROM {query.source_expr}) ORDER BY name"
    ).fetchall()
    assert rows == [("A", '{"building":"yes"}'), ("Road", '{"highway":"primary"}')]
    assert any("other_tags" in line for line in query.extra_readme_lines or [])


@pytest.mark.parametrize(
    ("select", "tags", "expected"),
    [
        (
            ["tags['name'] AS name"],
            {"name": "A", "roof:material": "metal"},
            '{"roof:material":"metal"}',
        ),
        (
            ["coalesce(tags['building'], tags['damaged:building']) AS building"],
            {"damaged:building": "yes", "building:material": "brick"},
            '{"building:material":"brick"}',
        ),
        (["tags['name'] AS name"], {"name": "A"}, None),
        (["feature_id AS id"], {"name": "A"}, '{"name":"A"}'),
        (["tags['name'] AS name"], None, None),
    ],
)
def test_other_tags_leaves_out_every_tag_the_select_reads(
    select: list[str], tags: dict[str, str] | None, expected: str | None
) -> None:
    conn = duckdb.connect()
    conn.execute("CREATE TABLE src (feature_id VARCHAR, tags MAP(VARCHAR, VARCHAR))")
    conn.execute("INSERT INTO src VALUES ('way/1', ?)", [tags])
    [(other_tags,)] = conn.execute(f"SELECT {_other_tags_field(select)} FROM src").fetchall()
    assert other_tags == expected


def test_planet_engine_requires_pbf_path(tmp_path: Path) -> None:
    cfg = _planet_cfg(tmp_path, planet_pbf=tmp_path / "x.pbf")
    cfg.source["osm"].pbf_path = ""

    with pytest.raises(ValueError, match="pbf_path"):
        OsmRunner().prepare(cfg)


def test_geofabrik_engine_downloads_the_extract_and_builds_the_country_parquet(
    tmp_path: Path,
) -> None:
    """Geofabrik engine should: download PBF, run quackosm once, write country.parquet."""
    cfg = _planet_cfg(tmp_path, planet_pbf=tmp_path / "unused.pbf")
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].pbf_path = ""
    cfg.source["osm"].planet_fallback = False

    download_called: dict = {}
    quackosm_args: dict = {}

    def fake_lookup_country(iso3, *, index_url):  # noqa: ANN001
        return type(
            "GE",
            (),
            {
                "geofabrik_id": "asia/nepal",
                "pbf_url": "https://example.com/nepal-latest.osm.pbf",
                "md5_url": "https://example.com/nepal-latest.osm.pbf.md5",
            },
        )()

    def fake_download(url, dest_dir, *, md5_url=None, filename=None):  # noqa: ANN001
        download_called["url"] = url
        download_called["filename"] = filename
        out = Path(dest_dir) / (filename or "fallback.pbf")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"\x00")
        return type("R", (), {"path": out})()

    def fake_quackosm(**kw):
        quackosm_args.update(kw)
        _seed_country_parquet(kw["result_file_path"])

    with (
        patch("oex.osm.runner.lookup_country", side_effect=fake_lookup_country),
        patch("oex.http.session.head", return_value=_StubHead()),
        patch("oex.osm.runner.download_pbf", side_effect=fake_download),
        patch(
            "oex.osm.runner.resolve_boundary",
            return_value=type("B", (), {"geojson": json.dumps(NPL_GEOJSON)})(),
        ),
        patch("quackosm.functions.convert_pbf_to_parquet", side_effect=fake_quackosm),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert download_called["url"] == "https://example.com/nepal-latest.osm.pbf"
    assert quackosm_args["keep_all_tags"] is True
    assert quackosm_args["tags_filter"] == {"building": True, "highway": True}
    assert runner._engine == "geofabrik"
    assert runner._country_parquet is not None
    assert runner._country_parquet.name.startswith("country-")
    assert runner._country_parquet.name.endswith(".parquet")


def test_planet_engine_does_not_auto_download_by_default(tmp_path: Path) -> None:
    cfg = _planet_cfg(tmp_path, planet_pbf=tmp_path / "missing.pbf")
    assert cfg.source["osm"].auto_download_planet is False

    with patch(
        "oex.osm.runner.download_pbf",
        side_effect=AssertionError("must not be called"),
    ):
        with pytest.raises(FileNotFoundError, match="Planet PBF"):
            OsmRunner().prepare(cfg)


def test_geofabrik_falls_back_to_planet_when_unavailable(tmp_path: Path) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].planet_fallback = True

    def fake_quackosm(**kw):
        _seed_country_parquet(kw["result_file_path"])

    with (
        patch(
            "oex.osm.runner.OsmRunner._prepare_geofabrik",
            side_effect=GeofabrikUnavailableError("no extract"),
        ),
        patch(
            "oex.osm.runner.resolve_boundary",
            return_value=type("B", (), {"geojson": json.dumps(NPL_GEOJSON)})(),
        ),
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=lambda pbf, geom, out, **_: out.write_bytes(b"\x00"),
        ),
        patch(
            "quackosm.functions.convert_pbf_to_parquet",
            side_effect=fake_quackosm,
        ),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert runner._engine == "planet"


def test_geofabrik_propagates_programmer_errors_even_with_fallback(tmp_path: Path) -> None:
    """ValueError (config bug) propagates; only network errors trigger fallback."""
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].planet_fallback = True

    with patch(
        "oex.osm.runner.OsmRunner._prepare_geofabrik",
        side_effect=ValueError("bad config"),
    ):
        with pytest.raises(ValueError, match="bad config"):
            OsmRunner().prepare(cfg)


def test_geofabrik_falls_back_on_http_error_when_flag_set(tmp_path: Path) -> None:
    """Network-style failures (502/503/timeout) trigger planet fallback when configured."""
    import requests

    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].planet_fallback = True

    def fake_quackosm(**kw):
        _seed_country_parquet(kw["result_file_path"])

    with (
        patch(
            "oex.osm.runner.OsmRunner._prepare_geofabrik",
            side_effect=requests.HTTPError("503 Service Unavailable"),
        ),
        patch(
            "oex.osm.runner.resolve_boundary",
            return_value=type("B", (), {"geojson": json.dumps(NPL_GEOJSON)})(),
        ),
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=lambda pbf, geom, out, **_: out.write_bytes(b"\x00"),
        ),
        patch("quackosm.functions.convert_pbf_to_parquet", side_effect=fake_quackosm),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert runner._engine == "planet"


def test_geofabrik_propagates_http_error_when_fallback_off(tmp_path: Path) -> None:
    import requests

    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].planet_fallback = False

    with patch(
        "oex.osm.runner.OsmRunner._prepare_geofabrik",
        side_effect=requests.HTTPError("503"),
    ):
        with pytest.raises(requests.HTTPError):
            OsmRunner().prepare(cfg)


def test_geofabrik_download_retries_twice_before_giving_up(tmp_path: Path) -> None:
    """First HTTP error retries, second raises through to caller (or fallback)."""
    import requests

    cfg = _planet_cfg(tmp_path, planet_pbf=tmp_path / "unused.pbf")
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].pbf_path = ""
    cfg.source["osm"].planet_fallback = False

    attempts: list[int] = []

    def fake_lookup_country(iso3, *, index_url):  # noqa: ANN001
        return type(
            "GE",
            (),
            {
                "geofabrik_id": "asia/nepal",
                "pbf_url": "https://example.com/nepal-latest.osm.pbf",
                "md5_url": "https://example.com/nepal-latest.osm.pbf.md5",
            },
        )()

    def always_fails(url, dest_dir, *, md5_url=None, filename=None):  # noqa: ANN001
        attempts.append(len(attempts) + 1)
        raise requests.HTTPError("503")

    with (
        patch("oex.osm.runner.lookup_country", side_effect=fake_lookup_country),
        patch("oex.http.session.head", return_value=_StubHead()),
        patch("oex.osm.runner.download_pbf", side_effect=always_fails),
        # zero out backoff so the test stays fast
        patch("oex.osm.runner._GEOFABRIK_RETRY_BACKOFF_SECONDS", 0),
    ):
        with pytest.raises(requests.HTTPError):
            OsmRunner().prepare(cfg)

    assert len(attempts) == 2, f"expected 2 download attempts, got {len(attempts)}"


def test_geofabrik_does_not_fall_back_when_flag_off(tmp_path: Path) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.source["osm"].engine = "geofabrik"
    cfg.source["osm"].planet_fallback = False

    with patch(
        "oex.osm.runner.OsmRunner._prepare_geofabrik",
        side_effect=GeofabrikUnavailableError("no extract"),
    ):
        with pytest.raises(GeofabrikUnavailableError):
            OsmRunner().prepare(cfg)


def test_planet_caches_by_s3_folder_id_when_there_is_no_iso3(tmp_path: Path) -> None:
    """Tasking Manager projects have no country code; the project id is the identity."""
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.iso3 = ""
    cfg.output.s3.folder = "4242"
    cfg.boundary = BoundaryConfig(
        geom=json.dumps(
            {
                "type": "Polygon",
                "coordinates": [[[80, 27], [90, 27], [90, 30], [80, 30], [80, 27]]],
            }
        ),
        buffer_meters=0,
    )

    snapshot_label = datetime.fromtimestamp(planet_pbf.stat().st_mtime, tz=UTC).date().isoformat()
    snapshot_dir = Path(cfg.source["osm"].cache_dir) / "planet" / "4242" / snapshot_label
    fingerprint = _parquet_fingerprint(cfg, clip=cfg.source["osm"].planet_clip_to_boundary)
    _seed_country_parquet(snapshot_dir / f"country-{fingerprint}.parquet")

    with (
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=AssertionError("must not be called"),
        ),
        patch(
            "quackosm.functions.convert_pbf_to_parquet",
            side_effect=AssertionError("must not be called"),
        ),
    ):
        runner = OsmRunner()
        runner.prepare(cfg)

    assert runner._country_parquet is not None
    assert runner._country_parquet.parent == snapshot_dir


def test_planet_requires_an_identity(tmp_path: Path) -> None:
    planet_pbf = tmp_path / "planet.osm.pbf"
    planet_pbf.write_bytes(b"\x00")
    cfg = _planet_cfg(tmp_path, planet_pbf=planet_pbf)
    cfg.iso3 = ""
    with pytest.raises(ValueError, match="output.s3.folder"):
        OsmRunner().prepare(cfg)


def test_a_planet_older_than_the_update_frequency_is_refused(tmp_path: Path) -> None:
    """Publishing it would put the dataset past its HDX due date on arrival."""
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"\x00")
    two_months_ago = time.time() - 60 * 86400
    os.utime(planet, (two_months_ago, two_months_ago))
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.frequency = "monthly"
    with pytest.raises(RuntimeError, match="older than"):
        OsmRunner().prepare(cfg)


class _PlanetHead:
    def __init__(self, last_modified: str) -> None:
        self.headers = {"Last-Modified": last_modified}

    def raise_for_status(self) -> None:
        return None


def _existing_planet(tmp_path: Path, written: datetime) -> Path:
    planet = tmp_path / "planet-latest.osm.pbf"
    planet.write_bytes(b"\x00")
    os.utime(planet, (written.timestamp(), written.timestamp()))
    return planet


def _prepare_with_head(cfg: RootConfig, head: object) -> list[str]:
    """Prepare with HTTP, osmium and quackosm stubbed; returns the URLs downloaded."""
    downloaded: list[str] = []

    def fake_download(url, dest_dir, *, md5_url=None, filename=None):  # noqa: ANN001
        downloaded.append(url)
        out = Path(dest_dir) / (filename or "planet.osm.pbf")
        out.write_bytes(b"\x01")
        return type("R", (), {"path": out})()

    def fake_head(*_args, **_kwargs):  # noqa: ANN002, ANN003
        if isinstance(head, Exception):
            raise head
        return head

    with (
        patch("oex.osm.runner.http.session.head", side_effect=fake_head),
        patch("oex.osm.runner.download_pbf", side_effect=fake_download),
        patch(
            "oex.osm.runner.resolve_boundary",
            return_value=type("B", (), {"geojson": json.dumps(NPL_GEOJSON)})(),
        ),
        patch(
            "oex.osm.runner.osmium_polygon_extract",
            side_effect=lambda pbf, geom, out, **_: out.write_bytes(b"\x00"),
        ),
        patch(
            "quackosm.functions.convert_pbf_to_parquet",
            side_effect=lambda **kw: _seed_country_parquet(kw["result_file_path"]),
        ),
    ):
        OsmRunner().prepare(cfg)
    return downloaded


_NOW = datetime.now(UTC)
_PUBLISHED = _PlanetHead(format_datetime(_NOW - timedelta(days=3), usegmt=True))


def test_an_outdated_planet_is_downloaded_again(tmp_path: Path) -> None:
    planet = _existing_planet(tmp_path, _NOW - timedelta(days=25))
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.source["osm"].auto_download_planet = True

    downloaded = _prepare_with_head(cfg, _PUBLISHED)

    assert downloaded == [cfg.source["osm"].pbf_url]


@pytest.mark.parametrize(("age_days", "kept"), [(10, False), (1, True)])
def test_only_a_partial_download_of_an_older_planet_is_dropped(
    tmp_path: Path, age_days: int, kept: bool
) -> None:
    """Resuming an older planet's partial would join two files; the current one can resume."""
    planet = _existing_planet(tmp_path, _NOW - timedelta(days=25))
    partial = tmp_path / "planet-latest.osm.pbf.part"
    partial.write_bytes(b"\x00")
    written = (_NOW - timedelta(days=age_days)).timestamp()
    os.utime(partial, (written, written))
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.source["osm"].auto_download_planet = True

    _prepare_with_head(cfg, _PUBLISHED)

    assert partial.exists() is kept


def test_a_missing_planet_is_downloaded_to_the_configured_path_when_auto_download_is_set(
    tmp_path: Path,
) -> None:
    target_pbf = tmp_path / "missing.pbf"
    cfg = _planet_cfg(tmp_path, planet_pbf=target_pbf)
    cfg.source["osm"].auto_download_planet = True

    downloaded = _prepare_with_head(cfg, _PUBLISHED)

    assert downloaded == [cfg.source["osm"].pbf_url]
    assert target_pbf.is_file()


def test_a_current_planet_is_kept(tmp_path: Path) -> None:
    planet = _existing_planet(tmp_path, _NOW - timedelta(days=1))
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.source["osm"].auto_download_planet = True

    downloaded = _prepare_with_head(cfg, _PUBLISHED)

    assert downloaded == []


def test_an_unreachable_planet_server_fails_the_run(tmp_path: Path) -> None:
    """Exporting from the old copy would publish stale data under a new date."""
    planet = _existing_planet(tmp_path, _NOW - timedelta(days=25))
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.source["osm"].auto_download_planet = True

    with pytest.raises(requests.ConnectionError):
        _prepare_with_head(cfg, requests.ConnectionError("planet.openstreetmap.org down"))


@pytest.mark.parametrize(("age_days", "outdated"), [(25, True), (1, False)])
def test_peek_gives_no_snapshot_while_the_planet_is_outdated(
    tmp_path: Path, age_days: int, outdated: bool
) -> None:
    """A stale label would let resume skip a country whose planet is about to change."""
    written = _NOW - timedelta(days=age_days)
    planet = _existing_planet(tmp_path, written)
    cfg = _planet_cfg(tmp_path, planet_pbf=planet)
    cfg.source["osm"].auto_download_planet = True

    with patch("oex.osm.runner.http.session.head", return_value=_PUBLISHED):
        label = OsmRunner().peek_snapshot_label(cfg)

    assert label == (None if outdated else written.date().isoformat())
