"""
University Classifier - Categorizes universities into Peer, R1, HPC, National Lab, and Global
"""
import json
from pathlib import Path
from typing import Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from crawler.utils.university_name_mapper import (
    UniversityNameMapper,
    normalize_hostname,
    registrable_domain,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


class UniversityClassifier:
    """Classifies universities and facilities into five categories for HTML display"""

    def __init__(self, config_dir: Optional[Path] = None):
        # Anchored on this file, not the CWD, so callers outside the repo
        # root (tests, scripts) don't silently get empty sets.
        self.config_dir = Path(config_dir) if config_dir else CONFIG_DIR
        self.peer_institutions = self._load_peer_institutions()
        self.r1_institutions = self._load_r1_institutions()
        self.hpc_exact, self.hpc_fuzzy = self._load_hpc_centers()
        self.national_labs_exact, self.national_labs_fuzzy = self._load_national_labs()
        self.global_exact, self.global_fuzzy = self._load_global_institutions()
        self._apply_peer_aliases()
        self._name_mapper: Optional[UniversityNameMapper] = None

        # Common abbreviations mapping
        self.abbreviations = {
            'mit': 'massachusetts institute of technology',
            'stanford': 'stanford university',
            'harvard': 'harvard university',
            'berkeley': 'university of california, berkeley',
            'uc berkeley': 'university of california, berkeley',
            'cmu': 'carnegie mellon university',
            'caltech': 'california institute of technology',
            'penn': 'university of pennsylvania',
            'columbia': 'columbia university',
            'cornell': 'cornell university',
            'duke': 'duke university',
            'yale': 'yale university',
            'princeton': 'princeton university',
            'uchicago': 'university of chicago',
            'jhu': 'johns hopkins university',
            'northwestern': 'northwestern university',
            'brown': 'brown university',
            'dartmouth': 'dartmouth college',
            'rice': 'rice university',
            'vanderbilt': 'vanderbilt university',
            'ucla': 'university of california, los angeles',
            'ucsd': 'university of california, san diego',
            'gatech': 'georgia institute of technology',
            'georgia tech': 'georgia institute of technology',
            'uiuc': 'university of illinois urbana-champaign',
            'umich': 'university of michigan',
            'uw': 'university of washington',
            'ut austin': 'university of texas at austin',
            # Global institution abbreviations
            'eth': 'eth zurich',
            'epfl': 'epfl',
            'oxford': 'university of oxford',
            'cambridge': 'university of cambridge',
            'imperial': 'imperial college london',
            'ucl': 'university college london',
            'tsinghua': 'tsinghua university',
            'peking': 'peking university',
            'utokyo': 'university of tokyo',
            'kaist': 'kaist',
            'nus': 'national university of singapore',
            'ntu': 'nanyang technological university',
            'technion': 'technion',
            # National lab abbreviations
            'anl': 'argonne national laboratory',
            'llnl': 'lawrence livermore national laboratory',
            'lanl': 'los alamos national laboratory',
            'ornl': 'oak ridge national laboratory',
            'lbnl': 'lawrence berkeley national laboratory',
            'snl': 'sandia national laboratories',
            'pnnl': 'pacific northwest national laboratory',
            'bnl': 'brookhaven national laboratory',
            'slac': 'slac national accelerator laboratory',
            'fermilab': 'fermi national accelerator laboratory',
            'inl': 'idaho national laboratory',
            'nrel': 'national renewable energy laboratory',
            'pppl': 'princeton plasma physics laboratory',
            'srnl': 'savannah river national laboratory',
            'netl': 'national energy technology laboratory',
            'jpl': 'nasa jpl',
            'darpa': 'darpa',
            'mitre': 'mitre corporation',
            'rand': 'rand corporation',
            'lincoln lab': 'mit lincoln laboratory',
            'jhu apl': 'johns hopkins apl',
            'sei': 'cmu software engineering institute',
            'nist': 'nist',
            'nsf': 'national science foundation',
            'arpa-e': 'arpa-e',
        }

    def _load_peer_institutions(self) -> Set[str]:
        """Load peer institution names from peer_institutions.json"""
        path = self.config_dir / "peer_institutions.json"
        if not path.exists():
            return set()

        with open(path, 'r') as f:
            data = json.load(f)

        universities = data.get('universities', [])
        names = {univ['name'].lower() for univ in universities}
        # canonical_name is the IPEDS-style formal name ("Indiana University
        # Bloomington"), which older rows carry as university_name.
        names |= {univ['canonical_name'].lower() for univ in universities if univ.get('canonical_name')}
        return names

    def _load_r1_institutions(self) -> Set[str]:
        """Load R1 institution names from r1_universities.json"""
        path = self.config_dir / "r1_universities.json"
        if not path.exists():
            return set()

        with open(path, 'r') as f:
            data = json.load(f)

        universities = data.get('universities', [])
        return {univ['name'].lower() for univ in universities}

    def _load_hpc_centers(self) -> Tuple[Set[str], Set[str]]:
        """Load HPC & Research Center names from major_facilities.json.
        Returns (exact_match_set, fuzzy_match_set). Short abbreviations
        are only in the exact set to prevent false substring matches."""
        path = self.config_dir / "major_facilities.json"
        if not path.exists():
            return set(), set()

        with open(path, 'r') as f:
            data = json.load(f)

        facilities = data.get('facilities', [])
        exact = set()
        fuzzy = set()
        for facility in facilities:
            name = facility['name'].lower()
            exact.add(name)
            fuzzy.add(name)
            if facility.get('abbreviation'):
                abbrev = facility['abbreviation'].lower()
                exact.add(abbrev)
                if len(abbrev) >= 5:
                    fuzzy.add(abbrev)
        return exact, fuzzy

    def _load_national_labs(self) -> Tuple[Set[str], Set[str]]:
        """Load national laboratory names from national_laboratories.json.
        Returns (exact_match_set, fuzzy_match_set). Short abbreviations
        are only in the exact set to prevent false substring matches."""
        path = self.config_dir / "national_laboratories.json"
        if not path.exists():
            return set(), set()

        with open(path, 'r') as f:
            data = json.load(f)

        facilities = data.get('facilities', [])
        exact = set()
        fuzzy = set()
        for facility in facilities:
            name = facility['name'].lower()
            exact.add(name)
            fuzzy.add(name)
            if facility.get('abbreviation'):
                abbrev = facility['abbreviation'].lower()
                exact.add(abbrev)
                if len(abbrev) >= 5:
                    fuzzy.add(abbrev)
        return exact, fuzzy

    def _load_global_institutions(self) -> Tuple[Set[str], Set[str]]:
        """Load global institution names from global_institutions.json.
        Returns (exact_match_set, fuzzy_match_set). Short abbreviations
        are only in the exact set to prevent false substring matches."""
        path = self.config_dir / "global_institutions.json"
        if not path.exists():
            return set(), set()

        with open(path, 'r') as f:
            data = json.load(f)

        universities = data.get('universities', [])
        exact = set()
        fuzzy = set()
        for univ in universities:
            name = univ['name'].lower()
            exact.add(name)
            fuzzy.add(name)
            if univ.get('abbreviation'):
                abbrev = univ['abbreviation'].lower()
                exact.add(abbrev)
                if len(abbrev) >= 5:
                    fuzzy.add(abbrev)
        return exact, fuzzy

    def _load_entries(self, filename: str, key: str) -> Dict[str, Tuple[Set[str], Tuple[str, str]]]:
        """Map each entry name (lower-cased) to (news hosts, (city, state))."""
        path = self.config_dir / filename
        if not path.exists():
            return {}
        with open(path, 'r') as f:
            data = json.load(f)
        entries: Dict[str, Tuple[Set[str], Tuple[str, str]]] = {}
        for entry in data.get(key, []):
            name = (entry.get('name') or '').lower()
            if not name:
                continue
            location = entry.get('location') if isinstance(entry.get('location'), dict) else {}
            place = ((location.get('city') or '').lower(), (location.get('state') or '').lower())
            hosts, _ = entries.setdefault(name, (set(), place))
            for source in entry.get('news_sources', []) or []:
                host = normalize_hostname(urlparse(source.get('url') or '').netloc)
                if host:
                    hosts.add(host)
        return entries

    def _apply_peer_aliases(self) -> None:
        """
        Reclassify entries that are really a peer institution under another
        name, so their stories land in the Peer tab.

        r1_universities.json lists most peers again under IPEDS names
        ("University of Massachusetts-Amherst", "Arizona State University
        Campus Immersion") and major_facilities.json points Indiana PTI at
        news.iu.edu; rows stored with those names come from the peer's own
        newsroom. Rules:

        - Any entry whose news hosts are *all* exact peer news hosts is an
          alias (it has no newsroom of its own).
        - An R1 entry whose hosts all sit under a peer's registrable domain
          and whose (city, state) matches that peer is the same campus
          (news.asu.edu, www.rutgers.edu, showme.missouri.edu). A different
          campus on the same domain (IUPUI on indianapolis.iu.edu) is not.
        - Facilities with their own host (tacc.utexas.edu, UMD ARLIS) keep
          their category.

        The documented name priority (national_lab > hpc > peer > global >
        r1) is unchanged; only set membership moves.
        """
        self.peer_aliases: Set[str] = set()
        peer_hosts: Set[str] = set()
        peer_domains: Dict[str, Set[Tuple[str, str]]] = {}
        for hosts, place in self._load_entries("peer_institutions.json", "universities").values():
            peer_hosts |= hosts
            for host in hosts:
                domain = registrable_domain(host)
                if domain:
                    peer_domains.setdefault(domain, set()).add(place)
        if not peer_hosts:
            return

        def same_campus(hosts: Set[str], place: Tuple[str, str]) -> bool:
            if not all(place):
                return False
            return all(place in peer_domains.get(registrable_domain(h) or '', set()) for h in hosts)

        others = [
            ("r1_universities.json", "universities", (self.r1_institutions,), True),
            ("major_facilities.json", "facilities", (self.hpc_exact, self.hpc_fuzzy), False),
            ("national_laboratories.json", "facilities", (self.national_labs_exact, self.national_labs_fuzzy), False),
            ("global_institutions.json", "universities", (self.global_exact, self.global_fuzzy), False),
        ]
        for filename, key, name_sets, match_campus in others:
            for name, (hosts, place) in self._load_entries(filename, key).items():
                if not hosts or name in self.peer_institutions:
                    continue
                if hosts <= peer_hosts or (match_campus and same_campus(hosts, place)):
                    self.peer_aliases.add(name)
                    for name_set in name_sets:
                        name_set.discard(name)
        self.peer_institutions |= self.peer_aliases

    def _classify_hostname(self, hostname: str) -> Optional[str]:
        """Classify a name that is really a hostname ("psu.edu", "news.iu.edu")."""
        if self._name_mapper is None:
            self._name_mapper = UniversityNameMapper(self.config_dir)
        mapped = self._name_mapper.get_canonical_name(hostname)
        if mapped and not self._looks_like_hostname(mapped):
            return self.classify(mapped)
        return None

    @staticmethod
    def _looks_like_hostname(name: str) -> bool:
        name = name.strip()
        return '.' in name and ' ' not in name and not name.endswith('.')

    def _normalize_name(self, name: str) -> str:
        """
        Normalize university name for better matching.
        Removes common variations like 'The', trailing commas, etc.
        """
        if not name:
            return ''

        name = name.lower().strip()

        # Remove common prefixes
        prefixes_to_remove = ['the ', 'university of ', 'university at ']
        for prefix in prefixes_to_remove:
            if name.startswith(prefix):
                name = name[len(prefix):]

        return name.strip()

    def classify(self, university_name: str) -> str:
        """
        Classify a university or facility into one of five categories.
        Priority: national_lab > hpc > peer > global > r1

        Args:
            university_name: Name of the university or facility

        Returns:
            'peer', 'r1', 'hpc', 'national_lab', or 'global'
        """
        if not university_name:
            return 'r1'

        name_lower = university_name.lower()

        # Check abbreviation expansion first
        if name_lower in self.abbreviations:
            name_lower = self.abbreviations[name_lower]

        # Check national labs first (highest priority) - exact match
        if name_lower in self.national_labs_exact:
            return 'national_lab'

        # Check HPC centers - exact match
        if name_lower in self.hpc_exact:
            return 'hpc'

        # Check peer institutions
        if name_lower in self.peer_institutions:
            return 'peer'

        # Check global institutions - exact match
        if name_lower in self.global_exact:
            return 'global'

        # Check R1 exact match
        if name_lower in self.r1_institutions:
            return 'r1'

        # Older rows stored the bare hostname as the name ("psu.edu")
        if self._looks_like_hostname(university_name):
            by_host = self._classify_hostname(university_name)
            if by_host:
                return by_host

        # Fuzzy matching with normalized names
        # Uses fuzzy sets that exclude short abbreviations to prevent
        # false positives (e.g. "ida" matching "florida")
        normalized = self._normalize_name(university_name)
        if normalized:
            # Check national labs fuzzy
            for lab in self.national_labs_fuzzy:
                if len(lab) >= 5 and (normalized in lab or lab in normalized):
                    return 'national_lab'

            # Check HPC centers fuzzy
            for hpc in self.hpc_fuzzy:
                if len(hpc) >= 5 and (normalized in hpc or hpc in normalized):
                    return 'hpc'

            # Check peer institutions fuzzy. Aliases are long IPEDS-style
            # names ("...-main campus", "...campus immersion"), so only let
            # them match when the stored name contains the whole alias;
            # otherwise a generic sitename like "Main Campus" would hit one.
            for peer in self.peer_institutions:
                if peer in normalized or (
                    normalized in peer and peer not in self.peer_aliases
                ):
                    return 'peer'

            # Check global institutions fuzzy
            for glob in self.global_fuzzy:
                if len(glob) >= 5 and (normalized in glob or glob in normalized):
                    return 'global'

            # Check R1 institutions fuzzy
            for r1 in self.r1_institutions:
                if normalized in r1 or r1 in normalized:
                    return 'r1'

        # Default to r1 category
        return 'r1'

    def get_category_stats(self) -> Tuple[int, int, int, int, int]:
        """
        Get counts of sources in each category.

        Returns:
            Tuple of (peer_count, r1_count, hpc_count, national_lab_count, global_count)
        """
        return (
            len(self.peer_institutions),
            len(self.r1_institutions),
            len(self.hpc_exact),
            len(self.national_labs_exact),
            len(self.global_exact)
        )
