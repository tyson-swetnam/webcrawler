"""
University name mapper to convert hostnames to canonical university names.

This module helps standardize university names across different sources by mapping
hostnames to canonical names from the configuration files.
"""

import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from courlan import extract_domain
from tld import is_tld

logger = logging.getLogger(__name__)

# Source categories (match UniversityClassifier's categories, plus 'legacy').
UNIVERSITY_CATEGORIES = ('peer', 'legacy', 'r1', 'global')
FACILITY_CATEGORIES = ('hpc', 'national_lab')

# Exact-host precedence when several config entries list the same news host.
# Lower rank wins; equal ranks keep the historical "later file overrides
# earlier file" behaviour. A peer institution's configured newsroom is that
# institution's own news, so peer beats everything: r1_universities.json
# repeats most peers under IPEDS names ("University of Massachusetts-Amherst")
# and major_facilities.json points Indiana PTI at news.iu.edu, and letting
# those win pushed ~69% of peer stories into the R1/HPC tabs. Facilities with
# their own host (tacc.utexas.edu, ncsa.illinois.edu) are unaffected.
HOST_PRECEDENCE = {
    'peer': 0,
    'national_lab': 1,
    'hpc': 1,
    'global': 1,
    'r1': 2,
    'legacy': 3,
}


def normalize_hostname(hostname: str) -> str:
    """Lower-case a hostname and strip any port and trailing dot."""
    host = (hostname or '').strip().lower()
    if '://' in host:
        host = urlparse(host).netloc
    host = host.rsplit('@', 1)[-1]
    if ':' in host:
        host = host.split(':', 1)[0]
    return host.rstrip('.')


def registrable_domain(hostname: str) -> Optional[str]:
    """
    Return the registrable domain (public suffix + one label) of a hostname,
    e.g. news.pku.edu.cn -> pku.edu.cn, www.ox.ac.uk -> ox.ac.uk.

    Returns None for hosts that are themselves a public suffix (ac.uk, edu.cn)
    or that have no recognised suffix (localhost, IP addresses).
    """
    host = normalize_hostname(hostname)
    if not host or '.' not in host or is_tld(host):
        return None
    domain = extract_domain(f"http://{host}")
    if not domain or is_tld(domain):
        return None
    return domain


