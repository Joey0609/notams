"""全球 MSI 海事通告解析器：严格过滤导弹/军演，支持中英俄多格式坐标、圆形与时间窗口。"""

import hashlib
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from ..base import append_record, empty_data
from ..geometry import path_geometry
from ...MSI_FETCH import BLACKLIST_AREAS, MONTHS, format_window, parse_time_segment

# 俄语月份缩写映射
_RU_MONTHS = {
    'ЯНВ': 1, 'ЯНВАР': 1,
    'ФЕВ': 2, 'ФЕВР': 2,
    'МАР': 3, 'МАРТ': 3,
    'АПР': 4,
    'МАЙ': 5, 'МАЯ': 5,
    'ИЮН': 6,
    'ИЮЛ': 7,
    'АВГ': 8,
    'СЕН': 9, 'СЕНТ': 9,
    'ОКТ': 10,
    'НОЯ': 11, 'НОЯБ': 11,
    'ДЕК': 12,
}

_CYRILLIC_HEMI = {'С': 'N', 'Ю': 'S', 'В': 'E', 'З': 'W'}

# 严格排除：导弹、实弹射击、火炮、鱼雷、军事演习、靶场等非航天活动
_EXCLUDE_PATTERNS = (
    # 英文
    re.compile(
        r'\b(?:MISSILE|MISSILES|BALLISTIC|GUNNERY|GUNEX|TORPEX|TRACEX|LASEX|'
        r'ARTILLERY|BOMBING|TORPEDO|TORPEDOES|DEPTH\s+CHARGE|ANTI[\s-]?AIRCRAFT|'
        r'SURFACE[\s-]+TO[\s-]+AIR|SAM\s+FIRING|LIVE\s+FIRING|WEAPONS?\s+FIRING|'
        r'NAVAL\s+EXERCISE|MILITARY\s+(?:EXERCISE|DRILL|OPERATION|TRAINING)|'
        r'FIRING\s+(?:PRACTICE|EXERCISE)|AIR[\s-]?DEFENSE|MINE\s*LAYING|'
        r'MINESWEEPING|ROCKET\s+ARTILLERY|UNMANNED\s+AERIAL|DRONE)\b',
        re.IGNORECASE,
    ),
    # 俄文：СТРЕЛЬБ*（含 СТРЕЛЬБЫ РАКЕТНЫЕ / АРТИЛЛЕРИЙСКИЕ СТРЕЛЬБЫ = 导弹/炮击实弹射击）
    re.compile(
        r'(?:СТРЕЛЬБ|АРТИЛЛЕР|ТОРПЕД|БОМБОМЕТ|МИНОМЕТ|МИНН[ОЫА]|'
        r'УЧЕНИ[ЯЕЙ]|БОЕВЫ[ЕХ]|ПРОТИВОКОРАБЕЛЬН|КРЫЛАТ[АЫОУ]|'
        r'БАЛЛИСТИЧЕСК|ПОЛИГОН|\bПВО\b|\bЗРК\b)',
        re.IGNORECASE,
    ),
    # 中文
    re.compile(
        r'(?:导弹|实弹|射击|炮击|鱼雷|军事演习|军事训练|军事任务|演习|靶场|防空|反舰|爆破|扫雷)'
    ),
)

# 正向命中：明确的火箭发射 / 航天发射 / 太空残骸 / 航天器返回回收
_INCLUDE_PATTERNS = (
    # 英文
    re.compile(r'\bROCKET\s+(?:LAUNCH(?:ING|ES)?|FIRING)\b', re.IGNORECASE),
    re.compile(
        r'\bROCKET\b.{0,40}\b(?:RE-?ENTRY|RETURN|SPLASHDOWN|DEBRIS|BOOSTER|FAIRING|STAGE)\b',
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r'\b(?:SPACE\s+DEBRIS|SPACE\s+LAUNCH(?:ING)?|SPACE\s+VEHICLE|SPACECRAFT|'
        r'AEROSPACE|AER0SPACE|SPACEX|STARSHIP|ROCKET\s+LAB|LAUNCH\s+HAZARD\s+AREA|'
        r'BOOSTER\s+RECOVERY)\b',
        re.IGNORECASE,
    ),
    re.compile(
        r'\bSPLASHDOWN\b.{0,40}\b(?:SPACE|CAPSULE|DRAGON|CREW|VEHICLE)\b|'
        r'\b(?:SPACE|CAPSULE|DRAGON|CREW)\b.{0,40}\bSPLASHDOWN\b',
        re.IGNORECASE | re.DOTALL,
    ),
    # 俄文：ПУСКИ РАКЕТНЫЕ / ЗАПУСК РАКЕТ / ПАДЕНИЕ ОТДЕЛЯЮЩИХСЯ ЧАСТЕЙ / КОСМИЧЕСК*
    re.compile(
        r'(?:ПУСК[И]?\s+РАКЕТН|РАКЕТН[ЫХЕ]{1,2}\s+ПУСК|ЗАПУСК\s+(?:РАКЕТ|КОСМИЧ)|'
        r'ПАДЕНИ[ЕЯ]\s+ОТДЕЛЯЮЩИХСЯ\s+ЧАСТЕЙ|ОТДЕЛЯЮЩИХСЯ\s+ЧАСТЕЙ\s+РАКЕТ|'
        r'КОСМИЧЕСК[А-Я]{1,4}\s+(?:ЗАПУСК|АППАРАТ|РАКЕТ|ОБЛОМК))',
        re.IGNORECASE,
    ),
    # 中文
    re.compile(
        r'(?:火箭.{0,12}(?:发射|残骸|返回|回收|掉落|坠落|落区)|'
        r'(?:发射|残骸|返回|回收|掉落|坠落|落区).{0,12}火箭|'
        r'(?:航天器|飞船|空间飞行器|航天).{0,16}(?:发射|再入|返回|回收|残骸|落区)|'
        r'(?:卫星).{0,10}(?:发射|残骸|落区))'
    ),
)

