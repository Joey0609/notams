"""SeaLagom 公开 JSON Feed 客户端（自动发现航区与沿海频道，免登录免 Token）。"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_BASE_URL = 'https://www.sealagom.com'
DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

# 与官方直连 USCG GeoJSON 源重复的频道自动跳过，其余全球大航区与沿海（含中国沿海）全部自动发现。
_EXCLUDED_COASTAL_PATTERNS = (
    re.compile(r'US\s+COAST\s+GUARD', re.IGNORECASE),
    re.compile(r'\bLNM\b', re.IGNORECASE),
)

_NAVAREA_CARD_RE = re.compile(
    r'href=["\'](/navarea/(\d+)/[^"\']*)["\'][^>]*>(.*?)</a>'
    r'.{0,600}?tabular-nums[^>]*>(\d+)</p>',
    re.IGNORECASE | re.DOTALL,
)
_COASTAL_CARD_RE = re.compile(
    r'href=["\'](/coastal/(\d+)/[^"\']*)["\'][^>]*>(.*?)</a>'
    r'.{0,600}?tabular-nums[^>]*>(\d+)</p>',
    re.IGNORECASE | re.DOTALL,
)
_NAVAREA_LINK_RE = re.compile(r'href=["\']/navarea/(\d+)/[^"\']*["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_COASTAL_LINK_RE = re.compile(r'href=["\']/coastal/(\d+)/[^"\']*["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)


def _strip_tags(text):
    cleaned = re.sub(r'<[^>]+>', ' ', str(text or ''))
    return re.sub(r'\s+', ' ', cleaned).strip()


def _is_excluded_coastal(label):
    text = str(label or '')
    return any(pattern.search(text) for pattern in _EXCLUDED_COASTAL_PATTERNS)


def discover_navarea_feeds(html, base_url=DEFAULT_BASE_URL):
    """从 /navarea/ 目录页自动发现全部活跃 NAVAREA JSON Feed URL。"""
    feeds = {}
    for _href, nav_id, raw_label, count_text in _NAVAREA_CARD_RE.findall(str(html or '')):
        count = int(count_text)
        if count <= 0:
            continue
        label = _strip_tags(raw_label) or f'NAVAREA {nav_id}'
        feeds[int(nav_id)] = {
            'kind': 'navarea',
            'id': int(nav_id),
            'label': label,
            'count': count,
            'url': urljoin(base_url.rstrip('/') + '/', f'feeds/navarea/{int(nav_id)}.json'),
        }
    if not feeds:
        for nav_id, raw_label in _NAVAREA_LINK_RE.findall(str(html or '')):
            label = _strip_tags(raw_label) or f'NAVAREA {nav_id}'
            feeds.setdefault(int(nav_id), {
                'kind': 'navarea',
                'id': int(nav_id),
                'label': label,
                'count': None,
                'url': urljoin(base_url.rstrip('/') + '/', f'feeds/navarea/{int(nav_id)}.json'),
            })
    return [feeds[key] for key in sorted(feeds)]


def discover_coastal_feeds(html, base_url=DEFAULT_BASE_URL):
    """从 /coastal/ 目录页自动发现非 USCG 的活跃沿海 JSON Feed URL。"""
    feeds = {}
    for _href, coastal_id, raw_label, count_text in _COASTAL_CARD_RE.findall(str(html or '')):
        count = int(count_text)
        label = _strip_tags(raw_label)
        if count <= 0 or not label or _is_excluded_coastal(label):
            continue
        feeds[int(coastal_id)] = {
            'kind': 'coastal',
            'id': int(coastal_id),
            'label': label,
            'count': count,
            'url': urljoin(base_url.rstrip('/') + '/', f'feeds/coastal/{int(coastal_id)}.json'),
        }
    if not feeds:
        for coastal_id, raw_label in _COASTAL_LINK_RE.findall(str(html or '')):
            label = _strip_tags(raw_label)
            if not label or _is_excluded_coastal(label):
                continue
            feeds.setdefault(int(coastal_id), {
                'kind': 'coastal',
                'id': int(coastal_id),
                'label': label,
                'count': None,
                'url': urljoin(base_url.rstrip('/') + '/', f'feeds/coastal/{int(coastal_id)}.json'),
            })
    return [feeds[key] for key in sorted(feeds)]


def is_excluded_item(item):
    """在全局总流中也跳过 USCG LNM（由官方 uscg GeoJSON 源负责，避免重复）。"""
    tags = item.get('tags') or []
    title = str(item.get('title') or '')
    haystack = ' '.join([title] + [str(tag) for tag in tags])
    return _is_excluded_coastal(haystack)


class SeaLagomClient:
    """抓取 SeaLagom 公开 JSON Feed：日常 1 次全局增量，低频自动发现全量校对。"""

    def __init__(self, base_url=DEFAULT_BASE_URL, timeout=15.0, retries=2, max_workers=6, delay=0.1, session=None):
        self.base_url = str(base_url or DEFAULT_BASE_URL).rstrip('/')
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.max_workers = max(1, int(max_workers))
        self.delay = max(0.0, float(delay))
        self._session = session

    def _headers(self):
        return {
            'Accept': 'application/feed+json, application/json, text/html, */*',
            'User-Agent': DEFAULT_USER_AGENT,
        }

    def _get(self, url):
        last_error = None
        requester = self._session or requests
        for attempt in range(self.retries + 1):
            try:
                response = requester.get(url, headers=self._headers(), timeout=self.timeout, verify=False)
                if response.status_code == 200:
                    return response
                last_error = RuntimeError(f'HTTP {response.status_code}: {url}')
                if response.status_code == 404:
                    break
            except Exception as exc:
                last_error = exc
            if attempt < self.retries:
                time.sleep(min(2.0, 0.4 * (attempt + 1)))
        raise last_error or RuntimeError(f'请求失败: {url}')

    def fetch_json_feed(self, url):
        response = self._get(url)
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get('items'), list):
            raise ValueError(f'JSON Feed 结构无效: {url}')
        return payload

    def fetch_global_warnings(self):
        url = f'{self.base_url}/feeds/warnings.json'
        payload = self.fetch_json_feed(url)
        items = [self._normalize_item(item, feed_title=payload.get('title', ''), feed_kind='global')
                 for item in payload.get('items', []) if isinstance(item, dict) and not is_excluded_item(item)]
        return items

    def discover_all_feeds(self):
        nav_html = self._get(f'{self.base_url}/navarea/').text
        coastal_html = self._get(f'{self.base_url}/coastal/').text
        navareas = discover_navarea_feeds(nav_html, self.base_url)
        coastals = discover_coastal_feeds(coastal_html, self.base_url)
        if not navareas:
            raise ValueError('未能从 SeaLagom /navarea/ 自动发现任何航区频道')
        return navareas + coastals

    def fetch_full_sync(self):
        feeds = self.discover_all_feeds()
        items_by_id = {}
        failed_feeds = []

        def _worker(feed):
            if self.delay > 0:
                time.sleep(self.delay)
            payload = self.fetch_json_feed(feed['url'])
            normalized = [
                self._normalize_item(item, feed_title=payload.get('title', feed['label']), feed_kind=feed['kind'])
                for item in payload.get('items', [])
                if isinstance(item, dict) and not is_excluded_item(item)
            ]
            return feed, normalized

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {executor.submit(_worker, feed): feed for feed in feeds}
            for future in as_completed(futures):
                feed = futures[future]
                try:
                    _feed, normalized = future.result()
                    for entry in normalized:
                        items_by_id[entry['id']] = entry
                except Exception as exc:
                    failed_feeds.append(f"{feed['kind']}/{feed['id']}({feed['label']}): {exc}")

        return list(items_by_id.values()), {
            'discovered_feeds': len(feeds),
            'failed_feeds': failed_feeds,
            'queries_failed': len(failed_feeds),
        }

    @staticmethod
    def _normalize_item(item, feed_title='', feed_kind=''):
        _ = (feed_title, feed_kind)
        item_id = str(item.get('id') or item.get('url') or '').strip()
        tags = sorted({str(tag).strip() for tag in (item.get('tags') or []) if str(tag).strip()})
        return {
            'id': item_id,
            'url': str(item.get('url') or item_id).strip(),
            'title': str(item.get('title') or '').strip(),
            'content_text': str(item.get('content_text') or '').strip(),
            'date_published': str(item.get('date_published') or '').strip(),
            'tags': tags,
        }
