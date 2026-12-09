"""Research-only checks using synthetic public-data catalog fixtures."""

import json
from types import SimpleNamespace

import ckan.model as model
import pytest
import rdflib
from ckan.tests import helpers
from rdflib.compare import isomorphic

from ckanext.dcat.harvesters.rdf import DCATRDFHarvester
from ckanext.harvest.model import HarvestGatherError, HarvestJob, HarvestObject
from ckanext.stadtzh_losdharvest import harvester as harvester_module
from ckanext.stadtzh_losdharvest.harvester import StadtzhLosdHarvester
from ckanext.stadtzh_losdharvest.profiles import StadtzhLosdDcatProfile

PREFIXES = """
@prefix dcat: <http://www.w3.org/ns/dcat#> .
@prefix dct: <http://purl.org/dc/terms/> .
@prefix schema: <https://schema.org/> .
"""
PROFILE = "stadtzh_losdharvest_dcat"


def dataset(name, title, filenames):
    subject = f"<https://example.invalid/dataset/{name}>"
    lines = [
        f"{subject} a dcat:Dataset ;",
        f'  schema:alternateName "{name}" ;',
        f'  schema:name "{title}" .',
    ]
    for filename in filenames:
        lines.append(
            f"{subject} dcat:distribution ["
            f" dcat:downloadURL <https://example.invalid/files/{filename}> ;"
            ' dct:format "CSV" ; dcat:mediaType "text/csv" ] .'
        )
    return "\n".join(lines)


def snapshot(*records):
    return PREFIXES + "\n".join(dataset(*record) for record in records) + "\n"


def mock_independent_documents(monkeypatch, serialization):
    documents = {
        "https://example.invalid/view/a": snapshot(
            ("catalog-a", "Example A", ["a.csv"])
        ),
        "https://example.invalid/view/b": snapshot(
            ("catalog-b", "Example B", ["b.csv"])
        ),
    }
    if serialization == "explicit":
        # Each document has an independent local RDF node identifier.
        for url, document in documents.items():
            original = rdflib.Graph().parse(data=document, format="turtle")
            normalized = rdflib.Graph()
            for subject, predicate, value in original:
                if isinstance(subject, rdflib.BNode):
                    subject = rdflib.BNode("distribution")
                if isinstance(value, rdflib.BNode):
                    value = rdflib.BNode("distribution")
                normalized.add((subject, predicate, value))
            documents[url] = normalized.serialize(format="nt")
    listing = PREFIXES + (
        "<https://example.invalid/catalog> schema:dataset "
        "<https://example.invalid/view/a>, <https://example.invalid/view/b> ."
    )

    class Session:
        def __init__(self):
            self.headers = {}

        def get(self, url, stream=False):
            assert url == "https://example.invalid/catalog"
            return SimpleNamespace(
                headers={"content-type": "text/turtle"},
                iter_content=lambda chunk_size: [listing.encode("utf-8")],
            )

    def get_document(self, url, job):
        return documents[str(url)], "text/turtle"

    monkeypatch.setattr(
        harvester_module,
        "requests",
        SimpleNamespace(
            Session=Session, exceptions=harvester_module.requests.exceptions
        ),
    )
    monkeypatch.setattr(
        DCATRDFHarvester.__mro__[1], "_get_content_and_type", get_document
    )
    return documents


@pytest.mark.ckan_config("ckanext.dcat.rdf.profiles", PROFILE)
@pytest.mark.parametrize("serialization", ["anonymous", "explicit"])
def test_di01_independent_document_graphs(monkeypatch, serialization):
    documents = mock_independent_documents(monkeypatch, serialization)
    content, kind = StadtzhLosdHarvester()._get_content_and_type(
        "https://example.invalid/catalog", None
    )
    assert kind == "text/turtle"
    expected = rdflib.Graph()
    for document in documents.values():
        expected.parse(data=document, format="turtle")
    actual = rdflib.Graph().parse(data=content, format="turtle")
    assert isomorphic(actual, expected)


