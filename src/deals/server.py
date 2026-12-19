"""Internal-network API for the website (never exposed publicly):

GET /data.json          the dashboard data
GET /settings           your places, trips and limits (+ resolved hauls)
PUT /settings           validate and save them, rebuild data.json, scan soon
GET /airports?q=lisbon  airport lookup for adding places

PUT needs `Authorization: Bearer $FLIGHTS_SETTINGS_TOKEN` when that env var is set."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from . import places
from .config import Config, editable_settings, load_config, save_settings
from .dashboard import write_dashboard
from .store import Store

settings_saved = threading.Event()  # wakes the watch loop


def _store(cfg: Config, cfg_path: Path) -> Store:
    return Store(cfg.data_dir(cfg_path) / "deals.db")


def _settings_payload(cfg: Config, cfg_path: Path) -> dict:
    store = _store(cfg, cfg_path)
    try:
        curated = cfg.destinations.curated
        hauls = {p.code: places.haul(cfg, store, p.code, p.haul) for p in curated}
        airports = {}
        for p in curated:
            row = store.airport(p.code)
            airports[p.code] = None if row is None else f"{row['name']}, {row['country']}"
        month = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        stays_used = store.stay_searches_since(month)
    finally:
        store.close()
    return {"settings": editable_settings(cfg), "hauls": hauls, "airports": airports,
            "origin": cfg.general.origins[0], "currency": cfg.general.currency,
            "stays_used": stays_used, "stays_key": bool(os.environ.get("SERPAPI_KEY", "").strip())}


def serve(config_path: Path | None, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: object) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode())

        def do_GET(self):
            url = urlsplit(self.path)
            cfg, cfg_path = load_config(config_path)
            if url.path == "/data.json":
                page = cfg.data_dir(cfg_path) / "dashboard.json"
                if page.exists():
                    self._send(200, page.read_bytes())
                else:
                    self.send_error(503, "no scan recorded yet")
            elif url.path == "/settings":
                self._json(200, _settings_payload(cfg, cfg_path))
            elif url.path == "/airports":
                q = parse_qs(url.query).get("q", [""])[0].strip()
                if len(q) < 2:
                    return self._json(200, [])
                store = _store(cfg, cfg_path)
                try:
                    self._json(200, [dict(r) for r in store.search_airports(q)])
                finally:
                    store.close()
            else:
                self.send_error(404)

        def do_PUT(self):
            if urlsplit(self.path).path != "/settings":
                return self.send_error(404)
            token = os.environ.get("FLIGHTS_SETTINGS_TOKEN", "").strip()
            if token and self.headers.get("Authorization", "") != f"Bearer {token}":
                return self._json(401, {"error": "bad settings token"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._json(400, {"error": "bad Content-Length"})
            if not 0 <= length <= 1_000_000:
                return self._json(413 if length > 0 else 400, {"error": "too big" if length > 0 else "bad Content-Length"})
            try:
                new = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(new, dict):
                    raise ValueError("expected an object")
                cur, cur_path = load_config(config_path)
                store = _store(cur, cur_path)
                try:
                    codes = [d.get("code") for d in new.get("destinations", {}).get("curated", [])]
                    unknown = [c for c in codes if isinstance(c, str) and len(c) == 3 and store.airport(c) is None]
                finally:
                    store.close()
                if unknown:
                    raise ValueError(f"unknown airport code: {', '.join(unknown)}")
                cfg = save_settings(new, config_path)
            except ValidationError as e:
                errors = [{"loc": [str(p) for p in err["loc"]], "msg": err["msg"].removeprefix("Value error, ")}
                          for err in e.errors()]
                return self._json(400, {"error": "; ".join(e["msg"] for e in errors), "errors": errors})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            store = _store(cfg, cur_path)
            try:
                write_dashboard(cfg, store, cfg.data_dir(cur_path) / "dashboard.json")
            finally:
                store.close()
            settings_saved.set()
            print("[watch] settings saved from the website; scanning soon", flush=True)
            self._json(200, _settings_payload(cfg, cur_path))

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="api").start()
    print(f"[watch] dashboard data + settings API on :{port}", flush=True)
    if not os.environ.get("FLIGHTS_SETTINGS_TOKEN", "").strip():
        print("[watch] WARNING: FLIGHTS_SETTINGS_TOKEN is not set, so anything on the Docker network can "
              "change your settings. Set the same value in this .env and the website's .env.", flush=True)
