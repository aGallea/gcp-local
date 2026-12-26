"""Drive the emulator with the real google-cloud-bigquery client.

The google-cloud-bigquery client is synchronous (uses requests under the
hood).  Running sync BQ calls directly in an async test function blocks
the event loop and prevents the in-process uvicorn from serving the
requests.  Every call is therefore dispatched to a thread via
asyncio.get_running_loop().run_in_executor(None, fn).
"""

import asyncio
import datetime as dt
import io
import os
from collections.abc import Callable
from decimal import Decimal

import pytest
from google.api_core import exceptions as gax_exceptions
from google.auth import credentials as ga_credentials
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery, storage
from google.cloud.bigquery import (
    DatasetReference,
    SchemaField,
    TableReference,
)


async def _run[T](fn: Callable[[], T]) -> T:
    """Run a synchronous callable in the default thread executor."""
    return await asyncio.get_running_loop().run_in_executor(None, fn)


def _client(emulator: dict[str, int]) -> bigquery.Client:
    os.environ["BIGQUERY_EMULATOR_HOST"] = f"localhost:{emulator['bigquery_port']}"
    return bigquery.Client(
        project="test-project",
        credentials=ga_credentials.AnonymousCredentials(),
        client_options={"api_endpoint": f"http://localhost:{emulator['bigquery_port']}"},
    )


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("[1, 2]", [1, 2]),
        ("CAST(NULL AS ARRAY<INT64>)", []),  # BigQuery returns NULL arrays as empty
        ("STRUCT(1 AS a, 'x' AS b)", {"a": 1, "b": "x"}),
        ("STRUCT(1, 'x')", {"_0": 1, "_1": "x"}),
        (
            "[STRUCT('m' AS name, 0.5 AS score, [DATE '2026-01-02'] AS days)]",
            [{"name": "m", "score": Decimal("0.5"), "days": [dt.date(2026, 1, 2)]}],
        ),
        ("ARRAY(SELECT AS STRUCT 1 AS n, CAST(NULL AS STRING) AS s)", [{"n": 1, "s": None}]),
        ("(SELECT SUM(n) FROM UNNEST([1, 2]) AS n)", 3),
        ("CAST('1.25' AS NUMERIC)", Decimal("1.25")),
    ],
)
async def test_query_result_types(
    emulator: dict[str, int], expression: str, expected: object
) -> None:
    client = _client(emulator)
    rows = await _run(lambda: list(client.query(f"SELECT {expression} AS v").result()))
    assert rows[0].v == expected
    assert type(rows[0].v) is type(expected)


