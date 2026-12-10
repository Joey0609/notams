"""MSI 数据源适配器：默认使用 SeaLagom 公开 JSON Feed（日常 1 请求增量 + 低频自动发现全量），保留旧 NGA 适配器。"""

from datetime import datetime, timedelta, timezone

from fetch.MSI_FETCH import MSI_FETCH

from ..base import DataSource, SourceResult, empty_data, normalized_data
from .cache import load_cache, needs_full_sync, reset_pending, stage_cache
from .client import DEFAULT_BASE_URL, SeaLagomClient
from .parser import (
    extract_cancelled_codes,
    is_cancellation_only,
    is_rocket_msi_text,
    parse_sealagom_items,
)


def _prune_stale_items(items_map, now_utc, max_age_days=60):
    """清理过久未更新的缓存原始条目，避免缓存文件长期膨胀。"""
    cutoff = now_utc - timedelta(days=max_age_days)
    kept = {}
    for item_id, item in (items_map or {}).items():
        raw = str(item.get('content_text') or '')
        title = str(item.get('title') or '')
        if not is_rocket_msi_text(f'{title}\n{raw}'):
            continue
        published = str(item.get('date_published') or '').strip()
        if published:
            try:
                dt = datetime.fromisoformat(published.replace('Z', '+00:00'))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                if dt < cutoff:
                    continue
            except ValueError:
                pass
        kept[item_id] = item
    return kept


class NGAMSIDataSource(DataSource):
    """保留旧版美国 NGA MSI 抓取适配器（可通过 DATA_SOURCES.enabled = msi_nga 启用）。"""

    name = 'msi_nga'

    def fetch(self):
        try:
            return SourceResult(
                provider=self.name,
                data=normalized_data(MSI_FETCH(strict=True)),
                success=True,
            )
        except Exception as exc:
            return SourceResult(provider=self.name, success=False, error=str(exc))


class MSIDataSource(DataSource):
    """全球 MSI 统一数据源（SeaLagom 公开 JSON Feed：1 URL 日常增量 + 24h 自动发现全量校对）。"""

    name = 'msi'

    def fetch(self):
        reset_pending()
        try:
            get = lambda key, fallback: self.config.get('MSI', key, fallback=str(fallback))
            base_url = get('base_url', DEFAULT_BASE_URL)
            cache_path = get('cache_path', 'data/msi_cache.json')
            timeout = float(get('timeout', 15))
            retries = int(get('retries', 2))
            max_workers = int(get('max_workers', 6))
            delay = float(get('request_delay', 0.1))
            full_sync_hours = float(get('full_sync_interval_hours', 24))

            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            cache = load_cache(cache_path)
            client = SeaLagomClient(
                base_url=base_url,
                timeout=timeout,
                retries=retries,
                max_workers=max_workers,
                delay=delay,
            )

            stats = {}
            if needs_full_sync(cache, now=now_utc, interval_hours=full_sync_hours):
                print('[MSI] 触发自动发现全量校对（首次建库或满 24h）')
                fetched_items, sync_stats = client.fetch_full_sync()
                stats.update(sync_stats)
                if sync_stats.get('failed_feeds'):
                    print(f"[MSI] 全量校对存在 {len(sync_stats['failed_feeds'])} 个频道失败，本轮冻结旧快照")
                    return SourceResult(
                        provider=self.name,
                        data=empty_data(),
                        success=False,
                        error='; '.join(sync_stats['failed_feeds'][:5]),
                        stats=stats,
                    )
                # 全量校对只保留当前真实在效的火箭/航天条目，顺便清除已撤销旧条目
                relevant_items = {
                    item['id']: item
                    for item in fetched_items
                    if item.get('id') and is_rocket_msi_text(f"{item.get('title', '')}\n{item.get('content_text', '')}")
                }
                next_cache = {
                    'last_full_sync': now_utc.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'items': _prune_stale_items(relevant_items, now_utc),
                }
                stats['mode'] = 'full_sync'
                stats['fetched_raw'] = len(fetched_items)
            else:
                # 日常每 15 分钟仅请求 1 个全局总流 URL
                global_items = client.fetch_global_warnings()
                merged_items = _prune_stale_items(cache.get('items', {}), now_utc)
                cancelled = set()
                for item in global_items:
                    title = item.get('title', '')
                    raw = item.get('content_text', '')
                    cancelled.update(extract_cancelled_codes(title))
                    cancelled.update(extract_cancelled_codes(raw))
                    if item.get('id') and is_rocket_msi_text(f'{title}\n{raw}'):
                        merged_items[item['id']] = item
                if cancelled:
                    cancelled_upper = {c.upper() for c in cancelled}
                    merged_items = {
                        item_id: item
                        for item_id, item in merged_items.items()
                        if not any(code in str(item.get('title', '') + ' ' + item.get('content_text', '')).upper()
                                   for code in cancelled_upper if not is_cancellation_only(item.get('content_text', '')))
                    }
                next_cache = {
                    'last_full_sync': cache.get('last_full_sync', ''),
                    'items': merged_items,
                }
                stats['mode'] = 'incremental'
                stats['fetched_raw'] = len(global_items)

            data = parse_sealagom_items(list(next_cache['items'].values()), now=now_utc)
            stage_cache(cache_path, next_cache)
            print(
                f"[MSI] 模式={stats['mode']}，拉取原始 {stats.get('fetched_raw', 0)} 条，"
                f"缓存火箭条目 {len(next_cache['items'])} 条，解析出有效区域 {len(data['CODE'])} 条"
            )
            return SourceResult(
                provider=self.name,
                data=normalized_data(data),
                success=True,
                stats=stats,
            )
        except Exception as exc:
            print(f'[MSI] 获取失败: {exc}')
            return SourceResult(provider=self.name, data=empty_data(), success=False, error=str(exc))