_CHINA_CODE_RE = re.compile(
    r'([京冀晋蒙辽吉黑沪苏浙皖闽赣鲁豫鄂湘粤桂琼川贵云藏陕甘青宁新港澳台深连舟甬温]{1,3}航警)\s*(\d{1,5})\s*/\s*(\d{2,4})'
)

# 经纬度分量：支持 DD-MM-SS(.s)?H、DD-MM(.m+)?H、DD°MM'SS"H 以及俄文方位 С/Ю/В/З
# 禁止跨行匹配纯数字（防止行尾时刻如 1400\n74-14.06С 吞掉下一行纬度）
_LAT_COMP = r'(\d{1,2})[-°][ \t]*(\d{2})(?:\.(\d+)|[-′\'][ \t]*(\d{2}(?:\.\d+)?))?[′\'″\"]?[ \t]*([NSСЮ])'
_LON_COMP = r'(\d{2,3})[-°][ \t]*(\d{2})(?:\.(\d+)|[-′\'][ \t]*(\d{2}(?:\.\d+)?))?[′\'″\"]?[ \t]*([EWВЗ])'
_COORD_PAIR_RE = re.compile(_LAT_COMP + r'[\s,，;/]+' + _LON_COMP, re.IGNORECASE)
_LAT_ONLY_RE = re.compile(_LAT_COMP, re.IGNORECASE)
_LON_ONLY_RE = re.compile(_LON_COMP, re.IGNORECASE)


def normalize_text(text):
    return unicodedata.normalize('NFKC', str(text or '')).replace('\xa0', ' ')


def is_cancellation_only(text):
    """识别纯撤销类通告（不含实际活动区域的撤销通知）。"""
    clean = normalize_text(text).strip()
    upper = clean.upper()
    if not upper:
        return True
    if _COORD_PAIR_RE.search(upper):
        return False
    if re.search(r'^\s*(?:CANCEL|CANX)\b', upper):
        return True
    if re.search(r'^\s*(?:撤销|取消|解除)', clean) or re.search(r'，\s*(?:撤销|取消|解除)', clean):
        return True
    if re.search(r'\bCANCEL\s+\d+/\d+\b.*\bAND\s+THIS\s+MSG\b', upper, re.DOTALL):
        return True
    if re.search(r'\bОТМ\b', upper) and not re.search(r'РАЙОН|BOUND|AREA', upper):
        return True
    return False


def is_rocket_msi_text(text):
    """严格判定是否为火箭/航天海警；任何导弹、实弹、军演、火炮等一律过滤。"""
    clean = normalize_text(text)
    if not clean.strip() or is_cancellation_only(clean):
        return False
    for pattern in _EXCLUDE_PATTERNS:
        if pattern.search(clean):
            return False
    return any(pattern.search(clean) for pattern in _INCLUDE_PATTERNS)


def extract_cancelled_codes(text):
    """从纯撤销或替代通告中提取被明确撤销的编号集合。"""
    clean = normalize_text(text)
    cancelled = set()
    # 中文撤销（如：撤销鲁航警1071/26、取消琼航警263/26）
    for action in re.finditer(r'取消|撤销|解除', clean):
        before = clean[:action.start()]
        if re.search(r'(?:不|未|无需|不予|不得|尚未)\s*$', before):
            continue
        tail = re.sub(r'^(?:(?:原|此前|已发布的|航行警告|航警|编号为|编号|第|的|通知|通告)|[：:\s—-])+', '', clean[action.end():])
        while True:
            match = _CHINA_CODE_RE.match(tail)
            if not match:
                break
            cancelled.add(f'{match.group(1)}{int(match.group(2))}/{match.group(3)}')
            tail = re.sub(r'^[号\s,，、及和与/&]+', '', tail[match.end():])
    # 英文撤销（仅针对非 "CANCEL THIS MSG ..." 的明确撤销目标，如 CANCEL NAVAREA IV 1194/26）
    for match in re.finditer(
        r'\bCANCEL\s+((?:NAVAREA\s+[IVX]+|HYDRO(?:LANT|PAC|ARC)|COASTAL\s+WARNING\s+[A-Z]+)\s+\d+/\d+)\b',
        clean,
        re.IGNORECASE,
    ):
        cancelled.add(re.sub(r'\s+', ' ', match.group(1).upper()).strip())
    return cancelled


