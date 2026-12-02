"""경찰청 "전국 보호구역 현황"(지자체가 입력한 보호구역 실제 범위)을 받아 protect-zones.bin을 만든다.

앱은 차가 이 범위 안에 있을 때만 "어린이보호구역 안이에요"라고 알려준다.
(이 파일이 없으면 예전처럼 보호구역 카메라·시설 앞 도로로 짐작한다)

데이터: https://www.data.go.kr/data/15142010/openapi.do (활용신청 필요, 심의승인)
  - 인증키는 다른 API와 같은 DATA_GO_KR_KEY를 쓴다. (공공데이터포털 인증키는 계정에 하나)
  - 시군구코드(sggCd)가 필수라서, 시군구마다 부른다. 시군구 목록은 sources/sgg_codes.json
    (없으면 행정안전부_법정동코드 API로 만들어 저장한다. https://www.data.go.kr/data/15077871/openapi.do)
  - 보호구역은 도로 위 영역(polygon)으로, 시설은 지점(point)으로 온다. 영역만 쓴다.

응답 형식(항목 이름, 좌표 형식·좌표계)은 문서에 자세히 나와 있지 않아서, 받은 값을 보고 알아낸다.
  - 지오메트리: WKT 문자열, GeoJSON, 좌표 배열 중 무엇이든
  - 좌표계: 위경도·중부원점(5186/5181)·UTM-K(5179)·웹메르카토르(3857) 등 후보로 바꿔 보고,
    어린이보호구역 시설 위치(표준데이터)와 가장 잘 맞는 것을 고른다.
  - 보호구역 종류: 값에 "어린이"·"노인"·"장애인"이 들어 있는 항목으로 가린다. 못 가리면 "?"로 둔다.
처음 받을 때 Actions 기록에 첫 항목의 이름과 값 일부를 남긴다. (인증키는 들어 있지 않다)

파일 형식 (앱의 ZoneIndex가 같은 순서로 읽는다)
  "NFZN" 1(형식 번호)
  만든 날 길이 + UTF-8
  영역 수
    영역마다: 종류(1바이트 C어린이 ?모름), 모양(1 영역 2 선), 고리 수, 고리마다 점 수
  점들: 앞 점과의 차이 (위도, 경도, 1e-5도 정수, zigzag)
  숫자는 모두 varint
"""
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import build_roads

ZONE_API = os.environ.get("ZONE_API") or "https://apis.data.go.kr/1320000/safetyzonedtlinfo/getlist"
SGG_API = os.environ.get("SGG_API") or "https://apis.data.go.kr/1741000/StanReginCd/getStanReginCdList"
SGG_FILE = "sources/sgg_codes.json"
PAGE_SIZE = 1000

# ---------------------------------------------------------------- 요청


def _get(url, params, retries=3):
    query = urllib.parse.urlencode(params)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(f"{url}?{query}", timeout=60) as response:
                text = response.read().decode("utf-8", "replace")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                raise RuntimeError(f"JSON이 아닌 응답 (활용신청·인증키 확인): {text[:300]}")
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                # 활용신청 전(또는 승인 전)이면 공공데이터포털이 403으로 막는다
                raise RuntimeError(f"활용신청·승인 전으로 보여요 (HTTP {error.code}, {url.rsplit('/', 2)[-2]})")
            if attempt == retries - 1:
                raise RuntimeError(f"요청 실패: {error}")
            time.sleep(3 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == retries - 1:
                raise RuntimeError(f"요청 실패: {error}")
            time.sleep(3 * (attempt + 1))


def _items(body):
    """응답 어디에 있든 항목(dict) 목록을 찾는다. 가장 긴 dict 목록을 고른다."""
    best = []

    def walk(value):
        nonlocal best
        if isinstance(value, list):
            dicts = [v for v in value if isinstance(v, dict)]
            if len(dicts) > len(best) and len(dicts) == len(value):
                best = dicts
            for v in value:
                walk(v)
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)

    walk(body)
    return best


