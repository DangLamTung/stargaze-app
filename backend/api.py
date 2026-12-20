import concurrent.futures
import datetime as dt_mod
import io
import json
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

from .bortle import get_bortle_class, bortle_to_sqm
from .tasks import send_email_alert
from .utils import BoundedCache, geonames_cities, haversine, tile_cache


def handle_api_bortle_logic(lat, lon):
    bortle_class = get_bortle_class(lat, lon)
    bortle_int = int(bortle_class) if bortle_class.isdigit() else 5
    sqm = bortle_to_sqm(bortle_int)
    return {"bortle": bortle_class, "sqm": sqm}


def handle_api_bortle_batch_logic(body):
    """Batch bortle lookup: accepts [{lat, lon}, ...] returns [{bortle}, ...]
    Uses thread pool for parallel tile fetching."""
    if isinstance(body, str):
        body = json.loads(body)

    def _lookup(item):
        try:
            lat = float(item.get("lat", 0))
            lon = float(item.get("lon", 0))
            return {"bortle": get_bortle_class(lat, lon)}
        except Exception:
            return {"bortle": 5}

    # Parallelize — most time is waiting for tile downloads
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(_lookup, body))
    return results


# ─── Satellite cloud cover — multi-satellite support ───

# Satellite routing: pick the right geostationary satellite for the region
HIMAWARI_TIMES_URL = "https://www.jma.go.jp/bosai/himawari/data/satimg/targetTimes_fd.json"
HIMAWARI_TILE_URL = "https://www.jma.go.jp/bosai/himawari/data/satimg/{basetime}/fd/{validtime}/B13/TBB/{z}/{x}/{y}.jpg"

# GOES-16 full-disk IR (Band 13, 10.3μm) from NOAA STAR — free, no key, ~10min refresh
GOES16_LATEST_URL = "https://cdn.star.nesdis.noaa.gov/GOES16/ABI/FD/13/678x678.jpg"
GOES18_LATEST_URL = "https://cdn.star.nesdis.noaa.gov/GOES18/ABI/FD/13/678x678.jpg"

SATELLITE_ZOOM = 5  # Tile zoom for Himawari


# ─── Tile Proxy (fixes ORB blocking for OpenWeatherMap tiles) ───

def handle_api_tile_proxy_logic(path):
    """Proxy OWM tiles through backend to avoid browser ORB blocking.
    URL: /api/tile-proxy/owm/{layer}/{z}/{x}/{y}.png?appid=KEY
    """
    OWM_KEY = os.environ.get("OWM_KEY", "")
    # Parse path: /api/tile-proxy/owm/clouds_new/10/815/480.png
    prefix = "/api/tile-proxy/owm/"
    if not path.startswith(prefix):
        raise ValueError("Invalid tile proxy path")
    rest = path[len(prefix):]
    target_url = f"https://tile.openweathermap.org/map/{rest}?appid={OWM_KEY}"

    req = urllib.request.Request(target_url, headers={"User-Agent": "StarGaze/1.0"})
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            return resp.read(), resp.headers.get_content_type()
    except Exception as e:
        print(f"Tile proxy error: {e}")
        return None, None


def pick_satellite(lon):
    """Return the best geostationary satellite for a given longitude."""
    lon = ((lon + 180) % 360) - 180
    if -160 <= lon <= -20:
        return "goes16", GOES16_LATEST_URL
    if -20 < lon <= 40:
        return "meteosat", None  # Meteosat-11 at 0° — needs EUMETSAT registration
    if 40 < lon <= 80:
        return "meteosat", None  # Meteosat-9 at 45.5°E (Indian Ocean)
    if 80 < lon <= 180:
        # GK-2A at 128.2°E covers Korea/East Asia better, but needs KMA API key.
        # Falls back to Himawari-8 (140.7°E) which covers the same region for free.
        return "himawari", HIMAWARI_TIMES_URL
    return "himawari", HIMAWARI_TIMES_URL


def lat_lon_to_tile_xy(lat, lon, zoom):
    """Convert lat/lon to tile x/y (no fractional part needed for tile fetch)."""
    n = 2**zoom
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def otsu_threshold(pixels):
    """Find optimal threshold separating dark (warm/surface) from bright (cold/cloud)."""
    hist = [0] * 256
    for p in pixels:
        hist[min(255, max(0, p))] += 1

    total = len(pixels)
    sum_all = sum(i * hist[i] for i in range(256))

    best_thresh = 128
    best_between = 0
    w_bg = 0
    sum_bg = 0

    for t in range(256):
        w_bg += hist[t]
        if w_bg == 0:
            continue
        w_fg = total - w_bg
        if w_fg == 0:
            break

        sum_bg += t * hist[t]
        mean_bg = sum_bg / w_bg
        mean_fg = (sum_all - sum_bg) / w_fg

        between = w_bg * w_fg * (mean_bg - mean_fg) ** 2
        if between > best_between:
            best_between = between
            best_thresh = t

    return best_thresh


def analyze_cloud_pct(image_bytes, lat=None):
    """Given a Himawari B13 infrared JPEG, return cloud cover percentage.
    
    Uses Otsu's method, but for tropical regions (|lat| < 25°) applies a 
    minimum threshold floor. Warm tropical rain clouds can appear too warm
    for Otsu alone to catch.
    """
    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    w, h = img.size

    # Sample center region (avoid edge artifacts from full-disk projection)
    left = w // 4
    top = h // 4
    right = w - w // 4
    bottom = h - h // 4
    crop = img.crop((left, top, right, bottom))
    pixels = list(crop.getdata())

    threshold = otsu_threshold(pixels)
    
    is_tropical = lat is not None and abs(lat) < 25

    if is_tropical:
        # Floor: use the lower of Otsu threshold or a tropical minimum
        tropical_floor = 80  # Very low — catches warm rain clouds at ~280K
        threshold = min(threshold, tropical_floor)

    # Pixels brighter than threshold = cloud (cold in IR)
    cloud_px = sum(1 for p in pixels if p > threshold)
    pct = round((cloud_px / len(pixels)) * 100)
    
    # Tropical boost: B13 IR will always underestimate warm tropical clouds
    if is_tropical and pct < 30:
        pct = max(pct, 25)

    return {"cloud_pct": pct, "threshold": threshold, "tile_size": [w, h], "tropical": is_tropical}


def handle_api_satellite_cloud_logic(lat, lon):
    """Route to the right satellite for the region, fetch IR image, return cloud %."""
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    sat_name, sat_url = pick_satellite(lon)

    try:
        if sat_name == "himawari":
            image_bytes = _fetch_himawari_tile(lat, lon, ssl_ctx)
        elif sat_name == "goes16":
            image_bytes = _fetch_goes_full_disk(sat_url, ssl_ctx)
        elif sat_name == "goes18":
            image_bytes = _fetch_goes_full_disk(sat_url, ssl_ctx)
        else:
            return {"error": f"Satellite {sat_name} not yet supported"}

        if image_bytes is None:
            return {"error": "Failed to fetch satellite image"}

        result = analyze_cloud_pct(image_bytes, lat)
        result["satellite"] = sat_name
        return result
    except Exception as e:
        return {"error": f"Satellite analysis failed: {e}"}


# Satellite images refresh every ~10 min, but every page load (and every
# favourite check) used to download them again. Cache bytes per image URL.
_SAT_IMAGE_TTL = 600
_SAT_TIMES_TTL = 300
_sat_cache = {}  # key -> (fetched_at, value)


def _sat_cached(key, ttl, loader):
    now = time.time()
    hit = _sat_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = loader()
    if value is not None:
        if len(_sat_cache) > 256:
            _sat_cache.clear()
        _sat_cache[key] = (now, value)
    return value


def _fetch_himawari_tile(lat, lon, ssl_ctx):
    """Fetch a Himawari-8 tile for the given coordinates."""
    def load_times():
        req = urllib.request.Request(HIMAWARI_TIMES_URL)
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            return json.loads(resp.read()) or None

    times = _sat_cached("himawari-times", _SAT_TIMES_TTL, load_times)
    if not times:
        return None
    latest = times[-1]
    x, y = lat_lon_to_tile_xy(lat, lon, SATELLITE_ZOOM)
    url = HIMAWARI_TILE_URL.format(
        basetime=latest["basetime"], validtime=latest["validtime"],
        z=SATELLITE_ZOOM, x=x, y=y,
    )

    def load_tile():
        req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=15, context=ssl_ctx) as resp:
            return resp.read()

    return _sat_cached(url, _SAT_IMAGE_TTL, load_tile)


def _fetch_goes_full_disk(url, ssl_ctx):
    """Fetch the latest GOES full-disk IR image (1808x1808, ~200KB)."""
    def load():
        req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=30, context=ssl_ctx) as resp:
            return resp.read()

    return _sat_cached(url, _SAT_IMAGE_TTL, load)


def handle_api_tile_logic(path):
    parsed = urllib.parse.urlparse(path)
    parts = parsed.path.split("/")
    if len(parts) >= 6:
        z = parts[3]
        x = parts[4]
        y = parts[5].split(".")[0]
        params = urllib.parse.parse_qs(parsed.query)
        layer_param = params.get("layer", ["viirs"])[0].lower()
        year = params.get("year", ["2025"])[0]

        wmts_layer = "PostGIS:WA_2015" if layer_param in ("bortle", "wa_2015", "wa") else f"PostGIS:VIIRS_{year}"
        cache_key = f"{wmts_layer}_{z}_{x}_{y}"
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        if cache_key not in tile_cache:
            url = (
                f"https://deneb.lightpollutionmap.info/geoserver/gwc/service/wmts?layer={wmts_layer}"
                f"&style=&tilematrixset=EPSG:900913&Service=WMTS&Request=GetTile&Version=1.0.0"
                f"&Format=image/png&TileMatrix=EPSG:900913:{z}&TileCol={x}&TileRow={y}"
            )
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Referer": "https://www.lightpollutionmap.info/",
                },
            )
            with urllib.request.urlopen(req, timeout=8, context=ssl_ctx) as response:
                tile_cache[cache_key] = response.read()

        return tile_cache[cache_key]
    raise ValueError("Invalid path")


# ─── Country name → ISO code mapping (built from GeoNames data) ───
_COUNTRY_NAME_TO_CODE = {
    "vietnam": "vn", "viet nam": "vn",
    "cambodia": "kh", "kampuchea": "kh",
    "thailand": "th", "laos": "la", "lao people's democratic republic": "la",
    "myanmar": "mm", "burma": "mm",
    "malaysia": "my", "singapore": "sg", "indonesia": "id",
    "philippines": "ph", "brunei": "bn", "timor-leste": "tl", "east timor": "tl",
    "china": "cn", "japan": "jp", "south korea": "kr", "korea, republic of": "kr",
    "india": "in", "australia": "au", "united states": "us", "united kingdom": "gb",
    "france": "fr", "germany": "de", "italy": "it", "spain": "es", "canada": "ca",
}

def search_offline_cities(lat, lon, radius_km, country_filter):
    places = []
    for city in geonames_cities:
        if country_filter:
            cf = country_filter.lower()
            cc = city["countryCode"].lower()
            if cf != cc and _COUNTRY_NAME_TO_CODE.get(cf) != cc:
                continue

        lat_diff = abs(city["latitude"] - lat)
        lon_diff = abs(city["longitude"] - lon)
        if lat_diff > (radius_km / 111.0) or lon_diff > (radius_km / 111.0):
            continue

        dist = haversine(lat, lon, city["latitude"], city["longitude"])
        if 5 < dist <= radius_km:
            c = dict(city)
            c["distance"] = dist
            places.append(c)
    return places