def _format_dms(deg_s, min_s, dec_min_s, sec_s, hemi, is_lat):
    hemi_norm = _CYRILLIC_HEMI.get(hemi.upper(), hemi.upper())
    deg = int(deg_s)
    minutes = int(min_s)
    if dec_min_s is not None:
        seconds = float(f'0.{dec_min_s}') * 60.0
    elif sec_s is not None:
        seconds = float(sec_s)
    else:
        seconds = 0.0
    limit = 90 if is_lat else 180
    if hemi_norm not in ('NS' if is_lat else 'EW') or minutes >= 60 or seconds >= 60.0:
        return None
    if deg > limit or (deg == limit and (minutes > 0 or seconds > 0)):
        return None
    total_seconds = round(deg * 3600 + minutes * 60 + seconds)
    d_val, rem = divmod(total_seconds, 3600)
    m_val, s_val = divmod(rem, 60)
    if d_val > limit:
        return None
    width = 2 if is_lat else 3
    return f'{hemi_norm}{d_val:0{width}d}{m_val:02d}{s_val:02d}'


def _match_to_compact_coord(match):
    lat = _format_dms(*match.groups()[:5], is_lat=True)
    lon = _format_dms(*match.groups()[5:], is_lat=False)
    if not lat or not lon:
        return None
    return lat + lon


def extract_coords(text):
    coords = []
    for match in _COORD_PAIR_RE.finditer(normalize_text(text)):
        compact = _match_to_compact_coord(match)
        if compact:
            coords.append(compact)
    return coords


def _is_blacklisted(coords):
    if not coords or len(coords) < 3:
        return False
    for blocked in BLACKLIST_AREAS:
        if len(blocked) < 3:
            continue
        overlap = sum(1 for coord in coords if coord in blocked) / len(coords)
        if overlap > 0.5:
            return True
    return False


def _extract_circles_from_block(block):
    """提取块中所有圆形区域（支持单圆与多圆，返回 [(geometry, span_start, span_end)]）。"""
    circles = []
    consumed_coord_spans = []
    coord_matches = list(_COORD_PAIR_RE.finditer(block))
    if not coord_matches:
        return circles, consumed_coord_spans

    # 1. 英文: "11 MILES OF <coord>", "WITHIN 25 NM OF <coord>", "5.4 SEA MILES RADIUS OF <coord>"
    en_before = re.compile(
        r'(\d+(?:\.\d+)?)\s*(NAUTICAL\s+MILES?|SEA\s+MILES?|MILES?|NM|KM)\s*'
        r'(?:RADIUS\s+)?(?:OF|AROUND|FROM)\s*$',
        re.IGNORECASE,
    )
    # 2. 俄文: "РАДИУСОМ 25 МИЛЬ ОТ <coord>"
    ru_before = re.compile(
        r'РАДИУС(?:ОМ)?\s+(\d+(?:\.\d+)?)\s*(МИЛ[ЬИЯЕ]?|КМ|NM|KM)\s+(?:ОТ|С\s+ЦЕНТРОМ\s+В)?\s*$',
        re.IGNORECASE,
    )
    # 3. 中文: "以<coord>为中心，5.4海里为半径的圆形区域"
    zh_after = re.compile(
        r'^[，,\s]*为中心[，,\s]*(\d+(?:\.\d+)?)\s*(海里|千米|公里|米|NM|KM)\s*为半径',
        re.IGNORECASE,
    )

    for idx, cm in enumerate(coord_matches):
        center = _match_to_compact_coord(cm)
        if not center:
            continue
        prev_end = coord_matches[idx - 1].end() if idx > 0 else 0
        next_start = coord_matches[idx + 1].start() if idx + 1 < len(coord_matches) else len(block)
        prefix = block[max(prev_end, cm.start() - 60):cm.start()]
        suffix = block[cm.end():min(next_start, cm.end() + 60)]

        m = en_before.search(prefix)
        if m:
            val = float(m.group(1))
            unit_raw = m.group(2).upper()
            unit = 'KM' if unit_raw == 'KM' else 'NM'
            if val > 0:
                circles.append(f'CIRCLE|C={center}|R={val:g}{unit}')
                consumed_coord_spans.append((cm.start(), cm.end()))
                continue

        m = ru_before.search(prefix)
        if m:
            val = float(m.group(1))
            unit = 'KM' if m.group(2).upper() in ('КМ', 'KM') else 'NM'
            if val > 0:
                circles.append(f'CIRCLE|C={center}|R={val:g}{unit}')
                consumed_coord_spans.append((cm.start(), cm.end()))
                continue

        m = zh_after.search(suffix)
        if m and '圆' in block[cm.end():min(next_start, cm.end() + 80)]:
            val = float(m.group(1))
            unit_map = {'海里': 'NM', '千米': 'KM', '公里': 'KM', '米': 'M', 'NM': 'NM', 'KM': 'KM'}
            unit = unit_map.get(m.group(2).upper(), 'NM')
            if unit == 'M':
                val, unit = val / 1000.0, 'KM'
            if val > 0:
                circles.append(f'CIRCLE|C={center}|R={val:g}{unit}')
                consumed_coord_spans.append((cm.start(), cm.end()))
                continue

    return circles, consumed_coord_spans