def _total(body):
    """totalCount를 어디서든 찾는다. 없으면 None"""
    if isinstance(body, dict):
        for k, v in body.items():
            if k.lower() == "totalcount":
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
            found = _total(v)
            if found is not None:
                return found
    elif isinstance(body, list):
        for v in body:
            found = _total(v)
            if found is not None:
                return found
    return None


def _error(body):
    """resultCode가 정상이 아니면 그 내용을 돌려준다."""
    text = json.dumps(body, ensure_ascii=False)
    match = re.search(r'"result_?code"\s*:\s*"?(\w+)"?', text, re.I)
    if match and match.group(1) not in ("00", "0", "INFO-000", "000"):
        return text[:300]
    return None

# ---------------------------------------------------------------- 시군구 목록


def sgg_codes(key):
    """시군구코드(5자리) 목록. sources/sgg_codes.json이 있으면 그것을, 없으면 법정동코드 API로 만든다."""
    if os.path.exists(SGG_FILE):
        with open(SGG_FILE, encoding="utf-8") as f:
            codes = json.load(f).get("codes") or []
        if codes:
            return codes
    print("시군구 목록 만드는 중 (행정안전부_법정동코드)")
    codes, page = set(), 1
    while True:
        body = _get(SGG_API, {"serviceKey": key, "pageNo": page, "numOfRows": PAGE_SIZE, "type": "json"})
        rows = _items(body)
        for row in rows:
            region = str(row.get("region_cd") or row.get("regionCd") or "")
            sgg = str(row.get("sgg_cd") or row.get("sggCd") or region[2:5])
            sido = str(row.get("sido_cd") or row.get("sidoCd") or region[:2])
            if len(sido) == 2 and len(sgg) == 3 and sgg != "000":
                codes.add(sido + sgg)
        total = _total(body) or 0
        if not rows or page * PAGE_SIZE >= total:
            break
        page += 1
        time.sleep(0.1)
    codes = sorted(codes)
    if len(codes) < 200:
        raise RuntimeError(f"시군구가 너무 적어요 ({len(codes)}곳). 법정동코드 API 활용신청을 확인해 주세요.")
    os.makedirs(os.path.dirname(SGG_FILE), exist_ok=True)
    with open(SGG_FILE, "w", encoding="utf-8") as f:
        json.dump({"source": "행정안전부_법정동코드", "codes": codes}, f, ensure_ascii=False, indent=0)
    print(f"  시군구 {len(codes)}곳 → {SGG_FILE}")
    return codes

# ---------------------------------------------------------------- 지오메트리 읽기

_NUM = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"


def _wkt(text):
    """WKT → [("poly", [고리...]) | ("line", 점들)]. 고리·선은 [(x, y), ...]"""
    text = text.strip()
    upper = text.upper()
    kind = "poly" if "POLYGON" in upper else "line" if "LINESTRING" in upper else None
    if kind is None:
        return []
    # 가장 안쪽 괄호 묶음마다 점 목록
    groups = re.findall(r"\(([^()]+)\)", text)
    rings = []
    for group in groups:
        nums = [float(n) for n in re.findall(_NUM, group)]
        # "x y, x y" 또는 "x y z, ..." (z가 있으면 버린다)
        dims = 3 if " Z" in upper or "Z(" in upper.replace(" ", "") else 2
        pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - dims + 1, dims)]
        if len(pts) >= 2:
            rings.append(pts)
    if kind == "line":
        return [("line", r) for r in rings]
    # MULTIPOLYGON의 바깥·안쪽 고리 구분은 앱이 홀짝 규칙으로 하므로 고리를 모두 한 영역에 넣지 않고,
    # 다각형마다 나눌 정보가 없으니 고리마다 한 영역으로 둔다. (구멍 있는 영역은 드물다)
    return [("poly", [r]) for r in rings if len(r) >= 3]


