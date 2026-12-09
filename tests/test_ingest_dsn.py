"""Exercise the integration fixture's DSN without a database connection."""

from psycopg.conninfo import conninfo_to_dict
from test_ingest_integration import _dsn_for_schema


def test_schema_dsn_round_trips_libpq_options() -> None:
    dsn = "postgresql://tester@127.0.0.1:15432/strata?application_name=strata+tests"
    scoped = _dsn_for_schema(dsn, "strata_p11_encoding_check")

    assert "+search_path" not in scoped
    params = conninfo_to_dict(scoped)
    assert params["options"] == "-c search_path=strata_p11_encoding_check"
    assert params["application_name"] == "strata+tests"
