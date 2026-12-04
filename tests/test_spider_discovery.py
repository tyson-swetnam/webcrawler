"""Tests for spider request identity, offsite scoping and discovery helpers
(User-Agent, registrable-domain allowlist, sitemap loc joining, comment-feed
filtering, event/calendar exclusion). No network or DB."""

from scrapy import Request
from scrapy.downloadermiddlewares.offsite import OffsiteMiddleware
from scrapy.downloadermiddlewares.useragent import UserAgentMiddleware
from scrapy.http import XmlResponse
from scrapy.utils.conf import build_component_list
from scrapy.utils.test import get_crawler

from crawler.config.settings import Settings, settings
from crawler.spiders.university_spider import UniversityNewsSpider, registrable_domain
from crawler.utils.source_health import SourceHealthTracker

UA_MIDDLEWARE = 'scrapy.downloadermiddlewares.useragent.UserAgentMiddleware'


# ───────────────────────────── User-Agent ─────────────────────────────

def test_user_agent_middleware_enabled_and_sets_configured_header():
    crawler = get_crawler(UniversityNewsSpider)
    assert crawler.settings.get('USER_AGENT') == settings.user_agent

    enabled = build_component_list(crawler.settings.getwithbase('DOWNLOADER_MIDDLEWARES'))
    assert UA_MIDDLEWARE in enabled

    spider = UniversityNewsSpider.from_crawler(crawler)
    middleware = UserAgentMiddleware.from_crawler(crawler)
    middleware.spider_opened(spider)
    request = Request('https://news.example.edu/')
    middleware.process_request(request)
    assert request.headers.get('User-Agent') == settings.user_agent.encode()


def test_default_user_agent_identifies_project_and_contact():
    # Check the shipped default, not the live instance: a local .env/USER_AGENT
    # override must not make this pass or fail. CI sets no override, so this
    # is the string every crawled site sees. Webmasters need both the project
    # URL and an operator contact to whitelist or report the bot.
    default = Settings.model_fields['user_agent'].default
    assert default.startswith('AIUniversityNewsBot/')
    assert 'tyson-swetnam.github.io' in default
    assert 'mailto:' in default
    # WAFs (e.g. news.unl.edu) 403 any UA containing these tokens.
    for token in ('webcrawler', 'crawler', 'scraper', 'spider'):
        assert token not in default.lower()


# ───────────────────────── registrable domain ─────────────────────────

def test_registrable_domain_collapses_sibling_subdomains():
    assert registrable_domain('https://news.mit.edu/2026/story') == 'mit.edu'
    assert registrable_domain('https://www.mit.edu/news') == 'mit.edu'
    assert registrable_domain('https://news.caltech.edu') == 'caltech.edu'
    assert registrable_domain('https://www.caltech.edu/about/news') == 'caltech.edu'
    assert registrable_domain('https://ai.stanford.edu') == 'stanford.edu'
    assert registrable_domain('https://WWW.MIT.EDU:443/a') == 'mit.edu'  # no port, lowercased
    assert registrable_domain('news.mit.edu') == 'mit.edu'  # bare host


def test_registrable_domain_respects_multi_label_cctld_suffixes():
    # Must stop at the institution, not collapse every university into ac.uk
    assert registrable_domain('https://www.ox.ac.uk/news') == 'ox.ac.uk'
    assert registrable_domain('https://www.cam.ac.uk/research') == 'cam.ac.uk'
    assert registrable_domain('https://news.unsw.edu.au/a') == 'unsw.edu.au'
    assert registrable_domain('https://www.u-tokyo.ac.jp/en') == 'u-tokyo.ac.jp'
    assert registrable_domain('https://www.kyoto-u.ac.jp/en/news') == 'kyoto-u.ac.jp'
    for collapsed in ('ac.uk', 'edu.au', 'ac.jp'):
        assert registrable_domain(f'https://www.example.{collapsed}') != collapsed


def test_registrable_domain_fallbacks():
    assert registrable_domain('http://192.168.1.1/x') == '192.168.1.1'
    assert registrable_domain('http://localhost:8000/') == 'localhost'
    assert registrable_domain('') is None
    assert registrable_domain('https://') is None


