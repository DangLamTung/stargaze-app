import colorsys
import io
import math
import ssl
import urllib.request

from PIL import Image

from .utils import bortle_cache


def get_color_class(r, g, b, a=255):
    """Map World Atlas 2015 (Falchi et al.) and VIIRS tile RGBA pixel to Bortle class (1-9).
    
    Data Source: Falchi et al. 2016 World Atlas & VIIRS DNB via lightpollutionmap.info WMTS.
    Color scale mapping:
    - Transparent / Black / Darkest (0, 0, 0): Bortle 1 (Pristine dark sky)
    - Dark Navy / Deep Blue (b > 60, r < 60): Bortle 2 (Dark rural sky)
    - Cyan / Sky Blue (b > 120, g > 60, r < 70): Bortle 3 (Rural sky)
    - Green / Olive (g > 90, r < 160, b < 100): Bortle 4 (Rural/suburban transition)
    - Yellow (r > 190, g >= 160, b < 80): Bortle 5 (Suburban sky)
    - Orange (r > 200, 60 <= g < 160, b < 60): Bortle 6 (Bright suburban sky)
    - Red (r > 210, g < 60, b < 60): Bortle 7 (Suburban/urban transition)
    - Magenta / Violet Pink (r > 190, b > 100): Bortle 8 (City sky)
    - White / Light Lavender Core (r > 215, b > 215, g > 160): Bortle 9 (Inner-city core)
    """
    if a < 50 or (r < 10 and g < 10 and b < 10):
        return 1

    # 1. Pure White / Lavender Core (Bortle 9 - Inner City Center)
    if (r > 235 and g > 215 and b > 235) or (r > 215 and b > 220 and g > 160):
        return 9

    # 2. Magenta / Violet Pink (Bortle 8 - City Center)
    if (r > 200 and b > 130 and g < 180) or (r > 190 and b > 100 and g < 100):
        return 8

    # 3. Red / Crimson (Bortle 7 - Suburban / Urban transition)
    if r > 210 and g < 60 and b < 60:
        return 7

    # 4. Orange / Amber (Bortle 6 - Bright suburban)
    if r > 200 and g >= 60 and g < 160 and b < 60:
        return 6

    # 5. Yellow (Bortle 5 - Suburban sky)
    if r > 190 and g >= 160 and b < 80:
        return 5

    # 6. Green / Olive (Bortle 4 - Rural / Suburban transition)
    if (g > 110 and r < 160 and b < 100) or (g > 90 and r < 120 and b < 80):
        return 4

    # 7. Cyan / Sky Blue (Bortle 3 - Rural sky)
    if (b > 150 and g > 90 and r < 70) or (b > 120 and g > 60 and r < 50):
        return 3

    # 8. Royal / Dark Blue (Bortle 2 - Dark sky)
    if b > 60 and r < 60:
        return 2

    return 1


def _compute_light_dome_bortle(lat, lon):
    """Garstang Atmospheric Light Dome Scattering Model for nearby major cities."""
    from . import utils
    utils.load_cities()
    light_dome_bortle = 1
    if not utils.geonames_cities:
        return 1

    for city in utils.geonames_cities:
        pop = city.get("population", 0)
        if pop < 100000:
            continue

        dist = utils.haversine(lat, lon, city["latitude"], city["longitude"])

        if pop >= 2000000:
            if dist < 8:
                light_dome_bortle = max(light_dome_bortle, 8)
            elif dist < 20:
                light_dome_bortle = max(light_dome_bortle, 6)
            elif dist < 40:
                light_dome_bortle = max(light_dome_bortle, 5)
            elif dist < 70:
                light_dome_bortle = max(light_dome_bortle, 4)
            elif dist < 110:
                light_dome_bortle = max(light_dome_bortle, 3)
            elif dist < 160:
                light_dome_bortle = max(light_dome_bortle, 2)
        elif pop >= 500000:
            if dist < 6:
                light_dome_bortle = max(light_dome_bortle, 7)
            elif dist < 15:
                light_dome_bortle = max(light_dome_bortle, 6)
            elif dist < 30:
                light_dome_bortle = max(light_dome_bortle, 5)
            elif dist < 55:
                light_dome_bortle = max(light_dome_bortle, 4)
            elif dist < 90:
                light_dome_bortle = max(light_dome_bortle, 3)
            elif dist < 130:
                light_dome_bortle = max(light_dome_bortle, 2)
        elif pop >= 100000:
            if dist < 4:
                light_dome_bortle = max(light_dome_bortle, 6)
            elif dist < 10:
                light_dome_bortle = max(light_dome_bortle, 5)
            elif dist < 25:
                light_dome_bortle = max(light_dome_bortle, 4)
            elif dist < 45:
                light_dome_bortle = max(light_dome_bortle, 3)
            elif dist < 70:
                light_dome_bortle = max(light_dome_bortle, 2)

    return light_dome_bortle


def get_bortle_class(lat, lon):
    zoom = 8  # ~600m per pixel resolution
    lat_rad = math.radians(lat)
    n = 2.0**zoom
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n

    xtile = int(x)
    ytile = int(y)
    xpixel = max(0, min(255, int((x - xtile) * 256)))
    ypixel = max(0, min(255, int((y - ytile) * 256)))

    cache_key = f"wa_{zoom}_{xtile}_{ytile}"
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.lightpollutionmap.info/",
    }

    try:
        if cache_key not in bortle_cache:
            # Query World Atlas 2015 (Falchi et al.) — the canonical Bortle dataset
            url = (
                f"https://deneb.lightpollutionmap.info/geoserver/gwc/service/wmts?layer=PostGIS:WA_2015"
                f"&style=&tilematrixset=EPSG:900913&Service=WMTS&Request=GetTile&Version=1.0.0"
                f"&Format=image/png&TileMatrix=EPSG:900913:{zoom}&TileCol={xtile}&TileRow={ytile}"
            )
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=5, context=ssl_ctx) as response:
                bortle_cache[cache_key] = response.read()

        img = Image.open(io.BytesIO(bortle_cache[cache_key])).convert("RGBA")

        # Sample target pixel + 3x3 immediate neighborhood (take median value to suppress single-pixel outliers)
        bclasses = []
        for dx in range(-1, 2):
            for dy in range(-1, 2):
                px = max(0, min(255, xpixel + dx))
                py = max(0, min(255, ypixel + dy))
                try:
                    pixel_val = img.getpixel((px, py))
                    bclasses.append(get_color_class(pixel_val[0], pixel_val[1], pixel_val[2], pixel_val[3]))
                except Exception:
                    pass

        if bclasses:
            bclasses.sort()
            local_bortle = bclasses[len(bclasses) // 2]
        else:
            local_bortle = 1

        light_dome_bortle = _compute_light_dome_bortle(lat, lon)
        final_bortle = max(local_bortle, light_dome_bortle)
        return str(final_bortle)

    except Exception as e:
        print("Failed to read dataset tile, using distance scattering calculation:", e)
        try:
            return str(_compute_light_dome_bortle(lat, lon))
        except Exception:
            return "4"


def bortle_to_sqm(bortle_class):
    """Convert Bortle class to approximate SQM (mag/arcsec²).
    Based on the standard Bortle-to-SQM conversion table.
    """
    mapping = {
        1: 21.9,  # pristine dark sky
        2: 21.6,
        3: 21.4,
        4: 20.9,
        5: 20.4,
        6: 19.5,
        7: 18.5,
        8: 17.5,
        9: 16.5,  # inner city
    }
    return mapping.get(bortle_class, 18.0)