def search_overpass(lat, lon, radius_km, ssl_ctx, country_code=None):
    places = []
    radius_meters = radius_km * 1000
    tags = "city|town|village"
    max_results = 80

    # Build Overpass query with optional country filter
    country_clause = ""
    if country_code:
        country_clause = f'["addr:country"="{country_code.upper()}"]'
    query = (
        f"[out:json][timeout:20];\n"
        f'node["place"~"{tags}"]{country_clause}(around:{radius_meters},{lat},{lon});\n'
        f"out center {max_results};\n"
    )
    data = urllib.parse.urlencode({"data": query}).encode("utf-8")
    req = urllib.request.Request("https://overpass-api.de/api/interpreter", data=data)
    req.add_header("User-Agent", "StarGaze Backend/1.0")
    with urllib.request.urlopen(req, timeout=25, context=ssl_ctx) as response:
        result = json.loads(response.read())

    seen = set()
    for el in result.get("elements", []):
        el_tags = el.get("tags", {})
        name = el_tags.get("name") or el_tags.get("name:en")
        if not name or name in seen:
            continue
        seen.add(name)

        center = el.get("center", {})
        pLat = el.get("lat", center.get("lat"))
        pLon = el.get("lon", center.get("lon"))

        if pLat is None or pLon is None:
            continue

        dist = haversine(lat, lon, pLat, pLon)
        if dist < 2:
            continue

        pop_str = el_tags.get("population", "0")
        places.append(
            {
                "id": el["id"],
                "name": name,
                "type": el_tags.get("place", "unknown"),
                "population": int(pop_str) if pop_str.isdigit() else 0,
                "latitude": pLat,
                "longitude": pLon,
                "distance": dist,
            }
        )
    return places


def fallback_remote_area(lat, lon, radius_km):
    places = []
    angles = [0, 45, 90, 135, 180, 225, 270, 315]
    directions = ["North", "NE", "East", "SE", "South", "SW", "West", "NW"]
    R = 6371
    d = (min(radius_km, 500) * 0.6) / R
    lat1 = lat * math.pi / 180
    lon1 = lon * math.pi / 180

    for i, angle in enumerate(angles):
        brng = angle * math.pi / 180
        lat2 = math.asin(
            math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(brng)
        )
        lon2 = lon1 + math.atan2(
            math.sin(brng) * math.sin(d) * math.cos(lat1),
            math.cos(d) - math.sin(lat1) * math.sin(lat2),
        )
        pLat = lat2 * 180 / math.pi
        pLon = lon2 * 180 / math.pi

        places.append(
            {
                "id": f"fallback_{i}",
                "name": f"Remote Area ({directions[i]})",
                "type": "isolated",
                "population": 0,
                "latitude": pLat,
                "longitude": pLon,
                "distance": haversine(lat, lon, pLat, pLon),
            }
        )
    return places


def find_nearest_town(curr_lat, curr_lon, country_filter):
    nearest_town = None
    min_t_dist = 50
    for city in geonames_cities:
        if country_filter and country_filter.lower() != city["countryCode"].lower():
            continue
        t_dist = haversine(curr_lat, curr_lon, city["latitude"], city["longitude"])
        if t_dist < min_t_dist:
            min_t_dist = t_dist
            nearest_town = city
    return nearest_town


def search_dark_sky_grid(lat, lon, radius_km, country_filter):
    places = []
    # Coarser grid for larger radius: 20km step up to 100km, 50km beyond
    grid_step = (20.0 if radius_km <= 100 else 50.0) / 111.0
    lat_min = lat - (radius_km / 111.0)
    lat_max = lat + (radius_km / 111.0)
    lon_scale = max(0.1, math.cos(math.radians(lat)))
    lon_step = grid_step / lon_scale
    lon_min = lon - ((radius_km / 111.0) / lon_scale)
    lon_max = lon + ((radius_km / 111.0) / lon_scale)

    best_spots = {}
    if geonames_cities:
        curr_lat = lat_min
        while curr_lat <= lat_max:
            curr_lon = lon_min
            while curr_lon <= lon_max:
                dist = haversine(lat, lon, curr_lat, curr_lon)
                if dist <= radius_km:
                    b_class = get_bortle_class(curr_lat, curr_lon)
                    if b_class in ["1", "2", "3", "4"]:
                        nearest_town = find_nearest_town(
                            curr_lat, curr_lon, country_filter
                        )

                        if nearest_town:
                            tid = nearest_town.get("name", "Unknown")
                            if tid not in best_spots or int(b_class) < int(
                                best_spots[tid]["bortle"]
                            ):
                                best_spots[tid] = {
                                    "id": f"ds_{curr_lat}_{curr_lon}",
                                    "name": f"Dark Sky near {tid}",
                                    "type": "dark_sky",
                                    "population": 0,
                                    "latitude": curr_lat,
                                    "longitude": curr_lon,
                                    "distance": dist,
                                    "bortle": b_class,
                                    "countryCode": nearest_town.get("countryCode", ""),
                                    "admin1": nearest_town.get("admin1", ""),
                                }
                curr_lon += lon_step
            curr_lat += grid_step

    for spot in best_spots.values():
        del spot["bortle"]
        places.append(spot)
    return places


# ─── Famous Vietnamese Tourist Attractions ───
FAMOUS_SPOTS = [
    {"name": "Vịnh Hạ Long", "admin1": "Quảng Ninh", "country": "Vietnam", "latitude": 20.9101, "longitude": 107.1839, "type": "heritage"},
    {"name": "Phố cổ Hội An", "admin1": "Quảng Nam", "country": "Vietnam", "latitude": 15.8801, "longitude": 108.3380, "type": "heritage"},
    {"name": "Sa Pa", "admin1": "Lào Cai", "country": "Vietnam", "latitude": 22.3364, "longitude": 103.8438, "type": "mountain"},
    {"name": "Đà Lạt", "admin1": "Lâm Đồng", "country": "Vietnam", "latitude": 11.9465, "longitude": 108.4419, "type": "mountain"},
    {"name": "Nha Trang", "admin1": "Khánh Hòa", "country": "Vietnam", "latitude": 12.2388, "longitude": 109.1967, "type": "beach"},
    {"name": "Phú Quốc", "admin1": "Kiên Giang", "country": "Vietnam", "latitude": 10.2899, "longitude": 103.9840, "type": "island"},
    {"name": "Mũi Né", "admin1": "Bình Thuận", "country": "Vietnam", "latitude": 10.9333, "longitude": 108.2833, "type": "beach"},
    {"name": "Côn Đảo", "admin1": "Bà Rịa - Vũng Tàu", "country": "Vietnam", "latitude": 8.6930, "longitude": 106.6080, "type": "island"},
    {"name": "Huế", "admin1": "Thừa Thiên Huế", "country": "Vietnam", "latitude": 16.4637, "longitude": 107.5909, "type": "heritage"},
    {"name": "Tam Cốc - Bích Động", "admin1": "Ninh Bình", "country": "Vietnam", "latitude": 20.2180, "longitude": 105.9170, "type": "heritage"},
    {"name": "Đảo Lý Sơn", "admin1": "Quảng Ngãi", "country": "Vietnam", "latitude": 15.3800, "longitude": 109.1200, "type": "island"},
    {"name": "Đà Nẵng", "admin1": "Đà Nẵng", "country": "Vietnam", "latitude": 16.0544, "longitude": 108.2022, "type": "beach"},
    {"name": "Vũng Tàu", "admin1": "Bà Rịa - Vũng Tàu", "country": "Vietnam", "latitude": 10.3460, "longitude": 107.0840, "type": "beach"},
    {"name": "Quy Nhơn", "admin1": "Bình Định", "country": "Vietnam", "latitude": 13.7694, "longitude": 109.2311, "type": "beach"},
    {"name": "Hà Giang", "admin1": "Hà Giang", "country": "Vietnam", "latitude": 22.8233, "longitude": 104.9836, "type": "mountain"},
    {"name": "Cao Bằng (Thác Bản Giốc)", "admin1": "Cao Bằng", "country": "Vietnam", "latitude": 22.8550, "longitude": 106.7222, "type": "mountain"},
    {"name": "Phan Thiết", "admin1": "Bình Thuận", "country": "Vietnam", "latitude": 10.9333, "longitude": 108.1000, "type": "beach"},
    {"name": "Cần Thơ", "admin1": "Cần Thơ", "country": "Vietnam", "latitude": 10.0452, "longitude": 105.7469, "type": "city"},
    {"name": "Vĩnh Hy", "admin1": "Ninh Thuận", "country": "Vietnam", "latitude": 11.3996, "longitude": 109.0139, "type": "beach"},
    {"name": "Tà Đùng", "admin1": "Đắk Nông", "country": "Vietnam", "latitude": 11.8550, "longitude": 107.7450, "type": "mountain"},
    {"name": "Mộc Châu", "admin1": "Sơn La", "country": "Vietnam", "latitude": 20.8400, "longitude": 104.6300, "type": "mountain"},
    {"name": "Mai Châu", "admin1": "Hòa Bình", "country": "Vietnam", "latitude": 20.6630, "longitude": 105.0840, "type": "mountain"},
    {"name": "Pù Luông", "admin1": "Thanh Hóa", "country": "Vietnam", "latitude": 20.4500, "longitude": 105.2500, "type": "mountain"},
    {"name": "Bà Nà Hills", "admin1": "Đà Nẵng", "country": "Vietnam", "latitude": 16.0000, "longitude": 108.0333, "type": "mountain"},
    {"name": "Eo Gió (Quy Nhơn)", "admin1": "Bình Định", "country": "Vietnam", "latitude": 13.7200, "longitude": 109.2100, "type": "beach"},
    {"name": "Đầm Thị Nại", "admin1": "Bình Định", "country": "Vietnam", "latitude": 13.7800, "longitude": 109.2400, "type": "beach"},
    {"name": "Gành Đá Đĩa", "admin1": "Phú Yên", "country": "Vietnam", "latitude": 13.0980, "longitude": 109.2950, "type": "heritage"},
    {"name": "Mũi Điện", "admin1": "Phú Yên", "country": "Vietnam", "latitude": 12.8950, "longitude": 109.4500, "type": "beach"},
    {"name": "Biển Hồ T'Nưng (Pleiku)", "admin1": "Gia Lai", "country": "Vietnam", "latitude": 14.0000, "longitude": 108.0000, "type": "mountain"},
    {"name": "Buôn Ma Thuột", "admin1": "Đắk Lắk", "country": "Vietnam", "latitude": 12.6667, "longitude": 108.0500, "type": "city"},
    {"name": "Yok Đôn", "admin1": "Đắk Lắk", "country": "Vietnam", "latitude": 12.8500, "longitude": 107.7000, "type": "mountain"},
    {"name": "Cát Bà", "admin1": "Hải Phòng", "country": "Vietnam", "latitude": 20.7238, "longitude": 107.0486, "type": "island"},
    {"name": "Bạch Mã", "admin1": "Thừa Thiên Huế", "country": "Vietnam", "latitude": 16.2000, "longitude": 107.8667, "type": "mountain"},
    {"name": "Phong Nha - Kẻ Bàng", "admin1": "Quảng Bình", "country": "Vietnam", "latitude": 17.5833, "longitude": 106.2833, "type": "heritage"},
    {"name": "Đồng Văn", "admin1": "Hà Giang", "country": "Vietnam", "latitude": 23.2667, "longitude": 105.3667, "type": "mountain"},
    {"name": "Tràng An", "admin1": "Ninh Bình", "country": "Vietnam", "latitude": 20.2533, "longitude": 105.9180, "type": "heritage"},
    {"name": "Chợ nổi Cái Răng", "admin1": "Cần Thơ", "country": "Vietnam", "latitude": 10.0333, "longitude": 105.7833, "type": "city"},
    {"name": "Angkor Wat", "admin1": "Siem Reap", "country": "Cambodia", "latitude": 13.4125, "longitude": 103.8670, "type": "heritage"},
    {"name": "Luang Prabang", "admin1": "Luang Prabang", "country": "Laos", "latitude": 19.8833, "longitude": 102.1333, "type": "heritage"},
]


