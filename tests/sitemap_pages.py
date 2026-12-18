"""Page builders for tests that drive the sitemap adapter through the fake site.

Domain-specific on purpose, and so kept out of `tests/fakesite.py`, which is generic
infrastructure: sitemaps, sitemap indexes and `JobPosting` job pages are what a
careers site serves, not what the harness is. Used by `tests/test_sitemap_fetch.py`,
and meant for any later module that drives the sitemap adapter the same way.

Static page shapes live as files in `tests/fixtures/sitemap/` and are read with
`fixture()`; sitemaps and job pages that vary per test are built here.
"""
from __future__ import annotations

import os

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "sitemap")


def fixture(name: str) -> str:
    """The text of one static page from `tests/fixtures/sitemap/`."""
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


def urlset(*urls: str) -> str:
    entries = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>')


def sitemapindex(*urls: str) -> str:
    entries = "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f'{entries}</sitemapindex>')


def job_page(title: str, locality: str = "Dublin", country: str = "Ireland",
             posted: str = "2026-11-01") -> str:
    """A job page with one JobPosting. Poll-level tests give each URL its own title:
    reconcile merges postings of one employer with the same title and location
    (`run.reconcile`, its second rule), so one body on several URLs would be one
    posting."""
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<script type="application/ld+json">'
        '{"@context": "https://schema.org", "@type": "JobPosting", '
        f'"title": "{title}", "datePosted": "{posted}", '
        f'"description": "<p>{title} at Example.</p>", '
        '"jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", '
        f'"addressLocality": "{locality}", "addressCountry": "{country}"}}}}}}'
        f'</script></head><body><h1>{title}</h1></body></html>')