class UniversityNameMapper:
    """Maps hostnames to canonical university names."""

    # Source files to load: (filename, key_for_entries, name_field, category)
    SOURCE_FILES = [
        ("universities.json", None, "name", "legacy"),     # Legacy format (list of dicts)
        ("peer_institutions.json", "universities", "name", "peer"),
        ("r1_universities.json", "universities", "name", "r1"),
        ("major_facilities.json", "facilities", "name", "hpc"),
        ("national_laboratories.json", "facilities", "name", "national_lab"),
        ("global_institutions.json", "universities", "name", "global"),
    ]

    def __init__(self, config_path: Optional[Path] = None):
        """
        Initialize the mapper with university configuration.

        Args:
            config_path: Path to config directory. If None, uses default location.
        """
        if config_path is None:
            config_dir = Path(__file__).parent.parent / "config"
        else:
            # Support both file path (legacy) and directory path
            config_dir = config_path if config_path.is_dir() else config_path.parent

        # Exact news host -> canonical name (resolved by HOST_PRECEDENCE)
        self.hostname_to_name: Dict[str, str] = {}
        # Registrable domain -> canonical name, for hosts not listed exactly
        self.domain_to_name: Dict[str, str] = {}
        self._host_rank: Dict[str, int] = {}
        # Registrable domain -> [(category, name)] in load order
        self._domain_candidates: Dict[str, List[Tuple[str, str]]] = {}
        self._load_all_sources(config_dir)
        self._resolve_domains()

    def _load_all_sources(self, config_dir: Path) -> None:
        """
        Load all source configuration files and build hostname mapping.

        Args:
            config_dir: Path to the config directory
        """
        total_loaded = 0

        for filename, entries_key, name_field, category in self.SOURCE_FILES:
            filepath = config_dir / filename
            if not filepath.exists():
                continue

            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                # Get the entries list
                if entries_key is None:
                    # Legacy format: top-level list
                    if isinstance(data, list):
                        entries = data
                    else:
                        continue
                else:
                    entries = data.get(entries_key, [])

                count = self._process_entries(entries, name_field, category)
                total_loaded += count
                logger.debug(f"Loaded {count} mappings from {filename}")

            except Exception as e:
                logger.warning(f"Failed to load {filename}: {e}")

        logger.info(f"Loaded {len(self.hostname_to_name)} hostname mappings from {total_loaded} sources")

    def _process_entries(self, entries: list, name_field: str, category: str = 'legacy') -> int:
        """
        Process a list of entries and add hostname mappings.

        Every news source host of an entry is registered (the spider crawls
        primary + ai_tag + secondary sources), not only the primary one.

        Args:
            entries: List of source dictionaries
            name_field: Key to use for the institution name
            category: Source category used for precedence (see HOST_PRECEDENCE)

        Returns:
            Number of entries processed
        """
        rank = HOST_PRECEDENCE.get(category, max(HOST_PRECEDENCE.values()))
        count = 0
        for entry in entries:
            name = entry.get(name_field)
            if not name:
                continue

            hostnames = [
                normalize_hostname(urlparse(url).netloc)
                for url in self._extract_news_urls(entry)
            ]
            hostnames = [h for h in dict.fromkeys(hostnames) if h]
            if not hostnames:
                continue

            for hostname in hostnames:
                # Explicit precedence instead of "last file loaded wins"
                if rank <= self._host_rank.get(hostname, rank):
                    self.hostname_to_name[hostname] = name
                    self._host_rank[hostname] = rank

                domain = registrable_domain(hostname)
                if domain:
                    candidates = self._domain_candidates.setdefault(domain, [])
                    if (category, name) not in candidates:
                        candidates.append((category, name))

            count += 1

        return count

    def _resolve_domains(self) -> None:
        """
        Pick an owner for each registrable domain, used for hosts that are not
        configured exactly (e.g. www.csail.mit.edu -> MIT).

        - A university owns its registrable domain: facilities hosted under it
          (SLAC on stanford.edu, TACC on utexas.edu) are sub-units, so unknown
          subdomains go to the university. Peer wins, then the first
          university-level entry in load order.
        - Facility-only domains map only when unambiguous (a single name, or
          a single national lab hosting its own HPC unit). Shared government
          domains (energy.gov, doe.gov, nasa.gov, navy.mil) host many
          independent labs, so an unknown subdomain is left unmapped rather
          than credited to whichever lab happened to load first.
        """
        self.domain_to_name = {}
        for domain, candidates in self._domain_candidates.items():
            universities = [(c, n) for c, n in candidates if c in UNIVERSITY_CATEGORIES]
            if universities:
                peers = [n for c, n in universities if c == 'peer']
                self.domain_to_name[domain] = peers[0] if peers else universities[0][1]
                continue
            names = {n for _, n in candidates}
            labs = {n for c, n in candidates if c == 'national_lab'}
            if len(names) == 1:
                self.domain_to_name[domain] = names.pop()
            elif len(labs) == 1:
                # A lab owns its domain over its own HPC unit (ornl.gov: ORNL, not NCCS)
                self.domain_to_name[domain] = labs.pop()

    @staticmethod
    def _extract_news_urls(entry: dict) -> List[str]:
        """Extract all news URLs of an entry, primary first."""
        urls: List[str] = []
        primary = UniversityNameMapper._extract_news_url(entry)
        if primary:
            urls.append(primary)
        news_sources = entry.get('news_sources', [])
        if isinstance(news_sources, list):
            urls.extend(str(ns['url']) for ns in news_sources if isinstance(ns, dict) and ns.get('url'))
        return urls

    @staticmethod
    def _extract_news_url(entry: dict) -> Optional[str]:
        """Extract the primary news URL from various source formats."""
        # Legacy format: direct news_url field
        if 'news_url' in entry:
            return entry['news_url']

        # Schema v3.0.0: news_sources array
        news_sources = entry.get('news_sources', [])
        if isinstance(news_sources, list) and news_sources:
            # Find primary source
            for ns in news_sources:
                if ns.get('type') == 'primary':
                    return ns.get('url')
            # Fallback to first source
            return news_sources[0].get('url')

        # Legacy nested format
        if 'news' in entry:
            news = entry['news']
            return news.get('main_url') or news.get('url')

        return None

    def get_canonical_name(self, hostname: str, fallback_sitename: Optional[str] = None) -> str:
        """
        Get the canonical university name for a given hostname.

        Args:
            hostname: The hostname to look up (e.g., 'news.stanford.edu')
            fallback_sitename: Optional fallback name if hostname not found

        Returns:
            The canonical university name, fallback sitename, or the hostname if neither found
        """
        if not hostname:
            return fallback_sitename or "Unknown"

        # Normalize hostname
        hostname = normalize_hostname(hostname)

        # Try exact match first, then the nearest configured parent host
        # (tacc.utexas.edu / a.tacc.utexas.edu -> www.tacc.utexas.edu), with
        # and without "www.", stopping above the registrable domain (whose
        # owner is decided by _resolve_domains, so foo.energy.gov is never
        # credited to whichever lab is configured at www.energy.gov).
        domain = registrable_domain(hostname)
        labels = hostname.split('.')
        for i in range(len(labels)):
            candidate = '.'.join(labels[i:])
            if i > 0 and candidate == domain:
                break
            bare = candidate[4:] if candidate.startswith('www.') else candidate
            for variant in (candidate, bare, f"www.{bare}"):
                if variant in self.hostname_to_name:
                    return self.hostname_to_name[variant]
            if not domain or candidate == domain:
                break

        # Fall back to the registrable domain (public-suffix aware, so
        # news.pku.edu.cn is looked up as pku.edu.cn, never as edu.cn)
        if domain and domain in self.domain_to_name:
            return self.domain_to_name[domain]

        # If no match found, use fallback or hostname
        if fallback_sitename:
            logger.debug(f"No mapping found for {hostname}, using fallback: {fallback_sitename}")
            return fallback_sitename
        else:
            logger.debug(f"No mapping found for {hostname}, using hostname as name")
            return hostname


# Global mapper instance
_mapper_instance: Optional[UniversityNameMapper] = None


def get_mapper() -> UniversityNameMapper:
    """
    Get the global UniversityNameMapper instance.

    Returns:
        The singleton mapper instance
    """
    global _mapper_instance
    if _mapper_instance is None:
        _mapper_instance = UniversityNameMapper()
    return _mapper_instance