@pytest.fixture
def empty_catalog(monkeypatch):
    monkeypatch.setattr(
        StadtzhLosdDcatProfile,
        "_get_publisher_for_dataset_ref",
        lambda self, ref: None,
    )
    # The test covers catalog persistence, not the optional background loader.
    monkeypatch.setattr(
        StadtzhLosdHarvester, "_touch_resources", lambda self, data: None
    )
    harvester = StadtzhLosdHarvester()
    source = helpers.call_action(
        "harvest_source_create",
        {},
        title="Synthetic LOSD catalog",
        name="synthetic-losd-catalog",
        url="https://example.invalid/catalog",
        source_type="stadtzh_losdharvest",
        config=json.dumps({"rdf_format": "text/turtle"}),
    )

    def apply(content=None):
        def get_content(self, url, job, page=1, content_type=None):
            return content, "text/turtle"

        if content is not None:
            monkeypatch.setattr(
                StadtzhLosdHarvester, "_get_content_and_type", get_content
            )
        created = helpers.call_action(
            "harvest_job_create", {}, source_id=source["id"], run=False
        )
        job = model.Session.query(HarvestJob).filter_by(id=created["id"]).one()
        object_ids = harvester.gather_stage(job)
        if not object_ids:
            errors = model.Session.query(HarvestGatherError).filter_by(job=job).all()
            raise RuntimeError(
                f"Synthetic catalog gather did not produce objects: "
                f"{[error.message for error in errors]}"
            )
        for object_id in object_ids:
            obj = model.Session.query(HarvestObject).filter_by(id=object_id).one()
            if harvester.fetch_stage(obj) is not True:
                raise RuntimeError("Synthetic catalog fetch did not succeed")
            if harvester.import_stage(obj) is not True:
                raise RuntimeError("Synthetic catalog import did not succeed")
        # Queue orchestration is outside this direct stage-level test.
        job = model.Session.query(HarvestJob).filter_by(id=created["id"]).one()
        job.status = "Finished"
        model.Session.commit()
        return object_ids

    def show(name):
        return helpers.call_action("package_show", {}, id=name)

    return apply, show


@pytest.fixture
def catalog(empty_catalog):
    apply, show = empty_catalog
    apply(
        snapshot(
            ("catalog-a", "Example A", ["a.csv", "a-detail.csv"]),
            ("catalog-b", "Example B", ["b.csv"]),
        )
    )
    return apply, show


@pytest.mark.usefixtures("with_plugins", "clean_db", "clean_index")
@pytest.mark.ckan_config("ckanext.dcat.rdf.profiles", PROFILE)
@pytest.mark.parametrize("serialization", ["anonymous", "explicit"])
def test_di01_persisted_resource_associations(
    monkeypatch, empty_catalog, serialization
):
    apply, show = empty_catalog
    mock_independent_documents(monkeypatch, serialization)
    apply()
    assert {r["url"] for r in show("catalog-a")["resources"]} == {
        "https://example.invalid/files/a.csv"
    }
    assert {r["url"] for r in show("catalog-b")["resources"]} == {
        "https://example.invalid/files/b.csv"
    }


@pytest.mark.usefixtures("with_plugins", "clean_db", "clean_index")
@pytest.mark.ckan_config("ckanext.dcat.rdf.profiles", PROFILE)
def test_di02_dataset_identity_after_title_update(catalog):
    apply, show = catalog
    before = show("catalog-a")
    apply(
        snapshot(
            ("catalog-a", "Example A revised", ["a.csv", "a-detail.csv"]),
            ("catalog-b", "Example B", ["b.csv"]),
        )
    )
    after = show("catalog-a")
    assert after["id"] == before["id"]
    assert after["title"] == "Example A revised"


@pytest.mark.usefixtures("with_plugins", "clean_db", "clean_index")
@pytest.mark.ckan_config("ckanext.dcat.rdf.profiles", PROFILE)
def test_di03_resource_identity_after_reordering(catalog):
    apply, show = catalog

    def resource_ids(data):
        return {item["url"]: item["id"] for item in data["resources"]}

    before = resource_ids(show("catalog-a"))
    assert len(before) == 2
    apply(
        snapshot(
            ("catalog-a", "Example A", ["a-detail.csv", "a.csv"]),
            ("catalog-b", "Example B", ["b.csv"]),
        )
    )
    assert resource_ids(show("catalog-a")) == before


@pytest.mark.usefixtures("with_plugins", "clean_db", "clean_index")
@pytest.mark.ckan_config("ckanext.dcat.rdf.profiles", PROFILE)
def test_di06_snapshot_consistency_after_reordering(catalog):
    apply, show = catalog

    def state():
        result = {}
        for name in ("catalog-a", "catalog-b"):
            data = show(name)
            result[name] = (
                data["id"],
                data["title"],
                sorted((item["id"], item["url"]) for item in data["resources"]),
            )
        return result

    before = state()
    apply(
        snapshot(
            ("catalog-b", "Example B", ["b.csv"]),
            ("catalog-a", "Example A", ["a.csv", "a-detail.csv"]),
        )
    )
    assert state() == before