def _geojson(geo):
    kind = str(geo.get("type", "")).lower()
    coords = geo.get("coordinates")
    out = []
    if kind == "polygon":
        out.append(("poly", [[tuple(p[:2]) for p in ring] for ring in coords]))
    elif kind == "multipolygon":
        for poly in coords:
            out.append(("poly", [[tuple(p[:2]) for p in ring] for ring in poly]))
    elif kind == "linestring":
        out.append(("line", [tuple(p[:2]) for p in coords]))
    elif kind == "multilinestring":
        out += [("line", [tuple(p[:2]) for p in line]) for line in coords]
    elif kind == "feature":
        out += _geojson(geo.get("geometry") or {})
    elif kind == "featurecollection":
        for feature in geo.get("features") or []:
            out += _geojson(feature)
    elif kind == "geometrycollection":
        for g in geo.get("geometries") or []:
            out += _geojson(g)
    return out


def shapes_of(item):
    """항목 안 어디에 있든 영역·선을 찾는다."""
    found = []

    def walk(value):
        if isinstance(value, dict):
            if "type" in value and ("coordinates" in value or "geometry" in value or "features" in value or "geometries" in value):
                found.extend(_geojson(value))
                return
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str):
            text = value.strip()
            if re.match(r"^(SRID=\d+;)?\s*(MULTI)?(POLYGON|LINESTRING)", text, re.I):
                found.extend(_wkt(re.sub(r"^SRID=\d+;", "", text)))
            elif text[:1] in "{[" and ("coordinates" in text):
                try:
                    walk(json.loads(text))
                except json.JSONDecodeError:
                    pass

    walk(item)
    return found


def kind_of(item):
    """보호구역 종류: C 어린이, E 노인, D 장애인, ? 모름"""
    text = json.dumps(item, ensure_ascii=False)
    if "어린이" in text or "스쿨" in text:
        return "C"
    if "노인" in text:
        return "E"
    if "장애인" in text:
        return "D"
    return "?"

# ---------------------------------------------------------------- 좌표계 고르기


def _tm(lat0, lon0, k0, fe, fn):
    """횡메르카토르(GRS80) x, y → 위도·경도 함수"""
    a, f = 6378137.0, 1 / 298.257222101
    e2 = f * (2 - f)
    ep2 = e2 / (1 - e2)
    phi0, lam0 = math.radians(lat0), math.radians(lon0)

    def meridian(phi):
        e4, e6 = e2 * e2, e2 ** 3
        return a * ((1 - e2 / 4 - 3 * e4 / 64 - 5 * e6 / 256) * phi
                    - (3 * e2 / 8 + 3 * e4 / 32 + 45 * e6 / 1024) * math.sin(2 * phi)
                    + (15 * e4 / 256 + 45 * e6 / 1024) * math.sin(4 * phi)
                    - (35 * e6 / 3072) * math.sin(6 * phi))

    m0 = meridian(phi0)

    def inverse(x, y):
        m = m0 + (y - fn) / k0
        mu = m / (a * (1 - e2 / 4 - 3 * e2 * e2 / 64 - 5 * e2 ** 3 / 256))
        e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
        phi1 = (mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu)
                + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
                + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
                + (1097 * e1 ** 4 / 512) * math.sin(8 * mu))
        n1 = a / math.sqrt(1 - e2 * math.sin(phi1) ** 2)
        t1 = math.tan(phi1) ** 2
        c1 = ep2 * math.cos(phi1) ** 2
        r1 = a * (1 - e2) / (1 - e2 * math.sin(phi1) ** 2) ** 1.5
        d = (x - fe) / (n1 * k0)
        lat = phi1 - (n1 * math.tan(phi1) / r1) * (d * d / 2 - (5 + 3 * t1 + 10 * c1 - 4 * c1 * c1 - 9 * ep2) * d ** 4 / 24
                                                   + (61 + 90 * t1 + 298 * c1 + 45 * t1 * t1 - 252 * ep2 - 3 * c1 * c1) * d ** 6 / 720)
        lon = lam0 + (d - (1 + 2 * t1 + c1) * d ** 3 / 6
                      + (5 - 2 * c1 + 28 * t1 - 3 * c1 * c1 + 8 * ep2 + 24 * t1 * t1) * d ** 5 / 120) / math.cos(phi1)
        return math.degrees(lat), math.degrees(lon)

    return inverse