def handle_api_famous_spots():
    """Return famous tourist attractions sorted by proximity to user location."""
    return FAMOUS_SPOTS


# ─── Geocoding ───

# Vietnamese diacritics → ASCII mapping
_VN_MAP = {
    'à':'a','á':'a','ả':'a','ã':'a','ạ':'a',
    'ă':'a','ằ':'a','ắ':'a','ẳ':'a','ẵ':'a','ặ':'a',
    'â':'a','ầ':'a','ấ':'a','ẩ':'a','ẫ':'a','ậ':'a',
    'è':'e','é':'e','ẻ':'e','ẽ':'e','ẹ':'e',
    'ê':'e','ề':'e','ế':'e','ể':'e','ễ':'e','ệ':'e',
    'ì':'i','í':'i','ỉ':'i','ĩ':'i','ị':'i',
    'ò':'o','ó':'o','ỏ':'o','õ':'o','ọ':'o',
    'ô':'o','ồ':'o','ố':'o','ổ':'o','ỗ':'o','ộ':'o',
    'ơ':'o','ờ':'o','ớ':'o','ở':'o','ỡ':'o','ợ':'o',
    'ù':'u','ú':'u','ủ':'u','ũ':'u','ụ':'u',
    'ư':'u','ừ':'u','ứ':'u','ử':'u','ữ':'u','ự':'u',
    'ỳ':'y','ý':'y','ỷ':'y','ỹ':'y','ỵ':'y',
    'đ':'d',
    'À':'A','Á':'A','Ả':'A','Ã':'A','Ạ':'A',
    'Ă':'A','Ằ':'A','Ắ':'A','Ẳ':'A','Ẵ':'A','Ặ':'A',
    'Â':'A','Ầ':'A','Ấ':'A','Ẩ':'A','Ẫ':'A','Ậ':'A',
    'È':'E','É':'E','Ẻ':'E','Ẽ':'E','Ẹ':'E',
    'Ê':'E','Ề':'E','Ế':'E','Ể':'E','Ễ':'E','Ệ':'E',
    'Ì':'I','Í':'I','Ỉ':'I','Ĩ':'I','Ị':'I',
    'Ò':'O','Ó':'O','Ỏ':'O','Õ':'O','Ọ':'O',
    'Ô':'O','Ồ':'O','Ố':'O','Ổ':'O','Ỗ':'O','Ộ':'O',
    'Ơ':'O','Ờ':'O','Ớ':'O','Ở':'O','Ỡ':'O','Ợ':'O',
    'Ù':'U','Ú':'U','Ủ':'U','Ũ':'U','Ụ':'U',
    'Ư':'U','Ừ':'U','Ứ':'U','Ử':'U','Ữ':'U','Ự':'U',
    'Ỳ':'Y','Ý':'Y','Ỷ':'Y','Ỹ':'Y','Ỵ':'Y',
    'Đ':'D',
}
def _strip_vn_accents(s):
    return ''.join(_VN_MAP.get(c, c) for c in s)

def handle_api_geocode_logic(path):
    """Geocode a location name to coordinates.
    Free providers first, Google Maps as paid fallback.
    Auto-strips Vietnamese diacritics for better API matching."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    query = qs.get("q", [""])[0]
    count = int(qs.get("count", ["8"])[0])
    
    if not query or len(query.strip()) < 2:
        return []
    
    # Strip Vietnamese accents if present — APIs don't understand them
    ascii_query = _strip_vn_accents(query)
    use_ascii = ascii_query != query
    
    google_key = os.environ.get("GOOGLE_MAPS_API_KEY", "")
    
    def _search_with(q):
        """Try all providers with a given query string (Google Maps first if API key present)."""
        # 1. Google Maps (Primary if key set)
        if google_key:
            try:
                url = f"https://maps.googleapis.com/maps/api/geocode/json?address={urllib.parse.quote(q)}&language=en&key={google_key}"
                ssl_ctx = ssl.create_default_context()
                req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
                with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
                    data = json.loads(resp.read())
                if data.get("status") == "OK":
                    results = []
                    for r in data.get("results", [])[:count]:
                        geo = r.get("geometry", {}).get("location", {})
                        comps = {}
                        for c in r.get("address_components", []):
                            for t in c.get("types", []):
                                comps[t] = c
                        # Prefer the actual island/landmark name for natural features;
                        # for a city Google has no natural_feature and this falls back
                        # to the locality/administrative name as before.
                        name_source = (
                            comps.get("natural_feature")
                            or comps.get("establishment")
                            or comps.get("point_of_interest")
                            or comps.get("locality")
                            or comps.get("administrative_area_level_2")
                            or comps.get("administrative_area_level_1")
                            or (r.get("address_components") or [{}])[0]
                        )
                        results.append({
                            "id": r.get("place_id", ""),
                            "name": name_source.get("long_name", q),
                            "country": (comps.get("country") or {}).get("long_name", ""),
                            "countryCode": (comps.get("country") or {}).get("short_name", "").upper(),
                            "admin1": (comps.get("administrative_area_level_1") or {}).get("long_name", ""),
                            "latitude": geo.get("lat"),
                            "longitude": geo.get("lng"),
                            "timezone": "auto",
                            "population": 0,
                            "elevation": 0,
                            "source": "google",
                        })
                    if results:
                        return results
            except Exception as e:
                print(f"Google geocoding failed: {e}")

        # 2. Open-Meteo (free fallback)
        try:
            url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(q)}&count={count}&language=en&format=json"
            ssl_ctx = ssl.create_default_context()
            req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0 (https://stargaze-app.fly.dev)"})
            with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as r:
                d = json.loads(r.read())
            if d.get("results"):
                return [{
                    "id": str(item.get("id", "")),
                    "name": item.get("name", ""),
                    "country": item.get("country", ""),
                    "countryCode": item.get("country_code", ""),
                    "admin1": item.get("admin1", ""),
                    "latitude": item.get("latitude"),
                    "longitude": item.get("longitude"),
                    "timezone": item.get("timezone", "auto"),
                    "population": item.get("population", 0),
                    "elevation": item.get("elevation", 0),
                    "source": "open-meteo",
                } for item in d["results"]]
        except Exception:
            pass
        
        # 3. Nominatim (fallback)
        try:
            url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(q)}&format=json&limit={count}&accept-language=en"
            ssl_ctx = ssl.create_default_context()
            req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
            with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as r:
                d = json.loads(r.read())
            if d:
                return [{
                    "id": str(item.get("place_id", "")),
                    "name": item.get("name", "") or (item.get("display_name", "").split(",")[0] if item.get("display_name") else q),
                    "country": (item.get("address", {}) or {}).get("country", ""),
                    "countryCode": ((item.get("address", {}) or {}).get("country_code", "")).upper(),
                    "admin1": (item.get("address", {}) or {}).get("state", "") or (item.get("address", {}) or {}).get("province", ""),
                    "latitude": float(item.get("lat", 0)),
                    "longitude": float(item.get("lon", 0)),
                    "timezone": "auto",
                    "population": 0,
                    "elevation": 0,
                    "source": "nominatim",
                } for item in d]
        except Exception:
            pass
        
        return []
    
    # APIs don't understand Vietnamese diacritics — always use ASCII
    search_query = ascii_query if use_ascii else query
    return _search_with(search_query)
    
def handle_api_reverse_geocode_logic(path):
    """Reverse geocode: lat/lon → place name.
    Free providers first, Google Maps as paid fallback."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    lat = float(qs.get("lat", ["0"])[0])
    lon = float(qs.get("lon", ["0"])[0])
    
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return {"name": "Unknown", "country": "", "countryCode": ""}
    
    google_key = os.environ.get("GOOGLE_MAPS_API_KEY", "")
    
    # ── Primary Provider: Google Maps (if API key set) ──
    if google_key:
        try:
            url = f"https://maps.googleapis.com/maps/api/geocode/json?latlng={lat},{lon}&language=en&key={google_key}"
            ssl_ctx = ssl.create_default_context()
            req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
            with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
                data = json.loads(resp.read())
            
            if data.get("status") == "OK" and data.get("results"):
                r = data["results"][0]
                comps = {}
                for c in r.get("address_components", []):
                    for t in c.get("types", []):
                        comps[t] = c
                name = (
                    (comps.get("locality") or {}).get("long_name") or
                    (comps.get("administrative_area_level_2") or {}).get("long_name") or
                    (comps.get("administrative_area_level_1") or {}).get("long_name") or
                    "Selected Location"
                )
                return {
                    "name": name,
                    "country": (comps.get("country") or {}).get("long_name", ""),
                    "countryCode": (comps.get("country") or {}).get("short_name", "").upper(),
                    "source": "google",
                }
        except Exception as e:
            print(f"Google reverse geocode failed: {e}")

    # ── Free Fallback: Nominatim ──
    try:
        url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lon}&zoom=10&accept-language=en"
        ssl_ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            data = json.loads(resp.read())
        
        if data and data.get("address"):
            addr = data["address"]
            name = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county") or addr.get("state") or "Selected Location"
            return {
                "name": name,
                "country": addr.get("country", ""),
                "countryCode": (addr.get("country_code", "")).upper(),
                "source": "nominatim",
            }
    except Exception as e:
        print(f"Nominatim reverse geocode failed: {e}")
    
    return {"name": "Unknown", "country": "", "countryCode": ""}

