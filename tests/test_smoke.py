from importlib import import_module
from pathlib import Path


def test_packages_import_from_expected_locations():
    import atlasrag

    for name in ("strata", "strata.adapters", "strata.ingestion", "strata.pipeline"):
        assert import_module(name).__name__ == name
    vendor_src = Path(__file__).resolve().parents[1] / "vendor" / "AtlasRAG" / "src"
    assert Path(atlasrag.__file__).resolve().is_relative_to(vendor_src)