def test_allowed_domains_use_registrable_domain(monkeypatch):
    sources = [
        {'name': 'MIT', 'news_url': 'https://www.mit.edu/news'},
        {'name': 'Oxford', 'news_url': 'https://www.ox.ac.uk/news',
         'sitemaps': ['https://sitemaps.ox.ac.uk/sitemap.xml']},
        {'name': 'Cambridge', 'news_url': 'https://www.cam.ac.uk/news'},
    ]
    monkeypatch.setattr(type(settings), 'get_university_sources', lambda self: sources)
    monkeypatch.setattr(SourceHealthTracker, 'should_skip', lambda self, hostname: False)
    spider = UniversityNewsSpider()
    assert sorted(spider.allowed_domains) == ['cam.ac.uk', 'mit.edu', 'ox.ac.uk']
    # Per-instance list: a second spider doesn't inherit the first's domains
    assert UniversityNewsSpider.allowed_domains == []


def test_offsite_middleware_accepts_sibling_subdomains(monkeypatch):
    """End-to-end through Scrapy's own offsite filter: the regex compiled at
    spider_opened must accept news.mit.edu for a www.mit.edu source and still
    reject unrelated institutions."""
    sources = [{'name': 'MIT', 'news_url': 'https://www.mit.edu/news'}]
    monkeypatch.setattr(type(settings), 'get_university_sources', lambda self: sources)
    monkeypatch.setattr(SourceHealthTracker, 'should_skip', lambda self, hostname: False)
    crawler = get_crawler(UniversityNewsSpider)
    spider = UniversityNewsSpider.from_crawler(crawler)
    middleware = OffsiteMiddleware.from_crawler(crawler)
    middleware.spider_opened(spider)

    assert middleware.should_follow(Request('https://news.mit.edu/x'), spider)
    assert middleware.should_follow(Request('https://www.mit.edu/news/y'), spider)
    assert middleware.should_follow(Request('https://mit.edu/'), spider)
    assert not middleware.should_follow(Request('https://www.ox.ac.uk/'), spider)
    assert not middleware.should_follow(Request('https://notmit.edu/'), spider)


def test_shared_agency_domains_keep_exact_host_allowlist(monkeypatch):
    """nasa.gov hosts several facilities; widening it would admit agency-wide
    hosts (science.nasa.gov) the name mapper leaves unmapped."""
    sources = [
        {'name': 'NASA Goddard', 'news_url': 'https://www.nasa.gov/goddard/news'},
        {'name': 'NASA Glenn', 'news_url': 'https://www.nasa.gov/glenn/news'},
        {'name': 'NASA JPL', 'news_url': 'https://www.jpl.nasa.gov/news'},
        {'name': 'Oak Ridge National Laboratory', 'news_url': 'https://www.ornl.gov/news'},
    ]
    monkeypatch.setattr(type(settings), 'get_university_sources', lambda self: sources)
    monkeypatch.setattr(SourceHealthTracker, 'should_skip', lambda self, hostname: False)
    crawler = get_crawler(UniversityNewsSpider)
    spider = UniversityNewsSpider.from_crawler(crawler)
    middleware = OffsiteMiddleware.from_crawler(crawler)
    middleware.spider_opened(spider)

    assert middleware.should_follow(Request('https://www.nasa.gov/glenn/x'), spider)
    assert middleware.should_follow(Request('https://www.jpl.nasa.gov/news/y'), spider)
    assert not middleware.should_follow(Request('https://science.nasa.gov/blogs/z'), spider)
    # A single-institution lab domain is still widened.
    assert middleware.should_follow(Request('https://news.ornl.gov/a'), spider)


# ─────────────────────────── sitemap locs ───────────────────────────

def _sitemap_response(url: str, body: str) -> XmlResponse:
    request = Request(url, meta={'sitemap_depth': 0})
    return XmlResponse(url=url, body=body.encode(), encoding='utf-8', request=request)


def test_sitemap_index_relative_locs_are_joined():
    spider = UniversityNewsSpider()
    response = _sitemap_response(
        'https://www.uio.no/sitemap.xml',
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<sitemap><loc>/sitemap-www.uio.no-2.xml</loc></sitemap>'
        '<sitemap><loc>https://www.uio.no/sitemap-abs.xml</loc></sitemap>'
        '</sitemapindex>',
    )
    urls = sorted(r.url for r in spider.parse_sitemap(response))
    assert urls == [
        'https://www.uio.no/sitemap-abs.xml',
        'https://www.uio.no/sitemap-www.uio.no-2.xml',
    ]


