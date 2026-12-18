import gzip
import json
import math
import os
import threading
from collections import OrderedDict


class BoundedCache(OrderedDict):
    """Thread-safe LRU dict. The tile caches used to be plain dicts that grew
    for as long as the server ran (every map tile ever requested stayed in RAM)."""

    def __init__(self, max_items):
        super().__init__()
        self.max_items = max_items
        self._lock = threading.Lock()

    def __getitem__(self, key):
        with self._lock:
            value = super().__getitem__(key)
            self.move_to_end(key)
            return value

    def __setitem__(self, key, value):
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            while len(self) > self.max_items:
                self.popitem(last=False)


# Globals loaded lazily
geonames_cities = []
tile_cache = BoundedCache(2000)    # light-pollution map tiles (~10-30 KB each)
bortle_cache = BoundedCache(2000)  # tiles used for Bortle lookups
_cities_loaded = False


def load_cities():
    global geonames_cities, _cities_loaded
    if _cities_loaded:
        return
    _cities_loaded = True

    # Try compressed first (Docker build output), fall back to raw text
    if os.path.exists("backend/data/cities5000.json.gz"):
        print("Loading compressed cities5000.json.gz into memory...")
        try:
            with gzip.open("backend/data/cities5000.json.gz", "rt", encoding="utf-8") as f:
                geonames_cities = json.load(f)
            print(f"Loaded {len(geonames_cities)} cities (from gzip).")
            return
        except Exception as e:
            print(f"Failed to load gzip: {e}, falling back to text...")

    if os.path.exists("cities5000.txt") and not geonames_cities:
        print("Loading Geonames cities5000 dataset into memory...")
        try:
            with open("cities5000.txt", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split("\t")
                    if len(parts) > 14:
                        try:
                            geonames_cities.append(
                                {
                                    "id": f"geo_{parts[0]}",
                                    "name": parts[1],
                                    "type": parts[7],
                                    "population": int(parts[14]),
                                    "latitude": float(parts[4]),
                                    "longitude": float(parts[5]),
                                    "countryCode": parts[8],
                                    "admin1": parts[10],
                                }
                            )
                        except ValueError:
                            pass
            print(f"Loaded {len(geonames_cities)} cities for offline fast-search.")
        except Exception as e:
            print(f"Failed to load cities5000: {e}")


def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    phi1 = lat1 * math.pi / 180
    phi2 = lat2 * math.pi / 180
    delta_phi = (lat2 - lat1) * math.pi / 180
    delta_lambda = (lon2 - lon1) * math.pi / 180
    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c