def _extract_bbox_polygons(block):
    """支持 'AREA BETWEEN <lat1> <lat2> AND <lon1> <lon2>' 矩形区域。"""
    geoms = []
    pattern = re.compile(
        r'BETWEEN\s+' + _LAT_COMP + r'\s+(?:AND\s+)?' + _LAT_COMP
        + r'\s+AND\s+' + _LON_COMP + r'\s+(?:AND\s+)?' + _LON_COMP,
        re.IGNORECASE,
    )
    for match in pattern.finditer(block):
        g = match.groups()
        lat1 = _format_dms(*g[0:5], is_lat=True)
        lat2 = _format_dms(*g[5:10], is_lat=True)
        lon1 = _format_dms(*g[10:15], is_lat=False)
        lon2 = _format_dms(*g[15:20], is_lat=False)
        if lat1 and lat2 and lon1 and lon2:
            coords = [lat1 + lon1, lat1 + lon2, lat2 + lon2, lat2 + lon1]
            if not _is_blacklisted(coords):
                geom = path_geometry(coords)
                if geom:
                    geoms.append(geom)
    return geoms


def _split_sub_areas(text):
    """拆分同一通告中的多个独立落区，同时避免把 A/B/C/D 顶点标签误拆为多个单点。"""
    # 1. 先按显式多落区标题拆（如 SPACE DEBRIS HAZARD AREA 1 / LAUNCH HAZARD AREA / 区域一 / 落区1）
    named_splits = re.split(
        r'(?=(?:(?:LAUNCH|SPACE\s+DEBRIS|DEBRIS)?\s*HAZARD\s+AREA(?:\s+\d+)?|'
        r'(?:区域|落区)\s*[一二三四五六七八九十\d]+\s*[:：、.]))',
        text,
        flags=re.IGNORECASE,
    )
    named_blocks = [b.strip() for b in named_splits if b and _COORD_PAIR_RE.search(b)]
    if len(named_blocks) >= 2:
        return named_blocks

    # 2. 按字母分段（A. ... B. ... 或 俄文 А. ... Б. ...）检查是否为多区域
    letter_splits = re.split(r'(?=(?:^|\n)\s*[A-ZА-Я]\.\s+)', text)
    letter_blocks = [b.strip() for b in letter_splits if b and re.match(r'^[A-ZА-Я]\.\s+', b.strip())]
    if len(letter_blocks) >= 2:
        # 只有当每段含 >=3 个坐标，或任意段含圆形半径描述时，才视为独立多区域；
        # 若每段仅 1 个坐标（如 A. 27-48S 136-13W / B. 27-19S ...），则它们是同一个多边形的顶点！
        multi_area = all(
            len(extract_coords(b)) >= 3 or bool(_extract_circles_from_block(b)[0])
            for b in letter_blocks
        )
        if multi_area:
            return letter_blocks

    return [text]


def extract_areas_with_times(text, base_year):
    """提取通告中全部 (geometry, time_str) 列表。"""
    clean = normalize_text(text)
    overall_time = parse_msi_time_text(clean, base_year)
    blocks = _split_sub_areas(clean)
    results = []

    for block in blocks:
        block_time = parse_msi_time_text(block, base_year) or overall_time
        circles, consumed_spans = _extract_circles_from_block(block)
        for circle in circles:
            results.append((circle, block_time))

        bboxes = _extract_bbox_polygons(block)
        for bbox in bboxes:
            results.append((bbox, block_time))

        if bboxes:
            continue

        remaining_coords = []
        consumed_set = set(consumed_spans)
        for match in _COORD_PAIR_RE.finditer(block):
            if (match.start(), match.end()) in consumed_set:
                continue
            compact = _match_to_compact_coord(match)
            if compact:
                remaining_coords.append(compact)

        if len(remaining_coords) >= 3 and not _is_blacklisted(remaining_coords):
            geom = path_geometry(remaining_coords)
            if geom:
                results.append((geom, block_time))

    return results


def _clock_to_hm(token):
    token = str(token or '').replace(':', '').strip()
    if len(token) == 3:
        token = '0' + token
    hour, minute = int(token[:2]), int(token[2:4])
    if minute >= 60 or hour > 24 or (hour == 24 and minute > 0):
        raise ValueError('无效时刻')
    return timedelta(hours=hour, minutes=minute)


def _expand_daily(start_date, end_date, time_pairs, tz_offset_hours=0):
    windows = []
    if end_date < start_date or (end_date - start_date).days > 180:
        return windows
    day = start_date
    offset = timedelta(hours=tz_offset_hours)
    while day <= end_date:
        for start_td, end_td in time_pairs:
            begin = day + start_td
            finish = day + end_td
            if finish <= begin:
                finish += timedelta(days=1)
            windows.append(format_window(begin - offset, finish - offset))
        day += timedelta(days=1)
    return windows


