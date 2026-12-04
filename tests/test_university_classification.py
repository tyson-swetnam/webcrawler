"""Hostname -> institution -> category resolution (Phase-0 item 0.7, Q-F14)."""

import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

from crawler.utils.university_classifier import UniversityClassifier
from crawler.utils.university_name_mapper import (
    UniversityNameMapper,
    normalize_hostname,
    registrable_domain,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "crawler" / "config"


def _peer_hosts():
    data = json.loads((CONFIG_DIR / "peer_institutions.json").read_text())
    hosts = []
    for univ in data["universities"]:
        for source in univ.get("news_sources", []):
            hosts.append((univ["name"], urlparse(source["url"]).netloc.lower()))
    return hosts


@pytest.fixture(scope="module")
def mapper():
    return UniversityNameMapper()


@pytest.fixture(scope="module")
def classifier():
    return UniversityClassifier()


def _category(mapper, classifier, host):
    return classifier.classify(mapper.get_canonical_name(host))


# --- peer precedence -------------------------------------------------------

@pytest.mark.parametrize("name,host", _peer_hosts())
def test_every_peer_news_host_classifies_as_peer(mapper, classifier, name, host):
    assert mapper.get_canonical_name(host) == name
    assert _category(mapper, classifier, host) == "peer"


def test_peer_host_list_is_not_empty():
    assert len(_peer_hosts()) >= 27


@pytest.mark.parametrize("stored_name", [
    # Names already stored on rows from peer newsrooms (r1/hpc config names)
    "University of Massachusetts-Amherst",
    "University of Nevada-Las Vegas",
    "Indiana University Pervasive Technology Institute",
    "Indiana University-Bloomington",
    "University of New Mexico-Main Campus",
    "Pennsylvania State University-Main Campus",
    "University of Pittsburgh-Pittsburgh Campus",
    "University of Washington-Seattle Campus",
    "University of Oklahoma-Norman Campus",
    "North Carolina State University at Raleigh",
    "The University of Tennessee-Knoxville",
    "University of Minnesota-Twin Cities",
    "University of Maryland - College Park",
    # same campus, own host under the peer's registrable domain
    "Arizona State University Campus Immersion",
    "University of South Carolina-Columbia",
    "Rutgers University-New Brunswick",
    "University of Missouri-Columbia",
    # peer canonical_name values
    "Indiana University Bloomington",
    "Virginia Polytechnic Institute and State University",
    # bare hostnames stored as names by older code
    "psu.edu",
    "ou.edu",
    "news.iu.edu",
])
def test_historical_peer_alias_names_classify_as_peer(classifier, stored_name):
    assert classifier.classify(stored_name) == "peer"


# --- facilities keep their category -----------------------------------------

@pytest.mark.parametrize("host,category", [
    ("www.tacc.utexas.edu", "hpc"),            # HPC centre on a university domain
    ("tacc.utexas.edu", "hpc"),                # www-less variant of its host
    ("www.ncsa.illinois.edu", "hpc"),
    ("www.olcf.ornl.gov", "hpc"),
    ("www.sdsc.edu", "hpc"),
    ("www.anl.gov", "national_lab"),
    ("www.llnl.gov", "national_lab"),
    ("www6.slac.stanford.edu", "national_lab"),
    ("www.ll.mit.edu", "national_lab"),
    ("www.arlis.umd.edu", "national_lab"),     # lab on a peer's domain
    ("www.nasa.gov", "national_lab"),
])
def test_facility_hosts_keep_category(mapper, classifier, host, category):
    assert _category(mapper, classifier, host) == category


@pytest.mark.parametrize("name,category", [
    ("Texas Advanced Computing Center", "hpc"),
    ("National Center for Supercomputing Applications", "hpc"),
    ("Purdue Rosen Center for Advanced Computing", "hpc"),
    ("SLAC National Accelerator Laboratory", "national_lab"),
    ("Oak Ridge National Laboratory", "national_lab"),
    ("Indiana University–Purdue University-Indianapolis", "r1"),  # other campus on iu.edu
    ("Stanford University", "r1"),
    ("University of Oxford", "global"),
])
def test_other_names_keep_category(classifier, name, category):
    assert classifier.classify(name) == category


@pytest.mark.parametrize("name", ["Main Campus", "Campus Immersion", "main campus"])
def test_generic_fragment_of_peer_alias_is_not_peer(classifier, name):
    # Long IPEDS alias names must not swallow a generic sitename via the
    # "stored name is a substring of the alias" direction.
    assert classifier.classify(name) == "r1"


def test_name_containing_full_peer_alias_is_peer(classifier):
    assert classifier.classify("News | Pennsylvania State University-Main Campus") == "peer"


def test_classifier_does_not_depend_on_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    c = UniversityClassifier()
    assert c.peer_institutions and c.r1_institutions and c.hpc_exact
    assert c.classify("University of Massachusetts-Amherst") == "peer"


# --- registrable-domain fallback (Q-F14) ------------------------------------

@pytest.mark.parametrize("host,expected", [
    ("news.pku.edu.cn", "pku.edu.cn"),
    ("www.ox.ac.uk", "ox.ac.uk"),
    ("WWW.PSU.EDU:443", "psu.edu"),
    ("news.stanford.edu.", "stanford.edu"),
    ("ac.uk", None),
    ("edu.cn", None),
    ("localhost", None),
    ("", None),
])
def test_registrable_domain(host, expected):
    assert registrable_domain(host) == expected


def test_normalize_hostname():
    assert normalize_hostname(" WWW.Brandeis.EDU:443 ") == "www.brandeis.edu"
    assert normalize_hostname("https://news.mit.edu/x") == "news.mit.edu"


@pytest.mark.parametrize("host,wrong_name", [
    ("news.example.edu.cn", "Tsinghua University"),
    ("www.example.ac.il", "Technion"),
    ("www.example.ac.kr", "KAIST"),
    ("www.example.ac.uk", "University of Oxford"),
    ("www.example.edu.au", "University of Melbourne"),
    ("foo.energy.gov", "Pantex Plant"),
    ("foo.doe.gov", "National Energy Technology Laboratory"),
    ("foo.nasa.gov", "NASA Glenn Research Center"),
    ("foo.navy.mil", "U.S. Naval Research Laboratory"),
])
def test_public_suffix_collisions_do_not_misattribute(mapper, host, wrong_name):
    assert mapper.get_canonical_name(host) != wrong_name
    # unknown hosts fall back to the sitename, not a guessed institution
    assert mapper.get_canonical_name(host, fallback_sitename="Sitename") == "Sitename"


def test_public_suffixes_are_never_mapped(mapper):
    for suffix in ("ac.uk", "edu.cn", "ac.il", "ac.kr", "edu.au", "co.uk"):
        assert suffix not in mapper.hostname_to_name
        assert suffix not in mapper.domain_to_name


@pytest.mark.parametrize("host,name", [
    ("www.pku.edu.cn", "Peking University"),          # same registrable domain
    ("www.csail.mit.edu", "Massachusetts Institute of Technology"),
    ("cs.cmu.edu", "Carnegie Mellon University"),     # not CMU Africa / SEI
    ("hai.stanford.edu", "Stanford University"),      # not SLAC
    ("news.utexas.edu", "The University of Texas at Austin"),
    ("www.utimes.pitt.edu", "University of Pittsburgh"),
    ("www.brandeis.edu:443", "Brandeis University"),
    ("news.ornl.gov", "Oak Ridge National Laboratory"),  # lab, not its HPC unit
])
def test_subdomains_resolve_to_registrable_domain_owner(mapper, host, name):
    assert mapper.get_canonical_name(host) == name


def _write_config(tmp_path, peer=(), r1=(), hpc=(), labs=(), global_=()):
    def entries(items):
        out = []
        for item in items:
            name, url = item[0], item[1]
            entry = {"name": name, "news_sources": [{"type": "primary", "url": url}]}
            if len(item) > 2:
                entry["location"] = {"city": item[2], "state": "XX"}
            out.append(entry)
        return out
    files = {
        "peer_institutions.json": ("universities", peer),
        "r1_universities.json": ("universities", r1),
        "major_facilities.json": ("facilities", hpc),
        "national_laboratories.json": ("facilities", labs),
        "global_institutions.json": ("universities", global_),
    }
    for filename, (key, items) in files.items():
        (tmp_path / filename).write_text(json.dumps({key: entries(items)}))
    return tmp_path


def test_synthetic_cctld_collisions(tmp_path):
    config = _write_config(
        tmp_path,
        global_=[
            ("Uni A", "https://news.a.ac.uk/"),
            ("Uni B", "https://www.b.ac.uk/"),
            ("Uni C", "https://www.c.edu.cn/"),
        ],
        labs=[
            ("Lab One", "https://one.energy.gov/"),
            ("Lab Two", "https://two.energy.gov/"),
            ("Solo Lab", "https://www.solo.gov/"),
        ],
    )
    m = UniversityNameMapper(config)
    assert m.get_canonical_name("research.a.ac.uk") == "Uni A"
    assert m.get_canonical_name("research.b.ac.uk") == "Uni B"
    assert m.get_canonical_name("www.d.ac.uk", "fallback") == "fallback"
    assert m.get_canonical_name("www.d.edu.cn", "fallback") == "fallback"
    assert m.get_canonical_name("three.energy.gov", "fallback") == "fallback"
    assert m.get_canonical_name("news.solo.gov") == "Solo Lab"


def test_synthetic_shared_host_precedence(tmp_path):
    config = _write_config(
        tmp_path,
        peer=[("Peer U", "https://news.peer.edu/")],
        r1=[("Peer U-Main Campus", "https://news.peer.edu/")],
        hpc=[
            ("Peer U Computing Institute", "https://news.peer.edu/"),
            ("Own Host HPC", "https://hpc.peer.edu/"),
        ],
    )
    m = UniversityNameMapper(config)
    c = UniversityClassifier(config)
    assert m.get_canonical_name("news.peer.edu") == "Peer U"
    assert m.get_canonical_name("other.peer.edu") == "Peer U"
    assert m.get_canonical_name("hpc.peer.edu") == "Own Host HPC"
    assert c.classify("Peer U") == "peer"
    assert c.classify("Peer U-Main Campus") == "peer"
    assert c.classify("Peer U Computing Institute") == "peer"
    assert c.classify("Own Host HPC") == "hpc"


def test_synthetic_same_campus_r1_alias(tmp_path):
    config = _write_config(
        tmp_path,
        peer=[("Peer U", "https://news.peer.edu/", "Hometown")],
        r1=[
            ("Peer U Main Campus", "https://today.peer.edu/", "Hometown"),
            ("Peer U Other City", "https://othercity.peer.edu/", "Elsewhere"),
            ("Unrelated U", "https://news.unrelated.edu/", "Hometown"),
        ],
        hpc=[("Peer U HPC", "https://hpc.peer.edu/", "Hometown")],
    )
    c = UniversityClassifier(config)
    assert c.classify("Peer U Main Campus") == "peer"
    assert c.classify("Peer U Other City") == "r1"
    assert c.classify("Unrelated U") == "r1"
    assert c.classify("Peer U HPC") == "hpc"   # facilities need an exact shared host
    # A fragment of the alias is not enough to claim the peer.
    assert c.classify("Main Campus") == "r1"