def handle_api_tide_curve(path):
    """Return the full tide curve (15-min intervals) for chart rendering."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    lat = float(qs.get("lat", ["0"])[0])
    lon = float(qs.get("lon", ["0"])[0])
    days = int(qs.get("days", ["3"])[0])
    station_override = qs.get("station", [None])[0]
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid coordinates")
    days = max(1, min(days, 7))

    qlat, qlon, station_name, distance, regime, max_range = _resolve_tide_location(
        lat, lon, station_override
    )

    # Primary (when a key is set): TidesAtlas station/FES2022 predictions.
    ta, ta_at_spot = _tidesatlas_for(lat, lon, qlat, qlon, distance, station_override)
    if ta:
        payload = {
            "points": _cosine_curve([(t.timestamp(), h) for t, h, _ in ta["extremes"]], days),
        }
        payload.update(_tidesatlas_meta(ta, ta_at_spot, lat, lon, station_name, distance))
        return payload

    # Next: Open-Meteo hourly sea level -> smooth 15-minute curve.
    series, at_spot = _openmeteo_series_for(lat, lon, qlat, qlon, distance, station_override)
    if series:
        datum = _tide_datum(series, max_range)
        now = dt_mod.datetime.now(dt_mod.timezone.utc)
        points = []
        step_h = 0.25
        for i in range(int(days * 24 / step_h) + 1):
            point_time = now + dt_mod.timedelta(hours=i * step_h)
            height = _interp_hourly_tide(series, point_time) - datum
            points.append(
                {
                    "time": point_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "height": round(height, 3),
                }
            )
        return {
            "points": points,
            "source": "open-meteo",
            "stationName": None if at_spot else station_name,
            "atSpot": at_spot,
        }

    # Fallback: tides scraped from tide-forecast.com / cau-ca.com
    tides, scraped_name, scraped_distance, source = _get_real_tide_data(
        qlat, qlon, station_name or station_override
    )
    if not tides:
        est = _harmonic_series(qlat, qlon, regime, max_range)
        if not est:
            return {"points": [], "source": "none"}
        now = dt_mod.datetime.now(dt_mod.timezone.utc)
        series, _ = est
        points = []
        for i in range(int(days * 24 / 0.25) + 1):
            point_time = now + dt_mod.timedelta(hours=i * 0.25)
            points.append(
                {
                    "time": point_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "height": round(_interp_hourly_tide(series, point_time), 3),
                }
            )
        return {"points": points, "source": "harmonic (estimated)", "stationName": station_name}

    # Smooth (cosine) interpolation between known extremes. The old linear
    # interpolation produced a triangular wave and disagreed with the table.
    extremes = [
        (dt_mod.datetime.fromisoformat(t["time"].replace("Z", "+00:00")).timestamp(), t["height"])
        for t in tides
    ]
    points = _cosine_curve(extremes, days)
    return {"points": points, "source": source or "none", "stationName": scraped_name}


def handle_api_nearby_logic(path):
    query_components = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    lat = float(query_components.get("lat", ["0"])[0])
    lon = float(query_components.get("lon", ["0"])[0])
    radius_km = float(query_components.get("radius", ["100"])[0])
    country_filter = query_components.get("country", [None])[0]

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    places = [
        {
            "id": "current",
            "name": "Current Search Location",
            "latitude": lat,
            "longitude": lon,
            "distance": 0,
        }
    ]

    # Run GeoNames (fast, offline) and Overpass (slow, network) in parallel
    overpass_radius = min(radius_km, 500)
    overpass_places = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        geo_future = None
        if geonames_cities:
            geo_future = executor.submit(search_offline_cities, lat, lon, radius_km, country_filter)
        # Resolve country code for Overpass filter
        op_cc = None
        if country_filter:
            cf_s = country_filter.strip()
            op_cc = cf_s.upper() if len(cf_s) == 2 else _COUNTRY_NAME_TO_CODE.get(cf_s.lower())
        op_future = executor.submit(search_overpass, lat, lon, overpass_radius, ssl_ctx, op_cc)

        if geo_future:
            try:
                places.extend(geo_future.result())
            except Exception as e:
                print(f"GeoNames search error: {e}")

        try:
            overpass_places = op_future.result()
        except Exception as e:
            print(f"Overpass API error (non-fatal, using offline data): {e}")

    # Deduplicate Overpass results against GeoNames
    existing_names = {p["name"].lower() for p in places}
    for op in overpass_places:
        if op["name"].lower() not in existing_names:
            places.append(op)
            existing_names.add(op["name"].lower())

    # Only use directional fallback if we truly have nothing
    if len(places) <= 3:
        places.extend(fallback_remote_area(lat, lon, radius_km))

    # Dark-sky grid is skipped here — too slow (110 sequential Bortle API calls).
    # The frontend already scores every place individually with Bortle analysis.
    # Uncomment if you want grid-based dark sky suggestions at the cost of 2-3 min.
    # places.extend(search_dark_sky_grid(lat, lon, min(radius_km, 300), country_filter))

    # Add famous spots within radius (prioritized first)
    existing_names = {p["name"].lower() for p in places}
    for spot in FAMOUS_SPOTS:
        d = haversine(lat, lon, spot["latitude"], spot["longitude"])
        if d <= radius_km and spot["name"].lower() not in existing_names:
            places.append({
                "id": "famous_" + str(len(places)),
                "name": spot["name"],
                "admin1": spot.get("admin1", ""),
                "country": spot.get("country", ""),
                "latitude": spot["latitude"],
                "longitude": spot["longitude"],
                "distance": round(d),
                "type": spot.get("type", ""),
                "famous": True,
            })
            existing_names.add(spot["name"].lower())

    places.sort(key=lambda x: (not x.get("famous", False), x["distance"]))
    return places


def handle_test_notification():
    email_addr = None
    email_pass = None
    if os.path.exists("settings.json"):
        with open("settings.json", "r") as f:
            settings = json.load(f)
            email_addr = settings.get("email")
            email_pass = settings.get("password")

    if not email_addr or not email_pass:
        raise Exception(
            "Email settings missing. Configure Email Address and App Password in Settings."
        )

    msg = "Score: 92/100 🌌 | Cloud: 5%, Vis: 24km, Hum: 38%, Dew: 12°C"
    subject = "⭐ StarGaze Alert for Mount Everest"
    print(f"TRIGGERING NOTIFICATION: {msg}")
    send_email_alert(email_addr, email_pass, subject, msg)


# ─── Tide Prediction ───
# Primary: Open-Meteo Marine sea-level model (see _fetch_openmeteo_tide).
# Fallbacks: tide-forecast.com, cau-ca.com, then a labelled harmonic estimate.

import re
import time as time_mod

# cau-ca.com station URLs (secondary fallback source)
CAUCA_STATIONS = {
    "Hòn Dấu (Hải Phòng)": "https://cau-ca.com/vn/hai-phong/hon-dau/forecast/tides",
    "Đà Nẵng (Tiên Sa)": "https://cau-ca.com/vn/da-nang/da-nang/forecast/tides",
    "Nha Trang": "https://cau-ca.com/vn/khanh-hoa/nha-trang/forecast/tides",
    "Cam Ranh": "https://cau-ca.com/vn/khanh-hoa/cam-ranh-bay/forecast/tides",
    "Vũng Tàu": "https://cau-ca.com/vn/ba-ria-vung-tau/vung-tau/forecast/tides",
    "Phan Thiết (Mũi Né)": "https://cau-ca.com/vn/binh-thuan/phan-thiet/forecast/tides",
    "Quy Nhơn": "https://cau-ca.com/vn/binh-dinh/quy-nhon/forecast/tides",
    "Phú Quốc (Dương Đông)": "https://cau-ca.com/vn/kien-giang/phu-quoc/forecast/tides",
    "Côn Đảo": "https://cau-ca.com/vn/ba-ria-vung-tau/con-dao/forecast/tides",
}

# tide-forecast.com station URLs (fallback)
TF_STATIONS = {
    "Hòn Dấu (Hải Phòng)": {"url": "/locations/Haiphong-Vietnam/tides/latest", "lat": 20.67, "lon": 106.80},
    "Đà Nẵng (Tiên Sa)":  {"url": "/locations/Da-Nang-Vietnam/tides/latest",   "lat": 16.12, "lon": 108.22},
    "Cam Ranh":            {"url": "/locations/Cam-Ranh-Vietnam/tides/latest",  "lat": 11.90, "lon": 109.15},
    "Vũng Tàu":            {"url": "/locations/Vung-Tau-Vietnam/tides/latest",  "lat": 10.35, "lon": 107.08},
}

# Vietnamese stations for UI dropdown (all coastal reference points).
# Keep this list in sync with VN_TIDE_STATIONS in src/core/tide-service.js —
# the frontend uses the names as the `station` query parameter.
VN_TIDE_STATIONS = [
    {"name": "Hòn Dấu (Hải Phòng)", "lat": 20.67, "lon": 106.80, "regime": "diurnal", "maxRange": 3.8},
    {"name": "Hòn Gai (Hạ Long)", "lat": 20.95, "lon": 107.08, "regime": "diurnal", "maxRange": 4.2},
    {"name": "Cửa Ông", "lat": 21.03, "lon": 107.36, "regime": "diurnal", "maxRange": 4.0},
    {"name": "Bạch Long Vĩ", "lat": 20.13, "lon": 107.73, "regime": "diurnal", "maxRange": 3.5},
    {"name": "Sầm Sơn (Thanh Hóa)", "lat": 19.74, "lon": 105.90, "regime": "diurnal", "maxRange": 3.2},
    {"name": "Cửa Hội (Vinh)", "lat": 18.75, "lon": 105.73, "regime": "diurnal", "maxRange": 2.8},
    {"name": "Đà Nẵng (Tiên Sa)", "lat": 16.12, "lon": 108.22, "regime": "mixed", "maxRange": 1.8},
    {"name": "Thuận An (Huế)", "lat": 16.55, "lon": 107.63, "regime": "mixed", "maxRange": 1.5},
    {"name": "Quy Nhơn", "lat": 13.77, "lon": 109.25, "regime": "mixed", "maxRange": 2.0},
    {"name": "Nha Trang", "lat": 12.25, "lon": 109.20, "regime": "mixed", "maxRange": 2.2},
    {"name": "Hòn Đỏ (Nha Trang)", "lat": 12.2666, "lon": 109.2085, "regime": "mixed", "maxRange": 2.2},
    {"name": "Cam Ranh", "lat": 11.90, "lon": 109.15, "regime": "mixed", "maxRange": 2.0},
    {"name": "Phan Thiết (Mũi Né)", "lat": 10.93, "lon": 108.10, "regime": "semidiurnal", "maxRange": 2.4},
    {"name": "Vũng Tàu", "lat": 10.35, "lon": 107.08, "regime": "semidiurnal", "maxRange": 3.8},
    {"name": "Côn Đảo", "lat": 8.69, "lon": 106.61, "regime": "semidiurnal", "maxRange": 3.0},
    {"name": "Cần Giờ (TP.HCM)", "lat": 10.42, "lon": 106.88, "regime": "semidiurnal", "maxRange": 3.5},
    {"name": "Phú Quốc (Dương Đông)", "lat": 10.22, "lon": 103.97, "regime": "mixed", "maxRange": 0.8},
    {"name": "Hà Tiên", "lat": 10.38, "lon": 104.48, "regime": "mixed", "maxRange": 0.7},
    {"name": "Rạch Giá", "lat": 10.02, "lon": 105.08, "regime": "mixed", "maxRange": 0.8},
    {"name": "Cà Mau (Năm Căn)", "lat": 8.77, "lon": 105.02, "regime": "mixed", "maxRange": 1.2},
]

# Cache for scraped tide data: {url: (timestamp, tides_list)}
_tf_cache = BoundedCache(64)

# ─── Primary tide source: Open-Meteo Marine (Copernicus sea-level model) ───
# Hourly `sea_level_height_msl` gives a real, globally gridded tidal signal
# (no API key). It replaces both the unreliable scraping of tide tables and the
# fake "harmonic" estimate that used to power /api/tide.
OM_MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
_om_tide_cache = BoundedCache(256)  # {(lat, lon): (fetched_at_epoch, [(utc_datetime, height_msl), ...])}
_om_tide_ttl = 1800  # 30 min

# Deduplicate concurrent fetches of the same tide point. A page load fetches
# /api/tide and /api/tide-curve at the same time; without this both threads
# miss the cache and call the upstream API twice (wasting a TidesAtlas credit
# and doubling latency).
_tide_inflight = {}
_tide_inflight_lock = threading.Lock()


def _dedupe_inflight(key, loader):
    """Run `loader` once per key; concurrent callers share its result."""
    with _tide_inflight_lock:
        future = _tide_inflight.get(key)
        owner = future is None
        if owner:
            future = concurrent.futures.Future()
            _tide_inflight[key] = future
    if not owner:
        return future.result()
    try:
        result = loader()
    except Exception as exc:
        future.set_exception(exc)
        raise
    else:
        future.set_result(result)
        return result
    finally:
        with _tide_inflight_lock:
            if _tide_inflight.get(key) is future:
                _tide_inflight.pop(key, None)


def _get_vn_station_by_name(name):
    """Find a Vietnamese tide station by exact or partial name."""
    if not name:
        return None
    for st in VN_TIDE_STATIONS:
        if st["name"] == name:
            return st
    for st in VN_TIDE_STATIONS:
        if st["name"].startswith(name) or name in st["name"]:
            return st
    return None


def _get_nearest_vn_station(lat, lon, max_km=300):
    best = None
    best_dist = float("inf")
    for st in VN_TIDE_STATIONS:
        d = haversine(lat, lon, st["lat"], st["lon"])
        if d < best_dist:
            best_dist = d
            best = st
    if best is not None and best_dist <= max_km:
        return best, best_dist
    return None, best_dist


def _resolve_tide_location(lat, lon, station_override=None):
    """Resolve the tide query point.

    Returns (query_lat, query_lon, station_name, distance_km, regime, maxRange).
    The sea-level model is evaluated at the coast (named or nearest station),
    not at an arbitrary inland user location.
    """
    station = _get_vn_station_by_name(station_override)
    if station is None and not station_override:
        station, _ = _get_nearest_vn_station(lat, lon, 300)
    if station is not None:
        distance = round(haversine(lat, lon, station["lat"], station["lon"]))
        return (
            station["lat"],
            station["lon"],
            station["name"],
            distance,
            station["regime"],
            station["maxRange"],
        )
    return lat, lon, None, None, None, None


def _fetch_openmeteo_tide(lat, lon):
    """Fetch and cache hourly sea-level heights (meters, MSL) from Open-Meteo.

    Returns [(datetime_utc, height), ...] or None.
    """
    key = (round(lat, 3), round(lon, 3))
    now_ts = time_mod.time()
    cached = _om_tide_cache.get(key)
    if cached and now_ts - cached[0] < _om_tide_ttl:
        return cached[1]

    def load():
        now = time_mod.time()
        hit = _om_tide_cache.get(key)
        if hit and now - hit[0] < _om_tide_ttl:
            return hit[1]

        params = urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "hourly": "sea_level_height_msl",
                "forecast_days": "8",
                "past_days": "1",
                "timezone": "GMT",
            }
        )
        url = f"{OM_MARINE_URL}?{params}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0 (stargaze-app.fly.dev)"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
        except Exception as e:
            print(f"Open-Meteo tide fetch failed ({lat:.3f}, {lon:.3f}): {e}")
            return None

        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        heights = hourly.get("sea_level_height_msl") or []
        series = []
        for ts, h in zip(times, heights):
            if h is None:
                continue
            try:
                t = dt_mod.datetime.fromisoformat(ts).replace(tzinfo=dt_mod.timezone.utc)
            except ValueError:
                continue
            series.append((t, float(h)))

        if len(series) < 24:
            return None
        _om_tide_cache[key] = (now, series)
        return series

    return _dedupe_inflight(("openmeteo", key), load)


# A place closer than this to a reference station is treated as coastal, and the
# sea-level model is read at the place itself rather than at the station.
_AT_SPOT_MAX_KM = 60


def _openmeteo_series_for(lat, lon, qlat, qlon, distance, station_override=None):
    """Sea-level series for a request: at the chosen spot when it is on the
    coast, otherwise at the reference station. Returns (series, at_spot).

    Places such as Hòn Đỏ (Ninh Thuận) have no station of their own; they used
    to get the curve of the nearest station (Cam Ranh), tens of km away. The
    model is global, so the spot itself is tried first; a land cell returns no
    data and the station is used instead."""
    if not station_override and distance is not None and 0 < distance <= _AT_SPOT_MAX_KM:
        series = _fetch_openmeteo_tide(lat, lon)
        if series:
            return series, True
    return _fetch_openmeteo_tide(qlat, qlon), False


def _tide_datum(series, max_range=None):
    """Reference level that heights are measured from (an approximate chart datum).

    The lowest level of the fetched window moves as the window slides between
    spring and neap tides, so the same tide used to be shown with a different
    height from one day to the next. With a known station we use a fixed level
    instead: mean sea level minus half the station's spring range (roughly the
    lowest spring low water). The window minimum is kept only as a floor so
    heights do not go below zero, and for places without a station."""
    lowest = min(h for _, h in series)
    if not max_range:
        return lowest
    mean = sum(h for _, h in series) / len(series)
    return min(mean - max_range / 2.0, lowest)


def _interp_hourly_tide(series, target_dt):
    """Smoothly interpolate an hourly (time, height) series at target_dt."""
    if not series:
        return 0.0
    if target_dt <= series[0][0]:
        return series[0][1]
    if target_dt >= series[-1][0]:
        return series[-1][1]

    times = [s[0] for s in series]
    lo, hi = 0, len(times) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if times[mid] <= target_dt:
            lo = mid
        else:
            hi = mid

    t1, y1 = series[lo]
    t2, y2 = series[hi]
    span = (t2 - t1).total_seconds()
    if span <= 0:
        return y1
    u = (target_dt - t1).total_seconds() / span

    # Fall back to linear interpolation across data gaps.
    if span > 4500:
        return y1 + (y2 - y1) * u

    y0 = series[lo - 1][1] if lo > 0 else y1
    y3 = series[hi + 1][1] if hi + 1 < len(series) else y2
    return 0.5 * (
        2 * y1
        + (-y0 + y2) * u
        + (2 * y0 - 5 * y1 + 4 * y2 - y3) * u * u
        + (-y0 + 3 * y1 - 3 * y2 + y3) * u * u * u
    )


def _refine_extremum(p0, p1, p2):
    """Parabolic interpolation through three hourly samples -> (time, height)."""
    t0, y0 = p0
    t1, y1 = p1
    t2, y2 = p2
    dt0 = (t1 - t0).total_seconds()
    dt2 = (t2 - t1).total_seconds()
    if dt0 <= 0 or dt2 <= 0:
        return t1, y1
    s1 = (y1 - y0) / dt0
    s2 = (y2 - y1) / dt2
    a = (s2 - s1) / (dt0 + dt2)
    if a == 0:
        return t1, y1
    b = s2 - a * dt2
    x = -b / (2 * a)
    if x < -dt0 or x > dt2:
        return t1, y1
    h = y1 + b * x + a * x * x
    if abs(h - y1) > 0.5:  # unphysical parabola, keep the hourly sample
        return t1, y1
    return t1 + dt_mod.timedelta(seconds=x), h


def _hourly_extrema(series):
    """Detect all local highs/lows in an hourly tide series."""
    if len(series) < 3:
        return []

    # Merge flat runs so a turning point is the centre of the plateau.
    compressed = []
    i = 0
    n = len(series)
    while i < n:
        j = i
        while j + 1 < n and series[j + 1][1] == series[i][1]:
            j += 1
        mid = series[i][0] + (series[j][0] - series[i][0]) / 2
        compressed.append((mid, series[i][1]))
        i = j + 1

    extrema = []
    for k in range(1, len(compressed) - 1):
        prev_h = compressed[k - 1][1]
        cur_h = compressed[k][1]
        next_h = compressed[k + 1][1]
        if cur_h > prev_h and cur_h > next_h:
            kind = "high"
        elif cur_h < prev_h and cur_h < next_h:
            kind = "low"
        else:
            continue
        t, h = _refine_extremum(compressed[k - 1], compressed[k], compressed[k + 1])
        extrema.append((t, h, kind))
    return extrema


def _significant_extrema(extrema, min_amplitude=0.01):
    """Drop sub-centimetre model noise and keep alternating high/low events."""
    result = []
    for t, h, kind in extrema:
        if not result:
            result.append((t, h, kind))
            continue
        _, prev_h, prev_kind = result[-1]
        if kind != prev_kind:
            if abs(h - prev_h) < min_amplitude:
                continue
            result.append((t, h, kind))
        else:
            # The previous opposite extreme was too small and got skipped;
            # keep the stronger of the two same-kind extremes.
            if (kind == "high" and h > prev_h) or (kind == "low" and h < prev_h):
                result[-1] = (t, h, kind)
    return result


def _openmeteo_tide_result(series, at_spot, days, station_name, distance, regime, max_range):
    """Build the /api/tide payload from the Open-Meteo marine model."""
    if not series:
        return None
    datum = _tide_datum(series, max_range)
    extrema = _significant_extrema(_hourly_extrema(series))
    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    start = now - dt_mod.timedelta(hours=12)
    end = now + dt_mod.timedelta(hours=days * 24)
    tides = []
    for t, h, kind in extrema:
        if t < start or t > end:
            continue
        tides.append(
            {
                "time": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "height": round(h - datum, 2),
                "type": kind,
            }
        )
    if not tides:
        return None
    return {
        "tides": tides,
        "source": "open-meteo",
        # Read at the chosen spot: no borrowed station name or distance to show.
        "stationName": None if at_spot else station_name,
        "stationDistance": None if at_spot else distance,
        "atSpot": at_spot,
        "regime": regime,
        "maxRange": max_range,
        "usingConstants": False,
    }


# ── TidesAtlas (optional primary source) ─────────────────────────────────────
# Harmonic predictions from calibrated tide stations (TICON-4) within 50 km, or
# the FES2022 tide model at the exact point. Used first when TIDESATLAS_API_KEY
# is set; without a key the app behaves as before (Open-Meteo first).
# The free plan allows 25 requests a day, so results are cached per place and
# per day, and quota or key errors pause the source instead of retrying.
TIDESATLAS_URL = "https://tidesatlas.com/api/v1/tides"
_ta_cache = BoundedCache(256)  # {(lat, lon, start_date): (fetched_at, result or None)}
_ta_ttl = 12 * 3600
_ta_paused_until = 0.0


def _tidesatlas_key():
    return os.environ.get("TIDESATLAS_API_KEY", "").strip()


def _fetch_tidesatlas(lat, lon):
    """High/low tides from TidesAtlas for yesterday through the next 8 days.

    Returns {"extremes": [(utc_datetime, height_m, "high"|"low"), ...],
             "port": name or None, "portLat", "portLon", "dataSource"} or None.
    Heights are metres above Lowest Astronomical Tide (TidesAtlas default).
    """
    global _ta_paused_until
    api_key = _tidesatlas_key()
    if not api_key:
        return None
    now_ts = time_mod.time()
    if now_ts < _ta_paused_until:
        return None

    start = (dt_mod.datetime.now(dt_mod.timezone.utc) - dt_mod.timedelta(days=1)).date()
    cache_key = (round(lat, 3), round(lon, 3), start.isoformat())
    cached = _ta_cache.get(cache_key)
    if cached and now_ts - cached[0] < _ta_ttl:
        return cached[1]

    def load():
        global _ta_paused_until
        now = time_mod.time()
        if now < _ta_paused_until:
            return None
        hit = _ta_cache.get(cache_key)
        if hit and now - hit[0] < _ta_ttl:
            return hit[1]

        params = urllib.parse.urlencode(
            {"lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "date": start.isoformat(), "days": "9", "format": "json"}
        )
        req = urllib.request.Request(
            f"{TIDESATLAS_URL}?{params}",
            headers={"X-API-Key": api_key, "User-Agent": "StarGaze/1.0 (stargaze-app.fly.dev)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                # Daily quota or rate limit: pause until the server says, at least 10 min.
                try:
                    wait = int(e.headers.get("Retry-After") or 3600)
                except ValueError:
                    wait = 3600
                _ta_paused_until = now + max(600, min(wait, 24 * 3600))
            elif e.code in (401, 403):
                _ta_paused_until = now + 6 * 3600  # bad or expired key
            elif e.code in (404, 422):
                _ta_cache[cache_key] = (now, None)  # point on land / no data
            elif e.code >= 500 or e.code in (408, 425):
                _ta_paused_until = now + 300  # provider error: fall back briefly
            print(f"TidesAtlas tide fetch failed ({lat:.3f}, {lon:.3f}): HTTP {e.code}")
            return None
        except Exception as e:
            # Timeouts/DNS/connection errors: back off so every page load does
            # not wait 15 s for a source that is currently unreachable.
            _ta_paused_until = now + 300
            print(f"TidesAtlas tide fetch failed ({lat:.3f}, {lon:.3f}): {e}")
            return None

        extremes = []
        for item in data.get("extremes") or []:
            try:
                t = dt_mod.datetime.fromisoformat(str(item["datetime"]).replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=dt_mod.timezone.utc)
                kind = item.get("type")
                if kind not in ("high", "low"):
                    continue
                extremes.append((t.astimezone(dt_mod.timezone.utc), float(item["height_m"]), kind))
            except (KeyError, TypeError, ValueError):
                continue
        extremes.sort(key=lambda e: e[0])
        if len(extremes) < 2:
            _ta_cache[cache_key] = (now, None)
            return None

        port = data.get("port") if isinstance(data.get("port"), dict) else {}
        result = {
            "extremes": extremes,
            "port": port.get("name"),
            "portLat": port.get("lat"),
            "portLon": port.get("lon"),
            "dataSource": data.get("data_source"),
            "tideSource": data.get("tide_source"),
        }
        _ta_cache[cache_key] = (now, result)
        return result

    return _dedupe_inflight(("tidesatlas", cache_key), load)


def _tidesatlas_for(lat, lon, qlat, qlon, distance, station_override=None):
    """TidesAtlas data for a request, read at a coastal spot itself when it is
    near a station (like Open-Meteo), else at the reference station.
    Returns (result, at_spot)."""
    if not _tidesatlas_key():
        return None, False
    if not station_override and distance is not None and 0 < distance <= _AT_SPOT_MAX_KM:
        # ~5 km grid so nearby spots share one request of the daily quota.
        res = _fetch_tidesatlas(round(lat / 0.05) * 0.05, round(lon / 0.05) * 0.05)
        if res:
            return res, True
    return _fetch_tidesatlas(qlat, qlon), False


def _tidesatlas_meta(res, at_spot, lat, lon, station_name, distance):
    """Station fields for the payload. stationName stays one of our own stations
    (it drives the station picker); the provider's station goes in providerStation."""
    provider_distance = None
    if res.get("portLat") is not None and res.get("portLon") is not None:
        try:
            provider_distance = round(haversine(lat, lon, float(res["portLat"]), float(res["portLon"])))
        except (TypeError, ValueError):
            provider_distance = None
    return {
        "source": "tidesatlas",
        "dataSource": res.get("dataSource"),
        "tideSource": res.get("tideSource"),
        "providerStation": res.get("port"),
        "providerStationDistance": provider_distance,
        "stationName": None if at_spot else station_name,
        "stationDistance": None if at_spot else distance,
        "atSpot": at_spot,
    }