def _parse_chinese_time(text, base_year):
    windows = []
    # 每日时段（北京时间转 UTC）
    daily = re.compile(
        r'(?:自|从)?(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(?:至|到|[-—~])\s*'
        r'(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日[，,\s]*(?:每日|每天)\s*'
        r'(\d{3,4}|\d{1,2}:\d{2})\s*时?\s*(?:至|到|[-—~])\s*(\d{3,4}|\d{1,2}:\d{2})\s*时'
    )
    for m in daily.finditer(text):
        sy, sm, sd, ey, em, ed, start_s, end_s = m.groups()
        sm, em = int(sm), int(em or sm)
        sy = int(sy or base_year)
        ey = int(ey or (sy + (1 if em < sm else 0)))
        try:
            windows.extend(_expand_daily(
                datetime(sy, sm, int(sd)),
                datetime(ey, em, int(ed)),
                [(_clock_to_hm(start_s), _clock_to_hm(end_s))],
                tz_offset_hours=8,
            ))
        except ValueError:
            pass
    if windows:
        return windows

    # 连续多日窗口
    continuous = re.compile(
        r'(?:自|从)?(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*'
        r'(\d{3,4}|\d{1,2}:\d{2})\s*时\s*(?:至|到|[-—~])\s*'
        r'(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日\s*(\d{3,4}|\d{1,2}:\d{2})\s*时'
    )
    for m in continuous.finditer(text):
        sy, sm, sd, start_s, ey, em, ed, end_s = m.groups()
        sm, em = int(sm), int(em or sm)
        sy = int(sy or base_year)
        ey = int(ey or (sy + (1 if em < sm else 0)))
        try:
            begin = datetime(sy, sm, int(sd)) + _clock_to_hm(start_s) - timedelta(hours=8)
            finish = datetime(ey, em, int(ed)) + _clock_to_hm(end_s) - timedelta(hours=8)
            if finish > begin:
                windows.append(format_window(begin, finish))
        except ValueError:
            pass
    if windows:
        return windows

    # 单日时段
    single = re.search(
        r'(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日[，,\s]*(\d{3,4}|\d{1,2}:\d{2})\s*时\s*(?:至|到|[-—~])\s*(\d{3,4}|\d{1,2}:\d{2})\s*时',
        text,
    )
    if single:
        y, m, d, start_s, end_s = single.groups()
        try:
            day = datetime(int(y or base_year), int(m), int(d))
            begin = day + _clock_to_hm(start_s)
            finish = day + _clock_to_hm(end_s)
            if finish <= begin:
                finish += timedelta(days=1)
            windows.append(format_window(begin - timedelta(hours=8), finish - timedelta(hours=8)))
        except ValueError:
            pass
    return windows


def _ru_month(token):
    token = str(token or '').upper()
    for key, value in _RU_MONTHS.items():
        if token.startswith(key):
            return value
    return None


def _parse_russian_time(text, base_year):
    """解析俄文 PRIP 时间窗（如 11 ПО 15 ДЕК 0600 ДО 2100、28 НОЯБ ПО 30 ДЕК 0930 ДО 1100 И 1230 ДО 1400）。"""
    windows = []
    compact = re.sub(r'\s+', ' ', text)
    # 情况 1: "28 НОЯБ ПО 30 ДЕК 0930 ДО 1100 [И 1230 ДО 1400]" 或 "11 ПО 15 ДЕК 0600 ДО 2100"
    pattern = re.compile(
        r'(\d{1,2})\s*(?:([А-Я]{3,6})\s+)?ПО\s+(\d{1,2})\s+([А-Я]{3,6})'
        r'\s+(\d{4})\s+ДО\s+(\d{4})(?:\s+И\s+(\d{4})\s+ДО\s+(\d{4}))?',
        re.IGNORECASE,
    )
    for m in pattern.finditer(compact):
        sd, sm_s, ed, em_s, t1s, t1e, t2s, t2e = m.groups()
        em = _ru_month(em_s)
        sm = _ru_month(sm_s) if sm_s else em
        if not sm or not em:
            continue
        sy = base_year
        ey = base_year + (1 if em < sm else 0)
        try:
            pairs = [(_clock_to_hm(t1s), _clock_to_hm(t1e))]
            if t2s and t2e:
                pairs.append((_clock_to_hm(t2s), _clock_to_hm(t2e)))
            windows.extend(_expand_daily(datetime(sy, sm, int(sd)), datetime(ey, em, int(ed)), pairs))
        except ValueError:
            pass
    return windows