@pytest.mark.asyncio
async def test_dataset_crud(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ref = DatasetReference("test-project", "ds_crud")
    ds = bigquery.Dataset(ref)
    ds.labels = {"env": "dev"}
    await _run(lambda: client.create_dataset(ds))

    got = await _run(lambda: client.get_dataset(ref))
    assert got.labels == {"env": "dev"}

    got.description = "hello"
    await _run(lambda: client.update_dataset(got, ["description"]))
    updated = await _run(lambda: client.get_dataset(ref))
    assert updated.description == "hello"

    await _run(lambda: client.delete_dataset(ref))
    with pytest.raises(gax_exceptions.NotFound):
        await _run(lambda: client.get_dataset(ref))


@pytest.mark.asyncio
async def test_table_crud_with_struct_array(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_t")))
    )
    schema = [
        SchemaField("id", "INT64", mode="REQUIRED"),
        SchemaField("tags", "STRING", mode="REPEATED"),
        SchemaField(
            "addr",
            "RECORD",
            mode="NULLABLE",
            fields=[
                SchemaField("city", "STRING"),
                SchemaField("zip", "STRING", mode="REQUIRED"),
            ],
        ),
    ]
    table = bigquery.Table(
        TableReference(DatasetReference("test-project", "ds_t"), "tbl"),
        schema=schema,
    )
    await _run(lambda: client.create_table(table))
    got = await _run(lambda: client.get_table(table.reference))
    assert [f.name for f in got.schema] == ["id", "tags", "addr"]


@pytest.mark.asyncio
async def test_streaming_insert_then_query(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_si")))
    )
    schema = [
        SchemaField("id", "INT64", mode="REQUIRED"),
        SchemaField("name", "STRING"),
    ]
    table = await _run(
        lambda: client.create_table(
            bigquery.Table(
                TableReference(DatasetReference("test-project", "ds_si"), "rows"),
                schema=schema,
            )
        )
    )
    errors = await _run(
        lambda: client.insert_rows_json(table, [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
    )
    assert errors == []
    rows = await _run(
        lambda: list(
            client.query("SELECT id, name FROM `test-project.ds_si.rows` ORDER BY id").result()
        )
    )
    assert [(r["id"], r["name"]) for r in rows] == [(1, "a"), (2, "b")]


@pytest.mark.asyncio
async def test_dml_round_trip(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_dml")))
    )
    schema = [SchemaField("id", "INT64", mode="REQUIRED")]
    await _run(
        lambda: client.create_table(
            bigquery.Table(
                TableReference(DatasetReference("test-project", "ds_dml"), "t"),
                schema=schema,
            )
        )
    )
    await _run(
        lambda: client.query("INSERT INTO `test-project.ds_dml.t` VALUES (1),(2),(3)").result()
    )
    await _run(lambda: client.query("UPDATE `test-project.ds_dml.t` SET id=99 WHERE id=2").result())
    await _run(lambda: client.query("DELETE FROM `test-project.ds_dml.t` WHERE id=3").result())
    rows = await _run(
        lambda: sorted(
            r["id"] for r in client.query("SELECT id FROM `test-project.ds_dml.t`").result()
        )
    )
    assert rows == [1, 99]


@pytest.mark.asyncio
async def test_paging_with_max_results(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_pg")))
    )
    schema = [SchemaField("id", "INT64", mode="REQUIRED")]
    table = await _run(
        lambda: client.create_table(
            bigquery.Table(
                TableReference(DatasetReference("test-project", "ds_pg"), "t"),
                schema=schema,
            )
        )
    )
    await _run(lambda: client.insert_rows_json(table, [{"id": i} for i in range(10)]))
    rows = await _run(
        lambda: sorted(
            r["id"]
            for r in client.query("SELECT id FROM `test-project.ds_pg.t` ORDER BY id").result(
                page_size=4
            )
        )
    )
    assert rows == list(range(10))


@pytest.mark.asyncio
async def test_filtered_select_shapes_do_not_hang(emulator: dict[str, int]) -> None:
    """Regression for issue #34: filtered SELECT without LIMIT and multi-column
    ORDER BY used to hang because `getQueryResults?maxResults=0` returned
    `rows: []` + a `pageToken`, while real BigQuery returns neither — confusing
    the python client's first-page detection logic in `QueryJob.result()`.
    """
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_34")))
    )
    schema = [
        SchemaField("response_idx", "INT64"),
        SchemaField("metric_name", "STRING"),
        SchemaField("experiment", "STRING"),
    ]
    table = await _run(
        lambda: client.create_table(
            bigquery.Table(
                TableReference(DatasetReference("test-project", "ds_34"), "raw"),
                schema=schema,
            )
        )
    )
    rows = [{"response_idx": i, "metric_name": f"m{i}", "experiment": "X"} for i in range(6)]
    rows += [{"response_idx": i, "metric_name": f"n{i}", "experiment": "Y"} for i in range(4)]
    await _run(lambda: client.insert_rows_json(table, rows))

    tbl = "`test-project.ds_34.raw`"
    cases: list[tuple[str, str, int]] = [
        ("count", f"SELECT COUNT(*) AS n FROM {tbl} WHERE experiment = 'X'", 1),
        (
            "where_limit",
            f"SELECT response_idx, metric_name FROM {tbl} WHERE experiment = 'X' LIMIT 3",
            3,
        ),
        (
            "where_order_single_limit",
            f"SELECT response_idx, metric_name FROM {tbl} WHERE experiment = 'X' ORDER BY response_idx LIMIT 3",
            3,
        ),
        (
            "where_no_limit",
            f"SELECT response_idx, metric_name FROM {tbl} WHERE experiment = 'X'",
            6,
        ),
        (
            "where_order_multi_limit",
            f"SELECT response_idx, metric_name FROM {tbl} WHERE experiment = 'X' ORDER BY response_idx, metric_name LIMIT 3",
            3,
        ),
    ]
    for name, sql, expected in cases:
        got = await asyncio.wait_for(
            _run(lambda s=sql: list(client.query(s).result())),
            timeout=10.0,
        )
        assert len(got) == expected, f"{name}: expected {expected} rows, got {len(got)}"


@pytest.mark.asyncio
async def test_query_unknown_table_raises_not_found(
    emulator: dict[str, int],
) -> None:
    client = _client(emulator)
    with pytest.raises((gax_exceptions.NotFound, gax_exceptions.BadRequest)):
        await _run(
            lambda: client.query("SELECT * FROM `test-project.no_such_ds.no_such_t`").result()
        )


@pytest.mark.asyncio
async def test_query_parse_error_is_bad_request(
    emulator: dict[str, int],
) -> None:
    client = _client(emulator)
    with pytest.raises(gax_exceptions.BadRequest):
        await _run(lambda: client.query("SELECT FROM where").result())


@pytest.mark.asyncio
async def test_query_unknown_column_is_bad_request_not_hang(
    emulator: dict[str, int],
) -> None:
    """SELECTing a column that doesn't exist on an existing table must
    surface as ``BadRequest`` quickly — not retry for the client's full
    retry budget (~2400s) and hang the caller (issue #34).

    The wall-clock assertion (≤30s) is a safety net: a regression that
    re-classifies the binder error as ``internalError`` would otherwise
    block the whole test run for 40 minutes before failing.
    """
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_bq34")))
    )
    table = bigquery.Table(
        TableReference(DatasetReference("test-project", "ds_bq34"), "tbl"),
        schema=[SchemaField("id", "INT64", mode="REQUIRED")],
    )
    await _run(lambda: client.create_table(table))

    async def _drive() -> None:
        with pytest.raises(gax_exceptions.BadRequest):
            await _run(
                lambda: client.query(
                    "SELECT does_not_exist FROM `test-project.ds_bq34.tbl`"
                ).result()
            )

    await asyncio.wait_for(_drive(), timeout=30)


@pytest.mark.asyncio
async def test_information_schema_tables(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(
        lambda: client.create_dataset(bigquery.Dataset(DatasetReference("test-project", "ds_is")))
    )
    await _run(
        lambda: client.create_table(
            bigquery.Table(
                TableReference(DatasetReference("test-project", "ds_is"), "alpha"),
                schema=[SchemaField("x", "INT64")],
            )
        )
    )
    rows = await _run(
        lambda: list(
            client.query(
                "SELECT table_name FROM `test-project.ds_is.INFORMATION_SCHEMA.TABLES` "
                "ORDER BY table_name"
            ).result()
        )
    )
    names = [r["table_name"] for r in rows]
    assert "alpha" in names


@pytest.mark.asyncio
async def test_jobs_list_includes_recent_job(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(lambda: client.query("SELECT 1").result())
    jobs = await _run(lambda: list(client.list_jobs(max_results=10)))
    assert any(j.state == "DONE" for j in jobs)


@pytest.mark.asyncio
async def test_load_table_from_json_explicit_schema(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_json")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [
        SchemaField("id", "INT64", mode="REQUIRED"),
        SchemaField("name", "STRING"),
        SchemaField("payload", "JSON"),
    ]
    await _run(lambda: client.create_table(bigquery.Table(table_ref, schema=schema)))
    job_config = bigquery.LoadJobConfig(schema=schema, source_format="NEWLINE_DELIMITED_JSON")
    rows = [{"id": i, "name": f"row-{i}", "payload": {"k": i}} for i in range(5)]
    job = await _run(lambda: client.load_table_from_json(rows, table_ref, job_config=job_config))
    await _run(lambda: job.result())
    out = await _run(
        lambda: list(
            client.query("SELECT count(*) AS c FROM `test-project.ds_load_json.rows`").result()
        )
    )
    assert out[0]["c"] == 5


@pytest.mark.asyncio
async def test_load_table_from_json_autodetect_creates_table(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_auto")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "auto_t")
    job_config = bigquery.LoadJobConfig(autodetect=True, source_format="NEWLINE_DELIMITED_JSON")
    rows = [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]
    job = await _run(lambda: client.load_table_from_json(rows, table_ref, job_config=job_config))
    await _run(lambda: job.result())
    table = await _run(lambda: client.get_table(table_ref))
    by_name = {f.name: f.field_type for f in table.schema}
    # The client library normalizes INT64 to INTEGER on the way back out.
    assert by_name in (
        {"id": "INTEGER", "name": "STRING"},
        {"id": "INT64", "name": "STRING"},
    )


@pytest.mark.asyncio
async def test_load_table_from_file_csv(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_csv")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "csv_t")
    schema = [SchemaField("id", "INT64"), SchemaField("name", "STRING")]
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="CSV",
        skip_leading_rows=1,
    )
    csv_text = "id,name\n1,alice\n2,bob\n"
    job = await _run(
        lambda: client.load_table_from_file(
            io.BytesIO(csv_text.encode()),
            table_ref,
            job_config=job_config,
        )
    )
    await _run(lambda: job.result())
    rows = await _run(
        lambda: list(
            client.query(
                "SELECT id, name FROM `test-project.ds_load_csv.csv_t` ORDER BY id"
            ).result()
        )
    )
    assert [(r["id"], r["name"]) for r in rows] == [(1, "alice"), (2, "bob")]


@pytest.mark.asyncio
async def test_load_table_write_truncate(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_trunc")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "trunc_t")
    schema = [SchemaField("id", "INT64")]
    await _run(lambda: client.create_table(bigquery.Table(table_ref, schema=schema)))
    # Pre-populate via insertAll.
    await _run(lambda: client.insert_rows_json(table_ref, [{"id": 99}, {"id": 100}]))
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="NEWLINE_DELIMITED_JSON",
        write_disposition="WRITE_TRUNCATE",
    )
    job = await _run(
        lambda: client.load_table_from_json([{"id": 1}], table_ref, job_config=job_config)
    )
    await _run(lambda: job.result())
    rows = await _run(
        lambda: list(client.query("SELECT id FROM `test-project.ds_load_trunc.trunc_t`").result())
    )
    assert [r["id"] for r in rows] == [1]


@pytest.mark.asyncio
async def test_load_table_write_empty_against_non_empty_fails(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_we")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "we_t")
    schema = [SchemaField("id", "INT64")]
    await _run(lambda: client.create_table(bigquery.Table(table_ref, schema=schema)))
    await _run(lambda: client.insert_rows_json(table_ref, [{"id": 7}]))
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="NEWLINE_DELIMITED_JSON",
        write_disposition="WRITE_EMPTY",
    )
    with pytest.raises(gax_exceptions.GoogleAPICallError):
        job = await _run(
            lambda: client.load_table_from_json([{"id": 1}], table_ref, job_config=job_config)
        )
        await _run(lambda: job.result())


@pytest.mark.asyncio
async def test_load_table_resumable_large_payload(emulator: dict[str, int]) -> None:
    """Force the official client into resumable mode by sending ~6 MiB of NDJSON."""
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_big")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "big_t")
    schema = [SchemaField("id", "INT64"), SchemaField("blob", "STRING")]
    await _run(lambda: client.create_table(bigquery.Table(table_ref, schema=schema)))
    # ~6 MiB of NDJSON (each row ~250 B; 25_000 rows ≈ 6.2 MiB).
    big_blob = "x" * 240
    rows = [{"id": i, "blob": big_blob} for i in range(25_000)]
    job_config = bigquery.LoadJobConfig(schema=schema, source_format="NEWLINE_DELIMITED_JSON")
    job = await _run(lambda: client.load_table_from_json(rows, table_ref, job_config=job_config))
    await _run(lambda: job.result())
    count = await _run(
        lambda: list(
            client.query("SELECT count(*) AS c FROM `test-project.ds_load_big.big_t`").result()
        )
    )
    assert count[0]["c"] == 25_000


def _gcs_client(emulator: dict[str, int]) -> storage.Client:
    # Don't touch STORAGE_EMULATOR_HOST here: the BigQuery service captures the
    # GCS endpoint from the environment at startup, so a stray env var leaking
    # between tests would point a freshly booted BQ at a dead GCS port from a
    # previous test's emulator. The api_endpoint client_option is enough.
    return storage.Client(
        project="test-project",
        credentials=AnonymousCredentials(),
        client_options={"api_endpoint": f"http://127.0.0.1:{emulator['gcs_port']}"},
    )


async def _upload(gcs: storage.Client, bucket_name: str, name: str, data: bytes) -> None:
    """Upload `data` to gs://bucket_name/name, creating the bucket if needed."""

    def _do() -> None:
        try:
            bucket = gcs.get_bucket(bucket_name)
        except gax_exceptions.NotFound:
            bucket = gcs.create_bucket(bucket_name)
        bucket.blob(name).upload_from_string(data)

    await _run(_do)


@pytest.mark.asyncio
async def test_load_table_from_uri_ndjson(emulator: dict[str, int]) -> None:
    bq = _client(emulator)
    gcs = _gcs_client(emulator)
    await _upload(gcs, "bq-load-src", "rows.ndjson", b'{"id":1,"name":"a"}\n{"id":2,"name":"b"}\n')
    ds_ref = DatasetReference("test-project", "ds_load_uri")
    await _run(lambda: bq.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [SchemaField("id", "INT64"), SchemaField("name", "STRING")]
    job_config = bigquery.LoadJobConfig(schema=schema, source_format="NEWLINE_DELIMITED_JSON")
    job = await _run(
        lambda: bq.load_table_from_uri(
            "gs://bq-load-src/rows.ndjson", table_ref, job_config=job_config
        )
    )
    await _run(lambda: job.result())
    out = await _run(
        lambda: list(
            bq.query("SELECT id, name FROM `test-project.ds_load_uri.rows` ORDER BY id").result()
        )
    )
    assert [(r["id"], r["name"]) for r in out] == [(1, "a"), (2, "b")]


@pytest.mark.asyncio
async def test_load_table_from_uri_glob_and_multi(emulator: dict[str, int]) -> None:
    bq = _client(emulator)
    gcs = _gcs_client(emulator)
    await _upload(gcs, "bq-glob", "part/a.ndjson", b'{"id":1}\n')
    await _upload(gcs, "bq-glob", "part/b.ndjson", b'{"id":2}\n')
    await _upload(gcs, "bq-glob", "part/c.ndjson", b'{"id":3}\n')
    await _upload(gcs, "bq-glob", "extra/d.ndjson", b'{"id":4}\n')
    ds_ref = DatasetReference("test-project", "ds_load_glob")
    await _run(lambda: bq.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [SchemaField("id", "INT64")]
    job_config = bigquery.LoadJobConfig(schema=schema, source_format="NEWLINE_DELIMITED_JSON")
    # Mix of glob + explicit URI exercises both code paths and dedupe.
    job = await _run(
        lambda: bq.load_table_from_uri(
            ["gs://bq-glob/part/*.ndjson", "gs://bq-glob/extra/d.ndjson"],
            table_ref,
            job_config=job_config,
        )
    )
    result = await _run(lambda: job.result())
    assert result.input_files == 4
    rows = await _run(
        lambda: list(
            bq.query("SELECT id FROM `test-project.ds_load_glob.rows` ORDER BY id").result()
        )
    )
    assert [r["id"] for r in rows] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_load_table_from_uri_csv(emulator: dict[str, int]) -> None:
    bq = _client(emulator)
    gcs = _gcs_client(emulator)
    await _upload(gcs, "bq-csv-src", "rows.csv", b"id,name\n1,alice\n2,bob\n")
    ds_ref = DatasetReference("test-project", "ds_load_uri_csv")
    await _run(lambda: bq.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [SchemaField("id", "INT64"), SchemaField("name", "STRING")]
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="CSV",
        skip_leading_rows=1,
    )
    job = await _run(
        lambda: bq.load_table_from_uri("gs://bq-csv-src/rows.csv", table_ref, job_config=job_config)
    )
    await _run(lambda: job.result())
    rows = await _run(
        lambda: list(
            bq.query(
                "SELECT id, name FROM `test-project.ds_load_uri_csv.rows` ORDER BY id"
            ).result()
        )
    )
    assert [(r["id"], r["name"]) for r in rows] == [(1, "alice"), (2, "bob")]


@pytest.mark.asyncio
async def test_load_table_from_uri_missing_object(emulator: dict[str, int]) -> None:
    bq = _client(emulator)
    gcs = _gcs_client(emulator)
    # Create the bucket so the failure is on the object, not the bucket.
    await _run(lambda: gcs.create_bucket("bq-miss"))
    ds_ref = DatasetReference("test-project", "ds_load_miss")
    await _run(lambda: bq.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [SchemaField("id", "INT64")]
    job_config = bigquery.LoadJobConfig(schema=schema, source_format="NEWLINE_DELIMITED_JSON")
    with pytest.raises(gax_exceptions.GoogleAPICallError):
        job = await _run(
            lambda: bq.load_table_from_uri(
                "gs://bq-miss/nope.ndjson", table_ref, job_config=job_config
            )
        )
        await _run(lambda: job.result())


@pytest.mark.asyncio
async def test_load_max_bad_records_and_ignore_unknown_values(emulator: dict[str, int]) -> None:
    """End-to-end: real BQ client wires LoadJobConfig flags through to the runner."""
    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_bad")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [
        SchemaField("id", "INT64", mode="REQUIRED"),
        SchemaField("name", "STRING"),
    ]
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="NEWLINE_DELIMITED_JSON",
        max_bad_records=2,
        ignore_unknown_values=True,
    )
    rows = [
        {"id": 1, "name": "alice", "extra": "drop_me"},  # extra key stripped
        {"name": "missing_id"},  # bad-record (REQUIRED id missing)
        {"id": 2, "name": "bob"},
    ]
    job = await _run(lambda: client.load_table_from_json(rows, table_ref, job_config=job_config))
    result = await _run(lambda: job.result())
    # bad_records is exposed by the official client via output_bytes/job stats
    assert result.output_rows == 2
    out = await _run(
        lambda: list(
            client.query(
                "SELECT id, name FROM `test-project.ds_load_bad.rows` ORDER BY id"
            ).result()
        )
    )
    assert [(r["id"], r["name"]) for r in out] == [(1, "alice"), (2, "bob")]


@pytest.mark.asyncio
async def test_csv_load_temporal_and_json_coercion(emulator: dict[str, int]) -> None:
    """End-to-end CSV load with DATE / TIMESTAMP / DATETIME / TIME / JSON columns."""
    import datetime as dt
    import json as _json

    client = _client(emulator)
    ds_ref = DatasetReference("test-project", "ds_load_csv_types")
    await _run(lambda: client.create_dataset(bigquery.Dataset(ds_ref)))
    table_ref = TableReference(ds_ref, "rows")
    schema = [
        SchemaField("id", "INT64", mode="REQUIRED"),
        SchemaField("d", "DATE"),
        SchemaField("t", "TIME"),
        SchemaField("dt", "DATETIME"),
        SchemaField("ts", "TIMESTAMP"),
        SchemaField("payload", "JSON"),
    ]
    csv_text = (
        "id,d,t,dt,ts,payload\n"
        '1,2024-01-15,12:34:56,2024-01-15T06:00:00,2024-01-15T12:34:56Z,"{""k"":1}"\n'
        '2,2025-12-31,23:59:59,2025-12-31T23:59:59,2025-12-31 23:59:59 UTC,"[1,2,3]"\n'
    )
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format="CSV",
        skip_leading_rows=1,
    )
    job = await _run(
        lambda: client.load_table_from_file(
            io.BytesIO(csv_text.encode()),
            table_ref,
            job_config=job_config,
        )
    )
    await _run(lambda: job.result())
    rows = await _run(
        lambda: list(
            client.query(
                "SELECT id, d, t, dt, ts, payload "
                "FROM `test-project.ds_load_csv_types.rows` ORDER BY id"
            ).result()
        )
    )
    assert rows[0]["d"] == dt.date(2024, 1, 15)
    assert rows[0]["t"] == dt.time(12, 34, 56)
    assert rows[0]["dt"] == dt.datetime(2024, 1, 15, 6, 0, 0)
    assert rows[0]["ts"] == dt.datetime(2024, 1, 15, 12, 34, 56, tzinfo=dt.UTC)
    # JSON cells round-trip as already-parsed Python objects via the BQ client.
    payload0 = rows[0]["payload"]
    payload1 = rows[1]["payload"]
    assert (
        payload0 == {"k": 1} if not isinstance(payload0, str) else _json.loads(payload0) == {"k": 1}
    )
    assert (
        payload1 == [1, 2, 3]
        if not isinstance(payload1, str)
        else _json.loads(payload1) == [1, 2, 3]
    )


async def _query_with(
    client: bigquery.Client, sql: str, *params: object
) -> list[tuple[object, ...]]:
    config = bigquery.QueryJobConfig(query_parameters=list(params))
    # `query` goes through jobs.insert and `query_and_wait` through jobs.query.
    job_rows = await _run(lambda: [tuple(r) for r in client.query(sql, job_config=config).result()])
    sync_rows = await _run(
        lambda: [tuple(r) for r in client.query_and_wait(sql, job_config=config)]
    )
    assert job_rows == sync_rows
    return job_rows


@pytest.mark.parametrize(
    ("bq_type", "value"),
    [
        ("STRING", "it's @x ?"),
        ("INT64", 2**60),
        ("FLOAT64", 1.5),
        ("FLOAT64", float("inf")),
        ("BOOL", False),
        ("BYTES", b"\x00\xff"),
        ("DATE", dt.date(2026, 1, 2)),
        ("DATETIME", dt.datetime(2026, 1, 2, 3, 4, 5)),
        ("TIMESTAMP", dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)),
        ("INT64", None),
    ],
)
async def test_scalar_query_parameters(
    emulator: dict[str, int], bq_type: str, value: object
) -> None:
    client = _client(emulator)
    param = bigquery.ScalarQueryParameter("x", bq_type, value)
    assert await _query_with(client, "SELECT @x AS x", param) == [(value,)]


async def test_query_parameters_filter_rows(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    rows = "UNNEST([1, 2, 3, 4]) AS n"
    got = await _query_with(
        client,
        f"SELECT n FROM {rows} WHERE n IN UNNEST(@ns) AND n > @Low ORDER BY n LIMIT @max",
        bigquery.ArrayQueryParameter("ns", "INT64", [1, 2, 3, 4]),
        bigquery.ScalarQueryParameter("low", "INT64", 1),  # names ignore case
        bigquery.ScalarQueryParameter("max", "INT64", 2),
    )
    assert got == [(2,), (3,)]
    empty = bigquery.ArrayQueryParameter("ns", "INT64", [])
    assert await _query_with(client, f"SELECT n FROM {rows} WHERE n IN UNNEST(@ns)", empty) == []


async def test_struct_query_parameters(emulator: dict[str, int]) -> None:
    client = _client(emulator)

    def pair(name: str, team: str | None) -> bigquery.StructQueryParameter:
        return bigquery.StructQueryParameter(
            None,
            bigquery.ScalarQueryParameter("name", "STRING", name),
            bigquery.ScalarQueryParameter("team", "STRING", team),
        )

    got = await _query_with(
        client,
        "SELECT e.name FROM UNNEST(@pairs) AS e WHERE e.team IS NULL OR e.team = 'x' ORDER BY 1",
        bigquery.ArrayQueryParameter(
            "pairs", "STRUCT", [pair("a", None), pair("b", "x"), pair("c", "y")]
        ),
    )
    assert got == [("a",), ("b",)]


async def test_positional_query_parameters(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    got = await _query_with(
        client,
        "SELECT '?' AS q, ? AS a /* ? */ FROM UNNEST([1, 2]) AS n WHERE n IN UNNEST(?) LIMIT ?",
        bigquery.ScalarQueryParameter(None, "STRING", "first"),
        bigquery.ArrayQueryParameter(None, "INT64", [2]),
        bigquery.ScalarQueryParameter(None, "INT64", 5),
    )
    assert got == [("?", "first")]


async def test_query_parameters_in_dml_and_on_the_job(emulator: dict[str, int]) -> None:
    client = _client(emulator)
    await _run(lambda: client.create_dataset("ds_params"))
    table = bigquery.Table("test-project.ds_params.t", schema=[SchemaField("n", "INT64")])
    await _run(lambda: client.create_table(table))
    config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("n", "INT64", 7)]
    )
    sql = "INSERT INTO `test-project.ds_params.t` (n) VALUES (@n)"
    job = await _run(lambda: client.query(sql, job_config=config))
    await _run(job.result)
    assert job.query_parameters == config.query_parameters
    rows = await _run(
        lambda: list(client.query("SELECT n FROM `test-project.ds_params.t`").result())
    )
    assert [r.n for r in rows] == [7]


@pytest.mark.parametrize("sql", ["SELECT @missing", "SELECT ?"])
async def test_missing_query_parameter_is_a_bad_request(emulator: dict[str, int], sql: str) -> None:
    client = _client(emulator)
    with pytest.raises(gax_exceptions.BadRequest, match="parameter"):
        await _run(lambda: client.query(sql).result())