def _tidesatlas_tide_result(res, at_spot, lat, lon, days, station_name, distance, regime, max_range):
    """Build the /api/tide payload from TidesAtlas extremes."""
    if not res:
        return None
    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    start = now - dt_mod.timedelta(hours=12)
    end = now + dt_mod.timedelta(hours=days * 24)
    tides = [
        {"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "height": round(h, 2), "type": kind}
        for t, h, kind in res["extremes"]
        if start <= t <= end
    ]
    if not tides:
        return None
    payload = {"tides": tides, "regime": regime, "maxRange": max_range, "usingConstants": False}
    payload.update(_tidesatlas_meta(res, at_spot, lat, lon, station_name, distance))
    return payload


def _cosine_curve(extremes, days, step_h=0.25):
    """15-minute curve from (epoch_seconds, height) extremes, joined with
    half-cosines so it matches the high/low table exactly."""
    extremes = sorted(extremes, key=lambda e: e[0])

    def _height_at(target_ts):
        before = after = None
        for ts, h in extremes:
            if ts <= target_ts:
                before = (ts, h)
            if ts >= target_ts and after is None:
                after = (ts, h)
        if before and after:
            if before[0] == after[0]:
                return after[1]
            frac = (target_ts - before[0]) / (after[0] - before[0])
            frac = 0.5 - 0.5 * math.cos(math.pi * frac)
            return before[1] + (after[1] - before[1]) * frac
        if before:
            return before[1]
        if after:
            return after[1]
        return 0.0

    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    points = []
    for i in range(int(days * 24 / step_h) + 1):
        point_time = now + dt_mod.timedelta(hours=i * step_h)
        points.append(
            {
                "time": point_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "height": round(_height_at(point_time.timestamp()), 3),
            }
        )
    return points


def _get_tf_station(station_name=None):
    """Look up a tide-forecast station by name. Returns TF_STATIONS entry or None."""
    if not station_name:
        return None, None
    # Try exact match first, then partial match
    if station_name in TF_STATIONS:
        return station_name, TF_STATIONS[station_name]
    for name, info in TF_STATIONS.items():
        if name.startswith(station_name) or station_name in name:
            return name, info
    return None, None


def _get_nearest_tf_station(lat, lon):
    """Find nearest tide-forecast.com station for any coastal point."""
    best_name = None
    best_dist = float("inf")
    for name, info in TF_STATIONS.items():
        d = haversine(lat, lon, info["lat"], info["lon"])
        if d < best_dist:
            best_dist = d
            best_name = name
    if best_dist > 500:
        return None, None
    return best_name, round(best_dist)


def _scrape_tide_forecast(station_name):
    """Scrape 30-day tide predictions from tide-forecast.com.
    Returns list of {time, height, type} dicts on success, None on failure.
    Cached for 2 hours."""
    
    tf_name, tf_info = _get_tf_station(station_name)
    if not tf_info:
        print(f"Tide scrape: no TF station found for '{station_name}'")
        return None, None
    
    url = f"https://www.tide-forecast.com{tf_info['url']}"
    
    # Check cache
    now = dt_mod.datetime.utcnow()
    if url in _tf_cache:
        cache_time, cache_data = _tf_cache[url]
        if (now - cache_time).total_seconds() < 7200:  # 2h TTL
            return cache_data, tf_name
    
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'StarGaze/1.0 (stargaze-app.fly.dev)'})
        ssl_ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
            html = resp.read().decode()
        
        # tide-forecast.com renders one <tr> per tide:
        #   <td>High Tide</td><td><b> 2:39 AM</b><span>(Fri 18 December)</span></td>
        #   <td ...><b ...>1.12 m</b>...
        # The previous regex let "High Tide" span across rows, so the following
        # low tide was mislabeled as high. Parse each row on its own instead.
        month_names = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        year_match = re.search(
            r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+\d{1,2}\s+[A-Za-z]+\s+(\d{4})",
            html,
        )
        year = int(year_match.group(1)) if year_match else now.year

        row_pattern = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL)
        tides = []
        for row in row_pattern.findall(html):
            m_type = re.search(r">\s*(High|Low) Tide\s*<", row)
            m_time = re.search(r"<b>\s*(\d{1,2}):(\d{2})\s*(AM|PM)\s*</b>", row, re.IGNORECASE)
            m_date = re.search(r"\((\w{3})\s+(\d{1,2})\s+(\w+)\)", row)
            m_height = re.search(r">\s*([\d.]+)\s*m\s*<", row)
            if not (m_type and m_time and m_date and m_height):
                continue

            hour = int(m_time.group(1))
            minute = int(m_time.group(2))
            ampm = m_time.group(3).upper()
            if ampm == "PM" and hour != 12:
                hour += 12
            elif ampm == "AM" and hour == 12:
                hour = 0

            month = month_names.get(m_date.group(3)[:3].lower())
            if not month:
                continue
            local_time = dt_mod.datetime(year, month, int(m_date.group(2)), hour, minute)
            # Handle December entries on a January page (and vice versa).
            if local_time.month < now.month - 6:
                local_time = local_time.replace(year=year + 1)
            elif local_time.month > now.month + 6:
                local_time = local_time.replace(year=year - 1)

            # Page states "Time (+07)"; convert to UTC.
            utc_time = local_time - dt_mod.timedelta(hours=7)
            tides.append({
                "time": utc_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "height": float(m_height.group(1)),
                "type": "high" if m_type.group(1) == "High" else "low",
            })

        if not tides:
            print(f"Tide forecast: no rows parsed for {station_name}")
            return None, None

        tides.sort(key=lambda t: t["time"])
        _tf_cache[url] = (now, tides)
        return tides, tf_name
        
    except Exception as e:
        print(f"Tide forecast scrape error ({station_name}): {e}")
        return None, None