def _parse_extended_english_time(text, base_year):
    """解析 NGA 以外常见国际 NAVAREA / NAVTEX 英文时间格式。"""
    windows = []
    compact = re.sub(r'\s+', ' ', text)

    # 1. NAVAREA XIV: "DAILY FROM 13 DEC 2026 TO 19 DEC 2026 BETWEEN 0111 UTC AND 0643 UTC"
    m = re.search(
        r'DAILY\s+FROM\s+(\d{1,2})\s+([A-Z]{3})(?:\s+(\d{4}))?\s+TO\s+(\d{1,2})\s+([A-Z]{3})(?:\s+(\d{4}))?'
        r'\s+BETWEEN\s+(\d{4})\s*(?:UTC|Z)\s+AND\s+(\d{4})\s*(?:UTC|Z)',
        compact,
        re.IGNORECASE,
    )
    if m:
        sd, sm_s, sy_s, ed, em_s, ey_s, t1, t2 = m.groups()
        sm, em = MONTHS.get(sm_s.upper()), MONTHS.get(em_s.upper())
        if sm and em:
            sy = int(sy_s) if sy_s else base_year
            ey = int(ey_s) if ey_s else (sy + (1 if em < sm else 0))
            try:
                windows.extend(_expand_daily(datetime(sy, sm, int(sd)), datetime(ey, em, int(ed)), [(_clock_to_hm(t1), _clock_to_hm(t2))]))
                if windows:
                    return windows
            except ValueError:
                pass

    # 2. NAVAREA XIV / NZ Coastal: "FROM 110600 UTC DEC 2026 UNTIL 241430 UTC DEC 2026"
    m = re.search(
        r'FROM\s+(\d{6})\s*(?:UTC|Z)\s+([A-Z]{3})(?:\s+(\d{2,4}))?\s+(?:UNTIL|TO)\s+'
        r'(\d{6})\s*(?:UTC|Z)\s+([A-Z]{3})(?:\s+(\d{2,4}))?',
        compact,
        re.IGNORECASE,
    )
    if m:
        s_code, sm_s, sy_s, e_code, em_s, ey_s = m.groups()
        sm, em = MONTHS.get(sm_s.upper()), MONTHS.get(em_s.upper())
        if sm and em:
            sy = int(sy_s) if (sy_s and len(sy_s) == 4) else (2000 + int(sy_s) if sy_s else base_year)
            ey = int(ey_s) if (ey_s and len(ey_s) == 4) else (2000 + int(ey_s) if ey_s else (sy + (1 if em < sm else 0)))
            try:
                start_dt = datetime(sy, sm, int(s_code[:2]), int(s_code[2:4]), int(s_code[4:6]))
                end_dt = datetime(ey, em, int(e_code[:2]), int(e_code[2:4]), int(e_code[4:6]))
                if end_dt > start_dt:
                    return [format_window(start_dt, end_dt)]
            except ValueError:
                pass

    # 3. NAVAREA XX / HYDROARC: "0930 TO 1100 [UTC] AND 1230 TO 1400 UTC DAILY 28 NOV TO/THRU 30 DEC"
    m = re.search(
        r'(\d{4})\s*(?:UTC|Z)?\s+TO\s+(\d{4})\s*(?:UTC|Z)?'
        r'(?:\s+AND\s+(\d{4})\s*(?:UTC|Z)?\s+TO\s+(\d{4})\s*(?:UTC|Z)?)?'
        r'\s+DAILY\s+(\d{1,2})\s*(?:([A-Z]{3})\s+)?(?:TO|THRU)\s+(\d{1,2})\s+([A-Z]{3})(?:\s+(\d{2,4}))?',
        compact,
        re.IGNORECASE,
    )
    if m:
        t1s, t1e, t2s, t2e, sd, sm_s, ed, em_s, y_s = m.groups()
        em = MONTHS.get(em_s.upper())
        sm = MONTHS.get(sm_s.upper()) if sm_s else em
        if sm and em:
            ey = int(y_s) if (y_s and len(y_s) == 4) else (2000 + int(y_s) if y_s else base_year)
            sy = ey - 1 if (y_s and em < sm) else ey
            if not y_s and em < sm:
                ey = sy + 1
            try:
                pairs = [(_clock_to_hm(t1s), _clock_to_hm(t1e))]
                if t2s and t2e:
                    pairs.append((_clock_to_hm(t2s), _clock_to_hm(t2e)))
                windows.extend(_expand_daily(datetime(sy, sm, int(sd)), datetime(ey, em, int(ed)), pairs))
                if windows:
                    lead_main = re.search(
                        r'(\d{6})Z\s+TO\s+(\d{6})Z\s+([A-Z]{3})(?:\s+(\d{2,4}))?',
                        compact[:m.start()],
                        re.IGNORECASE,
                    )
                    if lead_main:
                        lead_text = re.sub(r'\b([A-Z]{3})\s+20(\d{2})\b', r'\1 \2', lead_main.group(0), flags=re.IGNORECASE)
                        windows = list(dict.fromkeys(parse_time_segment(lead_text, base_year) + windows))
                    return windows
            except ValueError:
                pass

    # 4. Murmansk English NAVTEX: "11 TO 15 DEC 0600 TO 2100"
    m = re.search(
        r'\b(\d{1,2})\s*(?:([A-Z]{3})\s+)?(?:TO|THRU)\s+(\d{1,2})\s+([A-Z]{3})(?:\s+(\d{2,4}))?\s+'
        r'(\d{4})\s*(?:UTC|Z)?\s+TO\s+(\d{4})\s*(?:UTC|Z)?',
        compact,
        re.IGNORECASE,
    )
    if m:
        sd, sm_s, ed, em_s, y_s, t1, t2 = m.groups()
        em = MONTHS.get(em_s.upper())
        sm = MONTHS.get(sm_s.upper()) if sm_s else em
        if sm and em:
            sy = int(y_s) if (y_s and len(y_s) == 4) else (2000 + int(y_s) if y_s else base_year)
            ey = sy + (1 if em < sm else 0)
            try:
                windows.extend(_expand_daily(datetime(sy, sm, int(sd)), datetime(ey, em, int(ed)), [(_clock_to_hm(t1), _clock_to_hm(t2))]))
                if windows:
                    return windows
            except ValueError:
                pass

    # 5. Japan NAVTEX / NAVAREA XI: "COMMENCING DAILY 07 TO 10 DEC" 或 "COMMENCING DAILY 06, 11 AND 12 DEC"
    jp_multi = re.finditer(
        r'(\d{4})Z\s+TO\s+(\d{4})Z\s+COMMENCING\s+DAILY\s+((?:\d{1,2}(?:\s*,\s*|\s+AND\s+|\s+TO\s+))*\d{1,2})\s+([A-Z]{3})',
        compact,
        re.IGNORECASE,
    )
    jp_windows = []
    # 同时保留前面的主窗口（如 062100Z TO 070800Z DEC）
    lead_main = re.search(r'(\d{6})Z\s+TO\s+(\d{6})Z\s+([A-Z]{3})(?:\s+(\d{2}))?', compact, re.IGNORECASE)
    for m in jp_multi:
        t1, t2, days_spec, mon_s = m.groups()
        mon = MONTHS.get(mon_s.upper())
        if not mon:
            continue
        range_m = re.fullmatch(r'(\d{1,2})\s+TO\s+(\d{1,2})', days_spec.strip(), re.IGNORECASE)
        if range_m:
            days = list(range(int(range_m.group(1)), int(range_m.group(2)) + 1))
        else:
            days = [int(d) for d in re.findall(r'\d{1,2}', days_spec)]
        for day_num in days:
            try:
                day = datetime(base_year, mon, day_num)
                jp_windows.extend(_expand_daily(day, day, [(_clock_to_hm(t1), _clock_to_hm(t2))]))
            except ValueError:
                pass
    if jp_windows:
        if lead_main:
            main_only = parse_time_segment(lead_main.group(0), base_year)
            jp_windows = list(dict.fromkeys(main_only + jp_windows))
        return jp_windows

    # 6. HYDROPAC 逗号分隔多对窗口（无 ALTERNATE）：130205Z TO 130643Z, 140156Z TO 140634Z, ..., AND 190111Z TO 190549Z DEC
    pair_list = re.findall(
        r'(\d{6})Z\s+TO\s+(\d{6})Z(?:[,\s]+(?:AND\s+)?)?([A-Z]{3})?(?:\s+(\d{2}))?',
        compact,
        re.IGNORECASE,
    )
    if len(pair_list) >= 2 and any(mon for _, _, mon, _ in pair_list):
        last_mon = None
        last_year = base_year
        resolved = [None] * len(pair_list)
        for i in range(len(pair_list) - 1, -1, -1):
            _, _, mon_s, yr_s = pair_list[i]
            if mon_s and mon_s.upper() in MONTHS:
                last_mon = MONTHS[mon_s.upper()]
                last_year = 2000 + int(yr_s) if yr_s else base_year
            resolved[i] = (last_mon, last_year)
        for (sc, ec, _, _), (mon, yr) in zip(pair_list, resolved):
            if not mon:
                continue
            try:
                s_dt = datetime(yr, mon, int(sc[:2]), int(sc[2:4]), int(sc[4:6]))
                e_dt = datetime(yr, mon, int(ec[:2]), int(ec[2:4]), int(ec[4:6]))
                if e_dt <= s_dt:
                    if int(ec[:2]) < int(sc[:2]):
                        nm = mon + 1 if mon < 12 else 1
                        ny = yr + 1 if mon == 12 else yr
                        e_dt = datetime(ny, nm, int(ec[:2]), int(ec[2:4]), int(ec[4:6]))
                    else:
                        e_dt += timedelta(days=1)
                windows.append(format_window(s_dt, e_dt))
            except ValueError:
                pass
        if windows:
            return list(dict.fromkeys(windows))

    return []