def test_sitemap_urlset_relative_locs_are_joined(monkeypatch):
    monkeypatch.setattr(
        'crawler.spiders.university_spider.check_url_seen', lambda db, url_hash: False
    )
    spider = UniversityNewsSpider()
    spider._db = object()  # never touched: check_url_seen is stubbed
    response = _sitemap_response(
        'https://www.example.edu/sitemap.xml',
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>/news/ai-breakthrough</loc></url>'
        '<url><loc>/events/2099/01/seminar</loc></url>'
        '</urlset>',
    )
    urls = [r.url for r in spider.parse_sitemap(response)]
    assert urls == ['https://www.example.edu/news/ai-breakthrough']


# ─────────────────────────── comment feeds ───────────────────────────

def test_comment_feed_filter():
    is_comment = UniversityNewsSpider._is_comment_feed
    assert is_comment('https://news.example.edu/comments/feed/')
    assert is_comment('https://news.example.edu/comments/feed')
    assert is_comment('https://news.example.edu/?feed=comments-rss2')
    assert is_comment('https://news.example.edu/index.php?p=1&feed=comments-atom')
    assert not is_comment('https://news.example.edu/feed/')
    assert not is_comment('https://news.example.edu/?feed=rss2')
    assert not is_comment('https://news.example.edu/news/rss')
    assert not is_comment('https://news.example.edu/comments-on-ai-policy/feed/')


def test_autodiscovery_skips_comment_feeds(monkeypatch):
    monkeypatch.setattr(type(settings), 'get_university_sources', lambda self: [])
    spider = UniversityNewsSpider()
    monkeypatch.setattr(spider.link_extractor, 'extract_links', lambda response: [])
    from scrapy.http import HtmlResponse
    response = HtmlResponse(
        url='https://news.example.edu/',
        body=(
            b'<html><head>'
            b'<link rel="alternate" type="application/rss+xml" href="/feed/">'
            b'<link rel="alternate" type="application/rss+xml" href="/comments/feed/">'
            b'</head><body></body></html>'
        ),
        encoding='utf-8',
    )
    requested = [r.url for r in spider.parse(response)]
    assert requested == ['https://news.example.edu/feed/']
    assert list(spider.discovered_feeds) == ['https://news.example.edu/feed/']


# ─────────────────────── event/calendar exclusion ───────────────────────

def test_non_article_url_blocks_events_and_calendars():
    is_non_article = UniversityNewsSpider._is_non_article_url
    assert is_non_article('https://www.osaka-u.ac.jp/en/event/2026/11/11607')
    assert is_non_article('https://udayton.edu/calendar/2027/01/some-day.php')
    assert is_non_article('https://www.example.edu/events/ai-symposium')
    assert is_non_article(
        'https://nebraska.edu/board/events/2026/12/board-of-regents-meeting'
    )


def test_non_article_url_keeps_news_mentioning_events():
    is_non_article = UniversityNewsSpider._is_non_article_url
    assert not is_non_article('https://www.example.edu/news/events-recap-2026')
    assert not is_non_article('https://www.example.edu/news/2026/11/campus-events-ai')
    assert not is_non_article('https://www.eecs.mit.edu/news-events/new-ai-lab/')
    assert not is_non_article('https://www.nist.gov/news-events/news/2026/11/ai-standard')
    assert not is_non_article(
        'https://www.uio.no/english/about/news-and-events/news/2026/ai-model.html'
    )


def test_events_exclusion_exempts_hosts_filing_news_under_events():
    # attheu.utah.edu files post-event news write-ups under /events/
    is_non_article = UniversityNewsSpider._is_non_article_url
    assert not is_non_article(
        'https://attheu.utah.edu/events/university-of-utah-hosts-second-annual-startup-launchpad/'
    )
    # Exemption is host-exact and only lifts the event rule
    assert is_non_article('https://www.utah.edu/events/ai-symposium')
    assert is_non_article('https://attheu.utah.edu/people/jane-doe')