def _mercator(x, y):
    lon = math.degrees(x / 6378137.0)
    lat = math.degrees(2 * math.atan(math.exp(y / 6378137.0)) - math.pi / 2)
    return lat, lon


CRS = {
    "WGS84(경도,위도)": lambda x, y: (y, x),
    "WGS84(위도,경도)": lambda x, y: (x, y),
    "EPSG:3857": _mercator,
    "EPSG:5179(UTM-K)": _tm(38, 127.5, 0.9996, 1000000, 2000000),
    "EPSG:5186(중부)": _tm(38, 127, 1, 200000, 600000),
    "EPSG:5181(중부)": _tm(38, 127, 1, 200000, 500000),
    "EPSG:5185(서부)": _tm(38, 125, 1, 200000, 600000),
    "EPSG:5187(동부)": _tm(38, 129, 1, 200000, 600000),
    "EPSG:5188(동해)": _tm(38, 131, 1, 200000, 600000),
}


def _in_korea(lat, lon):
    return 33.0 <= lat <= 39.0 and 124.0 <= lon <= 132.0


def choose_crs(samples, facilities):
    """영역 몇 개의 가운데 점을 후보 좌표계로 바꿔, 어린이보호구역 시설과 가장 가까운(중앙값) 것을 고른다.
    samples: [(x, y), ...]  facilities: [위도, 경도, ...]"""
    cell = 0.01
    grid = {}
    for i in range(0, len(facilities), 2):
        grid.setdefault((int(facilities[i] / cell), int(facilities[i + 1] / cell)), []).append((facilities[i], facilities[i + 1]))

    def nearest(lat, lon):
        best = 1e9
        r, c = int(lat / cell), int(lon / cell)
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                for flat, flon in grid.get((r + dr, c + dc), ()):
                    d = math.hypot((flat - lat) * 111000, (flon - lon) * 111000 * math.cos(math.radians(lat)))
                    best = min(best, d)
        return best

    scores = {}
    for name, convert in CRS.items():
        distances = []
        for x, y in samples:
            try:
                lat, lon = convert(x, y)
            except (ValueError, OverflowError, ZeroDivisionError):
                continue
            distances.append(nearest(lat, lon) if _in_korea(lat, lon) else 1e9)
        if distances:
            distances.sort()
            scores[name] = distances[len(distances) // 2]
    best = min(scores, key=scores.get)
    print("  좌표계 후보(시설까지 중앙값 m): " + ", ".join(f"{k} {v:,.0f}" for k, v in sorted(scores.items(), key=lambda kv: kv[1])[:4]))
    if scores[best] > 500:
        raise RuntimeError(f"좌표계를 알아내지 못했어요 (가장 잘 맞는 {best}도 시설과 {scores[best]:,.0f}m 떨어짐)")
    return best, CRS[best]

# ---------------------------------------------------------------- 받기·만들기


def fetch_zones(key):
    """시군구마다 받아 [(종류, [모양...]), ...]. 첫 항목은 기록에 남긴다."""
    zones, logged, calls = [], False, 0
    codes = sgg_codes(key)
    print(f"보호구역 받는 중 (시군구 {len(codes)}곳)")
    for index, code in enumerate(codes):
        page = 1
        while True:
            body = _get(ZONE_API, {"serviceKey": key, "pageNo": page, "numOfRows": PAGE_SIZE, "type": "json", "sggCd": code})
            calls += 1
            problem = _error(body)
            if problem:
                raise RuntimeError(f"API 오류 (시군구 {code}): {problem}")
            rows = _items(body)
            if rows and not logged:
                sample = json.dumps(rows[0], ensure_ascii=False)
                print(f"  첫 항목 이름: {list(rows[0].keys())}")
                print(f"  첫 항목 앞부분: {sample[:600]}")
                logged = True
            for row in rows:
                shapes = shapes_of(row)
                if shapes:
                    zones.append((kind_of(row), shapes))
            total = _total(body)
            if not rows or total is None or page * PAGE_SIZE >= total:
                break
            page += 1
        if index % 50 == 49:
            print(f"  {index + 1}/{len(codes)} 시군구 · 영역 {len(zones):,}개")
        time.sleep(0.05)
    print(f"  호출 {calls}번 · 영역 있는 보호구역 {len(zones):,}개")
    return zones


def _varint(value, out):
    build_roads._varint(value, out)


def encode(zones, label):
    """zones: [(종류, [("poly"|"line", 고리들 또는 점들), ...]), ...] 위경도로 바뀐 것"""
    out = bytearray(b"NFZN")
    out.append(1)
    text = label.encode()
    _varint(len(text), out)
    out += text
    flat = []   # (종류, 모양 번호, [고리...])
    for kind, shapes in zones:
        for shape, data in shapes:
            rings = data if shape == "poly" else [data]
            flat.append((kind, 1 if shape == "poly" else 2, rings))
    _varint(len(flat), out)
    for kind, shape, rings in flat:
        out.append(ord(kind))
        out.append(shape)
        _varint(len(rings), out)
        for ring in rings:
            _varint(len(ring), out)
    last_lat = last_lon = 0
    for _, _, rings in flat:
        for ring in rings:
            for lat, lon in ring:
                ilat, ilon = round(lat * 1e5), round(lon * 1e5)
                _varint(build_roads._zigzag(ilat - last_lat), out)
                _varint(build_roads._zigzag(ilon - last_lon), out)
                last_lat, last_lon = ilat, ilon
    return bytes(out)


def convert_zones(raw, convert, keep_kinds=("C", "?")):
    """좌표계를 바꾸고, 점 수를 줄이고(1m 안에서 같은 모양), 어린이(와 모르는 것)만 남긴다."""
    out = []
    for kind, shapes in raw:
        if kind not in keep_kinds:
            continue
        converted = []
        for shape, data in shapes:
            rings = data if shape == "poly" else [data]
            new_rings = []
            for ring in rings:
                latlon = [convert(x, y) for x, y in ring]
                latlon = [p for p in latlon if _in_korea(*p)]
                if len(latlon) < (3 if shape == "poly" else 2):
                    continue
                xy = [build_roads.to_xy(lat, lon) for lat, lon in latlon]
                xy = build_roads.simplify(xy, tolerance=1.0)
                new_rings.append([build_roads.to_latlon(x, y) for x, y in xy])
            if new_rings:
                converted.append((shape, new_rings if shape == "poly" else new_rings[0]))
        if converted:
            out.append((kind, converted))
    return out


def build_file(key, facilities, label, path="protect-zones.bin"):
    """받아서 파일을 쓴다. 쓴 바이트 수를 돌려준다. 실패하면 예외 (지난 파일은 그대로 둔다)"""
    raw = fetch_zones(key)
    if len(raw) < 100:
        raise RuntimeError(f"영역 있는 보호구역이 너무 적어요 ({len(raw)}개). 응답 형식을 확인해 주세요.")
    samples = []
    for _, shapes in raw[:: max(1, len(raw) // 300)]:
        shape, data = shapes[0]
        ring = data[0] if shape == "poly" else data
        samples.append((sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)))
    name, convert = choose_crs(samples, facilities)
    print(f"  좌표계: {name}")
    kinds = {}
    for kind, _ in raw:
        kinds[kind] = kinds.get(kind, 0) + 1
    print("  종류: " + ", ".join(f"{k} {v:,}" for k, v in sorted(kinds.items())))
    zones = convert_zones(raw, convert)
    blob = encode(zones, label)
    with open(path, "wb") as f:
        f.write(blob)
    print(f"  어린이보호구역 영역 {len(zones):,}개 → {path} ({len(blob)/1024:,.0f} KB)")
    return len(blob), kinds