def parse_msi_time_text(text, base_year):
    clean = normalize_text(text)
    windows = _parse_chinese_time(clean, base_year)
    if not windows:
        windows = _parse_russian_time(clean, base_year)
    if not windows:
        windows = _parse_extended_english_time(clean, base_year)
    if not windows:
        # 旧版 parse_time_segment 的年份正则仅取 2 位数字，先将 "DEC 2026" 转为 "DEC 26" 避免误解析为 2020。
        legacy_safe = re.sub(r'\b([A-Z]{3})\s+20(\d{2})\b', r'\1 \2', clean, flags=re.IGNORECASE)
        windows = parse_time_segment(legacy_safe, base_year)
    deduped = list(dict.fromkeys(w for w in windows if w))
    return ';'.join(deduped)


def _extract_code(item):
    title = normalize_text(item.get('title') or '').strip()
    raw = normalize_text(item.get('content_text') or '').strip()
    # 1. 中国海事编号（如 琼航警273/26）
    m = _CHINA_CODE_RE.search(title) or _CHINA_CODE_RE.search(raw)
    if m:
        return f'{m.group(1)}{int(m.group(2))}/{m.group(3)}'
    # 2. 标准英文/国际编号（优先正文，其次标题）
    for source_text in (raw, title):
        m = re.search(
            r'\b(NAVAREA\s+[IVX]+\s+(?:WARNING\s+)?\d+(?:-\d+|/\d+)|'
            r'HYDRO(?:LANT|PAC|ARC)\s+\d+/\d+|'
            r'JAPAN\s+NAVTEX\s+\d+-\d+|'
            r'NEW\s+ZEALAND\s+COASTAL(?:\s+NAVIGATION\s+WARNING)?\s+\d+/\d+)\b',
            source_text,
            re.IGNORECASE,
        )
        if m:
            code = re.sub(r'\s+', ' ', m.group(1).upper()).strip()
            code = re.sub(r'\bWARNING\s+', '', code)
            code = re.sub(r'NAVIGATION\s+WARNING\s+', '', code)
            return code
    # 3. 俄文 ПРИП 编号（转为简洁可读标识）
    m = re.search(r'(ПРИП\s+[А-ЯЁ\-]+\s+\d+(?:/\d+)?)', raw, re.IGNORECASE)
    if m and title:
        # 优先使用 SeaLagom 的英文规范标题（如 Russia Murmansk Coastal 475/26）
        cleaned = re.sub(r'\bCoastal\s+Coastal\b', 'Coastal', title, flags=re.IGNORECASE)
        return re.sub(r'\s+', ' ', cleaned).strip()
    if title:
        cleaned = re.sub(r'\bCoastal\s+Coastal\b', 'Coastal', title, flags=re.IGNORECASE)
        return re.sub(r'\s+', ' ', cleaned).strip()
    digest = hashlib.sha1(raw.encode('utf-8', errors='ignore')).hexdigest()[:10]
    return f'MSI-{digest}'