def _scrape_cauca_tide(station_name):
    """Scrape 7-day tide predictions from cau-ca.com.
    Returns list of {time, height, type} dicts on success, None on failure."""
    
    url = CAUCA_STATIONS.get(station_name)
    if not url:
        # Try partial match
        for name, u in CAUCA_STATIONS.items():
            if name.startswith(station_name) or station_name in name:
                url = u
                station_name = name
                break
    if not url:
        return None, None

    # Check cache (1 hour)
    now = time_mod.time()
    if url in _tf_cache:
        cached_time, cached_data = _tf_cache[url]
        if now - cached_time < 3600:
            return cached_data, station_name

    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        html = urllib.request.urlopen(req, context=ctx, timeout=15).read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"Cau-ca scrape error ({station_name}): {e}")
        return None, None

    # Each day has a heading such as "257 Thứ bảy" (day of year + weekday)
    # followed by a table of rows: time (e.g. "5:18h"), height (e.g. "1.8 m").
    pattern = re.compile(r'(\d{1,2}):(\d{2})h\s*</td>\s*<td[^>]*>\s*([\d.]+)\s*m', re.IGNORECASE)
    rows = list(pattern.finditer(html))
    if not rows:
        print(f"Cau-ca: no tide data found for {station_name}")
        return None, None

    # Sunday is "Chủ nhật", not "Thứ ..."; the old pattern skipped it, so every
    # row after a Sunday was filed under the wrong day. Rows are now matched to
    # the nearest heading before them, so days with 3 or 4 tides (mixed
    # regime) no longer shift the following days either.
    headings = [
        (m.start(), int(m.group(1)))
        for m in re.finditer(r'(\d{1,3})\s+(?:Thứ\s+\w+|Chủ\s+nhật)', html, re.IGNORECASE)
        if 1 <= int(m.group(1)) <= 366
    ]

    now_dt = dt_mod.datetime.now()
    current_year = now_dt.year

    def _day_for(pos):
        doy = None
        for hpos, hdoy in headings:
            if hpos < pos:
                doy = hdoy
            else:
                break
        if doy is None:
            return dt_mod.datetime(now_dt.year, now_dt.month, now_dt.day)
        d = dt_mod.datetime(current_year, 1, 1) + dt_mod.timedelta(days=doy - 1)
        # Late December pages list early-January days: those belong to next year.
        if (now_dt - d).days > 180:
            d = dt_mod.datetime(current_year + 1, 1, 1) + dt_mod.timedelta(days=doy - 1)
        return d

    tides = []
    for m in rows:
        d = _day_for(m.start())
        local_time = dt_mod.datetime(d.year, d.month, d.day, int(m.group(1)), int(m.group(2)))
        utc_time = local_time - dt_mod.timedelta(hours=7)
        tides.append({"time": utc_time.strftime("%Y-%m-%dT%H:%M:%SZ"), "height": float(m.group(3))})
    tides.sort(key=lambda t: t["time"])

    # High or low by comparing with the neighbouring entries, instead of
    # assuming the table strictly alternates from its first row.
    for i, t in enumerate(tides):
        prev_h = tides[i - 1]["height"] if i > 0 else None
        next_h = tides[i + 1]["height"] if i + 1 < len(tides) else None
        neighbours = [h for h in (prev_h, next_h) if h is not None]
        t["type"] = "high" if neighbours and all(t["height"] >= h for h in neighbours) else "low"

    if tides:
        _tf_cache[url] = (now, tides)
        return tides, station_name

    return None, None