def _base_year_for_item(item):
    published = str(item.get('date_published') or '')
    m = re.match(r'^(\d{4})-', published)
    if m:
        return int(m.group(1))
    return datetime.now(timezone.utc).year


def _priority_rank(code, raw_text):
    """跨源相同几何+时间去重时，优先保留英文大航区/HYDRO* 编号。"""
    upper = str(code or '').upper()
    if upper.startswith('NAVAREA'):
        return 0
    if upper.startswith('HYDRO'):
        return 1
    if _CHINA_CODE_RE.search(code or ''):
        return 2
    if re.search(r'[A-Z]{4,}', str(raw_text or '')):
        return 3
    return 4


def _geometry_dedup_key(geometry):
    """将多边形/圆形归一化，使相同落区在不同航区重复播报时可稳定去重。"""
    text = str(geometry or '').strip().upper()
    if not text.startswith('PATH|'):
        return text
    points = re.findall(r'[NS]\d{6}[EW]\d{7}', text)
    if len(points) >= 2 and points[0] == points[-1]:
        points = points[:-1]
    if len(points) < 3:
        return text
    # 四舍五入到角分（去掉秒级 1-2" 舍入差异，例如 31-14.23N vs 31-14-14N）
    rounded = [f'{p[0]}{p[1:5]}{p[7]}{p[8:13]}' for p in points]
    rotations = [tuple(rounded[i:] + rounded[:i]) for i in range(len(rounded))]
    rev = list(reversed(rounded))
    rotations.extend(tuple(rev[i:] + rev[:i]) for i in range(len(rev)))
    return 'POLY:' + '-'.join(min(rotations))


def parse_sealagom_items(items, now=None):
    """将 SeaLagom 原始条目列表筛选、解析并跨源去重为标准 MSI 列式数据。"""
    now_utc = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if now_utc.tzinfo is not None:
        now_utc = now_utc.astimezone(timezone.utc).replace(tzinfo=None)

    # 先收集本批条目里的明确撤销目标
    cancelled_codes = set()
    for item in items:
        cancelled_codes.update(extract_cancelled_codes(item.get('title', '')))
        cancelled_codes.update(extract_cancelled_codes(item.get('content_text', '')))

    candidates = []
    for item in items:
        title = str(item.get('title') or '').strip()
        raw = str(item.get('content_text') or '').strip()
        combined = f'{title}\n{raw}'
        if not is_rocket_msi_text(combined):
            continue

        code = _extract_code(item)
        if code.upper() in {c.upper() for c in cancelled_codes}:
            continue

        base_year = _base_year_for_item(item)
        areas = extract_areas_with_times(raw, base_year)
        valid_areas = [(geom, time_str) for geom, time_str in areas if geom and time_str]
        if not valid_areas:
            continue

        item_id = str(item.get('id') or item.get('url') or '').strip()
        if not item_id:
            item_id = 'MSI_' + hashlib.sha1(raw.encode('utf-8', errors='ignore')).hexdigest()[:16]

        for idx, (geom, time_str) in enumerate(valid_areas):
            area_code = f'{code} AREA {idx + 1}' if len(valid_areas) > 1 else code
            platid = f'{item_id}#A{idx + 1}' if len(valid_areas) > 1 else item_id
            candidates.append({
                'rank': _priority_rank(code, raw),
                'dedup_key': (_geometry_dedup_key(geom), time_str),
                'CODE': area_code,
                'TIME': time_str,
                'PLATID': platid,
                'RAWMESSAGE': raw,
                'ALTITUDE': 'None',
                'SOURCE': 'MSI',
                'FIR': 'UNKNOWN',
                'GEOMETRY': geom,
            })

    # 优先保留英文大航区/HYDRO*，对跨航区相同几何+时间去重，再按 CODE 去重
    candidates.sort(key=lambda rec: (rec['rank'], rec['CODE']))
    output = empty_data()
    seen_geom_time = set()
    seen_codes = set()
    for rec in candidates:
        code_key = re.sub(r'\s+', '', rec['CODE']).upper()
        if rec['dedup_key'] in seen_geom_time or code_key in seen_codes:
            continue
        seen_geom_time.add(rec['dedup_key'])
        seen_codes.add(code_key)
        append_record(
            output,
            CODE=rec['CODE'],
            TIME=rec['TIME'],
            PLATID=rec['PLATID'],
            RAWMESSAGE=rec['RAWMESSAGE'],
            ALTITUDE=rec['ALTITUDE'],
            SOURCE=rec['SOURCE'],
            FIR=rec['FIR'],
            GEOMETRY=rec['GEOMETRY'],
        )
    return output