def _get_real_tide_data(lat, lon, station_override=None):
    """Scraped fallback tide data.
    Returns (tides_list, station_name, distance_km, source) or four Nones."""
    station_name = station_override
    distance = 0
    if not station_name:
        station_name, distance = _get_nearest_tf_station(lat, lon)
    if not station_name:
        return None, None, None, None

    # tide-forecast.com first: its HTML rows are parsed per-row and verified.
    tf_name, tf_info = _get_tf_station(station_name)
    if tf_info is None:
        tf_name, nearest_dist = _get_nearest_tf_station(lat, lon)
        if tf_name is not None and distance in (0, None):
            distance = nearest_dist
    if tf_name:
        tides, actual_name = _scrape_tide_forecast(tf_name)
        if tides:
            return tides, actual_name, distance, "tide-forecast.com"

    # cau-ca.com (Vietnamese tide tables) is blocked from some networks, so it
    # is only used after tide-forecast.com.
    cauca_name = station_override or station_name
    tides, actual_name = _scrape_cauca_tide(cauca_name)
    if tides:
        return tides, actual_name, distance, "cau-ca.com"

    return None, None, None, None


def handle_api_tide_logic(path):
    """Tide extremes: TidesAtlas (with a key), then the Open-Meteo Marine model, then scraped tables,
    then an explicitly-labelled harmonic estimate.
    Returns { tides: [...], source: ..., ... }
    """
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    lat = float(qs.get("lat", ["0"])[0])
    lon = float(qs.get("lon", ["0"])[0])
    days = int(qs.get("days", ["3"])[0])
    station_override = qs.get("station", [None])[0]

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid coordinates")
    days = max(1, min(days, 7))

    qlat, qlon, station_name, distance, regime, max_range = _resolve_tide_location(
        lat, lon, station_override
    )

    # 1) TidesAtlas (only when TIDESATLAS_API_KEY is set).
    ta, ta_at_spot = _tidesatlas_for(lat, lon, qlat, qlon, distance, station_override)
    result = _tidesatlas_tide_result(
        ta, ta_at_spot, lat, lon, days, station_name, distance, regime, max_range
    )
    if result:
        return result

    # 2) Open-Meteo Marine (Copernicus sea-level model) — real data.
    series, at_spot = _openmeteo_series_for(lat, lon, qlat, qlon, distance, station_override)
    result = _openmeteo_tide_result(
        series, at_spot, days, station_name, distance, regime, max_range
    )
    if result and result.get("tides"):
        return result

    # 3) Scraped tide tables (tide-forecast.com, then cau-ca.com).
    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    start = now - dt_mod.timedelta(hours=12)
    end = now + dt_mod.timedelta(hours=days * 24)
    scraped, actual_name, scraped_dist, source = _get_real_tide_data(
        qlat, qlon, station_name or station_override
    )
    if scraped:
        tides = []
        for t in scraped:
            try:
                ts = dt_mod.datetime.fromisoformat(t["time"].replace("Z", "+00:00"))
            except ValueError:
                continue
            if start <= ts <= end:
                tides.append(t)
        tides.sort(key=lambda x: x["time"])
        if tides:
            return {
                "tides": tides,
                "source": source,
                "stationName": actual_name or station_name,
                "stationDistance": scraped_dist if scraped_dist is not None else distance,
                "regime": regime,
                "maxRange": max_range,
                "usingConstants": False,
            }

    # 4) Last resort: simplified harmonic estimate (clearly labelled as such).
    resolved = {
        "name": station_name,
        "lat": qlat,
        "lon": qlon,
        "regime": regime,
        "maxRange": max_range,
        "stationDistance": distance,
    }
    result = _harmonic_fallback(qlat, qlon, days, station_override, resolved)
    if result and result.get("tides"):
        return result
    return {"tides": [], "source": "none"}


# Relative weight of the semidiurnal and diurnal parts of the equilibrium tide
# for each regime (Vietnam: diurnal in the Gulf of Tonkin, mixed in the centre
# and the Gulf of Thailand, semidiurnal around Vung Tau).
_REGIME_WEIGHTS = {
    "diurnal": (0.25, 1.6),
    "mixed": (0.8, 1.0),
    "semidiurnal": (1.0, 0.25),
}


def _equilibrium_tide(t, lon, w_semi, w_diur):
    """Unscaled equilibrium tide at UTC datetime t and longitude lon (degrees).

    Uses low-precision positions of the Moon and the Sun (errors of a degree or
    so), so the timing follows the real lunar day (high water ~50 min later each
    day), springs/neaps follow the Moon's phase and distance, and diurnal tides
    follow the Moon's declination."""
    d = (t - dt_mod.datetime(2000, 1, 1, 12, tzinfo=dt_mod.timezone.utc)).total_seconds() / 86400.0
    rad = math.radians
    eps = rad(23.439)
    # Moon (mean elements + main periodic terms)
    lm = 218.316 + 13.176396 * d
    mm = rad(134.963 + 13.064993 * d)
    fm = rad(93.272 + 13.229350 * d)
    lam_m = rad(lm + 6.289 * math.sin(mm))
    beta_m = rad(5.128 * math.sin(fm))
    # Sun
    ms = rad(357.529 + 0.98560028 * d)
    lam_s = rad(280.459 + 0.98564736 * d + 1.915 * math.sin(ms))

    def ra_dec(lam, beta):
        x = math.cos(beta) * math.cos(lam)
        y = math.cos(eps) * math.cos(beta) * math.sin(lam) - math.sin(eps) * math.sin(beta)
        z = math.sin(eps) * math.cos(beta) * math.sin(lam) + math.cos(eps) * math.sin(beta)
        return math.atan2(y, x), math.asin(z)

    gmst = rad((280.46061837 + 360.98564736629 * d) % 360.0)
    total = 0.0
    for lam, beta, weight in (
        (lam_m, beta_m, (1.0 + 0.0549 * math.cos(mm)) ** 3),
        (lam_s, 0.0, 0.46 * (1.0 + 0.0167 * math.cos(ms)) ** 3),
    ):
        ra, dec = ra_dec(lam, beta)
        hour_angle = gmst + rad(lon) - ra
        semi = math.cos(dec) ** 2 * math.cos(2 * hour_angle)
        diur = math.sin(2 * dec) * math.cos(hour_angle)
        total += weight * (w_semi * semi + w_diur * diur)
    return total


def _harmonic_series(lat, lon, regime=None, max_range=None, hours=24 * 9, step_h=0.5):
    """Estimated tide series [(utc_datetime, height_above_datum), ...] starting
    one day ago, plus the station dict used. Heights are scaled so the range over
    the coming month equals the station's spring range. Returns None when no
    tide station is close enough to borrow a regime and range from."""
    station = None
    if not regime or not max_range:
        station, _ = _get_nearest_vn_station(lat, lon, 300)
        if not station:
            return None
        regime, max_range = station["regime"], station["maxRange"]
    w_semi, w_diur = _REGIME_WEIGHTS.get(regime, _REGIME_WEIGHTS["mixed"])
    now = dt_mod.datetime.now(dt_mod.timezone.utc).replace(minute=0, second=0, microsecond=0)
    t0 = now - dt_mod.timedelta(hours=24)

    # Scale on a 30-day hourly window so spring tides reach max_range.
    month = [_equilibrium_tide(t0 + dt_mod.timedelta(hours=i), lon, w_semi, w_diur) for i in range(24 * 30)]
    lo, hi = min(month), max(month)
    if hi - lo <= 0:
        return None
    scale = max_range / (hi - lo)
    series = []
    for i in range(int(hours / step_h) + 1):
        t = t0 + dt_mod.timedelta(hours=i * step_h)
        series.append((t, (_equilibrium_tide(t, lon, w_semi, w_diur) - lo) * scale))
    return series, station


def _harmonic_fallback(lat, lon, days, station_override=None, resolved=None):
    """Estimated tide table, used only when every real source fails.

    Equilibrium tide from the Moon and Sun positions, shaped by the station's
    regime and spring range. It follows the lunar day, spring/neap and the
    Moon's declination, but it does not know each port's lag behind the Moon
    (often a few hours), so times are approximate and the result is labelled
    as estimated. The old model repeated the same times every day and jumped
    at local midnight."""
    regime = max_range = station = station_dist = None
    if resolved:
        regime = resolved.get("regime")
        max_range = resolved.get("maxRange")
        station = resolved
        station_dist = resolved.get("stationDistance")
    est = _harmonic_series(lat, lon, regime, max_range)
    if not est:
        return {"tides": [], "source": "none"}
    series, nearest = est
    if nearest:
        station = nearest
        station_dist = haversine(lat, lon, nearest["lat"], nearest["lon"])
        regime, max_range = nearest["regime"], nearest["maxRange"]

    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    start = now - dt_mod.timedelta(hours=12)
    end = now + dt_mod.timedelta(hours=days * 24)
    tides = []
    for t, h, kind in _significant_extrema(_hourly_extrema(series)):
        if start <= t <= end:
            tides.append({"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "height": round(h, 2), "type": kind})

    return {
        "tides": tides,
        "source": "harmonic (estimated)",
        "stationName": (station or {}).get("name") if isinstance(station, dict) else None,
        "stationDistance": round(station_dist) if station_dist is not None else None,
        "regime": regime,
        "maxRange": max_range,
        "usingConstants": False,
    }


def _get_tide_regime_info(lat, lon):
    """Get nearest VN station info for the tide search dropdown."""
    best = None
    best_dist = float("inf")
    for st in VN_TIDE_STATIONS:
        d = haversine(lat, lon, st["lat"], st["lon"])
        if d < best_dist:
            best_dist = d
            best = st
    if best and best_dist <= 300:
        return {"regime": best["regime"], "stationName": best["name"], "maxRange": best["maxRange"]}
    
    # Water proximity check
    oceans = [(-60,60,-180,-60), (-60,60,100,180), (-60,60,-60,20), (-40,30,20,100), (0,25,100,122)]
    for min_lat, max_lat, min_lon, max_lon in oceans:
        cl, cn = max(min_lat, min(lat, max_lat)), max(min_lon, min(lon, max_lon))
        if haversine(lat, lon, cl, cn) <= 100:
            return {"regime": "semidiurnal", "stationName": None, "maxRange": 1.5}
    return None


def handle_api_tide_search_logic(path):
    """Search coastal locations via Photon geocoder."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    query = qs.get("q", [""])[0]
    count = int(qs.get("count", ["8"])[0])

    if not query or len(query.strip()) < 2:
        return []

    ssl_ctx = ssl.create_default_context()
    try:
        # Fetch extra candidates then rank exact names first; Photon's raw
        # relevance otherwise lets unrelated places outrank "Hòn Đỏ".
        limit = min(count * 3, 30)
        url = f"https://photon.komoot.io/api/?q={urllib.parse.quote(query)}&limit={limit}"
        req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            data = json.loads(resp.read())

        results = []
        for f in data.get("features", []):
            p = f.get("properties", {})
            coords = f.get("geometry", {}).get("coordinates", [0, 0])
            lat, lon = coords[1], coords[0]
            regime_info = _get_tide_regime_info(lat, lon)

            results.append({
                "name": p.get("name", "Unknown"),
                "country": p.get("country", ""),
                "admin1": p.get("state", p.get("county", "")),
                "latitude": lat,
                "longitude": lon,
                "coastal": regime_info is not None,
                "regime": regime_info.get("regime") if regime_info else None,
                "stationName": regime_info.get("stationName") if regime_info else None,
                "maxRange": regime_info.get("maxRange") if regime_info else None,
            })

        query_norm = _strip_vn_accents(query.strip().lower())

        def relevance(r):
            name = _strip_vn_accents(str(r.get("name") or "").lower())
            if name == query_norm:
                match = 0
            elif name.startswith(query_norm):
                match = 1
            elif query_norm in name:
                match = 2
            else:
                match = 3
            country = str(r.get("country") or "").lower()
            vn_first = 0 if country in ("việt nam", "vietnam") else 1
            return (match, vn_first, not r["coastal"], name)

        results.sort(key=relevance)
        return results[:count]
    except Exception as e:
        print(f"Tide search error: {e}")
        return []


# ─── METAR Proxy (aviationweather.gov blocks CORS from browsers) ───
def handle_api_metar_proxy(path):
    """Proxy METAR requests through backend to avoid CORS blocking."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    station = qs.get("ids", ["VVTS"])[0]
    if not station or len(station) != 4 or not station.isalnum():
        raise ValueError("Invalid station ICAO code")
    url = f"https://aviationweather.gov/api/data/metar?ids={station}&format=json"
    req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
    ssl_ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
        return resp.read()


# ─── Weather API Proxies (keys stay server-side) ───

def _get_lat_lon_from_path(path):
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    lat = float(qs.get("lat", ["0"])[0])
    lon = float(qs.get("lon", ["0"])[0])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid coordinates")
    return lat, lon


def handle_api_weatherapi_current(path):
    """Proxy WeatherAPI.com current conditions. Set WEATHERAPI_KEY env var."""
    lat, lon = _get_lat_lon_from_path(path)
    key = os.environ.get("WEATHERAPI_KEY", "")
    if not key:
        return {"error": "WEATHERAPI_KEY not configured"}
    url = f"https://api.weatherapi.com/v1/current.json?key={key}&q={lat},{lon}&aqi=no"
    req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": f"WeatherAPI error ({e.code})", "status": e.code}
    except Exception as e:
        return {"error": f"WeatherAPI request failed: {str(e)}"}


def handle_api_weatherapi_forecast(path):
    """Proxy WeatherAPI.com 3-day forecast. Set WEATHERAPI_KEY env var."""
    lat, lon = _get_lat_lon_from_path(path)
    key = os.environ.get("WEATHERAPI_KEY", "")
    if not key:
        return {"error": "WEATHERAPI_KEY not configured"}
    url = f"https://api.weatherapi.com/v1/forecast.json?key={key}&q={lat},{lon}&days=3&aqi=no"
    req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": f"WeatherAPI error ({e.code})", "status": e.code}
    except Exception as e:
        return {"error": f"WeatherAPI request failed: {str(e)}"}


def handle_api_owm_current(path):
    """Proxy OpenWeatherMap current weather. Set OWM_KEY env var."""
    lat, lon = _get_lat_lon_from_path(path)
    key = os.environ.get("OWM_KEY", "")
    if not key:
        return {"error": "OWM_KEY not configured"}
    url = f"https://api.openweathermap.org/data/2.5/weather?lat={lat}&lon={lon}&units=metric&appid={key}"
    req = urllib.request.Request(url, headers={"User-Agent": "StarGaze/1.0"})
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": f"OpenWeatherMap error ({e.code})", "status": e.code}
    except Exception as e:
        return {"error": f"OpenWeatherMap request failed: {str(e)}"}


def handle_api_accuweather_current(path):
    """Proxy AccuWeather current conditions. Set ACCUWEATHER_KEY env var."""
    lat, lon = _get_lat_lon_from_path(path)
    key = os.environ.get("ACCUWEATHER_KEY", "")
    if not key:
        return {"error": "ACCUWEATHER_KEY not configured"}
    ssl_ctx = ssl.create_default_context()
    try:
        # Step 1: location key
        loc_url = f"https://dataservice.accuweather.com/locations/v1/cities/geoposition/search?apikey={key}&q={lat},{lon}"
        req = urllib.request.Request(loc_url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            loc = json.loads(resp.read())
        if not loc or not isinstance(loc, dict) or not loc.get("Key"):
            return {"error": "Location not found"}
        # Step 2: current conditions
        cur_url = f"https://dataservice.accuweather.com/currentconditions/v1/{loc['Key']}?apikey={key}&details=true"
        req = urllib.request.Request(cur_url, headers={"User-Agent": "StarGaze/1.0"})
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            data = json.loads(resp.read())
        if not data or not isinstance(data, list):
            return {"error": "No data"}
        return data[0]
    except urllib.error.HTTPError as e:
        return {"error": f"AccuWeather API error ({e.code})", "status": e.code}
    except Exception as e:
        return {"error": f"AccuWeather request failed: {str(e)}"}


def _windy_normalize(data):
    """Windy's point-forecast v2 models expose cloud layers (lclouds/mclouds/hclouds)
    but NOT a total-cloud parameter. Synthesize `clouds-surface` from the layers so
    the client can keep using one field.

    Uses the standard random-overlap combination:
        total = 1 - (1 - low)(1 - mid)(1 - high)
    """
    if not isinstance(data, dict) or "error" in data:
        return data
    if "clouds-surface" in data:
        return data

    lows = data.get("lclouds-surface")
    mids = data.get("mclouds-surface")
    highs = data.get("hclouds-surface")
    if not (lows or mids or highs):
        return data

    n = len(data.get("ts", []))

    def _at(arr, i):
        if not arr or i >= len(arr) or arr[i] is None:
            return 0.0
        return max(0.0, min(100.0, float(arr[i])))

    total = []
    for i in range(n):
        l, m, h = _at(lows, i), _at(mids, i), _at(highs, i)
        combined = 100.0 * (1 - (1 - l / 100.0) * (1 - m / 100.0) * (1 - h / 100.0))
        total.append(int(round(combined)))
    data["clouds-surface"] = total

    # Wind: the API returns u/v components (m/s), not a scalar speed.
    us = data.get("wind_u-surface")
    vs = data.get("wind_v-surface")
    if (us or vs) and "wind-surface" not in data:
        wind = []
        for i in range(n):
            u = us[i] if us and i < len(us) and us[i] is not None else 0.0
            v = vs[i] if vs and i < len(vs) and vs[i] is not None else 0.0
            wind.append(math.hypot(u, v))
        data["wind-surface"] = wind

    # Precipitation: API returns metres accumulated over the past 3h -> mm.
    p = data.get("past3hprecip-surface")
    if p and "precip-surface" not in data:
        data["precip-surface"] = [None if x is None else round(float(x) * 1000.0, 2) for x in p]
    cp = data.get("past3hconvprecip-surface")
    if cp and "convPrecip-surface" not in data:
        data["convPrecip-surface"] = [None if x is None else round(float(x) * 1000.0, 2) for x in cp]

    return data


def handle_api_windy_forecast(path):
    """Proxy Windy.com Point Forecast API (ICON/GFS). Set WINDY_KEY env var.

    NOTE: Windy's Point Forecast v2 does NOT offer ECMWF and does NOT accept the
    parameters 'clouds' or 'cclouds'. The allowed model list is
    icon/gfs/iconEu/arome/... — requesting 'ecmwf' returns HTTP 400.
    """
    lat, lon = _get_lat_lon_from_path(path)
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    model = qs.get("model", [os.environ.get("WINDY_MODEL", "icon")])[0]

    key = os.environ.get("WINDY_KEY", "") or os.environ.get("WINDY_API_KEY", "")
    if not key:
        return {"error": "WINDY_KEY not configured"}

    url = "https://api.windy.com/api/point-forecast/v2"
    payload = {
        "lat": lat,
        "lon": lon,
        "model": model,
        # Only parameters accepted by the global ICON/GFS models.
        "parameters": [
            "temp", "dewpoint", "rh", "wind", "windGust",
            "precip", "convPrecip", "lclouds", "mclouds", "hclouds",
        ],
        "levels": ["surface"],
        "key": key,
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=req_data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "StarGaze/1.0",
        },
    )
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=12, context=ssl_ctx) as resp:
            return _windy_normalize(json.loads(resp.read().decode("utf-8")))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            pass
        return {"error": f"Windy API error ({e.code}): {err_body}", "status": e.code}
    except Exception as e:
        return {"error": f"Windy request failed: {str(e)}"}


def handle_api_windy_current(path):
    """Get current conditions snapshot from Windy Point Forecast including low/mid/high cloud layers."""
    data = handle_api_windy_forecast(path)
    if not data or "error" in data:
        return data

    ts_list = data.get("ts", [])
    if not ts_list:
        return {"error": "No time series in Windy response"}

    now_ms = time.time() * 1000
    best_idx = 0
    best_diff = float("inf")
    for i, ts in enumerate(ts_list):
        diff = abs(ts - now_ms)
        if diff < best_diff:
            best_diff = diff
            best_idx = i

    def _get(key):
        arr = data.get(key, [])
        return arr[best_idx] if best_idx < len(arr) else None

    raw_temp = _get("temp-surface")
    raw_wind = _get("wind-surface")
    raw_rh = _get("rh-surface")
    raw_dew = _get("dewpoint-surface")
    raw_clouds = _get("clouds-surface")
    raw_lclouds = _get("lclouds-surface")
    raw_mclouds = _get("mclouds-surface")
    raw_hclouds = _get("hclouds-surface")
    raw_precip = _get("precip-surface")
    raw_conv_precip = _get("convPrecip-surface")
    temp_c = round(raw_temp - 273.15, 1) if raw_temp is not None else None
    wind_kph = round(raw_wind * 3.6) if raw_wind is not None else None
    dew_c = round(raw_dew - 273.15, 1) if raw_dew is not None else None

    # `clouds-surface` is synthesized by _windy_normalize from the layers, but
    # compute it here too as a fallback in case this handler is called directly.
    cloud_cover = raw_clouds
    if cloud_cover is None and (raw_lclouds is not None or raw_mclouds is not None or raw_hclouds is not None):
        layers = [(x or 0.0) for x in (raw_lclouds, raw_mclouds, raw_hclouds)]
        cloud_cover = 100.0 * (1 - (1 - layers[0] / 100.0) * (1 - layers[1] / 100.0) * (1 - layers[2] / 100.0))

    return {
        "cloudCover": int(round(cloud_cover)) if cloud_cover is not None else None,
        "cloudCoverLow": int(round(raw_lclouds)) if raw_lclouds is not None else None,
        "cloudCoverMid": int(round(raw_mclouds)) if raw_mclouds is not None else None,
        "cloudCoverHigh": int(round(raw_hclouds)) if raw_hclouds is not None else None,
        "convectivePrecip": round(float(raw_conv_precip), 2) if raw_conv_precip is not None else None,
        "temperature": temp_c,
        "humidity": int(round(raw_rh)) if raw_rh is not None else None,
        "windSpeed": wind_kph,
        "dewPoint": dew_c,
        # mm accumulated over the past 3h — used to force an overcast/rain sky
        # when it is actively raining, regardless of the cloud product.
        "precipitation": round(float(raw_precip), 2) if raw_precip is not None else None,
        "visibility": None,
    }



